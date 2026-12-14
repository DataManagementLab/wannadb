import tempfile
import unittest

import numpy as np

from wannadb.configuration import Pipeline
from wannadb.data.data import Attribute, Document, DocumentBase, InformationNugget
from wannadb.data.signals import CachedContextSentenceSignal, ExtractorNameSignal, LabelEmbeddingSignal, SentenceStartCharsSignal
from wannadb.event_logger import MatchingEventLogger, REVERTIBLE_ACTIONS
from wannadb.interaction import InteractionCallback
from wannadb.matching.custom_match_extraction import DummyCustomMatchExtractor
from wannadb.matching.distance import BaseDistance, SignalsMeanDistance
from wannadb.matching.matching import RankingBasedMatcher
from wannadb.matching.matching_replay import RankingBasedMatchingReplayer
from wannadb.statistics import Statistics
from wannadb.status import EmptyStatusCallback


class FixtureDistance(BaseDistance):
    def __init__(self, distances):
        self.distances = distances

    def compute_distance(self, source, target, statistics):
        source_key = source.name if isinstance(source, Attribute) else self._key(source)
        return self.distances.get((source_key, self._key(target)), 0.9)

    def to_config(self):
        distances = [(source, target, distance) for (source, target), distance in self.distances.items()]
        return {"identifier": self.identifier, "distances": sorted(distances, key=repr)}

    @staticmethod
    def _key(nugget):
        return (nugget.document.name, nugget.start_char)


class FixtureExtractor(DummyCustomMatchExtractor):
    identifier = "FixtureExtractor"

    def __call__(self, nugget, documents):
        assert documents
        return [(document, 1, 2) for document in documents if document.name == "B"]

    def perform_time_keeping(self, *args):
        pass


def make_base(names="ABC", attributes=("value",)):
    base = DocumentBase([Document(name, "xyz") for name in names], [Attribute(name) for name in attributes])
    for document in base.documents:
        document[SentenceStartCharsSignal] = [0]
        nugget = InformationNugget(document, 0, 1)
        nugget[CachedContextSentenceSignal] = {"text": "xyz", "start_char": 0, "end_char": 1}
        document.nuggets.append(nugget)
    return base


def make_matcher(distance, event_logger=None, **options):
    config = {
        "distance": distance,
        "max_num_feedback": 10,
        "len_ranked_list": 10,
        "max_distance": 0.5,
        "num_random_docs": 0,
        "sampling_mode": "MOST_UNCERTAIN",
        "adjust_threshold": False,
        "nugget_pipeline": Pipeline([]),
        "find_additional_nuggets": DummyCustomMatchExtractor(),
        "event_logger": event_logger,
    }
    return RankingBasedMatcher(**(config | options))


def run_matching(matcher, base, *actions, skip=()):
    actions = iter(actions)
    documents = {document.name: document for document in base.documents}

    def feedback(_identifier, prompt):
        if "do-attribute-request" in prompt:
            return {"do-attribute": prompt["attribute"].name not in skip}
        event = next(actions, ("stop-interactive-matching",))
        if event[0] == "stop-interactive-matching":
            return {"message": event[0]}
        action, name, index = event
        document = documents[name]
        if action == "custom-match":
            return {"message": action, "document": document, "start": index, "end": index + 1}
        return {"message": action, "nugget": document.nuggets[index], "not-a-match": None}

    statistics = Statistics()
    matcher(base, InteractionCallback(feedback), EmptyStatusCallback(), statistics)
    return statistics


class MatchingReplayTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.logger = MatchingEventLogger(self.directory.name)

    def feedback_ids(self, replayer, session_id):
        return [
            row["id"] for row in replayer.history(session_id) if row["action"] in REVERTIBLE_ACTIONS
        ]

    def test_full_replay_reproduces_inferred_cells_threshold_and_attribute_choices(self):
        base = make_base(attributes=("value", "prior", "skipped"))
        base.documents[0].attribute_mappings["prior"] = [base.documents[0].nuggets[0]]
        distances = FixtureDistance({
            ("value", ("A", 0)): 0.4,
            ("value", ("B", 0)): 0.3,
            ("value", ("C", 0)): 0.2,
        })
        matcher = make_matcher(distances, self.logger, adjust_threshold=True)
        stats = run_matching(matcher, base, ("no-match-in-document", "B", 0), skip=("skipped",))
        session_id = stats["matching_session_id"]
        log = MatchingEventLogger(self.directory.name)
        replayer = RankingBasedMatchingReplayer(log, matcher=matcher)
        result = replayer.replay(session_id)

        self.assertEqual(result.document_base.to_table_dict(kind="text"), base.to_table_dict(kind="text"))
        self.assertEqual(stats["value"]["max_distances"], [0.5, 0.4])
        self.assertEqual(result.statistics["value"]["max_distances"], stats["value"]["max_distances"])
        self.assertEqual(result.unresolved_feedback, [])
        baseline, _ = log.open_session(session_id).load_baseline()
        self.assertEqual(baseline.get_column_for_attribute("value"), [None, None, None])
        self.assertEqual(baseline.documents[0].attribute_mappings["prior"][0].text, "x")
        self.assertEqual(baseline.documents[0].nuggets[0][CachedContextSentenceSignal]["text"], "xyz")

        replayer.revert_event(session_id, self.feedback_ids(replayer, session_id)[0])
        undone = replayer.replay(session_id)
        self.assertEqual(undone.statistics["value"]["max_distances"], [0.5])
        self.assertEqual(undone.document_base.to_table_dict(kind="text")["value"], [["x"], ["x"], ["x"]])

    def test_revert_positive_matches_a_fresh_run_without_its_distance_contribution(self):
        base = make_base()
        distances = FixtureDistance({
            (("A", 0), ("B", 0)): 0.8,
            (("A", 0), ("C", 0)): 0.1,
            (("B", 0), ("C", 0)): 0.9,
        })
        matcher = make_matcher(distances, self.logger)
        stats = run_matching(matcher, base, ("is-match", "A", 0), ("is-match", "B", 0))
        self.assertEqual(base.to_table_dict(kind="text")["value"], [["x"], ["x"], ["x"]])
        session_id = stats["matching_session_id"]
        replayer = RankingBasedMatchingReplayer(self.logger, matcher=matcher)
        first_event, _ = self.feedback_ids(replayer, session_id)
        with self.assertRaisesRegex(ValueError, "Unknown feedback event"):
            replayer.revert_event(session_id, "missing")
        replayer.revert_event(session_id, first_event)
        replayer.revert_event(session_id, first_event)

        fresh = make_base()
        run_matching(make_matcher(distances), fresh, ("is-match", "B", 0))
        result = replayer.replay(session_id)
        self.assertEqual(result.document_base.to_table_dict(kind="text"), fresh.to_table_dict(kind="text"))
        self.assertEqual(result.document_base.to_table_dict(kind="text")["value"], [[], ["x"], []])
        self.assertEqual(result.unresolved_feedback, [])
        self.assertEqual(sum(event["action"] == "revert-event" for event in replayer.history(session_id)), 1)

    def test_revert_custom_span_removes_generated_nuggets_and_reports_dependent_feedback(self):
        base = make_base(attributes=("value", "next"))
        distances = FixtureDistance({(("A", 1), ("B", 1)): 0.1})
        matcher = make_matcher(distances, self.logger, find_additional_nuggets=FixtureExtractor())
        stats = run_matching(
            matcher, base, ("custom-match", "A", 1), ("is-match", "B", 1), ("stop-interactive-matching",),
            ("is-match", "B", 1), ("is-match", "C", 0),
        )
        session_id = stats["matching_session_id"]
        replayer = RankingBasedMatchingReplayer(self.logger, matcher=matcher)
        original = replayer.replay(session_id)
        self.assertEqual(original.document_base.to_bson(), base.to_bson())
        self.assertEqual(original.unresolved_feedback, [])

        custom_id, dependent_id, cross_attribute_id, _ = self.feedback_ids(replayer, session_id)
        replayer.revert_event(session_id, custom_id)
        undone = replayer.replay(session_id)
        self.assertEqual([[n.start_char for n in doc.nuggets] for doc in undone.document_base.documents], [[0], [0], [0]])
        self.assertEqual([item["event_id"] for item in undone.unresolved_feedback], [dependent_id, cross_attribute_id])
        self.assertEqual(undone.document_base.to_table_dict(kind="text")["next"], [[], [], ["x"]])

    def test_final_document_custom_selection_does_not_run_empty_generalization(self):
        base = make_base("A")
        matcher = make_matcher(FixtureDistance({}), self.logger, find_additional_nuggets=FixtureExtractor())
        session_id = run_matching(matcher, base, ("custom-match", "A", 1))["matching_session_id"]
        result = RankingBasedMatchingReplayer(self.logger, matcher=matcher).replay(session_id)

        self.assertEqual(result.document_base.to_table_dict(kind="text")["value"], [["y"]])
        self.assertEqual(result.unresolved_feedback, [])

    def test_identical_spans_resolve_to_the_original_nugget(self):
        base = make_base("A")
        document = base.documents[0]
        second = InformationNugget(document, 0, 1)
        second[ExtractorNameSignal] = "second extractor"
        document.nuggets.append(second)

        matcher = make_matcher(FixtureDistance({}), self.logger)
        session_id = run_matching(matcher, base, ("is-match", "A", 1))["matching_session_id"]
        replay = RankingBasedMatchingReplayer(self.logger, matcher=matcher).replay(session_id)
        document = replay.document_base.documents[0]
        self.assertIs(document.attribute_mappings["value"][0], document.nuggets[1])

    def test_builtin_configuration_and_random_sampling_replay(self):
        base = make_base("ABCDE")
        base.attributes[0][LabelEmbeddingSignal] = np.array([1.0, 0.0])
        for number, nugget in enumerate(base.nuggets):
            nugget[LabelEmbeddingSignal] = np.array([1.0, number])
        matcher = make_matcher(
            SignalsMeanDistance([]), self.logger, sampling_mode="MOST_UNCERTAIN_WITH_RANDOMS",
            len_ranked_list=3, num_random_docs=1, adjust_threshold=True, store_best_guesses=True,
        )
        stats = run_matching(matcher, base, ("no-match-in-document", "A", 0), ("is-match", "C", 0))
        replayer = RankingBasedMatchingReplayer(MatchingEventLogger(self.directory.name))
        result = replayer.replay(stats["matching_session_id"])
        self.assertEqual(result.document_base.to_bson(), base.to_bson())
        self.assertEqual(result.statistics["value"]["best_guesses"], stats["value"]["best_guesses"])

        other = make_base("ABCDE")
        other.attributes[0][LabelEmbeddingSignal] = base.attributes[0][LabelEmbeddingSignal]
        for target, source in zip(other.nuggets, base.nuggets):
            target[LabelEmbeddingSignal] = source[LabelEmbeddingSignal]
        self.assertNotEqual(run_matching(matcher, other)["matching_session_id"], stats["matching_session_id"])


if __name__ == "__main__":
    unittest.main()
