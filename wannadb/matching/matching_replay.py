"""Rebuild a matching session from its starting snapshot and surviving feedback."""

import json
from dataclasses import dataclass

from wannadb.data.data import DocumentBase
from wannadb.event_logger import MatchingEventLogger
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
    def __init__(
        self, event_logger: MatchingEventLogger | None = None, *, matcher: RankingBasedMatcher | None = None
    ) -> None:
        self.event_logger = event_logger or MatchingEventLogger()
        self.matcher = matcher

    def replay(self, session_id: str, *, status_callback: BaseStatusCallback | None = None) -> ReplayResult:
        session = self.event_logger.open_session(session_id)
        document_base, config = session.load_baseline()
        matcher = self.matcher
        if matcher is None:
            # Import the built-in nugget pipeline elements so their configurations can be restored.
            from wannadb.preprocessing import embedding, label_paraphrasing, normalization, other_processing  # noqa: F401

            matcher = RankingBasedMatcher.from_config(config)
        if json.dumps(matcher.to_config(), sort_keys=True) != json.dumps(config, sort_keys=True):
            raise ValueError(f"Matcher configuration differs from matching session {session.id}")

        statistics = Statistics()
        unresolved = matcher._run_matching(
            document_base, EmptyInteractionCallback(), status_callback or EmptyStatusCallback(),
            statistics, session, replay=True,
        )
        return ReplayResult(document_base, statistics, unresolved)

    def history(self, session_id: str) -> list[dict]:
        return self.event_logger.open_session(session_id).history()

    def revert_event(self, session_id: str, event_id: str) -> None:
        self.event_logger.open_session(session_id).revert_event(event_id)
