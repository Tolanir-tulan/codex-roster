"""Account-scoped Codex model discovery and secondary text task preferences."""
import asyncio
import json
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import roles
from .codex_quota import app_server_query
from .profile_manager import config_root, load_agents
from .storage import Store

SECONDARY = "codex-secondary"
AUTO = "automatic"
PREFERRED = ("gpt-6.3-astra", "ultra")
_TOKEN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}")
_UNAVAILABLE = "目前無法確認副 Codex 的模型清單，請確認登入後重新整理，或明確選擇 Automatic。"


def _valid(token):
    return isinstance(token, str) and _TOKEN.fullmatch(token) is not None


async def _inventory(call):
    # A signed-out CLI may still advertise a built-in inventory.
    account = await call("account/read", {"refreshToken": False})
    if not isinstance(account, dict) or not isinstance(account.get("account"), dict):
        raise PermissionError
    models, seen = {}, set()
    cursor = None
    for _ in range(20):
        page = await call("model/list", {"includeHidden": False, "limit": 100, "cursor": cursor})
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise ValueError
        for entry in page["data"]:
            if not isinstance(entry, dict) or entry.get("hidden") or entry.get("isHidden"):
                continue
            token = entry.get("model") or entry.get("id")
            if not _valid(token) or token == AUTO:
                continue
            efforts = []
            for item in entry.get("supportedReasoningEfforts") or []:
                value = item.get("reasoningEffort") if isinstance(item, dict) else item
                if _valid(value) and value != AUTO and value not in efforts:
                    efforts.append(value)
            default = entry.get("defaultReasoningEffort")
            title = entry.get("displayName")
            models[token] = {"model": token, "displayName": title if isinstance(title, str) and title else token,
                             "efforts": efforts, "defaultReasoningEffort": default if default in efforts else None}
        cursor = page.get("nextCursor")
        if cursor is None:
            return list(models.values())
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise ValueError
        seen.add(cursor)
    raise ValueError


@dataclass(eq=False)
class _InventoryRead:
    source: tuple[str, str, bool]
    identity: str | None
    task: asyncio.Task
    waiters: int = 0


_inflight: dict[tuple[asyncio.AbstractEventLoop, Path], set[_InventoryRead]] = {}


def _profile_identity(scope):
    _, home = scope
    identity = roles.profile_id(home)
    # An observed logout or switch invalidates all reads for this home, even
    # if the original account signs back in before the CLI responds.
    for read in _inflight.get(scope, ()):
        if read.identity != identity:
            read.identity = None
    return identity


async def _shared_inventory(agent, scope, identity):
    # Agent paths are resolved at load time. The app-server still checks the
    # launch executable and live account. Model and effort are caller choices.
    source = (agent.id, agent.executable, agent.auto_executable)
    read = next((item for item in _inflight.get(scope, ())
                 if item.source == source and item.identity == identity and not item.task.done()), None)
    if read is None:
        task = asyncio.create_task(app_server_query(agent, _inventory, timeout=12))
        read = _InventoryRead(source, identity, task)
        _inflight.setdefault(scope, set()).add(read)
    read.waiters += 1
    try:
        models = await asyncio.shield(read.task)
        if read.identity is None:
            raise PermissionError
        if read.waiters > 1:
            # An inventory consumer must not be able to change a pending selection.
            return [{**model, "efforts": model["efforts"].copy()} for model in models]
        return models
    finally:
        read.waiters -= 1
        if not read.waiters:
            pending = _inflight[scope]
            pending.remove(read)
            if not pending:
                del _inflight[scope]
            if not read.task.done():
                read.task.cancel()
                await asyncio.gather(read.task, return_exceptions=True)
            elif not read.task.cancelled():
                read.task.exception()  # Failure can race the last waiter's cancellation.


