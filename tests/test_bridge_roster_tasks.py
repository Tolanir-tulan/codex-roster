import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from ai_bridge import cli
from ai_bridge.task_manager import Manager


class RosterTasksTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "agents.toml").write_text("".join(
            f'[[agents]]\nid="team-{provider}"\nprovider="{provider}"\n'
            for provider in ("codex", "claude", "gemini", "antigravity")), encoding="utf-8")
        self.enterContext(patch("ai_bridge.task_manager.config_root", return_value=self.root))
        self.enterContext(patch.dict("os.environ", AI_BRIDGE_WORKER_TASK=""))
        self.store = Manager().store
        self.enterContext(patch("ai_bridge.cli.ensure_worker", side_effect=AssertionError))
        self.enterContext(patch("ai_bridge.task_manager.ensure_worker", side_effect=AssertionError))
        self.enterContext(patch("ai_bridge.profile_manager.find_executable", side_effect=AssertionError))

    def add(self, provider="codex", name="測試 Bearer private-token"):
        return self.store.add(dict(agent_id="team-" + provider, task_name=name,
                                   working_directory="private-path", prompt="private-prompt",
                                   requested_model="gpt-6", requested_reasoning_effort="high"))

    def read(self, *args):
        with patch.object(sys, "argv", ["bridge", "roster-tasks", *args]), \
                patch.object(sys, "stdout", buffer=io.BytesIO()) as output:
            self.assertEqual(cli.main(), 0)
            data = output.buffer.getvalue().decode()
        self.assertNotIn("private", data)
        return {item["task_id"]: item for item in json.loads(data)}

    def test_all_providers_include_active_and_finished_without_provider_text(self):
        running = self.add()
        self.store.claim(running)
        self.store.progress(running, "Using a tool (1234 characters received)")
        failed = self.add("claude")
        self.store.claim(failed)
        self.store.finish(failed, "failed", dict(error={"kind": "rate_limited", "message": "private-diagnostic"},
                                                 final_response="private-result", actual_source="private-source"))
        self.add("gemini", "token=private-value")
        self.add("antigravity")
        old = self.add("removed")
        self.store.claim(old)
        self.store.progress(old, "private-output (42 characters received)")
        tasks = self.read()
        self.assertEqual({item["provider"] for item in tasks.values()},
                         {"Codex", "Claude Code", "Gemini CLI", "Antigravity", None})
        self.assertEqual(tasks[old]["progress"], "")
        self.assertIn("1,234", tasks[running]["progress"])
        self.assertIn("額度", tasks[failed]["error_summary"])
        self.assertIsNotNone(tasks[failed]["ended_at"])
        self.assertEqual(tasks[failed]["requested_model"], "gpt-6")
        self.assertNotIn("actual_model", tasks[failed])

    def test_cancel_one_task_without_recovery_or_rewriting_finished_tasks(self):
        running, queued = self.add(), self.add("gemini")
        self.store.claim(running)
        tasks = self.read("--cancel", running)
        self.assertEqual(tasks[running]["status"], "running")
        self.assertTrue(tasks[running]["cancel_requested"])
        self.assertFalse(tasks[queued]["cancel_requested"])
        tasks = self.read("--cancel", queued)
        self.assertEqual(tasks[queued]["status"], "cancelled")
        self.store.finish(running, "completed", {"actual_model": "observed", "actual_source": "turn_context"})
        final = self.read("--cancel", running)[running]
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["actual_model"], "observed")

    def test_active_tasks_precede_the_history_limit(self):
        oldest = self.add()
        for _ in range(100):
            ident = self.add()
            self.store.cancel(ident)
        tasks = self.read()
        self.assertEqual(len(tasks), 100)
        self.assertEqual(next(iter(tasks)), oldest)

    def test_unknown_progress_and_errors_do_not_echo_diagnostics(self):
        ident = self.add()
        self.store.claim(ident)
        self.store.finish(ident, "failed", {"error": {"kind": "private-code", "message": "private-message"}})
        self.assertIn("失敗", self.read()[ident]["error_summary"])

    def test_unresolved_codex_shows_a_safe_reason(self):
        ident = self.add("codex")
        self.store.claim(ident)
        self.store.finish(ident, "failed", dict(error={"kind": "configuration", "field": "codex_executable",
                                                       "message": "private-path"}))
        self.assertIn("codex.exe", self.read()[ident]["error_summary"])
