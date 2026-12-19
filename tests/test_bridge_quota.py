"""Test Google quota parsing and CLI selection without network calls."""
import json
import os
from pathlib import Path
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from ai_bridge.quota import google_quota
from ai_bridge.cli import quota_cards


def provider(provider_name="antigravity", executable=None):
    return SimpleNamespace(provider=provider_name, executable=executable)


def envelope(buckets):
    return json.dumps({"account": "private@example.com", "command": {"data": {"groups": [
        {"name": "Gemini Models", "buckets": buckets}
    ]}}})


class GoogleQuotaTests(unittest.IsolatedAsyncioTestCase):
    async def test_roster_groups_preserve_shared_pool_and_hide_epoch(self):
        agent = SimpleNamespace(id="antigravity", display_name="Antigravity", provider="antigravity", enabled=True)
        rows = [{"label": group + " · " + period + " Limit Remaining", "remaining": remaining,
                 "reset": "1970-01-01T00:00:00Z", "note": ""}
                for group in ("Gemini Models", "Claude and GPT models")
                for period, remaining in (("Weekly", 0), ("Five Hour", 97.36))]
        secondary = SimpleNamespace(id="codex-secondary", display_name="Codex secondary", provider="codex", enabled=True)
        with patch("ai_bridge.cli.load_agents", return_value={a.id: a for a in (secondary, agent)}), patch(
                "ai_bridge.quota.google_quota", AsyncMock(return_value=rows)), patch(
                "ai_bridge.codex_quota.codex_quota", AsyncMock(return_value=[])) as read_secondary:
            card, missing = await quota_cards(overview=True)
            self.assertTrue(missing["CanAdd"] and missing["Provider"] == "claude")
            read_secondary.assert_not_awaited()
            self.assertEqual(len(await quota_cards()), 2)
            read_secondary.assert_awaited_once_with(secondary)
        self.assertEqual(len(card["Lines"]), 4)
        self.assertEqual([r["Remaining"] for r in card["Lines"]], [97.36, 0, 97.36, 0])
        self.assertEqual(sum("Claude 與 GPT" in r["Label"] for r in card["Lines"]), 2)
        self.assertTrue(all(r["Reset"] == "" for r in card["Lines"]))

    async def test_management_is_bound_to_provider_and_opaque_account(self):
        from ai_bridge.quota import _parse_usage
        agents = {key: SimpleNamespace(id=key, display_name="Same", provider=kind, enabled=True, executable="cli")
                  for key, kind in (("my-google", "antigravity"), ("work", "claude"))}
        rows = _parse_usage(envelope([{"name": "Weekly", "disabled": True}]), overview=True)
        with patch("ai_bridge.cli.load_agents", return_value=agents), patch(
                "ai_bridge.quota.google_quota", AsyncMock(return_value=rows)), patch(
                "ai_bridge.providers.inspect_agent", AsyncMock(return_value={"authentication": "required",
                    "version": "2", "available": True})) as inspect:
            ag, claude = await quota_cards(overview=True)
            self.assertTrue(ag["CanLogin"] and ag["Lines"][0]["Disabled"])
            self.assertEqual(len(ag["Identity"]), 64)
            self.assertNotIn("@", str(ag))
            self.assertTrue(claude["CanLogin"] and not claude["Uncertain"] and not claude["Lines"])
            self.assertEqual(claude["Agent"], "work")
            agents["work"].enabled = False
            _, disabled = await quota_cards(overview=True)
            self.assertTrue(disabled["Disabled"] and not disabled["CanLogin"])
            inspect.assert_awaited_once()

    async def test_same_display_names_distinct_agents_and_pools(self):
        from ai_bridge.quota import _parse_usage
        from ai_bridge import routing
        from datetime import datetime, timedelta, timezone
        import tempfile
        agents = {key: SimpleNamespace(id=key, display_name="Same", provider="antigravity", enabled=True)
                  for key in ("first", "second")}
        groups = [{"name": "Same", "id": pool, "buckets": [
            {"name": "Weekly", "remaining_fraction": .44}, {"name": "5-hour", "remaining_fraction": .21}]}
            for pool in ("p1", "p2")]
        rows = _parse_usage(json.dumps({"command": {"data": {"groups": groups}}}))
        with patch("ai_bridge.cli.load_agents", return_value=agents), patch(
                "ai_bridge.quota.google_quota", AsyncMock(return_value=rows)) as read:
            cards = await quota_cards(overview=True)
            self.assertEqual(read.await_count, 1)
            agents["second"].profile_directory = Path("other")
            await quota_cards(overview=True)
            self.assertEqual(read.await_count, 3)
        lines = [line for card in cards for line in card["Lines"]]
        self.assertEqual(len({(r["Owner"], r["Pool"], r["Window"]) for r in lines}), 8)
        with tempfile.TemporaryDirectory() as root, patch("ai_bridge.budget.config_root", return_value=Path(root)), \
                patch.object(routing, "load_agents", return_value=agents), patch.object(routing, "read_settings", return_value={}), \
                patch.object(routing.roles, "signed_in", return_value={}):
            edit = {**lines[0], "ResetAt": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()}
            self.assertTrue(routing.quota_resets(edit)["Ok"])
            self.assertFalse(routing.quota_resets({**edit, "Agent": "second"})["Ok"])
            self.assertEqual(len(routing.quota_resets()["Resets"]), 1)

    async def query(self, version, output, code=0, stderr="", state="completed"):
        executable = str(Path.cwd() / "agy.exe")
        runner = AsyncMock(side_effect=[(version, "", 0, "completed")] + [(output, stderr, code, state)] * 2)
        with patch("ai_bridge.quota.agent_env", return_value={}), patch("ai_bridge.quota.validate_workspace"), patch("ai_bridge.quota._run", runner):
            rows = await google_quota(provider(executable=executable))
        return rows, runner

    async def test_antigravity_version_and_usage_skip_background_updater(self):
        raw = envelope([{"name": "Weekly", "remaining_fraction": 0.67}])
        rows, runner = await self.query("1.5.28", raw)
        self.assertEqual(rows[0]["remaining"], 67)
        self.assertEqual([call.args[1] for call in runner.await_args_list], [["--version"], ["usage", "--json"]])
        for call in runner.await_args_list:
            self.assertEqual(call.args[3].get("AGY_CLI_DISABLE_AUTO_UPDATE"), "true")

    @unittest.skipUnless(os.name == "nt", "Windows job gate")
    async def test_windows_probe_captures_both_streams_and_bounds_runtime(self):
        from ai_bridge.quota import _run
        args = ["-I", "-S", "-c", "import sys; print('ok'); print('warning', file=sys.stderr)"]
        out, err, code, state = await _run(sys.executable, args, Path.cwd(), os.environ.copy(), 5)
        self.assertEqual((out.strip(), err.strip(), code, state), ("ok", "warning", 0, "completed"))
        args[-1] = "import time; time.sleep(30)"
        result = await _run(sys.executable, args, Path.cwd(), os.environ.copy(), .3)
        self.assertEqual(result[-1], "timed_out")

    async def test_transient_failures_recover_within_stage_budgets(self):
        ok = (envelope([{"name": "Weekly", "remaining_fraction": 0}]), "", 0, "completed")
        for failure in [("", "mkdir private already exists", 1, "completed"),
                        ("", "", -1, "timed_out"), ("", "", 0, "completed"), ('{"command":', "", 0, "completed")]:
            runner = AsyncMock(side_effect=[PermissionError("private"), ("1.5.28", "", 0, "completed"), failure, ok])
            with patch("ai_bridge.quota.agent_env", return_value={}), patch("ai_bridge.quota.validate_workspace"), \
                    patch("ai_bridge.quota._run", runner), patch("ai_bridge.quota.asyncio.sleep", AsyncMock()):
                rows = await google_quota(provider(executable=str(Path.cwd() / "agy.exe")))
            self.assertEqual(rows[0]["remaining"], 0)
            self.assertEqual([call.args[1] for call in runner.await_args_list],
                             [["--version"]] * 2 + [["usage", "--json"]] * 2)
            self.assertLessEqual(runner.await_args_list[1].args[-1], 5)
            self.assertLessEqual(runner.await_args_list[3].args[-1], 12)

    async def test_retry_limit_and_permanent_failures(self):
        rows, runner = await self.query("1.5.28", "", 1, "mkdir private already exists")
        self.assertEqual(runner.await_count, 3)
        self.assertIn("目錄", rows[0]["note"])
        self.assertNotIn("private", str(rows))
        self.assertIsNone(rows[0]["remaining"])
        for version, diagnostic in [("1.5.28", "not authenticated, timeout"), ("1.5.28", "invalid configuration"),
                                    ("1.5.3", "connection reset")]:
            rows, runner = await self.query(version, "", 1, diagnostic)
            self.assertEqual(runner.await_count, 2)
            self.assertIsNone(rows[0]["remaining"])

    async def test_cleanup_error_does_not_replace_cli_result(self):
        with patch("ai_bridge.quota.tempfile.TemporaryDirectory") as temp:
            temp.return_value.name = str(Path.cwd())
            temp.return_value.cleanup.side_effect = PermissionError("private path")
            rows, _ = await self.query("1.5.22", envelope([{"name": "Weekly", "remaining_fraction": 0.84}]))
            self.assertEqual(rows[0]["remaining"], 84)
            rows, _ = await self.query("1.5.22", "", code=1, stderr="not authenticated")
            self.assertTrue(rows[0]["signed_out"])
            self.assertEqual(temp.return_value.cleanup.call_count, 2)

    async def test_cli_os_error_is_redacted_and_identifies_stage(self):
        runner = AsyncMock(side_effect=[("1.5.22", "", 0, "completed"), OSError("private path")])
        with patch("ai_bridge.quota.agent_env", return_value={}), patch("ai_bridge.quota.validate_workspace"), \
                patch("ai_bridge.quota._run", runner):
            rows = await google_quota(provider(executable=str(Path.cwd() / "agy.exe")))
        self.assertIsNone(rows[0]["remaining"])
        self.assertIn("查詢額度失敗", rows[0]["note"])
        self.assertNotIn("private", str(rows))

    async def test_new_cli_uses_dedicated_quota_command_and_drops_identity(self):
        raw = envelope([{"name": "Weekly", "remaining_fraction": 0.67, "reset_time": "2026-12-13T01:02:03Z"},
                        {"name": "My private@example.com", "remaining_fraction": 0.99}])
        rows, runner = await self.query("1.5.22", raw)
        self.assertEqual(runner.await_args.args[1], ["usage", "--json"])
        self.assertEqual(rows[0], {"label": "Gemini Models · Weekly", "remaining": 67, "pool": "gemini", "window": "weekly",
                                   "reset": "2026-12-13T01:02:03Z", "note": ""})
        self.assertNotIn("private@example.com", str(rows))

    async def test_installed_release_supports_the_builtin_read_only_slash_command(self):
        rows, runner = await self.query("1.5.3", envelope([{"name": "5-hour", "remaining_fraction": 0.8, "disabled": True},
                                                         {"name": "Weekly", "remaining_fraction": 0}]))
        self.assertEqual(runner.await_args.args[1], ["-p", "/usage", "--output-format", "json"])
        self.assertIsNone(rows[0]["remaining"])
        self.assertEqual(rows[1]["remaining"], 0)

    async def test_older_versions_and_gemini_do_not_make_provider_requests(self):
        rows, runner = await self.query("1.1.10", "")
        self.assertEqual(runner.await_count, 1)
        self.assertIn("/usage", rows[0]["note"])
        self.assertIn("/stats model", (await google_quota(provider("gemini")))[0]["note"])

    async def test_login_failure_and_timeout_have_localized_fallbacks_without_diagnostics(self):
        rows, _ = await self.query("1.5.22", "", 1, "authentication required for private@example.com")
        self.assertIn("登入", rows[0]["note"])
        self.assertNotIn("@", str(rows))
        rows, _ = await self.query("1.5.22", "", code=-1, state="timed_out")
        self.assertIn("逾時", rows[0]["note"])
        self.assertIsNone(rows[0]["remaining"])
