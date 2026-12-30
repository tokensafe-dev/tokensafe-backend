using System.Diagnostics;
using System.Net.WebSockets;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Hosting.Server;
using Microsoft.AspNetCore.Hosting.Server.Features;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.DependencyInjection.Extensions;
using Microsoft.Extensions.Hosting;

namespace TokenSafe.Oumv;

/// <summary>Registration helpers: `builder.Services.AddTokensafe()` + `app.UseTokensafe()`.</summary>
public static class OumvApplicationBuilderExtensions
{
    /// <summary>
    /// Registers the runtime. The call is optional for apps without EF Core; it is
    /// required for the EF rollback sandbox, because ASP.NET Core does not expose
    /// the service collection after <c>Build()</c> and DbContext discovery needs it.
    /// </summary>
    public static IServiceCollection AddTokensafe(this IServiceCollection services, Action<OumvOptions>? configure = null)
    {
        var options = new OumvOptions();
        configure?.Invoke(options);
        // Spec §8.5: the universal read-only switch, the same variable Go, the
        // FastAPI autoload and the Node runtime read.
        var envReadOnly = Environment.GetEnvironmentVariable("TOKENSAFE_OUMV_READ_ONLY");
        if (!string.IsNullOrEmpty(envReadOnly) &&
            (envReadOnly == "1" || envReadOnly.Equals("true", StringComparison.OrdinalIgnoreCase) ||
             envReadOnly.Equals("yes", StringComparison.OrdinalIgnoreCase) ||
             envReadOnly.Equals("on", StringComparison.OrdinalIgnoreCase)))
            options.ReadOnly = true;

        services.TryAddSingleton(options);
        services.TryAddSingleton(TimeProvider.System);
        services.TryAddSingleton(serviceProvider => new SourceEditor(
            options.WorkspaceRoot ?? serviceProvider.GetRequiredService<IWebHostEnvironment>().ContentRootPath));
        services.TryAddSingleton(serviceProvider => new EndpointCatalog(
            serviceProvider.GetRequiredService<EndpointDataSource>()));
        services.TryAddSingleton<IOumvDbSandbox>(_ =>
        {
            // Discovery runs when the provider is built, so AddDbContext calls that
            // come after AddTokensafe are still seen.
            var contextTypes = EfCoreSandbox.Discover(services);
            return contextTypes.Count > 0 ? new EfCoreSandbox(contextTypes) : NoDbSandbox.Instance;
        });
        services.TryAddSingleton(serviceProvider => new OumvRuntime(
            serviceProvider.GetRequiredService<OumvOptions>(),
            serviceProvider.GetRequiredService<SourceEditor>(),
            serviceProvider.GetRequiredService<EndpointCatalog>(),
            serviceProvider.GetRequiredService<IOumvDbSandbox>(),
            serviceProvider,
            serviceProvider.GetService<TimeProvider>()));

        return services;
    }

    /// <summary>Mounts JSON-RPC over HTTP, the SSE event stream and the WebSocket binding.</summary>
    public static IApplicationBuilder UseTokensafe(this IApplicationBuilder app)
    {
        var runtime = app.ApplicationServices.GetService<OumvRuntime>() ?? BuildDefault(app);
        var options = runtime.Options;
        // P0-5: production/staging without a token mounts nothing, so the app keeps
        // its own 404; a configured token enables the authenticated surface.
        var environmentName = app.ApplicationServices.GetService<IWebHostEnvironment>()?.EnvironmentName;
        if (!OumvDeploymentGate.Enabled(
                environmentName,
                options.AuthToken,
                Environment.GetEnvironmentVariable("TOKENSAFE_OUMV_ENABLED")))
        {
            return app;
        }
        if (options.EnableDescriptor)
        {
            var lifetime = app.ApplicationServices.GetService<IHostApplicationLifetime>();
            if (lifetime is not null)
            {
                // Addresses are only final after the server binds, so the descriptor is
                // written from ApplicationStarted, not from UseTokensafe() itself.
                string? written = null;
                lifetime.ApplicationStarted.Register(() =>
                {
                    try
                    {
                        var url = ResolveDescriptorUrl(app.ApplicationServices, options);
                        if (url is not null)
                        {
                            written = OumvDescriptorRegistry.Write(
                                runtime.Editor.Root, options, url, options.DescriptorHome);
                        }
                    }
                    catch
                    {
                        // Discovery is best-effort: a read-only home must not stop the server.
                    }
                });
                lifetime.ApplicationStopping.Register(() =>
                {
                    if (written is null) return;
                    try { OumvDescriptorRegistry.Delete(runtime.Editor.Root, options.DescriptorHome); }
                    catch { /* shutdown must not throw */ }
                });
            }
        }
        return app.UseMiddleware<OumvMiddleware>(runtime);
    }

