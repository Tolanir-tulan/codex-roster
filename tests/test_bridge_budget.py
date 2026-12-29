"""Daily budget persistence and account isolation."""
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ai_bridge import budget, cli, routing

ACCOUNT = hashlib.sha256(b"private@example.com").hexdigest().upper()
OTHER = hashlib.sha256(b"another").hexdigest().upper()


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.patch = patch("ai_bridge.budget.config_root", return_value=self.root)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
        self.day = "2026-12-11"
        budget.wake(self.now)

    def observe(self, remaining=24, role="secondary", has_five_hour=False, reset=None):
        return budget.observe(ACCOUNT, role, has_five_hour, remaining,
                              reset or self.now + timedelta(days=2), self.now)

    def test_limit_cli_is_strict_read_only_on_query_and_safe_on_error(self):
        def call(raw):
            with patch.dict("os.environ", AI_BRIDGE_WORKER_TASK=""), \
                    patch.object(sys, "argv", ["bridge", "budget-limit"]), \
                    patch.object(sys, "stdin", buffer=io.BytesIO(raw)), \
                    patch.object(sys, "stdout", io.StringIO()) as output:
                self.assertEqual(cli.main(), 0)
                return json.loads(output.getvalue())

        on = {"Ok": True, "Enabled": True, "Error": ""}
        off = {**on, "Enabled": False}
        with patch.object(budget, "config_root", return_value=self.root / "new"):
            self.assertEqual(call(b"{}"), on)
            self.assertFalse((self.root / "new").exists())
        # Simulate a ledger created before the switch existed.
        db = sqlite3.connect(self.root / "budget.sqlite3")
        try:
            db.execute("DROP TABLE secondary_budget_limit")
        finally:
            db.close()
        before = (self.root / "budget.sqlite3").read_bytes()
        self.assertEqual(call(b"{}"), on)
        self.assertEqual((self.root / "budget.sqlite3").read_bytes(), before)
        self.assertEqual(call(b'{"Enabled":false}'), off)
        for raw in (b"", b"{", b"[]", b"null", b'{"Enabled":null}', b'{"Enabled":1}', b'{"Enabled":"true"}',
                    b'{"Enabled":false,"Enabled":true}', b'{"Enabled":true,"Other":1}', b'{"Other":true}',
                    b'{"Enabled":true}'.ljust(4096) + b"x"):
            with self.subTest(raw=raw[:32]):
                error = call(raw)
                self.assertIs(error["Ok"], False)
                self.assertTrue(error["Error"])
                self.assertEqual(call(b"{}"), off)
        broken = self.root / "private-path"
        broken.mkdir()
        with patch.object(budget, "config_root", return_value=broken):
            (broken / "budget.sqlite3").write_bytes(b"invalid SQLite database")
            for raw in (b"{}", b'{"Enabled":true}'):
                error = call(raw)
                self.assertIs(error["Ok"], False)
                self.assertNotIn("private-path", error["Error"])
        self.assertEqual(call(b"{}"), off)
        self.assertEqual(call(b'{"Enabled":true}'), on)
        self.assertEqual(call(b"{}"), on)

    def test_secondary_limit_preserves_daily_decisions_and_tracks_new_day_while_off(self):
        self.assertIs(self.observe()["LimitEnabled"], True)
        budget.set_limit_enabled(False)
        row = self.observe(10)
        self.assertIs(row["LimitEnabled"], False)
        self.assertFalse(row["Paused"] or row["Warn"] or row["Override"] or row["Acknowledged"])
        self.assertEqual((row["ApiRemaining"], row["Threshold"], row["DailyAvailable"]), (10, 24, 0))
        self.assertTrue(budget.state(ACCOUNT, "primary", self.now)["Warn"])
        budget.set_limit_enabled(True)
        row = budget.state(ACCOUNT, "secondary", self.now)
        self.assertTrue(row["Paused"] and row["Warn"])
        self.assertTrue(budget.allow_secondary(ACCOUNT, self.day, self.now))
        self.assertTrue(budget.acknowledge(ACCOUNT, self.day, self.now))
        budget.set_limit_enabled(False)
        budget.set_limit_enabled(True)
        row = budget.state(ACCOUNT, "secondary", self.now)
        self.assertTrue(row["Override"] and row["Acknowledged"])
        self.assertFalse(row["Paused"] or row["Warn"])

        budget.set_limit_enabled(False)
        early = (self.now + timedelta(days=1)).replace(hour=6)
        self.assertEqual(budget.wake(early), self.day)
        self.assertEqual(budget.wake(early, rested=True), "2026-12-12")
        self.assertIs(budget.limit_enabled(), False)
        row = budget.observe(ACCOUNT, "secondary", False, 12, early + timedelta(days=2), early)
        self.assertFalse(row["Paused"] or row["Warn"] or row["Override"] or row["Acknowledged"])
        budget.set_limit_enabled(True)
        row = budget.state(ACCOUNT, "secondary", early)
        self.assertTrue(row["Paused"] and row["Warn"])

    def test_line_resets_are_independent_and_expire_without_affecting_budget(self):
        original = self.observe()
        keys = [(account, "codex", "five_hour") for account in (ACCOUNT, OTHER)]
        keys += [(owner, pool, window) for owner in ("agent:a", "agent:b")
                 for pool in ("gemini", "claude_gpt") for window in ("five_hour", "weekly")]
        keys.append((ACCOUNT, "limit:other", "weekly"))
        for index, key in enumerate(keys, 1):
            self.assertTrue(budget.set_line_reset(*key, self.now + timedelta(hours=index), self.now))
        self.assertFalse(budget.set_line_reset(ACCOUNT, "codex", "weekly", self.now + timedelta(days=1), self.now))
        self.assertFalse(budget.set_line_reset(*keys[1], "bad", self.now))
        self.assertEqual(len(budget.manual_resets(self.now)), len(keys))
        self.assertTrue(budget.set_line_reset(*keys[2], None, self.now))
        rows = budget.manual_resets(self.now + timedelta(hours=1))
        self.assertEqual({(r["Owner"], r["Pool"], r["Window"]) for r in rows}, set(keys) - {keys[0], keys[2]})
        current = budget.state(ACCOUNT, "secondary", self.now)
        for field in ("ApiRemaining", "Threshold", "EffectiveReset", "Paused"):
            self.assertEqual(current[field], original[field])

    def test_unassigned_account_weekly_edit_is_the_same_plan_after_assignment(self):
        stamp = self.now + timedelta(days=3)
        budget.set_weekly_reset(OTHER, "unassigned", self.day, stamp, self.now)
        self.assertEqual(budget.manual_resets(self.now), [
            {"Owner": OTHER, "Pool": "codex", "Window": "weekly", "ResetAt": stamp.isoformat()}])
        row = budget.observe(OTHER, "secondary", False, 30, self.now + timedelta(days=1), self.now)
        self.assertEqual((row["Threshold"], row["ResetSource"], row["Paused"]), (36, "manual", True))
        budget.set_weekly_reset(OTHER, "secondary", self.day, None, self.now)
        self.assertEqual(budget.manual_resets(self.now), [])

    def test_pause_acknowledge_override_and_next_day(self):
        row = self.observe()
        self.assertEqual((row["Days"], row["Threshold"], row["Paused"], row["Warn"]), (2, 24, True, True))
        self.assertTrue(budget.acknowledge(ACCOUNT, self.day, self.now))
        self.assertFalse(self.observe(100)["Warn"])
        self.assertTrue(self.observe(None)["Paused"])
        self.assertEqual(self.observe(None)["Remaining"], 24)
        self.assertEqual(self.observe(100)["Threshold"], 24)
        self.assertFalse(budget.state(ACCOUNT, "primary", self.now)["Paused"])
        self.assertTrue(budget.allow_secondary(ACCOUNT, self.day, self.now))
        self.assertFalse(self.observe(0)["Paused"])
        self.assertTrue(budget.state(ACCOUNT, "secondary", self.now + timedelta(days=1))["Override"])
        budget.wake(self.now + timedelta(days=1))
        self.assertFalse(budget.state(ACCOUNT, "secondary", self.now + timedelta(days=1))["Override"])
        self.assertFalse(budget.allow_secondary(ACCOUNT, self.day, self.now + timedelta(days=1)))

    def test_ack_skips_executable_discovery_and_cannot_consume_a_replacement_warning(self):
        row = self.observe(12)
        request = {k: row[k] for k in ("Account", "Day", "Role", "WarningRevision")}
        ids = {"primary": OTHER, "codex-secondary": ACCOUNT}
        with patch.object(routing, "load_agents", return_value={}) as agents, \
                patch.object(routing.roles, "signed_in", return_value=ids), \
                patch.object(routing, "read_settings", return_value={}):
            self.assertFalse(routing.budget_action("budget-ack", {**request, "Role": "primary"})["Ok"])
            agents.assert_called_once_with(resolve_for=())
            # A drifting API reset does not replace the latched breach.
            self.assertEqual(self.observe(11, reset=self.now + timedelta(days=3))["WarningRevision"],
                             request["WarningRevision"])
            revised = budget.set_weekly_reset(ACCOUNT, "secondary", self.day, self.now + timedelta(days=4), self.now)
            self.assertNotEqual(revised["WarningRevision"], request["WarningRevision"])
            self.assertFalse(routing.budget_action("budget-ack", request)["Ok"])
            self.assertTrue(budget.state(ACCOUNT, "secondary", self.now)["Warn"])
            request["WarningRevision"] = revised["WarningRevision"]
            self.assertTrue(routing.budget_action("budget-ack", request)["Ok"])
            saved = self.observe(10)
            self.assertTrue(saved["Paused"] and saved["Acknowledged"])
            self.assertFalse(saved["Warn"] or saved["Override"])
            self.observe(has_five_hour=True)
            self.assertTrue(self.observe(10)["Warn"])
            self.assertFalse(routing.budget_action("budget-ack", request)["Ok"])

    def test_legacy_warning_upgrade_preserves_pause_and_accepts_old_clients(self):
        self.observe(12)
        db = sqlite3.connect(self.root / "budget.sqlite3")
        try:
            db.execute("ALTER TABLE wake_day_budget DROP COLUMN warning_revision")
        finally:
            db.close()
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda _: budget.state(ACCOUNT, "secondary", self.now), range(8)))
        self.assertTrue(all(r["Paused"] and r["Warn"] and r["WarningRevision"] == 0 for r in rows))
        self.assertTrue(budget.acknowledge(ACCOUNT, self.day, self.now))
        self.assertFalse(self.observe(12)["Warn"])

    def test_one_shot_deadline_reprices_latched_pause_and_tracks_latest_report(self):
        self.assertTrue(self.observe(20)["Paused"])
        edit = self.now + timedelta(hours=1)
        row = budget.set_weekly_reset(ACCOUNT, "secondary", self.day, edit.isoformat(), self.now)
        self.assertEqual((row["Days"], row["DailyAvailable"], row["Paused"]), (0, 20, False))
        latest = self.now + timedelta(days=4)
        row = self.observe(16, reset=latest)
        self.assertEqual((row["ResetSource"], row["EffectiveReset"]), ("manual", edit.isoformat()))
        self.assertEqual((row["ApiRemaining"], row["ReportedReset"]), (16, latest.isoformat()))
        self.assertIsNone(budget.state(OTHER, "secondary", self.now)["EffectiveReset"])
        self.assertEqual(budget.state(ACCOUNT, "primary", self.now)["ResetSource"], "manual")
        row = budget.state(ACCOUNT, "secondary", edit)
        self.assertEqual((row["EffectiveReset"], row["Paused"], row["DailyAvailable"]), (latest.isoformat(), True, 0))
        self.assertEqual(budget.state(ACCOUNT, "secondary", self.now)["ResetSource"], "system")

    def test_manual_without_system_reset_wake_and_clear(self):
        local = self.now.astimezone(timezone(timedelta(hours=8)))
        edit = local.replace(hour=7, minute=59) + timedelta(days=3)
        budget.set_weekly_reset(ACCOUNT, "secondary", self.day, edit.timestamp(), local)
        row = budget.observe(ACCOUNT, "secondary", False, 18, None, local)
        self.assertEqual((row["Days"], row["Threshold"], row["Paused"]), (2, 24, True))
        later = local + timedelta(days=1)
        budget.wake(later)
        row = budget.observe(ACCOUNT, "secondary", False, 18, None, later)
        self.assertEqual((row["Days"], row["DailyAvailable"], row["Paused"]), (1, 6, False))
        row = budget.set_weekly_reset(ACCOUNT, "secondary", row["Day"], None, later)
        self.assertEqual((row["ApiRemaining"], row["EffectiveReset"], row["DailyAvailable"]), (18, None, None))

    def test_invalid_edits_cannot_replace_estimate_or_exempt_five_hour_plan(self):
        future = self.now + timedelta(days=5)
        budget.set_weekly_reset(ACCOUNT, "secondary", self.day, future, self.now)
        for bad in ("", "2026-12-12T12:00", self.now, self.now + timedelta(days=8), True, float("inf")):
            self.assertIsNone(budget.set_weekly_reset(ACCOUNT, "secondary", self.day, bad, self.now))
        self.assertIsNone(budget.set_weekly_reset(ACCOUNT, "primary", "old", None, self.now))
        row = self.observe(0, has_five_hour=True)
        self.assertEqual((row["EffectiveReset"], row["ApiRemaining"], row["Paused"]), (future.isoformat(), 0, False))

    def test_wake_boundary_and_rest(self):
        taipei = timezone(timedelta(hours=8))
        start = datetime(2026, 12, 12, 6, 30, tzinfo=taipei)
        self.assertEqual(budget.wake(start), "2026-12-11")
        self.assertEqual(budget.active_day(start), "2026-12-11")
        self.assertEqual(budget.wake(start, rested=True), "2026-12-12")
        today_reset = start.replace(hour=20)
        self.assertEqual(budget.observe(ACCOUNT, "secondary", False, 12, today_reset, start)["Days"], 0)
        self.assertEqual(budget.observe(ACCOUNT, "secondary", False, 12, today_reset + timedelta(days=1), start)["Days"], 1)
        self.assertEqual(budget.wake(start - timedelta(days=2), rested=True), "2026-12-12")
        next_day = start + timedelta(days=1)
        self.assertEqual(budget.wake(next_day), "2026-12-12")
        self.assertEqual(budget.wake(next_day.replace(hour=8, minute=0)), "2026-12-13")

    def test_fresh_database_stays_previous_day_until_wake(self):
        fresh = self.now + timedelta(days=4)
        self.assertEqual(budget.active_day(fresh), self.day)
        with tempfile.TemporaryDirectory() as directory, patch("ai_bridge.budget.config_root", return_value=Path(directory)):
            self.assertEqual(budget.active_day(fresh), "2026-12-14")
            self.assertEqual(budget.state(ACCOUNT, "secondary", fresh)["Day"], "2026-12-14")
            self.assertEqual(budget.wake(fresh), "2026-12-15")

    def test_rollover_all_accounts_and_pending_wake_reserve(self):
        for account in (ACCOUNT, OTHER):
            self.assertTrue(budget.observe(account, "secondary", False, 12,
                            self.now + timedelta(days=1), self.now)["Paused"])
            self.assertTrue(budget.acknowledge(account, self.day, self.now))
            self.assertTrue(budget.allow_secondary(account, self.day, self.now))
        later = self.now + timedelta(days=5)
        row = budget.observe(OTHER, "secondary", False, 1, later + timedelta(hours=1), later)
        self.assertEqual(row["Day"], self.day)
        self.assertTrue(row["Override"] and row["Acknowledged"])
        self.assertEqual(budget.wake(later), "2026-12-16")
        for account in (ACCOUNT, OTHER):
            row = budget.state(account, "secondary", later)
            self.assertFalse(row["Paused"] or row["Override"] or row["Acknowledged"])
        reset = later + timedelta(hours=1)
        row = budget.observe(ACCOUNT, "secondary", False, 1, reset, later)
        self.assertEqual((row["Days"], row["Threshold"]), (0, 0))
        pending = later + timedelta(days=5)
        row = budget.observe(OTHER, "secondary", False, 12, pending + timedelta(hours=1), pending)
        self.assertEqual((row["Days"], row["Threshold"], row["Paused"]), (1, 12, True))

    def test_concurrent_wake_is_idempotent(self):
        later = self.now + timedelta(days=1)
        with ThreadPoolExecutor(max_workers=8) as pool:
            days = list(pool.map(lambda _: budget.wake(later), range(20)))
        self.assertEqual(set(days), {"2026-12-12"})

    def test_primary_does_not_prepause_secondary(self):
        self.assertTrue(self.observe(role="primary")["Warn"])
        self.assertFalse(budget.state(ACCOUNT, "secondary", self.now)["Paused"])
        self.assertFalse(budget.allow_secondary(ACCOUNT, self.day, self.now))
        self.assertTrue(self.observe(role="secondary")["Paused"])

    def test_invalid_observations_and_identity(self):
        budget.observe("private@example.com", "secondary", False, 0, self.now + timedelta(days=1), self.now)
        self.assertEqual(budget.active_day(self.now), self.day)
        for has_five_hour, remaining, reset in [(True, 0, self.now + timedelta(days=1)),
                                      (None, 0, self.now + timedelta(days=1)),
                                      (False, float("nan"), self.now + timedelta(days=1)),
                                      (False, 0, self.now), (False, 0, self.now + timedelta(days=8)),
                                      (False, 0, "2026-12-12T00:00:00")]:
            self.assertFalse(budget.observe(OTHER, "secondary", has_five_hour, remaining, reset, self.now)["Paused"])
        self.assertFalse(budget.allow_secondary(OTHER, self.day, self.now))

    def test_confirmed_five_hour_window_exempts_and_missing_sample_keeps_pause(self):
        self.assertTrue(self.observe(12)["Paused"])
        self.assertTrue(self.observe(12, has_five_hour=None)["Paused"])
        exempt = self.observe(12, has_five_hour=True)
        self.assertFalse(exempt["Paused"])
        self.assertFalse(exempt["Warn"])
        self.assertFalse(self.observe(12, has_five_hour=None)["Warn"])

    def test_concurrent_updates_and_no_raw_identity(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda i: self.observe(0 if i == 0 else 100), range(20)))
        self.assertTrue(budget.state(ACCOUNT, "secondary", self.now)["Paused"])
        data = (self.root / "budget.sqlite3").read_bytes()
        self.assertNotIn(b"private@example.com", data)
        self.assertIn(ACCOUNT.encode(), data)


if __name__ == "__main__":
    unittest.main()
