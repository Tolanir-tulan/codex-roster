import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from ai_bridge import codex_models as models
from ai_bridge.profile_manager import Agent
from ai_bridge.storage import Store


class ModelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "bridge"
        self.root.mkdir()
        self.enterContext(patch.dict(os.environ, AI_BRIDGE_HOME=str(self.root)))
        self.agent = Agent("codex-secondary", "Secondary", "codex", "codex.exe", self.root / "profile")
        self.enterContext(patch("ai_bridge.codex_models.load_agents", return_value={self.agent.id: self.agent}))
        self.enterContext(patch("ai_bridge.routing.read_settings", return_value={}))
        self.astra = {"model": "gpt-6.3-astra", "efforts": ["medium", "ultra"]}
        self.luna = {"model": "gpt-6-luna", "efforts": ["low", "max"]}
        self.query = self.enterContext(patch("ai_bridge.codex_models.app_server_query",
                                            new=AsyncMock(return_value=[self.astra, self.luna])))

    async def test_account_pagination_and_supported_tokens(self):
        page1 = {"data": [{"model": "hidden", "hidden": True}, {"model": "--bad"},
                          {"model": "gpt-6.3-astra", "displayName": "Astra",
                           "supportedReasoningEfforts": [{"reasoningEffort": "ultra"}, {"reasoningEffort": "bad="}],
                           "defaultReasoningEffort": "medium"}], "nextCursor": "next"}
        page2 = {"data": [{"model": "gpt-6-luna", "supportedReasoningEfforts": ["low", "max"]}]}
        rpc = AsyncMock(side_effect=[{"account": {}}, page1, page2])
        result = await models._inventory(rpc)
        self.assertEqual([r["model"] for r in result], ["gpt-6.3-astra", "gpt-6-luna"])
        self.assertEqual(result[0]["efforts"], ["ultra"])
        self.assertIsNone(result[0]["defaultReasoningEffort"])
        self.assertEqual(rpc.await_args.args, ("model/list", {"cursor": "next", "includeHidden": False, "limit": 100}))
        with self.assertRaises(ValueError):
            await models._inventory(AsyncMock(side_effect=[{"account": {}}, page1, page1]))
        with self.assertRaises(PermissionError):
            await models._inventory(AsyncMock(return_value={"account": None}))

    async def test_first_use_persisted_choices_and_per_task_override(self):
        self.assertEqual(await models.resolve_selection(self.agent), ("gpt-6.3-astra", "ultra"))
        self.assertFalse((self.root / "codex-model.json").exists())
        page = await models.page("gpt-6-luna", "low")
        self.assertTrue(page["saved"])
        self.assertEqual(await models.resolve_selection(self.agent), ("gpt-6-luna", "low"))
        self.assertEqual(await models.resolve_selection(self.agent, "gpt-6.3-astra"), ("gpt-6.3-astra", None))
        self.assertEqual(await models.resolve_selection(self.agent, reasoning_effort="max"), ("gpt-6-luna", "max"))
        self.assertFalse((await models.page("gpt-6-luna", "ultra"))["saved"])
        self.assertEqual((await models.page())["reasoning_effort"], "low")
        self.query.return_value = [self.astra]
        self.assertIn("gpt-6-luna", (await models.page())["reason"])
        with self.assertRaises(ValueError):
            await models.resolve_selection(self.agent)

    async def test_no_fabricated_options_or_silent_fallback(self):
        for model, effort in [("unknown", "max"), ("automatic", "ultra"), ("gpt-6-luna", "ultra"),
                              ("gpt-6.3-astra", "ultra\n"), ([], "max"), ("", "medium")]:
            with self.assertRaises(ValueError):
                await models.resolve_selection(self.agent, model, effort)
        self.query.side_effect = OSError("private error text")
        result = await models.page()
        self.assertFalse(result["available"])
        self.assertNotIn("private", result["reason"])
        with self.assertRaises(ValueError):
            await models.resolve_selection(self.agent)
        self.assertTrue((await models.page("automatic", "automatic"))["saved"])
        self.query.reset_mock()
        self.assertEqual(await models.resolve_selection(self.agent), (None, None))
        self.query.assert_not_awaited()

    async def test_old_history_projection_excludes_prompts_and_paths(self):
        Store(self.root).add(dict(agent_id=self.agent.id, task_name="old", prompt="private text",
                                  working_directory="private path", execution_mode="read_only"))
        item, = (await models.page())["tasks"]
        self.assertNotIn("private", str(item))
        self.assertIsNone(item["actual_model"])
        self.assertIsNone(item["requested_model"])
