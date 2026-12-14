import abc
import logging
import random
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List

import numpy as np

from wannadb.configuration import BasePipelineElement, register_configurable_element, Pipeline
from wannadb.data.data import Attribute, Document, DocumentBase, InformationNugget
from wannadb.data.signals import CachedContextSentenceSignal, CachedDistanceSignal, \
    SentenceStartCharsSignal, CurrentMatchIndexSignal, LabelSignal, ExtractorNameSignal
from wannadb.interaction import BaseInteractionCallback
from wannadb.matching.custom_match_extraction import (
    BaseCustomMatchExtractor, DummyCustomMatchExtractor, FaissSentenceSimilarityExtractor,
)
from wannadb.matching.distance import BaseDistance
from wannadb.statistics import Statistics
from wannadb.status import BaseStatusCallback
from wannadb.event_logger import MatchingEventLogger, MatchingHistory, MatchingSession

logger: logging.Logger = logging.getLogger(__name__)


class BaseMatcher(BasePipelineElement, abc.ABC):
    """
    Base class for all matchers.

    A matcher attempts to find matching InformationNuggets for the Attributes.
    """
    identifier: str = "BaseMatcher"


########################################################################################################################
# actual matchers
########################################################################################################################


@dataclass
class AttributeMatchingState:
    remaining_documents: List[Document]
    max_distance: float
    distances_based_on_label: bool = True
    docs_with_added_nuggets: Counter[Document] = field(default_factory=Counter)