    /// <summary>
    /// Spec §9.2: the descriptor URL comes from the address Kestrel actually bound
    /// (wildcard hosts normalize to 127.0.0.1). Request headers are never consulted —
    /// the file carries the session token, so a spoofed Host must not steer it.
    /// </summary>
    private static string? ResolveDescriptorUrl(IServiceProvider services, OumvOptions options)
    {
        if (!string.IsNullOrWhiteSpace(options.PublicUrl)) return options.PublicUrl;
        var server = services.GetService<IServer>();
        var addresses = server?.Features.Get<IServerAddressesFeature>()?.Addresses;
        var address = addresses?.FirstOrDefault(
            candidate => candidate.StartsWith("http://", StringComparison.OrdinalIgnoreCase)
                      || candidate.StartsWith("https://", StringComparison.OrdinalIgnoreCase));
        if (address is null) return null;
        UriBuilder builder;
        try { builder = new UriBuilder(address); }
        catch (UriFormatException) { return null; }
        var host = builder.Host;
        if (host is "0.0.0.0" or "::" or "[::]" or "+" or "*" or "")
        {
            builder.Host = "127.0.0.1";
        }
        else if (!IsLoopbackHost(host) && string.IsNullOrEmpty(options.AuthToken))
        {
            return null;
        }
        return builder.Uri.ToString().TrimEnd('/') + "/" + options.RpcPath.TrimStart('/');
    }

    private static bool IsLoopbackHost(string host)
    {
        var bare = host.Trim('[', ']');
        return bare.Equals("localhost", StringComparison.OrdinalIgnoreCase)
            || bare == "127.0.0.1"
            || bare == "::1";
    }

    /// <summary>`UseTokensafe()` without `AddTokensafe()`: every option falls back to a default.</summary>
    private static OumvRuntime BuildDefault(IApplicationBuilder app)
    {
        var provider = app.ApplicationServices;
        var options = new OumvOptions();
        var environment = provider.GetService<IWebHostEnvironment>();
        var editor = new SourceEditor(options.WorkspaceRoot ?? environment?.ContentRootPath ?? Directory.GetCurrentDirectory());
        var catalog = new EndpointCatalog(provider.GetRequiredService<EndpointDataSource>());
        return new OumvRuntime(options, editor, catalog, NoDbSandbox.Instance, provider,
            provider.GetService<TimeProvider>());
    }
}

/// <summary>Records request traces and serves the OUMV transports (spec §2.2-§2.4).</summary>
public sealed class OumvMiddleware
{
    private readonly RequestDelegate _next;
    private readonly OumvRuntime _runtime;
    private readonly OumvCrossSiteGuard _crossSite;

    public OumvMiddleware(RequestDelegate next, OumvRuntime runtime)
    {
        _next = next;
        _runtime = runtime;
        _crossSite = new OumvCrossSiteGuard(runtime.Options);
    }

