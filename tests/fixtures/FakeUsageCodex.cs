using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Threading;
using CodexAccountSwitcher;

class FakeUsageCodex
{
    private static void Require(bool condition)
    { if (!condition) throw new Exception("Invalid synthetic usage fixture request."); }

    private static Dictionary<string, object> Read(string method)
    {
        string line = Console.ReadLine();
        Require(line != null && !line.Contains("refresh_token") && !line.Contains("refreshToken") && !line.Contains("fake-refresh-do-not-send"));
        var request = Json.Object(line);
        Require(Json.Str(request, "method") == method);
        return request;
    }

    private static void Reply(Dictionary<string, object> request, object result)
    { Console.WriteLine(Json.Encode(new { id = request["id"], result = result })); }

    private static object RpcError(string scenario, string storage)
    {
        int code = -32000;
        string message = "Request failed";
        object data = "fake-refresh-do-not-send";
        switch (scenario)
        {
            case "login-error-with-secret": message = "Unauthorized"; break;
            case "login-401": message = "HTTP 401 Unauthorized"; break;
            case "login-revoked": data = new { message = "Your token has been revoked." }; break;
            case "login-expired": data = new { code = "expired_credentials" }; break;
            case "login-forbidden": message = "403 Forbidden"; break;
            case "login-throttled": message = "429 Too Many Requests"; break;
            case "login-network": message = "Failed to refresh token: network connection reset"; break;
            case "login-dns": message = "Failed to refresh token: DNS resolution failed"; break;
            case "login-timeout": message = "Token refresh timed out"; break;
            case "login-deadline": data = new { code = "DEADLINE_EXCEEDED" }; break;
            case "login-busy": message = "HTTP 503 Service Unavailable"; break;
            case "login-bad-gateway": message = "502 Bad Gateway"; break;
            case "login-refresh": message = "Refresh required"; break;
            case "login-unknown": break;
            case "login-unsupported": code = -32602; message = "Invalid token parameters"; break;
            case "rpc-error-with-secret": code = -32001; break;
            case "rpc-401": message = "Failed to read usage: HTTP 401"; break;
            case "rpc-401-code": code = 401; break;
            case "rpc-401-status": message = "Unexpected status 401"; break;
            case "rpc-unauthorized": message = "Usage service: UNAUTHORIZED"; break;
            case "rpc-status": data = new { httpStatusCode = 401 }; break;
            case "rpc-expired": message = "Your access token has expired."; break;
            case "rpc-invalid": data = new { error = new { code = "invalid_token" } }; break;
            case "rpc-refresh": data = "Token refresh is required"; break;
            case "rpc-refresh-method": data = new { method = "account/chatgptAuthTokens/refresh" }; break;
            case "rpc-forbidden": message = "HTTP 403 Forbidden: unauthorized for this workspace"; break;
            case "rpc-forbidden-status": data = new { error = new { status_code = "403" } }; message = "HTTP 401 Unauthorized"; break;
            case "rpc-throttled": data = new { status = 429 }; message = "Token refresh timed out"; break;
            case "rpc-service": message = "Unexpected status 502: bad gateway"; break;
            case "rpc-unavailable": message = "503 Service Unavailable"; break;
            case "rpc-gateway-timeout": message = "504 Gateway Timeout"; break;
            case "rpc-5xx": data = new { http_status = 599 }; message = "Invalid token"; break;
            case "rpc-network": data = new { reason = "Connection refused" }; break;
            case "rpc-timeout": data = new { error = new { code = "request_timeout" } }; break;
            case "rpc-connect-timeout": message = "Network error: connection timed out"; break;
            case "rpc-unspecific-refresh": data = new { reason = "refresh_required" }; break;
            case "rpc-other-status": message = "HTTP 400: unauthorized"; break;
            case "rpc-unsupported": code = -32601; break;
            case "login-lookalikes":
            case "rpc-lookalikes":
                message = "Request ID 401, error-401, HTTP 4010, https://example.invalid/401/unauthorized?status=401 " +
                    "ID 403, request-429, trace 503, https://example.invalid/timeout?status=502";
                data = new { requestId = 401, url = "https://example.invalid/status/401" };
                break;
            default: return null;
        }
        return new { code = code, message = message + " rawserversecret fake-access " + storage, data = data };
    }

