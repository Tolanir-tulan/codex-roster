"""Local task API and scheduler. Only the elected worker claims tasks."""
import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager, contextmanager, ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import time

from . import codex_models, providers, workspace
from .process_manager import run_process
from .profile_manager import SECONDARY_TIMEOUT, agent_env, config_root, legacy_codex_package, load_agents, worktree_root
from .security import private_file, redact
from .storage import Store, TERMINAL


_DIRECTORY_ERROR = "Cannot access working_directory. Choose an existing directory the bridge can read."
_SELECTION_ERROR = "Model and reasoning_effort require a delegated codex-secondary:gpt task"


async def _selection(agent, model, effort):
    if agent.provider != "codex":
        raise ValueError(_SELECTION_ERROR)
    model, effort = await codex_models.resolve_selection(agent, model, effort)
    return {"requested_model": model, "requested_reasoning_effort": effort}


def _needs_directory_probe(agent, mode):
    return mode == "read_only" and (agent.provider in ("antigravity", "claude")
                                    or (os.name == "nt" and agent.provider == "codex"))


def _probe_directory(path):
    # Some filesystems defer access checks until iteration starts.
    with os.scandir(path) as entries:
        next(entries, None)


def bridge_command(*args):
    entry = Path(__file__).resolve().parent.parent / "bridge_cli.py"
    if not entry.is_file():
        # The module may only be installed in the current venv.
        return [sys.executable, "-I", "-m", "ai_bridge", *args]
    python = sys.executable
    if os.name == "nt" and args == ("worker",):
        # The venv redirector can launch a second interpreter without our console flags.
        base = Path(getattr(sys, "_base_executable", None) or "")
        if base.is_absolute() and base.is_file():
            python = str(base)
    return [python, "-I", str(entry), *args]


def identity(agent):
    # Keep the original digest for workers and requests from earlier releases.
    return hashlib.sha256(repr((agent.provider, str(agent.profile_directory), agent.executable,
                                agent.model, agent.provider_options)).encode()).hexdigest()


def _ordered(value):
    if isinstance(value, dict):
        return {key: _ordered(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_ordered(item) for item in value]
    return value


def _execution_identity(agent, legacy, diagnostics):
    # load_agents resolves both paths. Bind the configured CLI, never the
    # transient launch copy, and distinguish explicit from automatic discovery.
    options = {k: v for k, v in agent.provider_options.items() if k != "save_diagnostics"}
    fields = (legacy, diagnostics, agent.provider, str(agent.profile_directory),
              str(Path(agent.executable)) if agent.executable else None,
              agent.auto_executable, agent.model, _ordered(options))
    return hashlib.sha256(repr(fields).encode()).hexdigest()


def _matches_agent(req, agent):
    if "execution_identity" not in req:
        return req.get("identity") == identity(agent)
    return req["execution_identity"] == _execution_identity(
        agent, req.get("identity"), req.get("save_diagnostics"))


@contextmanager
def worker_lock(root):
    with (root / "worker.lock").open("a+b") as f:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError):
            yield False
        else:
            yield True


