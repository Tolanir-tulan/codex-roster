"""Fetch subscription quota through documented Google CLI commands."""
import asyncio
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import tempfile

from .process_manager import run_process
from .profile_manager import agent_env
from .providers import command_env, validate_workspace


_AGY_MANUAL = "可在 Antigravity CLI 執行 /usage 查看。"
_GEMINI_MANUAL = "可在 Gemini CLI 執行 /stats model 查看。"
_AGY_VERSION = re.compile(r"\s*(?:agy\s+)?v?(\d+)\.(\d+)\.(\d+)(?:[-+][\w.-]+)?\s*", re.I)


def _status(note):
    return [{"label": "", "remaining": None, "reset": "", "note": note}]


def _label(value):
    if isinstance(value, str) and re.fullmatch(r"[\w .()+/-]{1,80}", value):
        return value.strip()
    return ""


def _reset(value):
    if isinstance(value, str) and len(value) <= 40:
        try:
            if datetime.fromisoformat(value).tzinfo is not None:
                return value
        except ValueError:
            pass
    return ""


def quota_token(value):
    return hashlib.sha256(str(value).encode()).hexdigest()


def _quota_key(item, known):
    # Older CLI payloads supply only the provider's group/bucket enum names.
    name = _label(item.get("name")).casefold()
    if item.get("id") is not None:
        return quota_token(item["id"])
    return known.get(name) or quota_token(name)


def _parse_usage(raw, *, overview=False):
    try:
        payload = json.loads(raw.lstrip("\ufeff"))
        groups = payload["command"]["data"]["groups"]
    except (ValueError, KeyError, TypeError):
        return []
    if not isinstance(groups, list):
        return []
    account = payload.get("account") if overview else None
    identity = quota_token(account) if isinstance(account, str) and account.strip() else ""
    rows = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict):
                continue
            label = " · ".join(filter(None, (_label(group.get("name")), _label(bucket.get("name")))))
            if not label:
                continue
            fraction = bucket.get("remaining_fraction")
            disabled = bucket.get("disabled") is True
            remaining = None
            if not disabled and type(fraction) in (int, float) and 0 <= fraction <= 1:
                remaining = round(fraction * 100, 2)
            note = "此額度時段目前無法使用。" if disabled else ""
            if remaining is None and not note:
                note = "此額度未提供剩餘百分比。"
            pool = _quota_key(group, {"gemini models": "gemini", "claude and gpt models": "claude_gpt"})
            period = _quota_key(bucket, {"five hour limit remaining": "five_hour", "5-hour": "five_hour",
                                         "weekly limit remaining": "weekly", "weekly": "weekly"})
            rows.append({"pool": pool, "window": period, "label": label, "remaining": remaining, "reset": _reset(bucket.get("reset_time")), "note": note})
            if overview:
                rows[-1].update(identity=identity, disabled=disabled)
    return rows


async def _not_cancelled():
    return False


async def _run(executable, args, cwd, env, timeout):
    return await run_process([str(executable), *args], cwd, env, None, timeout, _not_cancelled,
                             lambda _: None, anonymous_pipes=True)


_SIGNED_OUT = re.compile(r"authentication.{0,15}required|not logged in|not authenticated|no credentials|sign in", re.I)
_TRANSIENT = re.compile(r"timed? ?out|temporarily unavailable|connection reset|sharing violation|"
                        r"being used by another process|resource busy|database is locked|mkdir .*already exists", re.I)


def _retryable(result, usage):
    out, err, code, state = result
    if state != "completed":
        return state == "timed_out"
    if code:
        diagnostic = out + "\n" + err
        return not _SIGNED_OUT.search(diagnostic) and bool(_TRANSIENT.search(diagnostic))
    # A successful exit can still leave a short read. Do not accept a
    # partial object, or retry a valid but unsupported response schema.
    body = out.lstrip("\ufeff").strip()
    return not body or (usage and body.startswith("{") and not body.endswith("}"))


