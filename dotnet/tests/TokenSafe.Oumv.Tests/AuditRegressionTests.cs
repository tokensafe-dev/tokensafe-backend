using System.Text.Json.Nodes;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Routing;
using Microsoft.AspNetCore.Routing.Patterns;
using Microsoft.Extensions.DependencyInjection;
using TokenSafe.Oumv;
using Xunit;

namespace TokenSafe.Oumv.Tests;

/// <summary>Read-only SQL across dialects, idempotency keys and verify assertions.</summary>
public sealed class AuditRegressionTests : IDisposable
{
    private readonly string _workspace = Directory.CreateTempSubdirectory("oumv-dotnet-audit-").FullName;
    private readonly TaskCompletionSource _gate = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private readonly OumvRuntime _runtime;
    private int _slowCalls;

    public AuditRegressionTests()
    {
        // The body is longer than the excerpt a verify step reports.
        var body = """{"total":1,"pad":"PAD"}""".Replace("PAD", new string('x', 5000));
        _runtime = new OumvRuntime(
            new OumvOptions { WorkspaceRoot = _workspace, Version = "test" },
            new SourceEditor(_workspace),
            new EndpointCatalog(new DefaultEndpointDataSource(
                Get("/a", context => context.Response.WriteAsync(body)),
                Get("/b", context => context.Response.WriteAsync(body)),
                Get("/slow", async context =>
                {
                    Interlocked.Increment(ref _slowCalls);
                    await _gate.Task;
                    await context.Response.WriteAsync(body);
                }))),
            NoDbSandbox.Instance,
            new ServiceCollection().BuildServiceProvider(),
            TimeProvider.System);
    }

    public void Dispose()
    {
        try { Directory.Delete(_workspace, recursive: true); } catch { /* best effort */ }
    }

    private static RouteEndpoint Get(string path, RequestDelegate handler) => new(
        handler, RoutePatternFactory.Parse(path), 0,
        new EndpointMetadataCollection(new HttpMethodMetadata(["GET"])), path);

    private async Task<JsonNode> Call(string method, JsonObject parameters) =>
        (await _runtime.HandleAsync(new JsonObject
        {
            ["jsonrpc"] = "2.0", ["id"] = 1, ["method"] = method, ["params"] = parameters,
        }))!;

    private async Task<string> Session() =>
        (await Call("oumv/handshake", new JsonObject()))["result"]!["sessionId"]!.GetValue<string>();

    private async Task<JsonNode> Verify(string json)
    {
        var parameters = JsonNode.Parse(json)!.AsObject();
        parameters["sessionId"] = await Session();
        var response = await Call("oumv/verify", parameters);
        return response["result"] ?? throw new InvalidOperationException(response.ToJsonString());
    }

    [Theory]
    [InlineData("SELECT 1; DROP TABLE t")]
    [InlineData("SELECT 1--1; DROP TABLE t")] // MySQL: `--` without a space is arithmetic
    [InlineData("SELECT \"a\\\"\" ; DROP TABLE t -- \"")] // MySQL: backslash escapes in double quotes
    [InlineData("SELECT 1 -- x\r; DROP TABLE t")] // PostgreSQL: CR ends a line comment
    [InlineData("SELECT 1 AS [']; DROP TABLE t; --']")] // SQLite / SQL Server bracket identifiers
    [InlineData("SELECT 1 AS [a]]']; DROP TABLE t; --'")] // SQL Server: ]] is an escaped bracket
    [InlineData("SELECT 1 AS [-- ]; DROP TABLE t")] // comment marker inside a bracket identifier
    [InlineData("SELECT $\u00e9$'$\u00e9$; DROP TABLE t --'")] // PostgreSQL: non-ASCII dollar-quote tag
    [InlineData("SELECT 1 /*M!50000 ; DROP TABLE t */")] // MariaDB executable comment
    [InlineData("SELECT \"pg_read_file\"('/etc/passwd')")] // quoted name hides the function
    [InlineData("SELECT \"set_config\" /* x */ ('a','b',true)")]
    public async Task Ambiguous_sql_is_refused(string sql)
    {
        var response = await Call("oumv/query", new JsonObject { ["sql"] = sql, ["sessionId"] = await Session() });
        Assert.Equal(OumvErrorCode.SecurityViolation, response["error"]!["code"]!.GetValue<int>());
    }

