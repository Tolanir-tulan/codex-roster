"""Bounded, display-only task history for Roster. Never forward provider text."""
import re
import tomllib

from .codex_models import _valid
from .security import redact
from .storage import TERMINAL


_PROVIDERS = {"codex": "Codex", "claude": "Claude Code", "gemini": "Gemini CLI", "antigravity": "Antigravity"}
_STEPS = {
    "Waiting for a worker slot": "等待執行空位", "Checking provider": "檢查服務狀態",
    "Provider process starting": "啟動服務程式", "Receiving provider output": "接收回應",
    "Session started": "已建立工作階段", "Turn started": "開始處理",
    "Working on an item": "處理項目中", "Finished an item": "已完成一個項目",
    "Using a tool": "使用工具中", "Received tool result": "已收到工具結果",
    "Working on a step": "執行步驟中", "Writing a response": "撰寫回應中",
    "Received final result": "已收到最終結果", "Turn completed": "本輪已完成",
    "Cancelled before execution": "執行前已取消",
}
_ERRORS = {
    "authentication": "請確認服務的登入狀態。", "authentication_required": "服務要求重新登入。",
    "rate_limited": "已達額度或頻率上限，請稍後再試。",
    "permission_denied": "存取遭拒，請檢查檔案與沙箱權限。",
    "configuration": "無法使用代理，請檢查設定與登入狀態。",
    "unsupported_capability": "目前的 CLI 版本不支援必要選項。",
    "invalid_response": "服務未傳回完整回應。", "provider_error": "服務執行失敗，請檢查 CLI 狀態。",
    "workspace": "無法準備工作區，請確認目錄與權限。", "review": "無法檢查工作區變更。",
    "timed_out": "已超過執行時限。", "interrupted": "背景執行程序中斷，任務未自動重試。",
}


def _progress(note):
    match = re.fullmatch(r"(.+?) \(([0-9]{1,10}) characters received\)", note)
    if match and match[1] in _STEPS:
        return f"{_STEPS[match[1]]}（已接收 {int(match[2]):,} 字元）"
    return _STEPS.get(note, "")


def _task(store, row, providers):
    data = store.summary(row)
    status = row["status"]
    error = data["error"] or {}
    summary = ""
    if status == "failed":
        summary = _ERRORS.get(error.get("kind"), "任務執行失敗，請檢查代理設定後重試。")
        if error.get("field") == "working_directory":
            summary = "無法存取工作目錄，請確認路徑與讀取權限。"
        elif error.get("field") == "codex_executable":
            summary = "找不到 codex.exe 或無法驗證其安全性，已停止派送。"
    elif status in ("timed_out", "interrupted"):
        summary = _ERRORS[status]
    # Project only known metadata. In particular, error.message can include CLI output.
    task = {key: data[key] for key in ("task_id", "agent_id", "created_at", "started_at", "elapsed_seconds")}
    title = " ".join(data["task_name"].split())
    if re.search(r"(?i)\b(?:prompt|token|secret|stdout|stderr)\s*[:=]", title):
        title = "已隱藏任務名稱"
    task.update(task_name=title[:200], provider=providers.get(row["agent"]),
                status=status if status in TERMINAL or status in ("queued", "running") else "unknown",
                ended_at=row["ended"], cancel_requested=bool(row["cancel"]), progress=_progress(row["progress"]),
                error_summary=summary)
    for key in ("requested_model", "requested_reasoning_effort", "actual_model", "actual_reasoning_effort"):
        if _valid(data[key]):
            task[key] = data[key]
    if data["actual_source"] == "turn_context":
        task["actual_source"] = "turn_context"
    return task


async def snapshot(manager, cancel=None):
    if cancel is not None:
        if not re.fullmatch(r"[0-9a-f]{32}", cancel):
            raise ValueError("Invalid task ID")
        await manager.cancel_task(cancel)
    # History stores the agent ID. Read its configured provider without resolving CLI executables.
    with (manager.root / "agents.toml").open("rb") as stream:
        agents = tomllib.load(stream).get("agents", [])
    providers = {item["id"]: _PROVIDERS.get(item.get("provider")) for item in agents}
    with manager.store.db() as db:
        rows = db.execute("SELECT * FROM tasks ORDER BY status='running' DESC, status='queued' DESC, "
                          "created DESC LIMIT 100")
        return redact([_task(manager.store, row, providers) for row in rows])