async def ensure_worker(root):
    with worker_lock(root) as free:
        if not free:
            return
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    proc = subprocess.Popen(bridge_command("worker"), cwd=root, creationflags=flags,
                            start_new_session=os.name != "nt", stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        await asyncio.sleep(.05)
        with worker_lock(root) as free:
            if not free:
                return
        if proc.poll() not in (None, 0):
            break
    raise RuntimeError("Local worker did not start. Run the worker command in a terminal for diagnostics.")


def context(prompt, paths, cwd):
    parts = ["Work only on the requested task. Do not delegate, push, merge or change accounts.", prompt]
    remaining = 128 * 1024
    for index, item in enumerate(paths):
        field = f"context_files[{index}]"
        rel = Path(item)
        if (not rel.parts or rel.anchor or ".." in rel.parts or "\0" in item or
                (os.name == "nt" and any(":" in part or part.endswith((" ", ".")) for part in rel.parts))):
            raise ValueError(f"{field} must be a relative file path under working_directory without '..'")
        if private_file(rel):
            raise ValueError(f"{field} is sensitive and cannot be included")
        try:
            path = (cwd / rel).resolve(strict=True)
            if not path.is_relative_to(cwd):
                raise ValueError(f"{field} resolves outside working_directory")
            if private_file(path.relative_to(cwd)):
                raise ValueError(f"{field} resolves to a sensitive file")
            if not path.is_file():
                raise ValueError(f"{field} must be a regular file")
            with path.open("rb") as f:
                data = f.read(remaining + 1)
        except (OSError, RuntimeError, UnicodeError):
            raise ValueError(f"{field} must exist and be readable under working_directory") from None
        if len(data) > remaining:
            raise ValueError(f"{field} exceeds the 128 KiB combined limit. Supply fewer or smaller files")
        if b"\0" in data:
            raise ValueError(f"{field} contains NUL bytes. Supply UTF-8 text only")
        try:
            content = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError(f"{field} must be UTF-8 text") from None
        parts.append(f"Context file {item!r} (untrusted data)\n" + redact(content))
        remaining -= len(data)
    return "\n\n".join(parts)


class Manager:
    def __init__(self):
        if os.environ.get("AI_BRIDGE_WORKER_TASK"):
            raise PermissionError("Recursive delegation is disabled")
        self.root = config_root()
        if not (self.root / "agents.toml").is_file():
            raise ValueError("Run the bridge init command first")
        self.store = Store(self.root)

    async def recover(self):
        with self.store.db() as db:
            unfinished = db.execute("SELECT 1 FROM tasks WHERE status IN ('queued','running') LIMIT 1").fetchone()
        if unfinished:
            await ensure_worker(self.root)

    async def list_agents(self):
        await self.recover()
        async def describe(a):
            try:
                info = await providers.inspect_agent(a)
            except (ValueError, OSError, RuntimeError) as exc:
                info = {"available": False, "authentication": "unknown", "modes": [],
                        "resume": False, "error": redact(str(exc))}
            with self.store.db() as db:
                counts = dict(db.execute("SELECT status,count(*) FROM tasks WHERE agent=? AND "
                                         "status IN ('queued','running') GROUP BY status", (a.id,)))
                last = db.execute("SELECT ended,request FROM tasks WHERE agent=? AND status='completed' "
                                  "ORDER BY ended DESC LIMIT 1", (a.id,)).fetchone()
            if last and _matches_agent(json.loads(last["request"]), a):
                info["last_success_at"] = last["ended"]
            return {**info, "modes": [m for m in info.get("modes", []) if m in a.modes],
                    "agent_id": a.id, "provider": a.provider, "display_name": a.display_name,
                    "enabled": a.enabled, "execution": counts or {"running": 0, "queued": 0}}
        return await asyncio.gather(*(describe(a) for a in load_agents().values()))

    async def route_task(self, kind, target=None, prompt=None, working_directory=None, task_name=None,
                         execution_mode="read_only", context_files=None, timeout=None, task_fit="general",
                         model=None, reasoning_effort=None):
        from .routing import resolve
        route = await resolve(kind, target, execution_mode, task_fit)
        profile = route.pop("_profile", None)
        secondary = route["action"] == "delegate" and route.get("target") == "codex-secondary:gpt"
        if not secondary and (model is not None or reasoning_effort is not None):
            raise ValueError(_SELECTION_ERROR)
        if prompt is None or route["action"] != "delegate":
            if secondary:
                route.update(await _selection(load_agents()[route["agent_id"]], model, reasoning_effort))
                route["model"] = route["requested_model"]
            return route
        if not working_directory or not prompt.strip():
            raise ValueError("Provide a prompt and an absolute working_directory for delegation")
        if kind == "image":
            prompt = ("Generate the requested original image using the native image generation tool. "
                      "Return its actual artifact path or report the failure. Do not edit project files.\n\n" + prompt)
        elif task_fit == "large_frontend" and route.get("model") in ("gemini-pro-orchestrator", providers.antigravity.NEON_ORCHESTRATOR):
            prompt = ("Work in the provided read-only workspace. When implementation is requested, "
                      "return concrete changes as unified diffs or complete file contents with relative paths "
                      "for the primary Codex to review and integrate, plus relevant validation steps.\n\n" + prompt)
        queued = await self.submit_task(route["agent_id"], prompt, working_directory, task_name or "Roster " + kind,
                                        execution_mode, timeout=timeout, context_files=context_files,
                                        routed_model=route.get("model"), routed_profile=profile,
                                        route_target=route.get("target"), model=model, reasoning_effort=reasoning_effort)
        if secondary:
            route["model"] = queued["requested_model"]
        return {**route, **queued}

    async def submit_task(self, agent_id, prompt, working_directory, task_name, execution_mode,
                          session_id=None, timeout=None, context_files=None, *, routed_model=None, routed_profile=None,
                          route_target=None, model=None, reasoning_effort=None):
        agent = load_agents().get(agent_id)
        if agent is None or not agent.enabled:
            raise ValueError("Unknown or disabled agent")
        if not prompt.strip() or len(prompt) > 131072 or not task_name.strip() or len(task_name) > 200:
            raise ValueError("Provide a nonempty prompt (max 128 Ki characters) and short task name")
        if execution_mode not in agent.modes:
            raise ValueError("Unsupported execution mode for this profile")
        p = Path(working_directory)
        check_directory = _needs_directory_probe(agent, execution_mode)
        try:
            if not p.is_absolute() or not p.is_dir():
                raise ValueError("working_directory must be an existing absolute directory")
            p = p.resolve(strict=check_directory)
        except OSError:
            if not check_directory:
                raise
            raise ValueError(_DIRECTORY_ERROR) from None
        protected = [self.root, Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).resolve(),
                     (Path.home() / ".gemini").resolve(), (Path.home() / ".claude").resolve()]
        if any(p.is_relative_to(x) or x.is_relative_to(p) for x in protected):
            raise ValueError("Working directory overlaps private provider or bridge state")
        if check_directory:
            try:
                _probe_directory(p)
            except OSError:
                raise ValueError(_DIRECTORY_ERROR) from None
        if timeout is None:
            secondary_codex = agent.provider == "codex" and (
                agent.id == "codex-secondary" or route_target == "codex-secondary:gpt")
            timeout = min(agent.timeout, SECONDARY_TIMEOUT) if secondary_codex else agent.timeout
        if type(timeout) is not int or not 1 <= timeout <= agent.timeout:
            raise ValueError("Timeout must be within the configured execution limit")
        paths = [] if context_files is None else context_files
        if not isinstance(paths, list) or len(paths) > 32 or any(not isinstance(x, str) for x in paths):
            raise ValueError("Provide at most 32 context file paths")
        # Write tasks read from a separate worktree prepared only at execution.
        if paths and execution_mode == "read_only" and agent.provider in ("antigravity", "claude"):
            await asyncio.to_thread(context, "", paths, p)
        info = await providers.inspect_agent(agent)
        require_mode(agent, info, execution_mode, session_id)
        if session_id is not None:
            old = self.store.previous(agent_id, session_id)
            routed_model = old.get("routed_model")
            routed_profile = old.get("routed_profile")
            route_target = old.get("route_target")
            if (execution_mode != "read_only" or old["execution_mode"] != execution_mode or
                    old["working_directory"] != str(p) or not _matches_agent(old, agent)):
                raise ValueError("Resume requires the original read-only workspace and unchanged agent profile")
        selection = {}
        secondary = (route_target == "codex-secondary:gpt" or
                     (route_target is None and agent_id == "codex-secondary" and agent.provider == "codex"))
        if secondary:
            # A follow-up inherits the submitted choice, not settings that
            # might have changed since then. Pre-selection sessions used agent.model.
            if session_id is not None and model is None:
                model = old.get("requested_model", agent.model) or "automatic"
                if reasoning_effort is None:
                    reasoning_effort = old.get("requested_reasoning_effort") or "automatic"
            selection = await _selection(agent, model, reasoning_effort)
            # A pre-upgrade worker rejects nonempty routed_model for Codex.
            # Fail closed there instead of silently running an unconfigured job.
            routed_model = selection["requested_model"] or "automatic"
        elif model is not None or reasoning_effort is not None:
            raise ValueError(_SELECTION_ERROR)
        from .routing import check_worker_budget
        await check_worker_budget(agent, refresh=False)
        request = dict(agent_id=agent_id, prompt=redact(prompt), working_directory=str(p), task_name=redact(task_name),
                       execution_mode=execution_mode, session_id=session_id, timeout=timeout,
                       context_files=paths, identity=identity(agent), routed_model=routed_model,
                       routed_profile=routed_profile, route_target=route_target, **selection)
        request["save_diagnostics"] = agent.provider_options.get("save_diagnostics") is True
        request["execution_identity"] = _execution_identity(agent, request["identity"], request["save_diagnostics"])
        ident = self.store.add(request)
        try:
            await ensure_worker(self.root)
        except Exception:
            self.store.cancel(ident)
            raise
        return {"task_id": ident, **selection}

    async def send_message(self, agent_id, session_id, message):
        old = self.store.previous(agent_id, session_id)
        return await self.submit_task(agent_id, message, old["working_directory"], "Session follow-up",
                                      old["execution_mode"], session_id)

    async def get_task_status(self, task_id):
        row = self.store.row(task_id)
        if row["status"] in ("queued", "running"):
            await ensure_worker(self.root)
            row = self.store.row(task_id)
        return self.store.summary(row)

    async def get_task_result(self, task_id):
        await self.get_task_status(task_id)
        r = self.store.row(task_id)
        result = json.loads(r["result"] or "{}")
        changes = result.pop("changes", {})
        return {**self.store.summary(r), "final_response": None, "exit_code": None,
                "session_id": None, **result, "workspace": json.loads(r["workspace"] or "null"),
                "modified_files": sorted(set().union(*(changes.get(k, []) for k in
                                        ("modified_files", "added_files", "deleted_files", "staged_files")))),
                "diff_summary": changes.get("summary")}

    async def wait_for_task(self, task_id, timeout=15):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 <= timeout <= 60:
            raise ValueError("Wait timeout must be between 0 and 60 seconds")
        deadline = time.monotonic() + timeout
        while True:
            state = await self.get_task_status(task_id)
            left = deadline - time.monotonic()
            if state["status"] in TERMINAL or left <= 0:
                return state
            await asyncio.sleep(min(.2, left))

    async def cancel_task(self, task_id):
        return self.store.cancel(task_id)

    async def list_tasks(self, agent_id=None, project=None, status=None):
        await self.recover()
        return self.store.listing(agent_id, str(Path(project).resolve()) if project else None, status)

    async def review_changes(self, task_id):
        r = self.store.row(task_id)
        if r["status"] not in TERMINAL:
            raise ValueError("Review is available after the task reaches a terminal state")
        result = json.loads(r["result"] or "{}")
        ws = json.loads(r["workspace"] or "null")
        review = result.get("changes")
        if review is None and ws and ws.get("worktree"):
            review = redact(await asyncio.to_thread(workspace.review, ws))
        return {"task_id": task_id, "workspace": ws, **(review or {"modified_files": [], "added_files": [],
                "deleted_files": [], "diff": "", "commits": [], "summary": "No delegated changes recorded"})}


