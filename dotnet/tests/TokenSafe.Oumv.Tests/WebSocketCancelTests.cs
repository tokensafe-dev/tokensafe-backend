using System.Net.WebSockets;
using System.Text;
using System.Text.Json.Nodes;
using System.Threading.Channels;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.DependencyInjection;
using TokenSafe.Oumv;
using Xunit;

namespace TokenSafe.Oumv.Tests;

/// <summary>
/// Regression for fixtures v31 `cancel-active-build-is-cancelled` over the §2.4
/// WebSocket binding: a cancel that lands while a build is in flight must answer
/// <c>cancelled=true</c> and the build must answer -32008 reason="cancelled",
/// while a cancel for a finished request still answers the honest
/// <c>cancelled=false</c>. The WS read loop used to dispatch every frame inline,
/// so it could not read the cancel until the build had already finished.
/// </summary>
public sealed class WebSocketCancelTests : IDisposable
{
    private readonly string _workspace = Directory.CreateTempSubdirectory("oumv-dotnet-ws-tests-").FullName;

    public void Dispose()
    {
        try { Directory.Delete(_workspace, recursive: true); } catch { /* best effort */ }
    }

    [Fact]
    public async Task Cancel_written_while_a_build_runs_cancels_it_and_a_late_cancel_is_false()
    {
        // The build command runs through /bin/sh(1); cmd.exe has no `sleep`.
        if (OperatingSystem.IsWindows()) return;

        var runtime = new OumvRuntime(
            new OumvOptions
            {
                WorkspaceRoot = _workspace,
                Version = "test",
                BuildAllowlist = new List<string> { "sleep 1" },
            },
            new SourceEditor(_workspace),
            new EndpointCatalog(new DefaultEndpointDataSource()),
            NoDbSandbox.Instance,
            new ServiceCollection().BuildServiceProvider());

        var middleware = new OumvMiddleware(_ => Task.CompletedTask, runtime);
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(30));
        using var socket = new FakeWebSocket();
        var loop = middleware.RunWebSocketAsync(socket, cts.Token);

