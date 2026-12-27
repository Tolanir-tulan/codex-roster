"""Offline Windows read-only sandbox load and snapshot cleanup tests."""
import asyncio
from contextlib import ExitStack, nullcontext
from pathlib import Path
import stat
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ai_bridge import _windows_readonly as readonly, routing, task_manager as tm
from ai_bridge.profile_manager import Agent
from ai_bridge.providers import codex


async def running():
    return False


def windows_error(code):
    error = OSError("synthetic Windows error")
    error.winerror = code
    return error


class ReadProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        windows = SimpleNamespace(name="nt", environ={"SystemRoot": "Windows"})
        self.enterContext(patch.object(codex, "os", windows))
        self.run = self.enterContext(patch.object(codex, "run_process"))
        self.run.return_value = "readable", "", 0, "completed"

    async def probe(self, timeout=120, cancelled=running):
        return await codex.check_read_access("fixture.exe", Path("project"), ["a.txt"], {}, timeout, cancelled)

    async def test_four_probes_in_two_waves(self):
        active = peak = 0
        full = asyncio.Event()

        async def process(argv, cwd, env, stdin, timeout, *args):
            nonlocal active, peak
            self.assertEqual(argv[argv.index("--permission-profile") + 1], ":read-only")
            self.assertIn("--include-managed-config", argv)
            self.assertIn("-NoProfile", argv)
            self.assertIsNone(stdin)
            self.assertGreater(timeout, 15)
            self.assertLessEqual(timeout, 45)
            active += 1
            peak = max(peak, active)
            if active == 2:
                full.set()
            await full.wait()
            await asyncio.sleep(0)
            active -= 1
            return "readable", "", 0, "completed"

        self.run.side_effect = process
        async with asyncio.timeout(5):
            results = await asyncio.gather(*(self.probe() for _ in range(4)))
        self.assertEqual(results, ["readable"] * 4)
        self.assertEqual(peak, 2)

    async def test_wait_respects_cancellation_and_short_deadline_without_launch(self):
        busy, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
        abort = False

        async def process(*args):
            if self.run.await_count == 2:
                busy.set()
            await release.wait()
            return "readable", "", 0, "completed"

        async def cancelled():
            queued.set()
            return abort

        self.run.side_effect = process
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            for _ in range(2):
                group.create_task(self.probe())
            await busy.wait()
            next_probe = group.create_task(self.probe(10))
            waiter = group.create_task(self.probe(cancelled=cancelled))
            await queued.wait()
            abort = True
            self.assertEqual(await waiter, "cancelled")
            self.assertEqual(await self.probe(.02), "timed_out")
            self.assertEqual(self.run.await_count, 2)
            # A different event loop still has both its own slots.
            self.run.side_effect = None
            self.assertEqual(await asyncio.to_thread(asyncio.run, self.probe(2)), "readable")
            release.set()
            self.assertEqual(await next_probe, "readable")
            self.assertTrue(0 < self.run.await_args.args[4] < 10)

    async def test_failed_or_cancelled_process_releases_slot(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def blocked(*args):
            if self.run.await_count == 2:
                entered.set()
            await release.wait()
            return "readable", "", 0, "completed"

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            self.run.side_effect = blocked
            group.create_task(self.probe())
            task = group.create_task(self.probe())
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.run.side_effect = OSError("launch failed")
            with self.assertRaises(OSError):
                await self.probe()
            self.run.side_effect = None
            self.assertEqual(await self.probe(3), "readable")
            self.assertTrue(0 < self.run.await_args.args[4] <= 3)
            release.set()


class SnapshotCleanupTests(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch.object(readonly, "time"))
        self.remove = readonly._RemoveCreated()

    def test_snapshot_retries_only_registered_file_and_directories_in_order(self):
        root = Path(Path.cwd().anchor)
        source = root / "fixture"
        directory = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0, st_mtime_ns=0, st_size=0, st_nlink=1)
        file = SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0, st_mtime_ns=0, st_size=1, st_nlink=1)
        system = self.enterContext(patch.object(readonly, "os"))
        system.scandir.side_effect = [nullcontext([SimpleNamespace(name="sub")]),
                                      nullcontext([SimpleNamespace(name="file")])]
        system.fstat.return_value = file
        system.path.samestat.return_value = True
        # Replace every native call and filesystem operation, including root creation.
        for name in ("_kernel", "_descriptor", "_owner_and_dacl", "_pin_tree", "_pin"):
            self.enterContext(patch.object(readonly, name, create=True))
        security = self.enterContext(patch.object(readonly, "_security", create=True))
        security.GetSecurityInfo.return_value = 0
        reader = self.enterContext(patch.object(readonly, "_reader"))
        reader.return_value.__enter__.return_value.read.return_value = b"x"
        self.enterContext(patch.object(Path, "lstat", lambda p: file if p.name == "file" else directory))
        self.enterContext(patch.object(Path, "mkdir"))
        self.enterContext(patch.object(Path, "open"))
        attempts = []

        def remove(path):
            attempts.append(path)
            if attempts.count(path) == 1:
                raise windows_error(33 if path.name == "file" else 32)

        self.enterContext(patch.object(Path, "unlink", remove))
        self.enterContext(patch.object(Path, "rmdir", remove))
        with ExitStack() as cleanup:
            target = readonly.snapshot(source, root / "trees", cleanup)
        child = target / "sub"
        self.assertEqual(attempts, [child / "file", child / "file", child, child, target, target])

    def test_transient_sharing_and_lock_violations(self):
        for code in (32, 33):
            action = Mock(side_effect=[windows_error(code), windows_error(code), None])
            self.remove(action)
            self.assertEqual(action.call_count, 3)
        self.assertEqual([c.args[0] for c in self.clock.sleep.call_args_list], [.05, .1, .05, .1])

    def test_no_retry_for_access_denied_nonempty_or_unrelated_error(self):
        for error in (windows_error(5), windows_error(145), PermissionError("denied")):
            action = Mock(side_effect=error)
            with self.assertRaises(OSError) as caught:
                self.remove(action)
            self.assertIs(caught.exception, error)
            action.assert_called_once_with()
        self.clock.sleep.assert_not_called()

    def test_persistent_locks_surface_with_a_shared_backoff_limit(self):
        for _ in range(20):
            action = Mock(side_effect=windows_error(32))
            with self.assertRaises(OSError):
                self.remove(action)
            self.assertLessEqual(action.call_count, 6)
        self.assertLessEqual(sum(c.args[0] for c in self.clock.sleep.call_args_list), 3)


class ReadTaskTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        def mock(module, name, value=None):
            return self.enterContext(patch.object(module, name, return_value=value))

        self.root = Path.cwd()
        self.source = self.root / "project"
        self.copy = self.root / "trees" / "snapshot"
        self.agent = Agent("worker", "Worker", "codex", "fixture.exe", timeout=40, max_concurrent=4)
        self.req = dict(agent_id=self.agent.id, identity=tm.identity(self.agent), execution_mode="read_only",
                        session_id=None, working_directory=str(self.source), prompt="review", context_files=[],
                        timeout=80)
        self.store = Mock()
        self.store.row.return_value = {"cancel": False}
        windows = SimpleNamespace(name="nt", environ={"SystemRoot": "Windows"})
        self.enterContext(patch.object(tm, "os", windows))
        self.enterContext(patch.object(codex, "os", windows))
        self.elapsed = 0
        clock = SimpleNamespace(monotonic=lambda: self.elapsed, time=lambda: 0)
        self.enterContext(patch.object(tm, "time", clock))
        mock(tm, "load_agents", {self.agent.id: self.agent})
        mock(tm, "agent_env", {})
        mock(tm, "worktree_root", self.copy.parent)
        mock(tm.providers, "inspect_agent", dict(available=True, authentication="authenticated", modes=["read_only"]))
        mock(routing, "check_worker_budget")
        mock(tm.workspace, "prepare", dict(cwd=str(self.source), mode="read_only"))
        mock(tm, "_probe_directory")
        mock(tm.workspace, "read_samples", ["a.txt"])
        self.validate = mock(tm.providers, "validate_workspace")
        self.probe = mock(codex, "run_process")
        self.probe.side_effect = self.check
        self.snapshot = mock(readonly, "snapshot")
        self.snapshot.side_effect = self.snapshot_copy
        self.rmdir = Mock()
        self.sleep = mock(readonly, "time").sleep
        self.offset = mock(codex, "resume_offset")
        self.offset.side_effect = self.resume
        output = ('{"type":"item.completed","item":{"type":"agent_message","text":"done"}}\n'
                  '{"type":"turn.completed"}')
        self.model = mock(tm, "run_process", (output, "", 0, "completed"))

    async def check(self, argv, cwd, *args):
        self.elapsed += 17
        return ("directory-denied" if cwd == self.source else "readable"), "", 0, "completed"

    def snapshot_copy(self, source, trees, cleanup):
        self.elapsed += 3
        cleanup.callback(readonly._RemoveCreated(), self.rmdir)
        return self.copy

    def resume(self, *args):
        self.elapsed += 1
        return 0

    async def execute(self):
        await tm.execute(self.store, self.root, "task", self.req)
        self.store.finish.assert_called_once()
        return self.store.finish.call_args.args[1:]

    async def test_both_probes_and_model_share_lower_limit_and_cleanup_runs_off_loop(self):
        threads = []
        self.sleep.side_effect = lambda delay: threads.append(threading.get_ident())
        self.rmdir.side_effect = [windows_error(32), None]
        state, result = await self.execute()
        self.assertEqual(state, "completed", result)
        self.assertEqual(self.probe.await_count, 2)
        first, second = self.probe.await_args_list
        self.assertTrue(15 < first.args[4] <= 40)
        self.assertTrue(15 < second.args[4] <= 20)
        self.validate.assert_called_with(self.agent, self.copy)
        argv, cwd, _, stdin, timeout = self.model.await_args.args[:5]
        self.assertEqual((cwd, timeout), (self.copy, 2))
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertEqual(stdin.decode(), tm.context("review", [], self.source))
        self.assertEqual(self.rmdir.call_count, 2)
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], threading.get_ident())

    async def test_probe_limit_does_not_serialize_model_turns(self):
        all_started = asyncio.Event()
        self.probe.side_effect = None
        self.probe.return_value = "readable", "", 0, "completed"
        self.offset.side_effect = None

        async def turn(*args):
            if self.model.await_count == self.agent.max_concurrent:
                all_started.set()
            await all_started.wait()
            return self.model.return_value

        self.model.side_effect = turn
        async with asyncio.timeout(5):
            await asyncio.gather(*(tm.execute(self.store, self.root, str(i), self.req) for i in range(4)))
        self.assertEqual(self.model.await_count, 4)
        self.snapshot.assert_not_called()

    async def test_expired_request_never_starts_a_copy(self):
        self.req["timeout"] = 17
        state, result = await self.execute()
        self.assertEqual(state, "timed_out", result)
        self.snapshot.assert_not_called()
        self.model.assert_not_awaited()

    async def test_cancel_during_second_probe_keeps_precedence_over_cleanup_failure(self):
        async def check(argv, cwd, *args):
            if cwd == self.copy:
                self.store.row.return_value["cancel"] = True
            return await self.check(argv, cwd, *args)

        self.probe.side_effect = check
        self.rmdir.side_effect = windows_error(5)
        state, result = await self.execute()
        self.assertEqual((state, result["error"]["kind"]), ("cancelled", "cancelled"))
        self.assertIn("cleanup_error", result)
        self.offset.assert_not_called()
        self.model.assert_not_awaited()

    async def test_deadline_during_resume_lookup_prevents_model_launch(self):
        self.req["timeout"] = 38
        state, result = await self.execute()
        self.assertEqual(state, "timed_out", result)
        self.model.assert_not_awaited()
        self.rmdir.assert_called_once()

    async def test_persistent_lock_reports_cleanup_failure(self):
        self.rmdir.side_effect = windows_error(32)
        state, result = await self.execute()
        self.assertEqual(state, "failed")
        self.assertEqual(result["error"]["kind"], "workspace")
        self.assertIn("cleanup_error", result)
        self.assertEqual(self.rmdir.call_count, 6)
