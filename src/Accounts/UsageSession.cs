using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace CodexAccountSwitcher
{
    // A separate, short-lived app-server receives only an access token in memory.
    // In particular, it must never refresh or replace a saved account's credentials.
    public sealed class UsageSession : IDisposable
    {
        internal const string Unavailable = "暫時無法查詢使用上限，請稍後重試。";
        private const string Forbidden = "此帳號或工作區沒有查詢使用上限的權限。";
        private const string TooManyRequests = "查詢過於頻繁，請稍後重試。";
        private const string ServiceFailure = "使用上限查詢服務暫時異常，請稍後重試。";
        private const string NetworkFailure = "無法連線至使用上限查詢服務，請確認網路連線後重試。";
        private const string TimedOut = "查詢使用上限逾時，請稍後重試。";
        private const string Unsupported = "目前的 Codex 登入工具不支援額度查詢。請更新 Codex 後重試。";
        internal const string SignInRequired = "請按「＋ 新增帳號」，重新登入同一帳號並選擇原工作區。無需先刪除帳號。";
        private const string RefreshMethod = "account/chatgptAuthTokens/refresh";
        private readonly object gate = new object();
        private readonly CancellationTokenSource lifetime = new CancellationTokenSource();
        private Process process;
        private string folder;
        private string storageRoot;
        private string folderName;
        private bool started;
        private bool disposed;

        public async Task<AccountUsage> ReadAsync(string cli, string storage, Account account, CancellationToken cancellation)
        {
            CancellationTokenSource timeout = null;
            CancellationTokenSource linked = null;
            bool ownsSession = false;
            try
            {
                lock (gate)
                {
                    if (disposed || started) throw new UserError("這次額度查詢已結束，請重新查詢。");
                    started = true;
                    ownsSession = true;
                }
                cancellation.ThrowIfCancellationRequested();
                if (String.IsNullOrWhiteSpace(cli) || !File.Exists(cli))
                    throw new UserError("找不到 Codex 登入工具，請先安裝並啟動 Codex 桌面 App。");
                cli = Path.GetFullPath(cli);

                string accessToken;
                try
                {
                    accessToken = Json.Str(Json.Map(Json.Object(account.Auth), "tokens"), "access_token");
                    if (String.IsNullOrWhiteSpace(accessToken) || String.IsNullOrWhiteSpace(account.Workspace))
                        throw new Exception();
                }
                catch { throw new UserError(SignInRequired); }

                timeout = new CancellationTokenSource(30000);
                linked = CancellationTokenSource.CreateLinkedTokenSource(cancellation, timeout.Token, lifetime.Token);
                CancellationToken token = linked.Token;
                Process child;
                lock (gate)
                {
                    token.ThrowIfCancellationRequested();
                    storageRoot = Path.GetFullPath(storage).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
                    folderName = "usage-" + Guid.NewGuid().ToString("N");
                    folder = Path.GetFullPath(Path.Combine(storageRoot + Path.DirectorySeparatorChar, folderName));
                    Files.PrivateDirectory(folder);
                    // No credentials are written here. Disable persistent credentials and telemetry.
                    File.WriteAllText(Path.Combine(folder, "config.toml"),
                        "cli_auth_credentials_store = \"ephemeral\"\r\n" +
                        "[analytics]\r\nenabled = false\r\n" +
                        "[otel]\r\nexporter = \"none\"\r\ntrace_exporter = \"none\"\r\nlog_user_prompt = false\r\n" +
                        "[features]\r\nplugins = false\r\nremote_plugin = false\r\napps = false\r\ndaemon_auto_start = false\r\n",
                        new UTF8Encoding(false));
                    var start = new ProcessStartInfo(cli, "app-server --stdio")
                    {
                        UseShellExecute = false,
                        CreateNoWindow = true,
                        RedirectStandardInput = true,
                        RedirectStandardOutput = true,
                        RedirectStandardError = true,
                        StandardOutputEncoding = Encoding.UTF8,
                        StandardErrorEncoding = Encoding.UTF8,
                        WorkingDirectory = folder
                    };
                    LocalCodexSnapshot.IsolateHelper(start, folder);
                    start.EnvironmentVariables["RUST_LOG"] = "off";
                    foreach (string key in new[] { "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL", "OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_FEDERATION_RULE_ID" })
                        start.EnvironmentVariables.Remove(key);
                    process = child = new Process { StartInfo = start };
                    child.ErrorDataReceived += delegate { }; // Drain and discard; never expose server diagnostics.
                    if (!child.Start()) throw new UserError(Unavailable);
                    child.BeginErrorReadLine();
                }

                using (token.Register(Stop))
                {
                    await SendAsync(child, new
                    {
                        id = 1,
                        method = "initialize",
                        @params = new
                        {
                            clientInfo = new { name = "codex_account_switcher", title = "Codex Roster", version = "1.1.0" },
                            capabilities = new { experimentalApi = true }
                        }
                    }, token).ConfigureAwait(false);

                    int expectedId = 1;
                    while (true)
                    {
                        token.ThrowIfCancellationRequested();
                        Task<string> read = child.StandardOutput.ReadLineAsync();
                        await WaitAsync(read, token).ConfigureAwait(false);
                        string line = read.GetAwaiter().GetResult();
                        if (line == null) throw new UserError(Unavailable);
                        Dictionary<string, object> message;
                        try { message = Json.Object(line); }
                        catch { throw new UserError(Unavailable); }
                        if (message == null) throw new UserError(Unavailable);

                        object id;
                        bool hasId = message.TryGetValue("id", out id) && id != null;
                        string method = Json.Str(message, "method");
                        if (method.Length > 0)
                        {
                            bool needsSignIn = method == RefreshMethod;
                            if (!hasId)
                            {
                                if (needsSignIn) throw new UserError(SignInRequired);
                                continue;
                            }
                            var reply = new
                            {
                                id = id,
                                error = new { code = needsSignIn ? -32000 : -32601, message = needsSignIn ? "Sign-in required." : "Method not found." }
                            };
                            if (needsSignIn)
                            {
                                try { await SendAsync(child, reply, token).ConfigureAwait(false); }
                                catch { token.ThrowIfCancellationRequested(); }
                                throw new UserError(SignInRequired);
                            }
                            await SendAsync(child, reply, token).ConfigureAwait(false);
                            continue;
                        }
                        if (!hasId || Convert.ToString(id, CultureInfo.InvariantCulture) != expectedId.ToString(CultureInfo.InvariantCulture))
                            continue;
                        if (message.ContainsKey("error"))
                            throw new UserError(RpcFailure(Json.Map(message, "error"), expectedId));
                        var result = Json.Map(message, "result");
                        if (result == null) throw new UserError(Unavailable);
                        if (expectedId == 1)
                        {
                            await SendAsync(child, new { method = "initialized" }, token).ConfigureAwait(false);
                            await SendAsync(child, new
                            {
                                id = 2,
                                method = "account/login/start",
                                @params = new { type = "chatgptAuthTokens", accessToken = accessToken, chatgptAccountId = account.Workspace, chatgptPlanType = account.Plan }
                            }, token).ConfigureAwait(false);
                            accessToken = null;
                            expectedId = 2;
                        }
                        else if (expectedId == 2)
                        {
                            if (Json.Str(result, "type") != "chatgptAuthTokens") throw new UserError(Unsupported);
                            await SendAsync(child, new { id = 3, method = "account/rateLimits/read", @params = new { } }, token).ConfigureAwait(false);
                            expectedId = 3;
                        }
                        else
                        {
                            object returnedAccountId;
                            if (result.TryGetValue("accountId", out returnedAccountId) && returnedAccountId != null && !(returnedAccountId is string))
                                throw new UserError(Unavailable);
                            string accountId = Json.Str(result, "accountId");
                            if (accountId.Length > 0 && !String.Equals(accountId, account.Workspace, StringComparison.Ordinal))
                                throw new UserError("額度資料的帳號不符，已取消顯示。請確認帳號與工作區後重試。");
                            return AccountUsage.Parse(result);
                        }
                    }
                }
            }
            catch (Exception error)
            {
                cancellation.ThrowIfCancellationRequested();
                if (timeout != null && timeout.IsCancellationRequested)
                    throw new UserError(TimedOut);
                if (lifetime.IsCancellationRequested) throw new OperationCanceledException("查詢已取消。");
                if (error is UserError) throw;
                throw new UserError(Unavailable);
            }
            finally
            {
                if (linked != null) linked.Dispose();
                if (timeout != null) timeout.Dispose();
                if (ownsSession) Dispose();
            }
        }

        // Require HTTP context for numbers and word delimiters that exclude IDs and URL components.
        private const string SignalStart = @"(?:^|[\s([{""'])";
        private const string SignalEnd = @"(?=$|[\s)\]}""',:;。，]|\.(?!\w))";
        private const string TokenName = @"(?:(?:(?:access|refresh|auth)[ _-])?token|credentials?)";
        private const RegexOptions ErrorOptions = RegexOptions.IgnoreCase | RegexOptions.CultureInvariant;
        private static readonly Regex HttpStatus = new Regex(SignalStart + @"(?:" +
            @"(?:http(?:/\d(?:\.\d)?)?(?:\s+error)?(?:\s+status)?|status)(?:[ _-]?code)?[\s:=]+(?<status>[45][0-9]{2})|" +
            @"(?<status>401):?\s+unauthorized|(?<status>403):?\s+forbidden|(?<status>408):?\s+request timeout|" +
            @"(?<status>429):?\s+too many requests|(?<status>500):?\s+internal server error|(?<status>502):?\s+bad gateway|" +
            @"(?<status>503):?\s+service unavailable|(?<status>504):?\s+gateway timeout)" + SignalEnd, ErrorOptions);
        private static readonly Regex TimeoutError = new Regex(SignalStart +
            @"(?:(?:request|connection|operation|gateway)[ _-])?(?:timed?[ _-]?out|deadline[ _-]exceeded|etimedout)" + SignalEnd, ErrorOptions);
        private static readonly Regex NetworkError = new Regex(SignalStart + @"(?:" +
            @"network[ _-](?:error|failure|unavailable|request failed|(?:is )?(?:unreachable|down))|" +
            @"connect(?:ion)?[ _-](?:error|failure|failed|refused|reset|closed|lost|aborted)|" +
            @"(?:failed|unable) to connect|error (?:trying to connect|sending request for url)|dns (?:error|(?:lookup|resolution) failed)|" +
            @"econnreset|econnrefused|enetunreach|enotfound)" + SignalEnd, ErrorOptions);
        private static readonly Regex AuthenticationError = new Regex(SignalStart + @"(?:" +
            @"unauthorized|unauthenticated|invalid_grant|refresh_token_reused|" +
            @"(?:invalid|expired|revoked)[ _-]" + TokenName + "|" +
            TokenName + @"[ _-](?:(?:is|has(?: been)?|was) )?(?:invalid(?:ated)?|expired|revoked|已失效|已過期)|" +
            TokenName + @"[ _-]refresh[ _-](?:is )?required|refresh token required|" +
            @"token (?:needs to be refreshed|requires refresh)|requires token refresh|please refresh (?:your )?" + TokenName + "|" +
            @"(?:re)?authentication[ _-]required|(?:sign[ -]?in|log[ -]?in) again|" + RefreshMethod + ")" + SignalEnd, ErrorOptions);

        private static string ErrorValue(Dictionary<string, object> detail, string name)
        {
            object value;
            return detail != null && detail.TryGetValue(name, out value) ? Convert.ToString(value, CultureInfo.InvariantCulture) : "";
        }

        private static string HttpFailure(string status)
        {
            switch (status)
            {
                case "401": return SignInRequired;
                case "403": return Forbidden;
                case "408": return TimedOut;
                case "429": return TooManyRequests;
                default: return status[0] == '5' ? ServiceFailure : Unavailable;
            }
        }

        private static string RpcFailure(Dictionary<string, object> error, int requestId)
        {
            string code = ErrorValue(error, "code");
            if (code == "-32601" || code == "-32602") return Unsupported;
            if (requestId != 2 && requestId != 3) return Unavailable;

            // Inspect only error fields. Never return or log any part of the server's diagnostics.
            var data = Json.Map(error, "data");
            var details = new[] { error, data, Json.Map(data, "error") };
            // Prefer explicit status fields over a numeric RPC code or incidental diagnostic text.
            var statusKeys = new[] { "status", "statusCode", "status_code", "httpStatus", "http_status",
                "httpStatusCode", "http_status_code", "code" };
            foreach (string key in statusKeys)
            {
                foreach (var detail in details)
                {
                    string status = ErrorValue(detail, key).Trim();
                    if (Regex.IsMatch(status, @"^[45][0-9]{2}$")) return HttpFailure(status);
                }
            }

            // An explicit HTTP response outweighs hints such as "unauthorized" or "timed out".
            bool http401 = false, needsSignIn = false, timedOut = false, network = false;
            var keys = statusKeys.Concat(new[] { "message", "data", "error", "type", "reason", "method" });
            foreach (var detail in details)
            {
                if (detail == null) continue;
                foreach (string key in keys)
                {
                    string text = Json.Str(detail, key);
                    if (text.Length == 0) continue;
                    foreach (Match match in HttpStatus.Matches(text))
                    {
                        string status = match.Groups["status"].Value;
                        if (status != "401") return HttpFailure(status);
                        http401 = true;
                    }
                    if (TimeoutError.IsMatch(text)) timedOut = true;
                    if (NetworkError.IsMatch(text)) network = true;
                    if (AuthenticationError.IsMatch(text)) needsSignIn = true;
                }
            }
            if (http401) return SignInRequired;
            if (timedOut) return TimedOut;
            if (network) return NetworkFailure;
            return needsSignIn ? SignInRequired : Unavailable;
        }

        private static async Task SendAsync(Process child, object message, CancellationToken cancellation)
        {
            cancellation.ThrowIfCancellationRequested();
            await WaitAsync(child.StandardInput.WriteLineAsync(Json.Encode(message)), cancellation).ConfigureAwait(false);
            await WaitAsync(child.StandardInput.FlushAsync(), cancellation).ConfigureAwait(false);
        }

        private static async Task WaitAsync(Task operation, CancellationToken cancellation)
        {
            var cancelled = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            using (cancellation.Register(() => cancelled.TrySetResult(true)))
            {
                if (await Task.WhenAny(operation, cancelled.Task).ConfigureAwait(false) != operation)
                {
                    // Process termination may finish an outstanding pipe operation with an error.
                    ObserveFailure(operation);
                    throw new OperationCanceledException(cancellation);
                }
                await operation.ConfigureAwait(false);
                cancellation.ThrowIfCancellationRequested();
            }
        }

        private static void ObserveFailure(Task operation)
        {
            operation.ContinueWith(task => { var ignored = task.Exception; },
                CancellationToken.None, TaskContinuationOptions.OnlyOnFaulted | TaskContinuationOptions.ExecuteSynchronously, TaskScheduler.Default);
        }

        private void Stop()
        {
            lock (gate)
            {
                try { if (process != null && !process.HasExited) process.Kill(); }
                catch { } // Cleanup below confirms that our own process has exited.
            }
        }

        public void Dispose()
        {
            lock (gate) { disposed = true; }
            lifetime.Cancel();
            lock (gate)
            {
                bool stopped = true;
                if (process != null)
                {
                    try
                    {
                        if (!process.HasExited)
                        {
                            // Closing stdin lets a normal stdio session release its resources first.
                            try { process.StandardInput.Close(); }
                            catch { }
                            if (!process.WaitForExit(1000)) process.Kill();
                        }
                        stopped = process.WaitForExit(3000);
                    }
                    catch (InvalidOperationException) { } // The process may never have started.
                    catch { stopped = false; }
                    if (stopped) { process.Dispose(); process = null; }
                }
                if (!stopped) throw new UserError("額度查詢程序尚未結束。請關閉帳號切換器後重試。");
                if (folder != null)
                {
                    try
                    {
                        // This exact GUID directory was created by this session; never delete its parent.
                        string target = Path.GetFullPath(folder);
                        if (!String.Equals(Path.GetDirectoryName(target).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar), storageRoot, StringComparison.OrdinalIgnoreCase) ||
                            !String.Equals(Path.GetFileName(target), folderName, StringComparison.Ordinal))
                            throw new InvalidOperationException();
                        // A completed CLI may leave short-lived file handles during shutdown.
                        for (int attempt = 0; ; attempt++)
                        {
                            try
                            {
                                if (Directory.Exists(target)) Directory.Delete(target, true);
                                break;
                            }
                            catch (IOException) { if (attempt == 4) throw; }
                            catch (UnauthorizedAccessException) { if (attempt == 4) throw; }
                            Thread.Sleep(50 << attempt);
                        }
                        folder = null;
                    }
                    catch { throw new UserError("額度查詢暫存資料無法清除。請關閉帳號切換器後重試。"); }
                }
            }
        }
    }
}
