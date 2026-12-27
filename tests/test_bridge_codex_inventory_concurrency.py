"""Offline checks for concurrent, account-scoped Codex model selection."""
import asyncio
from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, call, patch

from ai_bridge import codex_models as models, roles
from ai_bridge.profile_manager import Agent


class InventoryConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = Agent("secondary", "Secondary", "codex", "cli", Path("profile"))
        self.identity = self.enterContext(patch.object(roles, "profile_id", return_value="first"))
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.query = self.enterContext(patch.object(models, "app_server_query", side_effect=self.server))
        self.account = {"account": {}}
        self.page = {"data": [
            {"model": "one", "supportedReasoningEfforts": ["high"]},
            {"model": "two", "supportedReasoningEfforts": ["low"]},
            {"model": models.PREFERRED[0], "supportedReasoningEfforts": [models.PREFERRED[1]]},
        ]}
        self.rpc = AsyncMock(side_effect=lambda method, params: self.account if method == "account/read" else self.page)

    async def server(self, agent, query, *, timeout):
        self.started.set()
        await self.release.wait()
        return await query(self.rpc)

    async def start_selection(self):
        task = asyncio.create_task(models.resolve_selection(self.agent, "one", "high"))
        await asyncio.wait_for(self.started.wait(), 3)
        return task

    async def test_burst_shares_only_live_read_and_validates_each_choice(self):
        choices = [("one", "high"), ("two", None), ("two", "high"), ("unknown", "low")] * 3
        tasks = [asyncio.create_task(models.resolve_selection(replace(self.agent), *choice)) for choice in choices]
        await asyncio.wait_for(self.started.wait(), 3)
        self.release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        self.query.assert_awaited_once_with(self.agent, models._inventory, timeout=12)
        self.assertEqual(self.rpc.await_args_list, [
            call("account/read", {"refreshToken": False}),
            call("model/list", {"includeHidden": False, "limit": 100, "cursor": None}),
        ])
        for choice, result in zip(choices, results):
            if choice in (("two", "high"), ("unknown", "low")):
                self.assertIsInstance(result, ValueError)
            else:
                self.assertEqual(result, choice)

        self.account = {"account": None}
        with self.assertRaises(ValueError):
            await models.resolve_selection(self.agent, "one", "high")
        self.assertEqual(self.query.await_count, 2)
        self.assertEqual(self.rpc.await_count, 3)

    async def test_completed_read_cannot_be_joined_before_waiters_resume(self):
        followup = None

        async def finish(agent, query, *, timeout):
            nonlocal followup
            if followup is None:
                # Queue the next caller ahead of the first waiter's wakeup.
                followup = asyncio.create_task(models.resolve_selection(agent, "two"))
                return [{"model": "one", "efforts": []}]
            return [{"model": "two", "efforts": []}]

        self.query.side_effect = finish
        self.assertEqual(await models.resolve_selection(self.agent, "one"), ("one", None))
        self.assertEqual(await followup, ("two", None))
        self.assertEqual(self.query.await_count, 2)

    async def test_inventory_consumer_cannot_change_pending_validation(self):
        async def consume():
            options, _ = await models.inventory(self.agent)
            options[0]["efforts"].append("low")

        self.release.set()
        consumed, result = await asyncio.gather(consume(), models.resolve_selection(self.agent, "one", "low"),
                                                return_exceptions=True)
        self.assertIsNone(consumed)
        self.assertIsInstance(result, ValueError)
        self.query.assert_awaited_once()

    async def test_cancelling_first_waiter_preserves_other_selection(self):
        first = await self.start_selection()
        other = asyncio.create_task(models.resolve_selection(self.agent, "two", "low"))
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.release.set()
        self.assertEqual(await other, ("two", "low"))
        self.query.assert_awaited_once()

    async def test_last_cancellation_drains_query_before_next_request(self):
        cleaned = asyncio.Event()

        async def blocked(*args, **kwargs):
            try:
                return await self.server(*args, **kwargs)
            finally:
                await asyncio.sleep(0)
                cleaned.set()

        self.query.side_effect = blocked
        task = await self.start_selection()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(cleaned.is_set())
        self.release.set()
        self.assertEqual(await models.resolve_selection(self.agent, "two"), ("two", None))
        self.assertEqual(self.query.await_count, 2)

    async def test_shared_failure_and_server_cancellation_allow_fresh_queries(self):
        for failure, expected in [(TimeoutError(), ValueError), (OSError(), ValueError),
                                  (asyncio.CancelledError(), asyncio.CancelledError)]:
            with self.subTest(failure=type(failure)):
                self.query.reset_mock()
                self.query.side_effect = failure
                results = await asyncio.gather(*(models.resolve_selection(self.agent, "one") for _ in range(3)),
                                               return_exceptions=True)
                self.assertTrue(all(isinstance(result, expected) for result in results))
                self.query.assert_awaited_once()
                self.query.side_effect = self.server
                self.release.set()
                self.assertEqual(await models.resolve_selection(self.agent, "one"), ("one", None))
                self.assertEqual(self.query.await_count, 2)

    async def test_independent_cli_and_profile_sources(self):
        agents = [self.agent, replace(self.agent, executable="another-cli"),
                  replace(self.agent, profile_directory=Path("other")), replace(self.agent, id="other"),
                  replace(self.agent, auto_executable=True)]
        self.release.set()
        results = await asyncio.gather(*(models.resolve_selection(agent, "one") for agent in agents * 2))
        self.assertEqual(results, [("one", None)] * len(results))
        self.assertEqual(self.query.await_count, len(agents))

    async def test_other_event_loop_cannot_join_pending_query(self):
        first = await self.start_selection()
        self.query.side_effect = None
        self.query.return_value = [{"model": "two", "efforts": ["low"]}]
        other = await asyncio.to_thread(asyncio.run, models.resolve_selection(self.agent, "two", "low"))
        self.release.set()
        self.assertEqual(other, ("two", "low"))
        self.assertEqual(await first, ("one", "high"))
        self.assertEqual(self.query.await_count, 2)

    async def test_change_or_logout_during_read_rejects_old_selection(self):
        for identity in ("second", ""):
            with self.subTest(identity=identity):
                self.started.clear()
                self.release.clear()
                self.identity.return_value = "first"
                old = await self.start_selection()
                self.identity.return_value = identity
                self.release.set()
                with self.assertRaises(ValueError):
                    await old

    async def test_replacement_account_can_select_while_old_read_is_pending(self):
        old = await self.start_selection()
        self.identity.return_value = "second"
        self.query.side_effect = None
        self.query.return_value = [{"model": "replacement", "efforts": ["low"]}]
        choices = asyncio.gather(models.resolve_selection(self.agent, "replacement", "low"),
                                 models.resolve_selection(self.agent, "one"), return_exceptions=True)
        selected, unavailable = await asyncio.wait_for(choices, 3)
        self.assertEqual(selected, ("replacement", "low"))
        self.assertIsInstance(unavailable, ValueError)
        self.release.set()
        with self.assertRaises(ValueError):
            await old
        self.assertEqual(self.query.await_count, 2)

    async def test_observed_switch_back_cannot_rejoin_previous_read(self):
        for identity in ("second", ""):
            with self.subTest(identity=identity):
                self.started.clear()
                self.release.clear()
                self.query.reset_mock()
                old = await self.start_selection()
                self.identity.return_value = identity
                other = asyncio.create_task(models.resolve_selection(self.agent, "two"))
                await asyncio.sleep(0)
                self.identity.return_value = "first"
                new = asyncio.create_task(models.resolve_selection(self.agent, "one"))
                await asyncio.sleep(0)
                self.release.set()
                results = await asyncio.gather(old, other, new, return_exceptions=True)
                self.assertIsInstance(results[0], ValueError)
                self.assertIsInstance(results[1], ValueError)
                self.assertEqual(results[2], ("one", None))
                self.assertEqual(self.query.await_count, 3)

    async def test_unidentified_profiles_require_independent_live_account_checks(self):
        self.identity.return_value = ""
        self.account = {"account": None}
        self.release.set()
        results = await asyncio.gather(*(models.resolve_selection(self.agent, "one") for _ in range(2)),
                                       return_exceptions=True)
        self.assertTrue(all(isinstance(result, ValueError) for result in results))
        self.assertEqual(self.query.await_count, 2)
        self.assertEqual(self.rpc.await_args_list, [call("account/read", {"refreshToken": False})] * 2)
        self.account = {"account": {}}
        self.assertEqual(await models.resolve_selection(self.agent, "one"), ("one", None))
        self.assertEqual(self.query.await_count, 3)

    async def test_defaults_still_validate_and_automatic_skips_inventory(self):
        with patch.object(models, "config_root") as root:
            root.return_value.__truediv__.return_value.open.side_effect = FileNotFoundError
            self.assertEqual(await models.resolve_selection(self.agent, models.AUTO), (None, None))
            with self.assertRaises(ValueError):
                await models.resolve_selection(self.agent, models.AUTO, "high")
            self.query.assert_not_awaited()
            self.identity.assert_not_called()
            self.release.set()
            self.assertEqual(await models.resolve_selection(self.agent), models.PREFERRED)
            self.assertEqual(await models.resolve_selection(replace(self.agent, model="two")), ("two", None))
            with self.assertRaises(ValueError):
                await models.resolve_selection(replace(self.agent, model="unknown"))
            self.assertEqual(self.query.await_count, 3)
