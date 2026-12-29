"""Codex exec with ChatGPT login and an explicit sandbox."""
import asyncio
import base64
import json
import os
from datetime import datetime
from pathlib import Path
import re
import sys
from weakref import WeakValueDictionary

from ._guard import reject_paths, windows_program_data
from ._output import json_objects, text_field
from ..process_manager import run_process


MODES = ("read_only", "workspace_write")
HELP = ["exec", "--help"]
RESUME_FLAGS = ("--ignore-user-config", "--ignore-rules", "--json", "--config")
LOGIN_STATUS = ["-c", 'cli_auth_credentials_store="file"', "login", "status"]
_DISABLED = (
    "hooks", "plugins", "apps", "remote_plugin", "computer_use", "browser_use",
    "browser_use_external", "browser_use_full_cdp_access",
    "in_app_browser", "skill_mcp_dependency_install", "request_permissions_tool",
    "mcp_2026_07_28", "multi_agent", "multi_agent_v2", "daemon_auto_start", "code_mode",
)


def supports(version, help_text):
    return all(flag in help_text for flag in (*RESUME_FLAGS, "--sandbox", "--skip-git-repo-check"))


def authentication(code, output):
    message = output.lower()
    if code == 0 and "logged in using chatgpt" in message:
        return "authenticated"
    if "not logged in" in message or "logged in using an api key" in message:
        return "required"
    return "unknown"


def validate_customizations(agent, workspace):
    if os.name == "nt":
        system = windows_program_data() / "OpenAI" / "Codex"
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Policies\OpenAI\Codex") as key:
                winreg.QueryValueEx(key, "RequirementsPath")
        except FileNotFoundError:
            pass
        else:
            raise ValueError("Codex has administrator-managed requirements")
    else:
        system = Path("/etc/codex")
    reject_paths(system, ("config.toml", "requirements.toml", "managed_config.toml", "hooks.json"), "Codex")
    if sys.platform == "darwin":
        reject_paths(Path("/Library/Managed Preferences"),
                     ("com.openai.codex.plist", f"{Path.home().name}/com.openai.codex.plist"), "Codex")
    if agent.profile_directory:
        reject_paths(agent.profile_directory, (".env", "requirements.toml", "managed_config.toml", "hooks.json"), "Codex")
    if workspace is None:
        return
    for directory in (workspace, *workspace.parents):
        if directory == Path.home() and directory != workspace:
            # The real home is not the provider's CODEX_HOME or a project.
            break
        reject_paths(directory, (".env", ".codex/.env", ".codex/config.toml", ".codex/hooks.json", ".codex/rules"), "Codex")
        if (directory / ".git").exists():
            break


def _config():
    config = [
        'cli_auth_credentials_store="file"', 'forced_login_method="chatgpt"',
        'model_provider="openai"', 'approval_policy="never"',
        'web_search="disabled"', 'allow_login_shell=false', 'hooks={}', 'mcp_servers={}', 'plugins={}',
        'projects={}', 'sandbox_workspace_write.network_access=false',
        'sandbox_workspace_write.writable_roots=[]', 'sandbox_workspace_write.exclude_slash_tmp=true',
        'sandbox_workspace_write.exclude_tmpdir_env_var=true',
        *(f"features.{name}=false" for name in _DISABLED),
    ]
    if os.name == "nt":
        config.extend(('windows.sandbox="unelevated"', 'features.prefer_mxc=true'))
    return config