    private static void CheckIsolation()
    {
        string home = Environment.GetEnvironmentVariable("CODEX_HOME");
        Require(!String.IsNullOrEmpty(home) && Directory.Exists(home));
        Require(Environment.GetEnvironmentVariable("CODEX_SQLITE_HOME") == home);
        Require(Path.GetFileName(home).StartsWith("usage-", StringComparison.Ordinal));
        Require(String.Equals(Path.GetFullPath(home).TrimEnd(Path.DirectorySeparatorChar),
            Path.GetFullPath(Environment.CurrentDirectory).TrimEnd(Path.DirectorySeparatorChar), StringComparison.OrdinalIgnoreCase));
        Require(!File.Exists(Path.Combine(home, "auth.json")));
        string config = File.ReadAllText(Path.Combine(home, "config.toml")).Replace(" ", "").Replace("\t", "");
        Require(config.Contains("cli_auth_credentials_store=\"ephemeral\""));
        var featureSettings = new HashSet<string>(StringComparer.Ordinal);
        bool inFeatures = false;
        foreach (string line in config.Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries))
        {
            if (line.StartsWith("[", StringComparison.Ordinal)) inFeatures = line == "[features]";
            else if (inFeatures) featureSettings.Add(line);
        }
        foreach (string feature in new[] { "plugins", "remote_plugin", "apps", "daemon_auto_start" })
            Require(featureSettings.Contains(feature + "=false"));
        foreach (string key in new[] { "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL", "OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_FEDERATION_RULE_ID" })
            Require(String.IsNullOrEmpty(Environment.GetEnvironmentVariable(key)));
    }

    static void Main()
    {
        Console.InputEncoding = Encoding.UTF8;
        Console.OutputEncoding = new UTF8Encoding(false);
        try
        {
            CheckIsolation();
            var initialize = Read("initialize");
            var capabilities = Json.Map(Json.Map(initialize, "params"), "capabilities");
            Require(capabilities != null && capabilities.ContainsKey("experimentalApi") && Object.Equals(capabilities["experimentalApi"], true));
            Reply(initialize, new { });
            Read("initialized");
            var login = Read("account/login/start");
            var loginParams = Json.Map(login, "params");
            Require(Json.Str(loginParams, "type") == "chatgptAuthTokens");
            Require(Json.Str(loginParams, "accessToken") == "fake-access");
            Require(Json.Str(loginParams, "chatgptPlanType") == "plus");
            string scenario = Json.Str(loginParams, "chatgptAccountId");
            Require(!String.IsNullOrEmpty(scenario));
            string storage = Directory.GetParent(Environment.GetEnvironmentVariable("CODEX_HOME")).FullName;
            var request = login;
            if (!scenario.StartsWith("login-", StringComparison.Ordinal))
            {
                Reply(login, new { type = "chatgptAuthTokens" });
                request = Read("account/rateLimits/read");
            }
            CheckIsolation();
            File.WriteAllText(Path.Combine(storage, "fake-usage.pid"), Process.GetCurrentProcess().Id.ToString());
            if (scenario == "wait") { Thread.Sleep(30000); return; }
            if (scenario == "eof") return;
            object error = RpcError(scenario, storage);
            if (error != null)
            {
                Console.WriteLine(Json.Encode(new { id = request["id"], error = error }));
                if (!scenario.EndsWith("-with-secret", StringComparison.Ordinal)) return;
            }
            else if (scenario == "no-data") Reply(request, new { });
            else if (scenario == "malformed")
            {
                Console.WriteLine("{ malformed rawserversecret");
                Console.Error.WriteLine("rawserversecret fake-access");
            }
            else if (scenario == "refresh-notification")
                Console.WriteLine(Json.Encode(new { method = "account/chatgptAuthTokens/refresh" }));
            else if (scenario == "refresh-request")
            {
                Console.WriteLine(Json.Encode(new { id = 41, method = "account/chatgptAuthTokens/refresh", @params = new { reason = "unauthorized", previousAccountId = scenario } }));
                string response = Console.ReadLine();
                if (response != null)
                {
                    Require(!response.Contains("fake-refresh-do-not-send") && !response.Contains("fake-access"));
                    Require(Json.Map(Json.Object(response), "error") != null);
                }
            }
            else
            {
                if (scenario == "unknown-server-request")
                {
                    Console.WriteLine(Json.Encode(new { id = 42, method = "server/unknown", @params = new { } }));
                    string response = Console.ReadLine();
                    Require(response != null && !response.Contains("fake-refresh-do-not-send") && !response.Contains("fake-access"));
                    var errorResponse = Json.Object(response);
                    Require(Convert.ToInt32(errorResponse["id"]) == 42);
                    Require(Convert.ToInt32(Json.Map(errorResponse, "error")["code"]) == -32601);
                }
                Reply(request, new
                {
                    accountId = scenario == "invalid-account-id" ? (object)123 : scenario == "wrong-account" ? "another-workspace" : scenario,
                    rateLimitsByLimitId = new
                    {
                        codex = new
                        {
                            primary = new { windowDurationMins = 300, usedPercent = 40, resetsAt = 1704067200 },
                            secondary = new { windowDurationMins = 10080, usedPercent = 75, resetsAt = 1704067200 }
                        }
                    }
                });
            }
            // The client must terminate the helper once it has a result or error.
            Thread.Sleep(30000);
        }
        catch { Environment.ExitCode = 91; }
    }
}