    public async Task InvokeAsync(HttpContext context)
    {
        var path = context.Request.Path.Value ?? "/";
        var options = _runtime.Options;
        var isRpc = path.Equals(options.RpcPath, StringComparison.OrdinalIgnoreCase);
        var isEvents = path.Equals(options.EventsPath, StringComparison.OrdinalIgnoreCase);

        // §12: the credential is checked before dispatch on every binding, so SSE
        // and WS cannot become the unguarded door; a tokenless non-loopback bind
        // is refused outright.
        if (isRpc || isEvents)
        {
            // Cross-site guard first, on every binding (RPC, preflight, SSE, WS): a
            // foreign/`null` Origin or a DNS-rebound Host gets 403 with no CORS headers.
            var refusal = _crossSite.Check(context.Request, !string.IsNullOrEmpty(options.AuthToken));
            if (refusal is not null)
            {
                await RefuseAsync(context, StatusCodes.Status403Forbidden,
                    refusal == OumvCrossSiteGuard.OriginNotAllowed
                        ? "PERMISSION_DENIED: cross-origin request refused (Origin is not loopback or allowlisted)"
                        : "PERMISSION_DENIED: Host is not loopback or allowlisted (DNS rebinding guard)",
                    refusal);
                return;
            }
            OumvCrossSiteGuard.ApplyCors(context);
            if (HttpMethods.IsOptions(context.Request.Method))
            {
                // CORS preflight carries no credential, so it is answered before the token check.
                context.Response.Headers.Allow = isRpc ? "POST, OPTIONS" : "GET, OPTIONS";
                context.Response.Headers["Access-Control-Allow-Methods"] = isRpc ? "POST, OPTIONS" : "GET, OPTIONS";
                context.Response.Headers["Access-Control-Allow-Headers"] =
                    "Content-Type, X-OUMV-Auth-Token, X-OUMV-Session-Token, Authorization, Last-Event-ID";
                context.Response.StatusCode = StatusCodes.Status204NoContent;
                return;
            }
            if (!IsAuthorized(context))
            {
                await RefuseAsync(context, StatusCodes.Status401Unauthorized,
                    "PERMISSION_DENIED: invalid OUMV session token", null);
                return;
            }
            if (string.IsNullOrEmpty(options.AuthToken) && !IsLoopbackConnection(context))
            {
                await RefuseAsync(context, StatusCodes.Status403Forbidden,
                    "PERMISSION_DENIED: a non-loopback bind requires AuthToken", "token_required_non_loopback");
                return;
            }
        }

        if (isRpc && context.WebSockets.IsWebSocketRequest)
        {
            await HandleWebSocketAsync(context);
            return;
        }
        if (isRpc && HttpMethods.IsPost(context.Request.Method))
        {
            await HandleRpcAsync(context);
            return;
        }
        if (isEvents && HttpMethods.IsGet(context.Request.Method))
        {
            await HandleSseAsync(context);
            return;
        }
        if (isRpc || isEvents)
        {
            context.Response.StatusCode = StatusCodes.Status405MethodNotAllowed;
            return;
        }

        var stopwatch = Stopwatch.StartNew();
        try
        {
            await _next(context);
        }
        finally
        {
            stopwatch.Stop();
            _runtime.RecordTrace(context.Request.Method, path, context.Response.StatusCode,
                stopwatch.Elapsed.TotalMilliseconds);
        }
    }

    /* -------------------------------------------------------------------- HTTP */

    /// <summary>True when the request carries the configured token (spec §12).</summary>
    private bool IsAuthorized(HttpContext context)
    {
        var expected = _runtime.Options.AuthToken;
        if (string.IsNullOrEmpty(expected)) return true;
        var provided = context.Request.Headers["X-OUMV-Auth-Token"].ToString();
        if (string.IsNullOrEmpty(provided)) provided = context.Request.Headers["X-OUMV-Session-Token"].ToString();
        if (string.IsNullOrEmpty(provided))
        {
            var authorization = context.Request.Headers.Authorization.ToString();
            if (authorization.StartsWith("Bearer ", StringComparison.OrdinalIgnoreCase))
                provided = authorization[7..].Trim();
        }
        if (string.IsNullOrEmpty(provided)) return false;
        return System.Security.Cryptography.CryptographicOperations.FixedTimeEquals(
            Encoding.UTF8.GetBytes(provided), Encoding.UTF8.GetBytes(expected));
    }