async def inventory(agent):
    if not agent or agent.provider != "codex" or not agent.enabled or not agent.profile_directory or not agent.executable:
        return [], "找不到可用的副 Codex CLI 或獨立設定檔。"
    try:
        scope = (asyncio.get_running_loop(), agent.profile_directory)
        identity = _profile_identity(scope)
        if identity:
            models = await _shared_inventory(agent, scope, identity)
        else:
            # Without stable account metadata, always perform a private read.
            models = await app_server_query(agent, _inventory, timeout=12)
        if _profile_identity(scope) != identity:
            return [], _UNAVAILABLE
    except TimeoutError:
        return [], "副 Codex 模型清單查詢逾時，請重新整理或選擇 Automatic。"
    except (OSError, ValueError, TypeError, asyncio.LimitOverrunError):
        return [], _UNAVAILABLE
    return models, "" if models else _UNAVAILABLE


def _preference(agent):
    try:
        with (config_root() / "codex-model.json").open("rb") as stream:
            data = json.loads(stream.read(4097))
    except FileNotFoundError:
        return (agent.model, AUTO) if agent and agent.model else PREFERRED
    except (ValueError, RecursionError):
        raise ValueError("副 Codex 模型設定損毀，請重新選擇。") from None
    if not isinstance(data, dict) or not all(_valid(data.get(k)) for k in ("model", "reasoning_effort")):
        raise ValueError("副 Codex 模型設定無效，請重新選擇。")
    return data["model"], data["reasoning_effort"]


def _save(model, effort):
    target = config_root() / "codex-model.json"
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(json.dumps({"model": model, "reasoning_effort": effort}).encode("ascii"))
    try:
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)


def _validate(models, model, effort, reason):
    if not _valid(model) or not _valid(effort):
        raise ValueError("無效的模型或推理強度。")
    if model == AUTO:
        if effort != AUTO:
            raise ValueError("指定推理強度時，請先指定模型版本。")
        return None, None
    if reason:
        raise ValueError(reason)
    option = next((item for item in models if item["model"] == model), None)
    if not option:
        raise ValueError(f"副帳號的可用清單沒有 {model}，請重新選擇模型或 Automatic。")
    if effort != AUTO and effort not in option["efforts"]:
        raise ValueError(f"副帳號未提供 {model} 的 {effort} 推理強度，請重新選擇。")
    return model, None if effort == AUTO else effort


async def resolve_selection(agent, model=None, reasoning_effort=None):
    """Per-task overrides take precedence. Never infer an effort for a different model."""
    if model is None:
        model, preferred = _preference(agent)
        if reasoning_effort is None:
            reasoning_effort = preferred
    elif reasoning_effort is None:
        reasoning_effort = AUTO
    models, reason = ([], "") if model == AUTO else await inventory(agent)
    return _validate(models, model, reasoning_effort, reason)


async def page(model=None, reasoning_effort=None, *, include_tasks=True):
    from . import routing

    agents = load_agents()
    settings = routing.read_settings()
    key = SECONDARY
    if any(settings.get(field) for field in roles.ROLES.values()):
        key = roles.bindings(settings, roles.signed_in(agents))[SECONDARY]
    agent = agents.get(key)
    models, reason = await inventory(agent)
    saved = False
    try:
        if model is not None or reasoning_effort is not None:
            _validate(models, model, reasoning_effort, reason)
            _save(model, reasoning_effort)
            saved = True
        else:
            model, reasoning_effort = _preference(agent)
            _validate(models, model, reasoning_effort, reason)
    except ValueError as exc:
        reason = str(exc)
    fields = ("task_id", "task_name", "status", "requested_model", "requested_reasoning_effort",
              "actual_model", "actual_reasoning_effort", "actual_source")
    tasks = []
    if include_tasks:
        tasks = [{k: row.get(k) for k in fields} for row in Store(config_root()).listing(agent_id=key)]
    return dict(models=models, model=model, reasoning_effort=reasoning_effort, reason=reason,
                available=bool(models), saved=saved, tasks=tasks)
