"""Offline regression tests for explicit secondary Codex text requests."""
import asyncio
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch

from ai_bridge import catalog, codex_models, profile_manager, providers, roles, routing, server, task_manager
from ai_bridge.profile_manager import Agent


SECONDARY = "codex-secondary"
TARGET = SECONDARY + ":gpt"
MODES = ("read_only", "workspace_write")
READY = {"available": True, "authentication": "authenticated", "modes": MODES}


class OfflineManager(task_manager.Manager):
    def __init__(self):
        self.root = Path.cwd().parent / "mock-bridge"
        self.store = Mock()
        self.store.add.side_effect = (str(n) for n in range(100))


class SecondaryRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = Agent(SECONDARY, "Secondary", "codex", "codex.exe", Path("profile"),
                           modes=MODES, max_concurrent=1)
        self.agents = {a.id: a for a in (
            self.agent, replace(self.agent, id="alternate", profile_directory=Path("alternate")),
            Agent("agy", "Google", "antigravity"), Agent("claude", "Claude", "claude"))}
        self.ids = {"primary": "desktop", SECONDARY: "local", "alternate": "other"}
        self.settings = {"Rules": [], "Image": "primary:image"}

        def mock(module, name, **kwargs):
            return self.enterContext(patch.object(module, name, **kwargs))

        self.load = mock(routing, "load_agents", return_value=self.agents)
        mock(task_manager, "load_agents", return_value=self.agents)
        mock(routing, "read_settings", return_value=self.settings)
        mock(roles, "signed_in", side_effect=lambda agents: self.ids.copy())
        mock(roles, "profile_id", return_value="local")
        self.state = mock(routing.budget, "state", side_effect=lambda account, role: {
            "Account": account, "Paused": False, "Override": False, "LimitEnabled": True})
        self.observe = mock(routing.budget, "observe", return_value={"Account": "local", "Paused": False})
        self.primary = mock(routing, "primary_quota", return_value={})
        self.quota = mock(catalog, "codex_quota", return_value=([], None))
        self.image = mock(catalog, "_codex_image", return_value=False)
        self.google = mock(catalog, "google_quota", return_value=[])
        self.models = mock(catalog, "_agy_model", return_value={"gpt": "gpt-test"})
        self.worker = mock(task_manager, "ensure_worker")
        mock(task_manager, "_probe_directory")
        mock(profile_manager, "agent_env", return_value={})
        self.guard = mock(providers.codex, "validate_customizations")
        mock(providers.tempfile, "TemporaryDirectory", return_value=nullcontext("."))
        self.probe = mock(providers, "_probe", side_effect=self.cli)
        self.inventory = mock(codex_models, "app_server_query", return_value=[
            {"model": "gpt-test", "efforts": ["high"]}])
        self.manager = OfflineManager()

    @staticmethod
    async def cli(argv, env, cwd):
        if argv[-1] == "--version":
            return 0, "codex-cli 1.0.0"
        if argv[-1] == "status":
            return 0, "Logged in using ChatGPT"
        return 0, "--ignore-user-config --ignore-rules --config --json --sandbox --skip-git-repo-check"

    async def route(self, **kwargs):
        return await server.call(self.manager, "route_task", dict(
            kind="gpt", target=TARGET, prompt="review", working_directory=str(Path.cwd()),
            model="gpt-test", reasoning_effort="high", **kwargs))

    async def test_busy_burst_shares_each_probe_stage_but_submits_each_request_once(self):
        self.manager.store.listing.return_value = [{"agent": SECONDARY, "status": "running"}]
        results = await asyncio.gather(*(self.route() for _ in range(12)))
        self.assertEqual(len({result["task_id"] for result in results}), 12)
        self.assertEqual(self.manager.store.add.call_count, 12)
        self.assertEqual(self.worker.await_count, 12)
        for submitted in self.manager.store.add.call_args_list:
            request, = submitted.args
            self.assertEqual((request["agent_id"], request["execution_mode"]), (SECONDARY, "read_only"))
            self.assertEqual((request["routed_model"], request["requested_reasoning_effort"]), ("gpt-test", "high"))
        self.assertEqual(self.load.call_args_list, [call(resolve_for=(SECONDARY,))] * 12 + [call(resolve_for=())] * 12)
        self.quota.assert_awaited_once_with(self.agent, include_sample=True)
        self.inventory.assert_awaited_once_with(self.agent, codex_models._inventory, timeout=12)
        for unrelated in (self.primary, self.image, self.google, self.models):
            unrelated.assert_not_awaited()
        # One inspection at resolution and one independent inspection at submission.
        self.assertEqual(self.probe.await_count, 8)
        self.assertEqual(self.guard.call_count, 13)
        self.assertTrue(all(c.args[0][0] == self.agent.executable for c in self.probe.await_args_list))

    async def test_timeout_retries_once_for_all_waiters_and_does_not_cache_failures(self):
        async def timeout(argv, env, cwd):
            if argv[-1] == "--version":
                return "timed out", ""
            return await self.cli(argv, env, cwd)

        self.probe.side_effect = timeout
        errors = await asyncio.gather(*(self.route() for _ in range(4)), return_exceptions=True)
        self.assertEqual([str(exc) for exc in errors], ["Requested GPT model is unavailable"] * 4)
        self.assertEqual(self.probe.await_count, 8)
        self.quota.assert_awaited_once()
        self.manager.store.add.assert_not_called()
        self.probe.side_effect = self.cli
        self.assertEqual((await routing.resolve("gpt", TARGET))["agent_id"], SECONDARY)
        self.assertEqual(self.probe.await_count, 12)
        self.assertEqual(self.quota.await_count, 2)

    async def test_login_timeout_needs_a_successful_recheck(self):
        attempts = 0

        async def interrupted(argv, env, cwd):
            nonlocal attempts
            if argv[-1] == "status":
                attempts += 1
                if attempts == 1:
                    return "timed out", ""
            return await self.cli(argv, env, cwd)

        self.probe.side_effect = interrupted
        results = await asyncio.gather(*(routing.resolve("gpt", TARGET) for _ in range(4)))
        self.assertTrue(all(result["agent_id"] == SECONDARY for result in results))
        self.assertEqual(attempts, 2)
        self.quota.assert_awaited_once()

    async def test_concurrent_inspections_do_not_share_a_guard_failure_or_different_login(self):
        self.guard.side_effect = [None, ValueError("untrusted customization"), None]
        with patch.object(roles, "profile_id", side_effect=["local", "replacement"]):
            valid, rejected, changed = await asyncio.gather(
                *(providers.inspect_agent(self.agent) for _ in range(3)))
        self.assertEqual(valid["authentication"], "authenticated")
        self.assertEqual(rejected["modes"], [])
        self.assertEqual(rejected["authentication"], "unknown")
        self.assertEqual(changed["authentication"], "authenticated")
        self.assertEqual(self.probe.await_count, 4 + 2 + 4)

    async def test_transient_error_then_success_does_not_mask_a_later_logout(self):
        with patch.object(catalog, "inspect_agent", side_effect=[
                BlockingIOError(), READY, {**READY, "authentication": "required"}]) as inspect:
            results = await asyncio.gather(*(routing.resolve("gpt", TARGET) for _ in range(5)))
            self.assertTrue(all(result["agent_id"] == SECONDARY for result in results))
            self.assertEqual(inspect.await_count, 2)
            with self.assertRaisesRegex(ValueError, "unavailable"):
                await routing.resolve("gpt", TARGET)
            self.assertEqual(inspect.await_count, 3)

    async def test_cancelling_one_waiter_preserves_others_and_checks_mode_per_request(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(agent):
            started.set()
            await release.wait()
            return {**READY, "modes": ["read_only"]}

        with patch.object(catalog, "inspect_agent", side_effect=slow) as inspect:
            first = asyncio.create_task(routing.resolve("gpt", TARGET))
            await asyncio.wait_for(started.wait(), 5)
            read = asyncio.create_task(routing.resolve("gpt", TARGET))
            write = asyncio.create_task(routing.resolve("gpt", TARGET, "workspace_write"))
            await asyncio.sleep(0)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            release.set()
            self.assertEqual((await read)["agent_id"], SECONDARY)
            with self.assertRaisesRegex(ValueError, "Unsupported execution mode"):
                await write
            inspect.assert_awaited_once()
            self.quota.assert_awaited_once()

    async def test_physical_binding_and_reversed_roles_follow_quota_and_profile(self):
        self.settings.update(SecondaryProfile="other")
        self.quota.return_value = ([], {"account_id": "other", "remaining": 13, "has_five_hour": False})
        self.observe.return_value = {"Account": "other", "Paused": False}
        result = await routing.resolve("gpt", TARGET, "workspace_write")
        self.assertEqual((result["agent_id"], result["_profile"]), ("alternate", "other"))
        self.quota.assert_awaited_once_with(self.agents["alternate"], include_sample=True)
        self.observe.assert_called_once_with("other", "secondary", False, 13, None)
        self.assertEqual(self.load.call_args_list, [call(resolve_for=()), call(resolve_for=("alternate",))])
        self.primary.assert_not_awaited()

        self.settings.update(PrimaryProfile="local", SecondaryProfile="desktop")
        self.primary.return_value = {"sample": {"account_id": "desktop", "remaining": 5}}
        self.observe.return_value = {"Account": "desktop", "Paused": True}
        with self.assertRaisesRegex(ValueError, "暫停"):
            await routing.resolve("gpt", TARGET)
        self.observe.return_value = {"Account": "desktop", "Paused": False}
        result = await routing.resolve("gpt", TARGET)
        self.assertEqual((result["action"], result["_profile"]), ("primary", "desktop"))
        self.assertEqual(self.primary.await_count, 2)
        self.quota.assert_awaited_once()

    async def test_refresh_budget_and_fall_back_to_current_pause_on_missing_or_foreign_sample(self):
        self.observe.return_value = {"Account": "local", "Paused": True}
        self.quota.return_value = ([], {"account_id": "local", "remaining": 9})
        with self.assertRaisesRegex(ValueError, "暫停"):
            await self.route()
        self.state.side_effect = lambda account, role: {"Account": account, "Paused": role == "secondary"}
        for response in (TimeoutError(), ([], None), ([], {"account_id": "other"})):
            with self.subTest(response=response):
                self.quota.side_effect = [response]
                with self.assertRaisesRegex(ValueError, "暫停"):
                    await self.route()
        self.observe.assert_called_once_with("local", "secondary", None, 9, None)
        self.manager.store.add.assert_not_called()

    async def test_account_change_during_probe_rejects_old_caller_and_separates_new_one(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(agent):
            started.set()
            await release.wait()
            return READY

        self.settings.update(SecondaryProfile="local")
        with patch.object(catalog, "inspect_agent", side_effect=slow) as inspect:
            old = asyncio.create_task(routing.resolve("gpt", TARGET))
            await asyncio.wait_for(started.wait(), 5)
            self.ids[SECONDARY] = "replacement"
            with self.assertRaises(ValueError):
                await routing.resolve("gpt", TARGET)
            self.settings.clear()
            new = asyncio.create_task(routing.resolve("gpt", TARGET))
            await asyncio.sleep(0)
            release.set()
            with self.assertRaisesRegex(ValueError, "profile changed"):
                await old
            self.assertEqual((await new)["agent_id"], SECONDARY)
            self.assertEqual(inspect.await_count, 2)
            self.assertEqual(self.quota.await_count, 2)

    async def test_unavailable_unsupported_and_unauthenticated_do_not_submit(self):
        for info in ({"available": False}, {"modes": []}, {"authentication": "required"},
                     {"authentication": "unauthenticated"}, {"authentication": "unknown"}):
            with self.subTest(info=info), patch.object(catalog, "inspect_agent", return_value={**READY, **info}) as inspect:
                with self.assertRaisesRegex(ValueError, "unavailable"):
                    await self.route()
                inspect.assert_awaited_once()
        self.agents[SECONDARY] = replace(self.agent, modes=("read_only",))
        with self.assertRaisesRegex(ValueError, "Unsupported execution mode"):
            await self.route(execution_mode="workspace_write")
        self.agents[SECONDARY] = replace(self.agent, enabled=False)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            await self.route()
        self.agents[SECONDARY] = replace(self.agent, executable=None)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            await self.route()
        self.manager.store.add.assert_not_called()

    async def test_simultaneous_model_selections_are_validated_individually(self):
        choices = [("gpt-test", "high"), ("gpt-test", "unsupported"), ("unknown", "high")]
        results = await asyncio.gather(*(codex_models.resolve_selection(self.agent, *args)
                                         for args in choices), return_exceptions=True)
        self.assertEqual(results[0], choices[0])
        self.assertTrue(all(isinstance(error, ValueError) for error in results[1:]))
        self.inventory.assert_awaited_once()
        self.inventory.return_value = [{"model": "gpt-test", "efforts": ["low"]}]
        with self.assertRaisesRegex(ValueError, "high"):
            await self.route()
        self.assertEqual(self.inventory.await_count, 2)
        self.manager.store.add.assert_not_called()

    async def test_changed_account_or_failed_model_query_cannot_authorize_selection(self):
        with patch.object(roles, "profile_id", side_effect=["local", "replacement"]):
            with self.assertRaises(ValueError):
                await codex_models.resolve_selection(self.agent, "gpt-test", "high")
        self.inventory.side_effect = TimeoutError()
        with self.assertRaises(ValueError):
            await self.route()
        self.manager.store.add.assert_not_called()
        self.inventory.side_effect = None
        self.assertEqual((await self.route())["requested_reasoning_effort"], "high")
        self.assertEqual(self.inventory.await_count, 3)

    async def test_other_targets_and_rules_still_use_full_catalog(self):
        with patch.object(catalog, "inspect_agent", return_value=READY) as inspect:
            self.assertEqual((await routing.resolve("gpt", "agy:gpt"))["model"], "gpt-test")
            self.assertEqual((await routing.resolve("gpt"))["action"], "primary")
            self.assertEqual((await routing.resolve("image"))["action"], "primary_image_tool")
            self.assertEqual(inspect.await_count, 2 * len(self.agents))
            self.assertEqual(self.primary.await_count, 2)
            self.assertEqual(self.google.await_count, 2)
            self.assertEqual(self.image.await_count, 4)