    /// <summary>Loopback (or explicit in-process opt-in) may run tokenless in development.</summary>
    private static bool IsLoopbackConnection(HttpContext context)
    {
        // The peer, never the bound local address: a reverse proxy makes every
        // remote client arrive with LocalIpAddress 127.0.0.1. A missing peer fails
        // closed unless TOKENSAFE_OUMV_ALLOW_IN_PROCESS=1 is explicitly set.
        var peer = context.Connection.RemoteIpAddress;
        if (peer is null)
            return string.Equals(Environment.GetEnvironmentVariable("TOKENSAFE_OUMV_ALLOW_IN_PROCESS"), "1", StringComparison.Ordinal);
        if (peer.IsIPv4MappedToIPv6) peer = peer.MapToIPv4();
        return System.Net.IPAddress.IsLoopback(peer);
    }

    /// <summary>§2.2 body ceiling: a larger body is refused with HTTP 413 before parsing.</summary>
    private const int MaxBodyBytes = 8 * 1024 * 1024;

    private static async Task RefuseAsync(HttpContext context, int status, string message, string? reason)
    {
        context.Response.StatusCode = status;
        context.Response.ContentType = "application/json";
        var error = new JsonObject { ["code"] = OumvErrorCode.PermissionDenied, ["message"] = message };
        if (reason is not null) error["data"] = new JsonObject { ["reason"] = reason };
        await context.Response.WriteAsync(new JsonObject
        {
            ["jsonrpc"] = "2.0",
            ["id"] = null,
            ["error"] = error,
        }.ToJsonString());
    }

    private async Task HandleRpcAsync(HttpContext context)
    {
        context.Response.ContentType = "application/json";
        // §2.2: the body must be JSON; anything else is a transport failure (415).
        var contentType = context.Request.ContentType?.Split(';')[0].Trim().ToLowerInvariant();
        if (contentType != "application/json")
        {
            context.Response.StatusCode = StatusCodes.Status415UnsupportedMediaType;
            await WriteJsonAsync(context, new JsonObject
            {
                ["jsonrpc"] = "2.0",
                ["id"] = null,
                ["error"] = new JsonObject
                {
                    ["code"] = OumvErrorCode.InvalidRequest,
                    ["message"] = "INVALID_REQUEST: application/json required",
                },
            });
            return;
        }
        if (context.Request.ContentLength is long declared && declared > MaxBodyBytes)
        {
            context.Response.StatusCode = StatusCodes.Status413PayloadTooLarge;
            return;
        }
        string body;
        using (var reader = new StreamReader(context.Request.Body, Encoding.UTF8))
            body = await reader.ReadToEndAsync(context.RequestAborted);
        if (Encoding.UTF8.GetByteCount(body) > MaxBodyBytes)
        {
            context.Response.StatusCode = StatusCodes.Status413PayloadTooLarge;
            return;
        }

        JsonNode? payload;
        try
        {
            payload = JsonNode.Parse(body);
        }
        catch (JsonException error)
        {
            await WriteJsonAsync(context, new JsonObject
            {
                ["jsonrpc"] = "2.0",
                ["id"] = null,
                ["error"] = new JsonObject
                {
                    ["code"] = OumvErrorCode.ParseError,
                    ["message"] = $"PARSE_ERROR: {error.Message}",
                    ["data"] = new JsonObject(),
                },
            });
            return;
        }

        var response = await _runtime.HandleAsync(payload, context.RequestAborted);
        if (response is null)
        {
            context.Response.StatusCode = StatusCodes.Status202Accepted;
            return;
        }
        await WriteJsonAsync(context, response);
    }

    private static async Task WriteJsonAsync(HttpContext context, JsonNode payload)
    {
        await context.Response.WriteAsync(payload.ToJsonString(), context.RequestAborted);
    }

    /* --------------------------------------------------------------------- SSE */

