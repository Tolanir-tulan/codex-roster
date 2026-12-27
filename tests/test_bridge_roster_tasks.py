import asyncio
from contextlib import nullcontext
import io
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import DEFAULT, Mock, patch
from uuid import uuid4

from ai_bridge import cli, roster_tasks
from ai_bridge.task_manager import Manager


class RosterTasksTests(unittest.TestCase):
    def setUp(self):
        # Inherit the sandbox's directory permissions, like the worker fixtures.
        self.root = Path(tempfile.gettempdir()) / ("roster-tasks-" + uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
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
        with self.store.db() as db:
            db.executemany(
                "INSERT INTO tasks(id,agent,project,status,created,progress,request) "
                "VALUES(?,'team-codex','private-path',?,?,'',?)",
                ((f"{i:032x}", state, i, '{"task_name":"old"}')
                 for i, state in enumerate(["queued", "running", "queued", "running"] +
                                           ["completed", "failed"] * 2000 + ["legacy"])))
        tasks = self.read()
        expected = [3, 1, 2, 0, *range(4004, 3908, -1)]
        self.assertEqual(list(tasks), [f"{i:032x}" for i in expected])
        self.assertEqual(tasks[f"{4004:032x}"]["status"], "unknown")
        with self.store.db() as db:
            db.execute("UPDATE tasks SET status='running' WHERE created < 120")
        self.assertEqual([r["task_id"] for r in self.store.roster_history()],
                         [f"{i:032x}" for i in range(119, 19, -1)])

    def test_store_projects_metadata_only_and_preserves_the_cli_contract(self):
        ident = self.store.add(dict(agent_id="team-codex", working_directory="private-path",
                                    task_name="  測試\n工作  ", prompt="private-prompt" * 8000,
                                    requested_model="selected", requested_reasoning_effort="high",
                                    actual_model="private-request"))
        result = dict(actual_model="observed", actual_reasoning_effort="low", actual_source="turn_context",
                      requested_model="private-result", final_response="private-output" * 20000,
                      error=dict(kind="configuration", field="working_directory", message="private-message"))
        with self.store.db() as db:
            db.execute("UPDATE tasks SET status='failed', created=10, started=12, ended=15.4567, "
                       "progress='failed', workspace='private-workspace', session='private-session', result=?",
                       (json.dumps(result),))
            reads = set()

            def record(action, table, column, schema, source):
                if action == sqlite3.SQLITE_READ and table == "tasks":
                    reads.add(column)
                return sqlite3.SQLITE_OK

            db.set_authorizer(record)
            with patch.object(self.store, "db", return_value=nullcontext(db)):
                item, = self.store.roster_history()
        self.assertFalse(reads.intersection({"project", "workspace", "session"}))
        self.assertNotIn("private", str(item))
        shared = dict(task_id=ident, agent_id="team-codex", status="failed", created_at=10, started_at=12,
                      ended_at=15.4567, elapsed_seconds=3.457, cancel_requested=False,
                      requested_model="selected", requested_reasoning_effort="high",
                      actual_model="observed", actual_reasoning_effort="low", actual_source="turn_context")
        self.assertEqual(item, dict(shared, task_name="  測試\n工作  ", progress="failed",
                                    error_kind="configuration", error_field="working_directory"))
        self.assertEqual(self.read()[ident], dict(shared, task_name="測試 工作", provider="Codex", progress="",
                                                  error_summary="無法存取工作目錄，請確認路徑與讀取權限。"))
        # Non-Roster callers still get their existing summary and diagnostic fields.
        summary, = self.store.listing()
        self.assertEqual(summary["error"], result["error"])
        self.assertIsNone(summary["project"])

    def test_sqlite_projects_only_the_selected_page_before_python_decodes_json(self):
        with self.store.db() as db:
            try:
                db.execute("SELECT json_extract('{}', '$.key')")
            except sqlite3.OperationalError:
                self.skipTest("SQLite JSON support unavailable")
            db.executemany("INSERT INTO tasks(id,agent,project,status,created,progress,request,result) "
                           "VALUES(?,'team-codex','private-path','completed',?,'',?,?)",
                           ((f"{i:032x}", i, '{"task_name":"old","prompt":"private-prompt"}',
                             '{"final_response":"private-result"}') for i in range(500)))
            # An off-page broken record must not even trigger the guarded retry.
            db.execute("UPDATE tasks SET result='broken' WHERE created=0")
            queries = []
            db.set_trace_callback(queries.append)
            with patch.object(self.store, "db", return_value=nullcontext(db)), \
                    patch("ai_bridge.storage.json.loads", wraps=json.loads) as decode:
                self.assertEqual(len(self.store.roster_history()), 100)
            self.assertEqual(len(queries), 1)
            self.assertNotIn("private", str(decode.call_args_list))

    def test_corrupt_and_legacy_documents_are_isolated_with_or_without_sqlite_json(self):
        fixtures = [
            ('{"task_name":"legacy","routed_model":"private-model"}', '{"model":"private-model"}'),
            ('{"task_name":"kept","requested_model":"chosen"}', '{"error":'),
            ('broken', '{"actual_model":"seen","error":{"kind":"rate_limited"}}'),
            ('{"task_name":{},"requested_model":true}', '{"actual_model":[],"error":{"kind":{}}}'),
            ('null', '[]'),
        ]
        with self.store.db() as db:
            db.executemany("INSERT INTO tasks(id,agent,project,status,created,ended,progress,request,result) "
                           "VALUES(?,'team-codex','private-path','failed',1,2,'',?,?)",
                           ((f"{i:032x}", req, res) for i, (req, res) in enumerate(fixtures)))
        expected = self.store.roster_history()
        with self.store.db() as db:
            legacy = Mock(wraps=db)
            legacy.execute.side_effect = [sqlite3.OperationalError("no such function: json_extract"), DEFAULT]
            with patch.object(self.store, "db", return_value=nullcontext(legacy)):
                self.assertEqual(self.store.roster_history(), expected)
        old, bad_result, bad_request, wrong_types, empty = self.read().values()
        self.assertEqual(old["task_name"], "legacy")
        for item in (old, wrong_types, empty):
            self.assertNotIn("requested_model", item)
            self.assertNotIn("actual_model", item)
        self.assertEqual(bad_result["requested_model"], "chosen")
        self.assertNotIn("actual_model", bad_result)
        self.assertEqual(bad_request["actual_model"], "seen")
        self.assertIn("額度", bad_request["error_summary"])
        self.assertEqual(wrong_types["task_name"], "")

    def test_cancel_does_not_load_damaged_payload_or_touch_another_task(self):
        target, other = self.add(), self.add()
        with self.store.db() as db:
            db.execute("UPDATE tasks SET request='broken' WHERE id=?", (target,))
        before = dict(self.store.row(other))
        for invalid in ("bad-id", "0" * 32):
            with self.assertRaises(ValueError):
                asyncio.run(roster_tasks.snapshot(Manager(), invalid))
        self.assertEqual(self.store.row(target)["status"], "queued")
        self.assertEqual(self.read("--cancel", target)[target]["status"], "cancelled")
        self.assertEqual(dict(self.store.row(other)), before)
        self.assertEqual(self.store.cancel(other)["project"], "private-path")

    def test_damaged_display_fields_do_not_break_utf8_output_for_other_tasks(self):
        good = self.add(name="正常")
        damaged = self.add(name="broken\ud800")
        invalid = self.add()
        with self.store.db() as db:
            db.execute("UPDATE tasks SET progress=? WHERE id=?", (b"\xff", damaged))
            db.execute("UPDATE tasks SET created='invalid' WHERE id=?", (invalid,))
        tasks = self.read()
        self.assertEqual(tasks[good]["task_name"], "正常")
        self.assertEqual(tasks[damaged]["task_name"], "broken?")
        self.assertEqual(tasks[damaged]["progress"], "")
        self.assertNotIn(invalid, tasks)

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
