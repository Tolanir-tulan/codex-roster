"""Short SQLite transactions shared by MCP clients and a single local scheduler."""
import json
import sqlite3
import time
from contextlib import contextmanager
from uuid import uuid4

from .security import redact

TERMINAL = {"completed", "failed", "cancelled", "timed_out", "interrupted"}

_ROSTER_ORDER = "status='running' DESC, status='queued' DESC, created DESC, rowid"
_SELECTION = ("task_name", "requested_model", "requested_reasoning_effort")
_OUTCOME = ("actual_model", "actual_reasoning_effort", "actual_source", "error.kind", "error.field")


def _roster_page(db, validate=False):
    def extract(column, fields):
        # One multi-path extraction per document. Older SQLite parses it again for json_valid.
        paths = ", ".join(f"'$.{key}'" for key in fields)
        if validate:
            column = f"CASE WHEN json_valid({column}) THEN {column} END"
        return f"json_extract({column}, {paths})"

    # Rank only the covering by_state index. Fetch payloads for at most one page,
    # then restore its order since IN does not preserve the subquery's order.
    query = f"""
        SELECT id AS task_id, agent AS agent_id, status, created AS created_at, started AS started_at,
               ended AS ended_at, cancel AS cancel_requested,
               CASE WHEN typeof(progress)='text' THEN progress ELSE '' END AS progress,
               {extract("request", _SELECTION)} AS selection,
               {extract("result", _OUTCOME)} AS outcome
        FROM tasks WHERE rowid IN (SELECT rowid FROM tasks ORDER BY {_ROSTER_ORDER} LIMIT 100)
        ORDER BY {_ROSTER_ORDER}"""
    # SQLite's non-STRICT table can hold blobs in text columns or text in timestamps.
    return [dict(row) for row in db.execute(query)
            if all(isinstance(row[key], str) for key in ("task_id", "agent_id", "status"))
            and all(row[key] is None or isinstance(row[key], (int, float))
                    for key in ("created_at", "started_at", "ended_at"))]


def _roster_json(raw):
    try:
        return json.loads(raw) if raw else None
    except (ValueError, RecursionError):
        return None


def _roster_extract(document, *paths):
    """Fallback for Python builds linked to SQLite without JSON support."""
    data = _roster_json(document)
    if not isinstance(data, dict):
        return None
    values = []
    for path in paths:
        value = data
        for key in path[2:].split("."):
            value = value.get(key) if isinstance(value, dict) else None
        values.append(value if isinstance(value, str) else None)
    return json.dumps(values)


def _roster_rows(db):
    try:
        return _roster_page(db)
    except sqlite3.OperationalError as exc:
        if str(exc) == "malformed JSON":
            # Keep the other half of a damaged record and all its neighbours.
            return _roster_page(db, validate=True)
        if str(exc) == "no such function: json_extract":
            db.create_function("json_extract", -1, _roster_extract)
            return _roster_page(db)
        raise


