import contextlib
import enum
import json
import math
import sqlite3
import threading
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

-- One row per VM that ran. The primary key is what stops a double charge:
-- the database refuses a second row for the same VM, whatever the code does.
CREATE TABLE IF NOT EXISTS charges (
    vm_id          TEXT PRIMARY KEY REFERENCES vms(id),
    vcpus          INTEGER NOT NULL,
    mem_mib        INTEGER NOT NULL,
    started_at     REAL NOT NULL,
    ended_at       REAL NOT NULL,
    billed_seconds INTEGER NOT NULL,
    amount_micros  INTEGER NOT NULL,
    reason         TEXT NOT NULL
);

-- One row per state change of a VM, written in the same transaction as the change.
-- `kind` names why a VM failed. It is never empty for a failure.
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    vm_id      TEXT NOT NULL,
    at         REAL NOT NULL,
    from_state TEXT,
    to_state   TEXT NOT NULL,
    kind       TEXT,
    note       TEXT,
    boot_ms    REAL,
    phases     TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_vm ON events(vm_id, id);
CREATE INDEX IF NOT EXISTS idx_events_state_at ON events(to_state, at);
"""

# Placeholder prices in millionths of a currency unit. Whole numbers only: no float rounding in money.
PRICE_VCPU_SECOND_MICROS = 1000
PRICE_MIB_SECOND_MICROS = 10


# States that still hold something on the host, so they count against capacity.
OCCUPYING = ("pending", "starting", "running", "stopping")


class InsertResult(enum.Enum):
    OK = "ok"
    DUPLICATE_KEY = "duplicate_key"
    FULL = "full"


def _v(state) -> str:
    return state.value if isinstance(state, Enum) else state


class Store:
    def __init__(self, path: str = "microvm.db", price_vcpu_second: int = PRICE_VCPU_SECOND_MICROS,
                 price_mib_second: int = PRICE_MIB_SECOND_MICROS) -> None:
        self.db = sqlite3.connect(
            path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self._price_vcpu_second = price_vcpu_second
        self._price_mib_second = price_mib_second
        # one transaction at a time on this connection
        self._write = threading.Lock()
        if path != ":memory:":
            # WAL + NORMAL: no fsync on every commit. A power cut can lose the last
            # few transactions but cannot corrupt the file.
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)

    @contextlib.contextmanager
    def _transaction(self):
        """BEGIN IMMEDIATE takes the write lock first. Nobody else can change the rows that we read
        until we commit, so a check followed by a write is one step. Any error rolls everything back."""
        with self._write:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    def insert(self, vm: dict, max_live: int) -> InsertResult:
        """Insert atomically. The key check comes first so a replay is never refused as 'full'.
        The count and the insert run in one transaction, so two writers cannot both take the last slot."""
        try:
            with self._transaction():
                if vm["idempotency_key"] is not None and self.get_by_key(vm["idempotency_key"]):
                    return InsertResult.DUPLICATE_KEY
                marks = ",".join("?" * len(OCCUPYING))
                occupied = self.db.execute(
                    f"SELECT COUNT(*) FROM vms WHERE state IN ({marks})", OCCUPYING
                ).fetchone()[0]
                if occupied >= max_live:
                    return InsertResult.FULL
                self.db.execute(
                    "INSERT INTO vms (id, state, vcpus, mem_mib, idempotency_key, boot_ms, error, history) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (vm["id"], _v(vm["state"]), vm["vcpus"], vm["mem_mib"], vm["idempotency_key"],
                     vm["boot_ms"], vm["error"], json.dumps(vm["history"])),
                )
                first = vm["history"][0] if vm["history"] else {
                    "at": time.time(), "state": _v(vm["state"])}
                self._event(vm["id"], first["at"], None,
                            first["state"], None, first.get("note"), None, None)
        except sqlite3.IntegrityError:
            return InsertResult.DUPLICATE_KEY
        return InsertResult.OK

    def transition(self, vm_id: str, expected, new, *, boot_ms: float | None = None,
                   error: str | None = None, note: str | None = None, kind: str | None = None,
                   phases: dict | None = None) -> bool:
        """Compare-and-set: change state only if it is still one of `expected`.

        Returns True only for the caller whose change was applied. The history entry is
        appended inside the same SQL statement, so two writers can never overwrite each other.

        A VM that leaves `running` has used the service. The charge row is written in the same
        transaction. Only one caller can win the move out of `running`, so there is one charge.

        Every change also writes one row to `events`, in the same transaction. `kind` says why a VM
        failed (for example `boot_timeout`). A failure without a kind is stored as `unknown`.
        """
        wanted = [_v(e) for e in expected]
        now = time.time()
        entry = json.dumps({"state": _v(new), "at": now, "note": note})
        marks = ",".join("?" * len(wanted))
        with self._transaction():
            before = self.db.execute("SELECT state, vcpus, mem_mib, history FROM vms WHERE id = ?",
                                     (vm_id,)).fetchone()
            if before is None or before["state"] not in wanted:
                return False
            self.db.execute(
                "UPDATE vms SET state = ?, boot_ms = COALESCE(?, boot_ms), error = COALESCE(?, error), "
                "history = json_insert(history, '$[#]', json(?)) "
                f"WHERE id = ? AND state IN ({marks})",
                (_v(new), boot_ms, error, entry, vm_id, *wanted),
            )
            if _v(new) == "failed" and kind is None:
                kind = "unknown"
            self._event(vm_id, now, before["state"], _v(
                new), kind, note, boot_ms, phases)
            if before["state"] == "running":
                self._charge(vm_id, before, now, "stopped" if _v(
                    new) == "stopping" else "died")
        return True

    def _event(self, vm_id: str, at: float, from_state: str | None, to_state: str, kind: str | None,
               note: str | None, boot_ms: float | None, phases: dict | None) -> None:
        self.db.execute(
            "INSERT INTO events (vm_id, at, from_state, to_state, kind, note, boot_ms, phases) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (vm_id, at, from_state, to_state, kind, note, boot_ms, json.dumps(phases) if phases else None))

    def _charge(self, vm_id: str, vm: sqlite3.Row, ended_at: float, reason: str) -> None:
        """Write the charge for one VM. Runs inside the transaction of the move out of `running`."""
        history = json.loads(vm["history"])
        started_at = next(e["at"] for e in reversed(
            history) if e["state"] == "running")
        # a started second is a billed second
        seconds = max(1, math.ceil(ended_at - started_at))
        amount = seconds * \
            (vm["vcpus"] * self._price_vcpu_second +
             vm["mem_mib"] * self._price_mib_second)
        # ON CONFLICT DO NOTHING is a second guard. The primary key refuses a second row anyway.
        self.db.execute(
            "INSERT INTO charges (vm_id, vcpus, mem_mib, started_at, ended_at, billed_seconds, amount_micros, reason) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(vm_id) DO NOTHING",
            (vm_id, vm["vcpus"], vm["mem_mib"], started_at,
             ended_at, seconds, amount, reason),
        )

    def get_charge(self, vm_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM charges WHERE vm_id = ?", (vm_id,)).fetchone()
        return dict(row) if row else None

    def list_charges(self, limit: int = 100, after: int = 0) -> tuple[list[dict], int | None]:
        """Keyset pagination, like list(): pass the previous page's `next` as `after`."""
        rows = self.db.execute(
            "SELECT rowid AS _rowid, * FROM charges WHERE rowid > ? ORDER BY rowid LIMIT ?", (
                after, limit)
        ).fetchall()
        charges = [{k: r[k] for k in r.keys() if k != "_rowid"} for r in rows]
        return charges, (rows[-1]["_rowid"] if len(rows) == limit else None)

    def charge_summary(self) -> dict:
        row = self.db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(amount_micros), 0) AS total, "
                              "COALESCE(SUM(billed_seconds), 0) AS seconds FROM charges").fetchone()
        return {"charged_vms": row["n"], "billed_seconds": row["seconds"], "total_micros": row["total"]}

    def list_events(self, limit: int = 100, after: int = 0, *, vm_id: str | None = None,
                    to_state: str | None = None, kind: str | None = None) -> tuple[list[dict], int | None]:
        """Keyset pagination on the event id. The filters are optional."""
        where, args = ["id > ?"], [after]
        for column, value in (("vm_id", vm_id), ("to_state", to_state), ("kind", kind)):
            if value is not None:
                where.append(f"{column} = ?")
                args.append(value)
        rows = self.db.execute(
            f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY id LIMIT ?", (*args, limit)).fetchall()
        events = [self._event_dict(r) for r in rows]
        return events, (rows[-1]["id"] if len(rows) == limit else None)

    def failure_counts(self, since: float | None = None) -> dict[str, int]:
        """Failures by kind. `since` is a time: only failures at or after it count."""
        rows = self.db.execute(
            "SELECT kind, COUNT(*) AS n FROM events WHERE to_state = 'failed' AND at >= ? GROUP BY kind ORDER BY n DESC",
            (since or 0,)).fetchall()
        return {r["kind"]: r["n"] for r in rows}

    def recent_failures(self, limit: int = 20) -> list[dict]:
        rows = self.db.execute(
            "SELECT e.*, v.vcpus, v.mem_mib, v.error FROM events e JOIN vms v ON v.id = e.vm_id "
            "WHERE e.to_state = 'failed' ORDER BY e.id DESC LIMIT ?", (limit,)).fetchall()
        return [{**self._event_dict(r), "vcpus": r["vcpus"], "mem_mib": r["mem_mib"], "error": r["error"]} for r in rows]

    def transition_counts(self) -> dict[str, int]:
        """How many times a VM has entered each state, since the database was created."""
        rows = self.db.execute(
            "SELECT to_state, COUNT(*) AS n FROM events GROUP BY to_state").fetchall()
        return {r["to_state"]: r["n"] for r in rows}

    def boot_samples(self, limit: int = 1000) -> list[dict]:
        """The boot time and the phases of the last boots that reached `running`."""
        rows = self.db.execute(
            "SELECT boot_ms, phases FROM events WHERE to_state = 'running' AND boot_ms IS NOT NULL "
            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"boot_ms": r["boot_ms"], "phases": json.loads(r["phases"]) if r["phases"] else {}} for r in rows]

    @staticmethod
    def _event_dict(row: sqlite3.Row) -> dict:
        event = dict(row)
        event["phases"] = json.loads(
            event["phases"]) if event["phases"] else None
        return event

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

    def list(self, limit: int = 100, after: int = 0, states: list[str] | None = None) -> tuple[list[dict], int | None]:
        """Keyset pagination: pass the previous page's `next` as `after`. `states` keeps only VMs in those states."""
        where, args = "rowid > ?", [after]
        if states:
            where += f" AND state IN ({','.join('?' * len(states))})"
            args += states
        rows = self.db.execute(
            f"SELECT rowid AS _rowid, * FROM vms WHERE {where} ORDER BY rowid LIMIT ?", (
                *args, limit),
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
