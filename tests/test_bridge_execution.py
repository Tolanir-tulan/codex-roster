import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ai_bridge import process_manager, profile_manager, providers, routing, task_manager, workspace
from ai_bridge.process_manager import run_process
from ai_bridge.workspace import prepare, review


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class BackgroundProcessTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.name == "nt", "Windows console and job gate")
    async def test_bootstrap_and_provider_have_separate_hidden_consoles_and_cancel(self):
        # A headless test runner can itself have a null HWND. Check console
        # membership too, so sharing the parent's console fails the test.
        probe = """
import ctypes, json, os
kernel = ctypes.windll.kernel32
pids = (ctypes.c_ulong * 8)()
count = kernel.GetConsoleProcessList(pids, len(pids))
print(json.dumps([os.getpid(), kernel.GetConsoleWindow(), list(pids[:count])]), flush=True)
"""
        provider = probe + "import sys, time\nprint('ready', file=sys.stderr, flush=True)\ntime.sleep(15)"
        progress = []

        async def cancel_when_ready():
            return "ready" in "".join(progress)

        with patch.object(process_manager, "_WINDOWS_BOOTSTRAP", probe + process_manager._WINDOWS_BOOTSTRAP):
            out, err, _, state = await run_process(
                [sys._base_executable, "-I", "-S", "-c", provider], Path.cwd(), os.environ.copy(),
                None, 5, cancel_when_ready, progress.append, anonymous_pipes=True)
        self.assertEqual((err.strip(), state), ("ready", "cancelled"))
        bootstrap, child = map(json.loads, out.splitlines())
        self.assertNotEqual(bootstrap[0], child[0])
        for pid, window, attached in (bootstrap, child):
            self.assertEqual(window, 0)
            self.assertIn(attached, ([], [pid]))

    @unittest.skipUnless(os.name == "nt", "Windows bootstrap")
    def test_gate_and_provider_stdio(self):
        fake = ("import json, sys; print(json.dumps(sys.argv[1:])); "
                "sys.stderr.buffer.write(sys.stdin.buffer.read()); sys.exit(17)")
        bootstrap = [sys._base_executable, "-I", "-S", "-c", process_manager._WINDOWS_BOOTSTRAP]
        refused = subprocess.run([*bootstrap, sys._base_executable, "-I", "-S", "-c", fake],
                                 input=b"\x00", capture_output=True, timeout=5,
                                 creationflags=process_manager.BACKGROUND_CREATION_FLAGS)
        self.assertEqual((refused.returncode, refused.stdout, refused.stderr), (125, b"", b""))

        for name in ("codex", "antigravity", "claude"):
            with self.subTest(provider=name):
                agent = profile_manager.Agent("test", "Test", name, sys._base_executable)
                argv, data = providers.build_command(agent, "read_only", None, "test\n\u6e2c\u8a66")
                command = [*bootstrap, argv[0], "-I", "-S", "-c", fake, *argv[1:]]
                result = subprocess.run(command, input=b"\x01" + data, capture_output=True,
                                        creationflags=process_manager.BACKGROUND_CREATION_FLAGS, timeout=5)
                self.assertEqual((json.loads(result.stdout), result.stderr, result.returncode),
                                 (argv[1:], data, 17))

    async def test_run_process_launch_flags(self):
        expected = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        with patch.object(asyncio, "create_subprocess_exec", side_effect=OSError) as launch:
            with self.assertRaises(OSError):
                await run_process(["fake"], Path.cwd(), {}, None, 5, None, None)
        self.assertEqual(launch.call_args.kwargs["creationflags"], expected)
        self.assertEqual(launch.call_args.kwargs["start_new_session"], os.name != "nt")

    @unittest.skipUnless(os.name == "nt", "Windows Roster quota")
    async def test_primary_quota_launch_flags(self):
        with patch("ai_bridge.setup.roster_exe", return_value=Path("Roster.exe")), \
                patch.object(asyncio, "create_subprocess_exec", side_effect=OSError) as launch:
            await routing.primary_quota()
        self.assertEqual(launch.call_args.args[1], "--primary-budget-quota")
        self.assertEqual(launch.call_args.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)

    async def test_worker_launch_is_isolated(self):
        entry = Path(task_manager.__file__).resolve().parent.parent / "bridge_cli.py"
        with patch.object(sys, "executable", "venv-python"), \
                patch.object(task_manager, "worker_lock", side_effect=[nullcontext(True), nullcontext(False)]), \
                patch.object(subprocess, "Popen") as worker:
            await task_manager.ensure_worker(Path.cwd())
            self.assertEqual(task_manager.bridge_command("serve"), ["venv-python", "-I", str(entry), "serve"])
        python = sys._base_executable if os.name == "nt" else "venv-python"
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
        worker.assert_called_once_with([python, "-I", str(entry), "worker"], cwd=Path.cwd(),
                                       creationflags=flags, start_new_session=os.name != "nt",
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_module_only_worker_keeps_venv(self):
        with patch.object(sys, "executable", "venv-python"), \
                patch.object(Path, "is_file", lambda path: path.name != "bridge_cli.py"):
            self.assertEqual(task_manager.bridge_command("worker"), ["venv-python", "-I", "-m", "ai_bridge", "worker"])

    def test_git_launch_flags(self):
        with patch.object(workspace, "native_tool", return_value="git"), patch.object(subprocess, "Popen") as git_process:
            git_process.return_value.stdout.read.return_value = b"abc"
            git_process.return_value.returncode = 0
            self.assertEqual(workspace._git(Path.cwd(), "rev-parse", "HEAD"), "abc")
        expected = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        self.assertEqual(git_process.call_args.kwargs["creationflags"], expected)
        self.assertEqual(git_process.call_args.kwargs.get("stdin"), subprocess.DEVNULL)

    async def test_workspace_git_while_roster_holds_stdin_open(self):
        # Use a real child stdin pipe. Replacing sys.stdin alone doesn't change
        # the standard handle inherited by Git on Windows.
        probe = """
import os, sys
from pathlib import Path
from ai_bridge import task_manager, workspace

root = Path(sys.argv[1]) / "repo"
root.mkdir()
workspace._git(root, "init")
workspace._git(root, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "base")

closed = task_manager._watch_roster(os.getppid())
ws = workspace.prepare(root, "workspace_write", "agent", "pipe", root.parent / "trees")
(Path(ws["cwd"]) / "added.txt").write_text("change")
files = workspace.review(ws)["added_files"]
if closed.is_set():
    sys.exit("Roster pipe closed before review completed")
print(*files, flush=True)
sys.exit(0 if closed.wait(5) else 1)
"""
        with tempfile.TemporaryDirectory() as tmp:
            with subprocess.Popen(
                [sys.executable, "-B", "-c", probe, tmp], cwd=Path(workspace.__file__).resolve().parent.parent,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, creationflags=process_manager.BACKGROUND_CREATION_FLAGS
            ) as worker:
                try:
                    files = await asyncio.wait_for(asyncio.to_thread(worker.stdout.readline), 20)
                finally:
                    worker.stdin.close()
                    try:
                        worker.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        worker.kill()
            self.assertEqual(worker.returncode, 0)
            self.assertEqual(files.strip(), b"added.txt")

    @unittest.skipUnless(os.name == "nt", "PowerShell executable discovery")
    def test_codex_discovery_is_hidden(self):
        with patch.object(Path, "glob", return_value=[]), patch.object(profile_manager, "native_tool", return_value=None), \
                patch.object(profile_manager, "_codex_builds", return_value=()), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout="")) as run:
            profile_manager._resolve_executable("codex")
        self.assertIn("-NonInteractive", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_descendants_die_after_parent_and_timeout(self):
        async def no():
            return False
        with tempfile.TemporaryDirectory() as tmp:
            for timeout in (False, True):
                marker = Path(tmp) / str(timeout)
                child = "import time,pathlib; time.sleep(1.5); pathlib.Path(%r).write_text('alive')" % str(marker)
                parent = "import subprocess,sys,time; subprocess.Popen([sys.executable, '-c', %r]); %s" % (child, "time.sleep(10)" if timeout else "time.sleep(.2)")
                result = await run_process([sys.executable, "-c", parent], tmp, os.environ.copy(), None, .7 if timeout else 5, no, lambda _: None)
                self.assertEqual(result[3], "timed_out" if timeout else "completed")
                await asyncio.sleep(2)
                self.assertFalse(marker.exists())

    async def test_output_and_timeout(self):
        async def no():
            return False
        result = await run_process([sys.executable, "-c", "import sys; print(sys.stdin.read()); print('err', file=sys.stderr)"], Path.cwd(), os.environ.copy(), b"hello", 5, no, lambda _: None)
        self.assertEqual(result[0].strip(), "hello")
        self.assertEqual(result[1].strip(), "err")
        self.assertEqual(result[2:], (0, "completed"))
        result = await run_process([sys.executable, "-c", "import time; time.sleep(10)"], Path.cwd(), os.environ.copy(), None, .1, no, lambda _: None)
        self.assertEqual(result[3], "timed_out")

    def test_redact_headers_and_quoted_secrets(self):
        from ai_bridge.security import redact
        for sample in ('Authorization: Bearer topsecret', '{"password": "two words"}', 'Basic dG9wc2VjcmV0'):
            self.assertFalse(any(v in redact(sample) for v in ("topsecret", "two words", "dG9wc2VjcmV0")))

    async def test_cancel_and_bounded_output(self):
        async def yes():
            return True
        result = await run_process([sys.executable, "-c", "import time; time.sleep(10)"], Path.cwd(), os.environ.copy(), None, 5, yes, lambda _: None)
        self.assertEqual(result[3], "cancelled")
        async def no():
            return False
        result = await run_process([sys.executable, "-c", "print('a' * 2000000)"], Path.cwd(), os.environ.copy(), None, 10, no, lambda _: None)
        self.assertEqual(len(result[0]), 1024 * 1024)


class WorkspaceTests(unittest.TestCase):
    def test_staged_content_when_working_file_matches_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            git(root, "init")
            git(root, "config", "user.email", "test@example.com")
            git(root, "config", "user.name", "Test")
            (root / "file.txt").write_text("base\n")
            (root / "deleted.txt").write_text("remove\n")
            git(root, "add", ".")
            git(root, "commit", "-m", "base")
            ws = prepare(root, "workspace_write", "agent", "stage", Path(tmp) / "trees")
            wd = Path(ws["cwd"])
            (wd / "file.txt").write_text("staged revision\n")
            (wd / "new.txt").write_text("staged new\n")
            (wd / ".env").write_text("password=private\n")
            git(wd, "add", "file.txt", "new.txt", ".env")
            git(wd, "rm", "deleted.txt")
            (wd / "file.txt").write_text("base\n")
            result = review(ws)
            self.assertIn("file.txt", result["staged_files"])
            self.assertIn("new.txt", result["staged_files"])
            self.assertIn("deleted.txt", result["staged_files"])
            self.assertIn("staged revision", result["staged_diff"])
            self.assertNotIn("staged revision", result["diff"])
            self.assertIn(".env", result["withheld_content"])
            self.assertNotIn("private", result["staged_diff"])
            git(root, "worktree", "remove", "--force", ws["worktree"])

    def test_reject_incomplete_name_status(self):
        from ai_bridge.workspace import _name_status
        with self.assertRaises(RuntimeError):
            _name_status("M\0file\0A\0")

    def test_non_git_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = prepare(Path(tmp), "read_only", "agent", "task", Path(tmp) / "unused")
            self.assertIsNone(ws["base_commit"])
            self.assertEqual(review(ws)["modified_files"], [])

    def test_isolation_and_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            git(root, "init")
            git(root, "config", "user.email", "test@example.com")
            git(root, "config", "user.name", "Test")
            (root / "sub").mkdir()
            (root / "sub" / "base.txt").write_text("before\n")
            git(root, "add", ".")
            git(root, "commit", "-m", "base")
            (root / "sub" / "base.txt").write_text("user change\n")
            with self.assertRaises(ValueError):
                prepare(root, "workspace_write", "agent", "task", root / "nested")
            ws = prepare(root / "sub", "workspace_write", "agent", "task", Path(tmp) / "trees")
            self.assertTrue(ws["dirty_base"])
            self.assertEqual(Path(ws["cwd"]).name, "sub")
            wd = Path(ws["cwd"])
            self.assertEqual((wd / "base.txt").read_text(), "before\n")
            (wd / "base.txt").write_text("agent change\n")
            git(wd, "add", "base.txt")
            git(wd, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "agent commit")
            (wd / "new.txt").write_text("new content\n")
            (wd / ".env").write_text("SECRET_VALUE=private\n")
            result = review(ws)
            self.assertEqual(result["modified_files"], ["sub/base.txt"])
            self.assertEqual(result["added_files"], ["sub/.env", "sub/new.txt"])
            self.assertEqual(result["withheld_content"], ["sub/.env"])
            self.assertIn("new content", result["diff"])
            self.assertNotIn("private", result["diff"])
            self.assertEqual(len(result["commits"]), 1)
            self.assertEqual((root / "sub" / "base.txt").read_text(), "user change\n")
            git(root, "worktree", "remove", "--force", ws["worktree"])


if __name__ == "__main__":
    unittest.main()