    [Theory]
    [InlineData("SELECT 1;")]
    [InlineData("SELECT ';' AS x")]
    [InlineData("SELECT 'it''s; fine'")]
    [InlineData("SELECT \"a;b\" FROM t WHERE \"b\" IN (1)")]
    [InlineData("SELECT 1 -- it's a note; really\n")]
    [InlineData("SELECT 1 -- windows\r\n FROM t")]
    [InlineData("SELECT 1; -- done")]
    [InlineData("/* a; b */ SELECT 1")]
    [InlineData("SELECT 1 --\n")]
    [InlineData("SELECT ARRAY['a','b'][1]")]
    [InlineData("SELECT 'C:\\dir' AS p")]
    [InlineData("SELECT * FROM t WHERE id = $1")]
    [InlineData("WITH x AS (SELECT 1) SELECT * FROM x")]
    public async Task Ordinary_reads_pass_the_guard(string sql)
    {
        var response = await Call("oumv/query", new JsonObject { ["sql"] = sql, ["sessionId"] = await Session() });
        // No engine is wired here, so the statement is stopped after the guard.
        Assert.Equal(OumvErrorCode.UnsupportedCapability, response["error"]!["code"]!.GetValue<int>());
    }

    private JsonObject Edit(string sessionId, string key)
    {
        const string source = "public static class Value { public static int Number => 41; }\n";
        var path = Path.Combine(_workspace, "target.cs");
        if (!File.Exists(path)) File.WriteAllText(path, source);
        return new JsonObject
        {
            ["path"] = "target.cs",
            ["replacement"] = source.Replace("41", "42"),
            ["expectedVersion"] = SourceEditor.Version(System.Text.Encoding.UTF8.GetBytes(source)),
            ["sessionId"] = sessionId,
            ["idempotencyKey"] = key,
        };
    }

    [Fact]
    public async Task Apply_never_replays_its_own_preview()
    {
        var session = await Session();
        var preview = await Call("oumv/previewEdit", Edit(session, "k"));
        Assert.Equal("PREVIEW", preview["result"]!["status"]!.GetValue<string>());

        var refused = await Call("oumv/applyEdit", Edit(session, "k"));
        Assert.Equal("idempotency_key_reused", refused["error"]?["data"]?["reason"]?.GetValue<string>());
        Assert.Contains("=> 41", File.ReadAllText(Path.Combine(_workspace, "target.cs")));

        var applied = await Call("oumv/applyEdit", Edit(session, "k2"));
        Assert.Equal("APPLIED", applied["result"]!["status"]!.GetValue<string>());
    }

    [Fact]
    public async Task Concurrent_requests_with_one_key_apply_once()
    {
        var session = await Session();
        JsonObject Slow()
        {
            var edit = Edit(session, "same");
            edit["verify"] = new JsonObject { ["target"] = "GET /slow" };
            return edit;
        }

        var first = Call("oumv/applyEdit", Slow());
        while (Volatile.Read(ref _slowCalls) == 0 && !first.IsCompleted) await Task.Delay(5);
        var second = Call("oumv/applyEdit", Slow());
        await Task.Delay(50);
        _gate.SetResult();

        var expected = (await first)["result"]!.ToJsonString();
        Assert.Contains("APPLIED", expected);
        Assert.Equal(expected, (await second)["result"]?.ToJsonString());
        Assert.Equal(1, _slowCalls);
    }

    [Fact]
    public async Task Verify_evaluates_expect_on_steps_and_on_long_bodies()
    {
        var passed = await Verify("""{"target":"GET /a","expect":{"fields":{"total":1}}}""");
        Assert.Equal("passed", passed["assertionStatus"]!.GetValue<string>());

        var steps = await Verify(
            """{"steps":[{"target":"GET /a","expect":{"fields":{"total":2}}},{"target":"GET /b"}]}""");
        Assert.Equal("failed", steps["status"]!.GetValue<string>());
        Assert.Equal("passed", steps["transportStatus"]!.GetValue<string>());
        Assert.Equal("failed", steps["assertionStatus"]!.GetValue<string>());
        Assert.Equal("failed", steps["steps"]![0]!["status"]!.GetValue<string>());
        Assert.Single(steps["steps"]![0]!["assertionMismatches"]!.AsArray());
        Assert.Equal("not_checked", steps["steps"]![1]!["assertionStatus"]!.GetValue<string>());
    }

    [Theory]
    [InlineData("""{"statusCode":200,"sqlInvariants":[{"query":"SELECT 1"}]}""")]
    [InlineData("""{"statusCode":200,"state":{"count":1}}""")]
    public void Assertions_this_runtime_does_not_run_are_not_a_pass(string expect)
    {
        Assert.Equal("not_checked", VerifyExpect.Evaluate(JsonNode.Parse(expect)!.AsObject(), 200, null).Status);
        Assert.Equal("failed", VerifyExpect.Evaluate(JsonNode.Parse(expect)!.AsObject(), 500, null).Status);
    }
}
