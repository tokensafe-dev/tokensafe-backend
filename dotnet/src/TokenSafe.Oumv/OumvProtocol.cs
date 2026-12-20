using System.Collections.Concurrent;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace TokenSafe.Oumv;

/// <summary>OUMV wire error codes (spec §5). The numeric table is the contract.</summary>
public static class OumvErrorCode
{
    public const int ConflictDetected = -32001;
    public const int SyntaxError = -32002;
    public const int SecurityViolation = -32003;
    public const int TargetNotFound = -32004;
    public const int ActionNotFound = -32005;
    public const int UnsupportedCapability = -32006;
    public const int PermissionDenied = -32007;
    public const int RuntimeUnavailable = -32008;
    public const int ResourceNotFound = -32009;
    public const int StaleResourceVersion = -32010;
    public const int ValidationFailed = -32011;
    public const int RateLimited = -32012;
    public const int ParseError = -32700;
    public const int InvalidRequest = -32600;
    public const int MethodNotFound = -32601;
    public const int InvalidParams = -32602;
    public const int InternalError = -32603;
}

/// <summary>A typed OUMV error; the JSON-RPC layer maps it to the wire envelope.</summary>
public sealed class OumvException : Exception
{
    public OumvException(int code, string message, IDictionary<string, object?>? data = null)
        : base(message)
    {
        Code = code;
        Details = data is null
            ? new Dictionary<string, object?>()
            : new Dictionary<string, object?>(data);
    }

    public int Code { get; }

    public Dictionary<string, object?> Details { get; }

    public OumvException With(string key, object? value)
    {
        Details[key] = value;
        return this;
    }

    public static OumvException Conflict(string message, IDictionary<string, object?>? data = null) =>
        new(OumvErrorCode.ConflictDetected, message, data);

    public static OumvException Syntax(string message, IDictionary<string, object?>? data = null) =>
        new(OumvErrorCode.SyntaxError, message, data);

    public static OumvException Security(string message, IDictionary<string, object?>? data = null) =>
        new(OumvErrorCode.SecurityViolation, message, data);

    public static OumvException NotFound(string message, IDictionary<string, object?>? data = null) =>
        new(OumvErrorCode.ResourceNotFound, message, data);

    public static OumvException Validation(string message, IDictionary<string, object?>? data = null) =>
        new(OumvErrorCode.ValidationFailed, message, data);

    public static OumvException Unsupported(string message, IDictionary<string, object?>? data = null) =>
        new(OumvErrorCode.UnsupportedCapability, message, data);

    /// <summary>§4.1 freshness mismatch (wire 1.6.0): the caller's workspace token is stale.</summary>
    public static OumvException Stale(string message, IDictionary<string, object?>? data = null) =>
        new(OumvErrorCode.StaleResourceVersion, message, data);

    public static OumvException Internal(string message, IDictionary<string, object?>? data = null) =>
        new(OumvErrorCode.InternalError, message, data);
}

/// <summary>Adapter configuration; every value has a working default.</summary>
public sealed class OumvOptions
{
    /// <summary>Workspace root the path jail is anchored to (default: content root).</summary>
    public string? WorkspaceRoot { get; set; }

    /// <summary>Runtime name reported in the handshake.</summary>
    public string Name { get; set; } = "tokensafe-aspnetcore";

    /// <summary>Runtime version reported in the handshake and the discovery descriptor.</summary>
    public string Version { get; set; } = DefaultVersion();

    /// <summary>
    /// Spec §9.2: write the per-workspace discovery registry on startup and remove
    /// this profile's entry on shutdown. Set false to keep the runtime undiscoverable.
    /// </summary>
    public bool EnableDescriptor { get; set; } = true;

    /// <summary>
    /// Explicit public JSON-RPC origin for the descriptor (e.g. behind a proxy).
    /// When empty the URL is derived from the bound server address; a non-loopback
    /// bind without <see cref="AuthToken"/> writes nothing.
    /// </summary>
    public string? PublicUrl { get; set; }

    /// <summary>Test/embedding override for the TokenSafe home (default: TOKENSAFE_HOME or ~).</summary>
    public string? DescriptorHome { get; set; }

