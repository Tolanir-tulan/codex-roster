"""Offline scheduling and configuration checks against a disposable queue."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from ai_bridge import profile_manager as profiles, providers, task_manager as tasks


class FixtureManager(tasks.Manager):
    def __init__(self, root):
        self.root = root
        self.store = tasks.Store(root)


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(tempfile.gettempdir()).resolve() / ("dispatch-" + uuid4().hex)
        base.mkdir()
        self.addCleanup(shutil.rmtree, base)
        self.root, self.project = base / "state", base / "project"
        self.root.mkdir()
        self.project.mkdir()
        self.enterContext(patch.object(profiles, "config_root", return_value=self.root))
        self.enterContext(patch.object(profiles, "REPO", base / "repo"))
        self.enterContext(patch.object(profiles, "find_executable", return_value=str(base / "cli.exe")))
        self.config = self.root / "agents.toml"
        shutil.copyfile(Path(profiles.__file__).with_name("agents.example.toml"), self.config)
        self.agents = profiles.load_agents()
        self.aid = "codex-secondary"
        self.agent = self.agents[self.aid]
        self.manager = FixtureManager(self.root)
        self.store = self.manager.store
        self.active, self.last, self.due = {}, {}, set()

    def enqueue(self, project, mode="workspace_write", session=None, timeout=1800, agent=None):
        return self.store.add(dict(agent_id=agent or self.aid, working_directory=project,
                                   execution_mode=mode, session_id=session, timeout=timeout))

    async def dispatch(self):
        with patch.object(tasks, "execute"):
            tasks._dispatch(self.store, self.root, self.agents, self.store.pending(),
                            self.active, self.last, self.due)
            await asyncio.gather(*(item[0] for item in self.active.values()))
        return list(self.active)

    async def test_project_spread_capacity_and_independent_provider(self):
        first = self.enqueue("A")
        second = self.enqueue("A", "read_only", timeout=15)
        third = self.enqueue("B")
        other = self.enqueue("A", "read_only", agent="antigravity")
        self.assertEqual(await self.dispatch(), [first, third, other])
        self.assertEqual(self.store.row(second)["status"], "queued")
        self.assertEqual(await self.dispatch(), [first, third, other])

    async def test_session_order_and_busy_session_do_not_block_other_jobs(self):
        first = self.enqueue("A", "read_only", "same")
        second = self.enqueue("A", "read_only", "same", 10)
        third = self.enqueue("B")
        self.assertEqual(await self.dispatch(), [first, third])
        del self.active[third]
        self.assertEqual(await self.dispatch(), [first])
        del self.active[first]
        self.assertEqual(await self.dispatch(), [second])

    async def test_single_slot_fast_read_then_oldest_write_across_polls(self):
        self.agents[self.aid] = replace(self.agent, max_concurrent=1)
        write = self.enqueue("A")
        self.enqueue("B", "read_only")
        short = self.enqueue("C", "read_only", timeout=20)
        self.assertEqual(await self.dispatch(), [short])
        self.enqueue("D", "read_only", timeout=10)
        self.active.clear()
        self.assertEqual(await self.dispatch(), [write])

    async def test_worker_overlaps_independent_projects_and_drains_queue(self):
        first = self.enqueue("A")
        second = self.enqueue("A")
        third = self.enqueue("B")
        started = []
        ready, release = asyncio.Event(), asyncio.Event()

        async def execute(store, root, ident, req):
            started.append(ident)
            if len(started) == 2:
                ready.set()
            await release.wait()
            store.finish(ident, "completed", {})

        with patch.object(tasks, "Manager", return_value=self.manager), \
                patch.object(tasks, "execute", execute), patch.object(tasks, "ensure_worker", side_effect=AssertionError), \
                patch.object(profiles, "find_executable", side_effect=AssertionError):
            async with asyncio.timeout(5):
                async with asyncio.TaskGroup() as group:
                    group.create_task(tasks.worker(idle_seconds=0))
                    await ready.wait()
                    self.assertEqual(started, [first, third])
                    self.assertEqual(self.store.row(second)["status"], "queued")
                    release.set()
        self.assertEqual(started, [first, third, second])
        self.assertEqual(self.store.pending(), [])

    async def submit(self, **kwargs):
        info = dict(available=True, modes=["read_only"], authentication="authenticated")
        with patch.object(tasks, "load_agents", return_value=self.agents), \
                patch.object(providers, "inspect_agent", return_value=info), \
                patch.object(tasks.codex_models, "resolve_selection", return_value=(None, None)), \
                patch("ai_bridge.routing.check_worker_budget"), patch.object(tasks, "ensure_worker"):
            submitted = await self.manager.submit_task(self.aid, "review", str(self.project),
                                                       "test", "read_only", **kwargs)
        ident = submitted["task_id"]
        return ident, json.loads(self.store.row(ident)["request"])

    async def test_new_defaults_explicit_settings_and_user_limit(self):
        self.assertEqual((self.agent.max_concurrent, self.agent.timeout), (2, 1800))
        self.assertEqual((await self.submit())[1]["timeout"], 1800)
        self.config.write_text('[[agents]]\nid="codex-secondary"\nprovider="codex"\n')
        self.assertEqual(profiles.load_agents()[self.aid], replace(self.agent, display_name=self.aid,
                                                                 modes=("read_only",)))
        with self.config.open("a") as stream:
            stream.write("max_concurrent=1\ntimeout=600\n")
        self.agents = profiles.load_agents()
        self.assertEqual(self.agents[self.aid].max_concurrent, 1)
        self.assertEqual((await self.submit())[1]["timeout"], 600)
        self.assertEqual((await self.submit(timeout=45))[1]["timeout"], 45)
        with self.assertRaisesRegex(ValueError, "configured execution limit"):
            await self.submit(timeout=601)
        self.agents[self.aid] = replace(self.agent, timeout=5000)
        self.assertEqual((await self.submit())[1]["timeout"], 1800)
        self.assertEqual((await self.submit(timeout=2400))[1]["timeout"], 2400)

    async def test_identity_preserves_execution_options_and_legacy_guard(self):
        agent = replace(self.agent, provider_options={"nested": [{"a": 1, "b": 2}]})
        self.agents[self.aid] = agent
        _, req = await self.submit()
        reordered = replace(agent, provider_options={"nested": [{"b": 2, "a": 1}], "save_diagnostics": True})
        self.assertTrue(tasks._matches_agent(req, reordered))
        self.assertTrue(tasks._matches_agent(req, replace(agent, executable=Path(agent.executable).as_posix())))
        self.assertFalse(tasks._matches_agent(dict(req, identity="changed"), agent))
        self.assertEqual(req["identity"], tasks.identity(agent))
        legacy = {"identity": req["identity"]}
        self.assertTrue(tasks._matches_agent(legacy, agent))
        self.assertFalse(tasks._matches_agent(legacy, reordered))
        for change in (dict(model="different"), dict(executable="other.exe"), dict(auto_executable=False),
                       dict(profile_directory=self.root), dict(provider="claude"), dict(provider_options={})):
            self.assertFalse(tasks._matches_agent(req, replace(agent, **change)))

    async def test_codex_resolution_retry_still_requires_the_submitted_identity(self):
        missing = replace(self.agent, executable=None)
        with patch.object(providers, "inspect_agent") as inspect, patch.object(tasks, "run_process") as run:
            for change in (dict(executable="other.exe"), dict(auto_executable=False),
                           dict(profile_directory=self.root), dict(model="different"),
                           dict(provider_options={"changed": True}), dict(provider="claude")):
                with self.subTest(change=change):
                    ident, req = await self.submit()
                    self.assertTrue(self.store.claim(ident))
                    changed = replace(self.agent, **change)
                    attempts = [{self.aid: missing}, {self.aid: changed}, AssertionError("Unexpected retry")]
                    with patch.object(tasks, "load_agents", side_effect=attempts) as load:
                        await tasks.execute(self.store, self.root, ident, req)
                    self.assertEqual(load.call_count, 2)
                    self.assertIn("Agent configuration changed", self.store.row(ident)["result"])
            inspect.assert_not_awaited()
            run.assert_not_awaited()

    async def test_execution_rechecks_limit_account_and_diagnostic_consent(self):
        ident, req = await self.submit(routed_profile="original")
        self.agents[self.aid] = replace(self.agent, timeout=90, provider_options={"save_diagnostics": True})
        info = dict(available=True, modes=["read_only"], authentication="authenticated")
        with patch.object(tasks, "load_agents", return_value=self.agents), \
                patch.object(providers, "inspect_agent", return_value=info), \
                patch.object(tasks, "worktree_root"), patch.object(tasks, "agent_env", return_value={}), \
                patch.object(providers, "validate_workspace"), patch.object(providers, "build_command",
                                                                           return_value=([], None)), \
                patch("ai_bridge.routing.check_worker_budget"), patch("ai_bridge.roles.profile_id",
                                                                      return_value="original") as account, \
                patch.object(tasks, "run_process", return_value=("", "", -1, "timed_out")) as run:
            self.assertTrue(self.store.claim(ident))
            await tasks.execute(self.store, self.root, ident, req)
            self.assertEqual(self.store.row(ident)["status"], "timed_out")
            self.assertEqual(run.await_args.args[4], 90)
            self.assertFalse((self.root / "diagnostics").exists())
            account.return_value = "other"
            ident = self.store.add(req)
            self.assertTrue(self.store.claim(ident))
            await tasks.execute(self.store, self.root, ident, req)
            self.assertIn("account changed", self.store.row(ident)["result"])
            run.assert_awaited_once()
