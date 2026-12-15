"""Persistent strategy gates for a single-host deployment, independent of Django."""

import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

type Color = Literal["blue", "green"]
type Action = Literal["configure", "halt", "resume"]
_APPLICATION = 0x4E545246  # NTRF


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    reason: str
    color: Color | None
    revision: int


@dataclass(frozen=True, slots=True)
class Change:
    revision: int
    ts_ns: int
    action: Action
    actor: str
    reason: str
    strategy: str | None
    enabled: bool | None
    active: Color | None
    canary_bps: int | None


def _label(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable() or len(value) > 256:
        raise ValueError("invalid_label")
    return value


def bucket(strategy: str, subject: str) -> int:
    """An account keeps its cohort across processes and increasing percentages."""
    key = (_label(strategy) + "\0" + _label(subject)).encode()
    return int.from_bytes(sha256(key).digest()[:8], "big") % 10_000


class RolloutStore:
    """Each audit row is the actual change. No separate mutable cache of decisions."""

    def __init__(self, path: str | Path) -> None:
        if str(path) in ("", ":memory:"):
            raise ValueError("persistent_path_required")
        self._path = Path(path).resolve()
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            app = db.execute("PRAGMA application_id").fetchone()[0]
            if app != _APPLICATION:
                if app or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    raise ValueError("wrong_rollout_database")
                db.execute(f"PRAGMA application_id = {_APPLICATION}")
                db.execute("""CREATE TABLE changes (
                    revision INTEGER PRIMARY KEY, ts_ns INTEGER NOT NULL, action TEXT NOT NULL,
                    actor TEXT NOT NULL, reason TEXT NOT NULL, strategy TEXT, enabled INTEGER,
                    active TEXT, canary_bps INTEGER
                )""")
                db.execute("CREATE INDEX strategy_revision ON changes(strategy, revision)")

    def _open(self) -> sqlite3.Connection:
        # Never recreate a missing file while evaluating orders.
        return sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True)

    @staticmethod
    def _revision(db: sqlite3.Connection) -> int:
        return int(db.execute("SELECT coalesce(max(revision),0) FROM changes").fetchone()[0])

    def _record(
        self,
        action: Action,
        actor: str,
        reason: str,
        expected_revision: int | None,
        strategy: str | None = None,
        enabled: bool | None = None,
        active: Color | None = None,
        canary_bps: int | None = None,
    ) -> int:
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = self._revision(db)
            if expected_revision is not None and (type(expected_revision) is not int or expected_revision != current):
                raise ValueError("stale_revision")
            db.execute(
                "INSERT INTO changes VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    current + 1,
                    time.time_ns(),
                    action,
                    _label(actor),
                    _label(reason),
                    strategy,
                    enabled,
                    active,
                    canary_bps,
                ),
            )
            return current + 1

    def configure(
        self,
        strategy: str,
        *,
        enabled: bool,
        active: Color = "blue",
        canary_bps: int = 0,
        actor: str,
        reason: str,
        expected_revision: int | None = None,
    ) -> int:
        if type(enabled) is not bool or active not in ("blue", "green"):
            raise ValueError("invalid_rollout")
        if type(canary_bps) is not int or not 0 <= canary_bps <= 10_000:
            raise ValueError("invalid_canary_bps")
        return self._record(
            "configure", actor, reason, expected_revision, _label(strategy), enabled, active, canary_bps
        )

    def halt(self, *, actor: str, reason: str, expected_revision: int | None = None) -> int:
        return self._record("halt", actor, reason, expected_revision)

    def resume(self, *, actor: str, reason: str, expected_revision: int | None = None) -> int:
        return self._record("resume", actor, reason, expected_revision)

    def history(self) -> list[Change]:
        with closing(self._open()) as db:
            return [
                Change(rev, ts, action, actor, reason, strategy, None if enabled is None else bool(enabled), color, bps)
                for rev, ts, action, actor, reason, strategy, enabled, color, bps in db.execute(
                    "SELECT * FROM changes ORDER BY revision"
                )
            ]

    def decide(self, strategy: str, subject: str) -> Decision:
        cohort = bucket(strategy, subject)
        try:
            with closing(self._open()) as db, db:
                db.execute("BEGIN")
                rev = self._revision(db)
                gate = db.execute(
                    "SELECT action FROM changes WHERE strategy IS NULL ORDER BY revision DESC LIMIT 1"
                ).fetchone()
                if gate is not None and gate[0] != "resume":
                    return Decision(False, "halted", None, rev)
                row = db.execute(
                    "SELECT enabled, active, canary_bps FROM changes WHERE strategy=? ORDER BY revision DESC LIMIT 1",
                    (strategy,),
                ).fetchone()
        except sqlite3.Error:
            return Decision(False, "controls_unavailable", None, 0)
        if row is None:
            return Decision(False, "unconfigured", None, rev)
        enabled, color, bps = row
        if enabled != 1:
            return Decision(False, "disabled", None, rev)
        if color not in ("blue", "green") or type(bps) is not int or not 0 <= bps <= 10_000:
            return Decision(False, "invalid_policy", None, rev)
        if cohort < bps:
            return Decision(True, "canary", "green" if color == "blue" else "blue", rev)
        return Decision(True, "active", color, rev)