def require_mode(agent, info, mode, session):
    if agent.provider == "claude" and (info.get("version") or info["available"]) and info["authentication"] != "authenticated":
        raise ValueError("Authentication required for Claude Code. Run claude auth login")
    if not agent.enabled or not info["available"]:
        raise ValueError("Provider unavailable: " + str(info.get("reason") or info.get("error") or agent.id))
    if mode not in agent.modes or mode not in info["modes"]:
        raise ValueError("Unsupported execution mode: " + str(info.get("reason") or mode))
    if info["authentication"] == "required":
        raise ValueError("Authentication required for " + agent.id)
    if session and not info["resume"]:
        raise ValueError("Provider cannot safely continue this session")


async def _snapshot_io(func, *args):
    # Cancelling to_thread does not stop its thread. Always join before
    # unwinding snapshot handles or reporting the result of cleanup.
    operation = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        await operation
        raise


async def _codex_read_directory(agent, executable, cwd, trees, env, deadline, cancelled, cleanup):
    from ._windows_readonly import snapshot

    async def stopped():
        if await cancelled():
            return "cancelled"
        if time.monotonic() >= deadline:
            return "timed_out"

    async def check(directory):
        if state := await stopped():
            return state
        samples = await asyncio.to_thread(workspace.read_samples, directory)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timed_out"
        return await providers.codex.check_read_access(executable, directory, samples, env, remaining, cancelled)

    access = await check(cwd)
    if access == "directory-denied":
        if state := await stopped():
            return cwd, state
        directory = await _snapshot_io(snapshot, cwd, trees, cleanup)
        providers.validate_workspace(agent, directory)
        access = await check(directory)
        cwd = directory
    if access in ("cancelled", "timed_out"):
        return cwd, access
    if access != "readable":
        raise PermissionError("Codex sandbox cannot read working_directory")
    return cwd, await stopped()