async def _probe(executable, args, cwd, env, budget):
    # Retry once within the original stage budget. Never repeat a legacy
    # slash command or an explicit authentication/configuration failure.
    clock = asyncio.get_running_loop().time
    deadline = clock() + budget
    if args[0] == "-p":
        return await _run(executable, args, cwd, env, budget)
    try:
        result = await _run(executable, args, cwd, env, budget * .65)
    except OSError as exc:
        if not isinstance(exc, (PermissionError, BlockingIOError, ConnectionError)) and getattr(exc, "winerror", None) not in (32, 33):
            raise
        if deadline - clock() < 1:
            raise
    else:
        if not _retryable(result, args[0] == "usage") or deadline - clock() < 1:
            return result
    await asyncio.sleep(.25)
    remaining = deadline - clock()
    if remaining <= 0:
        raise TimeoutError()
    return await _run(executable, args, cwd, env, remaining)


async def google_quota(agent, *, overview=False) -> list[dict]:
    if agent.provider == "gemini":
        prefix = "Gemini CLI 尚未安裝或無法執行。" if not agent.executable else "Gemini CLI 未提供非互動式額度查詢。"
        return _status(prefix + _GEMINI_MANUAL)
    if agent.provider != "antigravity":
        return _status("此提供者未提供 Google 額度查詢。")

    executable = Path(agent.executable) if agent.executable else None
    if not executable or not executable.is_absolute() or executable.suffix.lower() in {".cmd", ".bat", ".ps1"}:
        return _status("找不到可執行的 Antigravity CLI。" + _AGY_MANUAL)

    stage = "準備環境"
    try:
        env = command_env(agent, "read_only", agent_env(agent))
        directory = tempfile.TemporaryDirectory(prefix="ai-bridge-quota-")
        try:
            cwd = Path(directory.name)
            stage = "查詢版本"
            version_text, _, code, state = await _probe(executable, ["--version"], cwd, env, 5)
            if state == "timed_out":
                return _status("Antigravity CLI 版本查詢逾時。" + _AGY_MANUAL)
            version = _AGY_VERSION.fullmatch(version_text) if state == "completed" and code == 0 else None
            if version is None:
                return _status("無法確認 Antigravity CLI 版本。" + _AGY_MANUAL)
            minimum = tuple(map(int, version.groups()))
            if minimum < (1, 1, 11):
                return _status("此版本的 Antigravity CLI 未提供非互動式額度查詢。" + _AGY_MANUAL)
            stage = "檢查設定"
            validate_workspace(agent, cwd)
            stage = "查詢額度"
            # Older supported releases handle the built-in slash command locally.
            # The dedicated command introduced in 1.5.22 also avoids a model turn.
            args = ["usage", "--json"] if minimum >= (1, 5, 22) else ["-p", "/usage", "--output-format", "json"]
            stdout, stderr, code, state = await _probe(executable, args, cwd, env, 12)
        finally:
            # Windows can deny cleanup after a successful command. Preserve the
            # actual command outcome, including signed-out and timeout responses.
            try:
                directory.cleanup()
            except OSError:
                pass
    except ValueError:
        return _status("目前的 Antigravity CLI 設定無法安全地自動查詢額度。" + _AGY_MANUAL)
    except PermissionError:
        return _status(f"Antigravity CLI {stage}時存取遭拒。" + _AGY_MANUAL)
    except TimeoutError:
        return _status(f"Antigravity CLI {stage}逾時。" + _AGY_MANUAL)
    except OSError:
        return _status(f"Antigravity CLI {stage}失敗。" + _AGY_MANUAL)

    if state == "timed_out":
        return _status("Antigravity CLI 額度查詢逾時。" + _AGY_MANUAL)
    diagnostic = (stdout + stderr).lower()
    if code or state != "completed":
        if _SIGNED_OUT.search(diagnostic):
            return [dict(_status("請先登入 Antigravity CLI。" + _AGY_MANUAL)[0], signed_out=True)]
        if "mkdir " in diagnostic:
            return _status("Antigravity CLI 無法建立所需目錄。" + _AGY_MANUAL)
        if _TRANSIENT.search(diagnostic):
            return _status("Antigravity CLI 暫時無法取得額度，請稍後重試。" + _AGY_MANUAL)
        return _status("Antigravity CLI 未能取得額度。" + _AGY_MANUAL)
    return _parse_usage(stdout, overview=overview) or _status("Antigravity CLI 未回傳可辨識的額度資料。" + _AGY_MANUAL)
