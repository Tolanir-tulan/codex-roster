"""Offline Windows package and CLI copies. Never execute a fixture."""
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from ai_bridge import catalog, codex_quota, profile_manager as profiles, providers, task_manager


PUBLISHER = b'CN="OpenAI OpCo, LLC", O="OpenAI OpCo, LLC", L=San Francisco, S=California, C=US\r\n'


@unittest.skipUnless(os.name == "nt", "Windows packaged Codex")
class CodexExecutableTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        program, local = self.root / "Program Files", self.root / "Local"
        self.enterContext(patch.dict(os.environ, ProgramFiles=str(program), LOCALAPPDATA=str(local), PATH=""))
        self.enterContext(patch.object(profiles, "config_root", return_value=self.root))
        self.enterContext(patch.object(profiles, "REPO", self.root / "repo"))
        self.enterContext(patch.object(Path, "home", return_value=self.root / "user"))
        self.enterContext(patch.object(profiles, "time")).monotonic.return_value = 1
        self.signature = subprocess.CompletedProcess([], 0, stdout=PUBLISHER)
        self.run = self.enterContext(patch.object(subprocess, "run", side_effect=self.windows_probe))
        self.enterContext(patch.object(providers.codex, "validate_customizations"))
        self.package = program / "WindowsApps/OpenAI.Codex_2_x64__test/app/resources/codex.exe"
        self.copy = local / "OpenAI/Codex/bin/abcdef0123456789/codex.exe"
        self.package.parent.mkdir(parents=True)
        self.package.write_bytes(b"build 2")
        self.config = self.root / "agents.toml"
        self.config.write_text('[[agents]]\nid="codex-secondary"\nprovider="codex"\n')
        # Keep a package-bound agent and its cached discovery from before the managed install.
        self.agent = profiles.load_agents()["codex-secondary"]
        self.copy.parent.mkdir(parents=True)
        self.copy.write_bytes(b"build 2")

    def windows_probe(self, args, **kwargs):
        self.assertEqual(kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        if "Get-Process Codex" in args[-1]:
            return subprocess.CompletedProcess(args, 0, stdout="")
        self.assertIn("Get-AuthenticodeSignature -LiteralPath $env:BRIDGE_CODEX_EXE", args[-1])
        self.assertIn("$s.Status -ne 'Valid'", args[-1])
        self.assertNotIn(kwargs["env"]["BRIDGE_CODEX_EXE"], args[-1])
        return self.signature

    def newer_build(self):
        newer = self.copy.parents[1] / "0123456789abcdef/codex.exe"
        newer.parent.mkdir()
        newer.write_bytes(b"build 3")
        stamp = self.copy.stat().st_mtime_ns + 10**9
        os.utime(newer, ns=(stamp, stamp))
        return newer

    def request(self, agent):
        digest = task_manager.identity(agent)
        return dict(identity=digest, agent_id=agent.id, save_diagnostics=False,
                    execution_identity=task_manager._execution_identity(agent, digest, False),
                    execution_mode="read_only", session_id=None, working_directory=str(self.root),
                    context_files=[], prompt="test", timeout=10)

    async def assert_worker_inspects(self, req, expected):
        store = Mock()
        store.row.return_value = {"cancel": True}
        info = dict(available=True, modes=["read_only"], authentication="authenticated")
        with patch.object(providers, "inspect_agent", return_value=info) as inspect:
            await task_manager.execute(store, self.root, "job", req)
        inspect.assert_awaited_once_with(expected)
        store.finish.assert_called_once_with("job", "cancelled", {})

    async def test_different_package_visibility_and_path_select_the_same_signed_build(self):
        self.package.write_bytes(b"build 1")
        submitted = profiles.load_agents()[self.agent.id]
        self.assertEqual(submitted.executable, str(self.copy))
        self.assertEqual(submitted.launch_executable, str(self.copy))
        req = self.request(submitted)
        profiles._find_default.cache_clear()
        profiles._signed_codex.cache_clear()
        other = Path.home() / ".codex/bin/codex.exe"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"build 0")
        with patch.dict(os.environ, ProgramFiles=str(self.root / "hidden"), PATH=str(other.parent)):
            await self.assert_worker_inspects(req, submitted)
        self.assertEqual([call.kwargs["env"]["BRIDGE_CODEX_EXE"] for call in self.run.call_args_list],
                         [str(self.copy)] * 2)

    async def test_mcp_and_worker_paths_agree_but_rotated_identity_is_rejected(self):
        self.package.unlink()
        with patch.dict(os.environ, PATH=str(self.copy.parent)):
            submitted = profiles.load_agents()[self.agent.id]
        self.assertEqual(submitted.executable, str(self.copy))
        worker = profiles.load_agents()[self.agent.id]
        self.assertEqual(worker.launch_executable, str(self.copy))
        self.assertEqual(task_manager.identity(worker), task_manager.identity(submitted))
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.kwargs["env"]["BRIDGE_CODEX_EXE"], str(self.copy))

        newer = self.newer_build()
        self.assertEqual(profiles.load_agents()[self.agent.id].executable, str(newer))
        req = self.request(submitted)
        store = Mock()
        with patch.object(providers, "inspect_agent") as inspect:
            for request in (req, dict(identity=req["identity"], agent_id=self.agent.id)):
                await task_manager.execute(store, self.root, "changed", request)
                self.assertEqual(store.finish.call_args.args[2]["error"]["message"],
                                 "Agent configuration changed after submission")
        inspect.assert_not_awaited()

    async def test_explicit_mismatches_never_use_package_compatibility(self):
        auto = profiles.load_agents()[self.agent.id]
        original = self.config.read_text()
        explicit_package = replace(self.agent, auto_executable=False)
        store = Mock()
        with patch.object(providers, "inspect_agent") as inspect, patch.object(task_manager, "run_process") as run:
            for submitted, explicit in ((auto, self.copy), (auto, self.package), (self.agent, self.copy),
                                        (explicit_package, None), (explicit_package, self.copy)):
                with self.subTest(submitted=submitted, explicit=explicit):
                    self.config.write_text(original + (f"executable='{explicit}'" if explicit else ""))
                    await task_manager.execute(store, self.root, "changed", self.request(submitted))
                    self.assertEqual(store.finish.call_args.args[2]["error"]["message"],
                                     "Agent configuration changed after submission")
        inspect.assert_not_awaited()
        run.assert_not_awaited()

    def test_cached_miss_install_rotation_and_child_path(self):
        self.package.unlink()
        self.copy.unlink()
        root = self.copy.parents[1]
        (root / "codex.exe").write_bytes(b"stale")
        (root / "invalid").mkdir()
        (root / "invalid/codex.exe").write_bytes(b"wrong folder")
        os.environ["PATH"] = os.pathsep.join(map(str, (self.copy.parent, root, self.root / "tools")))
        for _ in range(3):
            self.assertIsNone(profiles.find_executable("codex"))
        self.run.assert_called_once()  # Only the legacy running-package probe.
        self.run.reset_mock()
        self.copy.write_bytes(b"build 2")
        for _ in range(3):
            self.assertEqual(profiles.find_executable("codex"), str(self.copy))
        self.run.assert_called_once()
        newer = self.newer_build()
        updated = profiles.load_agents()[self.agent.id]
        self.assertEqual(updated.executable, str(newer))
        self.assertEqual(profiles.find_executable("codex", str(self.copy)), str(self.copy))
        before = os.environ["PATH"]
        env = profiles.agent_env(updated)
        self.assertEqual(env["PATH"].split(os.pathsep)[0], str(newer.parent))
        self.assertIn(str(self.root / "tools"), env["PATH"])
        self.assertEqual(os.environ["PATH"], before)
        self.assertEqual(env["CODEX_HOME"], str(updated.profile_directory))
        newer.unlink()
        self.assertEqual(profiles.find_executable("codex"), str(self.copy))
        self.assertEqual(self.run.call_count, 2)

    def test_signature_failures_cannot_fall_through_to_older_build_package_or_path(self):
        newest = self.newer_build()
        os.environ["PATH"] = str(self.copy.parent)
        for code, subject in [(1, PUBLISHER), (0, b""), (0, PUBLISHER.replace(b"LLC", b"LLC Labs", 1)),
                              (0, PUBLISHER.replace(b'O="OpenAI', b'O="Other')), (0, b"extra\n" + PUBLISHER)]:
            with self.subTest(code=code, subject=subject):
                profiles._signed_codex.cache_clear()
                self.run.reset_mock()
                self.signature = subprocess.CompletedProcess([], code, stdout=subject)
                self.assertIsNone(profiles._resolve_executable("codex"))
                self.run.assert_called_once()
                self.assertEqual(self.run.call_args.kwargs["env"]["BRIDGE_CODEX_EXE"], str(newest))
                self.assertIsNone(profiles.find_executable("codex", str(newest)))
        for error in (OSError(), subprocess.TimeoutExpired("powershell", 15)):
            profiles._signed_codex.cache_clear()
            self.run.side_effect = error
            self.assertIsNone(profiles._resolve_executable("codex"))

    def test_concurrent_cold_signature_probes_share_one_result_and_retry_failures(self):
        for success in (True, False):
            with self.subTest(success=success):
                profiles._signed_codex.cache_clear()
                self.run.reset_mock()
                arrived = threading.Barrier(4, timeout=10)

                class SharedProbe(Future):
                    def result(self, timeout=None):
                        arrived.wait()
                        return super().result(timeout)

                def slow_verification(*args, **kwargs):
                    self.assertGreaterEqual(kwargs["timeout"], 30)
                    self.assertLessEqual(kwargs["timeout"], 90)
                    arrived.wait()
                    if not success:
                        raise subprocess.TimeoutExpired("powershell", kwargs["timeout"])
                    return self.signature

                self.run.side_effect = slow_verification
                with patch.object(profiles, "Future", SharedProbe), ThreadPoolExecutor(4) as pool:
                    outcomes = list(pool.map(profiles._trusted_codex, [self.copy] * 4))
                self.assertEqual(outcomes, [success] * 4)
                self.run.assert_called_once()
                self.assertFalse(profiles._signature_probes)
                self.run.side_effect = self.windows_probe
                self.assertTrue(profiles._trusted_codex(self.copy))
                self.assertEqual(self.run.call_count, 1 if success else 2)

    def test_changed_file_is_rejected_even_after_a_successful_probe(self):
        def changed(*args, **kwargs):
            self.copy.write_bytes(b"changed during signature verification")
            return self.signature

        self.run.side_effect = changed
        self.assertFalse(profiles._trusted_codex(self.copy))
        self.run.side_effect = self.windows_probe
        self.assertTrue(profiles._trusted_codex(self.copy))
        self.assertEqual(self.run.call_count, 2)

    def test_only_successful_signature_probes_are_cached(self):
        for failure in (subprocess.TimeoutExpired("powershell", 15), OSError(),
                        subprocess.CompletedProcess([], 1, stdout=PUBLISHER),
                        subprocess.CompletedProcess([], 0, stdout=b"wrong publisher")):
            for explicit in (None, str(self.copy)):
                with self.subTest(failure=failure, explicit=explicit):
                    profiles._signed_codex.cache_clear()
                    self.run.reset_mock()
                    self.run.side_effect = [failure, self.signature]
                    self.assertIsNone(profiles.find_executable("codex", explicit))
                    for _ in range(2):
                        self.assertEqual(profiles.find_executable("codex", explicit), str(self.copy))
                    self.assertEqual(self.run.call_count, 2)

    async def test_worker_rechecks_explicit_build_once_without_falling_back(self):
        self.config.write_text(self.config.read_text() + f"executable='{self.copy}'")
        submitted = profiles.load_agents()[self.agent.id]
        # Neither the scheduler nor profile and budget checks need to probe a peer's executable.
        with self.config.open("a") as config:
            config.write(f"\n[[agents]]\nid='peer'\nprovider='codex'\nexecutable='{self.newer_build()}'")
        req = self.request(submitted)
        store = Mock()
        store.row.return_value = {"cancel": False}
        info = dict(available=True, modes=["read_only"], authentication="authenticated")
        output = '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n{"type":"turn.completed"}'
        with patch.object(providers, "inspect_agent", return_value=info) as inspect, \
                patch.object(task_manager, "worktree_root"), patch("ai_bridge.roles.signed_in", return_value={}), \
                patch.object(task_manager.workspace, "prepare", return_value={"cwd": self.root}), \
                patch.object(task_manager, "run_process", return_value=(output, "", 0, "completed")) as run:
            for recover in (False, True):
                # Simulate a separate worker cache and a timeout with a usable package also installed.
                profiles._signed_codex.cache_clear()
                self.run.reset_mock()
                self.run.side_effect = [subprocess.TimeoutExpired("powershell", 15),
                                        self.signature if recover else OSError("private"),
                                        AssertionError("Unexpected probe")]
                await task_manager.execute(store, self.root, "job", req)
                self.assertEqual([call.kwargs["env"]["BRIDGE_CODEX_EXE"] for call in self.run.call_args_list],
                                 [str(self.copy)] * 2)
                _, state, result = store.finish.call_args.args
                if not recover:
                    self.assertEqual(state, "failed")
                    self.assertEqual(result["error"]["field"], "codex_executable")
                    self.assertIn("locate or verify codex.exe", result["error"]["message"])
                    self.assertNotIn("private", str(result))
                    inspect.assert_not_awaited()
                    run.assert_not_awaited()
                else:
                    self.assertEqual(state, "completed", result)
                    inspect.assert_awaited_once_with(submitted)
                    run.assert_awaited_once()
                    self.assertEqual(run.await_args.args[0][:2], [str(self.copy), "exec"])

    async def test_worker_retries_same_automatic_build_for_legacy_request(self):
        newest = self.newer_build()
        submitted = profiles.load_agents()[self.agent.id]
        req = dict(identity=task_manager.identity(submitted), agent_id=submitted.id,
                   execution_mode="read_only", session_id=None)
        profiles._find_default.cache_clear()
        profiles._signed_codex.cache_clear()
        self.run.reset_mock()
        self.run.side_effect = [subprocess.TimeoutExpired("powershell", 15), self.signature]
        await self.assert_worker_inspects(req, submitted)
        self.assertEqual([call.kwargs["env"]["BRIDGE_CODEX_EXE"] for call in self.run.call_args_list],
                         [str(newest)] * 2)

    async def test_worker_retries_cached_package_miss_without_managed_builds(self):
        self.copy.unlink()
        self.package.unlink()
        profiles._find_default.cache_clear()
        self.assertIsNone(profiles.find_executable("codex"))
        self.package.write_bytes(b"build 2")
        self.assertIsNone(profiles.find_executable("codex"))
        await self.assert_worker_inspects(self.request(self.agent), self.agent)

    def test_replacement_with_restored_mtime_is_rechecked_before_launch(self):
        self.package.unlink()
        agent = profiles.load_agents()[self.agent.id]
        self.assertEqual(agent.launch_executable, str(self.copy))
        stamp = self.copy.stat().st_mtime_ns
        self.copy.write_bytes(b"changed")
        os.utime(self.copy, ns=(stamp, stamp))
        self.signature = subprocess.CompletedProcess([], 1, stdout=b"")
        with self.assertRaisesRegex(ValueError, "Unverified"):
            providers.build_command(agent, "read_only", None, "test")
        self.assertIsNone(profiles.find_executable("codex"))

    def test_reparse_points_are_ignored_even_on_path(self):
        self.package.unlink()
        os.environ["PATH"] = str(self.copy.parent)
        original = Path.lstat
        for linked in (self.copy, self.copy.parent, self.copy.parents[1], self.copy.parents[3]):
            def lstat(path):
                info = original(path)
                if path == linked:
                    return Mock(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return info
            with self.subTest(linked=linked), patch.object(Path, "lstat", lstat):
                self.assertIsNone(profiles._resolve_executable("codex"))
        self.assertTrue(all("Get-Process" in call.args[0][-1] for call in self.run.call_args_list))

    async def test_queued_package_uses_original_cli_or_fails_if_missing(self):
        req = self.request(self.agent)
        self.copy.write_bytes(b"build 3")
        self.assertFalse(task_manager._matches_agent(req, profiles.load_agents()[self.agent.id]))
        store = Mock()
        store.row.return_value = {"cancel": False}
        info = dict(available=True, modes=["read_only"], authentication="authenticated")
        output = '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n{"type":"turn.completed"}'
        with patch.object(providers, "inspect_agent", return_value=info) as inspect, \
                patch.object(task_manager, "worktree_root"), patch("ai_bridge.routing.check_worker_budget"), \
                patch.object(task_manager.workspace, "prepare", return_value={"cwd": self.root}), \
                patch.object(task_manager, "run_process", return_value=(output, "", 0, "completed")) as run:
            await task_manager.execute(store, self.root, "job", req)
            self.assertEqual(store.finish.call_args.args[1], "completed")
            self.assertEqual(run.await_args.args[0][:2], [str(self.package), "exec"])
            self.package.unlink()
            await task_manager.execute(store, self.root, "missing", req)
            self.assertIn("Agent configuration changed", store.finish.call_args.args[2]["error"]["message"])
            inspect.assert_awaited_once_with(self.agent)
            run.assert_awaited_once()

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
        self.signature = subprocess.CompletedProcess([], 1, stdout=PUBLISHER)
        self.assertEqual(self.agent.launch_executable, str(self.package))
        self.signature = subprocess.CompletedProcess([], 0, stdout=PUBLISHER)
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
        self.copy.unlink()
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