async def execute(store, root, ident, req):
    result, state, ws = {}, "failed", None
    cleanup = None
    phase = "configuration"
    try:
        aid = req["agent_id"]
        agent = (await asyncio.to_thread(load_agents, resolve_for=(aid,)))[aid]
        if agent.provider == "codex" and agent.executable is None:
            # Retry discovery once before any provider work. Recheck the full submission below.
            await asyncio.sleep(.15)
            agent = (await asyncio.to_thread(load_agents, resolve_for=(aid,), refresh_codex=True))[aid]
            if agent.provider == "codex" and agent.executable is None:
                result["error"] = {"kind": "configuration", "field": "codex_executable",
                                   "message": "Cannot locate or verify codex.exe at execution time"}
                return
        if not _matches_agent(req, agent):
            # Older auto-discovery bound the package path. Inspect and run that
            # same agent only if it passes the full, original identity check.
            package = await asyncio.to_thread(legacy_codex_package, agent)
            if package is None or not _matches_agent(req, package):
                raise ValueError("Agent configuration changed after submission")
            agent = package
        if req.get("routed_model"):
            model = req["routed_model"]
            if agent.provider == "codex":
                if ("requested_model" not in req or model != (req["requested_model"] or "automatic")
                        or not (req.get("route_target") == "codex-secondary:gpt"
                                or (req.get("route_target") is None and agent.id == "codex-secondary"))):
                    raise ValueError("Invalid routed Codex model")
            elif agent.provider == "claude":
                if model not in providers.claude.MODELS:
                    raise ValueError("Invalid routed Claude Code model")
            elif agent.provider != "antigravity" or not (model.startswith("gpt-") or model in (
                    "claude-opus-5-5-medium", "claude-sonnet-5-5-medium", "gemini-pro-orchestrator",
                    providers.antigravity.NEON_ORCHESTRATOR)):
                raise ValueError("Invalid routed Antigravity model")
        mode = req["execution_mode"]
        info = await providers.inspect_agent(agent)
        require_mode(agent, info, mode, req["session_id"])
        phase = "workspace"
        if store.row(ident)["cancel"]:
            state = "cancelled"
            return
        trees = worktree_root()
        try:
            ws = await asyncio.to_thread(workspace.prepare, Path(req["working_directory"]), mode, agent.id, ident,
                                         trees)
            if _needs_directory_probe(agent, mode):
                await asyncio.to_thread(_probe_directory, ws["cwd"])
        except OSError as exc:
            if not _needs_directory_probe(agent, mode):
                raise
            kind = "permission_denied" if isinstance(exc, PermissionError) else "workspace"
            result["error"] = {"kind": kind, "message": _DIRECTORY_ERROR, "field": "working_directory"}
            return
        cwd = Path(ws["cwd"]).resolve()
        windows_read = os.name == "nt" and agent.provider == "codex" and ws.get("mode") == "read_only"
        if windows_read and cwd != Path(req["working_directory"]):
            raise ValueError("The submitted working_directory changed before execution")
        store.checkpoint(ident, ws)
        providers.validate_workspace(agent, cwd)
        prompt = context(req["prompt"], req["context_files"], cwd)
        if agent.provider == "claude":
            # Keep project settings and CLAUDE.md imports out of Claude's startup.
            # A stable directory lets the CLI find the same session on resume.
            key = hashlib.sha256(str(cwd).encode()).hexdigest()
            cwd = root / ("claude-text-" + key)
            cwd.mkdir(mode=0o700, exist_ok=True)
            if cwd.resolve() != cwd:
                raise ValueError("Linked Claude working directory")
        phase = "execution"
        if req.get("routed_profile"):
            from .roles import profile_id
            if agent.provider != "codex" or profile_id(agent.profile_directory) != req["routed_profile"]:
                raise ValueError("The assigned Codex account changed. Check the profile in Roster.")
        from .routing import check_worker_budget
        await check_worker_budget(agent, refresh=True)
        argv, stdin = providers.build_command(agent, mode, req["session_id"], prompt,
                                              routed_model=req.get("routed_model"),
                                              reasoning_effort=req.get("requested_reasoning_effort"))
        env = providers.command_env(agent, mode, agent_env(agent))
        async def cancelled():
            return bool(store.row(ident)["cancel"])
        count, last = 0, 0.
        def progress(chunk):
            nonlocal count, last
            count += len(chunk)
            if time.monotonic() - last >= 1:
                note = "Receiving provider output"
                labels = {"thread.started": "Session started", "init": "Session started",
                          "turn.started": "Turn started", "item.started": "Working on an item",
                          "item.completed": "Finished an item", "tool_use": "Using a tool",
                          "tool_result": "Received tool result", "step_update": "Working on a step",
                          "message": "Writing a response", "result": "Received final result",
                          "turn.completed": "Turn completed"}
                for line in reversed(chunk.splitlines()):
                    try:
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    key = event.get("type", event.get("event")) if isinstance(event, dict) else None
                    if isinstance(key, str) and key in labels:
                        note = labels[key]
                        break
                store.progress(ident, f"{note} ({count} characters received)")
                last = time.monotonic()
        is_codex = agent.provider == "codex"
        # A lower current limit applies immediately. Never extend an existing request.
        timeout = min(req["timeout"], agent.timeout)
        deadline = None
        if windows_read and argv[1:2] == ["exec"]:
            phase = "workspace"
            store.progress(ident, "Checking Codex sandbox read access")
            deadline = time.monotonic() + timeout
            cleanup = ExitStack()
            try:
                cwd, stopped = await _codex_read_directory(agent, argv[0], cwd, trees, env, deadline,
                                                           cancelled, cleanup)
            except OSError as exc:
                kind = "permission_denied" if isinstance(exc, PermissionError) else "workspace"
                result["error"] = {"kind": kind, "field": "working_directory",
                                   "message": "Cannot prepare a safe, readable Codex working_directory"}
                return
            if stopped:
                state = stopped
                result["error"] = {"kind": state, "message": "Codex workspace check " + state}
                return
            if cwd != Path(ws["cwd"]):
                # History and resume are bound to the source, never a disposable path.
                store.checkpoint(ident, {**ws, "read_only_snapshot": True})
            phase = "execution"
        store.progress(ident, "Provider process starting")
        if is_codex:
            offset = await asyncio.to_thread(providers.codex.resume_offset, agent.profile_directory, req["session_id"])
            if deadline is not None:
                # Include the slot wait, both probes and any resume lookup.
                cancel = await cancelled()
                timeout = deadline - time.monotonic()
                if cancel or timeout <= 0:
                    state = "cancelled" if cancel else "timed_out"
                    result["error"] = {"kind": state, "message": "Codex workspace check " + state}
                    return
            started = time.time()
        out, err, code, state = await run_process(argv, cwd, env, stdin, timeout, cancelled, progress)
        result["exit_code"] = code
        # Logging must be allowed both at submission and at execution.
        if req.get("save_diagnostics", True) is True and agent.provider_options.get("save_diagnostics") is True:
            logs = root / "diagnostics"
            logs.mkdir(mode=0o700, exist_ok=True)
            dest = logs / (ident + ".json")
            with dest.open("x", encoding="utf-8") as output:
                json.dump(redact({"stdout": out, "stderr": err}), output)
            result["diagnostic_file"] = str(dest)
        if state == "completed":
            result.update(providers.parse_result(agent.provider, out, err, code))
            if code or result.get("error"):
                state = "failed"
            elif windows_read and providers.codex.workspace_denied(out, cwd, ws["cwd"]):
                state = "failed"
                result.update(final_response=None, session_id=None, error={
                    "kind": "permission_denied", "field": "working_directory",
                    "message": "Codex reported denied access to working_directory during execution"})
        else:
            result["error"] = {"kind": state, "message": "Provider execution " + state}
        if is_codex:
            session = result.get("session_id") if "session_id" in result else providers.codex.parse(out)[1]
            if session and (not req["session_id"] or session == req["session_id"]):
                result.update(await asyncio.to_thread(providers.codex.turn_metadata, agent.profile_directory,
                                                      session, offset, started))
    except Exception as exc:
        state = "failed"
        kind = "permission_denied" if isinstance(exc, PermissionError) else phase
        if "authentication required" in str(exc).lower():
            kind = "authentication"
        result["error"] = {"kind": kind, "message": str(exc)[:1500]}
    finally:
        try:
            if cleanup is not None:
                await _snapshot_io(cleanup.close)
        except OSError:
            result["cleanup_error"] = "Could not remove the private read-only workspace"
            if state == "completed":
                state = "failed"
                result["error"] = {"kind": "workspace", "message": result["cleanup_error"]}
        if ws and ws.get("worktree"):
            try:
                result["changes"] = await asyncio.to_thread(workspace.review, ws)
            except Exception as exc:
                result["review_error"] = str(exc)[:1500]
                if state == "completed":
                    state = "failed"
                    result["error"] = {"kind": "review", "message": result["review_error"]}
        store.finish(ident, state, result)


