import json
import sqlite3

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

    def insert(self, vm: dict) -> bool:
        """Returns False if the idempotency key is already taken."""
        try:
            self.db.execute(
                "INSERT INTO vms (id, state, vcpus, mem_mib, idempotency_key, boot_ms, error, history) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (vm["id"], vm["state"], vm["vcpus"], vm["mem_mib"], vm["idempotency_key"],
                 vm["boot_ms"], vm["error"], json.dumps(vm["history"])),
            )
        except sqlite3.IntegrityError:
            return False
        return True

    def save(self, vm: dict) -> None:
        self.db.execute(
            "UPDATE vms SET state = ?, boot_ms = ?, error = ?, history = ? WHERE id = ?",
            (vm["state"], vm["boot_ms"], vm["error"],
             json.dumps(vm["history"]), vm["id"]),
        )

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
