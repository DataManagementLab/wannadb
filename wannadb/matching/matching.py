import abc
import logging
import random
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List

from wannadb.change_captor import (
    AddedReason, BestMatchUpdate, NewlyAddedNuggetContext, NuggetUpdatesContext,
    ThresholdPosition, ThresholdPositionUpdate,
)
from wannadb.configuration import BasePipelineElement, register_configurable_element, Pipeline
from wannadb.data.data import Attribute, Document, DocumentBase, InformationNugget
from wannadb.data.signals import CachedContextSentenceSignal, CachedDistanceSignal, \
    SentenceStartCharsSignal, CurrentMatchIndexSignal, LabelSignal, ExtractorNameSignal, CurrentThresholdSignal
from wannadb.interaction import BaseInteractionCallback
from wannadb.matching.custom_match_extraction import (
    BaseCustomMatchExtractor, DummyCustomMatchExtractor, FaissSentenceSimilarityExtractor,
)
from wannadb.matching.distance import BaseDistance
from wannadb.statistics import Statistics
from wannadb.status import BaseStatusCallback
from wannadb.event_logger import MatchingEventLogger, MatchingHistory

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
    confirmed_nuggets: List[InformationNugget] = field(default_factory=list)
    docs_with_added_nuggets: Counter[Document] = field(default_factory=Counter)


