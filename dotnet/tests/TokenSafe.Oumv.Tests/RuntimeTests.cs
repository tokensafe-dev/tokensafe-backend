using System.Text.Json.Nodes;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Routing;
using Microsoft.AspNetCore.Routing.Patterns;
using Microsoft.EntityFrameworkCore;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Primitives;
using TokenSafe.Oumv;
using Xunit;

namespace TokenSafe.Oumv.Tests;

/// <summary>
/// Direct contract tests for the pieces certification alone cannot isolate:
/// guard order, atomic staging, the jail, session expiry and EF discovery.
/// </summary>
public sealed class RuntimeTests : IDisposable
{
    private readonly string _workspace = Directory.CreateTempSubdirectory("oumv-dotnet-tests-").FullName;
    private readonly FakeTime _time = new();
    private readonly OumvRuntime _runtime;

    public RuntimeTests()
    {
        var services = new ServiceCollection().BuildServiceProvider();
        _runtime = new OumvRuntime(
            new OumvOptions { WorkspaceRoot = _workspace, Version = "test" },
            new SourceEditor(_workspace),
            new EndpointCatalog(new EmptyEndpointDataSource()),
            NoDbSandbox.Instance,
            services,
            _time);
    }

    public void Dispose()
    {
        try { Directory.Delete(_workspace, recursive: true); } catch { /* best effort */ }
    }

    private string Write(string name, string content)
    {
        var path = Path.Combine(_workspace, name);
        File.WriteAllText(path, content);
        return path;
    }

    private async Task<JsonNode?> Call(string method, JsonObject parameters)
    {
        // Wire 1.11.0: a metered runtime requires a handshake session on every call.
        if (method != "oumv/handshake" && method != "oumv/disconnect" && parameters["sessionId"] is null)
        {
            var session = await _runtime.HandleAsync(new JsonObject
            {
                ["jsonrpc"] = "2.0",
                ["id"] = "session",
                ["method"] = "oumv/handshake",
                ["params"] = new JsonObject(),
            });
            var sessionId = session?["result"]?["sessionId"]?.GetValue<string>();
            if (!string.IsNullOrEmpty(sessionId)) parameters["sessionId"] = sessionId;
        }
        var request = new JsonObject
        {
            ["jsonrpc"] = "2.0",
            ["id"] = 1,
            ["method"] = method,
            ["params"] = parameters,
        };
        var response = await _runtime.HandleAsync(request);
        return response;
    }

    private static int ErrorCode(JsonNode? response) =>
        response?["error"]?["code"]?.GetValue<int>() ?? 0;

    /// <summary>
    /// Spec §8.5: a read-only deployment removes the writing methods from the registry
    /// instead of refusing them, so the answer is -32601 and not -32007.
    /// </summary>
    [Fact]
    public async Task Read_only_deployment_does_not_register_writing_methods()
    {
        var runtime = new OumvRuntime(
            new OumvOptions { WorkspaceRoot = _workspace, Version = "test", ReadOnly = true },
            new SourceEditor(_workspace),
            new EndpointCatalog(new EmptyEndpointDataSource()),
            NoDbSandbox.Instance,
            new ServiceCollection().BuildServiceProvider(),
            _time);

        async Task<JsonNode?> Send(string method, JsonObject parameters)
        {
            // Wire 1.11.0: a metered runtime requires a handshake session on every call.
            if (method != "oumv/handshake" && method != "oumv/disconnect" && parameters["sessionId"] is null)
            {
                var session = await runtime.HandleAsync(new JsonObject
                {
                    ["jsonrpc"] = "2.0",
                    ["id"] = "session",
                    ["method"] = "oumv/handshake",
                    ["params"] = new JsonObject(),
                });
                var sessionId = session?["result"]?["sessionId"]?.GetValue<string>();
                if (!string.IsNullOrEmpty(sessionId)) parameters["sessionId"] = sessionId;
            }
            return await runtime.HandleAsync(new JsonObject
            {
                ["jsonrpc"] = "2.0",
                ["id"] = 1,
                ["method"] = method,
                ["params"] = parameters,
            });
        }

        var handshake = await Send("oumv/handshake", new JsonObject { ["protocolVersion"] = "1.6.0" });
        var capabilities = handshake!["result"]!["capabilities"]!;
        Assert.True(capabilities["readOnly"]!.GetValue<bool>());
        Assert.Null(capabilities["mutate"]);
        Assert.Null(capabilities["verify"]);

        foreach (var (method, parameters) in new (string, JsonObject)[]
        {
            ("oumv/applyEdit", new JsonObject { ["path"] = "app.cs", ["replacement"] = "x" }),
            ("oumv/previewEdit", new JsonObject { ["path"] = "app.cs", ["replacement"] = "x" }),
            ("oumv/verify", new JsonObject { ["target"] = "GET /" }),
            ("oumv/build", new JsonObject { ["command"] = "echo ok" }),
        })
        {
            // A stale session must not turn absence into -32011: the registry is first.
            var response = await Send(method, new JsonObject { ["sessionId"] = "sess-unknown", ["path"] = "app.cs" });
            var exact = await Send(method, parameters);
            Assert.Equal(-32601, ErrorCode(exact));
            Assert.Equal(-32601, ErrorCode(response));
        }

        var observe = await Send("oumv/observe", new JsonObject { ["level"] = "L0" });
        Assert.Null(observe!["error"]);
        var source = await Send("oumv/getSource", new JsonObject { ["path"] = "definitely-not-here.cs" });
        Assert.NotEqual(-32601, ErrorCode(source));
    }

    /// <summary>Spec §4.5: no advertised sandbox means -32006, never an unsandboxed verify.</summary>
    [Fact]
    public async Task Sandbox_request_without_an_advertised_capability_is_refused()
    {
        var response = await Call("oumv/verify", new JsonObject
        {
            ["target"] = "GET /api/items",
            ["sandbox"] = new JsonObject { ["mode"] = "rollback" },
        });
        Assert.Equal(-32006, ErrorCode(response));
        Assert.Equal("capability_not_advertised", response?["error"]?["data"]?["reason"]?.GetValue<string>());
    }

