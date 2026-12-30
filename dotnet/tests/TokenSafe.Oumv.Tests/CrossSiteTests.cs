using System.Text;
using System.Text.Json.Nodes;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.DependencyInjection;
using TokenSafe.Oumv;
using Xunit;

namespace TokenSafe.Oumv.Tests;

/// <summary>
/// Cross-site guard on every binding: Origin allowlist, DNS-rebinding Host check and
/// reflected CORS (never <c>*</c>). Drives <see cref="OumvMiddleware"/> directly.
/// </summary>
public sealed class CrossSiteTests : IDisposable
{
    private const string AllowedOrigin = "https://allowed.example.test";
    private const string Token = "selftest-token";
    private const string Handshake =
        "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"oumv/handshake\",\"params\":{\"protocolVersion\":\"1.10.0\"}}";

    private readonly string _workspace = Directory.CreateTempSubdirectory("oumv-dotnet-xsite-").FullName;

    public void Dispose()
    {
        try { Directory.Delete(_workspace, recursive: true); } catch { /* best effort */ }
    }

    private OumvMiddleware Middleware(string? token = null)
    {
        var options = new OumvOptions
        {
            WorkspaceRoot = _workspace,
            Version = "test",
            EnableDescriptor = false,
            AuthToken = token,
            AllowedOrigins = { AllowedOrigin },
            AllowedHosts = { "dev.example.test" },
        };
        var runtime = new OumvRuntime(options, new SourceEditor(_workspace),
            new EndpointCatalog(new DefaultEndpointDataSource()), NoDbSandbox.Instance,
            new ServiceCollection().BuildServiceProvider(), TimeProvider.System);
        return new OumvMiddleware(_ => Task.CompletedTask, runtime);
    }

    private async Task<HttpContext> Send(string method, string? origin = null, string host = "127.0.0.1:5000",
        string? token = null, string? tokenServer = null, string path = "/__oumv/rpc")
    {
        var context = new DefaultHttpContext();
        context.Connection.RemoteIpAddress = System.Net.IPAddress.Loopback;
        context.Request.Method = method;
        context.Request.Path = path;
        context.Request.Host = new HostString(host);
        if (origin is not null) context.Request.Headers.Origin = origin;
        if (token is not null) context.Request.Headers["X-OUMV-Session-Token"] = token;
        if (method == "POST")
        {
            context.Request.ContentType = "application/json";
            context.Request.Body = new MemoryStream(Encoding.UTF8.GetBytes(Handshake));
        }
        if (method == "OPTIONS") context.Request.Headers.AccessControlRequestMethod = "POST";
        context.Response.Body = new MemoryStream();
        await Middleware(tokenServer).InvokeAsync(context);
        return context;
    }

    private static string? Acao(HttpContext context) =>
        context.Response.Headers.TryGetValue("Access-Control-Allow-Origin", out var value) ? value.ToString() : null;

    private static string? Reason(HttpContext context)
    {
        context.Response.Body.Position = 0;
        var text = new StreamReader(context.Response.Body).ReadToEnd();
        return JsonNode.Parse(text)?["error"]?["data"]?["reason"]?.GetValue<string>();
    }

    [Fact]
    public async Task Foreign_origin_is_refused_on_post_and_preflight_without_cors()
    {
        var post = await Send("POST", origin: "https://evil.example");
        Assert.Equal(403, post.Response.StatusCode);
        Assert.Null(Acao(post));
        Assert.Equal("origin_not_allowed", Reason(post));

        var preflight = await Send("OPTIONS", origin: "https://evil.example");
        Assert.Equal(403, preflight.Response.StatusCode);
        Assert.Null(Acao(preflight));

        var events = await Send("GET", origin: "https://evil.example", path: "/__oumv/events");
        Assert.Equal(403, events.Response.StatusCode);
    }

    [Theory]
    [InlineData("null")]
    [InlineData("http://localhost.evil.example")]
    [InlineData("file://")]
    [InlineData("http://localhost:5173/path")]
    public async Task Null_and_lookalike_origins_are_refused(string origin)
    {
        var post = await Send("POST", origin: origin);
        Assert.Equal(403, post.Response.StatusCode);
        Assert.Null(Acao(post));
    }

    [Theory]
    [InlineData("http://localhost:5173")]
    [InlineData("http://127.0.0.1:3000")]
    [InlineData("https://app.localhost")]
    [InlineData("http://[::1]:8080")]
    public async Task Loopback_origin_is_accepted_and_reflected(string origin)
    {
        var post = await Send("POST", origin: origin);
        Assert.Equal(200, post.Response.StatusCode);
        Assert.Equal(origin, Acao(post));
        Assert.Equal("Origin", post.Response.Headers.Vary.ToString());

        var preflight = await Send("OPTIONS", origin: origin);
        Assert.Equal(204, preflight.Response.StatusCode);
        Assert.Equal(origin, Acao(preflight));
        Assert.Contains("X-OUMV-Auth-Token", preflight.Response.Headers["Access-Control-Allow-Headers"].ToString());
    }

    [Fact]
    public async Task No_origin_is_accepted_without_cors_headers()
    {
        var post = await Send("POST");
        Assert.Equal(200, post.Response.StatusCode);
        Assert.Null(Acao(post));
    }

    [Fact]
    public async Task Allowlisted_origin_is_accepted_and_reflected()
    {
        var post = await Send("POST", origin: AllowedOrigin);
        Assert.Equal(200, post.Response.StatusCode);
        Assert.Equal(AllowedOrigin, Acao(post));
        var preflight = await Send("OPTIONS", origin: AllowedOrigin);
        Assert.Equal(204, preflight.Response.StatusCode);
    }

    [Fact]
    public async Task Rebound_host_is_refused_without_a_token_and_accepted_with_one()
    {
        var rebound = await Send("POST", host: "evil.example");
        Assert.Equal(403, rebound.Response.StatusCode);
        Assert.Equal("host_not_allowed", Reason(rebound));

        var reboundEvents = await Send("GET", host: "evil.example", path: "/__oumv/events");
        Assert.Equal(403, reboundEvents.Response.StatusCode);

        Assert.Equal(200, (await Send("POST", host: "dev.example.test:5000")).Response.StatusCode);
        Assert.Equal(200, (await Send("POST", host: "localhost:5000")).Response.StatusCode);
        Assert.Equal(200, (await Send("POST", host: "[::1]:5000")).Response.StatusCode);

        var withToken = await Send("POST", host: "evil.example", token: Token, tokenServer: Token);
        Assert.Equal(200, withToken.Response.StatusCode);
        var missingToken = await Send("POST", host: "evil.example", tokenServer: Token);
        Assert.Equal(401, missingToken.Response.StatusCode);
        var foreignWithToken = await Send("POST", origin: "https://evil.example", token: Token, tokenServer: Token);
        Assert.Equal(403, foreignWithToken.Response.StatusCode);

        var emptyHost = await Send("POST", host: string.Empty);
        Assert.Equal(403, emptyHost.Response.StatusCode);
        Assert.Equal("host_not_allowed", Reason(emptyHost));
    }

    [Fact]
    public void Environment_style_lists_are_split_and_trimmed()
    {
        Assert.Equal(new[] { "https://a.test", "http://b.test:8080" },
            OumvCrossSiteGuard.Split(" https://a.test/ , ,http://b.test:8080").ToArray());
        Assert.True(OumvCrossSiteGuard.IsLoopbackName("127.10.0.1"));
        Assert.False(OumvCrossSiteGuard.IsLoopbackName("128.0.0.1"));
        Assert.False(OumvCrossSiteGuard.IsLoopbackName("127.0.0.256"));
    }
}