def command(model, mode, session, prompt, *, reasoning_effort=None):
    sandbox = "read-only" if mode == "read_only" else "workspace-write"
    config = [*_config(), f'sandbox_mode="{sandbox}"']
    if reasoning_effort is not None:
        if not isinstance(reasoning_effort, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", reasoning_effort):
            raise ValueError("Invalid Codex reasoning effort")
        config.append("model_reasoning_effort=" + json.dumps(reasoning_effort))
    args = ["exec", "--json", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
            "--sandbox", sandbox]
    for value in config:
        args.extend(("-c", value))
    if model:
        args.extend(("--model", model))
    if session:
        args.extend(("resume", session))
    return args + ["-"], prompt.encode("utf-8")


# PowerShell can silently start in its install directory when the token cannot
# traverse the requested cwd. Check both locations and read by relative path.
# Only an explicit denial on the directory permits making a private copy.
_READ_CHECK = r"""
$ErrorActionPreference = 'Stop'
$paths = ConvertFrom-Json -InputObject '__PATHS__'
try {
    $null = Get-ChildItem -Force -LiteralPath $paths.root | Select-Object -First 1
} catch {
    if ($_.CategoryInfo.Category -eq 'PermissionDenied' -or $_.Exception -is [UnauthorizedAccessException]) {
        'directory-denied'
        exit 0
    }
    exit 1
}
if ($PWD.ProviderPath -ine $paths.root -or [Environment]::CurrentDirectory -ine $paths.root) { exit 2 }
foreach ($file in $paths.files) {
    $null = Get-Content -LiteralPath $file -Encoding Byte -TotalCount 1
}
'readable'
"""


def read_check_command(executable, cwd, samples):
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    # Keep paths literal even with PowerShell metacharacters and smart quotes.
    paths = json.dumps({"root": str(cwd), "files": samples}, ensure_ascii=True).replace("'", r"\u0027")
    script = _READ_CHECK.replace("__PATHS__", paths)
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    args = [executable]
    for value in _config():
        args.extend(("-c", value))
    return [*args, "sandbox", "--include-managed-config", "--cd", str(cwd),
            "--permission-profile", ":read-only", "--", str(shell), "-NoProfile",
            "-NonInteractive", "-EncodedCommand", encoded]


# A contended semaphore holds its loop. Keep it only while probes are using it.
_read_slots = WeakValueDictionary()
_READ_CHECK_TIMEOUT = 45


async def check_read_access(executable, cwd, samples, env, timeout, cancelled):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    slots = _read_slots.setdefault(loop, asyncio.Semaphore(2))
    # Only sandbox probes share these slots. Queue time comes out of the
    # caller's budget, and worker cancellation is signalled by a callback.
    while True:
        if await cancelled():
            return "cancelled"
        remaining = deadline - loop.time()
        if remaining <= 0:
            return "timed_out"
        try:
            async with asyncio.timeout(min(0.1, remaining)):
                await slots.acquire()
            break
        except TimeoutError:
            continue
    try:
        if await cancelled():
            return "cancelled"
        args = read_check_command(executable, cwd, samples)
        remaining = deadline - loop.time()
        if remaining <= 0:
            return "timed_out"
        out, _, code, state = await run_process(args, cwd, env, None, min(remaining, _READ_CHECK_TIMEOUT),
                                              cancelled, lambda _: None)
    finally:
        slots.release()
    if state != "completed":
        return state
    if loop.time() >= deadline:
        return "timed_out"
    marker = out.strip()
    if code or marker not in ("readable", "directory-denied"):
        raise RuntimeError("Codex sandbox could not verify working_directory and relative file access")
    return marker


def workspace_denied(stdout, *directories):
    """A completed turn can still contain a failed workspace command."""
    roots = "|".join(re.escape(str(directory)) for directory in directories)
    root = re.compile(f"(?:{roots})" + r"""(?=$|[\r\n'":)\\])""", re.I)
    for event in json_objects(stdout):
        item = event.get("item")
        if (event.get("type") != "item.completed" or not isinstance(item, dict)
                or item.get("type") != "command_execution"
                or not (item.get("status") == "failed" or item.get("exit_code"))):
            continue
        output = text_field(item.get("aggregated_output")) or ""
        command = text_field(item.get("command")) or ""
        if (re.search(r"UnauthorizedAccess|PermissionDenied|permission denied|access (?:is )?denied", output, re.I)
                and root.search((output + "\n" + command).replace("/", "\\"))):
            return True
    return False


def parse(stdout):
    response = session = error = None
    completed = False
    for event in json_objects(stdout):
        match event.get("type"):
            case "thread.started":
                session = text_field(event.get("thread_id"))
            case "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    response = text_field(item.get("text"))
            case "turn.completed":
                completed = True
                error = None
            case "turn.failed":
                error = event.get("error") or "The turn failed"
            case "error":
                error = event.get("message") or "The provider emitted an error"
    if not completed and not error:
        response = None
    return response, session, error


def _rollout(home, session):
    # A session is always supplied by the CLI or a bridge-owned resume.
    if not home or not session or not re.fullmatch(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", session, re.I):
        return None
    files = list((home / "sessions").glob(f"????/??/??/rollout-*-{session}.jsonl"))
    if len(files) == 1:
        path = files[0]
        if path.resolve() == path and path.is_file() and path.stat().st_nlink == 1:
            return path
    return None


def resume_offset(home, session):
    if not session:
        return 0
    try:
        path = _rollout(home, session)
        return path.stat().st_size if path else None
    except (OSError, RuntimeError):
        return None


# CLI 0.178 adds a sequence number before the event type.
_TURN_CONTEXT = re.compile(
    rb'^\{\s*"timestamp"\s*:\s*"[^"]+"\s*,\s*(?:"ordinal"\s*:\s*\d+\s*,\s*)?"type"\s*:\s*"turn_context"\s*,'
)


def turn_metadata(home, session, offset, started):
    """Use only fresh, unambiguous CLI turn_context metadata, never response text."""
    if offset is None:
        return {}
    try:
        path = _rollout(home, session)
        if not path:
            return {}
        contexts = set()
        with path.open("rb") as stream:
            stream.seek(offset)
            for line in stream:
                # Skip messages and tool output without decoding their contents.
                if not _TURN_CONTEXT.match(line):
                    continue
                event = json.loads(line)
                if event["type"] != "turn_context" or datetime.fromisoformat(event["timestamp"]).timestamp() < started:
                    continue
                data = event["payload"]
                model = data.get("model")
                effort = data.get("effort")
                if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", model):
                    return {}
                if not isinstance(effort, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", effort):
                    effort = None
                contexts.add((data.get("turn_id"), model, effort))
        if len(contexts) == 1:
            _, model, effort = contexts.pop()
            return {"actual_model": model, "actual_reasoning_effort": effort, "actual_source": "turn_context"}
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, AttributeError, OverflowError):
        pass  # Missing telemetry must not change the provider outcome.
    return {}