class Store:
    def __init__(self, root):
        self.path = root / "tasks.sqlite3"
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, agent TEXT NOT NULL, project TEXT NOT NULL,
                status TEXT NOT NULL, created REAL NOT NULL, started REAL, ended REAL,
                cancel INTEGER NOT NULL DEFAULT 0, progress TEXT NOT NULL,
                request TEXT NOT NULL, workspace TEXT, result TEXT, session TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS by_state ON tasks(status,created)")
            db.execute("CREATE INDEX IF NOT EXISTS by_session ON tasks(agent,session)")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def add(self, req):
        ident = uuid4().hex
        with self.db() as db:
            db.execute("INSERT INTO tasks(id,agent,project,status,created,progress,request) VALUES(?,?,?,?,?,?,?)",
                       (ident, req["agent_id"], req["working_directory"], "queued", time.time(),
                        "Waiting for a worker slot", json.dumps(req)))
        return ident

    def row(self, ident):
        with self.db() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (ident,)).fetchone()
        if row is None:
            raise ValueError("Unknown task ID")
        return row

    def summary(self, row):
        # Selection and runtime telemetry are separate, optional fields in
        # the existing JSON records. Old jobs remain readable without a rewrite.
        request = json.loads(row["request"])
        result = json.loads(row["result"] or "{}")
        hide_project = (result.get("error") or {}).get("field") == "working_directory"
        return {"task_id": row["id"], "agent_id": row["agent"], "project": None if hide_project else row["project"],
                "task_name": request["task_name"], "status": row["status"],
                "requested_model": request.get("requested_model"),
                "requested_reasoning_effort": request.get("requested_reasoning_effort"),
                "actual_model": result.get("actual_model"),
                "actual_reasoning_effort": result.get("actual_reasoning_effort"),
                "actual_source": result.get("actual_source"),
                "created_at": row["created"], "started_at": row["started"],
                "elapsed_seconds": round((row["ended"] or time.time()) - (row["started"] or row["created"]), 3),
                "progress": row["progress"], "error": result.get("error")}

    def listing(self, agent_id=None, project=None, status=None, limit=100):
        conditions, args = [], []
        for col, val in (("agent", agent_id), ("project", project), ("status", status)):
            if val is not None:
                conditions.append(col + "=?")
                args.append(val)
        query = "SELECT * FROM tasks" + (" WHERE " + " AND ".join(conditions) if conditions else "")
        with self.db() as db:
            return [self.summary(r) for r in db.execute(query + " ORDER BY created DESC LIMIT ?", (*args, limit))]

    def roster_history(self):
        """Return only display metadata, without prompts, provider text or workspace details."""
        with self.db() as db:
            tasks = _roster_rows(db)
        for task in tasks:
            for column, fields in (("selection", _SELECTION), ("outcome", _OUTCOME)):
                values = _roster_json(task.pop(column)) or [None] * len(fields)
                for key, value in zip(fields, values):
                    task[key.replace(".", "_")] = value if isinstance(value, str) else None
            # JSON can contain an unpaired surrogate that the UTF-8 CLI cannot write.
            task["task_name"] = (task["task_name"] or "").encode("utf-8", "replace").decode("utf-8")
            task["cancel_requested"] = bool(task["cancel_requested"])
            task["elapsed_seconds"] = round((task["ended_at"] or time.time()) -
                                            (task["started_at"] or task["created_at"]), 3)
        return tasks

    def pending(self):
        with self.db() as db:
            return list(db.execute("SELECT id,agent,request FROM tasks WHERE status='queued' ORDER BY created"))

    def claim(self, ident):
        with self.db() as db:
            return db.execute("UPDATE tasks SET status='running',started=?,progress='Checking provider' "
                              "WHERE id=? AND status='queued'", (time.time(), ident)).rowcount == 1

    def checkpoint(self, ident, workspace):
        with self.db() as db:
            db.execute("UPDATE tasks SET workspace=? WHERE id=?", (json.dumps(workspace), ident))

    def progress(self, ident, note):
        with self.db() as db:
            db.execute("UPDATE tasks SET progress=? WHERE id=?", (note, ident))

    def finish(self, ident, state, result):
        result = redact(result)
        with self.db() as db:
            db.execute("UPDATE tasks SET status=?,ended=?,progress=?,result=?,session=? WHERE id=? AND status='running'",
                       (state, time.time(), state, json.dumps(result), result.get("session_id"), ident))

    def interrupt(self):
        error = {"error": {"kind": "interrupted", "message": "Worker stopped during execution. Task was not replayed."}}
        with self.db() as db:
            db.execute("UPDATE tasks SET status='interrupted',ended=?,progress='Worker restarted',result=? "
                       "WHERE status='running'", (time.time(), json.dumps(error)))

    def request_cancel(self, ident):
        """Use the same state transitions for Roster without loading a full summary."""
        with self.db() as db:
            active = db.execute("UPDATE tasks SET cancel=1 WHERE id=? AND status IN ('running','queued')",
                                (ident,)).rowcount
            db.execute("UPDATE tasks SET status='cancelled',ended=?,progress='Cancelled before execution' "
                       "WHERE id=? AND status='queued'", (time.time(), ident))
            if not active and not db.execute("SELECT 1 FROM tasks WHERE id=?", (ident,)).fetchone():
                raise ValueError("Unknown task ID")

    def cancel(self, ident):
        self.request_cancel(ident)
        return self.summary(self.row(ident))

    def previous(self, agent, session):
        with self.db() as db:
            row = db.execute("SELECT * FROM tasks WHERE agent=? AND session=? AND status='completed' "
                             "ORDER BY ended DESC LIMIT 1", (agent, session)).fetchone()
        if row is None:
            raise ValueError("No completed bridge task owns this agent and session")
        return json.loads(row["request"])