    private static string DefaultVersion()
    {
        var informational = typeof(OumvOptions).Assembly
            .GetCustomAttribute<AssemblyInformationalVersionAttribute>()?.InformationalVersion;
        if (!string.IsNullOrWhiteSpace(informational))
        {
            var plus = informational.IndexOf('+');
            return plus > 0 ? informational[..plus] : informational;
        }
        return "0.7.0";
    }

    /// <summary>Default session lifetime in seconds (spec §3).</summary>
    public int SessionTtlSeconds { get; set; } = 3600;

    /// <summary>Number of request traces kept for observe L4.</summary>
    public int TraceLimit { get; set; } = 128;

    /// <summary>JSON-RPC path for HTTP and WebSocket.</summary>
    public string RpcPath { get; set; } = "/__oumv/rpc";

    /// <summary>SSE events path.</summary>
    public string EventsPath { get; set; } = "/__oumv/events";

    /// <summary>
    /// Spec §12 session token: when set, every RPC/SSE/WS request must carry it
    /// (X-OUMV-Session-Token or Authorization: Bearer). Empty keeps the loopback
    /// development allowance; a non-loopback bind without a token is refused.
    /// Defaults to the <c>TOKENSAFE_OUMV_AUTH_TOKEN</c> (then <c>OUMV_TOKEN</c>)
    /// environment variable, so a launcher can hand the token over without a command
    /// line; a value assigned in code always wins.
    /// </summary>
    public string? AuthToken { get; set; } = EnvironmentAuthToken();

    /// <summary>Environment variables read, in order, for the default <see cref="AuthToken"/>.</summary>
    public static readonly string[] AuthTokenEnvironmentVariables = { "TOKENSAFE_OUMV_AUTH_TOKEN", "OUMV_TOKEN" };

    /// <summary>The first non-blank session token from <see cref="AuthTokenEnvironmentVariables"/>, or null.</summary>
    public static string? EnvironmentAuthToken()
    {
        foreach (var name in AuthTokenEnvironmentVariables)
        {
            var value = Environment.GetEnvironmentVariable(name)?.Trim();
            if (!string.IsNullOrEmpty(value)) return value;
        }
        return null;
    }

    /// <summary>
    /// Browser origins accepted besides loopback (exact match), merged with the
    /// comma-separated <c>OUMV_ALLOWED_ORIGINS</c> environment variable. Any other
    /// <c>Origin</c> (and the literal <c>null</c>) is refused with 403 on every binding.
    /// </summary>
    public IList<string> AllowedOrigins { get; set; } = new List<string>();

    /// <summary>
    /// <c>Host</c> names a tokenless runtime answers besides loopback (DNS rebinding
    /// guard), merged with the comma-separated <c>OUMV_ALLOWED_HOSTS</c> environment
    /// variable. Ignored when <see cref="AuthToken"/> is set.
    /// </summary>
    public IList<string> AllowedHosts { get; set; } = new List<string>();

    /// <summary>
    /// §14.3 default build/test command (run in the workspace root). Empty keeps
    /// `oumv/build` an honest `skipped` with a reason instead of a guessed verdict.
    /// </summary>
    public string? BuildCommand { get; set; }

    /// <summary>
    /// §14.3 commands a client may request through <c>params.command</c>. The host's
    /// own <see cref="BuildCommand"/> always runs; anything the client names must be
    /// listed here (or in TOKENSAFE_OUMV_BUILD_ALLOWLIST / .tokensafe/oumv.json
    /// build.allowlist), otherwise it is refused with -32003.
    /// </summary>
    public IList<string> BuildAllowlist { get; set; } = new List<string>();

    /// <summary>
    /// Set false to mount the transports but refuse mutations. Since revision v1.11
    /// this is the legacy spelling of <see cref="ReadOnly"/>: the mutating methods are
    /// not registered at all, so they answer -32601 instead of a policy refusal.
    /// </summary>
    public bool EnableMutations { get; set; } = true;