@dataclass
class FeedbackRound:
    threshold: float
    displayed_nuggets: set[int]
    distances: dict[int, float]
    pending_guesses: dict[int, InformationNugget]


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
        history = None
        if self._event_logger is not None:
            snapshot_signals = set().union(*self.required_signal_identifiers.values())
            session = self._event_logger.start_session(document_base, self.to_config(), snapshot_signals)
            history = MatchingHistory(session, document_base)
        self._run_matching(document_base, interaction_callback, status_callback, statistics, history)

    def _run_matching(
        self,
        document_base: DocumentBase,
        interaction_callback: BaseInteractionCallback,
        status_callback: BaseStatusCallback,
        statistics: Statistics,
        history: MatchingHistory | None,
    ) -> list[dict]:
        replay = history is not None and history.replaying
        legacy_replay = replay and history.session.version == 1
        rng = random
        if history is not None:
            rng = random.Random(history.session.id)
            statistics["matching_session_id"] = history.session.id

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
            previous_round = None
            while continue_matching and num_feedback < self._max_num_feedback and remaining_documents:
                event = None
                if replay:
                    event, feedback = history.next_feedback(attribute, remaining_documents)
                    if feedback is None:
                        break
                    if feedback["message"] == "retain-additional-nuggets":
                        # Only the extracted spans survive. Score them from the current matching evidence.
                        candidates = self._add_generated_nuggets(
                            attribute, feedback["spans"], state.confirmed_nuggets or [attribute],
                            state, statistics, interaction_callback, status_callback,
                        )
                        history.applied(event, candidates)
                        continue

                # sort remaining documents by distance
                self._sort_remaining_documents(remaining_documents)

                displayed_reasons = {}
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

                    # Version 1 sessions used sampling with replacement.
                    sample = rng.choices if legacy_replay else rng.sample
                    if self.num_bad_docs > 0 and num_nuggets_above > 0:
                        count = min(self.num_bad_docs, num_nuggets_above)
                        uncertain = sample(remaining_documents[:num_nuggets_above], k=count)
                        selected_documents.extend(uncertain)
                        displayed_reasons.update(dict.fromkeys(uncertain, AddedReason.MOST_UNCERTAIN))
                        num_nuggets_above -= count
                    if self.num_recent_docs > 0 and state.docs_with_added_nuggets:
                        pending = set(remaining_documents)
                        recent = [
                            document for document, _ in state.docs_with_added_nuggets.most_common()
                            if document in pending
                        ][:self.num_recent_docs * 2]
                        if len(recent) > self.num_recent_docs:
                            recent = sample(recent, k=self.num_recent_docs)
                        selected_documents.extend(recent)
                        displayed_reasons.update(dict.fromkeys(recent, AddedReason.INTERESTING_ADDITIONAL_EXTRACTION))
                        selected_docs_with_added_nuggets = set(recent)

                    at_threshold = [
                        document for document in remaining_documents[higher_left:lower_right]
                        if document not in selected_docs_with_added_nuggets
                    ]
                    selected_documents.extend(at_threshold)
                    for document in at_threshold:
                        displayed_reasons.setdefault(document, AddedReason.AT_THRESHOLD)
                    if not legacy_replay:
                        selected_documents = list(dict.fromkeys(selected_documents))

                    # Sort to unify the order across the different three sources
                    selected_documents.sort(key=lambda x: x.nuggets[x[CurrentMatchIndexSignal]][CachedDistanceSignal], reverse=True)
                else:
                    logger.error(f"Unknown sampling mode '{self._sampling_mode}'!")
                    assert False, f"Unknown sampling mode '{self._sampling_mode}'!"

                feedback_nuggets = tuple(doc.nuggets[doc[CurrentMatchIndexSignal]] for doc in selected_documents)
                old_distances = tuple(nugget[CachedDistanceSignal] for nugget in feedback_nuggets)
                t0 = time.time()
                if not replay:
                    all_guesses = tuple(
                        doc.nuggets[doc[CurrentMatchIndexSignal]] for doc in document_base.documents if doc.nuggets
                    )
                    updates = self._feedback_updates(all_guesses, displayed_reasons, state, previous_round)
                    feedback = interaction_callback(
                        self.identifier,
                        {
                            "max-distance": state.max_distance,
                            "max-distance-change": (
                                state.max_distance - previous_round.threshold if previous_round is not None else 0
                            ),
                            "nuggets": feedback_nuggets,
                            "nugget-updates-context": updates,
                            "all-guessed-nugget-matches": all_guesses,
                            "attribute": attribute,
                            "num-feedback": num_feedback + 1,
                            "num-nuggets-above": num_nuggets_above,
                            "num-nuggets-below": num_nuggets_below,
                            "sampling-mode": self._sampling_mode,
                        },
                    )
                    previous_round = FeedbackRound(
                        state.max_distance,
                        {id(nugget) for nugget in feedback_nuggets},
                        {id(nugget): nugget[CachedDistanceSignal] for nugget in document_base.nuggets},
                        {id(doc): doc.nuggets[doc[CurrentMatchIndexSignal]] for doc in remaining_documents},
                    )
                    if feedback["message"] in {"is-match", "multi-match"}:
                        confirmed = self._validated_confirmations(feedback, remaining_documents, feedback_nuggets)
                        if not confirmed:
                            feedback = {"message": "skip-round"}
                        elif feedback["message"] == "multi-match":
                            feedback = feedback | {"nuggets": confirmed}
                    if history is not None:
                        event = history.encode_feedback(attribute, feedback, feedback_nuggets)

                num_feedback += 1
                statistics[attribute.name]["num_feedback"] += 1
                statistics[attribute.name]["feedback_durations"].append(time.time() - t0)
                action = feedback["message"]
                if action == "skip-round":
                    if history is not None:
                        history.applied(event, [])
                    continue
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
                elif action in {"is-match", "multi-match"}:
                    is_batch = action == "multi-match"
                    confirmed = feedback["nuggets"] if is_batch else [feedback["nugget"]]
                    self._on_confirm(
                        attribute, confirmed, is_batch or feedback.get("not-a-match") is None,
                        statistics, state, feedback_nuggets, old_distances, legacy_replay,
                    )
                else:
                    raise ValueError(f"Unknown matching feedback {action!r}")

                if history is not None:
                    history.applied(event, new_nuggets)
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
        attribute[CurrentThresholdSignal] = state.max_distance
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
        """Record that the document has no value for the attribute.

        Remove the document from pending matches. The rejected nugget's rank
        can lower the acceptance threshold when threshold adjustment is enabled.

        :param attribute: Attribute being matched.
        :type attribute: Attribute
        :param document: Document confirmed to have no value for the attribute.
        :type document: Document
        :param nugget: Rejected nugget, or None if it could no longer be resolved during replay.
        :type nugget: InformationNugget | None
        :param statistics: Statistics updated with the rejection and any threshold change.
        :type statistics: Statistics
        :param state: Current matching state for the attribute.
        :type state: AttributeMatchingState
        :param feedback_nuggets: Nuggets in the order shown for this round.
        :type feedback_nuggets: tuple[InformationNugget, ...]
        :param old_distances: Distances for those nuggets before feedback was applied.
        :type old_distances: tuple[float, ...]
        """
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
                    attribute[CurrentThresholdSignal] = threshold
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
        """Confirm a manually selected text span and find similar nuggets.

        The start and end offsets are inclusive and exclusive, respectively.
        Return the confirmed nugget first, followed by any nuggets extracted
        from the remaining documents.

        :param attribute: Attribute being matched.
        :type attribute: Attribute
        :param document: Document containing the selected span.
        :type document: Document
        :param start: Inclusive character offset of the selected span.
        :type start: int
        :param end: Exclusive character offset of the selected span.
        :type end: int
        :param state: Current matching state for the attribute.
        :type state: AttributeMatchingState
        :param statistics: Statistics updated with the confirmation and any additional extractions.
        :type statistics: Statistics
        :param interaction_callback: Callback used by the nugget processing pipeline for user interaction.
        :type interaction_callback: BaseInteractionCallback
        :param status_callback: Callback used by the nugget processing pipeline to report progress.
        :type status_callback: BaseStatusCallback
        """
        statistics[attribute.name]["num_custom_match"] += 1

        statistics[attribute.name]["num_confirmed_match"] += 1

        confirmed_nugget = InformationNugget(document, start, end)
        logger.info(f"Custom match: '{confirmed_nugget}'")
        confirmed_nugget[ExtractorNameSignal] = "<CUSTOM_SELECTION>"
        confirmed_nugget[LabelSignal] = attribute.name

        self._process_generated_nuggets([confirmed_nugget], interaction_callback, status_callback, statistics)

        # add other signals for this nugget
        confirmed_nugget[CachedDistanceSignal] = CachedDistanceSignal(0.0)
        # TODO: think about other signals that should be added

        # add this nugget to the document as a match and remove the document from remaining documents
        document.nuggets.append(confirmed_nugget)
        document.attribute_mappings[attribute.name] = [confirmed_nugget]
        remaining_documents = state.remaining_documents
        remaining_documents.remove(document)
        state.docs_with_added_nuggets.pop(document, None)
        attribute.confirmed_matches.append(confirmed_nugget)
        self._update_distances([confirmed_nugget], state, statistics, keep_previous_on_ties=True)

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

        generated_nuggets = self._add_generated_nuggets(
            attribute, additional_nuggets, [confirmed_nugget], state, statistics, interaction_callback, status_callback,
        )
        return [confirmed_nugget, *generated_nuggets]

    def _process_generated_nuggets(
        self, nuggets: List[InformationNugget], interaction_callback: BaseInteractionCallback,
        status_callback: BaseStatusCallback, statistics: Statistics,
    ) -> None:
        dummy_documents = []
        for nugget in nuggets:
            dummy_document = Document("dummy", nugget.document.text)
            dummy_document[SentenceStartCharsSignal] = nugget.document[SentenceStartCharsSignal]
            dummy_document.nuggets.append(nugget)
            dummy_documents.append(dummy_document)
        self._nugget_pipeline(
            DocumentBase(dummy_documents, []), interaction_callback, status_callback, statistics["nugget-pipeline"],
        )

    def _add_generated_nuggets(
        self, attribute: Attribute, spans: List[tuple[Document, int, int]],
        exemplars: List[Attribute | InformationNugget], state: AttributeMatchingState, statistics: Statistics,
        interaction_callback: BaseInteractionCallback, status_callback: BaseStatusCallback,
    ) -> List[InformationNugget]:
        statistics[attribute.name]["num_additional_nuggets"] += len(spans)
        if not spans:
            return []

        generated_nuggets = [InformationNugget(*span) for span in spans]
        logger.info(f"Found {len(generated_nuggets)} additional nuggets.")
        indices = []
        for nugget in generated_nuggets:
            nugget[LabelSignal] = attribute.name
            nugget[ExtractorNameSignal] = str(self._find_additional_nuggets)
            indices.append(len(nugget.document.nuggets))
            nugget.document.nuggets.append(nugget)
        self._process_generated_nuggets(generated_nuggets, interaction_callback, status_callback, statistics)

        distances = self._distance.compute_distances(exemplars, generated_nuggets, statistics["distance"]).min(axis=0)
        pending = {id(document) for document in state.remaining_documents}
        for nugget, index, distance in zip(generated_nuggets, indices, distances):
            nugget[CachedDistanceSignal] = distance
            document = nugget.document
            if id(document) in pending:
                current_guess = document.nuggets[document[CurrentMatchIndexSignal]]
                improvement = current_guess[CachedDistanceSignal] - distance
                if improvement > 0:
                    document[CurrentMatchIndexSignal] = index
                    state.docs_with_added_nuggets[document] = improvement
        return generated_nuggets

    @staticmethod
    def _validated_confirmations(
        feedback: dict, remaining_documents: List[Document], displayed: tuple[InformationNugget, ...],
    ) -> List[InformationNugget]:
        is_batch = feedback["message"] == "multi-match"
        requested = feedback.get("nuggets", []) if is_batch else [feedback["nugget"]]
        pending = {id(document) for document in remaining_documents}
        displayed_ids = {id(nugget) for nugget in displayed}
        confirmed = {}
        for nugget in requested:
            document = nugget.document
            if (id(document) not in pending
                    or not any(candidate is nugget for candidate in document.nuggets)
                    or (is_batch and id(nugget) not in displayed_ids)):
                logger.warning("Ignoring confirmation containing a stale or unavailable nugget.")
                return []
            confirmed.setdefault(id(document), nugget)
        return list(confirmed.values())

    def _on_confirm(
        self, attribute: Attribute, confirmed: List[InformationNugget], from_ranked_list: bool,
        statistics: Statistics, state: AttributeMatchingState,
        feedback_nuggets: tuple[InformationNugget, ...], old_distances: tuple[float, ...], legacy_replay: bool,
    ) -> None:
        """Apply one or more confirmations and rescore pending documents.

        Confirmations from the ranked list can raise the acceptance threshold.
        Legacy replay preserves the original match-index handling and tie-breaking.

        :param attribute: Attribute being matched.
        :type attribute: Attribute
        :param confirmed: Nuggets accepted in this round, with one nugget per confirmed document.
        :type confirmed: List[InformationNugget]
        :param from_ranked_list: Whether to consider the confirmations for ranked-list threshold adjustment.
        :type from_ranked_list: bool
        :param statistics: Statistics updated with the confirmations and any threshold changes.
        :type statistics: Statistics
        :param state: Current matching state for the attribute.
        :type state: AttributeMatchingState
        :param feedback_nuggets: Nuggets in the order shown for this round.
        :type feedback_nuggets: tuple[InformationNugget, ...]
        :param old_distances: Distances for those nuggets before feedback was applied.
        :type old_distances: tuple[float, ...]
        :param legacy_replay: Whether to use the match-index handling and tie-breaking of version 1 sessions.
        :type legacy_replay: bool
        """
        for nugget in confirmed:
            document = nugget.document
            state.remaining_documents.remove(document)
            state.docs_with_added_nuggets.pop(document, None)
            document.attribute_mappings[attribute.name] = [nugget]
            if not legacy_replay:
                document[CurrentMatchIndexSignal] = next(
                    index for index, candidate in enumerate(document.nuggets) if candidate is nugget
                )
        attribute.confirmed_matches.extend(confirmed)
        statistics[attribute.name]["num_confirmed_match"] += len(confirmed)

        self._update_distances(confirmed, state, statistics, keep_previous_on_ties=legacy_replay)

        if self._adjust_threshold and from_ranked_list:
            ranked_indices = {id(nugget): index for index, nugget in enumerate(feedback_nuggets)}
            for nugget in sorted(confirmed, key=lambda nugget: ranked_indices.get(id(nugget), -1)):
                index = ranked_indices.get(id(nugget))
                if index is None or nugget[CachedDistanceSignal] <= state.max_distance:
                    continue
                threshold = max(
                    (candidate[CachedDistanceSignal] for candidate, distance in
                     zip(feedback_nuggets[index + 1:], old_distances[index + 1:]) if distance > state.max_distance),
                    default=state.max_distance,
                )
                if threshold > state.max_distance:
                    state.max_distance = threshold
                    attribute[CurrentThresholdSignal] = threshold
                    statistics[attribute.name]["max_distances"].append(threshold)

    def _update_distances(
        self, confirmed: List[InformationNugget], state: AttributeMatchingState, statistics: Statistics,
        *, keep_previous_on_ties: bool,
    ) -> None:
        for document in state.remaining_documents:
            distances = self._distance.compute_distances(
                confirmed, document.nuggets, statistics["distance"]
            ).min(axis=0)
            for candidate, distance in zip(document.nuggets, distances):
                if not state.confirmed_nuggets or distance < candidate[CachedDistanceSignal]:
                    candidate[CachedDistanceSignal] = distance
            best_index = document[CurrentMatchIndexSignal] if keep_previous_on_ties else 0
            for index, candidate in enumerate(document.nuggets):
                if candidate[CachedDistanceSignal] < document.nuggets[best_index][CachedDistanceSignal]:
                    best_index = index
            document[CurrentMatchIndexSignal] = best_index
        state.confirmed_nuggets.extend(confirmed)

    @staticmethod
    def _feedback_updates(
        guesses: tuple[InformationNugget, ...], displayed_reasons: dict[Document, AddedReason],
        state: AttributeMatchingState, previous_round: FeedbackRound | None,
    ) -> NuggetUpdatesContext:
        old_displayed = previous_round.displayed_nuggets if previous_round is not None else set()
        old_distances = previous_round.distances if previous_round is not None else {}
        new_nugget_contexts = []
        for document, reason in displayed_reasons.items():
            nugget = document.nuggets[document[CurrentMatchIndexSignal]]
            if id(nugget) not in old_displayed:
                new_nugget_contexts.append(NewlyAddedNuggetContext(
                    nugget, old_distances.get(id(nugget)), nugget[CachedDistanceSignal], reason,
                ))

        changes = {}
        if previous_round is not None:
            for document in state.remaining_documents:
                old_guess = previous_round.pending_guesses[id(document)]
                new_guess = document.nuggets[document[CurrentMatchIndexSignal]]
                if old_guess is not new_guess:
                    _, count = changes.get(new_guess.text, (None, 0))
                    changes[new_guess.text] = (old_guess.text, count + 1)
        best_match_updates = [
            BestMatchUpdate(old_text, new_text, count) for new_text, (old_text, count) in changes.items()
        ]

        threshold_updates = {}
        for nugget in guesses:
            distance = nugget[CachedDistanceSignal]
            old_distance = old_distances.get(id(nugget), distance)
            old_position = None
            if previous_round is not None:
                old_position = (
                    ThresholdPosition.ABOVE if old_distance > previous_round.threshold else ThresholdPosition.BELOW
                )
            position = ThresholdPosition.ABOVE if distance > state.max_distance else ThresholdPosition.BELOW
            if old_position != position:
                key = (nugget.text, old_position, position)
                previous_update = threshold_updates.get(key)
                count = previous_update.count + 1 if previous_update is not None else 1
                threshold_updates[key] = ThresholdPositionUpdate(
                    nugget.text, old_position, position, old_distances.get(id(nugget)), distance, count,
                )

        return NuggetUpdatesContext(new_nugget_contexts, best_match_updates, list(threshold_updates.values()))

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
