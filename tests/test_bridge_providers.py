"""Offline provider command and result contract checks."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_bridge.profile_manager import Agent
from ai_bridge.providers import build_command, codex, command_env, inspect_agent, parse_result, validate_workspace


SESSION = "019c7714-3b77-74d1-9866-e1f484aae2ab"
PROMPT = "--dangerously-skip-permissions\n$(literal) 北京"


def agent(provider, profile=None):
    return Agent("worker", "Worker", provider, executable=f"{provider}.exe", profile_directory=profile)


def jsonl(*events):
    return "\n".join(json.dumps(event) for event in events)


class ProviderTests(unittest.TestCase):
    def test_codex_selection_and_automatic_override_agent_default(self):
        profile = Agent("codex-secondary", "Secondary", "codex", "codex.exe", model="legacy")
        for session in (None, SESSION):
            command, _ = build_command(profile, "read_only", session, PROMPT, routed_model="gpt-6.3-astra",
                                       reasoning_effort="ultra")
            self.assertEqual(command[command.index("--model") + 1], "gpt-6.3-astra")
            self.assertEqual(command[command.index('model_reasoning_effort="ultra"') - 1], "-c")
            self.assertEqual(command[command.index("--sandbox") + 1], "read-only")
            automatic, _ = build_command(profile, "read_only", session, PROMPT, routed_model="automatic")
            self.assertNotIn("--model", automatic)
            self.assertFalse(any("model_reasoning_effort" in arg for arg in automatic))
        with self.assertRaises(ValueError):
            build_command(profile, "read_only", None, PROMPT, reasoning_effort='x"')

    def test_turn_metadata_only_from_current_bridge_session(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        path = root / "sessions" / "2026" / "12" / "15" / ("rollout-sample-" + SESSION + ".jsonl")
        path.parent.mkdir(parents=True)
        def append(kind="turn_context", **data):
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(dict(timestamp="2026-12-15T01:30:00Z", type=kind, payload=data)) + "\n")
        append(model="old", effort="low")
        offset = codex.resume_offset(root, SESSION)
        append("response_item", model="fake", effort="ultra")
        self.assertEqual(codex.turn_metadata(root, SESSION, offset, 0), {})
        append(model="gpt-6.3-astra", effort="ultra")
        self.assertEqual(codex.turn_metadata(root, SESSION, offset, 0),
                         dict(actual_model="gpt-6.3-astra", actual_reasoning_effort="ultra", actual_source="turn_context"))
        self.assertEqual(codex.turn_metadata(root, SESSION, offset, 2000000000), {})
        self.assertEqual(codex.turn_metadata(root, SESSION, 0, 0), {})
        offset = codex.resume_offset(root, SESSION)
        append(model=None)
        self.assertEqual(codex.turn_metadata(root, SESSION, offset, 0), {})
        self.assertEqual(codex.turn_metadata(root, "../" + SESSION, offset, 0), {})

    def test_turn_context_with_cli_0178_ordinal(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        log = home / "sessions" / "2026" / "12" / "15" / ("rollout-test-" + SESSION + ".jsonl")
        log.parent.mkdir(parents=True)
        context = dict(timestamp="2026-12-15T01:30:00Z", ordinal=5, type="turn_context",
                       payload=dict(turn_id="this-turn", model="gpt-6.3-astra", effort="ultra"))
        noise = dict(timestamp=context["timestamp"], ordinal=4, type="response_item",
                     payload=dict(type="turn_context", model="fake"))
        log.write_text("\n".join(json.dumps(row, separators=(",", ":")) for row in (noise, context)))
        self.assertEqual(codex.turn_metadata(home, SESSION, 0, 0),
                         dict(actual_model="gpt-6.3-astra", actual_reasoning_effort="ultra", actual_source="turn_context"))

    def test_codex_resume_keeps_restrictions_and_pipes_prompt(self):
        command, stdin = build_command(agent("codex"), "workspace_write", SESSION, PROMPT)
        self.assertEqual(command[-3:], ["resume", SESSION, "-"])
        self.assertEqual(stdin.decode(), PROMPT)
        self.assertIn('sandbox_mode="workspace-write"', command)
        for guard in ("--ignore-user-config", "--ignore-rules", 'approval_policy="never"',
                      "mcp_servers={}", "features.hooks=false", "sandbox_workspace_write.network_access=false"):
            self.assertIn(guard, command)

    def test_google_providers_reject_writes_and_option_like_session_ids(self):
        for provider in ("antigravity", "gemini"):
            with self.subTest(provider=provider):
                with self.assertRaises(ValueError):
                    build_command(agent(provider), "workspace_write", None, PROMPT)
                with self.assertRaises(ValueError):
                    build_command(agent(provider), "read_only", "--last", PROMPT)

    def test_antigravity_explicit_denies_and_structures_input(self):
        command, stdin = build_command(agent("antigravity"), "read_only", SESSION, PROMPT)
        settings = json.loads(command[command.index("--settings") + 1])
        self.assertIn("mcp(*)", settings["permissions"]["deny"])
        self.assertIn("write_file(*)", settings["permissions"]["deny"])
        self.assertIn("command(*)", settings["permissions"]["deny"])
        self.assertEqual(json.loads(stdin)["message"]["content"], PROMPT)
        self.assertEqual(command[-2:], ["--conversation", SESSION])

    def test_antigravity_accepts_empty_mcp_and_rejects_hooks_and_active_mcp(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            profile, workspace = root / "profile", root / "workspace"
            config = profile / ".gemini" / "config"
            config.mkdir(parents=True)
            (workspace / ".agents").mkdir(parents=True)
            mcp = config / "mcp_config.json"
            mcp.write_text('{"mcpServers":{}}', encoding="utf-8")
            validate_workspace(agent("antigravity", profile), workspace)
            hooks = workspace / ".agents" / "hooks.json"
            hooks.write_text('{"SessionStart":[{}]}', encoding="utf-8")
            with self.assertRaises(ValueError):
                validate_workspace(agent("antigravity", profile), workspace)
            hooks.unlink()
            mcp.write_text('{"mcpServers":{"unsafe":{"command":"external"}}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                validate_workspace(agent("antigravity", profile), workspace)

    def test_gemini_restricts_settings_to_google_oauth_and_read_tools(self):
        command, stdin = build_command(agent("gemini"), "read_only", SESSION, PROMPT)
        self.assertIn("--allowed-mcp-server-names", command)
        self.assertEqual(command[-2:], ["--resume", SESSION])
        self.assertEqual(stdin.decode(), PROMPT)
        env = command_env(agent("gemini"), "read_only", {"gemini_api_key": "example", "PATH": "example"})
        self.assertNotIn("gemini_api_key", env)
        settings = json.loads(Path(env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"]).read_text(encoding="utf-8"))
        self.assertEqual(settings["security"]["auth"]["enforcedType"], "oauth-personal")
        self.assertEqual(set(settings["tools"]["core"]), {"read_file", "list_directory", "glob", "search_file_content"})
        self.assertFalse(settings["hooksConfig"]["enabled"])

    def test_project_configuration_that_can_launch_tools_is_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            profile, workspace = root / "profile", root / "workspace"
            (workspace / ".codex").mkdir(parents=True)
            (workspace / ".codex" / "config.toml").touch()
            with self.assertRaisesRegex(ValueError, "config.toml"):
                validate_workspace(agent("codex", profile), workspace)
            (workspace / ".env").touch()
            with self.assertRaisesRegex(ValueError, r"\.env"):
                validate_workspace(agent("gemini", profile), workspace)

    def test_output_keeps_only_completed_assistant_text_and_safe_session_ids(self):
        outputs = {
            "codex": jsonl({"type": "thread.started", "thread_id": SESSION},
                           {"type": "item.completed", "item": {"type": "reasoning", "text": "internal"}},
                           {"type": "item.completed", "item": {"type": "agent_message", "text": "hello"}},
                           {"type": "turn.completed"}),
            "antigravity": jsonl({"event": "result", "result": {"status": "SUCCESS", "response": "hello",
                                                                "conversation_id": SESSION}}),
            "gemini": jsonl({"type": "init", "session_id": SESSION},
                            {"type": "message", "role": "user", "content": "ignore"},
                            {"type": "message", "role": "assistant", "content": "hel", "delta": True},
                            {"type": "message", "role": "assistant", "content": "lo", "delta": True},
                            {"type": "result", "status": "success"}),
        }
        for provider, output in outputs.items():
            with self.subTest(provider=provider):
                result = parse_result(provider, output, "", 0)
                self.assertEqual(result, {"final_response": "hello", "session_id": SESSION, "error": None})
                self.assertIsNone(parse_result(provider, output.replace(SESSION, "--last"), "", 0)["session_id"])

    def test_error_category_uses_provider_diagnostics_without_echoing_secrets(self):
        cases = [("codex", "429 usage_limit_reached", "rate_limited"),
                 ("antigravity", "authentication required", "authentication_required"),
                 ("gemini", "Unhandled failure", "provider_error")]
        for provider, diagnostic, category in cases:
            error = parse_result(provider, "", "fake-token " + diagnostic, 1)["error"]
            self.assertEqual(error["kind"], category)
            self.assertNotIn("fake-token", error["message"])


class ProviderDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_probe_requires_provider_help_and_chatgpt_login(self):
        async def probe(command, _env, _cwd):
            if command[-1] == "--version":
                return 0, "codex-cli 0.174.0"
            if command[-1] == "status":
                return 0, "Logged in using ChatGPT"
            return 0, "--json --ignore-user-config --ignore-rules --config --sandbox --skip-git-repo-check"

        with patch("ai_bridge.profile_manager.agent_env", return_value={}), patch("ai_bridge.providers._probe", probe):
            result = await inspect_agent(agent("codex"))
        self.assertTrue(result["available"])
        self.assertEqual(result["authentication"], "authenticated")
        self.assertEqual(result["modes"], ["read_only", "workspace_write"])
        self.assertTrue(result["resume"])

    async def test_unsupported_flags_do_not_advertise_any_mode(self):
        async def probe(command, _env, _cwd):
            return (0, "1.5.3") if command[-1] == "--version" else (0, "--mode --sandbox")
        with patch("ai_bridge.profile_manager.agent_env", return_value={}), patch("ai_bridge.providers._probe", probe):
            result = await inspect_agent(agent("antigravity"))
        self.assertTrue(result["available"])
        self.assertEqual(result["modes"], [])
        self.assertFalse(result["resume"])