    private async Task HandleSseAsync(HttpContext context)
    {
        context.Response.StatusCode = StatusCodes.Status200OK;
        context.Response.ContentType = "text/event-stream";
        context.Response.Headers.CacheControl = "no-cache";
        context.Response.Headers.Connection = "keep-alive";

        // Flush the response headers immediately: a client that opens the stream
        // before any event exists must not wait for the first heartbeat.
        await context.Response.WriteAsync(": connected\n\n", context.RequestAborted);
        await context.Response.Body.FlushAsync(context.RequestAborted);

        var lastId = ParseLastEventId(context);
        long sent = lastId;
        var channel = System.Threading.Channels.Channel.CreateBounded<(long Id, string Type, string Json)>(
            new System.Threading.Channels.BoundedChannelOptions(1024)
            {
                SingleReader = true,
                FullMode = System.Threading.Channels.BoundedChannelFullMode.DropOldest,
            });
        try
        {
            foreach (var (id, type, json) in _runtime.Events.Since(lastId))
            {
                await WriteEventAsync(context, id, type, json);
                sent = id;
            }

            using var subscription = _runtime.Events.Subscribe((id, type, json) =>
            {
                if (id > sent) channel.Writer.TryWrite((id, type, json));
            });

            var cancellation = context.RequestAborted;
            while (!cancellation.IsCancellationRequested)
            {
                using var delayCts = CancellationTokenSource.CreateLinkedTokenSource(cancellation);
                var wait = channel.Reader.WaitToReadAsync(cancellation).AsTask();
                var heartbeat = Task.Delay(TimeSpan.FromSeconds(15), delayCts.Token);
                var completed = await Task.WhenAny(wait, heartbeat);
                delayCts.Cancel();
                if (completed != wait)
                {
                    await context.Response.WriteAsync(": heartbeat\n\n", cancellation);
                    await context.Response.Body.FlushAsync(cancellation);
                    continue;
                }
                if (!await wait) break;
                while (channel.Reader.TryRead(out var item))
                {
                    sent = item.Id;
                    await WriteEventAsync(context, item.Id, item.Type, item.Json);
                }
            }
        }
        catch (OperationCanceledException)
        {
            // the client went away; the subscription is disposed by `using`
        }
    }

    private static long ParseLastEventId(HttpContext context)
    {
        var raw = context.Request.Headers["Last-Event-ID"].ToString();
        if (string.IsNullOrEmpty(raw)) raw = context.Request.Query["lastEventId"].ToString();
        return long.TryParse(raw, out var value) ? value : 0;
    }

    private static async Task WriteEventAsync(HttpContext context, long id, string type, string json)
    {
        await context.Response.WriteAsync($"event: {type}\nid: {id}\ndata: {json}\n\n", context.RequestAborted);
        await context.Response.Body.FlushAsync(context.RequestAborted);
    }

    /* --------------------------------------------------------------- WebSocket */

    private async Task HandleWebSocketAsync(HttpContext context)
    {
        using var socket = await context.WebSockets.AcceptWebSocketAsync();
        await RunWebSocketAsync(socket, context.RequestAborted);
    }