    [Fact]
    public async Task Observe_and_understand_honour_the_ifVersion_freshness_handshake()
    {
        Write("app.cs", "class A {}\n");
        var handshake = await Call("oumv/handshake", new JsonObject { ["protocolVersion"] = "1.6.0" });
        var sessionId = handshake!["result"]!["sessionId"]!.GetValue<string>();

        var observed = await Call("oumv/observe", new JsonObject { ["level"] = "L0", ["sessionId"] = sessionId });
        var digest = observed!["result"]!["workspaceVersion"]!.GetValue<string>();
        Assert.StartsWith("sha256:", digest);
        Assert.Equal(71, digest.Length);

        // Match: the cached copy is still fresh, so the answer is the short envelope.
        var shortAnswer = await Call("oumv/observe",
            new JsonObject { ["level"] = "L1", ["sessionId"] = sessionId, ["ifVersion"] = digest });
        Assert.True(shortAnswer!["result"]!["unchanged"]!.GetValue<bool>());
        Assert.Equal(digest, shortAnswer["result"]!["workspaceVersion"]!.GetValue<string>());
        Assert.Null(shortAnswer["result"]!["data"]);

        // Any touched file invalidates the caller's token with -32010.
        Write("touched.cs", "class B {}\n");
        var fresh = await Call("oumv/observe", new JsonObject { ["level"] = "L0", ["sessionId"] = sessionId });
        var freshDigest = fresh!["result"]!["workspaceVersion"]!.GetValue<string>();
        Assert.NotEqual(digest, freshDigest);

        var stale = await Call("oumv/observe",
            new JsonObject { ["level"] = "L0", ["sessionId"] = sessionId, ["ifVersion"] = digest });
        Assert.Equal(-32010, ErrorCode(stale));
        Assert.Equal("stale_version", stale!["error"]!["data"]!["reason"]!.GetValue<string>());
        Assert.Equal(freshDigest, stale["error"]!["data"]!["current"]!.GetValue<string>());

        var understood = await Call("oumv/understand",
            new JsonObject { ["query"] = "causality", ["target"] = "GET /x", ["sessionId"] = sessionId });
        Assert.Equal(freshDigest, understood!["result"]!["workspaceVersion"]!.GetValue<string>());
        var understoodShort = await Call("oumv/understand",
            new JsonObject { ["query"] = "causality", ["sessionId"] = sessionId, ["ifVersion"] = freshDigest });
        Assert.True(understoodShort!["result"]!["unchanged"]!.GetValue<bool>());
    }

    [Fact]
    public async Task Handshake_echoes_granted_ttl_and_rejects_a_foreign_major()
    {
        var ok = await Call("oumv/handshake", new JsonObject { ["protocolVersion"] = "1.5.0", ["sessionTtlSeconds"] = 1 });
        Assert.Equal(1, ok!["result"]!["ttlSeconds"]!.GetValue<int>());
        Assert.StartsWith("sess-", ok["result"]!["sessionId"]!.GetValue<string>());

        var bad = await Call("oumv/handshake", new JsonObject { ["protocolVersion"] = "9.9.9" });
        Assert.Equal(OumvErrorCode.UnsupportedCapability, ErrorCode(bad));
    }

    [Fact]
    public async Task Session_expires_after_the_granted_ttl()
    {
        var handshake = await Call("oumv/handshake", new JsonObject { ["sessionTtlSeconds"] = 1 });
        var sessionId = handshake!["result"]!["sessionId"]!.GetValue<string>();

        var live = await Call("oumv/observe", new JsonObject { ["level"] = "L0", ["sessionId"] = sessionId });
        Assert.Null(live!["error"]);

        _time.Advance(TimeSpan.FromSeconds(2));
        var expired = await Call("oumv/observe", new JsonObject { ["level"] = "L0", ["sessionId"] = sessionId });
        Assert.Equal(OumvErrorCode.ValidationFailed, ErrorCode(expired));
        Assert.Equal("session_expired", expired!["error"]!["data"]!["reason"]!.GetValue<string>());
    }

