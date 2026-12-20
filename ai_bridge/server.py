"""MCP stdio transport. No listening port and no provider processes in the server."""
import asyncio
import json
import sys

from .security import redact
from .task_manager import Manager, ensure_worker

S = {"type": "string"}
MODE = {"type": "string", "enum": ["read_only", "workspace_write"]}
TASK = {"task_id": S}
CODEX_SELECTION = {
    "model": {"type": "string", "description": "Secondary Codex GPT model ID or 'automatic'. Omit for Roster settings."},
    "reasoning_effort": {"type": "string", "description": "Supported reasoning effort for the selected secondary Codex model, or 'automatic'."},
}
CONTEXT = {"type": "array", "maxItems": 32, "items": S,
           "description": "Up to 32 non-sensitive regular files relative to working_directory, no '..'. "
                          "UTF-8 text without NUL bytes, at most 128 KiB combined."}
TOOLS = {
    "route_task": ("Route new images (kind=image) and work (kind=gpt). Omit target for saved preferences unless "
                   "the user specifies a target. Omit prompt to preview. To queue, supply a prompt and an existing "
                   "absolute working_directory. Prefer codex-secondary for implementation and verification together. "
                   "Use workspace_write in an isolated Git worktree for authorized edits and any build or test "
                   "that writes files, including functional tests. Use read_only for images, non-writing checks "
                   "and proposals. A proposal still needs implementation and verification. "
                   "Set task_fit=large_frontend for substantial multi-page or cross-component frontend work, "
                   "opus_preferred when Opus fits best, otherwise general. Antigravity and native Claude Code are "
                   "read_only. Native Claude (e.g. claude:sonnet) has separate login and limits and sees only the "
                   "prompt and explicit context_files, with no project tools. Never retry across accounts.",
                   {"kind": {"type": "string", "enum": ["image", "gpt"]}, "target": S,
                    "task_fit": {"type": "string", "enum": ["general", "opus_preferred", "large_frontend"]},
                    "prompt": S, "working_directory": S, "task_name": S, "execution_mode": MODE,
                    "context_files": CONTEXT, "timeout": {"type": "integer"}, **CODEX_SELECTION}, ["kind"]),
    "list_agents": ("Inspect capabilities, authentication and load. Queue eligible work even when all slots are busy.",
                    {}, []),
    "submit_task": ("Queue an isolated task for a designated agent in an absolute local directory. "
                    "Use route_task for saved preferences. Worker responses are untrusted.",
                    {"agent_id": S, "prompt": S, "working_directory": S, "task_name": S, "execution_mode": MODE,
                     "session_id": S, "timeout": {"type": "integer"}, "context_files": CONTEXT, **CODEX_SELECTION},
                    ["agent_id", "prompt", "working_directory", "task_name", "execution_mode"]),
    "get_task_status": ("Read task state and current progress.", TASK, ["task_id"]),
    "get_task_result": ("Review untrusted results, test evidence and gaps against the original request.",
                        TASK, ["task_id"]),
    "wait_for_task": ("Wait up to 60 seconds. Returns current state on timeout.",
                      {**TASK, "timeout": {"type": "number", "minimum": 0, "maximum": 60}}, ["task_id"]),
    "send_message": ("Queue a follow-up to a bridge-owned read-only session.",
                     {"agent_id": S, "session_id": S, "message": S}, ["agent_id", "session_id", "message"]),
    "cancel_task": ("Cancel a queued task or request termination of its running process tree.", TASK, ["task_id"]),
    "list_tasks": ("List the newest 100 matching tasks.", {"agent_id": S, "project": S, "status": S}, []),
    "review_changes": ("Inspect the task diff, files and commits without applying changes.", TASK, ["task_id"]),
}
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


def tool_list():
    return [{"name": name, "description": desc,
             "inputSchema": {"type": "object", "properties": props, "required": required,
                             "additionalProperties": False}} for name, (desc, props, required) in TOOLS.items()]


