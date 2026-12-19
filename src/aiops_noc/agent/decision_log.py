"""Append-only, hash-chained decision log.

Every step the agent takes is written here before it takes effect: the signals it saw, each tool
call and result, each model request and reply (with token counts), the hypotheses, the proposal,
every approval or rejection, and every command executed. Each record carries the hash of the one
before, so a deleted or edited record breaks the chain and ``verify`` reports where.

The log is what makes the agent auditable ("why did it restart snmpd on agg4 at 03:12?") and
replayable: ``replay.py`` re-runs an incident from the recorded tool results and model replies and
checks it reaches the same decision.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

GENESIS = "0" * 64


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class LogRecord:
    seq: int
    incident_id: str
    kind: str
    payload: dict[str, Any]
    at: str
    prev_hash: str
    hash: str

    def to_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


class LogStore(Protocol):
    def write(self, record: LogRecord) -> None: ...
    def read(self, incident_id: str | None = None) -> list[LogRecord]: ...


class MemoryStore:
    def __init__(self) -> None:
        self.records: list[LogRecord] = []

    def write(self, record: LogRecord) -> None:
        self.records.append(record)

    def read(self, incident_id: str | None = None) -> list[LogRecord]:
        return [r for r in self.records if incident_id is None or r.incident_id == incident_id]


class JsonlStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, record: LogRecord) -> None:
        with self.path.open("a") as fh:
            fh.write(canonical(record.to_dict()) + "\n")

    def read(self, incident_id: str | None = None) -> list[LogRecord]:
        if not self.path.exists():
            return []
        out = [LogRecord(**json.loads(line)) for line in self.path.read_text().splitlines() if line.strip()]
        return [r for r in out if incident_id is None or r.incident_id == incident_id]


def record_hash(seq: int, incident_id: str, kind: str, payload: dict[str, Any], at: str, prev: str) -> str:
    return sha256(
        prev + canonical({"seq": seq, "incident_id": incident_id, "kind": kind, "payload": payload, "at": at})
    )


class DecisionLog:
    def __init__(self, store: LogStore | None = None, clock: Any = None) -> None:
        self.store = store or MemoryStore()
        self.clock = clock or (lambda: datetime.now(UTC).isoformat())
        existing = self.store.read()
        self._seq = existing[-1].seq if existing else 0
        self._last = existing[-1].hash if existing else GENESIS

    def append(self, incident_id: str, kind: str, payload: dict[str, Any]) -> LogRecord:
        self._seq += 1
        at = self.clock()
        safe = json.loads(canonical(payload))
        h = record_hash(self._seq, incident_id, kind, safe, at, self._last)
        rec = LogRecord(self._seq, incident_id, kind, safe, at, self._last, h)
        self.store.write(rec)
        self._last = h
        return rec

    def records(self, incident_id: str | None = None) -> list[LogRecord]:
        return self.store.read(incident_id)


def verify(records: Iterable[LogRecord]) -> tuple[bool, str]:
    prev = GENESIS
    for r in records:
        if r.prev_hash != prev:
            return False, f"chain broken before seq {r.seq}"
        if record_hash(r.seq, r.incident_id, r.kind, r.payload, r.at, r.prev_hash) != r.hash:
            return False, f"record {r.seq} was modified"
        prev = r.hash
    return True, "chain intact"
