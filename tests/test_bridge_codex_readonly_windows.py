"""Offline Codex workspace checks using only synthetic files and process events."""
import asyncio
from contextlib import ExitStack
import ctypes
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch
import uuid

from ai_bridge import _windows_readonly as snapshots, providers, task_manager as tasks, workspace
from ai_bridge.profile_manager import Agent
from ai_bridge.providers import codex
from ai_bridge.providers._guard import reject_paths


SESSION = "019c7714-3b77-74d1-9866-e1f484aae2ab"
SUCCESS = ('{"type":"thread.started","thread_id":"' + SESSION + '"}\n'
           '{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n'
           '{"type":"turn.completed"}')


def fixture_directory(path, stack, remove):
    # Exercise the native handle and copy paths without changing permissions.
    path.mkdir()
    stack.callback(remove, path.rmdir)
    snapshots._pin(path, stack)


class Fixture:
    def setUp(self):
        # TemporaryDirectory itself may be inaccessible under a restricted token.
        self.base = Path.cwd().resolve() / ("read-test-" + uuid.uuid4().hex)
        self.base.mkdir()
        self.addCleanup(shutil.rmtree, self.base)
        self.source, self.trees = self.base / "project ' 測試", self.base / "trees"
        self.source.mkdir()
        self.trees.mkdir()
        self.relative = Path("folder") / "data ' ’ [1] $.bin"
        (self.source / self.relative.parent).mkdir()
        (self.source / self.relative).write_bytes(b"\x00private fixture\xff")
        self.create_private = snapshots._private_directory
        self.private = self.enterContext(patch.object(snapshots, "_private_directory", side_effect=fixture_directory))


class PolicyTests(unittest.TestCase):
    def test_protected_descriptor_for_user_and_logon_only(self):
        user = "S-1-5-21-123-456-789-1010"
        with patch.object(snapshots, "_token_sid", side_effect=[user, "S-1-5-5-111-222"]):
            self.assertEqual(snapshots._descriptor(),
                             f"O:{user}D:P(A;OICI;FA;;;{user})(A;CI;FRFX;;;S-1-5-5-111-222)"
                             "(A;OI;FR;;;S-1-5-5-111-222)")
        for invalid in ("S-1-1-0", "S-1-5-32-545", ""):
            with patch.object(snapshots, "_token_sid", side_effect=[user, invalid]):
                with self.assertRaises(PermissionError):
                    snapshots._descriptor()

    def test_command_denial_must_refer_to_this_workspace(self):
        cwd = Path(r"D:\example")
        def denial(path, kind="command_execution", exit_code=1):
            return json.dumps(dict(type="item.completed", item=dict(type=kind, exit_code=exit_code,
                                   aggregated_output=f"ItemExistsUnauthorizedAccessError '{path}'")))
        self.assertTrue(codex.workspace_denied(denial("D:/example/note"), cwd))
        self.assertTrue(codex.workspace_denied(denial("D:/example/note"), Path("other"), cwd))
        self.assertFalse(codex.workspace_denied(denial("D:/example2/note"), cwd))
        self.assertFalse(codex.workspace_denied(denial("D:/example backup/note"), cwd))
        self.assertFalse(codex.workspace_denied(denial(cwd, "agent_message"), cwd))
        self.assertFalse(codex.workspace_denied(denial(cwd, exit_code=0), cwd))