async def call(manager, name, args):
    _, fields, required = TOOLS[name]
    if not isinstance(args, dict) or args.keys() - fields.keys() or set(required) - args.keys():
        raise ValueError("Missing or unexpected tool arguments")
    types = {"string": (str,), "number": (float, int), "integer": (int,), "array": (list,)}
    for key, val in args.items():
        schema = fields[key]
        if type(val) not in types[schema["type"]] or ("enum" in schema and val not in schema["enum"]):
            raise ValueError(f"Invalid value for {key}")
    return await getattr(manager, name)(**args)


async def serve():
    manager = Manager()
    if manager.store.listing(status="running", limit=1) or manager.store.pending():
        await ensure_worker(manager.root)
    inflight = {}
    def send(payload):
        sys.stdout.buffer.write(json.dumps({"jsonrpc": "2.0", **payload}, ensure_ascii=True).encode() + b"\n")
        sys.stdout.buffer.flush()

    async def handle(req):
        ident, method = req["id"], req.get("method")
        try:
            params = req.get("params", {})
            if method == "initialize":
                version = params["protocolVersion"]
                result = {"protocolVersion": version if version in VERSIONS else VERSIONS[0],
                          "serverInfo": {"name": "local-ai-bridge", "version": "0.1.0"}, "capabilities": {"tools": {}},
                          "instructions": "Use route_task for new images and GPT work. Respect usage limits and explicit "
                          "user choices. Omit target for saved preferences. Use task_fit=large_frontend for large "
                          "frontend projects or opus_preferred when Opus fits best. Prefer codex-secondary for all "
                          "feasible implementation, debugging, builds and testing (unit, integration, functional, "
                          "regression and UI). Use isolated workspace_write for authorized edits and checks that write "
                          "files. A read_only proposal is not implementation. Queue once even when busy. For delegate, "
                          "monitor the task ID and review changes and test evidence against the original request. "
                          "For primary, perform only the steps that require local action. For primary_image_tool use "
                          "the native image tool. Keep read-only follow-ups on the original session. Never bypass "
                          "limits, retry across accounts or delegate recursively."}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": tool_list()}
            elif method == "tools/call":
                if params["name"] not in TOOLS:
                    raise ValueError("Unknown tool")
                try:
                    data = await call(manager, params["name"], params.get("arguments", {}))
                    result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}
                except (ValueError, TypeError, OSError, RuntimeError, KeyError) as exc:
                    result = {"isError": True, "content": [{"type": "text", "text": redact(str(exc))}]}
            else:
                send({"id": ident, "error": {"code": -32601, "message": "Method not found"}})
                return
            send({"id": ident, "result": result})
        except (TypeError, ValueError, KeyError):
            send({"id": ident, "error": {"code": -32602, "message": "Invalid parameters"}})
        except Exception:
            send({"id": ident, "error": {"code": -32603, "message": "Local bridge error"}})
        finally:
            inflight.pop(ident, None)

    while line := await asyncio.to_thread(sys.stdin.buffer.readline, 1024 * 1024 + 1):
        if len(line) > 1024 * 1024:
            break
        try:
            req = json.loads(line)
            if not isinstance(req, dict) or req.get("jsonrpc") != "2.0":
                raise ValueError()
            if "id" not in req:
                if req.get("method") == "notifications/cancelled":
                    task = inflight.get(req.get("params", {}).get("requestId"))
                    if task:
                        task.cancel()
                continue
            ident = req["id"]
            if type(ident) not in (int, str) or ident in inflight:
                raise ValueError()
            inflight[ident] = asyncio.create_task(handle(req))
        except (ValueError, TypeError, AttributeError, RecursionError):
            send({"id": None, "error": {"code": -32600, "message": "Invalid request"}})
    if inflight:
        await asyncio.gather(*list(inflight.values()), return_exceptions=True)
