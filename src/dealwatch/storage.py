"""SQLite persistence: dedupe keys, audit log of every evaluation, API call costs, bot state."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen (
    key TEXT PRIMARY KEY,
    price REAL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    chat TEXT,
    msg_id INTEGER,
    edited INTEGER NOT NULL DEFAULT 0,
    stage TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT,
    text TEXT,
    url TEXT,
    triage_json TEXT,
    judge_json TEXT,
    notified INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_evaluations_ts ON evaluations(ts);
CREATE TABLE IF NOT EXISTS api_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    purpose TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    web_searches INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_api_calls_ts ON api_calls(ts);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS prices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    brand TEXT NOT NULL,
    model TEXT NOT NULL,
    price REAL NOT NULL,
    store TEXT
);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    watch TEXT NOT NULL,
    brand TEXT NOT NULL,
    model TEXT NOT NULL,
    price REAL NOT NULL
);
"""


def same_model(a: str, pa: float | None, b: str, pb: float | None) -> bool:
    """Channels write "P7L" or "50P7L" for the same TV, but "P7L" is also the 75" of that line:
    a code that only ends with the other matches when the prices are within 15%."""
    if a == b:
        return True
    if not (a.endswith(b) or b.endswith(a)) or not pa or not pb:
        return False
    return abs(pa - pb) <= 0.15 * max(pa, pb)


# Stages that mean "the deal was actually evaluated" (shown by /last).
EVALUATED_STAGES = ("triage", "profile", "limit", "judge", "error")
# Panel filters that are not a judge verdict.
RESULT_STAGES = {"discarded": ["triage", "profile"], "limit": ["limit"], "error": ["error"]}


def _tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("TZ") or "America/Sao_Paulo")