@unittest.skipUnless(os.name == "nt", "Windows filesystem and Windows PowerShell")
class SnapshotTests(Fixture, unittest.TestCase):
    def test_atomic_descriptor_and_post_creation_verification(self):
        # Let Windows encode and decode synthetic security descriptors in
        # memory. Do not apply them to the test runner's filesystem.
        user = "S-1-5-21-123-456-789-1010"
        path = self.trees / "new"
        supplied = []

        def create(name, attributes):
            descriptor = ctypes.c_void_p(attributes._obj.descriptor)
            supplied.append(snapshots._owner_and_dacl(descriptor))
            Path(name).mkdir()
            return True

        def security_info(*args):
            self.assertTrue(snapshots._security.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                actual, 1, args[-1], None))
            return 0

        with patch.object(snapshots, "_token_sid", side_effect=[user, "S-1-5-5-111-222"] * 3), \
                patch.object(snapshots._kernel, "CreateDirectoryW", create), \
                patch.object(snapshots._security, "GetSecurityInfo", security_info):
            actual = snapshots._descriptor()
            with ExitStack() as stack:
                self.create_private(path, stack, snapshots._RemoveCreated())
                self.assertTrue(path.is_dir())
                self.assertIn("D:P", supplied[0])
                self.assertIn("S-1-5-5-111-222", supplied[0])
            actual = f"O:{user}D:P(A;OICI;FA;;;{user})(A;OICI;FR;;;WD)"
            with self.assertRaises(PermissionError), ExitStack() as stack:
                self.create_private(path, stack, snapshots._RemoveCreated())
            self.assertFalse(path.exists())

    def test_probe_script_checks_actual_location_and_reads_literal_names(self):
        # Only run the PowerShell payload, never the provider or an account.
        args = codex.read_check_command("fixture.exe", self.source, workspace.read_samples(self.source))
        script = args[args.index("--") + 1:]
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
        env.update(USERPROFILE=str(self.base), APPDATA=str(self.base), LOCALAPPDATA=str(self.base),
                   TEMP=str(self.base), TMP=str(self.base), PSModuleAnalysisCachePath=str(self.base / "cache"))
        def run(cwd):
            return subprocess.run(script, cwd=cwd, capture_output=True, env=env, timeout=20,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
        result = run(self.source)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, b"readable"), result.stderr[:400])
        self.assertNotEqual(run(self.base).returncode, 0)
        (self.source / self.relative).unlink()
        self.assertNotEqual(run(self.source).returncode, 0)

    def test_distinct_live_copies_and_scoped_cleanup(self):
        (self.source / "empty").mkdir()
        self.trees.rmdir()
        with ExitStack() as first:
            one = snapshots.snapshot(self.source, self.trees, first)
            with self.assertRaises(PermissionError):
                one.rename(self.trees / "replaced")
            with ExitStack() as second:
                two = snapshots.snapshot(self.source, self.trees, second)
                self.assertNotEqual(one, two)
                self.assertTrue((two / "empty").is_dir())
                self.assertEqual((two / self.relative).read_bytes(), b"\x00private fixture\xff")
            self.assertFalse(two.exists())
            self.assertTrue(one.exists())
        self.assertEqual(list(self.trees.iterdir()), [])
        self.assertEqual((self.source / self.relative).read_bytes(), b"\x00private fixture\xff")

    def assert_rejected(self):
        with self.assertRaisesRegex(ValueError, "safely snapshot"), ExitStack() as stack:
            snapshots.snapshot(self.source, self.trees, stack)
        self.assertEqual(list(self.trees.iterdir()), [])

    def test_sensitive_files_and_limits_are_not_silently_omitted(self):
        for name in (".env.local", ".git", "auth.json", ".codex", "my-secret.txt", "private.pem"):
            with self.subTest(name=name):
                path = self.source / "folder" / name
                path.write_text("fixture")
                self.assertNotIn(str(path.relative_to(self.source)), workspace.read_samples(self.source))
                self.assert_rejected()
                path.unlink()
        with patch.object(snapshots, "_MAX_BYTES", 2):
            self.assert_rejected()
        with patch.object(snapshots, "_MAX_ENTRIES", 1):
            self.assert_rejected()
        with self.assertRaises(ValueError), ExitStack() as stack:
            snapshots.snapshot(self.source, self.source / "nested", stack)
        self.assertFalse((self.source / "nested").exists())

    def test_hardlinks_reparse_and_identity_swap(self):
        original = Path.lstat
        for name in (self.relative, self.relative.parent):
            def reparse(path):
                info = original(path)
                if path == self.source / name:
                    return Mock(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return info
            with patch.object(Path, "lstat", reparse):
                self.assert_rejected()
        with patch.object(snapshots.os.path, "samestat", return_value=False):
            self.assert_rejected()
        with patch.object(snapshots.os, "fstat", side_effect=lambda _: Mock(st_nlink=2,
                st_file_attributes=0, st_mode=stat.S_IFREG)), patch.object(os.path, "samestat", return_value=True):
            self.assert_rejected()


@unittest.skipUnless(os.name == "nt", "Windows sandbox handoff")
class ExecutionTests(Fixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.agent = Agent("codex-secondary", "Test", "codex", "fixture.exe", self.base / "profile",
                           modes=("read_only", "workspace_write"))
        self.req = dict(agent_id=self.agent.id, identity=tasks.identity(self.agent), prompt="review",
                        context_files=[], working_directory=str(self.source), execution_mode="read_only",
                        session_id=None, timeout=60, requested_reasoning_effort="high")
        self.store = Mock()
        self.store.row.return_value = {"cancel": False}
        self.enterContext(patch.object(tasks, "load_agents", return_value={self.agent.id: self.agent}))
        self.enterContext(patch.object(tasks, "worktree_root", return_value=self.trees))
        self.enterContext(patch.object(tasks, "agent_env", return_value={"CODEX_HOME": str(self.agent.profile_directory)}))
        self.enterContext(patch("ai_bridge.routing.check_worker_budget"))
        self.enterContext(patch.object(providers, "inspect_agent", return_value=dict(
            available=True, modes=self.agent.modes, authentication="authenticated", resume=True)))
        self.validate = self.enterContext(patch.object(providers, "validate_workspace", side_effect=lambda a, cwd:
            reject_paths(cwd, (".env", ".codex/config.toml"), "Codex")))
        self.probe = self.enterContext(patch.object(codex, "run_process"))
        self.run = self.enterContext(patch.object(tasks, "run_process", return_value=(SUCCESS, "", 0, "completed")))

    async def execute(self, *access, **changes):
        self.probe.side_effect = [(value, "", 0, "completed") if isinstance(value, str) else value
                                  for value in access]
        await tasks.execute(self.store, self.base, "fixture", dict(self.req, **changes))
        self.assertEqual(list(self.trees.iterdir()), [])
        return self.store.finish.call_args.args[1:]

    async def test_readable_project_keeps_original_cwd_and_prompt(self):
        (self.source / ".env.local").write_text("private")
        state, result = await self.execute("readable")
        self.assertEqual((state, result["final_response"]), ("completed", "done"))
        self.private.assert_not_called()
        args, cwd, env, stdin = self.probe.await_args.args[:4]
        self.assertIn("sandbox", args)
        self.assertEqual(args[args.index("--permission-profile") + 1], ":read-only")
        self.assertEqual(args[args.index("--cd") + 1], str(cwd))
        self.assertIsNone(stdin)
        command, directory, actual_env, prompt = self.run.await_args.args[:4]
        self.assertEqual((directory, actual_env, command[0]), (self.source, env, args[0]))
        self.assertEqual(prompt, tasks.context("review", [], self.source).encode())
        for option in ('windows.sandbox="unelevated"', "features.prefer_mxc=true", 'approval_policy="never"'):
            self.assertIn(option, args)
            self.assertIn(option, command)

    async def test_resume_gets_verified_snapshot_with_real_relative_reads(self):
        async def provider(argv, cwd, env, stdin, timeout, *rest):
            self.assertEqual(argv[-3:], ["resume", SESSION, "-"])
            self.assertIn('model_reasoning_effort="high"', argv)
            self.assertIn('sandbox_mode="read-only"', argv)
            self.assertLess(timeout, 60)
            self.assertEqual(cwd.parent, self.trees)
            self.assertEqual(self.probe.await_args.args[1], cwd)
            self.assertNotIn(b"fixture", stdin)
            child = await asyncio.to_thread(subprocess.run, [sys._base_executable, "-I", "-S", "-B", "-c",
                "import sys;sys.stdout.buffer.write(open(sys.argv[1],'rb').read())", str(self.relative)],
                cwd=cwd, capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(child.stdout, b"\x00private fixture\xff")
            return SUCCESS, "", 0, "completed"
        self.run.side_effect = provider
        state, result = await self.execute("directory-denied", "readable", session_id=SESSION)
        self.assertEqual((state, result.get("session_id")), ("completed", SESSION), result)
        self.assertEqual(self.validate.call_count, 2)
        saved = self.store.checkpoint.call_args.args[1]
        self.assertEqual((saved["project"], saved["cwd"]), (str(self.source), str(self.source)))
        self.assertTrue(saved["read_only_snapshot"])
        self.assertFalse(self.run.await_args.args[1].exists())
        self.assertEqual((self.source / self.relative).read_bytes(), b"\x00private fixture\xff")

    async def test_ambiguous_check_or_source_guard_never_copies_or_runs(self):
        for check, expected in [(("", "", 2, "completed"), "failed"), ("unknown", "failed"),
                                (("directory-denied", "", 1, "completed"), "failed"),
                                (("", "", -1, "timed_out"), "timed_out"),
                                (("", "", -1, "cancelled"), "cancelled")]:
            self.assertEqual((await self.execute(check))[0], expected)
        self.probe.reset_mock()
        with patch.object(tasks, "_probe_directory", side_effect=PermissionError(str(self.source))):
            state, result = await self.execute()
        self.assertEqual((state, result["error"]["kind"]), ("failed", "permission_denied"))
        self.assertNotIn(str(self.source), result["error"]["message"])
        self.assertEqual((await self.execute(context_files=["../outside"]))[0], "failed")
        (self.source / ".env").write_text("private")
        self.assertEqual((await self.execute())[0], "failed")
        self.probe.assert_not_awaited()
        self.private.assert_not_called()
        self.run.assert_not_awaited()

    async def test_snapshot_validation_and_cleanup_fail_closed(self):
        self.validate.side_effect = [None, ValueError("unsafe configuration")]
        self.assertEqual((await self.execute("directory-denied"))[0], "failed")
        self.run.assert_not_awaited()
        self.validate.side_effect = None
        def cleanup_error(path, stack, remove):
            stack.callback(Mock(side_effect=PermissionError("fixture")))
            fixture_directory(path, stack, remove)
        self.private.side_effect = cleanup_error
        state, result = await self.execute("directory-denied", "readable")
        self.assertEqual((state, result["error"]["kind"]), ("failed", "workspace"))
        self.assertIn("cleanup_error", result)

    async def test_unreadable_snapshot_and_process_failures_are_cleaned(self):
        state, result = await self.execute("directory-denied", "directory-denied")
        self.assertEqual((state, result["error"]["kind"]), ("failed", "permission_denied"))
        self.run.assert_not_awaited()
        for state in ("timed_out", "cancelled"):
            self.run.return_value = "", "", -1, state
            self.assertEqual((await self.execute("directory-denied", "readable"))[0], state)
        self.run.side_effect = RuntimeError("fixture failure")
        self.assertEqual((await self.execute("directory-denied", "readable"))[0], "failed")
        self.run.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.execute("directory-denied", "readable")
        self.assertEqual(list(self.trees.iterdir()), [])

    async def test_denial_during_completed_turn_overrides_success(self):
        denied = json.dumps(dict(type="item.completed", item=dict(type="command_execution",
                            status="failed", aggregated_output=f"{self.source}: ItemExistsUnauthorizedAccessError")))
        self.run.return_value = denied + "\n" + SUCCESS, "", 0, "completed"
        state, result = await self.execute("readable")
        self.assertEqual((state, result["error"]["kind"]), ("failed", "permission_denied"))
        self.assertIsNone(result["final_response"])
        self.assertIsNone(result["session_id"])
        self.run.assert_awaited_once()

    async def test_cancellation_waits_for_inflight_copy_before_cleanup(self):
        started, finish = threading.Event(), threading.Event()
        original = snapshots.snapshot
        def slow_copy(*args):
            started.set()
            if not finish.wait(10):
                raise TimeoutError()
            return original(*args)
        with patch.object(snapshots, "snapshot", slow_copy):
            task = asyncio.create_task(self.execute("directory-denied"))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                task.cancel()
                await asyncio.sleep(0)
            finally:
                finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(list(self.trees.iterdir()), [])
        self.run.assert_not_awaited()

    async def test_write_keeps_prepared_worktree(self):
        write = dict(mode="workspace_write", cwd=str(self.trees), worktree=str(self.trees))
        with patch.object(workspace, "prepare", return_value=write), patch.object(workspace, "review", return_value={}):
            self.assertEqual((await self.execute(execution_mode="workspace_write"))[0], "completed")
        self.probe.assert_not_awaited()
        self.private.assert_not_called()
        self.assertEqual(self.run.await_args.args[1], self.trees)
        self.assertIn('sandbox_mode="workspace-write"', self.run.await_args.args[0])
