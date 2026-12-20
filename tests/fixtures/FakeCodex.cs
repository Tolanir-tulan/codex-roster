using System;
using System.IO;
using System.Text;
using System.Threading;
using CodexAccountSwitcher;
class FakeCodex
{
    static void Main()
    {
        Console.InputEncoding = Encoding.UTF8; Console.OutputEncoding = new UTF8Encoding(false);
        string home = Environment.GetEnvironmentVariable("CODEX_HOME");
        if (home != Environment.GetEnvironmentVariable("CODEX_SQLITE_HOME") || home != Environment.CurrentDirectory)
            Environment.Exit(5);
        var init = Json.Object(Console.ReadLine());
        if (Json.Str(init, "method") != "initialize") Environment.Exit(2);
        Console.WriteLine("{\"id\":1,\"result\":{}}");
        if (Json.Str(Json.Object(Console.ReadLine()), "method") != "initialized") Environment.Exit(3);
        var login = Json.Object(Console.ReadLine());
        if (Json.Str(login, "method") != "account/login/start" || Json.Str(Json.Map(login, "params"), "type") != "chatgpt") Environment.Exit(4);
        // The URL callback can now deterministically inspect the cache, even on cancellation.
        File.WriteAllText(Path.Combine(home, "auth.json"), SelfTests.Auth("test", "workspace", "test@example.com", "plus", "test-refresh"));
        Console.WriteLine("{\"id\":2,\"result\":{\"loginId\":\"test\",\"authUrl\":\"https://auth.openai.com/test-only\"}}");
        string storage = Path.GetDirectoryName(home);
        if (File.Exists(Path.Combine(storage, "stall-login"))) Thread.Sleep(30000);
        bool success = !File.Exists(Path.Combine(storage, "reject-login"));
        Console.WriteLine(Json.Encode(new { method = "account/login/completed", @params = new { loginId = "test", success = success } }));
        Console.ReadLine(); // A normal shutdown is signalled by EOF on stdin.
    }
}
