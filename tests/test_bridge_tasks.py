import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from ai_bridge import profile_manager, task_manager
from ai_bridge.server import call


class TaskIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.root, self.project = base / "state", base / "project"
        self.project.mkdir()
        self.env = patch.dict(os.environ, {"AI_BRIDGE_HOME": str(self.root)}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.enterContext(patch.object(profile_manager, "find_executable", return_value=str(base / "fake.exe")))
        profile_manager.init_config()
        self.manager = task_manager.Manager()
        self.select = self.enterContext(patch.object(task_manager.codex_models, "resolve_selection",
                                                     AsyncMock(return_value=(None, None))))
        self.release = asyncio.Event()
        self.started = []
        self.commands = []
        self.inspect = patch.object(task_manager.providers, "inspect_agent", AsyncMock(return_value={"available": True, "authentication": "ok", "modes": ["read_only", "workspace_write"], "resume": True}))
        self.inspect.start()
        self.addCleanup(self.inspect.stop)
        for name, replacement in [("ensure_worker", AsyncMock()), ("agent_env", lambda a: {}),
                                  ("run_process", self.fake_run)]:
            p = patch.object(task_manager, name, replacement)
            p.start()
            self.addCleanup(p.stop)
        for name, replacement in [("validate_workspace", lambda *a: None),
                                  ("command_env", lambda a, m, e: e),
                                  ("build_command", self.build),
                                  ("parse_result", lambda *a: {"final_response": "password=topsecretvalue", "session_id": "12345678-1234-1234-1234-123456789012", "error": None})]:
            p = patch.object(task_manager.providers, name, replacement)
            p.start()
            self.addCleanup(p.stop)
        self.worker = asyncio.create_task(task_manager.worker(idle_seconds=60))

    async def asyncTearDown(self):
        self.worker.cancel()
        try:
            await self.worker
        except asyncio.CancelledError:
            pass

    def build(self, agent, mode, session, prompt, *, routed_model=None, reasoning_effort=None):
        self.commands.append((agent.id, mode, session, prompt, routed_model, reasoning_effort))
        return [agent.id, mode], None

    async def fake_run(self, argv, cwd, env, stdin, timeout, cancelled, progress):
        self.started.append((argv[0], str(cwd)))
        progress("running")
        while not self.release.is_set():
            if await cancelled():
                return "", "", -1, "cancelled"
            await asyncio.sleep(.02)
        if argv[1] == "workspace_write":
            (Path(cwd) / "delegated.txt").write_text("delegated change\n", encoding="utf-8")
        return "done", "", 0, "completed"

    async def submit(self, agent="codex-secondary", mode="read_only", **kwargs):
        return (await self.manager.submit_task(agent, kwargs.pop("prompt", "do work"), str(self.project), "test", mode, **kwargs))["task_id"]

    async def until(self, condition):
        for _ in range(100):
            if condition():
                return
            await asyncio.sleep(.03)
        self.fail("Timed out waiting for worker state")

    async def test_queue_concurrency_cancel_wait_and_context(self):
        config = self.root / "agents.toml"
        config.write_text(config.read_text(encoding="utf-8").replace("max_concurrent = 2", "max_concurrent = 1"),
                          encoding="utf-8")
        (self.project / "notes.txt").write_text("context data password=topsecretvalue", encoding="utf-8")
        first = await self.submit(context_files=["notes.txt"])
        second = await self.submit()
        third = await self.submit("antigravity")
        await self.until(lambda: len(self.started) >= 2)
        self.assertCountEqual([item[0] for item in self.started], ["codex-secondary", "antigravity"])
        before = time.monotonic()
        self.assertEqual((await self.manager.wait_for_task(first, .05))["status"], "running")
        self.assertLess(time.monotonic() - before, 1)
        self.assertEqual((await self.manager.get_task_status(second))["status"], "queued")
        self.assertEqual((await self.manager.cancel_task(second))["status"], "cancelled")
        await self.manager.cancel_task(first)
        await self.until(lambda: self.manager.store.row(first)["status"] == "cancelled")
        self.release.set()
        self.assertEqual((await self.manager.wait_for_task(third, 3))["status"], "completed")
        self.assertIn("context data", self.commands[0][3])
        self.assertNotIn("topsecretvalue", self.commands[0][3])
        self.assertEqual(len(self.started), 2)
        with self.assertRaises(ValueError):
            await self.manager.wait_for_task(first, 61)

    async def test_result_session_followup_and_restart(self):
        self.release.set()
        first = await self.submit()
        self.assertEqual((await self.manager.wait_for_task(first, 3))["status"], "completed")
        result = await self.manager.get_task_result(first)
        self.assertNotIn("topsecretvalue", json.dumps(result))
        session = result["session_id"]
        with self.assertRaises(ValueError):
            await self.manager.send_message("antigravity", session, "other agent")
        follow = (await self.manager.send_message("codex-secondary", session, "continue"))["task_id"]
        self.assertEqual((await self.manager.wait_for_task(follow, 3))["status"], "completed")
        self.assertEqual(self.commands[-1][2], session)
        self.worker.cancel()
        try:
            await self.worker
        except asyncio.CancelledError:
            pass
        # Simulate a durable running record left by an abruptly terminated worker.
        request = json.loads(self.manager.store.row(first)["request"])
        running = self.manager.store.add(request)
        self.assertTrue(self.manager.store.claim(running))
        self.manager.store.interrupt()
        self.assertEqual((await task_manager.Manager().get_task_status(running))["status"], "interrupted")
        self.assertNotIn(running, [row["id"] for row in self.manager.store.pending()])

    async def test_write_review_preserves_original(self):
        def git(*args):
            subprocess.run(["git", *args], cwd=self.project, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        git("init")
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.com")
        (self.project / "original.txt").write_text("base\n")
        git("add", ".")
        git("commit", "-m", "base")
        (self.project / "original.txt").write_text("user edit\n")
        self.release.set()
        ident = await self.submit(mode="workspace_write")
        state = await self.manager.wait_for_task(ident, 5)
        self.assertEqual(state["status"], "completed", state)
        review = await self.manager.review_changes(ident)
        self.assertIn("delegated.txt", review["added_files"])
        self.assertIn("delegated change", review["diff"])
        self.assertEqual((self.project / "original.txt").read_text(), "user edit\n")
        self.assertFalse((self.project / "delegated.txt").exists())
        git("worktree", "remove", "--force", review["workspace"]["worktree"])

    async def test_server_call_schema(self):
        self.assertEqual(await call(self.manager, "list_tasks", {}), [])
        with self.assertRaises(ValueError):
            await call(self.manager, "list_tasks", {"unknown": "x"})

    async def test_selection_survives_resume_and_observation_never_uses_the_request(self):
        self.release.set()
        self.select.return_value = ("gpt-6.3-astra", "ultra")
        params = dict(agent_id="codex-secondary", prompt="test", working_directory=str(self.project),
                      task_name="dispatch", execution_mode="read_only", model="gpt-6.3-astra", reasoning_effort="ultra")
        queued = await call(self.manager, "submit_task", params)
        self.assertEqual(queued["requested_model"], "gpt-6.3-astra")
        first = queued["task_id"]
        state = await self.manager.wait_for_task(first, 3)
        self.assertEqual(state["status"], "completed", state)
        self.assertEqual(self.commands[-1][-2:], ("gpt-6.3-astra", "ultra"))
        self.assertIsNone(state["actual_model"])
        result = await self.manager.get_task_result(first)
        self.assertIsNone(result["actual_reasoning_effort"])
        self.assertIsNone(result["actual_source"])
        self.assertEqual(self.manager.store.listing()[0]["requested_reasoning_effort"], "ultra")
        observed = dict(actual_model="gpt-6.2-sol", actual_reasoning_effort="high", actual_source="turn_context")
        with patch.object(task_manager.providers.codex, "turn_metadata", return_value=observed):
            follow = await self.manager.send_message("codex-secondary", result["session_id"], "again")
            self.assertEqual(self.select.await_args.args[1:], ("gpt-6.3-astra", "ultra"))
            state = await self.manager.wait_for_task(follow["task_id"], 3)
        self.assertEqual(state["requested_model"], "gpt-6.3-astra")
        self.assertEqual(state["actual_model"], "gpt-6.2-sol")
        self.assertEqual(task_manager.Manager().store.listing()[0]["actual_source"], "turn_context")
        with self.assertRaises(ValueError):
            await call(self.manager, "submit_task", dict(params, agent_id="antigravity"))
        with self.assertRaises(ValueError):
            await call(self.manager, "submit_task", dict(params, model=12))

    async def test_legacy_tasks_have_no_inferred_runtime_fields(self):
        store = self.manager.store
        ident = store.add(dict(agent_id="codex-secondary", task_name="old", working_directory=str(self.project),
                               routed_model="legacy"))
        self.assertTrue(store.claim(ident))
        store.finish(ident, "completed", {"model": "legacy", "final_response": "gpt-6.3-astra"})
        result = await self.manager.get_task_result(ident)
        self.assertIsNone(result["actual_model"])
        self.assertIsNone(result["requested_model"])


class StdioTests(unittest.TestCase):
    def test_mcp_stdio(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"AI_BRIDGE_HOME": tmp}):
            profile_manager.init_config()
            requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_tasks", "arguments": {}}}]
            proc = subprocess.run([sys.executable, "-m", "ai_bridge", "serve"], input="".join(json.dumps(r) + "\n" for r in requests), capture_output=True, text=True, timeout=15, cwd=Path(__file__).resolve().parent.parent)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            replies = {r["id"]: r for r in map(json.loads, proc.stdout.splitlines())}
            self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-06-18")
            descriptions = {t["name"]: t["description"] for t in replies[2]["result"]["tools"]}
            self.assertIn("submit_task", descriptions)
            for guidance in (replies[1]["result"]["instructions"], descriptions["route_task"]):
                for term in ("codex-secondary", "saved preferences", "functional", "workspace_write", "read_only"):
                    self.assertIn(term, guidance)
            self.assertEqual(json.loads(replies[3]["result"]["content"][0]["text"]), [])
