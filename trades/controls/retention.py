"""Independent SQLite quote history with symbol holds and verified offline archives."""

import json
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from pathlib import Path
from typing import cast

_APP_ID = 0x4E545153  # NTQS
_BATCH = 10_000
_MAX_BYTES = 16 * 1024 * 1024
_HEADER = b'{"format":"novatradecore.quotes","version":1}\n'


def _label(text: object) -> str:
    if not isinstance(text, str) or not text or len(text) > 128 or not text.isprintable() or text.strip() != text:
        raise ValueError("invalid_label")
    return text


def _timestamp(ts: int) -> int:
    if type(ts) is not int or not 0 <= ts < 2**63:
        raise ValueError("invalid_timestamp")
    return ts


def _price(amount: object) -> str:
    if not isinstance(amount, Decimal) or not amount.is_finite() or amount <= 0:
        raise ValueError("invalid_price")
    places = amount.as_tuple().exponent
    if not isinstance(places, int) or places < -18 or amount.adjusted() >= 20:
        raise ValueError("invalid_price")
    text = format(amount, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


@dataclass(frozen=True, slots=True)
class Quote:
    symbol: str
    venue: str
    ts_ns: int
    bid: Decimal
    ask: Decimal

    def __post_init__(self) -> None:
        _label(self.symbol)
        _label(self.venue)
        _timestamp(self.ts_ns)
        _price(self.bid)
        _price(self.ask)
        if self.bid > self.ask:
            raise ValueError("crossed_quote")

    def line(self) -> bytes:
        data = [self.symbol, self.venue, self.ts_ns, _price(self.bid), _price(self.ask)]
        return (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


@dataclass(frozen=True, slots=True)
class Archive:
    sha256: str
    count: int
    before_ns: int


@dataclass(frozen=True, slots=True)
class RetentionEvent:
    ts_ns: int
    action: str
    actor: str
    symbol: str | None
    reason: str | None
    count: int
    sha256: str | None
    before_ns: int | None


def _decode(line: bytes) -> Quote:
    data: object = json.loads(line)
    if not isinstance(data, list) or len(cast(list[object], data)) != 5:
        raise ValueError("invalid_archive")
    symbol, venue, ts, bid, ask = cast(list[object], data)
    if type(ts) is not int or not isinstance(bid, str) or not isinstance(ask, str):
        raise ValueError("invalid_archive")
    try:
        quote = Quote(_label(symbol), _label(venue), ts, Decimal(bid), Decimal(ask))
    except InvalidOperation:
        raise ValueError("invalid_archive") from None
    if quote.line() != line:
        raise ValueError("invalid_archive")
    return quote


def _read(path: Path, digest: str) -> list[Quote]:
    with path.open("rb") as src:
        data = src.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES or sha256(data).hexdigest() != digest:
        raise ValueError("archive_checksum_mismatch")
    lines = data.splitlines(keepends=True)
    if not 2 <= len(lines) <= _BATCH + 1 or lines[0] != _HEADER:
        raise ValueError("invalid_archive")
    rows = [_decode(line) for line in lines[1:]]
    keys = [(q.ts_ns, q.symbol, q.venue) for q in rows]
    if keys != sorted(set(keys)):
        raise ValueError("invalid_archive_order")
    return rows


def _write(path: Path, rows: list[Quote]) -> str:
    payload = _HEADER + b"".join(q.line() for q in rows)
    digest = sha256(payload).hexdigest()
    with path.open("xb") as dst:
        dst.write(payload)
        dst.flush()
        os.fsync(dst.fileno())
    # Persist the directory entry too, before the SQLite transaction can commit.
    if os.name == "posix":
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    if _read(path, digest) != rows:
        raise ValueError("archive_readback_failed")
    return digest


class QuoteStore:
    """Quotes with half-open UTC intervals and a durable deduplication key after archival."""

    def __init__(self, path: str | Path) -> None:
        if str(path) in ("", ":memory:"):
            raise ValueError("persistent_path_required")
        self._path = Path(path).resolve()
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            app = db.execute("PRAGMA application_id").fetchone()[0]
            if app != _APP_ID:
                if app or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    raise ValueError("wrong_quote_database")
                db.execute(f"PRAGMA application_id = {_APP_ID}")
                db.execute("""CREATE TABLE quotes (
                    symbol TEXT NOT NULL, venue TEXT NOT NULL, ts_ns INTEGER NOT NULL,
                    bid TEXT, ask TEXT, digest TEXT NOT NULL, PRIMARY KEY (symbol,venue,ts_ns),
                    CHECK ((bid IS NULL) = (ask IS NULL))
                ) WITHOUT ROWID""")
                db.execute("CREATE INDEX quote_times ON quotes(ts_ns,symbol,venue) WHERE bid IS NOT NULL")
                db.execute("CREATE INDEX symbol_times ON quotes(symbol,ts_ns,venue) WHERE bid IS NOT NULL")
                db.execute("CREATE TABLE holds (symbol TEXT PRIMARY KEY)")
                db.execute("""CREATE TABLE retention_log (
                    ts_ns INTEGER, action TEXT, actor TEXT, symbol TEXT, reason TEXT,
                    count INTEGER, sha256 TEXT, before_ns INTEGER
                )""")

    def _open(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True)

    @staticmethod
    def _insert(db: sqlite3.Connection, q: Quote, *, restore: bool) -> bool:
        key = (q.symbol, q.venue, q.ts_ns)
        digest = sha256(q.line()).hexdigest()
        old = db.execute("SELECT digest,bid FROM quotes WHERE symbol=? AND venue=? AND ts_ns=?", key).fetchone()
        if old:
            if old[0] != digest:
                raise ValueError("quote_conflict")
            if not restore or old[1] is not None:
                return False
        db.execute(
            """INSERT INTO quotes VALUES (?,?,?,?,?,?)
               ON CONFLICT(symbol,venue,ts_ns) DO UPDATE SET bid=excluded.bid, ask=excluded.ask""",
            (*key, _price(q.bid), _price(q.ask), digest),
        )
        return True

    def append(self, quote: Quote) -> bool:
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            return self._insert(db, quote, restore=False)

    def query(self, symbol: str, start_ns: int = 0, end_ns: int | None = None, venue: str | None = None) -> list[Quote]:
        _timestamp(start_ns)
        if end_ns is not None and _timestamp(end_ns) < start_ns:
            raise ValueError("invalid_interval")
        last_ns = end_ns - 1 if end_ns is not None else 2**63 - 1
        if venue is not None:
            _label(venue)
        with closing(self._open()) as db:
            return [
                Quote(symbol, exchange, ts, Decimal(bid), Decimal(ask))
                for exchange, ts, bid, ask in db.execute(
                    """SELECT venue,ts_ns,bid,ask FROM quotes
                       WHERE symbol=? AND bid IS NOT NULL AND ts_ns BETWEEN ? AND ?
                       AND (? IS NULL OR venue=?) ORDER BY ts_ns,venue""",
                    (_label(symbol), start_ns, last_ns, venue, venue),
                )
            ]

    def active_holds(self) -> tuple[str, ...]:
        with closing(self._open()) as db:
            return tuple(row[0] for row in db.execute("SELECT symbol FROM holds ORDER BY symbol"))

    def set_hold(self, symbol: str, held: bool, *, actor: str, reason: str) -> None:
        if type(held) is not bool:
            raise ValueError("invalid_hold")
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            sql = "INSERT OR IGNORE INTO holds VALUES (?)" if held else "DELETE FROM holds WHERE symbol=?"
            db.execute(sql, (_label(symbol),))
            db.execute(
                "INSERT INTO retention_log VALUES (?,?,?,?,?,0,NULL,NULL)",
                (time.time_ns(), "hold" if held else "release", _label(actor), symbol, _label(reason)),
            )

    def archive(self, path: str | Path, *, before_ns: int, actor: str) -> Archive | None:
        """Archive one bounded batch. Never clear prices until the file has passed readback."""
        _label(actor)
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = [
                Quote(symbol, venue, ts, Decimal(bid), Decimal(ask))
                for symbol, venue, ts, bid, ask in db.execute(
                    """SELECT symbol,venue,ts_ns,bid,ask FROM quotes
                       WHERE bid IS NOT NULL AND ts_ns<? AND symbol NOT IN (SELECT symbol FROM holds)
                       ORDER BY ts_ns,symbol,venue LIMIT ?""",
                    (_timestamp(before_ns), _BATCH),
                )
            ]
            if not rows:
                return None
            digest = _write(Path(path), rows)
            changed = db.executemany(
                "UPDATE quotes SET bid=NULL, ask=NULL WHERE symbol=? AND venue=? AND ts_ns=? AND digest=?",
                ((q.symbol, q.venue, q.ts_ns, sha256(q.line()).hexdigest()) for q in rows),
            )
            if changed.rowcount != len(rows):
                raise ValueError("quote_checksum_mismatch")
            db.execute(
                "INSERT INTO retention_log VALUES (?, 'archive', ?,NULL,NULL,?,?,?)",
                (time.time_ns(), actor, len(rows), digest, before_ns),
            )
            return Archive(digest, len(rows), before_ns)

    def restore(self, path: str | Path, *, expected_sha256: str, actor: str) -> int:
        """Restore complete verified data or leave the destination unchanged."""
        _label(actor)
        rows = _read(Path(path), expected_sha256)
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            count = sum(self._insert(db, row, restore=True) for row in rows)
            db.execute(
                "INSERT INTO retention_log VALUES (?, 'restore', ?,NULL,NULL,?,?,NULL)",
                (time.time_ns(), actor, count, expected_sha256),
            )
            return count

    def history(self) -> list[RetentionEvent]:
        with closing(self._open()) as db:
            return [RetentionEvent(*row) for row in db.execute("SELECT * FROM retention_log ORDER BY rowid")]