@register_configurable_element
class RankingBasedMatcher(BaseMatcher):
    """Matcher that displays a ranked list of nuggets to the user for feedback."""

    identifier: str = "RankingBasedMatcher"

    required_signal_identifiers: Dict[str, List[str]] = {
        "nuggets": [CachedContextSentenceSignal.identifier],
        "attributes": [],
        "documents": [SentenceStartCharsSignal.identifier]
    }

    generated_signal_identifiers: Dict[str, List[str]] = {
        "nuggets": [
            CachedDistanceSignal.identifier,
        ],
        "attributes": [],
        "documents": []
    }

    def __init__(
            self,
            distance: BaseDistance,
            max_num_feedback: int,
            len_ranked_list: int,
            max_distance: float,
            num_random_docs: int,
            sampling_mode: str,
            adjust_threshold: bool,
            nugget_pipeline: Pipeline,
            find_additional_nuggets: BaseCustomMatchExtractor,
            num_bad_docs: int = 5,
            num_recent_docs: int = 5,
            store_best_guesses: bool = False,
            event_logger: MatchingEventLogger | None = None
    ) -> None:
        """
        Initialize the RankingBasedMatcher.

        :param distance: distance function
        :param max_num_feedback: maximum number of user interactions per attribute
        :param len_ranked_list: length of the ranked list of nuggets presented to the user for feedback
        :param max_distance: maximum distance at which nuggets will be accepted
        :param num_random_docs: number of random documents that are part of the ranked list of nuggets
        :param sampling_mode: determines how to sample the nuggets presented to the user for feedback
        :param adjust_threshold: whether to adjust the maximum distance threshold based on the user feedback
        :param nugget_pipeline: pipeline that is used to process newly-generated nuggets
        :param find_additional_nuggets: optional function to add nuggets similar to a manually added and matched nugget
        :param num_bad_docs: number of randomly selected documents without promising nuggets to be shown to the user
        :param num_recent_docs: number of documents that recently got interesting additional extractions to be shown to the user
        :param store_best_guesses: whether to store the best guesses for each feedback round
        :param event_logger: optional store for the session snapshot and interactive feedback
        """
        super(RankingBasedMatcher, self).__init__()
        self._distance: BaseDistance = distance
        self._max_num_feedback: int = max_num_feedback
        self._len_ranked_list: int = len_ranked_list
        self._default_max_distance: float = max_distance
        self._num_random_docs: int = num_random_docs
        self._sampling_mode: str = sampling_mode
        self._adjust_threshold: bool = adjust_threshold
        self._nugget_pipeline: Pipeline = nugget_pipeline
        self._find_additional_nuggets = find_additional_nuggets
        self.num_bad_docs = num_bad_docs
        self.num_recent_docs = num_recent_docs
        self.store_best_guesses = store_best_guesses
        self._event_logger = event_logger

        # add signals required by the distance function to the signals required by the matcher
        self._add_required_signal_identifiers(self._distance.required_signal_identifiers)

        logger.debug(f"Initialized '{self.identifier}'.")

    def _call(
            self,
            document_base: DocumentBase,
            interaction_callback: BaseInteractionCallback,
            status_callback: BaseStatusCallback,
            statistics: Statistics
    ) -> None:
        session = None
        if self._event_logger is not None:
            snapshot_signals = set().union(*self.required_signal_identifiers.values())
            session = self._event_logger.start_session(document_base, self.to_config(), snapshot_signals)
        self._run_matching(document_base, interaction_callback, status_callback, statistics, session)

    def _run_matching(
        self,
        document_base: DocumentBase,
        interaction_callback: BaseInteractionCallback,
        status_callback: BaseStatusCallback,
        statistics: Statistics,
        session: MatchingSession | None,
        *,
        replay: bool = False,
    ) -> list[dict]:
        history = None
        rng = random
        if session is not None:
            history = MatchingHistory(session, document_base, replay)
            rng = random.Random(session.id)
            statistics["matching_session_id"] = session.id

        statistics["num_documents"] = len(document_base.documents)
        statistics["num_nuggets"] = len(document_base.nuggets)

        for attribute in document_base.attributes:
            if replay:
                selected = history.selected_attribute(attribute)
            else:
                selected = interaction_callback(
                    self.identifier, {"do-attribute-request": None, "attribute": attribute}
                )["do-attribute"]
                if history is not None:
                    history.select_attribute(attribute, selected)

            if not selected:
                logger.info(f"Skip attribute '{attribute.name}'.")
                statistics[attribute.name]["skipped"] = True
                continue

            if any((attribute.name in document.attribute_mappings.keys() for document in document_base.documents)):
                logger.info(f"Attribute '{attribute.name}' has already been matched before.")
                continue

            start_matching = time.time()
            state = self._init_matching(document_base, statistics, attribute)
            remaining_documents = state.remaining_documents

            # iterative user interactions
            logger.info("Execute interactive matching.")
            tik: float = time.time()
            num_feedback: int = 0
            continue_matching: bool = True
            while continue_matching and num_feedback < self._max_num_feedback and remaining_documents:
                # sort remaining documents by distance
                self._sort_remaining_documents(remaining_documents)

                if self._sampling_mode == "MOST_UNCERTAIN":
                    selected_documents: List[Document] = remaining_documents[:self._len_ranked_list]

                    num_nuggets_above: int = 0
                    num_nuggets_below: int = len(remaining_documents) - self._len_ranked_list
                elif self._sampling_mode == "MOST_UNCERTAIN_WITH_RANDOMS":
                    # sample random documents and move them to the front of the ranked list
                    random_documents: List[Document] = []
                    for i in range(self._num_random_docs):
                        if remaining_documents != []:
                            random_document: Document = rng.choice(remaining_documents)
                            random_documents.append(random_document)
                            remaining_documents.remove(random_document)

                    remaining_documents[:] = random_documents + remaining_documents
                    selected_documents = remaining_documents[:self._len_ranked_list]

                    num_nuggets_above: int = 0
                    num_nuggets_below: int = len(remaining_documents) - self._len_ranked_list
                elif self._sampling_mode == "AT_MAX_DISTANCE_THRESHOLD":
                    ix_lower: int = 0
                    while ix_lower < len(remaining_documents) and \
                            remaining_documents[ix_lower].nuggets[
                                remaining_documents[ix_lower][CurrentMatchIndexSignal]][
                                CachedDistanceSignal] > state.max_distance:
                        ix_lower += 1

                    higher_left: int = max(0, ix_lower - self._len_ranked_list // 2)
                    higher_right: int = ix_lower
                    higher_num: int = higher_right - higher_left
                    lower_left: int = ix_lower
                    lower_right: int = min(len(remaining_documents), ix_lower + self._len_ranked_list // 2)
                    lower_num: int = lower_right - lower_left

                    if lower_num < self._len_ranked_list // 2:
                        higher_left = max(0, higher_left - (self._len_ranked_list // 2 - lower_num))
                    elif higher_num < self._len_ranked_list // 2:
                        lower_right = min(len(remaining_documents),
                                          lower_right + (self._len_ranked_list // 2 - higher_num))

                    selected_documents: List[Document] = []

                    num_nuggets_above: int = higher_left
                    num_nuggets_below: int = len(remaining_documents) - lower_right
                    selected_docs_with_added_nuggets = set()

                    # Add additional documents (most uncertain)...
                    if self.num_bad_docs > 0 and num_nuggets_above > 0:
                        k = min(self.num_bad_docs, num_nuggets_above)
                        selected_documents.extend(rng.choices(remaining_documents[:num_nuggets_above], k=k))
                        num_nuggets_above -= k
                    # ...  and those that recently got interesting additional extractions to the list
                    if self.num_recent_docs > 0 and len(state.docs_with_added_nuggets) > 0:
                        # Create a list up to double the size wanted and then sample from that instead of only taking the same most promising documents potentially over and over again
                        selected_docs_with_added_nuggets = [d for d, _ in state.docs_with_added_nuggets.most_common(self.num_recent_docs * 2)]
                        if len(selected_docs_with_added_nuggets) > self.num_recent_docs:
                            selected_docs_with_added_nuggets = rng.choices(selected_docs_with_added_nuggets, k=self.num_recent_docs)
                        selected_documents.extend(selected_docs_with_added_nuggets)
                    selected_docs_with_added_nuggets = set(selected_docs_with_added_nuggets)

                    # Now fill the list with documents at threshold
                    selected_documents.extend(doc for doc in remaining_documents[higher_left:lower_right] if doc not in selected_docs_with_added_nuggets)

                    # Sort to unify the order across the different three sources
                    selected_documents.sort(key=lambda x: x.nuggets[x[CurrentMatchIndexSignal]][CachedDistanceSignal], reverse=True)
                else:
                    logger.error(f"Unknown sampling mode '{self._sampling_mode}'!")
                    assert False, f"Unknown sampling mode '{self._sampling_mode}'!"

                feedback_nuggets = tuple(doc.nuggets[doc[CurrentMatchIndexSignal]] for doc in selected_documents)
                old_distances = tuple(nugget[CachedDistanceSignal] for nugget in feedback_nuggets)
                t0 = time.time()
                event = None
                if replay:
                    event, feedback = history.next_feedback(attribute, remaining_documents)
                    if feedback is None:
                        break
                else:
                    feedback = interaction_callback(
                        self.identifier,
                        {
                            "max-distance": state.max_distance,
                            "nuggets": feedback_nuggets,
                            "attribute": attribute,
                            "num-feedback": num_feedback + 1,
                            "num-nuggets-above": num_nuggets_above,
                            "num-nuggets-below": num_nuggets_below,
                        },
                    )
                    if history is not None:
                        event = history.encode_feedback(attribute, feedback, feedback_nuggets)

                num_feedback += 1
                statistics[attribute.name]["num_feedback"] += 1
                statistics[attribute.name]["feedback_durations"].append(time.time() - t0)
                action = feedback["message"]
                new_nuggets = []
                if action == "stop-interactive-matching":
                    statistics[attribute.name]["stopped_matching_by_hand"] = True
                    continue_matching = False
                elif action == "no-match-in-document":
                    nugget = feedback.get("nugget")
                    document = feedback["document"] if replay else nugget.document
                    self._on_no_match_in_document(
                        attribute, document, nugget, statistics, state, feedback_nuggets, old_distances,
                    )
                elif action == "custom-match":
                    new_nuggets = self._on_custom_match(
                        attribute, feedback["document"], feedback["start"], feedback["end"],
                        state, statistics, interaction_callback, status_callback,
                    )
                elif action == "is-match":
                    self._on_is_match(
                        attribute, feedback["nugget"], feedback.get("not-a-match") is None,
                        statistics, state, feedback_nuggets, old_distances,
                    )
                else:
                    raise ValueError(f"Unknown matching feedback {action!r}")

                if history is not None:
                    history.applied(event, new_nuggets, replay)
                if self.store_best_guesses:
                    best_guesses = []
                    for document in document_base.documents:
                        if attribute.name in document.attribute_mappings:
                            if len(document.attribute_mappings[attribute.name]) > 0:
                                best_guesses.append((document.name, document.attribute_mappings[attribute.name][0].serializable))
                            else:
                                best_guesses.append((document.name, None))
                        else:
                            current_guess: InformationNugget = document.nuggets[document[CurrentMatchIndexSignal]]
                            if current_guess[CachedDistanceSignal] < state.max_distance:
                                best_guesses.append((document.name, current_guess.serializable))
                            else:
                                best_guesses.append((document.name, None))
                    statistics[attribute.name]["best_guesses"].append((num_feedback, best_guesses))

            tak: float = time.time()
            logger.info(f"Executed interactive matching in {tak - tik} seconds.")

            # update remaining documents
            logger.info("Update remaining documents.")
            tik: float = time.time()

            for document in remaining_documents:
                current_guess: InformationNugget = document.nuggets[document[CurrentMatchIndexSignal]]
                if current_guess[CachedDistanceSignal] < state.max_distance:
                    statistics[attribute.name]["num_guessed_match"] += 1
                    document.attribute_mappings[attribute.name] = [current_guess]
                else:
                    statistics[attribute.name]["num_blocked_by_max_distance"] += 1
                    document.attribute_mappings[attribute.name] = []

            tak: float = time.time()
            logger.info(f"Updated remaining documents in {tak - tik} seconds.")

            statistics[attribute.name]["runtime"] = tak - start_matching

        return history.finish_replay() if replay else []

    def _init_matching(
        self, document_base: DocumentBase, statistics: Statistics, attribute: Attribute
    ) -> AttributeMatchingState:
        """Initialize an attribute from the label distances."""
        logger.info(f"Matching attribute '{attribute.name}'.")
        state = AttributeMatchingState([], self._default_max_distance)
        statistics[attribute.name]["max_distances"] = [state.max_distance]
        statistics[attribute.name]["feedback_durations"] = []
        if self.store_best_guesses:
            statistics[attribute.name]["best_guesses"] = []

        nuggets = document_base.nuggets
        if nuggets:
            distances = self._distance.compute_distances([attribute], nuggets, statistics["distance"])[0]
            for nugget, distance in zip(nuggets, distances):
                nugget[CachedDistanceSignal] = distance

        for document in document_base.documents:
            if document.nuggets:
                index = min(range(len(document.nuggets)), key=lambda ix: document.nuggets[ix][CachedDistanceSignal])
                document[CurrentMatchIndexSignal] = index
                state.remaining_documents.append(document)
            else:
                document.attribute_mappings[attribute.name] = []
                statistics[attribute.name]["num_document_with_no_nuggets"] += 1
        return state

    def _on_no_match_in_document(
        self, attribute: Attribute, document: Document, nugget: InformationNugget | None,
        statistics: Statistics, state: AttributeMatchingState,
        feedback_nuggets: tuple[InformationNugget, ...], old_distances: tuple[float, ...],
    ) -> None:
        state.remaining_documents.remove(document)
        state.docs_with_added_nuggets.pop(document, None)
        document.attribute_mappings[attribute.name] = []
        statistics[attribute.name]["num_no_match_in_document"] += 1

        if self._adjust_threshold and nugget is not None and nugget[CachedDistanceSignal] < state.max_distance:
            index = next((ix for ix, candidate in enumerate(feedback_nuggets) if candidate is nugget), None)
            if index is not None:
                threshold = min(
                    (candidate[CachedDistanceSignal] for candidate, distance in
                     zip(feedback_nuggets[:index], old_distances[:index]) if distance < state.max_distance),
                    default=state.max_distance,
                )
                if threshold < state.max_distance:
                    state.max_distance = threshold
                    statistics[attribute.name]["max_distances"].append(threshold)

    def _on_custom_match(
        self,
        attribute: Attribute,
        document: Document,
        start: int,
        end: int,
        state: AttributeMatchingState,
        statistics: Statistics,
        interaction_callback: BaseInteractionCallback,
        status_callback: BaseStatusCallback,
    ) -> List[InformationNugget]:
        statistics[attribute.name]["num_custom_match"] += 1

        def run_nugget_pipeline(nuggets: List[InformationNugget]) -> None:
            # run the nugget pipeline for this nugget
            dummy_documents = []
            for n in nuggets:
                dummy_document = Document("dummy", n.document.text)
                dummy_document[SentenceStartCharsSignal] = n.document[SentenceStartCharsSignal]
                dummy_document.nuggets.append(n)
                # TODO: think about other signals that might be required
                dummy_documents.append(dummy_document)

            dummy_document_base = DocumentBase(dummy_documents, [])
            self._nugget_pipeline(dummy_document_base, interaction_callback, status_callback, statistics["nugget-pipeline"])

        statistics[attribute.name]["num_confirmed_match"] += 1

        confirmed_nugget = InformationNugget(document, start, end)
        logger.info(f"Custom match: '{confirmed_nugget}'")
        confirmed_nugget[ExtractorNameSignal] = "<CUSTOM_SELECTION>"
        confirmed_nugget[LabelSignal] = attribute.name

        run_nugget_pipeline([confirmed_nugget])

        # add other signals for this nugget
        confirmed_nugget[CachedDistanceSignal] = CachedDistanceSignal(0.0)
        # TODO: think about other signals that should be added

        # add this nugget to the document as a match and remove the document from remaining documents
        document.nuggets.append(confirmed_nugget)
        document.attribute_mappings[attribute.name] = [confirmed_nugget]
        remaining_documents = state.remaining_documents
        remaining_documents.remove(document)
        state.docs_with_added_nuggets.pop(document, None)
        self._update_distances(confirmed_nugget, state, statistics)

        if not remaining_documents:
            return [confirmed_nugget]

        # Find more nuggets that are similar to this match
        t_minus_custom_extraction = time.time()
        self._sort_remaining_documents(remaining_documents)
        additional_nuggets = self._find_additional_nuggets(confirmed_nugget, remaining_documents)
        t_custom_extraction = time.time() - t_minus_custom_extraction

        # Perform time keeping and logging
        self._find_additional_nuggets.perform_time_keeping(
            document,
            len(remaining_documents),
            t_custom_extraction,
            start,
            end
        )
        logger.info(f"Execution of custom match extraction"
                    f" with {str(self._find_additional_nuggets)}"
                    f" took {t_custom_extraction} seconds"
                    f" for {len(remaining_documents)} documents.")

        statistics[attribute.name]["num_additional_nuggets"] += len(additional_nuggets)
        generated_nuggets = [InformationNugget(*span) for span in additional_nuggets]
        if generated_nuggets:
            logger.info(f"Found {len(generated_nuggets)} additional nuggets.")
            for additional_nugget in generated_nuggets:
                additional_nugget[LabelSignal] = attribute.name
                additional_nugget[ExtractorNameSignal] = str(self._find_additional_nuggets)
                additional_nugget.document.nuggets.append(additional_nugget)
            run_nugget_pipeline(generated_nuggets)

            # TODO: maybe there is a better way than to compute distances based on currently confirmed nugget?
            # calculate proper distances based on currently confirmed nugget
            new_distances: np.ndarray = self._distance.compute_distances(
                [confirmed_nugget],
                generated_nuggets,
                statistics["distance"]
            )[0]
            for nugget, new_distance in zip(generated_nuggets, new_distances):
                nugget[CachedDistanceSignal] = new_distance
            for nugget in generated_nuggets:
                current_guess: InformationNugget = nugget.document.nuggets[nugget.document[CurrentMatchIndexSignal]]
                # Calculate whether this new nugget is potentiall useful
                # (has a distance lower than the current best guess for its document)
                distance_difference = current_guess[CachedDistanceSignal] - nugget[CachedDistanceSignal]
                if distance_difference > 0:
                    # Replace current guess with new nugget
                    nugget.document[CurrentMatchIndexSignal] = next(
                        ix for ix, candidate in enumerate(nugget.document.nuggets) if candidate is nugget
                    )
                    state.docs_with_added_nuggets[nugget.document] = distance_difference
                    logger.info(f"Found nugget better than current best guess for document {nugget.document.name} with distance difference {distance_difference}.")

        return [confirmed_nugget, *generated_nuggets]

    def _on_is_match(
        self, attribute: Attribute, nugget: InformationNugget, from_ranked_list: bool,
        statistics: Statistics, state: AttributeMatchingState,
        feedback_nuggets: tuple[InformationNugget, ...], old_distances: tuple[float, ...],
    ) -> None:
        document = nugget.document
        state.remaining_documents.remove(document)
        state.docs_with_added_nuggets.pop(document, None)
        document.attribute_mappings[attribute.name] = [nugget]
        statistics[attribute.name]["num_confirmed_match"] += 1

        self._update_distances(nugget, state, statistics)

        if self._adjust_threshold and from_ranked_list and nugget[CachedDistanceSignal] > state.max_distance:
            index = next((ix for ix, candidate in enumerate(feedback_nuggets) if candidate is nugget), None)
            if index is not None:
                threshold = max(
                    (candidate[CachedDistanceSignal] for candidate, distance in
                     zip(feedback_nuggets[index + 1:], old_distances[index + 1:]) if distance > state.max_distance),
                    default=state.max_distance,
                )
                if threshold > state.max_distance:
                    state.max_distance = threshold
                    statistics[attribute.name]["max_distances"].append(threshold)

    def _update_distances(
        self, confirmed_nugget: InformationNugget, state: AttributeMatchingState, statistics: Statistics,
    ) -> None:
        for document in state.remaining_documents:
            distances = self._distance.compute_distances(
                [confirmed_nugget], document.nuggets, statistics["distance"]
            )[0]
            for candidate, distance in zip(document.nuggets, distances):
                if state.distances_based_on_label or distance < candidate[CachedDistanceSignal]:
                    candidate[CachedDistanceSignal] = distance
            best_index = document[CurrentMatchIndexSignal]
            for index, candidate in enumerate(document.nuggets):
                if candidate[CachedDistanceSignal] < document.nuggets[best_index][CachedDistanceSignal]:
                    best_index = index
            document[CurrentMatchIndexSignal] = best_index
        state.distances_based_on_label = False

    def _sort_remaining_documents(self, remaining_documents: List[Document]) -> None:
        remaining_documents.sort(
            key=lambda x: x.nuggets[x[CurrentMatchIndexSignal]][CachedDistanceSignal],
            reverse=True
        )

    def to_config(self) -> Dict[str, Any]:
        return {
            "identifier": self.identifier,
            "distance": self._distance.to_config(),
            "max_num_feedback": self._max_num_feedback,
            "len_ranked_list": self._len_ranked_list,
            "max_distance": self._default_max_distance,
            "num_random_docs": self._num_random_docs,
            "num_bad_docs": self.num_bad_docs,
            "num_recent_docs": self.num_recent_docs,
            "sampling_mode": self._sampling_mode,
            "adjust_threshold": self._adjust_threshold,
            "extractor": self._find_additional_nuggets.to_config(),
            "nugget_pipeline": self._nugget_pipeline.to_config(),
            "store_best_guesses": self.store_best_guesses,
        }

    @classmethod
    def from_config(cls, config: Dict[str, Any]) -> "RankingBasedMatcher":
        extractor_config = config["extractor"]
        extractor_name = extractor_config["identifier"]
        if extractor_name == DummyCustomMatchExtractor.identifier:
            extractor = DummyCustomMatchExtractor()
        elif extractor_name == FaissSentenceSimilarityExtractor.identifier:
            extractor = FaissSentenceSimilarityExtractor(
                num_similar_sentences=extractor_config["num_similar_sentences"],
                num_phrases_per_sentence=extractor_config["num_phrases_per_sentence"],
            )
        else:
            raise ValueError(f"Pass a configured matcher to replay with extractor {extractor_name!r}")

        return cls(
            distance=BaseDistance.from_config(config["distance"]),
            max_num_feedback=config["max_num_feedback"],
            len_ranked_list=config["len_ranked_list"],
            max_distance=config["max_distance"],
            num_random_docs=config["num_random_docs"],
            sampling_mode=config["sampling_mode"],
            adjust_threshold=config["adjust_threshold"],
            nugget_pipeline=Pipeline.from_config(config["nugget_pipeline"]),
            find_additional_nuggets=extractor,
            num_bad_docs=config.get("num_bad_docs", 5),
            num_recent_docs=config.get("num_recent_docs", 5),
            store_best_guesses=config.get("store_best_guesses", False),
        )
