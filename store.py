import enum
import json
import sqlite3
import time
from enum import Enum

SCHEMA = """
CREATE TABLE IF NOT EXISTS vms (
    id              TEXT PRIMARY KEY,
    state           TEXT NOT NULL,
    vcpus           INTEGER NOT NULL,
    mem_mib         INTEGER NOT NULL,
    idempotency_key TEXT UNIQUE,
    boot_ms         REAL,
    error           TEXT,
    history         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vms_state ON vms(state);
"""


# States that still hold something on the host, so they count against capacity.
OCCUPYING = ("pending", "starting", "running", "stopping")


class InsertResult(enum.Enum):
    OK = "ok"
    DUPLICATE_KEY = "duplicate_key"
    FULL = "full"


def _v(state) -> str:
    return state.value if isinstance(state, Enum) else state


class Store:
    def __init__(self, path: str = "microvm.db") -> None:
        self.db = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if path != ":memory:":
            # WAL + NORMAL: no fsync on every commit. A power cut can lose the last
            # few transactions but cannot corrupt the file.
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    def insert(self, vm: dict, max_live: int) -> InsertResult:
        """Insert atomically. The key check comes first so a replay is never refused as 'full'."""
        if vm["idempotency_key"] is not None and self.get_by_key(vm["idempotency_key"]):
            return InsertResult.DUPLICATE_KEY
        marks = ",".join("?" * len(OCCUPYING))
        occupied = self.db.execute(
            f"SELECT COUNT(*) FROM vms WHERE state IN ({marks})", OCCUPYING
        ).fetchone()[0]
        if occupied >= max_live:
            return InsertResult.FULL
        try:
            self.db.execute(
                "INSERT INTO vms (id, state, vcpus, mem_mib, idempotency_key, boot_ms, error, history) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (vm["id"], _v(vm["state"]), vm["vcpus"], vm["mem_mib"], vm["idempotency_key"],
                 vm["boot_ms"], vm["error"], json.dumps(vm["history"])),
            )
        except sqlite3.IntegrityError:
            return InsertResult.DUPLICATE_KEY
        return InsertResult.OK

    def transition(self, vm_id: str, expected, new, *, boot_ms: float | None = None,
                   error: str | None = None, note: str | None = None) -> bool:
        """Compare-and-set: change state only if it is still one of `expected`.

        Returns True only for the caller whose change was applied. The history entry is
        appended inside the same SQL statement, so two writers can never overwrite each other.
        """
        wanted = [_v(e) for e in expected]
        entry = json.dumps({"state": _v(new), "at": time.time(), "note": note})
        marks = ",".join("?" * len(wanted))
        cur = self.db.execute(
            "UPDATE vms SET state = ?, boot_ms = COALESCE(?, boot_ms), error = COALESCE(?, error), "
            "history = json_insert(history, '$[#]', json(?)) "
            f"WHERE id = ? AND state IN ({marks})",
            (_v(new), boot_ms, error, entry, vm_id, *wanted),
        )
        return cur.rowcount == 1

    def list_by_states(self, states) -> list[dict]:
        wanted = [_v(x) for x in states]
        marks = ",".join("?" * len(wanted))
        rows = self.db.execute(
            f"SELECT * FROM vms WHERE state IN ({marks}) ORDER BY rowid", wanted).fetchall()
        return [self._to_dict(r) for r in rows]

    def get(self, vm_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM vms WHERE id = ?", (vm_id,)).fetchone()
        return self._to_dict(row)

    def get_by_key(self, key: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM vms WHERE idempotency_key = ?", (key,)).fetchone()
        return self._to_dict(row)

    def list(self, limit: int = 100, after: int = 0) -> tuple[list[dict], int | None]:
        """Keyset pagination: pass the previous page's `next` as `after`."""
        rows = self.db.execute(
            "SELECT rowid AS _rowid, * FROM vms WHERE rowid > ? ORDER BY rowid LIMIT ?",
            (after, limit),
        ).fetchall()
        vms = [self._to_dict(r) for r in rows]
        next_after = rows[-1]["_rowid"] if len(rows) == limit else None
        return vms, next_after

    def counts(self) -> dict[str, int]:
        rows = self.db.execute(
            "SELECT state, COUNT(*) AS n FROM vms GROUP BY state").fetchall()
        return {r["state"]: r["n"] for r in rows}

    @staticmethod
    def _to_dict(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        vm = dict(row)
        vm.pop("_rowid", None)
        vm["history"] = json.loads(vm["history"])
        return vm