    /// <summary>
    /// Spec §8.5 read-only deployment: the writing methods (`applyEdit`,
    /// `previewEdit`, `verify`, `build`) are not in the dispatch registry, and the
    /// handshake advertises `capabilities.readOnly: true` instead of `mutate`/`verify`.
    /// </summary>
    public bool ReadOnly { get; set; }
}

/// <summary>Handshake sessions; expiry is enforced on read, absent ids are stateless.</summary>
public sealed class OumvSessions
{
    private sealed class State
    {
        public DateTimeOffset ExpiresAt { get; init; }
        /// <summary>Wire 1.11.0: SHA-256 of the auth token presented at handshake.</summary>
        public string Binding { get; init; } = "";
        public int Limit { get; init; }
        public object Gate { get; } = new();
        public DateTimeOffset WindowStart { get; set; }
        public int Used { get; set; }
    }

    private readonly ConcurrentDictionary<string, State> _sessions = new();
    private readonly TimeProvider _time;

    public OumvSessions(TimeProvider time) => _time = time;

    public const int MinTtlSeconds = 1;
    public const int MaxTtlSeconds = 86400;

    /// <summary>§3.2 (wire 1.8.0): per-session request budget.</summary>
    public const int DefaultRateLimit = 600;
    public const int DefaultRateWindowSeconds = 60;
    public const int MaxRateLimitRequests = 10000;

    public static int Clamp(int seconds) => Math.Clamp(seconds, MinTtlSeconds, MaxTtlSeconds);

    /// <summary>SHA-256 of the configured auth token; the empty token maps to "".</summary>
    public static string Fingerprint(string? token)
    {
        if (string.IsNullOrEmpty(token)) return "";
        var hash = SHA256.HashData(Encoding.UTF8.GetBytes(token));
        return Convert.ToHexString(hash).ToLowerInvariant();
    }

    /// <summary>A requested budget only ever tightens the default (§3.2).</summary>
    public static int ClampRateLimit(int? requested) =>
        requested is null or <= 0
            ? DefaultRateLimit
            : Math.Min(Math.Clamp(requested.Value, 1, MaxRateLimitRequests), DefaultRateLimit);

    public string Create(int ttlSeconds) => Create(ttlSeconds, null, "").Id;

    private void PruneExpired(DateTimeOffset now)
    {
        foreach (var (sid, state) in _sessions)
        {
            if (now > state.ExpiresAt)
                _sessions.TryRemove(sid, out _);
        }
    }

    public (string Id, int TtlSeconds, int RateLimit) Create(int ttlSeconds, int? requestedRateLimit, string binding = "")
    {
        var now = _time.GetUtcNow();
        PruneExpired(now);
        var granted = Clamp(ttlSeconds);
        var limit = ClampRateLimit(requestedRateLimit);
        var id = "sess-" + Convert.ToHexString(RandomNumberGenerator.GetBytes(8)).ToLowerInvariant();
        _sessions[id] = new State
        {
            ExpiresAt = now.AddSeconds(granted),
            Binding = binding,
            Limit = limit,
            WindowStart = now,
            Used = 0,
        };
        return (id, granted, limit);
    }

    /// <summary>
    /// Charges one request to the session budget. Returns the retry hint in
    /// milliseconds when the window is exhausted, null when the call may proceed.
    /// </summary>
    public int? Consume(string? id, string binding = "")
    {
        if (string.IsNullOrEmpty(id)) return null;
        var now = _time.GetUtcNow();
        PruneExpired(now);
        if (!_sessions.TryGetValue(id, out var state)) return null;
        if (state.Binding != binding) return null;
        if (now > state.ExpiresAt || state.Limit <= 0) return null;
        lock (state.Gate)
        {
            if ((now - state.WindowStart).TotalSeconds >= DefaultRateWindowSeconds)
            {
                state.WindowStart = now;
                state.Used = 0;
            }
            if (state.Used >= state.Limit)
            {
                var retry = (int)(state.WindowStart.AddSeconds(DefaultRateWindowSeconds) - now).TotalMilliseconds;
                return Math.Max(retry, 1);
            }
            state.Used += 1;
            return null;
        }
    }