    [Fact]
    public async Task Path_jail_rejects_traversal_and_outside_roots()
    {
        Write("inside.cs", "public static class Inside { }\n");
        var traversal = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "../outside.cs",
            ["replacement"] = "x",
            ["expectedVersion"] = "sha256:" + new string('0', 64),
        });
        Assert.Equal(OumvErrorCode.SecurityViolation, ErrorCode(traversal));

        var absolute = await Call("oumv/getSource", new JsonObject { ["path"] = "/etc/hosts" });
        Assert.Equal(OumvErrorCode.SecurityViolation, ErrorCode(absolute));
    }

    [Fact]
    public async Task Replace_checks_syntax_before_occ()
    {
        // §4.3 guard order: syntax pre-flight is guard 3, the OCC match guard 5.
        Write("target.cs", "public static class Value { public static int Number => 41; }\n");
        var stale = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "target.cs",
            ["replacement"] = "not valid csharp (",
            ["expectedVersion"] = "sha256:" + new string('0', 64),
        });
        Assert.Equal(OumvErrorCode.SyntaxError, ErrorCode(stale));

        var missing = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "target.cs",
            ["replacement"] = "public static class Value { }\n",
        });
        Assert.Equal(OumvErrorCode.ValidationFailed, ErrorCode(missing));
    }

    [Theory]
    [InlineData("Production", null, null, false)]
    [InlineData("Production", "session-secret", null, true)]
    [InlineData("Staging", null, null, false)]
    [InlineData("Development", null, null, true)]
    [InlineData("Development", null, "false", false)]
    public void Deployment_gate_requires_a_token_outside_development(
        string environment, string? token, string? enabledFlag, bool enabled)
    {
        // P0-5: production/staging without a token mounts nothing; the token is the
        // one credential that makes a non-development deployment safe.
        Assert.Equal(enabled, OumvDeploymentGate.Enabled(environment, token, enabledFlag));
    }

    [Theory]
    [InlineData("prod")]
    [InlineData("stage")]
    [InlineData("")]
    [InlineData(null)]
    public void Deployment_gate_fails_closed_on_unknown_or_absent_tier(string? environment)
    {
        Assert.False(OumvDeploymentGate.Enabled(environment, null, null));
    }

    [Fact]
    public void Deployment_gate_honours_the_launcher_marker_only_without_an_explicit_tier()
    {
        var previousMarker = Environment.GetEnvironmentVariable("TOKENSAFE_OUMV_AUTOMOUNT");
        var previousTier = Environment.GetEnvironmentVariable("ASPNETCORE_ENVIRONMENT");
        try
        {
            Environment.SetEnvironmentVariable("TOKENSAFE_OUMV_AUTOMOUNT", "1");
            Environment.SetEnvironmentVariable("ASPNETCORE_ENVIRONMENT", null);
            Assert.True(OumvDeploymentGate.Enabled("Production", null, null));
            Assert.False(OumvDeploymentGate.Enabled("Production", null, "false"));

            // An explicit production tier always wins over the marker.
            Environment.SetEnvironmentVariable("ASPNETCORE_ENVIRONMENT", "Production");
            Assert.False(OumvDeploymentGate.Enabled("Production", null, null));
        }
        finally
        {
            Environment.SetEnvironmentVariable("TOKENSAFE_OUMV_AUTOMOUNT", previousMarker);
            Environment.SetEnvironmentVariable("ASPNETCORE_ENVIRONMENT", previousTier);
        }
    }

    [Fact]
    public void Jail_refuses_credentials_and_symlinked_directories()
    {
        Write(".env", "SECRET=1\n");
        var editor = new SourceEditor(_workspace);

        var credential = Assert.Throws<OumvException>(() => editor.Resolve(".env"));
        Assert.Equal(OumvErrorCode.SecurityViolation, credential.Code);

        // The whole golden credential set, not only `.env`.
        foreach (var name in new[]
                 {
                     ".npmrc", ".pypirc", "credentials.json", "cert.pem", "signing.key",
                     "secrets.yml", "secrets.yaml", ".git/config", ".tokensafe/keys/wire.pem",
                 })
        {
            var refused = Assert.Throws<OumvException>(() => editor.Resolve(name));
            Assert.Equal(OumvErrorCode.SecurityViolation, refused.Code);
        }

        var outside = Directory.CreateTempSubdirectory("oumv-outside-");
        try
        {
            Directory.CreateSymbolicLink(Path.Combine(_workspace, "escape"), outside.FullName);
            Assert.Throws<OumvException>(() => editor.Resolve("escape/new.cs"));
            Assert.Throws<OumvException>(() => editor.Resolve("escape/missing/new.cs"));
            Assert.False(File.Exists(Path.Combine(outside.FullName, "new.cs")));

            // A dangling link is resolved to its target, not re-appended lexically.
            File.CreateSymbolicLink(Path.Combine(_workspace, "dangling"), Path.Combine(outside.FullName, "missing.cs"));
            Assert.Throws<OumvException>(() => editor.Resolve("dangling"));
            Assert.Throws<OumvException>(() => editor.Resolve("dangling/new.cs"));
            Assert.False(File.Exists(Path.Combine(outside.FullName, "missing.cs")));

            // A symlink whose target is a credential file is judged on the target.
            File.CreateSymbolicLink(Path.Combine(_workspace, "alias.txt"), Path.Combine(_workspace, ".env"));
            Assert.Throws<OumvException>(() => editor.Resolve("alias.txt"));
        }
        finally
        {
            outside.Delete(recursive: true);
        }
    }

    [Fact]
    public async Task Build_refuses_a_command_outside_the_allowlist()
    {
        Write("build_target.txt", "x");

        var refused = await Call("oumv/build", new JsonObject { ["command"] = "sh -c echo pwned" });
        Assert.Equal(OumvErrorCode.SecurityViolation, ErrorCode(refused));
        Assert.Equal("build_command_not_allowed",
            refused!["error"]!["data"]!["reason"]!.GetValue<string>());

        // The side-effect-free baseline still reports a failed build honestly.
        var baseline = await Call("oumv/build", new JsonObject { ["command"] = "false" });
        Assert.Equal("failed", baseline!["result"]!["status"]!.GetValue<string>());

        // Repo-local .tokensafe/oumv.json is ignored by default unless explicitly opted in.
        Directory.CreateDirectory(Path.Combine(_workspace, ".tokensafe"));
        File.WriteAllText(
            Path.Combine(_workspace, ".tokensafe", "oumv.json"),
            "{\"build\":{\"allowlist\":[\"echo allowed\"]}}");
        var unopted = await Call("oumv/build", new JsonObject { ["command"] = "echo allowed" });
        Assert.Equal(-32003, unopted!["error"]!["code"]!.GetValue<int>());

        var prevOptIn = Environment.GetEnvironmentVariable("TOKENSAFE_OUMV_ALLOW_REPO_BUILD");
        Environment.SetEnvironmentVariable("TOKENSAFE_OUMV_ALLOW_REPO_BUILD", "1");
        try
        {
            var allowed = await Call("oumv/build", new JsonObject { ["command"] = "echo allowed" });
            Assert.Equal("passed", allowed!["result"]!["status"]!.GetValue<string>());
        }
        finally
        {
            Environment.SetEnvironmentVariable("TOKENSAFE_OUMV_ALLOW_REPO_BUILD", prevOptIn);
        }
    }

    [Fact]
    public async Task Scoped_edit_without_mode_is_refused_before_writing()
    {
        // P0: mode defaulted to replace, so a symbol edit wrote the fragment as the file.
        var path = Write("symbol_target.cs", "public static class Value { public static int Number() => 41; }\n");
        var before = File.ReadAllText(path);
        foreach (var mode in new string?[] { null, "replace" })
        {
            var parameters = new JsonObject
            {
                ["path"] = "symbol_target.cs",
                ["symbol"] = "Number",
                ["replacement"] = "public static class Value { public static int Number() => 42; }\n",
                ["expectedVersion"] = SourceEditor.Version(File.ReadAllBytes(path)),
            };
            if (mode is not null) parameters["mode"] = mode;
            var response = await Call("oumv/applyEdit", parameters);
            Assert.Equal(OumvErrorCode.InvalidParams, ErrorCode(response));
            Assert.Equal("mode_required_with_symbol", response!["error"]!["data"]!["reason"]!.GetValue<string>());
        }

        var preview = await Call("oumv/previewEdit", new JsonObject
        {
            ["path"] = "symbol_target.cs",
            ["symbol"] = "Number",
            ["replacement"] = "public static class Value { }\n",
        });
        Assert.Equal(OumvErrorCode.InvalidParams, ErrorCode(preview));

        var batch = await Call("oumv/applyEdit", new JsonObject
        {
            ["edits"] = new JsonArray
            {
                new JsonObject
                {
                    ["path"] = "symbol_target.cs",
                    ["symbol"] = "Number",
                    ["replacement"] = "public static class Value { }\n",
                },
            },
        });
        Assert.Equal(OumvErrorCode.InvalidParams, ErrorCode(batch));
        Assert.Equal(before, File.ReadAllText(path));
    }

    [Fact]
    public async Task ApplyEdit_replays_the_first_result_for_the_same_idempotency_key()
    {
        Write("target.cs", "public static class Value { public static int Number => 41; }\n");
        var handshake = await Call("oumv/handshake", new JsonObject { ["protocolVersion"] = "1.6.0" });
        var sessionId = handshake!["result"]!["sessionId"]!.GetValue<string>();
        Assert.True(handshake["result"]!["capabilities"]!["sessions"]!["idempotency"]!.GetValue<bool>());
        var originalVersion = SourceEditor.Version(File.ReadAllBytes(Path.Combine(_workspace, "target.cs")));

        var first = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "target.cs",
            ["replacement"] = "public static class Value { public static int Number => 42; }\n",
            ["expectedVersion"] = originalVersion,
            ["sessionId"] = sessionId,
            ["idempotencyKey"] = "edit-1",
        });
        var newVersion = first!["result"]!["newVersion"]!.GetValue<string>();
        Assert.Equal("APPLIED", first["result"]!["status"]!.GetValue<string>());

        // The retry carries the now-stale token and identical params (a new
        // requestId is correlation, not intent): the first result comes back
        // verbatim instead of a second write or a -32001.
        var replay = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "target.cs",
            ["replacement"] = "public static class Value { public static int Number => 42; }\n",
            ["expectedVersion"] = originalVersion,
            ["sessionId"] = sessionId,
            ["idempotencyKey"] = "edit-1",
            ["requestId"] = "retry-request-id",
        });
        Assert.Equal(0, ErrorCode(replay));
        Assert.Equal(newVersion, replay!["result"]!["newVersion"]!.GetValue<string>());
        Assert.Contains("=> 42", File.ReadAllText(Path.Combine(_workspace, "target.cs")));

        // A reused key with different params is -32001 idempotency_key_reused.
        var reused = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "target.cs",
            ["replacement"] = "public static class Value { public static int Number => 43; }\n",
            ["expectedVersion"] = originalVersion,
            ["sessionId"] = sessionId,
            ["idempotencyKey"] = "edit-1",
        });
        Assert.Equal(OumvErrorCode.ConflictDetected, ErrorCode(reused));
        Assert.Equal("idempotency_key_reused", reused!["error"]!["data"]!["reason"]!.GetValue<string>());

        // Without a key the same retry keeps plain OCC semantics.
        var plain = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "target.cs",
            ["replacement"] = "public static class Value { public static int Number => 44; }\n",
            ["expectedVersion"] = originalVersion,
            ["sessionId"] = sessionId,
        });
        Assert.Equal(OumvErrorCode.ConflictDetected, ErrorCode(plain));
    }

    [Fact]
    public async Task PreviewEdit_replays_the_first_result_for_the_same_idempotency_key()
    {
        Write("preview.cs", "public static class Preview { public static int Number => 1; }\n");
        var handshake = await Call("oumv/handshake", new JsonObject { ["protocolVersion"] = "1.6.0" });
        var sessionId = handshake!["result"]!["sessionId"]!.GetValue<string>();
        var version = SourceEditor.Version(File.ReadAllBytes(Path.Combine(_workspace, "preview.cs")));

        var first = await Call("oumv/previewEdit", new JsonObject
        {
            ["path"] = "preview.cs",
            ["replacement"] = "public static class Preview { public static int Number => 2; }\n",
            ["expectedVersion"] = version,
            ["sessionId"] = sessionId,
            ["idempotencyKey"] = "preview-1",
        });
        // Same key, identical params: replay; a new requestId is allowed.
        var replay = await Call("oumv/previewEdit", new JsonObject
        {
            ["path"] = "preview.cs",
            ["replacement"] = "public static class Preview { public static int Number => 2; }\n",
            ["expectedVersion"] = version,
            ["sessionId"] = sessionId,
            ["idempotencyKey"] = "preview-1",
            ["requestId"] = "retry-preview-id",
        });
        Assert.Equal(0, ErrorCode(replay));
        Assert.Equal(
            first!["result"]!["previews"]![0]!["newVersion"]!.GetValue<string>(),
            replay!["result"]!["previews"]![0]!["newVersion"]!.GetValue<string>());
        // preview never writes.
        Assert.Contains("=> 1", File.ReadAllText(Path.Combine(_workspace, "preview.cs")));

        // A reused key with different params is -32001 idempotency_key_reused.
        var reused = await Call("oumv/previewEdit", new JsonObject
        {
            ["path"] = "preview.cs",
            ["replacement"] = "public static class Preview { public static int Number => 3; }\n",
            ["expectedVersion"] = "sha256:" + new string('0', 64),
            ["sessionId"] = sessionId,
            ["idempotencyKey"] = "preview-1",
        });
        Assert.Equal(OumvErrorCode.ConflictDetected, ErrorCode(reused));
        Assert.Equal("idempotency_key_reused", reused!["error"]!["data"]!["reason"]!.GetValue<string>());
    }

    [Fact]
    public async Task Create_refuses_an_existing_file_and_forbids_a_version()
    {
        Write("existing.cs", "public static class Existing { }\n");
        var exists = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "existing.cs",
            ["mode"] = "create",
            ["replacement"] = "public static class Other { }\n",
        });
        Assert.Equal(OumvErrorCode.ConflictDetected, ErrorCode(exists));

        var withVersion = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "new.cs",
            ["mode"] = "create",
            ["replacement"] = "public static class New { }\n",
            ["expectedVersion"] = "sha256:" + new string('0', 64),
        });
        Assert.Equal(OumvErrorCode.ValidationFailed, ErrorCode(withVersion));
        Assert.False(File.Exists(Path.Combine(_workspace, "new.cs")));
    }

    [Fact]
    public async Task Patch_reports_ambiguity_with_lines_and_aborts_without_bytes()
    {
        var content = "public static class A\n{\n    // dup\n    // dup\n}\n";
        Write("patch.cs", content);
        var version = OumvJson.Sha256(content);
        var ambiguous = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "patch.cs",
            ["mode"] = "patch",
            ["expectedVersion"] = version,
            ["hunks"] = new JsonArray(new JsonObject { ["target"] = "// dup", ["replacement"] = "// one" }),
        });
        Assert.Equal(OumvErrorCode.ValidationFailed, ErrorCode(ambiguous));
        Assert.Equal("target_not_unique", ambiguous!["error"]!["data"]!["reason"]!.GetValue<string>());
        Assert.Equal(new[] { 3, 4 }, ambiguous["error"]!["data"]!["lines"]!.AsArray().Select(node => node!.GetValue<int>()));
        Assert.Equal(content, File.ReadAllText(Path.Combine(_workspace, "patch.cs")));
    }

    [Fact]
    public async Task Patch_replace_all_splices_every_occurrence()
    {
        var content = "// dup\n// dup\n";
        Write("patch.cs", content);
        var patched = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "patch.cs",
            ["mode"] = "patch",
            ["expectedVersion"] = OumvJson.Sha256(content),
            ["hunks"] = new JsonArray(new JsonObject
            {
                ["target"] = "// dup", ["replacement"] = "// done", ["replaceAll"] = true,
            }),
        });
        Assert.Null(patched!["error"]);
        Assert.Equal("// done\n// done\n", File.ReadAllText(Path.Combine(_workspace, "patch.cs")));
        // hunksApplied counts hunks, not occurrences (spec §4.3).
        Assert.Equal(1, patched["result"]!["hunksApplied"]!.GetValue<int>());
    }

    [Fact]
    public async Task Symbol_replaces_one_member_and_keeps_the_rest()
    {
        var before = "namespace Cert;\n\npublic static class SymbolTarget\n{\n    public static int Symbol() { return 41; }\n}\n";
        var after = before.Replace("return 41", "return 42");
        Write("symbol.cs", before);

        var response = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "symbol.cs",
            ["mode"] = "symbol",
            ["symbol"] = "Symbol",
            ["replacement"] = "public static int Symbol() { return 42; }",
            ["expectedVersion"] = OumvJson.Sha256(before),
        });

        Assert.Null(response!["error"]);
        Assert.Equal(after, File.ReadAllText(Path.Combine(_workspace, "symbol.cs")));
        Assert.Equal(OumvJson.Sha256(after), response["result"]!["newVersion"]!.GetValue<string>());
    }

    [Fact]
    public async Task Unknown_symbol_is_resource_not_found()
    {
        Write("symbol.cs", "public static class Holder { public static int Value => 1; }\n");
        var response = await Call("oumv/getSource", new JsonObject { ["path"] = "symbol.cs", ["symbol"] = "Nope" });
        Assert.Equal(OumvErrorCode.ResourceNotFound, ErrorCode(response));
    }

    [Fact]
    public async Task Batch_stages_everything_before_writing_anything()
    {
        var response = await Call("oumv/applyEdit", new JsonObject
        {
            ["edits"] = new JsonArray(
                new JsonObject
                {
                    ["path"] = "batch_a.cs", ["mode"] = "create",
                    ["replacement"] = "public static class BatchA { }\n",
                },
                new JsonObject
                {
                    ["path"] = "batch_b.cs", ["mode"] = "create",
                    ["replacement"] = "public static class Broken {",
                }),
        });

        Assert.Equal(OumvErrorCode.SyntaxError, ErrorCode(response));
        Assert.Equal(1, response!["error"]!["data"]!["editIndex"]!.GetValue<int>());
        Assert.False(File.Exists(Path.Combine(_workspace, "batch_a.cs")));
        Assert.False(File.Exists(Path.Combine(_workspace, "batch_b.cs")));
    }

    [Fact]
    public async Task Batch_applies_all_items_in_order()
    {
        var response = await Call("oumv/applyEdit", new JsonObject
        {
            ["edits"] = new JsonArray(
                new JsonObject
                {
                    ["path"] = "batch_a.cs", ["mode"] = "create",
                    ["replacement"] = "public static class BatchA { }\n",
                },
                new JsonObject
                {
                    ["path"] = "batch_b.cs", ["mode"] = "create",
                    ["replacement"] = "public static class BatchB { }\n",
                }),
        });

        Assert.Null(response!["error"]);
        Assert.Equal(2, response["result"]!["edits"]!.AsArray().Count);
        Assert.Equal("batch_a.cs", response["result"]!["edits"]![0]!["path"]!.GetValue<string>());
        Assert.Equal("batch_b.cs", response["result"]!["edits"]![1]!["path"]!.GetValue<string>());
        Assert.Equal("APPLIED", response["result"]!["status"]!.GetValue<string>());
        Assert.True(File.Exists(Path.Combine(_workspace, "batch_a.cs")));
        Assert.True(File.Exists(Path.Combine(_workspace, "batch_b.cs")));
    }

    [Fact]
    public async Task Batch_rejects_duplicate_paths()
    {
        var response = await Call("oumv/applyEdit", new JsonObject
        {
            ["edits"] = new JsonArray(
                new JsonObject
                {
                    ["path"] = "same.cs", ["mode"] = "create",
                    ["replacement"] = "public static class Same { }\n",
                },
                new JsonObject
                {
                    ["path"] = "./same.cs", ["mode"] = "create",
                    ["replacement"] = "public static class Again { }\n",
                }),
        });
        Assert.Equal(OumvErrorCode.ValidationFailed, ErrorCode(response));
        Assert.Equal("duplicate_path", response!["error"]!["data"]!["reason"]!.GetValue<string>());
    }

    [Fact]
    public async Task Get_source_if_version_is_a_dedup_pointer()
    {
        var content = "public static class Pointer { }\n";
        Write("pointer.cs", content);
        var response = await Call("oumv/getSource", new JsonObject
        {
            ["path"] = "pointer.cs",
            ["ifVersion"] = OumvJson.Sha256(content),
        });
        Assert.Null(response!["result"]!["source"]);
        Assert.True(response["result"]!["unchanged"]!.GetValue<bool>());
    }

    [Fact]
    public void Ef_sandbox_discovers_add_dbcontext_registrations()
    {
        var services = new ServiceCollection();
        services.AddDbContext<ProbeContext>(options => options.UseQueryTrackingBehavior(
            Microsoft.EntityFrameworkCore.QueryTrackingBehavior.NoTracking));
        var discovered = EfCoreSandbox.Discover(services);
        Assert.Contains(typeof(ProbeContext), discovered);
        Assert.True(new EfCoreSandbox(discovered).HasEngine);
        Assert.False(NoDbSandbox.Instance.HasEngine);
    }

    /* --------------------------------------- wire 1.6.0 optional surface */

    [Fact]
    public async Task Cancel_of_an_unknown_request_is_a_result_not_an_error()
    {
        var response = await Call("oumv/cancel", new JsonObject { ["requestId"] = "never-started" });
        Assert.Null(response?["error"]);
        Assert.False(response?["result"]?["cancelled"]?.GetValue<bool>() ?? true);
    }

    [Fact]
    public async Task Preview_never_writes_and_mirrors_the_create_guards()
    {
        var preview = await Call("oumv/previewEdit", new JsonObject
        {
            ["path"] = "previewed.cs",
            ["mode"] = "create",
            ["replacement"] = "public static class Previewed { }\n",
        });
        Assert.Null(preview?["error"]);
        Assert.Equal("PREVIEW", preview?["result"]?["status"]?.GetValue<string>());
        Assert.False(preview?["result"]?["applied"]?.GetValue<bool>() ?? true);
        Assert.True(preview?["result"]?["previews"]?[0]?["wouldApply"]?.GetValue<bool>() ?? false);
        Assert.False(File.Exists(Path.Combine(_workspace, "previewed.cs")));

        Write("taken.cs", "public static class Taken { }\n");
        var conflict = await Call("oumv/previewEdit", new JsonObject
        {
            ["path"] = "taken.cs",
            ["mode"] = "create",
            ["replacement"] = "public static class Other { }\n",
        });
        Assert.Equal(OumvErrorCode.ConflictDetected, ErrorCode(conflict));
    }

    [Fact]
    public async Task Index_ranks_matches_and_reports_truncation()
    {
        Write("orders.cs", "public class OrderService { public void Submit(Order order) { } }\n");
        var response = await Call("oumv/index", new JsonObject { ["query"] = "Order", ["limit"] = 1 });
        var matches = response?["result"]?["matches"] as JsonArray;
        Assert.NotNull(matches);
        Assert.Single(matches!);
        Assert.Equal("Order", matches![0]?["symbol"]?.GetValue<string>());
        Assert.True(response?["result"]?["truncated"]?.GetValue<bool>() ?? false);
    }

    [Fact]
    public async Task Query_refuses_a_write_statement_before_touching_an_engine()
    {
        var response = await Call("oumv/query", new JsonObject { ["sql"] = "INSERT INTO fixture (id) VALUES (1)" });
        Assert.Equal(OumvErrorCode.SecurityViolation, ErrorCode(response));
        Assert.Equal("query_forbidden", response?["error"]?["data"]?["reason"]?.GetValue<string>());

        var stacked = await Call("oumv/query", new JsonObject { ["sql"] = "SELECT 1; DROP TABLE fixture" });
        Assert.Equal(OumvErrorCode.SecurityViolation, ErrorCode(stacked));

        var cteWrite = await Call("oumv/query",
            new JsonObject { ["sql"] = "WITH d AS (DELETE FROM fixture RETURNING id) SELECT * FROM d" });
        Assert.Equal(OumvErrorCode.SecurityViolation, ErrorCode(cteWrite));

        var pragmaWrite = await Call("oumv/query", new JsonObject { ["sql"] = "PRAGMA writable_schema = 1" });
        Assert.Equal(OumvErrorCode.SecurityViolation, ErrorCode(pragmaWrite));

        foreach (var sql in new[]
        {
            "PRAGMA query_only(0)",
            "PRAGMA journal_mode(WAL)",
            "PRAGMA cache_size = 10",
            "SELECT '\\'; DROP TABLE fixture; --'",
            "SELECT 1 /* unclosed",
            "SELECT 'unclosed",
            "VALUES (1)",
            "SHOW TABLES",
            "DESCRIBE fixture",
            "BEGIN",
            "COMMIT",
            "ROLLBACK",
            "SAVEPOINT s1",
            "RELEASE s1",
            "SELECT 1 /*!50000 INTO OUTFILE '/tmp/x' */",
            "SELECT /* /* */ ' */ ; DROP TABLE fixture; -- '",
            "WITH a AS (SELECT $$'$$), b AS (DELETE FROM fixture RETURNING *) SELECT * FROM b",
            "SELECT $tag$hello$tag$",
            "SELECT 1 # ' \n DROP TABLE fixture -- '",
            "SELECT 'x\\' ' DROP TABLE fixture -- '",
            "SET search_path TO public",
            "SELECT LOAD_FILE('/etc/passwd')",
            "SELECT LO_EXPORT(1, '/tmp/x')",
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT dblink('host=evil', 'SELECT 1')",
            "SELECT set_config('search_path', 'public', false)",
        })
        {
            var refused = await Call("oumv/query", new JsonObject { ["sql"] = sql });
            Assert.Equal(OumvErrorCode.SecurityViolation, ErrorCode(refused));
        }
    }

    [Fact]
    public async Task ApplyEdit_batch_treats_symlink_alias_as_duplicate_path()
    {
        var realPath = Write("real.cs", "public class Real { }\n");
        var aliasPath = Path.Combine(_workspace, "alias.cs");
        File.CreateSymbolicLink(aliasPath, realPath);
        var version = SourceEditor.Version(File.ReadAllBytes(realPath));
        var response = await Call("oumv/applyEdit", new JsonObject
        {
            ["edits"] = new JsonArray
            {
                new JsonObject { ["path"] = "real.cs", ["replacement"] = "public class Real { int X; }\n", ["expectedVersion"] = version },
                new JsonObject { ["path"] = "alias.cs", ["replacement"] = "public class Real { int Y; }\n", ["expectedVersion"] = version },
            },
        });
        Assert.Equal(OumvErrorCode.ValidationFailed, ErrorCode(response));
        Assert.Equal("duplicate_path", response?["error"]?["data"]?["reason"]?.GetValue<string>());
    }

    [Fact]
    public async Task Build_without_a_command_is_an_honest_skip()
    {
        var response = await Call("oumv/build", new JsonObject());
        var result = response?["result"];
        Assert.Equal("skipped", result?["status"]?.GetValue<string>());
        Assert.NotNull(result?["command"]);
        Assert.IsType<JsonArray>(result?["diagnostics"]);
    }

    [Fact]
    public async Task Build_runs_the_configured_command_and_reports_its_status()
    {
        var services = new ServiceCollection().BuildServiceProvider();
        var runtime = new OumvRuntime(
            new OumvOptions { WorkspaceRoot = _workspace, Version = "test", BuildCommand = "echo oumv-build-ok" },
            new SourceEditor(_workspace),
            new EndpointCatalog(new EmptyEndpointDataSource()),
            NoDbSandbox.Instance,
            services,
            _time);
        var response = await Send(runtime, "oumv/build", new JsonObject());
        var result = response?["result"];
        Assert.Equal("passed", result?["status"]?.GetValue<string>());
        Assert.Equal("echo oumv-build-ok", result?["command"]?.GetValue<string>());
        Assert.Equal(0, result?["exitCode"]?.GetValue<int>());
    }

    /* --------------------------------------- wire 1.7.0 inline verify */

    [Fact]
    public async Task Batch_with_inline_verify_is_refused_before_any_write()
    {
        var existing = "public static class BatchA { public static int Value => 1; }\n";
        Write("batch_a.cs", existing);

        var response = await Call("oumv/applyEdit", new JsonObject
        {
            ["edits"] = new JsonArray(
                new JsonObject
                {
                    ["path"] = "batch_a.cs",
                    ["replacement"] = "public static class BatchA { public static int Value => 2; }\n",
                    ["expectedVersion"] = OumvJson.Sha256(existing),
                },
                new JsonObject
                {
                    ["path"] = "batch_b.cs",
                    ["mode"] = "create",
                    ["replacement"] = "public static class BatchB { }\n",
                }),
            ["verify"] = new JsonObject { ["target"] = "GET /health" },
        });

        Assert.Equal(OumvErrorCode.ValidationFailed, ErrorCode(response));
        Assert.Equal("verify_not_batchable", response!["error"]!["data"]!["reason"]!.GetValue<string>());
        // The refusal happens before staging, so neither item touched the disk.
        Assert.Equal(existing, File.ReadAllText(Path.Combine(_workspace, "batch_a.cs")));
        Assert.False(File.Exists(Path.Combine(_workspace, "batch_b.cs")));
    }

    [Fact]
    public async Task Inline_verify_returns_the_verdict_beside_the_applied_edit()
    {
        var runtime = RuntimeWith(Probe("POST /api/items", async context =>
        {
            context.Response.StatusCode = StatusCodes.Status201Created;
            await context.Response.WriteAsync("{\"ok\":true}");
        }));
        var before = "public static class Value { public static int Number => 1; }\n";
        Write("inline.cs", before);

        var response = await Send(runtime, "oumv/applyEdit", new JsonObject
        {
            ["path"] = "inline.cs",
            ["replacement"] = "public static class Value { public static int Number => 2; }\n",
            ["expectedVersion"] = OumvJson.Sha256(before),
            ["verify"] = new JsonObject
            {
                ["target"] = "POST /api/items",
                ["payload"] = new JsonObject { ["title"] = "x" },
            },
        });

        Assert.Null(response!["error"]);
        var result = response["result"]!;
        Assert.Equal("APPLIED", result["status"]!.GetValue<string>());
        var verify = result["verify"];
        Assert.NotNull(verify);
        Assert.Equal("passed", verify!["status"]!.GetValue<string>());
        Assert.Equal(StatusCodes.Status201Created, verify["statusCode"]!.GetValue<int>());
        Assert.Null(result["verifyError"]);
        Assert.Contains("=> 2", File.ReadAllText(Path.Combine(_workspace, "inline.cs")));
    }

    [Fact]
    public async Task Inline_verify_error_is_reported_without_rolling_the_edit_back()
    {
        // No endpoints registered: a verify target that cannot resolve is -32009.
        var runtime = RuntimeWith();
        var before = "public static class Value { public static int Number => 1; }\n";
        Write("inline.cs", before);

        var response = await Send(runtime, "oumv/applyEdit", new JsonObject
        {
            ["path"] = "inline.cs",
            ["replacement"] = "public static class Value { public static int Number => 2; }\n",
            ["expectedVersion"] = OumvJson.Sha256(before),
            ["verify"] = new JsonObject { ["target"] = "POST /missing" },
        });

        Assert.Null(response!["error"]);
        var result = response["result"]!;
        Assert.Equal("APPLIED", result["status"]!.GetValue<string>());
        Assert.Null(result["verify"]);
        var verifyError = result["verifyError"];
        Assert.NotNull(verifyError);
        Assert.Equal(OumvErrorCode.ResourceNotFound, verifyError!["code"]!.GetValue<int>());
        Assert.StartsWith("RESOURCE_NOT_FOUND", verifyError["message"]!.GetValue<string>());
        Assert.Contains("=> 2", File.ReadAllText(Path.Combine(_workspace, "inline.cs")));
    }

    [Fact]
    public async Task Inline_verify_failure_is_a_verdict_and_never_a_rollback()
    {
        var runtime = RuntimeWith(Probe("GET /broken", context =>
        {
            context.Response.StatusCode = StatusCodes.Status500InternalServerError;
            return Task.CompletedTask;
        }));
        var before = "public static class Value { public static int Number => 1; }\n";
        Write("inline.cs", before);

        var response = await Send(runtime, "oumv/applyEdit", new JsonObject
        {
            ["path"] = "inline.cs",
            ["replacement"] = "public static class Value { public static int Number => 2; }\n",
            ["expectedVersion"] = OumvJson.Sha256(before),
            ["verify"] = new JsonObject { ["target"] = "GET /broken" },
        });

        Assert.Null(response!["error"]);
        var result = response["result"]!;
        Assert.Equal("APPLIED", result["status"]!.GetValue<string>());
        Assert.Null(result["verifyError"]);
        Assert.Equal("failed", result["verify"]!["status"]!.GetValue<string>());
        Assert.Equal(500, result["verify"]!["statusCode"]!.GetValue<int>());
        Assert.Contains("=> 2", File.ReadAllText(Path.Combine(_workspace, "inline.cs")));
    }

    [Fact]
    public async Task Handshake_advertises_inline_verify_and_accepts_wire_1_11()
    {
        var response = await Call("oumv/handshake", new JsonObject { ["protocolVersion"] = "1.11.0" });
        Assert.False(string.IsNullOrWhiteSpace(
            response["result"]!["runtimeInfo"]!["workspaceRoot"]!.GetValue<string>()));
        Assert.Null(response!["error"]);
        Assert.Equal("1.11.0", response["result"]!["protocolVersion"]!.GetValue<string>());
        Assert.True(response["result"]!["capabilities"]!["mutate"]!["inlineVerify"]!.GetValue<bool>());
        Assert.True(response["result"]!["capabilities"]!["sessions"]!["rateLimit"]!.GetValue<bool>());
        Assert.Equal(600, response["result"]!["rateLimit"]!["requests"]!.GetValue<int>());
        Assert.Equal(60, response["result"]!["rateLimit"]!["windowSeconds"]!.GetValue<int>());

        var future = await Call("oumv/handshake", new JsonObject { ["protocolVersion"] = "1.12.0" });
        Assert.Equal(OumvErrorCode.UnsupportedCapability, ErrorCode(future));
    }

    [Fact]
    public async Task Rate_limit_refuses_the_fourth_request_in_a_three_request_session()
    {
        var handshake = await Call("oumv/handshake", new JsonObject
        {
            ["protocolVersion"] = "1.10.0",
            ["rateLimitRequests"] = 3,
        });
        Assert.Null(handshake!["error"]);
        Assert.Equal(3, handshake["result"]!["rateLimit"]!["requests"]!.GetValue<int>());
        var sessionId = handshake["result"]!["sessionId"]!.GetValue<string>();

        for (var index = 0; index < 3; index += 1)
        {
            var allowed = await Call("oumv/observe", new JsonObject { ["level"] = "L0", ["sessionId"] = sessionId });
            Assert.Null(allowed!["error"]);
        }
        var refused = await Call("oumv/observe", new JsonObject { ["level"] = "L0", ["sessionId"] = sessionId });
        Assert.Equal(OumvErrorCode.RateLimited, ErrorCode(refused));
        Assert.Equal("rate_limited", refused!["error"]!["data"]!["reason"]!.GetValue<string>());
        Assert.True(refused["error"]!["data"]!["retryAfterMs"]!.GetValue<int>() > 0);
    }

    /* ---------------------------------- wire 1.7.0 actionable patch misses */

    [Fact]
    public async Task Patch_window_miss_names_the_real_occurrences_and_window()
    {
        var content = "public static class Value\n{\n    public static int Number()\n    {\n        return 1;\n    }\n}\n";
        Write("patch.cs", content);

        var response = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "patch.cs",
            ["mode"] = "patch",
            ["expectedVersion"] = OumvJson.Sha256(content),
            ["hunks"] = new JsonArray(new JsonObject
            {
                ["target"] = "return 1;",
                ["replacement"] = "return 2;",
                ["startLine"] = 1,
                ["endLine"] = 2,
            }),
        });

        Assert.Equal(OumvErrorCode.ResourceNotFound, ErrorCode(response));
        var data = response!["error"]!["data"]!;
        Assert.Equal("target_not_found", data["reason"]!.GetValue<string>());
        var occurrences = data["occurrences"]!.AsArray();
        Assert.Single(occurrences);
        Assert.Equal(5, occurrences[0]!["line"]!.GetValue<int>());
        Assert.Equal("return 1;", occurrences[0]!["text"]!.GetValue<string>());
        Assert.Equal(2, data["suggestedWindow"]!["startLine"]!.GetValue<int>());
        Assert.Equal(7, data["suggestedWindow"]!["endLine"]!.GetValue<int>());
        Assert.Equal(content, File.ReadAllText(Path.Combine(_workspace, "patch.cs")));
    }

    [Fact]
    public async Task Patch_miss_offers_the_nearest_resembling_lines()
    {
        var content = "public static class Value\n{\n    public static int Number()\n    {\n        return 1; // expected\n    }\n}\n";
        Write("patch.cs", content);

        var response = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "patch.cs",
            ["mode"] = "patch",
            ["expectedVersion"] = OumvJson.Sha256(content),
            ["hunks"] = new JsonArray(new JsonObject
            {
                ["target"] = "        return 2; // wanted",
                ["replacement"] = "        return 3;",
            }),
        });

        Assert.Equal(OumvErrorCode.ResourceNotFound, ErrorCode(response));
        var data = response!["error"]!["data"]!;
        Assert.Equal("target_not_found", data["reason"]!.GetValue<string>());
        Assert.Null(data["occurrences"]);
        var nearest = data["nearest"]!.AsArray();
        Assert.NotEmpty(nearest);
        Assert.Equal(5, nearest[0]!["line"]!.GetValue<int>());
        Assert.Equal("return 1; // expected", nearest[0]!["text"]!.GetValue<string>());
        Assert.Equal(2, data["suggestedWindow"]!["startLine"]!.GetValue<int>());
        Assert.Equal(7, data["suggestedWindow"]!["endLine"]!.GetValue<int>());
        Assert.Equal(content, File.ReadAllText(Path.Combine(_workspace, "patch.cs")));
    }

    private OumvRuntime RuntimeWith(params Endpoint[] endpoints) => new(
        new OumvOptions { WorkspaceRoot = _workspace, Version = "test" },
        new SourceEditor(_workspace),
        new EndpointCatalog(new StaticEndpointDataSource(endpoints)),
        NoDbSandbox.Instance,
        new ServiceCollection().BuildServiceProvider(),
        _time);

    private static async Task<JsonNode?> Send(OumvRuntime runtime, string method, JsonObject parameters)
    {
        // Wire 1.11.0: a metered runtime requires a handshake session on every call.
        if (method != "oumv/handshake" && method != "oumv/disconnect" && parameters["sessionId"] is null)
        {
            var session = await runtime.HandleAsync(new JsonObject
            {
                ["jsonrpc"] = "2.0",
                ["id"] = "session",
                ["method"] = "oumv/handshake",
                ["params"] = new JsonObject(),
            });
            var sessionId = session?["result"]?["sessionId"]?.GetValue<string>();
            if (!string.IsNullOrEmpty(sessionId)) parameters["sessionId"] = sessionId;
        }
        return await runtime.HandleAsync(new JsonObject
        {
            ["jsonrpc"] = "2.0",
            ["id"] = 1,
            ["method"] = method,
            ["params"] = parameters,
        });
    }

    private static RouteEndpoint Probe(string target, RequestDelegate handler)
    {
        var space = target.IndexOf(' ');
        var method = target[..space];
        var path = target[(space + 1)..];
        return new RouteEndpoint(
            handler,
            RoutePatternFactory.Parse(path),
            order: 0,
            new EndpointMetadataCollection(new HttpMethodMetadata(new[] { method })),
            displayName: target);
    }

    [Fact]
    public async Task ConcurrentEditsWithOneVersionDoNotLoseAnUpdate()
    {
        // P0: the OCC read-check-write pair raced; both writers passed and one
        // update silently disappeared. The mutation gate must serialise them.
        var path = Write("concurrent.cs", "public class Target { public int Value = 1; }\n");
        var version = SourceEditor.Version(File.ReadAllBytes(path));
        const string replacement = "public class Target { public int Value = 2; }\n";

        JsonObject Parameters() => new()
        {
            ["path"] = "concurrent.cs",
            ["replacement"] = replacement,
            ["expectedVersion"] = version,
        };

        var responses = await Task.WhenAll(
            Call("oumv/applyEdit", Parameters()),
            Call("oumv/applyEdit", Parameters()));

        Assert.Equal(1, responses.Count(r => ErrorCode(r) == OumvErrorCode.ConflictDetected));
        Assert.Equal(replacement, File.ReadAllText(path));
    }

    [Fact]
    public async Task CancelStopsAnInFlightBuild()
    {
        var runtime = new OumvRuntime(
            new OumvOptions { WorkspaceRoot = _workspace, Version = "test", BuildCommand = "sleep 5" },
            new SourceEditor(_workspace),
            new EndpointCatalog(new EmptyEndpointDataSource()),
            NoDbSandbox.Instance,
            new ServiceCollection().BuildServiceProvider(),
            _time);

        async Task<JsonNode?> Send(string method, JsonObject parameters)
        {
            // Wire 1.11.0: a metered runtime requires a handshake session on every call.
            if (method != "oumv/handshake" && method != "oumv/disconnect" && parameters["sessionId"] is null)
            {
                var session = await runtime.HandleAsync(new JsonObject
                {
                    ["jsonrpc"] = "2.0",
                    ["id"] = "session",
                    ["method"] = "oumv/handshake",
                    ["params"] = new JsonObject(),
                });
                var sessionId = session?["result"]?["sessionId"]?.GetValue<string>();
                if (!string.IsNullOrEmpty(sessionId)) parameters["sessionId"] = sessionId;
            }
            return await runtime.HandleAsync(new JsonObject
            {
                ["jsonrpc"] = "2.0",
                ["id"] = 1,
                ["method"] = method,
                ["params"] = parameters,
            });
        }

        var handshake = await Send("oumv/handshake", new JsonObject());
        var sessionId = handshake!["result"]!["sessionId"]!.GetValue<string>();

        var build = Send("oumv/build", new JsonObject { ["sessionId"] = sessionId, ["requestId"] = "op-1" });
        await Task.Delay(200);
        var cancel = await Send("oumv/cancel", new JsonObject { ["sessionId"] = sessionId, ["requestId"] = "op-1" });
        Assert.True(cancel!["result"]!["cancelled"]!.GetValue<bool>());

        var built = await build;
        Assert.Equal(OumvErrorCode.RuntimeUnavailable, ErrorCode(built));
        Assert.Equal("cancelled", built!["error"]!["data"]!["reason"]!.GetValue<string>());
    }

    [Fact]
    public async Task Occ_conflict_enriches_changedLines_and_compactDiff()
    {
        var filePath = Path.Combine(_workspace, "occ_sample.cs");
        await File.WriteAllTextAsync(filePath, "public static class Sample { public static int A => 1; }\n");
        var response = await Call("oumv/applyEdit", new JsonObject
        {
            ["path"] = "occ_sample.cs",
            ["mode"] = "replace",
            ["expectedVersion"] = "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            ["replacement"] = "public static class Sample { public static int A => 2; }\n",
        });
        Assert.Equal(OumvErrorCode.ConflictDetected, ErrorCode(response));
        var data = response!["error"]!["data"]!.AsObject();
        Assert.Equal(1, data["changedLines"]!.AsArray()[0]!.GetValue<int>());
        Assert.Contains("L1:", data["compactDiff"]!.GetValue<string>());
    }

    private sealed class StaticEndpointDataSource(params Endpoint[] endpoints) : EndpointDataSource
    {
        public override IReadOnlyList<Endpoint> Endpoints => endpoints;

        public override IChangeToken GetChangeToken() => new CancellationChangeToken(CancellationToken.None);
    }

    private sealed class ProbeContext(DbContextOptions<ProbeContext> options) : DbContext(options);

    private sealed class EmptyEndpointDataSource : EndpointDataSource
    {
        public override IReadOnlyList<Endpoint> Endpoints => Array.Empty<Endpoint>();

        public override IChangeToken GetChangeToken() => new CancellationChangeToken(CancellationToken.None);
    }

    private sealed class FakeTime : TimeProvider
    {
        private DateTimeOffset _now = new(2026, 11, 27, 12, 0, 0, TimeSpan.Zero);

        public override DateTimeOffset GetUtcNow() => _now;

        public void Advance(TimeSpan delta) => _now = _now.Add(delta);
    }
}