        try
        {
            socket.Enqueue("""{"jsonrpc":"2.0","id":"hs","method":"oumv/handshake","params":{}}""");
            var handshake = await AwaitResponseAsync(socket, cts.Token, new Dictionary<string, JsonObject>(), "hs");
            var sessionId = handshake["result"]!["sessionId"]!.GetValue<string>();

            socket.Enqueue(Request("build-1", "oumv/build", new JsonObject
            {
                ["sessionId"] = sessionId,
                ["command"] = "sleep 1",
                ["requestId"] = "build-1",
                ["timeoutMs"] = 5000,
            }));
            // The build is observably in flight before the cancel is written.
            await Task.Delay(300);
            socket.Enqueue(Request("cancel-1", "oumv/cancel", new JsonObject
            {
                ["sessionId"] = sessionId,
                ["requestId"] = "build-1",
            }));

            // One reader at a time: the first wait buffers whichever response
            // arrives first, so the order of the two cannot drop a frame.
            var seen = new Dictionary<string, JsonObject>();
            var cancel = await AwaitResponseAsync(socket, cts.Token, seen, "cancel-1");
            var buildResponse = await AwaitResponseAsync(socket, cts.Token, seen, "build-1");

            Assert.True(cancel["result"]!["cancelled"]!.GetValue<bool>(),
                "a cancel dispatched while the build runs must answer cancelled=true");
            Assert.Equal(-32008, buildResponse["error"]!["code"]!.GetValue<int>());
            Assert.Equal("cancelled", buildResponse["error"]!["data"]!["reason"]!.GetValue<string>());

            // The same id, now finished: the late cancel is honest, not an error.
            socket.Enqueue(Request("cancel-2", "oumv/cancel", new JsonObject
            {
                ["sessionId"] = sessionId,
                ["requestId"] = "build-1",
            }));
            var late = await AwaitResponseAsync(socket, cts.Token, seen, "cancel-2");
            Assert.False(late["result"]!["cancelled"]!.GetValue<bool>());
        }
        finally
        {
            socket.EnqueueClose();
            await loop.WaitAsync(TimeSpan.FromSeconds(10));
        }
    }

    private static string Request(string id, string method, JsonObject parameters) => new JsonObject
    {
        ["jsonrpc"] = "2.0",
        ["id"] = id,
        ["method"] = method,
        ["params"] = parameters,
    }.ToJsonString();

    /// <summary>Reads frames until the response with <paramref name="id"/> arrives, buffering the others.</summary>
    private static async Task<JsonObject> AwaitResponseAsync(
        FakeWebSocket socket, CancellationToken token, Dictionary<string, JsonObject> seen, string id)
    {
        if (seen.TryGetValue(id, out var buffered)) return buffered;
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(token);
        deadline.CancelAfter(TimeSpan.FromSeconds(15));
        var reader = socket.Outbound;
        while (true)
        {
            var bytes = await reader.ReadAsync(deadline.Token);
            if (JsonNode.Parse(Encoding.UTF8.GetString(bytes)) is not JsonObject message) continue;
            var messageId = message["id"]?.ToString();
            if (messageId is null) continue;
            seen[messageId] = message;
            if (messageId == id) return message;
        }
    }

    /// <summary>
    /// The smallest WebSocket the middleware loop needs: an inbound queue of text
    /// frames plus a sentinel for the close handshake, and an outbound queue of the
    /// bytes the loop writes.
    /// </summary>
    private sealed class FakeWebSocket : WebSocket
    {
        private const string CloseMarker = "\u0000close";
        private readonly Channel<string> _inbound = Channel.CreateUnbounded<string>();
        private readonly Channel<byte[]> _outbound = Channel.CreateUnbounded<byte[]>();
        private WebSocketState _state = WebSocketState.Open;
        private WebSocketCloseStatus? _closeStatus;
        private string? _closeDescription;

        public ChannelReader<byte[]> Outbound => _outbound.Reader;

        public void Enqueue(string json) => _inbound.Writer.TryWrite(json);

        public void EnqueueClose() => _inbound.Writer.TryWrite(CloseMarker);

        public override WebSocketState State => _state;

        public override WebSocketCloseStatus? CloseStatus => _closeStatus;

        public override string? CloseStatusDescription => _closeDescription;

        public override string? SubProtocol => null;

        public override void Abort()
        {
            _state = WebSocketState.Aborted;
            _inbound.Writer.TryComplete();
            _outbound.Writer.TryComplete();
        }

        public override Task CloseAsync(WebSocketCloseStatus closeStatus, string? statusDescription, CancellationToken cancellationToken)
        {
            _closeStatus = closeStatus;
            _closeDescription = statusDescription;
            _state = WebSocketState.Closed;
            _inbound.Writer.TryComplete();
            _outbound.Writer.TryComplete();
            return Task.CompletedTask;
        }

        public override Task CloseOutputAsync(WebSocketCloseStatus closeStatus, string? statusDescription, CancellationToken cancellationToken)
            => CloseAsync(closeStatus, statusDescription, cancellationToken);

        public override void Dispose()
        {
            _state = WebSocketState.Closed;
            _inbound.Writer.TryComplete();
            _outbound.Writer.TryComplete();
        }

        public override async Task<WebSocketReceiveResult> ReceiveAsync(ArraySegment<byte> buffer, CancellationToken cancellationToken)
        {
            var (count, type) = await ReceiveIntoAsync(buffer.AsMemory(), cancellationToken);
            return new WebSocketReceiveResult(count, type, true);
        }

        public override async ValueTask<ValueWebSocketReceiveResult> ReceiveAsync(Memory<byte> buffer, CancellationToken cancellationToken)
        {
            var (count, type) = await ReceiveIntoAsync(buffer, cancellationToken);
            return new ValueWebSocketReceiveResult(count, type, true);
        }

        private async Task<(int Count, WebSocketMessageType Type)> ReceiveIntoAsync(Memory<byte> buffer, CancellationToken cancellationToken)
        {
            if (_state != WebSocketState.Open) return (0, WebSocketMessageType.Close);
            var text = await _inbound.Reader.ReadAsync(cancellationToken);
            if (text == CloseMarker) return (0, WebSocketMessageType.Close);
            var bytes = Encoding.UTF8.GetBytes(text);
            bytes.AsMemory().CopyTo(buffer);
            return (bytes.Length, WebSocketMessageType.Text);
        }

        public override Task SendAsync(ArraySegment<byte> buffer, WebSocketMessageType messageType, bool endOfMessage, CancellationToken cancellationToken)
        {
            _outbound.Writer.TryWrite(buffer.ToArray());
            return Task.CompletedTask;
        }

        public override ValueTask SendAsync(ReadOnlyMemory<byte> buffer, WebSocketMessageType messageType, bool endOfMessage, CancellationToken cancellationToken)
        {
            _outbound.Writer.TryWrite(buffer.ToArray());
            return ValueTask.CompletedTask;
        }
    }
}