    public bool Validate(string? id, string binding = "")
    {
        if (string.IsNullOrEmpty(id)) return true; // stateless callers are allowed only without a meter
        if (!_sessions.TryGetValue(id, out var state)) return false;
        if (_time.GetUtcNow() > state.ExpiresAt)
        {
            _sessions.TryRemove(id, out _);
            return false;
        }
        // Wire 1.11.0: reject mismatched credential without evicting the owner's live session.
        if (state.Binding != binding)
        {
            return false;
        }
        return true;
    }

    public bool Delete(string? id) => !string.IsNullOrEmpty(id) && _sessions.TryRemove(id, out _);

    public int Count => _sessions.Count;
}

/// <summary>One recorded request trace (observe L4) or one pushed event.</summary>
public sealed record OumvTrace(
    string Method,
    string Path,
    string Route,
    string Handler,
    int StatusCode,
    double DurationMs,
    string Timestamp,
    string? SessionId = null,
    string? Error = null);

/// <summary>Monotonic event log with replay, shared by SSE and WebSocket subscribers (spec §2.3/§2.4).</summary>
public sealed class OumvEventHub
{
    private readonly object _gate = new();
    private readonly List<(long Id, string Type, string Json)> _events = new();
    private readonly List<Action<long, string, string>> _subscribers = new();
    private long _sequence;

    public long LastId
    {
        get { lock (_gate) return _sequence; }
    }

    public long Publish(string type, JsonObject data)
    {
        long id;
        string json = data.ToJsonString();
        lock (_gate)
        {
            id = ++_sequence;
            _events.Add((id, type, json));
            if (_events.Count > 512) _events.RemoveAt(0);
            foreach (var subscriber in _subscribers.ToArray())
            {
                try { subscriber(id, type, json); }
                catch { /* a broken subscriber must never fail the mutation that published it */ }
            }
        }
        return id;
    }

    /// <summary>Events with an id greater than <paramref name="lastId"/> (0 = the whole log).</summary>
    public IReadOnlyList<(long Id, string Type, string Json)> Since(long lastId)
    {
        lock (_gate) return _events.Where(e => e.Id > lastId).ToArray();
    }

    public IDisposable Subscribe(Action<long, string, string> handler)
    {
        lock (_gate) _subscribers.Add(handler);
        return new Subscription(this, handler);
    }

    private sealed class Subscription(OumvEventHub hub, Action<long, string, string> handler) : IDisposable
    {
        public void Dispose()
        {
            lock (hub._gate) hub._subscribers.Remove(handler);
        }
    }
}

/// <summary>Small JSON helpers shared by the runtime and the transports.</summary>
public static class OumvJson
{
    public static readonly JsonSerializerOptions Options = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
        DefaultIgnoreCondition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull,
    };

    public static JsonObject Obj(params (string Key, object? Value)[] pairs)
    {
        var obj = new JsonObject();
        foreach (var (key, value) in pairs) obj[key] = ToNode(value);
        return obj;
    }

    public static JsonNode? ToNode(object? value) => value switch
    {
        null => null,
        JsonNode node => node,
        string s => JsonValue.Create(s),
        bool b => JsonValue.Create(b),
        int i => JsonValue.Create(i),
        long l => JsonValue.Create(l),
        double d => JsonValue.Create(d),
        IDictionary<string, object?> map => new JsonObject(map.Select(kv => KeyValuePair.Create(kv.Key, ToNode(kv.Value)))),
        System.Collections.IEnumerable list => new JsonArray(list.Cast<object?>().Select(ToNode).ToArray()),
        _ => JsonSerializer.SerializeToNode(value, Options),
    };

    public static string Sha256(string content) =>
        "sha256:" + Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(content))).ToLowerInvariant();

    public static string Sha256(byte[] content) =>
        "sha256:" + Convert.ToHexString(SHA256.HashData(content)).ToLowerInvariant();

    public static string? Str(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var s) ? s : null;

    public static int? Int(JsonNode? node) => node is JsonValue value && value.TryGetValue<int>(out var i) ? i : null;

    public static bool Bool(JsonNode? node) => node is JsonValue value && value.TryGetValue<bool>(out var b) && b;
}
