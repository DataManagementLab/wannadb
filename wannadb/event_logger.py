"""Persistent sessions for interactive table matching."""

import json
import os
import sqlite3
from collections import Counter, defaultdict, deque
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import UUID, uuid4

from wannadb.data.data import Attribute, Document, DocumentBase, InformationNugget


EVENT_DIRECTORY = "event_logs"
SESSION_VERSION = 2
REVERTIBLE_ACTIONS = {"is-match", "multi-match", "no-match-in-document", "custom-match"}


def reverted_feedback_ids(events: list[dict]) -> set[str]:
    return {event["reverts"] for event in events if event["action"] == "revert-event"}


class MatchingSession:
    """An immutable starting snapshot and an ordered, append-only event history."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.id = path.stem
        self.version = SESSION_VERSION

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=rw", uri=True)) as connection:
            with connection:
                yield connection

    @classmethod
    def create(cls, directory: Path, snapshot: bytes, config: dict) -> "MatchingSession":
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        session = cls(directory / f"{uuid4()}.sqlite3")
        os.close(os.open(session.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        try:
            with session._connect() as connection:
                connection.execute("BEGIN")
                connection.execute("CREATE TABLE baseline (version INTEGER, snapshot BLOB, config TEXT)")
                connection.execute("CREATE TABLE events (sequence INTEGER PRIMARY KEY, payload TEXT)")
                connection.execute(
                    "INSERT INTO baseline VALUES (?, ?, ?)", (SESSION_VERSION, snapshot, json.dumps(config))
                )
        except Exception:
            session.path.unlink()
            raise
        return session

    def load_baseline(self) -> tuple[DocumentBase, dict]:
        with self._connect() as connection:
            version, snapshot, config = connection.execute(
                "SELECT version, snapshot, config FROM baseline"
            ).fetchone()
        if version not in (1, SESSION_VERSION):
            raise ValueError(f"Unsupported matching session version {version}")
        self.version = version
        return DocumentBase.from_bson(snapshot), json.loads(config)

    def history(self) -> list[dict]:
        with self._connect() as connection:
            return self._history(connection)

    @staticmethod
    def _history(connection: sqlite3.Connection) -> list[dict]:
        return [json.loads(payload) for payload, in connection.execute("SELECT payload FROM events ORDER BY sequence")]

    def _append(self, event: dict) -> None:
        with self._connect() as connection:
            self._insert_event(connection, event)

    @staticmethod
    def _insert_event(connection: sqlite3.Connection, event: dict) -> None:
        connection.execute("INSERT INTO events (payload) VALUES (?)", (json.dumps(event),))

    def revert_event(self, event_id: str) -> None:
        """Exclude an applied feedback decision from subsequent replays."""
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            events = self._history(connection)
            if not any(event.get("id") == event_id and event["action"] in REVERTIBLE_ACTIONS for event in events):
                raise ValueError(f"Unknown feedback event {event_id!r} in session {self.id}")
            if not any(event.get("reverts") == event_id for event in events):
                self._insert_event(connection, {"action": "revert-event", "reverts": event_id})


class MatchingEventLogger:
    """Create and reopen sessions in a configurable local directory."""

    def __init__(self, directory: str | Path = EVENT_DIRECTORY) -> None:
        self.directory = Path(directory).resolve()

    def start_session(
        self, document_base: DocumentBase, config: dict, snapshot_signals: set[str]
    ) -> MatchingSession:
        snapshot = document_base.to_bson(additional_signal_identifiers=snapshot_signals)
        return MatchingSession.create(self.directory, snapshot, config)

    def open_session(self, session_id: str) -> MatchingSession:
        session_id = str(UUID(session_id))
        path = self.directory / f"{session_id}.sqlite3"
        if not path.is_file():
            raise FileNotFoundError(f"Matching session {session_id} was not found in {self.directory}")
        return MatchingSession(path)


class NuggetReferences:
    """Resolve candidates by where they came from, including identical spans."""

    def __init__(self, document_base: DocumentBase) -> None:
        self._by_object: dict[int, tuple] = {}
        self._by_reference: dict[tuple, InformationNugget] = {}
        self.add("baseline", document_base.nuggets)

    def add(self, origin: str, nuggets: list[InformationNugget]) -> None:
        occurrences = Counter()
        for nugget in nuggets:
            span = (nugget.document.name, int(nugget.start_char), int(nugget.end_char))
            reference = (origin, *span, occurrences[span])
            occurrences[span] += 1
            self._by_object[id(nugget)] = reference
            self._by_reference[reference] = nugget

    def reference(self, nugget: InformationNugget | None) -> tuple | None:
        return self._by_object[id(nugget)] if nugget is not None else None

    def resolve(self, reference: list | None) -> InformationNugget | None:
        return self._by_reference.get(tuple(reference)) if reference is not None else None


class MatchingHistory:
    """Encode live feedback and resolve retained decisions during replay."""

    def __init__(
        self,
        session: MatchingSession,
        document_base: DocumentBase,
        replay_events: list[dict] | None = None,
        *,
        undo_additional_extraction: bool = True,
    ) -> None:
        self.session = session
        self.replaying = replay_events is not None
        self.references = NuggetReferences(document_base)
        self.unresolved: list[dict] = []
        self.custom_extractions: dict[str, list[list]] = {}
        self._documents = {document.name: document for document in document_base.documents}
        self._selected_attributes: dict[str, bool] = {}
        self._feedback: dict[str, deque[dict]] = defaultdict(deque)
        if replay_events is None:
            return

        reverted = reverted_feedback_ids(replay_events)
        for event in replay_events:
            action = event["action"]
            if action == "select-attribute":
                self._selected_attributes[event["attribute"]] = event["selected"]
            elif action != "revert-event":
                if event["id"] not in reverted:
                    self._feedback[event["attribute"]].append(event)
                elif action == "custom-match" and not undo_additional_extraction and event["additional_nuggets"]:
                    self._feedback[event["attribute"]].append(event | {"action": "retain-additional-nuggets"})

    def select_attribute(self, attribute: Attribute, selected: bool) -> None:
        self.session._append({"action": "select-attribute", "attribute": attribute.name, "selected": selected})

    def selected_attribute(self, attribute: Attribute) -> bool:
        return self._selected_attributes.get(attribute.name, False)

    def encode_feedback(self, attribute: Attribute, feedback: dict, ranked_nuggets: tuple) -> dict:
        action = feedback["message"]
        event = {
            "id": str(uuid4()),
            "action": action,
            "attribute": attribute.name,
            "ranked_nuggets": [self.references.reference(nugget) for nugget in ranked_nuggets],
        }
        if action == "custom-match":
            event.update(document=feedback["document"].name, start=int(feedback["start"]), end=int(feedback["end"]))
        elif action == "multi-match":
            event["nuggets"] = [self.references.reference(nugget) for nugget in feedback["nuggets"]]
        elif action in {"is-match", "no-match-in-document"}:
            event.update(
                document=feedback["nugget"].document.name,
                nugget=self.references.reference(feedback["nugget"]),
                not_a_match=self.references.reference(feedback.get("not-a-match")),
            )
        return event

    def next_feedback(self, attribute: Attribute, remaining_documents: list[Document]) -> tuple:
        documents = {document.name: document for document in remaining_documents}
        events = self._feedback[attribute.name]
        while events:
            event = events.popleft()
            action = event["action"]
            if action in {"stop-interactive-matching", "skip-round"}:
                return event, {"message": action}
            if action == "multi-match":
                nuggets = [self.references.resolve(reference) for reference in event["nuggets"]]
                if not all(nugget is not None and nugget.document.name in documents for nugget in nuggets):
                    self._mark_unresolved(event, "a nugget in the bulk confirmation is no longer available")
                    continue
                return event, {"message": action, "nuggets": nuggets}
            if action == "retain-additional-nuggets":
                spans = [(self._documents[name], start, end) for name, start, end in event["additional_nuggets"]]
                return event, {"message": action, "spans": spans}
            document = documents.get(event["document"])
            if document is None:
                self._mark_unresolved(event, "document is no longer available for matching")
                continue
            if action == "custom-match":
                return event, {"message": action, "document": document, "start": event["start"], "end": event["end"]}
            nugget = self.references.resolve(event["nugget"])
            if action == "is-match" and nugget is None:
                self._mark_unresolved(event, "confirmed nugget no longer exists")
                continue
            return event, {
                "message": action,
                "document": document,
                "nugget": nugget,
                # Only presence matters for whether this was an alternate choice in the ranked list.
                "not-a-match": event["not_a_match"],
            }
        return None, None

    def applied(self, event: dict, new_nuggets: list[InformationNugget]) -> None:
        self.references.add(event["id"], new_nuggets)
        if event["action"] == "custom-match":
            # The first nugget is the manually selected span. The rest were extracted automatically.
            spans = [
                [nugget.document.name, int(nugget.start_char), int(nugget.end_char)]
                for nugget in new_nuggets[1:]
            ]
            if self.replaying:
                self.custom_extractions[event["id"]] = spans
            else:
                event["additional_nuggets"] = spans
        if not self.replaying:
            self.session._append(event)

    def finish_replay(self) -> list[dict]:
        for events in self._feedback.values():
            for event in events:
                if event["action"] in REVERTIBLE_ACTIONS:
                    self._mark_unresolved(event, "matching ended before the decision could be applied")
        return self.unresolved

    def _mark_unresolved(self, event: dict, reason: str) -> None:
        unresolved = {
            "event_id": event["id"],
            "attribute": event["attribute"],
            "reason": reason,
        }
        if event["action"] == "multi-match":
            unresolved["documents"] = [reference[1] for reference in event["nuggets"]]
        else:
            unresolved["document"] = event["document"]
        self.unresolved.append(unresolved)
