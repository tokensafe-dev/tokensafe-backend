using System.Text;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.DependencyInjection;
using TokenSafe.Oumv;
using Xunit;

namespace TokenSafe.Oumv.Tests;

/// <summary>
/// Process environment is global: these tests run alone so no parallel test builds
/// an <see cref="OumvOptions"/> while a token variable is set.
/// </summary>
[CollectionDefinition(Name, DisableParallelization = true)]
public sealed class EnvTokenCollection
{
    public const string Name = "process-environment";
}

/// <summary>
/// §12 session token handed over through the environment, the way
/// <c>tokensafe run-backend</c> launches the app: never on the command line.
/// </summary>
[Collection(EnvTokenCollection.Name)]
public sealed class EnvTokenTests : IDisposable
{
    private const string Handshake =
        "{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"oumv/handshake\",\"params\":{\"protocolVersion\":\"1.10.0\"}}";

    private readonly string _workspace = Directory.CreateTempSubdirectory("oumv-dotnet-envtoken-").FullName;
    private readonly Dictionary<string, string?> _saved = new();

    public EnvTokenTests()
    {
        foreach (var name in OumvOptions.AuthTokenEnvironmentVariables)
        {
            _saved[name] = Environment.GetEnvironmentVariable(name);
            Environment.SetEnvironmentVariable(name, null);
        }
    }

    public void Dispose()
    {
        foreach (var (name, value) in _saved) Environment.SetEnvironmentVariable(name, value);
        try { Directory.Delete(_workspace, recursive: true); } catch { /* best effort */ }
    }

    private OumvMiddleware Middleware(OumvOptions options)
    {
        options.WorkspaceRoot = _workspace;
        options.Version = "test";
        options.EnableDescriptor = false;
        var runtime = new OumvRuntime(options, new SourceEditor(_workspace),
            new EndpointCatalog(new DefaultEndpointDataSource()), NoDbSandbox.Instance,
            new ServiceCollection().BuildServiceProvider(), TimeProvider.System);
        return new OumvMiddleware(_ => Task.CompletedTask, runtime);
    }

    private static async Task<int> Post(OumvMiddleware middleware, string? token)
    {
        var context = new DefaultHttpContext();
        context.Connection.RemoteIpAddress = System.Net.IPAddress.Loopback;
        context.Request.Method = "POST";
        context.Request.Path = "/__oumv/rpc";
        context.Request.Host = new HostString("127.0.0.1:5000");
        context.Request.ContentType = "application/json";
        context.Request.Body = new MemoryStream(Encoding.UTF8.GetBytes(Handshake));
        if (token is not null) context.Request.Headers["X-OUMV-Session-Token"] = token;
        context.Response.Body = new MemoryStream();
        await middleware.InvokeAsync(context);
        return context.Response.StatusCode;
    }

    [Fact]
    public async Task Env_token_is_the_default_and_is_enforced()
    {
        Environment.SetEnvironmentVariable("TOKENSAFE_OUMV_AUTH_TOKEN", "env-token");
        var options = new OumvOptions();
        Assert.Equal("env-token", options.AuthToken);

        var middleware = Middleware(options);
        Assert.Equal(401, await Post(middleware, token: null));
        Assert.Equal(401, await Post(middleware, token: "wrong"));
        Assert.Equal(200, await Post(middleware, token: "env-token"));
    }

    [Fact]
    public void Oumv_token_is_the_fallback_variable()
    {
        Environment.SetEnvironmentVariable("OUMV_TOKEN", "php-style");
        Assert.Equal("php-style", new OumvOptions().AuthToken);

        Environment.SetEnvironmentVariable("TOKENSAFE_OUMV_AUTH_TOKEN", "primary");
        Assert.Equal("primary", new OumvOptions().AuthToken);

        Environment.SetEnvironmentVariable("TOKENSAFE_OUMV_AUTH_TOKEN", "  ");
        Assert.Equal("php-style", new OumvOptions().AuthToken);
    }

    [Fact]
    public async Task A_value_set_in_code_wins_over_the_environment()
    {
        Environment.SetEnvironmentVariable("TOKENSAFE_OUMV_AUTH_TOKEN", "env-token");
        var options = new OumvOptions { AuthToken = "code-token" };
        Assert.Equal("code-token", options.AuthToken);

        var middleware = Middleware(options);
        Assert.Equal(401, await Post(middleware, token: "env-token"));
        Assert.Equal(200, await Post(middleware, token: "code-token"));
    }

    [Fact]
    public async Task Without_env_the_loopback_development_allowance_is_kept()
    {
        var options = new OumvOptions();
        Assert.Null(options.AuthToken);
        Assert.Equal(200, await Post(Middleware(options), token: null));
    }
}
