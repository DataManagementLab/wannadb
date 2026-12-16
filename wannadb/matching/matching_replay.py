"""Rebuild a matching session from its starting snapshot and surviving feedback."""

import json
from dataclasses import dataclass

from wannadb.data.data import DocumentBase
from wannadb.event_logger import MatchingEventLogger, MatchingHistory, reverted_feedback_ids
from wannadb.interaction import EmptyInteractionCallback
from wannadb.matching.matching import RankingBasedMatcher
from wannadb.statistics import Statistics
from wannadb.status import BaseStatusCallback, EmptyStatusCallback


@dataclass
class ReplayResult:
    document_base: DocumentBase
    statistics: Statistics
    unresolved_feedback: list[dict]


class RankingBasedMatchingReplayer:
    """Replay feedback, optionally keeping automatic extractions from reverted custom matches."""

    def __init__(
        self,
        event_logger: MatchingEventLogger | None = None,
        *,
        matcher: RankingBasedMatcher | None = None,
        undo_additional_extraction: bool = False,
    ) -> None:
        self.event_logger = event_logger or MatchingEventLogger()
        self.matcher = matcher
        self.undo_additional_extraction = undo_additional_extraction

    def replay(self, session_id: str, *, status_callback: BaseStatusCallback | None = None) -> ReplayResult:
        session = self.event_logger.open_session(session_id)
        document_base, config = session.load_baseline()
        matcher = self.matcher
        if matcher is None:
            # Import the built-in nugget pipeline elements so their configurations can be restored.
            from wannadb.preprocessing import (  # noqa: F401
                dimension_reduction, embedding, label_paraphrasing, normalization, other_processing,
            )

            matcher = RankingBasedMatcher.from_config(config)
        if json.dumps(matcher.to_config(), sort_keys=True) != json.dumps(config, sort_keys=True):
            raise ValueError(f"Matcher configuration differs from matching session {session.id}")

        events = session.history()
        status = status_callback or EmptyStatusCallback()
        interaction = EmptyInteractionCallback()
        if not self.undo_additional_extraction:
            reverted = reverted_feedback_ids(events)
            legacy_custom_events = [
                event for event in events
                if event["action"] == "custom-match" and event["id"] in reverted and "additional_nuggets" not in event
            ]
            if legacy_custom_events:
                # Earlier sessions only recorded the selected span. Reconstruct their extraction
                # results in the original sequence before applying any reverts.
                original_events = [event for event in events if event["action"] != "revert-event"]
                original = MatchingHistory(session, document_base, original_events)
                matcher._run_matching(document_base, interaction, status, Statistics(), original)
                for event in legacy_custom_events:
                    if event["id"] not in original.custom_extractions:
                        raise ValueError(f"Could not reconstruct automatic extractions for event {event['id']}")
                    event["additional_nuggets"] = original.custom_extractions[event["id"]]
                del original
                document_base, _ = session.load_baseline()

        history = MatchingHistory(
            session, document_base, events, undo_additional_extraction=self.undo_additional_extraction,
        )
        statistics = Statistics()
        unresolved = matcher._run_matching(document_base, interaction, status, statistics, history)
        return ReplayResult(document_base, statistics, unresolved)

    def history(self, session_id: str) -> list[dict]:
        return self.event_logger.open_session(session_id).history()

    def revert_event(self, session_id: str, event_id: str) -> None:
        self.event_logger.open_session(session_id).revert_event(event_id)