class Storage:
    def __init__(self, path: str = ":memory:", clock=time.time):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        # autocommit; waits (instead of failing) while a viewer on the host holds a read lock
        self.db = sqlite3.connect(path, isolation_level=None, timeout=15)
        self.db.row_factory = sqlite3.Row
        # Not WAL: its shared-memory file breaks when the DB sits on a Windows folder mounted into
        # Docker and is also opened from Windows (DB Browser) -> "disk I/O error" at startup.
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.executescript(SCHEMA)
        self.clock = clock

    # --- dedupe -----------------------------------------------------------------
    def is_duplicate(self, key: str, price: float | None, window_hours: float) -> bool:
        row = self.db.execute("SELECT price, last_seen FROM seen WHERE key=?", (key,)).fetchone()
        if row is None or self.clock() - row["last_seen"] > window_hours * 3600:
            return False
        return row["price"] == price  # price changed -> not a duplicate

    def mark_seen(self, key: str, price: float | None) -> None:
        now = self.clock()
        self.db.execute(
            "INSERT INTO seen(key, price, first_seen, last_seen) VALUES (?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET price=excluded.price, last_seen=excluded.last_seen",
            (key, price, now, now),
        )

    def judged_price(
        self, watch: str, brand: str, model: str, price: float, window_hours: float
    ) -> float | None:
        """Lowest price this product was sent to the judge at, within the window."""
        since = self.clock() - window_hours * 3600
        rows = self.db.execute(
            "SELECT model, price FROM products WHERE watch=? AND brand=? AND ts>=?",
            (watch, brand, since),
        ).fetchall()
        prices = [r["price"] for r in rows if same_model(r["model"], r["price"], model, price)]
        return min(prices) if prices else None

    def remember_product(self, watch: str, brand: str, model: str, price: float) -> int:
        cur = self.db.execute(
            "INSERT INTO products(ts, watch, brand, model, price) VALUES (?,?,?,?,?)",
            (self.clock(), watch, brand, model, price),
        )
        return cur.lastrowid

    def record_price(self, brand: str, model: str, price: float, store: str | None) -> None:
        self.db.execute(
            "INSERT INTO prices(ts, brand, model, price, store) VALUES (?,?,?,?,?)",
            (self.clock(), brand, model, price, store),
        )

    def seen_prices(
        self, brand: str, model: str, price: float | None, days: float, limit: int = 10
    ) -> list[dict]:
        """Prices this model was posted at in the channels, newest first, one per day+price."""
        since = self.clock() - days * 86400
        rows = self.db.execute(
            "SELECT ts, model, price, store FROM prices WHERE brand=? AND ts>=? ORDER BY ts DESC",
            (brand, since),
        ).fetchall()
        out, seen = [], set()
        for r in rows:
            day = datetime.fromtimestamp(r["ts"], _tz()).strftime("%Y-%m-%d")
            if same_model(r["model"], r["price"], model, price) and (day, r["price"]) not in seen:
                seen.add((day, r["price"]))
                out.append({"day": day, "price": r["price"], "store": r["store"]})
        return out[:limit]

    def forget_product(self, row_id: int) -> None:
        self.db.execute("DELETE FROM products WHERE id=?", (row_id,))

    def forget(self, key: str) -> None:
        self.db.execute("DELETE FROM seen WHERE key=?", (key,))

    # --- audit log --------------------------------------------------------------
    def log_evaluation(
        self,
        *,
        stage: str,
        decision: str,
        reason: str = "",
        chat: str = "",
        msg_id: int | None = None,
        edited: bool = False,
        text: str = "",
        url: str | None = None,
        triage: dict | None = None,
        judge: dict | None = None,
        notified: bool = False,
    ) -> None:
        self.db.execute(
            "INSERT INTO evaluations(ts, chat, msg_id, edited, stage, decision, reason, text, url,"
            " triage_json, judge_json, notified) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                self.clock(),
                chat,
                msg_id,
                int(edited),
                stage,
                decision,
                reason,
                text[:2000],
                url,
                json.dumps(triage, ensure_ascii=False) if triage else None,
                json.dumps(judge, ensure_ascii=False) if judge else None,
                int(notified),
            ),
        )

    def last_evaluations(self, n: int = 5) -> list[sqlite3.Row]:
        marks = ",".join("?" * len(EVALUATED_STAGES))
        return self.db.execute(
            f"SELECT * FROM evaluations WHERE stage IN ({marks}) ORDER BY id DESC LIMIT ?",
            (*EVALUATED_STAGES, n),
        ).fetchall()

    def list_evaluations(
        self,
        watch: str = "",
        result: str = "",
        duplicates: bool = False,
        prefiltered: bool = False,
        limit: int = 100,
    ) -> list[sqlite3.Row]:
        """Newest first, for the panel. result: a verdict, a RESULT_STAGES key or 'notified'."""
        stages = list(EVALUATED_STAGES)
        stages += ["duplicate"] if duplicates else []
        stages += ["prefilter", "paused"] if prefiltered else []
        where, args = [], []
        if result == "notified":
            where.append("notified=1")
        elif result in RESULT_STAGES:
            stages = RESULT_STAGES[result]
        elif result:
            stages = ["judge"]
            where.append("decision=?")
            args.append(result)
        if watch:
            where.append("json_extract(triage_json, '$.watch')=?")
            args.append(watch)
        where.append(f"stage IN ({','.join('?' * len(stages))})")
        return self.db.execute(
            f"SELECT * FROM evaluations WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",
            (*args, *stages, limit),
        ).fetchall()

    def evaluation(self, row_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM evaluations WHERE id=?", (row_id,)).fetchone()

    # --- costs ------------------------------------------------------------------
    def log_api_call(
        self,
        *,
        purpose: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        web_searches: int,
        cost_usd: float,
    ) -> None:
        self.db.execute(
            "INSERT INTO api_calls(ts, purpose, model, input_tokens, output_tokens, web_searches,"
            " cost_usd) VALUES (?,?,?,?,?,?,?)",
            (self.clock(), purpose, model, input_tokens, output_tokens, web_searches, cost_usd),
        )

    def judge_calls_since(self, seconds: float) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM api_calls WHERE purpose='judge' AND ts>=?",
            (self.clock() - seconds,),
        ).fetchone()[0]

    def start_of_day(self) -> float:
        now = datetime.fromtimestamp(self.clock(), _tz())
        return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def judge_calls_today(self) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM api_calls WHERE purpose='judge' AND ts>=?",
            (self.start_of_day(),),
        ).fetchone()[0]

    def day_counters(self) -> dict:
        since = self.start_of_day()
        stages = dict(
            self.db.execute(
                "SELECT stage, COUNT(*) FROM evaluations WHERE ts>=? GROUP BY stage", (since,)
            ).fetchall()
        )
        notified = self.db.execute(
            "SELECT COUNT(*) FROM evaluations WHERE ts>=? AND notified=1", (since,)
        ).fetchone()[0]
        calls = self.db.execute(
            "SELECT purpose, COUNT(*), COALESCE(SUM(cost_usd),0), COALESCE(SUM(input_tokens),0),"
            " COALESCE(SUM(output_tokens),0) FROM api_calls WHERE ts>=? GROUP BY purpose",
            (since,),
        ).fetchall()
        return {
            "stages": stages,
            "notified": notified,
            "calls": {r[0]: {"count": r[1], "cost": r[2], "in": r[3], "out": r[4]} for r in calls},
            "cost_usd": sum(r[2] for r in calls),
        }

    # --- bot state --------------------------------------------------------------
    def is_paused(self) -> bool:
        row = self.db.execute("SELECT value FROM state WHERE key='paused'").fetchone()
        return bool(row and row[0] == "1")

    def set_paused(self, paused: bool) -> None:
        self.db.execute(
            "INSERT INTO state(key, value) VALUES ('paused', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("1" if paused else "0",),
        )
