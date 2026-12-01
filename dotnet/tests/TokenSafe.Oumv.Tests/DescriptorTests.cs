using System.Security.Cryptography;
using System.Text;
using System.Text.Json.Nodes;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using TokenSafe.Oumv;
using Xunit;

namespace TokenSafe.Oumv.Tests;

/// <summary>Spec §9.2: the discovery registry must be honest, merge-safe and removable.</summary>
public sealed class DescriptorTests : IDisposable
{
    private readonly string _workspace = Directory.CreateTempSubdirectory("oumv-descriptor-ws-").FullName;
    private readonly string _home = Directory.CreateTempSubdirectory("oumv-descriptor-home-").FullName;

    public void Dispose()
    {
        try { Directory.Delete(_workspace, recursive: true); } catch { }
        try { Directory.Delete(_home, recursive: true); } catch { }
    }

    private static string ExpectedHash(string canonical)
    {
        var digest = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(canonical)))
            .ToLowerInvariant()[..16];
        return digest;
    }

    [Fact]
    public void DescriptorPathHashesTheRealPath()
    {
        var target = Path.Combine(_workspace, "app");
        Directory.CreateDirectory(target);
        var link = Path.Combine(_workspace, "alias");
        Directory.CreateSymbolicLink(link, target);

        var realTarget = OumvDescriptorRegistry.RealPath(target);
        Assert.Equal(realTarget, OumvDescriptorRegistry.RealPath(link));
        Assert.Equal(
            Path.Combine(_home, "runtimes", ExpectedHash(realTarget) + ".json"),
            OumvDescriptorRegistry.DescriptorPath(link, _home));
    }

    [Fact]
    public void WriteMergesTheFrontendEntryAndDeleteKeepsIt()
    {
        var path = OumvDescriptorRegistry.DescriptorPath(_workspace, _home);
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        File.WriteAllText(path, """
            {
              "frontend": { "type": "frontend", "name": "vite", "url": "http://127.0.0.1:5173/__oumv/rpc" },
              "workspaceRoot": "/old",
              "custom": { "keep": true }
            }
            """);

        var written = OumvDescriptorRegistry.Write(
            _workspace,
            new OumvOptions { Version = "9.9.9", AuthToken = "token-1" },
            "http://127.0.0.1:5000/__oumv/rpc",
            _home);

        Assert.Equal(path, written);
        var registry = JsonNode.Parse(File.ReadAllText(path))!.AsObject();
        Assert.NotNull(registry["frontend"]);
        Assert.True(registry["custom"]!["keep"]!.GetValue<bool>());
        Assert.Equal("backend", registry["backend"]!["type"]!.GetValue<string>());
        Assert.Equal("9.9.9", registry["backend"]!["version"]!.GetValue<string>());
        Assert.Equal("token-1", registry["backend"]!["sessionToken"]!.GetValue<string>());
        Assert.Equal(OumvDescriptorRegistry.RealPath(_workspace), registry["backend"]!["workspace"]!.GetValue<string>());
        Assert.Equal(Environment.ProcessId, registry["pid"]!.GetValue<int>());
        if (!OperatingSystem.IsWindows())
        {
            var mode = File.GetUnixFileMode(path);
            Assert.Equal(UnixFileMode.UserRead | UnixFileMode.UserWrite, mode);
        }

        OumvDescriptorRegistry.Delete(_workspace, _home);
        Assert.True(File.Exists(path));
        var afterDelete = JsonNode.Parse(File.ReadAllText(path))!.AsObject();
        Assert.NotNull(afterDelete["frontend"]);
        Assert.Null(afterDelete["backend"]);
    }

    [Fact]
    public void DeleteRemovesTheFileWhenNothingElseIsRegistered()
    {
        OumvDescriptorRegistry.Write(
            _workspace,
            new OumvOptions { Version = "1.0.0" },
            "http://127.0.0.1:5000/__oumv/rpc",
            _home);
        var path = OumvDescriptorRegistry.DescriptorPath(_workspace, _home);
        Assert.True(File.Exists(path));

        OumvDescriptorRegistry.Delete(_workspace, _home);
        Assert.False(File.Exists(path));
    }

    [Fact]
    public void WriteToleratesACorruptRegistry()
    {
        var path = OumvDescriptorRegistry.DescriptorPath(_workspace, _home);
        Directory.CreateDirectory(Path.GetDirectoryName(path)!);
        File.WriteAllText(path, "{not json");

        OumvDescriptorRegistry.Write(
            _workspace,
            new OumvOptions { Version = "1.0.0" },
            "http://127.0.0.1:5000/__oumv/rpc",
            _home);

        var registry = JsonNode.Parse(File.ReadAllText(path))!.AsObject();
        Assert.NotNull(registry["backend"]);
    }

    [Fact]
    public async Task UseTokensafeWritesTheBoundPortAndRemovesItOnStop()
    {
        // P0-5: the adapter mounts (and writes a descriptor) only outside production
        // unless a token is configured, so the default "Production" name would 404.
        var builder = WebApplication.CreateBuilder(new WebApplicationOptions { EnvironmentName = "Development" });
        builder.WebHost.UseUrls("http://127.0.0.1:0");
        builder.Services.AddRouting();
        builder.Services.AddTokensafe(options =>
        {
            options.WorkspaceRoot = _workspace;
            options.DescriptorHome = _home;
            options.Version = "test";
        });

        var app = builder.Build();
        app.UseTokensafe();

        var path = OumvDescriptorRegistry.DescriptorPath(_workspace, _home);
        await app.StartAsync();
        try
        {
            Assert.True(File.Exists(path), "the descriptor must exist once the server is listening");
            var registry = JsonNode.Parse(File.ReadAllText(path))!.AsObject();
            var url = registry["backend"]!["url"]!.GetValue<string>();
            Assert.StartsWith("http://127.0.0.1:", url);
            Assert.EndsWith("/__oumv/rpc", url);
            Assert.DoesNotContain(":0/", url);
            Assert.Equal("test", registry["backend"]!["version"]!.GetValue<string>());
        }
        finally
        {
            await app.StopAsync();
            await app.DisposeAsync();
        }

        Assert.False(File.Exists(path), "the descriptor must be removed on shutdown");
    }
}