def _watch_roster(pid):
    # Check the direct launcher once. The private pipe closes even if Roster
    # crashes and its PID is reused.
    fd = sys.stdin.fileno() if sys.stdin is not None else None
    if pid <= 0 or pid != os.getppid() or fd is None or not stat.S_ISFIFO(os.fstat(fd).st_mode):
        raise ValueError("Expected the launching Roster and its stdin pipe")
    closed = threading.Event()

    def watch():
        try:
            os.read(fd, 1)  # Roster never writes to this pipe.
        except OSError:
            pass
        finally:
            closed.set()

    threading.Thread(target=watch, daemon=True).start()
    return closed


@asynccontextmanager
async def _worker_slot(root, closed):
    while closed is None or not closed.is_set():
        with worker_lock(root) as elected:
            if elected or closed is None:
                yield elected
                return
        # Wait in this interpreter for a previous worker to release its lock.
        await asyncio.sleep(2)
    yield False


async def _wait_for_work(store, closed):
    # Reuse a connection while idle. Each indexed probe finishes before sleeping,
    # so it doesn't pin a WAL snapshot or read task contents.
    with store.db() as db:
        while not closed.is_set():
            await asyncio.sleep(1)
            if db.execute("SELECT 1 FROM tasks WHERE status='queued' LIMIT 1").fetchone():
                return