    /// <summary>
    /// Serves one WebSocket connection (spec §2.4). Frames that are not cancels stay
    /// serialised — their replies keep arrival order — but an <c>oumv/cancel</c> is
    /// dispatched as soon as every earlier frame has started, concurrently with the
    /// request it targets (Go/Python/Java/PHP parity, fixtures v31). A loop that
    /// awaited the build inline could not read the cancel until the build finished
    /// and honestly, but fatally, answered <c>cancelled=false</c>.
    /// </summary>
    internal async Task RunWebSocketAsync(WebSocket socket, CancellationToken cancellationToken)
    {
        using var writer = new SemaphoreSlim(1, 1);
        string? boundSession = null;

        async Task SendAsync(JsonNode payload)
        {
            try
            {
                await writer.WaitAsync(cancellationToken);
            }
            catch (Exception)
            {
                // The connection ended (or the writer was disposed) mid-frame.
                return;
            }
            try
            {
                var bytes = Encoding.UTF8.GetBytes(payload.ToJsonString());
                await socket.SendAsync(bytes.AsMemory(), WebSocketMessageType.Text, true, cancellationToken);
            }
            catch (Exception)
            {
                // A subscriber that cannot write must never fail the mutation.
            }
            finally
            {
                writer.Release();
            }
        }

        using var subscription = _runtime.Events.Subscribe((eventId, type, json) =>
        {
            JsonObject data;
            try { data = JsonNode.Parse(json) as JsonObject ?? new JsonObject(); }
            catch { return; }
            var session = boundSession;
            if (!string.IsNullOrEmpty(session)) data["sessionId"] = session;
            _ = SendAsync(new JsonObject
            {
                ["jsonrpc"] = "2.0",
                ["method"] = $"notifications/oumv.{type}",
                ["params"] = data,
            });
        });

        var buffer = new byte[16 * 1024];
        var pending = new MemoryStream();
        // §3 ordering: `earlier` is the previous frame's completion (replies stay
        // serial), `lastStarted` is where the previous frame's request is registered —
        // exactly the point where a cancel may overtake it.
        var orderGate = new object();
        Task earlier = Task.CompletedTask;
        Task lastStarted = Task.CompletedTask;
        try
        {
            while (socket.State == WebSocketState.Open && !cancellationToken.IsCancellationRequested)
            {
                var received = await socket.ReceiveAsync(buffer.AsMemory(), cancellationToken);
                if (received.MessageType == WebSocketMessageType.Close)
                {
                    await socket.CloseAsync(WebSocketCloseStatus.NormalClosure, "closed", cancellationToken);
                    break;
                }
                if (pending.Length + received.Count > MaxBodyBytes)
                {
                    if (socket.State is WebSocketState.Open or WebSocketState.CloseReceived)
                    {
                        await socket.CloseAsync(
                            WebSocketCloseStatus.MessageTooBig,
                            "payload_too_large",
                            cancellationToken);
                    }
                    break;
                }
                pending.Write(buffer, 0, received.Count);
                if (!received.EndOfMessage) continue;

                var text = Encoding.UTF8.GetString(pending.ToArray());
                pending.SetLength(0);
                JsonNode? payload;
                try { payload = JsonNode.Parse(text); }
                catch (JsonException error)
                {
                    await SendAsync(new JsonObject
                    {
                        ["jsonrpc"] = "2.0", ["id"] = null,
                        ["error"] = new JsonObject { ["code"] = OumvErrorCode.ParseError, ["message"] = error.Message },
                    });
                    continue;
                }

                var frame = payload;
                var isCancel = frame is JsonObject probe &&
                    string.Equals(OumvJson.Str(probe["method"]), "oumv/cancel", StringComparison.Ordinal);
                if (isCancel)
                {
                    Task wait;
                    lock (orderGate) wait = lastStarted;
                    // Bypass the serial queue: run as soon as every earlier frame
                    // has registered its request, concurrently with the frame in
                    // flight, so the build sees the abort (§3, -32008 cancelled).
                    _ = Task.Run(async () =>
                    {
                        try { await wait.ConfigureAwait(false); } catch { /* earlier frame failed */ }
                        var cancelResponse = await _runtime.HandleAsync(frame, cancellationToken);
                        if (cancelResponse is null) return;
                        boundSession = ExtractSession(cancelResponse, boundSession);
                        await SendAsync(cancelResponse);
                    });
                    continue;
                }

                var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
                lock (orderGate)
                {
                    var wait = earlier;
                    earlier = Task.Run(async () =>
                    {
                        try
                        {
                            try { await wait.ConfigureAwait(false); } catch { /* previous frame failed */ }
                            var response = await _runtime.HandleAsync(frame, cancellationToken,
                                () => started.TrySetResult());
                            if (response is null) return;
                            boundSession = ExtractSession(response, boundSession);
                            await SendAsync(response);
                        }
                        finally
                        {
                            // A frame that never reached dispatch must still release
                            // a cancel waiting behind it.
                            started.TrySetResult();
                        }
                    });
                    lastStarted = started.Task;
                }
            }
        }
        catch (WebSocketException)
        {
            // peer vanished; nothing to close
        }
        finally
        {
            if (!string.IsNullOrEmpty(boundSession)) _runtime.Sessions.Delete(boundSession);
        }
    }

    private static string? ExtractSession(JsonNode response, string? bound)
    {
        if (response is not JsonObject single) return bound;
        if (single["result"] is JsonObject result && result["sessionId"] is JsonValue value &&
            value.TryGetValue<string>(out var sessionId) && sessionId.Length > 0)
            return sessionId;
        return bound;
    }
}
