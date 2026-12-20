using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Threading;
using System.Threading.Tasks;

namespace CodexAccountSwitcher
{
    public static class UsageSessionTests
    {
        private static void Check(bool condition, string message)
        { if (!condition) throw new Exception(message); }

        private static Account TestAccount(string scenario)
        { return Account.Parse(SelfTests.Auth("usage-test", scenario, "usage@example.com", "plus", "fake-refresh-do-not-send")); }

        private static void Fixture(Action<string> action)
        {
            string tempRoot = Path.GetFullPath(Path.GetTempPath()).TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar;
            string root = Path.Combine(tempRoot, "codex-usage-tests-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(root);
            try { action(root); }
            finally
            {
                // Only remove the newly generated test directory under the system temporary directory.
                string resolved = Path.GetFullPath(root);
                if (!resolved.StartsWith(tempRoot, StringComparison.OrdinalIgnoreCase) ||
                    !Path.GetFileName(resolved).StartsWith("codex-usage-tests-", StringComparison.Ordinal))
                    throw new Exception("Unexpected test cleanup directory.");
                if (Directory.Exists(resolved)) Directory.Delete(resolved, true);
            }
        }

        private static void CheckClean(string storage)
        {
            Check(!Directory.Exists(storage) || Directory.GetDirectories(storage, "usage-*").Length == 0,
                "The isolated usage directory was not removed.");
            string pidFile = Path.Combine(storage, "fake-usage.pid");
            if (!File.Exists(pidFile)) return;
            int pid = Int32.Parse(File.ReadAllText(pidFile));
            bool exited;
            try { using (var process = Process.GetProcessById(pid)) exited = process.HasExited || process.WaitForExit(3000); }
            catch (ArgumentException) { exited = true; }
            Check(exited, "The isolated usage process did not exit.");
        }

        private static UserError ExpectError(string fake, string storage, string scenario)
        {
            UserError failure = null;
            using (var session = new UsageSession())
            using (var timeout = new CancellationTokenSource(10000))
            {
                try { session.ReadAsync(fake, storage, TestAccount(scenario), timeout.Token).GetAwaiter().GetResult(); }
                catch (UserError ex) { failure = ex; }
            }
            Check(File.Exists(Path.Combine(storage, "fake-usage.pid")), "The fake CLI did not reach the error scenario.");
            Check(failure != null, "Expected a public usage error.");
            Check(failure.Message.IndexOf("rawserversecret", StringComparison.OrdinalIgnoreCase) < 0 &&
                failure.Message.IndexOf("fake-access", StringComparison.OrdinalIgnoreCase) < 0 &&
                failure.Message.IndexOf("fake-refresh-do-not-send", StringComparison.OrdinalIgnoreCase) < 0 &&
                failure.Message.IndexOf(storage, StringComparison.OrdinalIgnoreCase) < 0,
                "A usage error exposed private process details.");
            CheckClean(storage);
            return failure;
        }

        private static void ErrorCases(Action<string, Action> test, string fake, string expected, params string[] scenarios)
        {
            foreach (string scenario in scenarios)
            {
                test("Usage returns the expected safe error for " + scenario, delegate
                {
                    Fixture(storage => Check(ExpectError(fake, storage, scenario).Message == expected,
                        "Unexpected usage error classification for " + scenario + "."));
                });
            }
        }

        public static void Register(Action<string, Action> test)
        {
            string fake = Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "FakeUsageCodex.exe");
            test("Usage JSON-RPC test helper is available", delegate
            { Check(File.Exists(fake), "FakeUsageCodex.exe must be built beside the test executable."); });
            if (!File.Exists(fake)) return;

            test("Usage lookup reads both allowances with an isolated process and no refresh token", delegate
            {
                Fixture(storage =>
                {
                    var previous = new Dictionary<string, string>();
                    string[] keys = { "CODEX_HOME", "CODEX_SQLITE_HOME", "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL", "OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_FEDERATION_RULE_ID" };
                    foreach (string key in keys) previous[key] = Environment.GetEnvironmentVariable(key);
                    string currentHome = Path.Combine(storage, "current-home");
                    Directory.CreateDirectory(currentHome);
                    string auth = Path.Combine(currentHome, "auth.json");
                    string config = Path.Combine(currentHome, "config.toml");
                    File.WriteAllText(auth, "synthetic-current-auth-must-remain-untouched");
                    File.WriteAllText(config, "synthetic-current-config-must-remain-untouched");
                    try
                    {
                        foreach (string key in keys) Environment.SetEnvironmentVariable(key, "synthetic-inherited-value");
                        Environment.SetEnvironmentVariable("CODEX_HOME", currentHome);
                        Environment.SetEnvironmentVariable("CODEX_SQLITE_HOME", currentHome);
                        AccountUsage usage;
                        using (var session = new UsageSession())
                        using (var timeout = new CancellationTokenSource(10000))
                            usage = session.ReadAsync(fake, storage, TestAccount("success"), timeout.Token).GetAwaiter().GetResult();
                        Check(usage.FiveHour != null && usage.FiveHour.RemainingPercent == 60, "Incorrect five-hour allowance.");
                        Check(usage.Weekly != null && usage.Weekly.RemainingPercent == 25, "Incorrect weekly allowance.");
                        Check(usage.FiveHour.ResetsAt.HasValue && usage.Weekly.ResetsAt.HasValue, "Reset times were not retained.");
                        Check(File.ReadAllText(auth) == "synthetic-current-auth-must-remain-untouched" &&
                            File.ReadAllText(config) == "synthetic-current-config-must-remain-untouched", "The current home was changed.");
                        CheckClean(storage);
                    }
                    finally { foreach (var entry in previous) Environment.SetEnvironmentVariable(entry.Key, entry.Value); }
                });
            });

            test("Usage fallback is neutral and sign-in guidance identifies the original account and workspace", delegate
            {
                Check(UsageSession.Unavailable == "暫時無法查詢使用上限，請稍後重試。", "Unexpected fallback guidance.");
                Check(UsageSession.SignInRequired == "請按「＋ 新增帳號」，重新登入同一帳號並選擇原工作區。無需先刪除帳號。",
                    "Unexpected sign-in guidance.");
            });

            ErrorCases(test, fake, UsageSession.SignInRequired,
                "login-error-with-secret", "login-401", "login-revoked", "login-expired",
                "rpc-401", "rpc-401-code", "rpc-401-status", "rpc-unauthorized", "rpc-status", "rpc-expired",
                "rpc-invalid", "rpc-refresh", "rpc-refresh-method", "refresh-request", "refresh-notification");
            ErrorCases(test, fake, "此帳號或工作區沒有查詢使用上限的權限。",
                "login-forbidden", "rpc-forbidden", "rpc-forbidden-status");
            ErrorCases(test, fake, "查詢過於頻繁，請稍後重試。", "login-throttled", "rpc-throttled");
            ErrorCases(test, fake, "使用上限查詢服務暫時異常，請稍後重試。",
                "login-busy", "login-bad-gateway", "rpc-service", "rpc-unavailable", "rpc-gateway-timeout", "rpc-5xx");
            ErrorCases(test, fake, "無法連線至使用上限查詢服務，請確認網路連線後重試。",
                "login-network", "login-dns", "rpc-network");
            ErrorCases(test, fake, "查詢使用上限逾時，請稍後重試。",
                "login-timeout", "login-deadline", "rpc-timeout", "rpc-connect-timeout");
            ErrorCases(test, fake, UsageSession.Unavailable,
                "login-unknown", "login-refresh", "login-lookalikes", "rpc-error-with-secret",
                "rpc-unspecific-refresh", "rpc-lookalikes", "rpc-other-status");
            ErrorCases(test, fake, "目前的 Codex 登入工具不支援額度查詢。請更新 Codex 後重試。",
                "login-unsupported", "rpc-unsupported");

            test("Usage for a different account is rejected", delegate
            { Fixture(storage => Check(ExpectError(fake, storage, "wrong-account").Message == "額度資料的帳號不符，已取消顯示。請確認帳號與工作區後重試。",
                "An account mismatch should remain distinct from an authentication failure.")); });

            test("Missing usage data leaves availability unknown", delegate
            {
                Fixture(storage =>
                {
                    using (var session = new UsageSession())
                    using (var timeout = new CancellationTokenSource(10000))
                    {
                        var usage = session.ReadAsync(fake, storage, TestAccount("no-data"), timeout.Token).GetAwaiter().GetResult();
                        Check(usage.FiveHour == null && usage.Weekly == null, "Missing limits should remain unknown.");
                    }
                    CheckClean(storage);
                });
            });

            ErrorCases(test, fake, UsageSession.Unavailable, "invalid-account-id", "malformed", "eof");

            test("Unknown server requests are answered without blocking usage lookup", delegate
            {
                Fixture(storage =>
                {
                    AccountUsage usage;
                    using (var session = new UsageSession())
                    using (var timeout = new CancellationTokenSource(10000))
                        usage = session.ReadAsync(fake, storage, TestAccount("unknown-server-request"), timeout.Token).GetAwaiter().GetResult();
                    Check(usage.FiveHour != null && usage.FiveHour.RemainingPercent == 60 &&
                        usage.Weekly != null && usage.Weekly.RemainingPercent == 25, "The server request interrupted the usage response.");
                    CheckClean(storage);
                });
            });

            test("Cancelling usage lookup terminates its process and removes temporary files", delegate
            {
                Fixture(storage =>
                {
                    using (var session = new UsageSession())
                    using (var cancel = new CancellationTokenSource(10000))
                    {
                        Task<AccountUsage> pending = session.ReadAsync(fake, storage, TestAccount("wait"), cancel.Token);
                        string pidFile = Path.Combine(storage, "fake-usage.pid");
                        bool started = SpinWait.SpinUntil(() => File.Exists(pidFile) || pending.IsCompleted, 5000);
                        cancel.Cancel();
                        bool cancelled = false;
                        try { pending.GetAwaiter().GetResult(); }
                        catch (OperationCanceledException) { cancelled = true; }
                        Check(started && File.Exists(pidFile), "The fake usage process never reached its waiting state.");
                        Check(cancelled, "The usage lookup ignored cancellation.");
                    }
                    CheckClean(storage);
                });
            });

            test("A missing usage CLI creates no temporary directory", delegate
            {
                Fixture(root =>
                {
                    string storage = Path.Combine(root, "not-created");
                    using (var session = new UsageSession())
                    {
                        bool failed = false;
                        try { session.ReadAsync(Path.Combine(root, "missing.exe"), storage, TestAccount("success"), CancellationToken.None).GetAwaiter().GetResult(); }
                        catch (UserError) { failed = true; }
                        Check(failed && !Directory.Exists(storage), "A missing CLI created usage storage.");
                    }
                });
            });
        }
    }
}