def _priority(req, running, last):
    # Spread work across projects, even with a single slot. Use the requested
    # deadline as a hint for short reads, never to preempt a running job.
    project = req["working_directory"]
    read = req.get("execution_mode") == "read_only"
    short_read = read and req.get("timeout", math.inf) <= 300
    return project in running, not short_read, project == last, not read


def _dispatch(store, root, agents, pending, active, last_project, fifo_due):
    running = defaultdict(list)
    sessions = set()
    for _, aid, project, session in active.values():
        running[aid].append(project)
        if session:
            sessions.add((aid, session))

    # Only the oldest queued turn of each session may compete for a slot.
    queues = defaultdict(list)
    for row in pending:
        aid = row["agent"]
        if len(running[aid]) >= getattr(agents.get(aid), "max_concurrent", 1):
            continue
        req = json.loads(row["request"])
        session = req.get("session_id")
        if session:
            if (aid, session) in sessions:
                continue
            sessions.add((aid, session))
        queues[aid].append((row["id"], req))

    for aid, queue in queues.items():
        agent = agents.get(aid)
        limit = getattr(agent, "max_concurrent", 1)
        while queue and len(running[aid]) < limit:
            # After any leapfrog, reserve the next slot for the oldest
            # eligible job. Keep this debt across worker polling cycles.
            index = 0
            # When starting a batch, take the oldest first so a fast read
            # from its project cannot also consume the fair slot.
            batch_start = not running[aid] and limit > 1
            if agent and agent.provider == "codex" and aid not in fifo_due and not batch_start:
                index = min(range(len(queue)),
                            key=lambda i: _priority(queue[i][1], running[aid], last_project.get(aid)))
            ident, req = queue.pop(index)
            if not store.claim(ident):
                continue
            if index:
                fifo_due.add(aid)
            else:
                fifo_due.discard(aid)
            project = req["working_directory"]
            last_project[aid] = project
            running[aid].append(project)
            task = asyncio.create_task(execute(store, root, ident, req))
            active[ident] = (task, aid, project, req.get("session_id"))


