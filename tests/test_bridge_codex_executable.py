"""Offline Windows package and CLI copies. Never execute a fixture."""
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from ai_bridge import catalog, codex_quota, profile_manager as profiles, providers, task_manager


@unittest.skipUnless(os.name == "nt", "Windows packaged Codex")
class CodexExecutableTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        program, local = self.root / "Program Files", self.root / "Local"
        self.enterContext(patch.dict(os.environ, ProgramFiles=str(program), LOCALAPPDATA=str(local)))
        self.enterContext(patch.object(profiles, "config_root", return_value=self.root))
        self.enterContext(patch.object(profiles, "REPO", self.root / "repo"))
        self.enterContext(patch.object(Path, "home", return_value=self.root / "user"))
        self.enterContext(patch.object(profiles, "native_tool", return_value=None))
        self.enterContext(patch.object(providers.codex, "validate_customizations"))
        self.package = program / "WindowsApps/OpenAI.Codex_2_x64__test/app/resources/codex.exe"
        self.copy = local / "OpenAI/Codex/bin/abcdef0123456789/codex.exe"
        for path in self.package, self.copy:
            path.parent.mkdir(parents=True)
            path.write_bytes(b"build 2")
        self.config = self.root / "agents.toml"
        self.config.write_text('[[agents]]\nid="codex-secondary"\nprovider="codex"\n')
        self.agent = profiles.load_agents()["codex-secondary"]

    async def test_old_mcp_identity_runs_inspected_copy_and_still_rejects_changes(self):
        legacy = ("codex", str(self.agent.profile_directory), str(self.package), None, {})
        req = dict(identity=hashlib.sha256(repr(legacy).encode()).hexdigest(), agent_id=self.agent.id,
                   working_directory=str(self.root), execution_mode="read_only", session_id=None,
                   prompt="test", timeout=10, context_files=[], routed_model="gpt-test",
                   requested_model="gpt-test", requested_reasoning_effort="high")
        store = Mock()
        store.row.return_value = {"cancel": False}
        output = '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n{"type":"turn.completed"}'
        probes = [(0, "codex-cli 0.180.0"), (0, "--json --config --ignore-user-config --ignore-rules "
                                             "--sandbox --skip-git-repo-check"), (0, ""), (0, "Logged in using ChatGPT")]
        with patch.object(providers, "_probe", side_effect=probes) as probe, \
                patch.object(task_manager, "worktree_root"), patch("ai_bridge.routing.check_worker_budget"), \
                patch.object(task_manager.workspace, "prepare", return_value={"cwd": self.root}), \
                patch.object(task_manager, "run_process", return_value=(output, "", 0, "completed")) as run:
            await task_manager.execute(store, self.root, "job", req)
            self.assertEqual(store.finish.call_args.args[1:], ("completed", dict(
                exit_code=0, final_response="ok", error=None, session_id=None)))
            self.assertEqual([call.args[0][0] for call in probe.await_args_list], [str(self.copy)] * 4)
            argv, _, env = run.call_args.args[:3]
            self.assertEqual(argv[:2], [str(self.copy), "exec"])
            self.assertEqual(argv[argv.index("--model") + 1], "gpt-test")
            self.assertIn('model_reasoning_effort="high"', argv)
            self.assertEqual(env["CODEX_HOME"], str(self.agent.profile_directory))
            original = self.config.read_text()
            for change in ('model="changed"', f"executable='{self.copy}'", "provider_options={changed=true}"):
                self.config.write_text(original + change)
                await task_manager.execute(store, self.root, "changed", req)
                self.assertIn("Agent configuration changed", store.finish.call_args.args[2]["error"]["message"])
            run.assert_awaited_once()

    def test_same_contents_falls_back_when_mapping_fails(self):
        with patch("mmap.mmap", side_effect=OSError) as mapping:
            self.assertTrue(profiles._same_contents(self.package, self.copy))
            mapping.assert_called_once()
            self.copy.write_bytes(b"build 1")
            self.assertFalse(profiles._same_contents(self.package, self.copy))

    def test_same_contents_rejects_mismatch_prefix_and_empty_files(self):
        for data in (b"build 1", b"build", b"build 20"):
            with self.subTest(data=data):
                self.copy.write_bytes(data)
                self.assertFalse(profiles._same_contents(self.package, self.copy))
        self.package.write_bytes(b"")
        self.copy.write_bytes(b"")
        self.assertFalse(profiles._same_contents(self.package, self.copy))

    def test_revalidate_even_with_same_size_and_timestamp_and_fall_back(self):
        self.assertEqual(self.agent.launch_executable, str(self.copy))
        with patch.object(profiles, "_same_contents", side_effect=PermissionError):
            self.assertEqual(self.agent.launch_executable, str(self.package))
        stamp = self.copy.stat().st_mtime_ns
        self.copy.write_bytes(b"build 1")
        os.utime(self.copy, ns=(stamp, stamp))
        self.assertEqual(self.agent.launch_executable, str(self.package))
        other = self.copy.parent.parent / "1234567890abcdef/codex.exe"
        other.parent.mkdir()
        other.write_bytes(self.package.read_bytes())
        self.assertEqual(self.agent.launch_executable, str(other))
        other.unlink()
        self.assertEqual(self.agent.launch_executable, str(self.package))

    def test_explicit_or_unrelated_executables_are_never_redirected(self):
        self.config.write_text(self.config.read_text() + f"executable='{self.package}'")
        self.assertEqual(profiles.load_agents()[self.agent.id].launch_executable, str(self.package))
        self.assertEqual(replace(self.agent, provider="claude").launch_executable, str(self.package))
        with patch.object(profiles, "os") as platform:
            platform.name = "posix"
            self.assertEqual(self.agent.launch_executable, str(self.package))
        unrelated = self.root / "WindowsApps/OpenAI.Codex_test/app/resources/codex.exe"
        unrelated.parent.mkdir(parents=True)
        unrelated.write_bytes(self.package.read_bytes())
        self.assertEqual(replace(self.agent, executable=str(unrelated)).launch_executable, str(unrelated))

    def test_removed_cached_package_is_rediscovered(self):
        updated = self.package.parents[3] / "OpenAI.Codex_3_x64__test/app/resources/codex.exe"
        updated.parent.mkdir(parents=True)
        updated.write_bytes(b"build 3")
        self.package.unlink()
        agent = profiles.load_agents()[self.agent.id]
        self.assertEqual(agent.executable, str(updated))
        self.assertEqual(agent.launch_executable, str(updated))

    async def test_version_failure_does_not_echo_output_or_os_message(self):
        with patch("asyncio.create_subprocess_exec", side_effect=OSError(5, "secret")):
            info = await providers.inspect_agent(self.agent)
        self.assertIn("launch failed (OS error 5)", info["reason"])
        self.assertNotIn("secret", str(info))
        for result, detail in [((17, "secret"), "exit 17"), ((0, "secret"), "unrecognized output"),
                               ((0, "\n"), "empty output"), (("timed out", ""), "timed out")]:
            with patch.object(providers, "_probe", return_value=result):
                info = await providers.inspect_agent(self.agent)
            self.assertFalse(info["available"])
            self.assertIn("local copy, --version, " + detail, info["reason"])
            self.assertNotIn("secret", str(info))
            self.assertNotIn(str(self.root), info["reason"])
        self.copy.unlink()
        with patch.object(providers, "_probe", return_value=(17, "secret")):
            info = await providers.inspect_agent(self.agent)
        self.assertIn("WindowsApps, --version, exit 17", info["reason"])

    async def test_feature_catalog_models_and_login_use_same_copy(self):
        with patch.object(catalog, "run_process", return_value=("", "", 0, "completed")) as features:
            await catalog._codex_image(self.agent)
        self.assertEqual(features.call_args.args[0], [str(self.copy), "features", "list"])
        with patch.object(codex_quota, "config_root", return_value=self.root), \
                patch("asyncio.create_subprocess_exec", side_effect=OSError) as launch:
            await codex_quota.codex_quota(self.agent)
        self.assertEqual(launch.call_args.args[:2], (str(self.copy), "app-server"))
        with patch("subprocess.run") as login:
            profiles.authenticate(self.agent)
        self.assertEqual(login.call_args.args[0], [str(self.copy), "login"])
        self.assertEqual(login.call_args.kwargs["env"]["CODEX_HOME"], str(self.agent.profile_directory))