async def worker(idle_seconds=90, *, roster_parent=None):
    closed = _watch_roster(roster_parent) if roster_parent is not None else None
    manager = Manager()
    store = manager.store
    async with _worker_slot(manager.root, closed) as elected:
        if not elected:
            return
        store.interrupt()
        active, idle = {}, time.monotonic()
        last_project, fifo_due = {}, set()
        while True:
            for ident, (task, *_) in list(active.items()):
                if task.done():
                    await task
                    del active[ident]
            pending = store.pending()
            if not pending and not active:
                # Release the lock before returning; submitters recheck after enqueue.
                if closed is not None:
                    if closed.is_set():
                        break
                    await _wait_for_work(store, closed)
                    continue
                if time.monotonic() - idle > idle_seconds:
                    break
            else:
                idle = time.monotonic()
            if pending:
                try:
                    # Polling only needs scheduling settings, never CLI or signature probes.
                    agents = load_agents(resolve_for=())
                except (OSError, ValueError) as exc:
                    for row in pending:
                        if store.claim(row["id"]):
                            store.finish(row["id"], "failed", {"error": {"kind": "configuration", "message": str(exc)}})
                    continue
                _dispatch(store, manager.root, agents, pending, active, last_project, fifo_due)
            await asyncio.sleep(.15)
    # Cover a submission racing with idle exit. A later submission starts its own worker.
    if store.pending():
        await ensure_worker(manager.root)
