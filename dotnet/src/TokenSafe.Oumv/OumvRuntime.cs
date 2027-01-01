using System.Diagnostics;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace TokenSafe.Oumv;

/// <summary>
/// The OUMV wire contract for one ASP.NET Core app: handshake, observe L0-L4,
/// understand, getSource, applyEdit (single and atomic batch) and verify with the
/// EF Core rollback sandbox. Transports live in <see cref="OumvMiddleware"/>.
/// </summary>
public sealed class OumvRuntime
{
    public const string ProtocolVersion = "1.11.0";

    private readonly OumvOptions _options;
    private readonly SourceEditor _editor;
    private readonly EndpointCatalog _catalog;
    private readonly IOumvDbSandbox _sandbox;
    private readonly IServiceProvider _services;
    private readonly TimeProvider _time;
    private readonly List<OumvTrace> _traces = new();
    // §3 cooperative cancellation: (sessionId, requestId) -> the token its handler observes.
    private readonly System.Collections.Concurrent.ConcurrentDictionary<string, CancellationTokenSource> _inFlight = new(StringComparer.Ordinal);
    private readonly System.Collections.Concurrent.ConcurrentDictionary<string, string> _lastRequestIdBySession = new(StringComparer.Ordinal);
    // §3 idempotency (wire 1.6.0): sessionId:idempotencyKey -> params hash + the
    // first final result, bounded by size and TTL.
    private readonly System.Collections.Concurrent.ConcurrentDictionary<string, (DateTimeOffset StoredAt, string ParamsHash, JsonNode Result)> _idempotency = new(StringComparer.Ordinal);
    /// <summary>Keyed requests still running: a concurrent retry waits for the first result.</summary>
    private readonly System.Collections.Concurrent.ConcurrentDictionary<string, TaskCompletionSource> _keyedRequests = new(StringComparer.Ordinal);
    private const int IdempotencyLimit = 1024;
    private static readonly TimeSpan IdempotencyTtl = TimeSpan.FromHours(1);
    private readonly object _traceGate = new();
    // §4.3 atomicity: the OCC read-check-write pair must not interleave. Two edits
    // based on the same expectedVersion used to both pass and one update vanished;
    // one gate serialises every mutation, batch included (Go/Node parity).
    private readonly object _editLock = new();
    private readonly DateTimeOffset _started;
    // §8.5 closed registry: the writing methods are absent, not guarded. Built once so
    // no handler can be reached later and no setting can widen it at request time.
    private readonly HashSet<string> _registeredMethods;

    public OumvRuntime(
        OumvOptions options,
        SourceEditor editor,
        EndpointCatalog catalog,
        IOumvDbSandbox sandbox,
        IServiceProvider services,
        TimeProvider? time = null)
    {
        _options = options;
        _editor = editor;
        _catalog = catalog;
        _sandbox = sandbox;
        _services = services;
        _time = time ?? TimeProvider.System;
        _started = _time.GetUtcNow();
        Sessions = new OumvSessions(_time);
        Events = new OumvEventHub();
        _registeredMethods = new HashSet<string>(StringComparer.Ordinal)
        {
            "oumv/handshake", "oumv/disconnect", "oumv/observe", "oumv/understand",
            "oumv/getSource", "oumv/index", "oumv/cancel", "oumv/query",
        };
        if (!IsReadOnly)
        {
            _registeredMethods.Add("oumv/applyEdit");
            _registeredMethods.Add("oumv/previewEdit");
            _registeredMethods.Add("oumv/verify");
            _registeredMethods.Add("oumv/build");
        }
    }

    /// <summary>
    /// Spec §8.5: a read-only deployment registers no writing method at all. The
    /// legacy `EnableMutations = false` switch is the same shape, so it also drops
    /// `verify`/`build`, which execute code and commands.
    /// </summary>
    public bool IsReadOnly => _options.ReadOnly || !_options.EnableMutations;

    public OumvSessions Sessions { get; }

    public OumvEventHub Events { get; }

    public OumvOptions Options => _options;

    public SourceEditor Editor => _editor;

    public EndpointCatalog Catalog => _catalog;

    public bool SandboxAdvertised => _sandbox.HasEngine;

    /* ------------------------------------------------------------------ traces */

    public void RecordTrace(string method, string target, int statusCode, double durationMs, string? error = null)
    {
        var trace = new OumvTrace(method, target, target, method, statusCode, Math.Round(durationMs, 3),
            _time.GetUtcNow().ToString("yyyy-MM-ddTHH:mm:ssZ"), Error: error);
        lock (_traceGate)
        {
            _traces.Add(trace);
            if (_traces.Count > _options.TraceLimit) _traces.RemoveAt(0);
        }
        var payload = OumvJson.Obj(
            ("method", trace.Method), ("path", trace.Path), ("route", trace.Route), ("handler", trace.Handler),
            ("statusCode", trace.StatusCode), ("durationMs", trace.DurationMs), ("timestamp", trace.Timestamp));
        if (error is not null) payload["error"] = error;
        Events.Publish("trace", payload);
    }

    public IReadOnlyList<OumvTrace> Traces
    {
        get { lock (_traceGate) return _traces.ToArray(); }
    }

    private void PublishState(string path, string operation, string? sessionId)
    {
        var payload = OumvJson.Obj(("path", path), ("operation", operation));
        if (!string.IsNullOrEmpty(sessionId)) payload["sessionId"] = sessionId;
        Events.Publish("state", payload);
    }

    /* --------------------------------------------------------------- json-rpc */

    /// <summary>Handles a single request or a JSON-RPC batch; notifications get no reply.</summary>
    /// <remarks>
    /// <paramref name="started"/> fires once, at the latest the moment the request is
    /// registered for §3 cancellation (or has failed before dispatch). A transport that
    /// keeps reading while a long request runs (the WebSocket binding) waits on it
    /// before dispatching a later <c>oumv/cancel</c>, so the cancel can never run
    /// before the request it targets is addressable. It is idempotent.
    /// </remarks>
    public async Task<JsonNode?> HandleAsync(JsonNode? payload, CancellationToken cancellationToken = default, Action? started = null)
    {
        var startFired = 0;
        void FireStarted()
        {
            if (Interlocked.Exchange(ref startFired, 1) == 0) started?.Invoke();
        }

        if (payload is JsonArray batch)
        {
            if (batch.Count == 0)
            {
                // §2.2: an empty batch is an invalid request, not an empty array.
                FireStarted();
                return new JsonObject
                {
                    ["jsonrpc"] = "2.0",
                    ["id"] = null,
                    ["error"] = new JsonObject
                    {
                        ["code"] = OumvErrorCode.InvalidRequest,
                        ["message"] = "INVALID_REQUEST: empty batch",
                    },
                };
            }
            var responses = new JsonArray();
            foreach (var item in batch)
            {
                if (item is not JsonObject request) continue;
                var response = await HandleSingleAsync(request, cancellationToken, FireStarted);
                if (response is not null) responses.Add(response);
            }
            // No dispatchable item (e.g. an empty array of non-objects): a cancel
            // queued behind this frame must not be held forever.
            FireStarted();
            return responses.Count == 0 ? null : responses;
        }

        if (payload is JsonObject single)
        {
            try
            {
                return await HandleSingleAsync(single, cancellationToken, FireStarted);
            }
            finally
            {
                FireStarted();
            }
        }
        FireStarted();
        return null;
    }

    private async Task<JsonObject?> HandleSingleAsync(JsonObject request, CancellationToken cancellationToken, Action? started = null)
    {
        var id = request["id"]?.DeepClone();
        var method = OumvJson.Str(request["method"]) ?? string.Empty;
        var isNotification = !request.ContainsKey("id");
        var paramsNode = request["params"] as JsonObject ?? new JsonObject();
        var hasParams = request.ContainsKey("params");
        var stopwatch = Stopwatch.StartNew();

        try
        {
            // §2.1 (revision v1.20): the id is a string, number or null.
            if (id is JsonObject || id is JsonArray)
            {
                id = null;
                throw new OumvException(OumvErrorCode.InvalidRequest,
                    "INVALID_REQUEST: id must be a string, number or null");
            }
            if (hasParams && request["params"] is not JsonObject)
                throw new OumvException(OumvErrorCode.InvalidParams, "INVALID_PARAMS: params must be an object");
            // §2.2: a body without a method is an invalid request, not an unknown method.
            if (string.IsNullOrWhiteSpace(method))
                throw new OumvException(OumvErrorCode.InvalidRequest, "INVALID_REQUEST: method is required");

            // The registry is consulted first, before session validation: a method the
            // runtime does not serve is METHOD_NOT_FOUND whatever the session state is
            // (§3.1 rule 5). Answering -32011 here would leak that the method exists.
            if (!_registeredMethods.Contains(method))
                throw new OumvException(OumvErrorCode.MethodNotFound, $"METHOD_NOT_FOUND: {method}");

            if (method != "oumv/handshake" && method != "oumv/disconnect")
            {
                var sessionId = OumvJson.Str(paramsNode["sessionId"]);
                var binding = OumvSessions.Fingerprint(_options.AuthToken);
                // Wire 1.11.0: a runtime that meters calls requires a session; a
                // stateless caller cannot be budgeted or deduplicated.
                if (string.IsNullOrEmpty(sessionId))
                    throw OumvException.Validation(
                            "VALIDATION_FAILED: sessionId is required by a runtime that meters calls — run oumv/handshake first",
                            new Dictionary<string, object?> { ["reason"] = "session_required" });
                if (!Sessions.Validate(sessionId, binding))
                    throw OumvException.Validation(
                            "VALIDATION_FAILED: unknown or expired sessionId — re-run oumv/handshake",
                            new Dictionary<string, object?> { ["reason"] = "session_expired", ["sessionId"] = sessionId });
                // §3.2 (wire 1.8.0): the budget is charged after session validation (an
                // expired session is -32011, never -32012) and before dispatch, so a
                // refused call never takes effect.
                var retryAfterMs = Sessions.Consume(sessionId, binding);
                if (retryAfterMs is not null)
                    throw new OumvException(
                        OumvErrorCode.RateLimited,
                        "RATE_LIMITED: per-session request limit exhausted — retry after the hint",
                        new Dictionary<string, object?> { ["reason"] = "rate_limited", ["retryAfterMs"] = retryAfterMs.Value });
            }

            var sessionIdForCancel = OumvJson.Str(paramsNode["sessionId"]) ?? string.Empty;
            var requestId = OumvJson.Str(paramsNode["requestId"])?.Trim();
            var cancelKey = $"{sessionIdForCancel}\0{requestId}";
            var effectiveToken = cancellationToken;
            CancellationTokenSource? requestCts = null;
            if (!string.IsNullOrEmpty(requestId) && method != "oumv/cancel")
            {
                requestCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
                _inFlight[cancelKey] = requestCts;
                _lastRequestIdBySession[sessionIdForCancel] = requestId;
                effectiveToken = requestCts.Token;
                // §3: the request is addressable now; a transport that queued a
                // cancel behind this frame may dispatch it concurrently.
                started?.Invoke();
            }

            JsonNode? result;
            try
            {
            result = method switch
            {
                "oumv/handshake" => Handshake(paramsNode),
                "oumv/disconnect" => Disconnect(paramsNode),
                "oumv/observe" => Observe(paramsNode),
                "oumv/understand" => await UnderstandAsync(paramsNode, effectiveToken),
                "oumv/getSource" => GetSource(paramsNode),
                "oumv/applyEdit" => await ApplyEditIdempotentAsync(paramsNode, effectiveToken),
                "oumv/previewEdit" => await PreviewEditIdempotentAsync(paramsNode, effectiveToken),
                "oumv/index" => IndexSymbols(paramsNode),
                "oumv/build" => await BuildAsync(paramsNode, effectiveToken),
                "oumv/cancel" => Cancel(paramsNode),
                "oumv/query" => await QueryAsync(paramsNode, effectiveToken),
                "oumv/verify" => await VerifyAsync(paramsNode, effectiveToken),
                _ => throw new OumvException(OumvErrorCode.MethodNotFound, $"METHOD_NOT_FOUND: {method}"),
            };
            }
            finally
            {
                if (requestCts is not null && requestId is not null)
                {
                    _inFlight.TryRemove(cancelKey, out _);
                    requestCts.Dispose();
                }
            }

            stopwatch.Stop();
            RecordTrace(method, TargetOf(paramsNode), 200, stopwatch.Elapsed.TotalMilliseconds);
            return isNotification ? null : Envelope(id, result);
        }
        catch (OumvException error)
        {
            stopwatch.Stop();
            RecordTrace(method, TargetOf(paramsNode), 500, stopwatch.Elapsed.TotalMilliseconds, error.Message);
            return isNotification ? null : ErrorEnvelope(id, error);
        }
        catch (Exception unexpected)
        {
            stopwatch.Stop();
            RecordTrace(method, TargetOf(paramsNode), 500, stopwatch.Elapsed.TotalMilliseconds, unexpected.Message);
            return isNotification
                ? null
                : ErrorEnvelope(id, OumvException.Internal($"INTERNAL_ERROR: {unexpected.Message}"));
        }
        finally
        {
            // An early refusal (unknown method, bad session, missing requestId)
            // never registers, so release the transport's cancel gate here.
            started?.Invoke();
        }
    }

    private static string TargetOf(JsonObject parameters) =>
        OumvJson.Str(parameters["target"]) ?? OumvJson.Str(parameters["path"]) ?? string.Empty;

    private static JsonObject Envelope(JsonNode? id, JsonNode? result) =>
        new() { ["jsonrpc"] = "2.0", ["id"] = id?.DeepClone(), ["result"] = result };

    private static JsonObject ErrorEnvelope(JsonNode? id, OumvException error)
    {
        var data = new JsonObject();
        foreach (var (key, value) in error.Details) data[key] = OumvJson.ToNode(value);
        return new JsonObject
        {
            ["jsonrpc"] = "2.0",
            ["id"] = id?.DeepClone(),
            ["error"] = new JsonObject
            {
                ["code"] = error.Code,
                ["message"] = error.Message,
                ["data"] = data,
            },
        };
    }

    /* --------------------------------------------------------------- handshake */

    private JsonObject Handshake(JsonObject parameters)
    {
        var requestedVersion = OumvJson.Str(parameters["protocolVersion"])?.Trim();
        if (!string.IsNullOrEmpty(requestedVersion))
        {
            var parts = requestedVersion.Split('.');
            if (parts.Length < 2 || !int.TryParse(parts[0], out var major) || !int.TryParse(parts[1], out var minor) ||
                major != 1 || minor > 11)
                throw OumvException.Unsupported(
                    $"UNSUPPORTED_CAPABILITY: protocol version {requestedVersion} (this runtime serves {ProtocolVersion})",
                    new Dictionary<string, object?> { ["reason"] = "unsupported_version" });
        }

        var requestedTtl = OumvJson.Int(parameters["sessionTtlSeconds"]);
        var ttl = OumvSessions.Clamp(requestedTtl ?? _options.SessionTtlSeconds);
        // Wire 1.8.0: the client may ask for a stricter per-session budget; the
        // granted value is what it may rely on.
        var requestedLimit = OumvJson.Int(parameters["rateLimitRequests"]);
        var session = Sessions.Create(ttl, requestedLimit, OumvSessions.Fingerprint(_options.AuthToken));

        return OumvJson.Obj(
            ("protocolVersion", ProtocolVersion),
            ("negotiatedVersion", string.IsNullOrWhiteSpace(requestedVersion) ? ProtocolVersion : requestedVersion),
            ("profile", "backend"),
            ("sessionId", session.Id),
            ("ttlSeconds", session.TtlSeconds),
            ("rateLimit", OumvJson.Obj(
                ("requests", session.RateLimit),
                ("windowSeconds", OumvSessions.DefaultRateWindowSeconds))),
            ("runtimeInfo", OumvJson.Obj(("name", _options.Name), ("version", _options.Version),
                ("framework", "ASP.NET Core"), ("workspaceRoot", _editor.Root))),
            ("capabilities", Capabilities()));
    }

    private JsonObject Capabilities()
    {
        var capabilities = OumvJson.Obj(
            ("observe", OumvJson.Obj(("levels", new[] { "L0", "L1", "L2", "L3", "L4" }), ("formats", new[] { "json" }))),
            ("understand", OumvJson.Obj(("causality", true), ("impactAnalysis", true))),
            ("index", OumvJson.Obj(("symbols", true))),
        // §14.2 is opt-in per app: without a DbContext there is no read-only door.
        ("observeQuery", OumvJson.Obj(("readOnly", _sandbox.HasEngine))),
        // §3 idempotency replays applyEdit/previewEdit results; a read-only runtime
        // has neither method, so the flag is cleared below instead of advertising a
        // replay the capability case would call with -32601.
        ("sessions", OumvJson.Obj(("ttlSeconds", true), ("cancel", true), ("idempotency", true), ("rateLimit", true))),
        ("transports", new[] { "http", "sse", "ws" }));

        // §8.5: a read-only deployment advertises neither pillar and says so explicitly,
        // so a client never mistakes absence for an older adapter that lacks the method.
        if (IsReadOnly)
        {
            capabilities["sessions"] = OumvJson.Obj(("ttlSeconds", true), ("cancel", true), ("idempotency", false), ("rateLimit", true));
            capabilities["readOnly"] = true;
            return capabilities;
        }

        // Wire 1.7.0: applyEdit accepts an inline `verify` object and runs it in the
        // same call. Only advertised here, where applyEdit itself is registered.
        capabilities["mutate"] = OumvJson.Obj(
            ("occ", true), ("syntaxGuard", true), ("multiFile", true), ("preview", true), ("inlineVerify", true));
        capabilities["verify"] = OumvJson.Obj(("multiMetric", true), ("sandboxRollback", _sandbox.HasEngine), ("build", true));
        return capabilities;
    }

    private JsonNode Disconnect(JsonObject parameters)
    {
        var sessionId = OumvJson.Str(parameters["sessionId"]);
        var closed = Sessions.Delete(sessionId);
        // §3: replay entries are session-scoped, so they die with the session.
        if (!string.IsNullOrEmpty(sessionId))
        {
            foreach (var entry in _idempotency)
            {
                if (entry.Key.StartsWith(sessionId + ":", StringComparison.Ordinal))
                    _idempotency.TryRemove(entry.Key, out _);
            }
        }
        return OumvJson.Obj(("closed", closed));
    }

    /* -------------------------------------------------------- result versioning */

    private static readonly HashSet<string> DigestSkipDirectories = new(StringComparer.Ordinal)
    {
        ".git", "node_modules", ".venv", "venv", "__pycache__", ".tokensafe", ".oumv",
        "dist", "build", "bin", "obj", ".pytest_cache", "target", ".vs",
    };

    // Process-local runtime artifacts, not source. A SQLite database inside the
    // workspace rewrites its journal on every query, so counting it would make the
    // §4.1 token flap between two consecutive calls and the handshake useless.
    private static readonly string[] DigestSkipSuffixes =
    {
        ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm", ".log",
    };

    /// <summary>
    /// §4.1 result versioning (wire 1.6.0): a sha256 over the workspace inventory
    /// (relative path, size, mtime). Any touched file changes it, so an agent learns
    /// exactly when foreign edits made a cached observe/understand answer stale.
    /// </summary>
    public string WorkspaceDigest()
    {
        var entries = new List<string>();
        var root = _editor.Root;
        if (Directory.Exists(root))
        {
            var pending = new Stack<string>();
            pending.Push(root);
            while (pending.Count > 0)
            {
                var dir = pending.Pop();
                IEnumerable<string> children;
                try
                {
                    children = Directory.EnumerateFileSystemEntries(dir);
                }
                catch (Exception)
                {
                    continue;
                }
                foreach (var child in children)
                {
                    if (Directory.Exists(child))
                    {
                        var name = Path.GetFileName(child);
                        if (!DigestSkipDirectories.Contains(name)) pending.Push(child);
                        continue;
                    }
                    var lowerName = Path.GetFileName(child).ToLowerInvariant();
                    if (DigestSkipSuffixes.Any(suffix => lowerName.EndsWith(suffix, StringComparison.Ordinal))) continue;
                    try
                    {
                        var info = new FileInfo(child);
                        var relative = Path.GetRelativePath(root, child).Replace('\\', '/');
                        entries.Add($"{relative}:{info.Length}:{info.LastWriteTimeUtc.Ticks}");
                    }
                    catch (Exception)
                    {
                        // An unreadable entry simply does not contribute to the digest.
                    }
                }
            }
        }
        entries.Sort(StringComparer.Ordinal);
        return OumvJson.Sha256(string.Join("\n", entries));
    }

    /// <summary>
    /// Applies the §4.1 ifVersion handshake: a matching token answers the short
    /// envelope through this method's return value; a stale one throws -32010.
    /// Returns null when the caller sent no token (the caller then serves the full payload).
    /// </summary>
    private JsonObject? ShortCircuitIfVersion(JsonObject parameters, Func<string, JsonObject> shortEnvelope)
    {
        var token = OumvJson.Str(parameters["ifVersion"])?.Trim();
        if (string.IsNullOrEmpty(token)) return null;
        var digest = WorkspaceDigest();
        if (!string.Equals(token, digest, StringComparison.Ordinal))
        {
            throw OumvException.Stale(
                $"STALE_RESOURCE_VERSION: the workspace changed since the caller's snapshot (expected {token}, current is {digest}) — refetch without ifVersion",
                new Dictionary<string, object?>
                {
                    ["reason"] = "stale_version",
                    ["current"] = digest,
                    ["expected"] = token,
                });
        }
        return shortEnvelope(digest);
    }

    /* ----------------------------------------------------------------- observe */

    private JsonNode Observe(JsonObject parameters)
    {
        var level = (OumvJson.Str(parameters["level"]) ?? "L0").ToUpperInvariant();
        if (level is not ("L0" or "L1" or "L2" or "L3" or "L4"))
            throw OumvException.Unsupported($"UNSUPPORTED_CAPABILITY: unknown observe level {level}",
                new Dictionary<string, object?> { ["reason"] = "unsupported_level" });

        var shortAnswer = ShortCircuitIfVersion(parameters, digest => OumvJson.Obj(
            ("level", level), ("format", "json"), ("unchanged", true), ("workspaceVersion", digest)));
        if (shortAnswer is not null) return shortAnswer;

        var result = ObserveCore(parameters, level);
        var digestToken = WorkspaceDigest();
        if (result is JsonObject payload) payload["workspaceVersion"] = digestToken;
        return result;
    }

    private JsonNode ObserveCore(JsonObject parameters, string level)
    {
        switch (level)
        {
            case "L0":
            {
                var process = Process.GetCurrentProcess();
                return OumvJson.Obj(
                    ("level", "L0"), ("format", "json"), ("tokenEstimate", 30),
                    ("data", OumvJson.Obj(
                        ("status", "HEALTHY"),
                        ("uptimeSeconds", (int)(_time.GetUtcNow() - _started).TotalSeconds),
                        ("activeRoutes", _catalog.All().Count),
                        ("errorCount1m", 0),
                        ("memoryAllocMB", Math.Round(process.WorkingSet64 / 1024d / 1024d)))));
            }

            case "L1":
            {
                var entries = _catalog.All();
                var limit = Math.Clamp(OumvJson.Int(parameters["limit"]) ?? 50, 1, 200);
                var offset = Math.Max(0, int.TryParse(OumvJson.Str(parameters["cursor"]), out var cursor) ? cursor : 0);
                var page = entries.Skip(offset).Take(limit).ToArray();
                var data = new JsonObject
                {
                    ["endpoints"] = new JsonArray(page.Select(entry => (JsonNode)OumvJson.Obj(
                        ("method", entry.Method), ("path", entry.Path), ("handlerName", entry.HandlerName))).ToArray()),
                };
                if (offset + page.Length < entries.Count)
                {
                    data["hasMore"] = true;
                    data["nextCursor"] = (offset + page.Length).ToString();
                }
                return OumvJson.Obj(("level", "L1"), ("format", "json"), ("data", data),
                    ("tokenEstimate", 30 + page.Length * 15));
            }

            case "L2":
            {
                var target = OumvJson.Str(parameters["target"]) ?? throw Invalid("target is required for L2");
                var entry = _catalog.Match(target)
                    ?? throw OumvException.NotFound($"RESOURCE_NOT_FOUND: no endpoint matches {target}");
                return OumvJson.Obj(
                    ("level", "L2"), ("format", "json"),
                    ("data", OumvJson.Obj(
                        ("target", target),
                        ("method", entry.Method),
                        ("path", entry.Path),
                        ("handlerName", entry.HandlerName),
                        ("middlewares", Array.Empty<string>()),
                        ("note", "route contract from live endpoint metadata; request/response DTOs are not reflectable — use observe L3 for handler source"),
                        ("evidence", OumvJson.Obj(("provenance", "runtime"), ("sourceAdapter", _options.Name), ("confidence", "confirmed"))))));
            }

            case "L3":
            {
                var target = OumvJson.Str(parameters["target"]) ?? throw Invalid("target is required for L3");
                var source = GetSource(new JsonObject { ["path"] = target });
                return OumvJson.Obj(("level", "L3"), ("format", "json"), ("data", source.DeepClone()));
            }

            case "L4":
            {
                var traces = Traces;
                return OumvJson.Obj(
                    ("level", "L4"), ("format", "json"),
                    ("data", OumvJson.Obj(
                        ("traces", new JsonArray(traces.Select(trace => (JsonNode)OumvJson.Obj(
                            ("method", trace.Method), ("path", trace.Path), ("route", trace.Route),
                            ("handler", trace.Handler), ("statusCode", trace.StatusCode),
                            ("durationMs", trace.DurationMs), ("timestamp", trace.Timestamp))).ToArray())),
                        ("traceCount", traces.Count))));
            }

            default:
                throw OumvException.Unsupported($"UNSUPPORTED_CAPABILITY: unknown observe level {level}",
                    new Dictionary<string, object?> { ["reason"] = "unsupported_level" });
        }
    }

    private static OumvException Invalid(string message, IDictionary<string, object?>? data = null) =>
        new(OumvErrorCode.InvalidParams, $"INVALID_PARAMS: {message}", data);

    /* -------------------------------------------------------------- understand */

    private Task<JsonNode> UnderstandAsync(JsonObject parameters, CancellationToken cancellationToken)
    {
        var query = (OumvJson.Str(parameters["query"]) ?? string.Empty).ToLowerInvariant();
        if (query is not ("impact" or "causality"))
            throw OumvException.Unsupported($"UNSUPPORTED_CAPABILITY: unknown understand query {query}",
                new Dictionary<string, object?> { ["reason"] = "unsupported_query" });

        // §4.1: understand honours the same freshness handshake as observe.
        var shortAnswer = ShortCircuitIfVersion(parameters, digest => OumvJson.Obj(
            ("query", query), ("unchanged", true), ("workspaceVersion", digest)));
        if (shortAnswer is not null) return Task.FromResult<JsonNode>(shortAnswer);

        var result = UnderstandCore(parameters, query);
        if (result is JsonObject payload) payload["workspaceVersion"] = WorkspaceDigest();
        return Task.FromResult(result);
    }

    private JsonNode UnderstandCore(JsonObject parameters, string query)
    {
        var target = OumvJson.Str(parameters["target"]) ?? string.Empty;

        switch (query)
        {
            case "impact":
            {
                if (target.Length == 0) throw Invalid("target is required for impact");
                var entry = _catalog.Match(target);
                var affected = entry is null
                    ? Array.Empty<string>()
                    : _catalog.All()
                        .Where(other => other.HandlerName == entry.HandlerName && other.Path != entry.Path)
                        .Select(other => $"{other.Method} {other.Path}")
                        .ToArray();

                var impact = new JsonObject
                {
                    ["target"] = target,
                    ["affectedSymbols"] = new JsonArray(affected.Select(item => (JsonNode)JsonValue.Create(item)!).ToArray()),
                    ["breakingRisk"] = affected.Length == 0 ? "LOW" : "MEDIUM",
                    ["summary"] = entry is null
                        ? "no registered endpoint matches the target"
                        : $"{entry.HandlerName} backs {entry.Method} {entry.Path}; {affected.Length} sibling route(s) share the handler",
                    ["observed"] = false,
                    ["evidence"] = new JsonObject
                    {
                        ["provenance"] = "runtime",
                        ["sourceAdapter"] = _options.Name,
                        ["confidence"] = "probable",
                    },
                };

                return new JsonObject
                {
                    ["query"] = "impact",
                    ["target"] = target,
                    ["impact"] = impact,
                };
            }

            case "causality":
            {
                if (target.Length == 0) throw Invalid("target is required for causality");
                var (_, path) = EndpointCatalog.SplitTarget(target);
                var matches = Traces.Where(trace =>
                        trace.Method.StartsWith("oumv/", StringComparison.Ordinal) &&
                        (trace.Route.Contains(target, StringComparison.OrdinalIgnoreCase) ||
                         trace.Route.Contains(path, StringComparison.OrdinalIgnoreCase)))
                    .ToArray();
                var observed = matches.Length > 0;

                var causality = new JsonObject
                {
                    ["target"] = target,
                    ["observed"] = observed,
                    ["traceCount"] = matches.Length,
                    ["traceChain"] = new JsonArray(matches.Select(match => (JsonNode)JsonValue.Create(match.Method)!).ToArray()),
                    ["rootCause"] = observed ? matches[^1].Method : null,
                    ["note"] = observed
                        ? "observed from recorded executions"
                        : "no execution recorded for this target yet — the protocol never fabricates causality",
                    ["evidence"] = new JsonObject
                    {
                        ["provenance"] = "runtime",
                        ["sourceAdapter"] = _options.Name,
                        ["confidence"] = observed ? "confirmed" : "unknown",
                    },
                };
                if (matches.Length > 0)
                {
                    causality["statusCode"] = matches[^1].StatusCode;
                    causality["latencyMs"] = matches[^1].DurationMs;
                }

                return new JsonObject
                {
                    ["query"] = "causality",
                    ["target"] = target,
                    ["causality"] = causality,
                };
            }

            default:
                throw OumvException.Unsupported($"UNSUPPORTED_CAPABILITY: unknown understand query {query}",
                    new Dictionary<string, object?> { ["reason"] = "unsupported_query" });
        }
    }

    /* --------------------------------------------------------------- getSource */

    private JsonObject GetSource(JsonObject parameters)
    {
        var path = OumvJson.Str(parameters["path"]) ?? throw Invalid("path is required");
        var absolute = _editor.Resolve(path);
        if (!File.Exists(absolute)) throw OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}");

        var bytes = File.ReadAllBytes(absolute);
        var version = SourceEditor.Version(bytes);
        var relative = _editor.Relative(absolute);

        var ifVersion = OumvJson.Str(parameters["ifVersion"]);
        if (!string.IsNullOrEmpty(ifVersion) && ifVersion == version)
            return OumvJson.Obj(("path", relative), ("version", version), ("unchanged", true));

        var text = Encoding.UTF8.GetString(bytes);
        var symbol = OumvJson.Str(parameters["symbol"]);
        int? startLine = null;
        int? endLine = null;

        if (!string.IsNullOrWhiteSpace(symbol))
        {
            text = _editor.ExtractSymbol(absolute, text, symbol);
        }
        else
        {
            var requestedStart = OumvJson.Int(parameters["startLine"]);
            var requestedEnd = OumvJson.Int(parameters["endLine"]);
            if (requestedStart is not null || requestedEnd is not null)
            {
                var lines = text.Split('\n');
                startLine = Math.Clamp(requestedStart ?? 1, 1, Math.Max(1, lines.Length));
                endLine = Math.Clamp(requestedEnd ?? lines.Length, startLine.Value, Math.Max(1, lines.Length));
                text = string.Join('\n', lines[(startLine.Value - 1)..endLine.Value]);
            }
        }

        var data = new JsonObject
        {
            ["path"] = relative,
            ["version"] = version,
            ["source"] = text,
        };
        if (!string.IsNullOrWhiteSpace(symbol)) data["symbol"] = symbol;
        if (startLine is not null) data["startLine"] = startLine;
        if (endLine is not null) data["endLine"] = endLine;
        return data;
    }

    /* --------------------------------------------------------------- applyEdit */

    /// <summary>
    /// §3 idempotency: a retry carrying the same `idempotencyKey` gets the FIRST final
    /// result verbatim instead of a second write or a spurious -32001. Keyed by
    /// sessionId:key, pruned when the session goes away.
    /// </summary>
    private Task<JsonObject> ApplyEditIdempotentAsync(JsonObject parameters, CancellationToken cancellationToken) =>
        WithIdempotencyAsync("oumv/applyEdit", parameters, item => ApplyEditAsync(item, cancellationToken), cancellationToken);

    private async Task<JsonObject> WithIdempotencyAsync(
        string method, JsonObject parameters, Func<JsonObject, Task<JsonObject>> invoke, CancellationToken cancellationToken)
    {
        var key = OumvJson.Str(parameters["idempotencyKey"])?.Trim();
        if (string.IsNullOrEmpty(key)) return await invoke(parameters);

        var sessionId = OumvJson.Str(parameters["sessionId"]) ?? "default";
        var cacheKey = sessionId + ":" + key;
        var paramsHash = CanonicalParamsHash(method, parameters);
        var done = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        while (_keyedRequests.GetOrAdd(cacheKey, done) is var running && running != done)
            await running.Task.WaitAsync(cancellationToken);
        try
        {
            return await ReplayOrRunAsync(cacheKey, paramsHash, parameters, invoke);
        }
        finally
        {
            _keyedRequests.TryRemove(cacheKey, out _);
            done.SetResult();
        }
    }

    private async Task<JsonObject> ReplayOrRunAsync(
        string cacheKey, string paramsHash, JsonObject parameters, Func<JsonObject, Task<JsonObject>> invoke)
    {
        if (_idempotency.TryGetValue(cacheKey, out var cached))
        {
            if (_time.GetUtcNow() - cached.StoredAt > IdempotencyTtl)
            {
                _idempotency.TryRemove(cacheKey, out _);
            }
            else
            {
                // A reused key with different params is -32001, never a replay.
                if (cached.ParamsHash != paramsHash)
                    throw OumvException.Conflict(
                        "CONFLICT_DETECTED: idempotencyKey was already used for a different request",
                        new Dictionary<string, object?> { ["reason"] = "idempotency_key_reused" });
                return (JsonObject)cached.Result.DeepClone();
            }
        }

        var result = await invoke(parameters);
        PruneIdempotency();
        _idempotency[cacheKey] = (_time.GetUtcNow(), paramsHash, result.DeepClone());
        return result;
    }

    private Task<JsonObject> PreviewEditIdempotentAsync(JsonObject parameters, CancellationToken cancellationToken) =>
        WithIdempotencyAsync("oumv/previewEdit", parameters, item => Task.FromResult(PreviewEdit(item)), cancellationToken);

    /// <summary>§3: SHA-256 of method plus canonical params, minus retry-variable envelope fields.</summary>
    private static string CanonicalParamsHash(string method, JsonObject parameters)
    {
        var clone = (JsonObject)parameters.DeepClone();
        clone.Remove("sessionId");
        clone.Remove("requestId");
        clone.Remove("timeoutMs");
        clone.Remove("idempotencyKey");
        var canonical = method + "\n" + CanonicalJson(clone);
        return Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(canonical))).ToLowerInvariant();
    }

    /// <summary>Stable JSON: object keys sorted, so a retry with reordered fields hashes equally.</summary>
    private static string CanonicalJson(JsonNode? node)
    {
        switch (node)
        {
            case null:
                return "null";
            case JsonObject obj:
                var entries = obj
                    .OrderBy(kvp => kvp.Key, StringComparer.Ordinal)
                    .Select(kvp => JsonSerializer.Serialize(kvp.Key) + ":" + CanonicalJson(kvp.Value));
                return "{" + string.Join(",", entries) + "}";
            case JsonArray array:
                return "[" + string.Join(",", array.Select(CanonicalJson)) + "]";
            default:
                return node.ToJsonString();
        }
    }

    /// <summary>Drops expired and dead-session replay entries, then evicts to the cap.</summary>
    private void PruneIdempotency()
    {
        var now = _time.GetUtcNow();
        // Validate with the same credential binding the session was created with:
        // a binding-less Validate treats a token-bound session as dead and removes it.
        var binding = OumvSessions.Fingerprint(_options.AuthToken);
        foreach (var entry in _idempotency)
        {
            var separator = entry.Key.IndexOf(':');
            var sessionId = separator < 0 ? entry.Key : entry.Key[..separator];
            if (now - entry.Value.StoredAt > IdempotencyTtl || !Sessions.Validate(sessionId, binding))
                _idempotency.TryRemove(entry.Key, out _);
        }
        if (_idempotency.Count <= IdempotencyLimit) return;
        foreach (var entry in _idempotency.OrderBy(e => e.Value.StoredAt).Take(_idempotency.Count - IdempotencyLimit))
            _idempotency.TryRemove(entry.Key, out _);
    }

    private async Task<JsonObject> ApplyEditAsync(JsonObject parameters, CancellationToken cancellationToken)
    {
        if (!_options.EnableMutations)
            throw new OumvException(OumvErrorCode.PermissionDenied, "PERMISSION_DENIED: mutate capability is disabled by policy");

        // Wire 1.5.0: a request carrying `edits` is a multi-file atomic batch.
        if (parameters["edits"] is JsonArray edits)
        {
            // Wire 1.7.0: verify needs one unambiguous edited file. A batch that also
            // asks for a verdict is refused instead of silently skipping it — a client
            // must never believe a probe ran when it did not.
            if (parameters["verify"] is JsonObject)
                throw OumvException.Validation(
                    "VALIDATION_FAILED: verify is not supported on an applyEdit batch; send a single edit or call verify separately",
                    new Dictionary<string, object?> { ["reason"] = "verify_not_batchable" });
            lock (_editLock)
            {
                var batchTargets = edits.OfType<JsonObject>()
                    .Select(e => OumvJson.Str(e["path"]) ?? OumvJson.Str(e["filePath"]))
                    .Where(p => !string.IsNullOrWhiteSpace(p))
                    .Select(p => Path.IsPathRooted(p!) ? Path.GetFullPath(p!) : Path.GetFullPath(Path.Combine(_editor.Root, p!)))
                    .ToList();
                using var fileLocks = OumvDescriptorRegistry.AcquireCanonicalFileLocks(batchTargets);
                return ApplyEditBatch(parameters, edits);
            }
        }

        JsonObject result;
        lock (_editLock)
        {
            var singleTargets = new List<string>();
            var p1 = OumvJson.Str(parameters["path"]) ?? OumvJson.Str(parameters["filePath"]);
            if (!string.IsNullOrWhiteSpace(p1))
                singleTargets.Add(Path.IsPathRooted(p1) ? Path.GetFullPath(p1) : Path.GetFullPath(Path.Combine(_editor.Root, p1)));
            var p2 = OumvJson.Str(parameters["renameTo"]);
            if (!string.IsNullOrWhiteSpace(p2))
                singleTargets.Add(Path.IsPathRooted(p2) ? Path.GetFullPath(p2) : Path.GetFullPath(Path.Combine(_editor.Root, p2)));
            using var fileLocks = OumvDescriptorRegistry.AcquireCanonicalFileLocks(singleTargets);
            result = ApplyEditSingle(parameters);
        }
        PublishState(
            OumvJson.Str(result["path"]) ?? string.Empty,
            (OumvJson.Str(parameters["mode"]) ?? "replace").ToLowerInvariant(),
            OumvJson.Str(parameters["sessionId"]));
        return await AttachInlineVerifyAsync(result, parameters, cancellationToken);
    }

    /// <summary>
    /// Wire 1.7.0 §4.3: after a single-file edit applied, run the caller's
    /// verification object in-process (the same object as `oumv/verify`) and report
    /// exactly one of `verify` (the verdict) or `verifyError` ({code,message,data?}).
    /// The edit is already on disk and is never rolled back because the probe failed
    /// or could not run.
    /// </summary>
    private async Task<JsonObject> AttachInlineVerifyAsync(
        JsonObject result, JsonObject parameters, CancellationToken cancellationToken)
    {
        if (parameters["verify"] is not JsonObject verifyRequest) return result;

        try
        {
            result["verify"] = await VerifyAsync(verifyRequest, cancellationToken);
        }
        catch (OumvException error)
        {
            result["verifyError"] = OumvErrorJson(error);
        }
        catch (Exception unexpected)
        {
            // An in-process probe must never turn a successful edit into an RPC error.
            result["verifyError"] = OumvErrorJson(
                OumvException.Internal($"INTERNAL_ERROR: {unexpected.Message}"));
        }
        return result;
    }

    /// <summary>The wire shape of a nested error object: {code, message, data?}.</summary>
    private static JsonObject OumvErrorJson(OumvException error)
    {
        var payload = new JsonObject { ["code"] = error.Code, ["message"] = error.Message };
        if (error.Details.Count > 0)
        {
            var data = new JsonObject();
            foreach (var (key, value) in error.Details) data[key] = OumvJson.ToNode(value);
            payload["data"] = data;
        }
        return payload;
    }

    /// <summary>
    /// §4.3: `mode` is mandatory whenever `symbol`, `hunks` or `renameTo` is present.
    /// Without it the request defaults to replace, which ignores the field and writes
    /// `replacement` as the WHOLE file — a symbol edit used to truncate every other
    /// declaration in the target.
    /// </summary>
    private static void RequireModeForScopedFields(JsonObject item)
    {
        var rawMode = OumvJson.Str(item["mode"]);
        var mode = (rawMode ?? "replace").Trim().ToLowerInvariant();
        if (mode.Length > 0 && mode != "replace") return;
        if (!string.IsNullOrWhiteSpace(OumvJson.Str(item["symbol"])))
            throw Invalid("mode is required when symbol is present; send mode='symbol' (replace would ignore it and overwrite the whole file)",
                new Dictionary<string, object?> { ["reason"] = "mode_required_with_symbol" });
        if (item["hunks"] is JsonArray hunks && hunks.Count > 0)
            throw Invalid("mode is required when hunks is present; send mode='patch' (replace would ignore it and overwrite the whole file)",
                new Dictionary<string, object?> { ["reason"] = "mode_required_with_hunks" });
        if (!string.IsNullOrWhiteSpace(OumvJson.Str(item["renameTo"])))
            throw Invalid("mode is required when renameTo is present; send mode='rename' (replace would ignore it and overwrite the whole file)",
                new Dictionary<string, object?> { ["reason"] = "mode_required_with_rename_to" });
    }

    private JsonObject ApplyEditSingle(JsonObject parameters)
    {
        var path = OumvJson.Str(parameters["path"]) ?? throw Invalid("path is required");
        var absolute = _editor.Resolve(path);
        var mode = (OumvJson.Str(parameters["mode"]) ?? "replace").ToLowerInvariant();
        RequireModeForScopedFields(parameters);
        var replacement = OumvJson.Str(parameters["replacement"]);
        var expectedVersion = OumvJson.Str(parameters["expectedVersion"])?.Trim();
        var symbol = OumvJson.Str(parameters["symbol"]);
        var renameTo = OumvJson.Str(parameters["renameTo"]);

        switch (mode)
        {
            case "create":
            {
                if (string.IsNullOrEmpty(replacement))
                    throw OumvException.Validation("replacement is required for mode=create",
                        new Dictionary<string, object?> { ["reason"] = "replacement_required" });
                if (!string.IsNullOrEmpty(expectedVersion))
                    throw OumvException.Validation("VALIDATION_FAILED: expectedVersion must be omitted for mode=create",
                        new Dictionary<string, object?> { ["reason"] = "create_forbids_version" });
                if (File.Exists(absolute) || Directory.Exists(absolute))
                    throw OumvException.Conflict("CONFLICT_DETECTED: file already exists; use mode=replace with its version",
                        new Dictionary<string, object?> { ["reason"] = "file_exists" });
                var syntax = _editor.Check(absolute, replacement);
                if (syntax.Status == "failed") throw SyntaxError(syntax);
                _editor.Write(absolute, replacement);
                return OumvJson.Obj(
                    ("status", "APPLIED"), ("path", _editor.Relative(absolute)), ("newVersion", OumvJson.Sha256(replacement)),
                    ("syntaxCheck", SyntaxJson(syntax)), ("created", true));
            }

            case "patch":
            {
                if (!File.Exists(absolute)) throw OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}");
                var current = _editor.ReadText(absolute);
                var currentVersion = OumvJson.Sha256(current);
                // §4.3 guard order: splice + syntax-check the result (step 3) before
                // the expectedVersion rules (steps 4-5).
                var patched = _editor.ApplyHunks(current, parameters["hunks"] as JsonArray);
                var syntax = _editor.Check(absolute, patched);
                if (syntax.Status == "failed") throw SyntaxError(syntax);
                if (string.IsNullOrEmpty(expectedVersion))
                    throw OumvException.Validation(
                        "VALIDATION_FAILED: expectedVersion is required to edit an existing file — call oumv/getSource (or observe L3) and pass its version",
                        new Dictionary<string, object?> { ["reason"] = "expected_version_required", ["current"] = currentVersion });
                if (expectedVersion != currentVersion)
                {
                    var diff = OccConflictDiff(patched, current);
                    throw OumvException.Conflict($"version mismatch: expected {expectedVersion}, current is {currentVersion}",
                        new Dictionary<string, object?> { ["reason"] = "version_mismatch", ["expected"] = expectedVersion, ["current"] = currentVersion, ["changedLines"] = diff.ChangedLines, ["compactDiff"] = diff.CompactDiff });
                }
                var backup = _editor.Backup(absolute, Encoding.UTF8.GetBytes(current));
                _editor.Write(absolute, patched);
                return OumvJson.Obj(
                    ("status", "APPLIED"), ("path", _editor.Relative(absolute)), ("newVersion", OumvJson.Sha256(patched)),
                    ("syntaxCheck", SyntaxJson(syntax)), ("hunksApplied", (parameters["hunks"] as JsonArray)!.Count))
                    .With("backupPath", backup);
            }

            case "delete":
            {
                if (!string.IsNullOrEmpty(replacement))
                    throw OumvException.Validation("VALIDATION_FAILED: replacement must be omitted for mode=delete",
                        new Dictionary<string, object?> { ["reason"] = "replacement_forbidden" });
                if (!File.Exists(absolute)) throw OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}");
                var current = File.ReadAllBytes(absolute);
                if (string.IsNullOrEmpty(expectedVersion))
                    throw OumvException.Validation("VALIDATION_FAILED: expectedVersion is required to delete a file",
                        new Dictionary<string, object?> { ["reason"] = "expected_version_required", ["path"] = path });
                if (expectedVersion != SourceEditor.Version(current))
                    throw OumvException.Conflict("CONFLICT_DETECTED: version mismatch on delete",
                        new Dictionary<string, object?> { ["reason"] = "version_mismatch" });
                File.Delete(absolute);
                return OumvJson.Obj(
                    ("status", "APPLIED"), ("path", _editor.Relative(absolute)),
                    ("syntaxCheck", OumvJson.Obj(("status", "skipped"))), ("deleted", true));
            }

            case "rename":
            {
                if (string.IsNullOrWhiteSpace(renameTo))
                    throw OumvException.Validation("VALIDATION_FAILED: renameTo is required for mode=rename",
                        new Dictionary<string, object?> { ["reason"] = "rename_to_required" });
                if (!string.IsNullOrEmpty(replacement))
                    throw OumvException.Validation("VALIDATION_FAILED: replacement must be omitted for mode=rename",
                        new Dictionary<string, object?> { ["reason"] = "replacement_forbidden" });
                var target = _editor.Resolve(renameTo);
                if (!File.Exists(absolute)) throw OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}");
                if (File.Exists(target) || Directory.Exists(target))
                    throw OumvException.Conflict("CONFLICT_DETECTED: rename target already exists",
                        new Dictionary<string, object?> { ["reason"] = "target_exists", ["renameTo"] = renameTo });
                var current = File.ReadAllBytes(absolute);
                if (string.IsNullOrEmpty(expectedVersion))
                    throw OumvException.Validation("VALIDATION_FAILED: expectedVersion is required to rename a file",
                        new Dictionary<string, object?> { ["reason"] = "expected_version_required", ["path"] = path });
                if (expectedVersion != SourceEditor.Version(current))
                    throw OumvException.Conflict("CONFLICT_DETECTED: version mismatch on rename",
                        new Dictionary<string, object?> { ["reason"] = "version_mismatch" });
                var directory = Path.GetDirectoryName(target);
                if (!string.IsNullOrEmpty(directory)) Directory.CreateDirectory(directory);
                File.Move(absolute, target);
                return OumvJson.Obj(
                    ("status", "APPLIED"), ("path", _editor.Relative(absolute)), ("newPath", _editor.Relative(target)),
                    ("syntaxCheck", OumvJson.Obj(("status", "skipped"))));
            }

            case "symbol":
            {
                if (string.IsNullOrWhiteSpace(symbol))
                    throw OumvException.Validation("VALIDATION_FAILED: symbol is required for mode=symbol",
                        new Dictionary<string, object?> { ["reason"] = "symbol_required" });
                if (!File.Exists(absolute)) throw OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}");
                var current = _editor.ReadText(absolute);
                var currentVersion = OumvJson.Sha256(current);
                // §4.3 guard order: build + syntax-check the patched text (step 3)
                // before the expectedVersion rules (steps 4-5).
                var patched = _editor.ReplaceSymbol(absolute, current, symbol, replacement ?? string.Empty);
                var syntax = _editor.Check(absolute, patched);
                if (syntax.Status == "failed") throw SyntaxError(syntax);
                if (string.IsNullOrEmpty(expectedVersion))
                    throw OumvException.Validation("VALIDATION_FAILED: expectedVersion is required to edit a symbol",
                        new Dictionary<string, object?> { ["reason"] = "expected_version_required", ["path"] = path });
                if (expectedVersion != currentVersion)
                {
                    var diff = OccConflictDiff(patched, current);
                    throw OumvException.Conflict($"version mismatch: expected {expectedVersion}, current is {currentVersion}",
                        new Dictionary<string, object?> { ["reason"] = "version_mismatch", ["expected"] = expectedVersion, ["current"] = currentVersion, ["changedLines"] = diff.ChangedLines, ["compactDiff"] = diff.CompactDiff });
                }
                var backup = _editor.Backup(absolute, Encoding.UTF8.GetBytes(current));
                _editor.Write(absolute, patched);
                return OumvJson.Obj(
                    ("status", "APPLIED"), ("path", _editor.Relative(absolute)), ("symbol", symbol),
                    ("newVersion", OumvJson.Sha256(patched)), ("syntaxCheck", SyntaxJson(syntax)))
                    .With("backupPath", backup);
            }

            default:
            {
                if (mode != "replace")
                    throw OumvException.Unsupported($"UNSUPPORTED_CAPABILITY: unknown applyEdit mode {mode}",
                        new Dictionary<string, object?> { ["reason"] = "unknown_mode" });
                if (string.IsNullOrEmpty(replacement))
                    throw OumvException.Validation("VALIDATION_FAILED: replacement is required for mode=replace",
                        new Dictionary<string, object?> { ["reason"] = "replacement_required" });
                if (!File.Exists(absolute)) throw OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}");
                var current = File.ReadAllBytes(absolute);
                var currentVersion = SourceEditor.Version(current);
                // §4.3 guard order: syntax pre-flight (step 3) before the
                // expectedVersion rules (steps 4-5).
                var syntax = _editor.Check(absolute, replacement);
                if (syntax.Status == "failed") throw SyntaxError(syntax);
                if (string.IsNullOrEmpty(expectedVersion))
                    throw OumvException.Validation(
                        "VALIDATION_FAILED: expectedVersion is required to edit an existing file — call oumv/getSource (or observe L3) and pass its version",
                        new Dictionary<string, object?> { ["reason"] = "expected_version_required", ["current"] = currentVersion });
                if (expectedVersion != currentVersion)
                {
                    var currentText = Encoding.UTF8.GetString(current);
                    var diff = OccConflictDiff(replacement, currentText);
                    throw OumvException.Conflict($"version mismatch: expected {expectedVersion}, current is {currentVersion}",
                        new Dictionary<string, object?> { ["reason"] = "version_mismatch", ["expected"] = expectedVersion, ["current"] = currentVersion, ["changedLines"] = diff.ChangedLines, ["compactDiff"] = diff.CompactDiff });
                }
                var backup = _editor.Backup(absolute, current);
                _editor.Write(absolute, replacement);
                return OumvJson.Obj(
                    ("status", "APPLIED"), ("path", _editor.Relative(absolute)), ("newVersion", OumvJson.Sha256(replacement)),
                    ("syntaxCheck", SyntaxJson(syntax)))
                    .With("backupPath", backup);
            }
        }
    }

    private sealed record StagedEdit(
        string Absolute, string Relative, string Content, byte[]? Previous, bool Created, int HunksApplied, bool HasUtf8Bom);

    /// <summary>Multi-file atomic edit (wire 1.5.0): stage everything, then write, then report per item.</summary>
    private JsonObject ApplyEditBatch(JsonObject parameters, JsonArray edits)
    {
        if (edits.Count == 0 || edits.Count > 16)
            throw OumvException.Validation("VALIDATION_FAILED: edits must hold 1..16 items",
                new Dictionary<string, object?> { ["reason"] = "batch_size", ["count"] = edits.Count });

        var sessionId = OumvJson.Str(parameters["sessionId"]);
        var staged = new List<StagedEdit>(edits.Count);
        var seen = new Dictionary<string, int>(OperatingSystem.IsWindows() || OperatingSystem.IsMacOS() ? StringComparer.OrdinalIgnoreCase : StringComparer.Ordinal);

        for (var index = 0; index < edits.Count; index++)
        {
            var item = edits[index] as JsonObject ?? new JsonObject();
            var path = OumvJson.Str(item["path"])?.Trim() ?? string.Empty;
            var fail = new Func<OumvException, OumvException>(error =>
            {
                error.Details["editIndex"] = index;
                if (path.Length > 0) error.Details["path"] = path;
                return error;
            });

            if (path.Length == 0)
                throw fail(OumvException.Validation("INVALID_PARAMS: path is required",
                    new Dictionary<string, object?> { ["reason"] = "path_required" }));

            var absolute = _editor.Resolve(path);
            var key = _editor.CanonicalKey(absolute);
            if (seen.TryGetValue(key, out var previousIndex))
                throw fail(OumvException.Validation(
                    $"VALIDATION_FAILED: duplicate path in batch (also item {previousIndex})",
                    new Dictionary<string, object?> { ["reason"] = "duplicate_path" }));
            seen[key] = index;

            var mode = (OumvJson.Str(item["mode"]) ?? "replace").ToLowerInvariant();
            try
            {
                RequireModeForScopedFields(item);
            }
            catch (OumvException error)
            {
                throw fail(error);
            }
            if (mode is not ("replace" or "create" or "patch"))
                throw fail(OumvException.Unsupported(
                    $"UNSUPPORTED_CAPABILITY: applyEdit batch mode {mode} (only replace/create/patch are atomic)",
                    new Dictionary<string, object?> { ["reason"] = "unknown_mode" }));

            var replacement = OumvJson.Str(item["replacement"]);
            var expectedVersion = OumvJson.Str(item["expectedVersion"])?.Trim();

            if (mode == "create")
            {
                if (string.IsNullOrEmpty(replacement))
                    throw fail(OumvException.Validation("VALIDATION_FAILED: replacement is required for mode=create",
                        new Dictionary<string, object?> { ["reason"] = "replacement_required" }));
                if (!string.IsNullOrEmpty(expectedVersion))
                    throw fail(OumvException.Validation("VALIDATION_FAILED: expectedVersion must be omitted for mode=create",
                        new Dictionary<string, object?> { ["reason"] = "create_forbids_version" }));
                if (File.Exists(absolute) || Directory.Exists(absolute))
                    throw fail(OumvException.Conflict("CONFLICT_DETECTED: file already exists; use mode=replace with its version",
                        new Dictionary<string, object?> { ["reason"] = "file_exists" }));
                var syntax = _editor.Check(absolute, replacement);
                if (syntax.Status == "failed") throw fail(SyntaxError(syntax));
                staged.Add(new StagedEdit(absolute, _editor.Relative(absolute), replacement, null, true, 0, false));
                continue;
            }

            if (!File.Exists(absolute))
                throw fail(OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}"));
            var rawBytes = File.ReadAllBytes(absolute);
            var hasUtf8Bom = rawBytes.Length >= 3 && rawBytes[0] == 0xEF && rawBytes[1] == 0xBB && rawBytes[2] == 0xBF;
            var current = Encoding.UTF8.GetString(hasUtf8Bom ? rawBytes.AsSpan(3) : rawBytes);
            var currentVersion = SourceEditor.Version(rawBytes);

            // §4.3 guard order: the syntax pre-flight (step 3) runs before the
            // expectedVersion rules (steps 4-5) — the resulting bytes are known
            // first, the version is asserted second.
            string stagedContent;
            var hunksApplied = 0;
            if (mode == "patch")
            {
                var hunks = item["hunks"] as JsonArray;
                if (hunks is null || hunks.Count == 0)
                    throw fail(OumvException.Validation("VALIDATION_FAILED: hunks is required for mode=patch",
                        new Dictionary<string, object?> { ["reason"] = "hunks_required" }));
                try { stagedContent = _editor.ApplyHunks(current, hunks); }
                catch (OumvException hunkError) { throw fail(hunkError); }
                hunksApplied = hunks.Count;
            }
            else
            {
                if (string.IsNullOrEmpty(replacement))
                    throw fail(OumvException.Validation("VALIDATION_FAILED: replacement is required for mode=replace",
                        new Dictionary<string, object?> { ["reason"] = "replacement_required" }));
                stagedContent = replacement;
            }
            var stagedSyntax = _editor.Check(absolute, stagedContent);
            if (stagedSyntax.Status == "failed") throw fail(SyntaxError(stagedSyntax));

            if (string.IsNullOrEmpty(expectedVersion))
                throw fail(OumvException.Validation("VALIDATION_FAILED: expectedVersion is required to edit an existing file",
                    new Dictionary<string, object?> { ["reason"] = "expected_version_required", ["current"] = currentVersion }));
            if (expectedVersion != currentVersion)
            {
                var diff = OccConflictDiff(stagedContent, current);
                throw fail(OumvException.Conflict($"version mismatch: expected {expectedVersion}, current is {currentVersion}",
                    new Dictionary<string, object?> { ["reason"] = "version_mismatch", ["expected"] = expectedVersion, ["current"] = currentVersion, ["changedLines"] = diff.ChangedLines, ["compactDiff"] = diff.CompactDiff }));
            }

            staged.Add(new StagedEdit(absolute, _editor.Relative(absolute), stagedContent, rawBytes, false, hunksApplied, hasUtf8Bom));
        }

        var written = new List<StagedEdit>(staged.Count);
        for (var index = 0; index < staged.Count; index++)
        {
            var edit = staged[index];
            try
            {
                _editor.WritePreservingBom(edit.Absolute, edit.Content, edit.HasUtf8Bom);
                written.Add(edit);
            }
            catch (Exception writeError)
            {
                var failures = new List<string>();
                for (var i = written.Count - 1; i >= 0; i--)
                {
                    var done = written[i];
                    try
                    {
                        if (done.Created) File.Delete(done.Absolute);
                        else SourceEditor.WriteBytes(done.Absolute, done.Previous!);
                    }
                    catch (Exception restoreError)
                    {
                        failures.Add($"{done.Relative}: {restoreError.Message}");
                    }
                }

                var error = OumvException.Internal($"failed to persist edit: {writeError.Message}",
                    new Dictionary<string, object?>
                    {
                        ["editIndex"] = index,
                        ["path"] = edit.Relative,
                        ["rolledBack"] = written.Count > 0 && failures.Count == 0,
                    });
                if (failures.Count > 0) error.Details["rollbackErrors"] = failures;
                throw error;
            }
        }

        var results = new JsonArray();
        foreach (var edit in staged)
        {
            var newPayload = new UTF8Encoding(false).GetBytes(edit.Content);
            byte[] finalBytes;
            if (edit.HasUtf8Bom)
            {
                finalBytes = new byte[3 + newPayload.Length];
                finalBytes[0] = 0xEF;
                finalBytes[1] = 0xBB;
                finalBytes[2] = 0xBF;
                Buffer.BlockCopy(newPayload, 0, finalBytes, 3, newPayload.Length);
            }
            else
            {
                finalBytes = newPayload;
            }
            var entry = OumvJson.Obj(("path", edit.Relative), ("newVersion", SourceEditor.Version(finalBytes)));
            if (edit.Created) entry["created"] = true;
            if (edit.HunksApplied > 0) entry["hunksApplied"] = edit.HunksApplied;
            results.Add(entry);
            PublishState(edit.Relative, edit.Created ? "create" : edit.HunksApplied > 0 ? "patch" : "replace", sessionId);
        }

        return OumvJson.Obj(("status", "APPLIED"), ("edits", results));
    }

    private static OumvException SyntaxError(SyntaxCheck check) =>
        OumvException.Syntax($"SYNTAX_ERROR: pre-flight syntax check failed: {check.Error}",
            new Dictionary<string, object?>
            {
                ["syntaxCheck"] = OumvJson.Obj(("status", check.Status), ("tool", check.Tool), ("error", check.Error)),
            });

    private static JsonNode SyntaxJson(SyntaxCheck check) => check.Status == "skipped"
        ? OumvJson.Obj(("status", "skipped"))
        : OumvJson.Obj(("status", check.Status), ("tool", check.Tool));

    /* ------------------------------------------------------------------ verify */

    private async Task<JsonNode> VerifyAsync(JsonObject parameters, CancellationToken cancellationToken)
    {
        var sandboxRequested = parameters["sandbox"] is JsonObject sandbox && OumvJson.Str(sandbox["mode"]) == "rollback";
        if (sandboxRequested && !_sandbox.HasEngine)
            throw OumvException.Unsupported("UNSUPPORTED_CAPABILITY: verify.sandboxRollback is not available in this app",
                new Dictionary<string, object?> { ["reason"] = "capability_not_advertised" });

        var steps = parameters["steps"] as JsonArray;
        var headers = ReadHeaders(parameters["headers"]);
        if (sandboxRequested) headers["X-TokenSafe-Dry-Run"] = "true";

        var seObj = parameters["sideEffects"] as JsonObject;
        var seSession = OumvJson.Str(parameters["sandboxSession"]);
        var seTraceparent = OumvJson.Str(parameters["traceparent"]);
        SideEffectScope? seScope = null;
        if (seObj is not null || !string.IsNullOrEmpty(seSession) || !string.IsNullOrEmpty(seTraceparent) || sandboxRequested)
        {
            var allow = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            if (seObj?["allowHosts"] is JsonArray arr)
                foreach (var h in arr) { var s = OumvJson.Str(h); if (!string.IsNullOrEmpty(s)) allow.Add(s); }
            seScope = new SideEffectScope
            {
                Mode = OumvJson.Str(seObj?["mode"]) ?? "fail_closed",
                AllowHosts = allow,
                SandboxSession = seSession,
                Traceparent = seTraceparent,
            };
        }

        var stopwatch = Stopwatch.StartNew();
        using var _seToken = seScope is not null ? OumvOutboundSideEffectHandler.Enter(seScope) : null;
        var (outcome, results) = await _sandbox.RunAsync(_services, async services =>
        {
            var collected = new List<(JsonObject Step, JsonNode? Body)>();
            if (steps is { Count: > 0 })
            {
                foreach (var step in steps)
                {
                    if (step is not JsonObject stepObject) continue;
                    var ran = await RunVerifyStepAsync(stepObject, headers, services, cancellationToken);
                    var (stepStatus, stepMismatches) = VerifyExpect.Evaluate(
                        stepObject["expect"] as JsonObject, (int)ran.Step["statusCode"]!, ran.Body);
                    ran.Step["transportStatus"] = ran.Step["status"]!.DeepClone();
                    ran.Step["assertionStatus"] = stepStatus;
                    if (stepMismatches.Count > 0)
                    {
                        ran.Step["assertionMismatches"] = MismatchesJson(stepMismatches);
                        ran.Step["status"] = "failed";
                    }
                    collected.Add(ran);
                }
            }
            else
            {
                collected.Add(await RunVerifyStepAsync(parameters, headers, services, cancellationToken));
            }
            return collected;
        }, cancellationToken);
        stopwatch.Stop();

        var transportPassed = results is { Count: > 0 } && results.All(ran => (int)ran.Step["statusCode"]! < 400);
        var (last, parsedBody) = results is { Count: > 0 } ? results[^1] : default;
        var (assertionStatus, mismatches) = VerifyExpect.Evaluate(parameters["expect"] as JsonObject,
            last?["statusCode"] is not null ? (int)last["statusCode"]! : 0, parsedBody);
        if (results?.Any(ran => OumvJson.Str(ran.Step["assertionStatus"]) == "failed") == true) assertionStatus = "failed";
        var passed = transportPassed && assertionStatus != "failed" && seScope?.Blocked != true;
        var payload = OumvJson.Obj(
            ("status", passed ? "passed" : "failed"),
            ("transportStatus", transportPassed ? "passed" : "failed"),
            ("assertionStatus", assertionStatus),
            ("target", OumvJson.Str(parameters["target"]) ?? string.Empty),
            ("statusCode", last?["statusCode"]?.DeepClone()),
            ("diff", OumvJson.Obj(("statusCode", last?["statusCode"]?.DeepClone()))),
            ("timings", OumvJson.Obj(("t_action_ms", Math.Round(stopwatch.Elapsed.TotalMilliseconds, 3)),
                ("t_total_ms", Math.Round(stopwatch.Elapsed.TotalMilliseconds, 3)))),
            ("durationMs", Math.Round(stopwatch.Elapsed.TotalMilliseconds, 3)),
            ("scope", ScopeJson(outcome)),
            ("rollbackStatus", outcome.RollbackStatus));

        if (steps is { Count: > 0 } && results is not null)
            payload["steps"] = new JsonArray(results.Select(ran => (JsonNode)ran.Step.DeepClone()).ToArray());
        if (outcome.RolledBack)
        {
            payload["rolledBack"] = true;
            payload["dbDiff"] = OumvJson.Obj(("rollback", true), ("driver", _sandbox.Driver));
        }
        if (mismatches.Count > 0)
        {
            payload["assertionMismatches"] = MismatchesJson(mismatches);
        }
        if (seScope is not null)
        {
            if (seScope.Captured.Count > 0)
            {
                payload["sideEffectsCaptured"] = new JsonArray(seScope.Captured.Select(c => (JsonNode)OumvJson.Obj(
                    ("kind", c.Kind), ("target", c.Target), ("action", c.Action),
                    ("method", c.Method), ("topic", c.Topic), ("summary", c.Summary))).ToArray());
            }
            if (!string.IsNullOrEmpty(seScope.SandboxSession))
                payload["sandboxSession"] = seScope.SandboxSession;
            if (seScope.Blocked)
                payload["faultOrigin"] = "sandbox";
        }
        if (outcome.ConstraintViolation is { } cv)
        {
            var dbObj = payload["dbDiff"] as JsonObject ?? OumvJson.Obj(("rollback", outcome.RolledBack), ("driver", _sandbox.Driver));
            dbObj["constraintViolation"] = OumvJson.Obj(
                ("kind", cv.Kind), ("table", cv.Table), ("column", cv.Column), ("constraint", cv.Constraint), ("sqlState", cv.SqlState));
            payload["dbDiff"] = dbObj;
            payload["faultOrigin"] = "application";
        }
        if (outcome.Errors.Count > 0)
            payload["rollbackErrors"] = new JsonArray(outcome.Errors.Select(error => (JsonNode)JsonValue.Create(error)!).ToArray());

        return payload;
    }

    private static JsonArray MismatchesJson(List<AssertionMismatch> mismatches) =>
        new(mismatches.Select(m => (JsonNode)OumvJson.Obj(
            ("path", m.Path), ("op", m.Op), ("message", m.Message))).ToArray());

    private static JsonObject ScopeJson(SandboxOutcome outcome)
    {
        var notExecuted = new List<string> { "real network" };
        // "persistent database state" leaves the list only when the rollback was observed.
        if (outcome.RollbackStatus != "verified") notExecuted.Add("persistent database state");
        return OumvJson.Obj(
            ("dispatch", "in-process"),
            ("checked", new[] { "in-memory endpoint dispatch", "status code" }),
            ("notExecuted", notExecuted),
            ("notSupported", new[] { "browser DOM" }));
    }

    /// <summary>The step as reported, plus the parsed full body: the reported one is an excerpt.</summary>
    private async Task<(JsonObject Step, JsonNode? Body)> RunVerifyStepAsync(
        JsonObject step, Dictionary<string, string> headers, IServiceProvider services, CancellationToken cancellationToken)
    {
        var target = OumvJson.Str(step["target"]) ?? throw Invalid("target is required for verify");
        var (method, path) = EndpointCatalog.SplitTarget(target);
        var entry = _catalog.Match(target)
            ?? throw OumvException.NotFound($"RESOURCE_NOT_FOUND: no endpoint matches {target}");

        var payload = step["payload"];
        var body = payload switch
        {
            null => null,
            JsonValue value when value.TryGetValue<string>(out var text) => text,
            _ => payload.ToJsonString(),
        };

        var stepWatch = Stopwatch.StartNew();
        var dispatch = await _catalog.DispatchAsync(entry, method, path, body, headers, services, cancellationToken);
        stepWatch.Stop();
        RecordTrace(method, target, dispatch.StatusCode, stepWatch.Elapsed.TotalMilliseconds);

        JsonNode? parsed = null;
        try { parsed = JsonNode.Parse(dispatch.Body); } catch (JsonException) { /* not JSON: only statusCode can be asserted */ }
        return (OumvJson.Obj(
            ("target", target),
            ("method", method),
            ("path", path),
            ("statusCode", dispatch.StatusCode),
            ("status", dispatch.StatusCode < 400 ? "passed" : "failed"),
            ("durationMs", Math.Round(stepWatch.Elapsed.TotalMilliseconds, 3)),
            ("responseBody", dispatch.Body.Length > 2000 ? dispatch.Body[..2000] : dispatch.Body)), parsed);
    }

    /* ------------------------------------- wire 1.6.0 (§3 cancellation, §4.4/§14) */

    /// <summary>§3 cancellation: best-effort, and an unknown id is a result, not an error.</summary>
    private JsonNode Cancel(JsonObject parameters)
    {
        var sessionId = OumvJson.Str(parameters["sessionId"]) ?? string.Empty;
        var requestId = OumvJson.Str(parameters["requestId"])?.Trim();
        var target = OumvJson.Str(parameters["target"])?.Trim();
        if (string.IsNullOrEmpty(requestId) && string.Equals(target, "last", StringComparison.OrdinalIgnoreCase))
            _lastRequestIdBySession.TryGetValue(sessionId, out requestId);
        if (string.IsNullOrEmpty(requestId))
        {
            throw OumvException.Validation("VALIDATION_FAILED: requestId is required (or target=\"last\")",
                new Dictionary<string, object?> { ["reason"] = "request_id_required" });
        }

        var cancelKey = $"{sessionId}\0{requestId}";
        if (_inFlight.TryGetValue(cancelKey, out var source))
        {
            try { source.Cancel(); } catch (ObjectDisposedException) { /* finished between lookup and cancel */ }
            return OumvJson.Obj(("cancelled", true), ("requestId", requestId));
        }
        return OumvJson.Obj(("cancelled", false), ("requestId", requestId));
    }

    /// <summary>§4.4 dry-run: the applyEdit guard chain without a single byte written.</summary>
    private JsonObject PreviewEdit(JsonObject parameters)
    {
        if (!_options.EnableMutations)
            throw new OumvException(OumvErrorCode.PermissionDenied, "PERMISSION_DENIED: mutate capability is disabled by policy");

        var previews = new JsonArray();
        if (parameters["edits"] is JsonArray edits)
        {
            if (edits.Count == 0 || edits.Count > 16)
            {
                throw OumvException.Validation("VALIDATION_FAILED: edits must hold 1..16 items",
                    new Dictionary<string, object?> { ["reason"] = "edits_size" });
            }
            foreach (var item in edits.OfType<JsonObject>()) previews.Add(PreviewSingle(item));
        }
        else
        {
            previews.Add(PreviewSingle(parameters));
        }

        return OumvJson.Obj(("status", "PREVIEW"), ("applied", false), ("previews", previews), ("files", previews.Count));
    }

    private JsonObject PreviewSingle(JsonObject parameters)
    {
        var path = OumvJson.Str(parameters["path"]) ?? throw Invalid("path is required");
        var absolute = _editor.Resolve(path);
        var relative = _editor.Relative(absolute);
        var mode = (OumvJson.Str(parameters["mode"]) ?? "replace").ToLowerInvariant();
        RequireModeForScopedFields(parameters);
        var replacement = OumvJson.Str(parameters["replacement"]);
        var expectedVersion = OumvJson.Str(parameters["expectedVersion"])?.Trim();
        var symbol = OumvJson.Str(parameters["symbol"]);
        var renameTo = OumvJson.Str(parameters["renameTo"]);

        switch (mode)
        {
            case "create":
            {
                if (string.IsNullOrEmpty(replacement))
                    throw OumvException.Validation("replacement is required for mode=create",
                        new Dictionary<string, object?> { ["reason"] = "replacement_required" });
                if (!string.IsNullOrEmpty(expectedVersion))
                    throw OumvException.Validation("VALIDATION_FAILED: expectedVersion must be omitted for mode=create",
                        new Dictionary<string, object?> { ["reason"] = "create_forbids_version" });
                if (File.Exists(absolute) || Directory.Exists(absolute))
                    throw OumvException.Conflict("CONFLICT_DETECTED: file already exists; use mode=replace with its version",
                        new Dictionary<string, object?> { ["reason"] = "file_exists" });
                var createSyntax = _editor.Check(absolute, replacement);
                if (createSyntax.Status == "failed") throw SyntaxError(createSyntax);
                return OumvJson.Obj(
                    ("path", relative), ("mode", "create"), ("wouldApply", true), ("created", true),
                    ("newVersion", OumvJson.Sha256(replacement)), ("syntaxCheck", SyntaxJson(createSyntax)));
            }

            case "delete":
            {
                if (!string.IsNullOrEmpty(replacement))
                    throw OumvException.Validation("VALIDATION_FAILED: replacement must be omitted for mode=delete",
                        new Dictionary<string, object?> { ["reason"] = "replacement_forbidden" });
                if (!File.Exists(absolute)) throw OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}");
                RequireVersion(absolute, expectedVersion, path);
                return OumvJson.Obj(("path", relative), ("mode", "delete"), ("wouldApply", true), ("deleted", true));
            }

            case "rename":
            {
                if (string.IsNullOrWhiteSpace(renameTo))
                    throw OumvException.Validation("VALIDATION_FAILED: renameTo is required for mode=rename",
                        new Dictionary<string, object?> { ["reason"] = "rename_to_required" });
                var target = _editor.Resolve(renameTo);
                if (!File.Exists(absolute)) throw OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}");
                if (File.Exists(target) || Directory.Exists(target))
                    throw OumvException.Conflict("CONFLICT_DETECTED: rename target already exists",
                        new Dictionary<string, object?> { ["reason"] = "target_exists", ["renameTo"] = renameTo });
                RequireVersion(absolute, expectedVersion, path);
                return OumvJson.Obj(
                    ("path", relative), ("mode", "rename"), ("wouldApply", true), ("newPath", _editor.Relative(target)));
            }

            case "symbol":
            {
                if (string.IsNullOrWhiteSpace(symbol))
                    throw OumvException.Validation("VALIDATION_FAILED: symbol is required for mode=symbol",
                        new Dictionary<string, object?> { ["reason"] = "symbol_required" });
                if (!File.Exists(absolute)) throw OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}");
                var current = _editor.ReadText(absolute);
                RequireVersion(absolute, expectedVersion, path, current);
                var patched = _editor.ReplaceSymbol(absolute, current, symbol, replacement ?? string.Empty);
                var syntax = _editor.Check(absolute, patched);
                if (syntax.Status == "failed") throw SyntaxError(syntax);
                return OumvJson.Obj(
                    ("path", relative), ("mode", "symbol"), ("symbol", symbol), ("wouldApply", true),
                    ("newVersion", OumvJson.Sha256(patched)), ("syntaxCheck", SyntaxJson(syntax)));
            }

            case "patch":
            {
                if (!File.Exists(absolute)) throw OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}");
                var current = _editor.ReadText(absolute);
                RequireVersion(absolute, expectedVersion, path, current);
                var patched = _editor.ApplyHunks(current, parameters["hunks"] as JsonArray);
                var syntax = _editor.Check(absolute, patched);
                if (syntax.Status == "failed") throw SyntaxError(syntax);
                return OumvJson.Obj(
                    ("path", relative), ("mode", "patch"), ("wouldApply", true),
                    ("newVersion", OumvJson.Sha256(patched)), ("hunksApplied", (parameters["hunks"] as JsonArray)!.Count),
                    ("syntaxCheck", SyntaxJson(syntax)));
            }

            default:
            {
                if (mode != "replace")
                    throw OumvException.Unsupported($"UNSUPPORTED_CAPABILITY: unknown applyEdit mode {mode}",
                        new Dictionary<string, object?> { ["reason"] = "unknown_mode" });
                if (string.IsNullOrEmpty(replacement))
                    throw OumvException.Validation("VALIDATION_FAILED: replacement is required for mode=replace",
                        new Dictionary<string, object?> { ["reason"] = "replacement_required" });
                if (!File.Exists(absolute)) throw OumvException.NotFound($"RESOURCE_NOT_FOUND: {path}");
                RequireVersion(absolute, expectedVersion, path);
                var syntax = _editor.Check(absolute, replacement);
                if (syntax.Status == "failed") throw SyntaxError(syntax);
                return OumvJson.Obj(
                    ("path", relative), ("mode", "replace"), ("wouldApply", true),
                    ("newVersion", OumvJson.Sha256(replacement)), ("syntaxCheck", SyntaxJson(syntax)));
            }
        }
    }

    private void RequireVersion(string absolute, string? expectedVersion, string path, string? currentText = null)
    {
        var current = currentText is null ? SourceEditor.Version(File.ReadAllBytes(absolute)) : OumvJson.Sha256(currentText);
        if (string.IsNullOrEmpty(expectedVersion))
        {
            throw OumvException.Validation(
                "VALIDATION_FAILED: expectedVersion is required to edit an existing file — call oumv/getSource (or observe L3) and pass its version",
                new Dictionary<string, object?> { ["reason"] = "expected_version_required", ["current"] = current });
        }
        if (expectedVersion != current)
        {
            throw OumvException.Conflict($"version mismatch: expected {expectedVersion}, current is {current}",
                new Dictionary<string, object?> { ["reason"] = "version_mismatch", ["expected"] = expectedVersion, ["current"] = current });
        }
    }

    /* ---------------------------------------------------- §14.1 oumv/index */

    private static readonly HashSet<string> IndexedExtensions = new(StringComparer.OrdinalIgnoreCase)
    {
        ".cs", ".fs", ".vb", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
        ".py", ".go", ".java", ".kt", ".php", ".rb", ".rs", ".swift", ".vue", ".svelte",
    };

    private static readonly System.Text.RegularExpressions.Regex SymbolPattern =
        new("[A-Za-z_][A-Za-z0-9_]*", System.Text.RegularExpressions.RegexOptions.Compiled);

    /// <summary>
    /// §14.1 repo-wide symbol search: exact &gt; prefix &gt; qualified-suffix &gt; substring,
    /// ranked from the files a build would read — no index file, no stale cache.
    /// </summary>
    private JsonObject IndexSymbols(JsonObject parameters)
    {
        var query = OumvJson.Str(parameters["query"])?.Trim();
        if (string.IsNullOrEmpty(query))
            throw new OumvException(OumvErrorCode.InvalidParams, "INVALID_PARAMS: query is required",
                new Dictionary<string, object?> { ["reason"] = "query_required" });
        var limit = Math.Clamp(OumvJson.Int(parameters["limit"]) ?? 20, 1, 100);

        var matches = new List<(int Rank, string Symbol, string Path, int Line)>();
        var filesScanned = 0;
        var truncated = false;
        var root = _editor.Root;
        if (Directory.Exists(root))
        {
            var pending = new Stack<string>();
            pending.Push(root);
            while (pending.Count > 0 && filesScanned < 2000)
            {
                var dir = pending.Pop();
                IEnumerable<string> children;
                try { children = Directory.EnumerateFileSystemEntries(dir); }
                catch (Exception) { continue; }
                foreach (var child in children)
                {
                    if (Directory.Exists(child))
                    {
                        if (!DigestSkipDirectories.Contains(Path.GetFileName(child))) pending.Push(child);
                        continue;
                    }
                    if (!IndexedExtensions.Contains(Path.GetExtension(child))) continue;
                    FileInfo info;
                    try { info = new FileInfo(child); } catch (Exception) { continue; }
                    if (info.Length == 0 || info.Length > 512 * 1024) continue;
                    filesScanned++;
                    string[] lines;
                    try { lines = File.ReadAllLines(child, Encoding.UTF8); }
                    catch (Exception) { continue; }
                    var relative = Path.GetRelativePath(root, child).Replace('\\', '/');
                    for (var lineIndex = 0; lineIndex < lines.Length; lineIndex++)
                    {
                        foreach (System.Text.RegularExpressions.Match match in SymbolPattern.Matches(lines[lineIndex]))
                        {
                            var rank = Rank(match.Value, query);
                            if (rank == 0) continue;
                            matches.Add((rank, match.Value, relative, lineIndex + 1));
                        }
                    }
                }
            }
        }

        var ordered = matches
            .Where(match => match.Rank > 0)
            .OrderByDescending(match => match.Rank)
            .ThenBy(match => match.Symbol.Length)
            .ThenBy(match => match.Path, StringComparer.Ordinal)
            .ThenBy(match => match.Line)
            .ToList();
        if (ordered.Count > limit) truncated = true;

        var array = new JsonArray();
        foreach (var match in ordered.Take(limit))
        {
            array.Add(OumvJson.Obj(
                ("symbol", match.Symbol), ("path", match.Path), ("line", match.Line),
                ("kind", "symbol"), ("rank", match.Rank)));
        }
        return OumvJson.Obj(("matches", array), ("truncated", truncated), ("filesScanned", filesScanned));
    }

    private static int Rank(string candidate, string query)
    {
        if (candidate.Equals(query, StringComparison.OrdinalIgnoreCase)) return 4;
        if (candidate.StartsWith(query, StringComparison.OrdinalIgnoreCase)) return 3;
        if (candidate.EndsWith(query, StringComparison.OrdinalIgnoreCase)) return 2;
        if (candidate.Contains(query, StringComparison.OrdinalIgnoreCase)) return 1;
        return 0;
    }

    /* ---------------------------------------------------- §14.3 oumv/build */

    private static bool RepoBuildPolicyTrusted()
    {
        var raw = (Environment.GetEnvironmentVariable("TOKENSAFE_OUMV_ALLOW_REPO_BUILD") ?? string.Empty).Trim().ToLowerInvariant();
        return raw is "1" or "true" or "yes";
    }

    private IEnumerable<string> TrustedBuildPolicyPaths()
    {
        if (RepoBuildPolicyTrusted())
        {
            yield return Path.Combine(_editor.Root, ".tokensafe", "oumv.json");
        }
        var home = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        if (!string.IsNullOrWhiteSpace(home))
        {
            yield return Path.Combine(home, ".tokensafe", "oumv.json");
        }
    }

    private static IReadOnlyList<string> TokenizeCommand(string command)
    {
        var argv = new List<string>();
        var current = new System.Text.StringBuilder();
        var inToken = false;
        char quote = '\0';
        for (var i = 0; i < command.Length; i++)
        {
            var ch = command[i];
            if (ch == '\0')
                throw new OumvException(OumvErrorCode.InvalidParams, "INVALID_PARAMS: build command contains NUL byte");
            if (quote != '\0')
            {
                if (ch == quote)
                {
                    quote = '\0';
                    inToken = true;
                }
                else if (quote == '"' && ch == '\\' && i + 1 < command.Length)
                {
                    current.Append(command[++i]);
                    inToken = true;
                }
                else
                {
                    current.Append(ch);
                    inToken = true;
                }
                continue;
            }
            if (ch is '\'' or '"')
            {
                quote = ch;
                inToken = true;
                continue;
            }
            if (ch == '\\' && i + 1 < command.Length)
            {
                current.Append(command[++i]);
                inToken = true;
                continue;
            }
            if (char.IsWhiteSpace(ch))
            {
                if (inToken)
                {
                    argv.Add(current.ToString());
                    current.Clear();
                    inToken = false;
                }
                continue;
            }
            current.Append(ch);
            inToken = true;
        }
        if (quote != '\0')
            throw new OumvException(OumvErrorCode.InvalidParams, "INVALID_PARAMS: unterminated quote in build command");
        if (inToken) argv.Add(current.ToString());
        if (argv.Count == 0)
            throw new OumvException(OumvErrorCode.InvalidParams, "INVALID_PARAMS: empty build command");
        return argv;
    }

    /// <summary>§14.3 allowlist: option, env and trusted user/opted-in repo oumv.json build.allowlist.</summary>
    private HashSet<string> BuildAllowlistEntries()
    {
        var entries = new HashSet<string>(StringComparer.Ordinal) { "true", "false" };
        foreach (var entry in _options.BuildAllowlist ?? Array.Empty<string>())
            entries.Add((entry ?? string.Empty).Trim());
        foreach (var entry in (Environment.GetEnvironmentVariable("TOKENSAFE_OUMV_BUILD_ALLOWLIST") ?? string.Empty).Split(','))
            entries.Add(entry.Trim());
        foreach (var policyPath in TrustedBuildPolicyPaths())
        {
            try
            {
                if (!File.Exists(policyPath)) continue;
                var raw = File.ReadAllText(policyPath);
                if (JsonNode.Parse(raw) is JsonObject policy && policy["build"]?["allowlist"] is JsonArray list)
                {
                    foreach (var node in list) entries.Add((OumvJson.Str(node) ?? string.Empty).Trim());
                }
            }
            catch
            {
                // Unreadable policy file: keep other configured entries.
            }
        }
        entries.Remove(string.Empty);
        return entries;
    }

    /// <summary>
    /// The command THIS project declared, or null. Trusted policy <c>commands.build</c>
    /// wins; otherwise a Makefile <c>build</c> target or a .NET solution/project
    /// is the project's own entry point. Nothing declared means an honest skip;
    /// the runtime never substitutes a tool it prefers.
    /// </summary>
    private (string Command, IReadOnlyList<string> Argv, string Source)? ProjectBuildCommand()
    {
        foreach (var policyPath in TrustedBuildPolicyPaths())
        {
            try
            {
                if (!File.Exists(policyPath)) continue;
                var raw = File.ReadAllText(policyPath);
                if (JsonNode.Parse(raw) is JsonObject policy)
                {
                    var declared = policy["commands"]?["build"] ?? policy["build"]?["command"];
                    if (declared is JsonArray array)
                    {
                        var argv = array.Select(node => (OumvJson.Str(node) ?? string.Empty).Trim())
                            .Where(part => part.Length > 0)
                            .ToList();
                        if (argv.Count > 0)
                        {
                            var display = string.Join(" ", argv.Select(QuoteArg));
                            return (display, argv, "policy");
                        }
                    }
                    else if (OumvJson.Str(declared) is { } text && text.Trim().Length > 0)
                    {
                        var trimmed = text.Trim();
                        return (trimmed, TokenizeCommand(trimmed), "policy");
                    }
                }
            }
            catch
            {
                // No/invalid policy file: try next source.
            }
        }
        try
        {
            var makefile = Path.Combine(_editor.Root, "Makefile");
            if (File.Exists(makefile))
            {
                foreach (var line in File.ReadLines(makefile))
                {
                    if (line.StartsWith('\t') || line.StartsWith('#')) continue;
                    var colon = line.IndexOf(':');
                    if (colon > 0 && line[..colon].Trim() == "build")
                        return ("make build", new[] { "make", "build" }, "project");
                }
            }
            if (Directory.EnumerateFiles(_editor.Root, "*.sln").Any()
                || Directory.EnumerateFiles(_editor.Root, "*.csproj").Any())
            {
                return ("dotnet build", new[] { "dotnet", "build" }, "project");
            }
        }
        catch
        {
            // Unreadable manifest: nothing declared.
        }
        return null;
    }

    private static string QuoteArg(string arg) =>
        arg.Length > 0 && arg.All(ch => char.IsLetterOrDigit(ch) || "_-.:/\\@%+=,".Contains(ch))
            ? arg
            : "'" + arg.Replace("'", "'\\''") + "'";

    private async Task<JsonNode> BuildAsync(JsonObject parameters, CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var requested = OumvJson.Str(parameters["command"])?.Trim();
        string command;
        IReadOnlyList<string> argv;
        string source;
        if (!string.IsNullOrEmpty(requested))
        {
            command = requested;
            source = "client";
            // §14.3: check allowlist BEFORE tokenizing so disallowed commands fail with security_violation.
            if (!BuildAllowlistEntries().Contains(requested))
            {
                throw new OumvException(
                    OumvErrorCode.SecurityViolation,
                    "SECURITY_VIOLATION: build command is not in the configured allowlist " +
                    "(set TOKENSAFE_OUMV_BUILD_ALLOWLIST or trusted ~/.tokensafe/oumv.json build.allowlist)",
                    new Dictionary<string, object?>
                    {
                        ["reason"] = "build_command_not_allowed",
                        ["command"] = requested,
                    });
            }
            argv = TokenizeCommand(requested);
        }
        else if (!string.IsNullOrEmpty(_options.BuildCommand))
        {
            command = _options.BuildCommand;
            argv = TokenizeCommand(_options.BuildCommand);
            source = "option";
        }
        else
        {
            var declared = ProjectBuildCommand();
            if (declared is null)
            {
                return OumvJson.Obj(
                    ("status", "skipped"), ("command", "none"), ("commandSource", "none"),
                    ("diagnostics", new JsonArray()),
                    ("skipReason", "no build command is declared in this project; set TOKENSAFE_OUMV_ALLOW_REPO_BUILD=1 for .tokensafe/oumv.json or pass params.command"));
            }
            command = declared.Value.Command;
            argv = declared.Value.Argv;
            source = declared.Value.Source;
        }
        if (argv.Count == 0)
        {
            throw OumvException.Validation("VALIDATION_FAILED: build command is empty",
                new Dictionary<string, object?> { ["reason"] = "invalid_command" });
        }
        var timeoutMs = Math.Clamp(OumvJson.Int(parameters["timeoutMs"]) ?? 120_000, 1_000, 600_000);

        var startInfo = new ProcessStartInfo
        {
            FileName = argv[0],
            WorkingDirectory = _editor.Root,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
        };
        for (var i = 1; i < argv.Count; i++)
        {
            startInfo.ArgumentList.Add(argv[i]);
        }

        var stopwatch = Stopwatch.StartNew();
        using var process = new Process { StartInfo = startInfo };
        try
        {
            process.Start();
        }
        catch (Exception error)
        {
            return OumvJson.Obj(
                ("status", "failed"), ("command", command), ("diagnostics", new JsonArray()),
                ("error", $"could not start the command: {error.Message}"));
        }

        const int BuildOutputCap = 4 * 1024 * 1024;
        static async Task<string> ReadBoundedAsync(StreamReader reader, int cap, CancellationToken ct)
        {
            var sb = new StringBuilder();
            var buffer = new char[8192];
            while (true)
            {
                var n = await reader.ReadAsync(buffer.AsMemory(0, buffer.Length), ct);
                if (n <= 0) break;
                var remaining = cap - sb.Length;
                if (remaining > 0) sb.Append(buffer, 0, Math.Min(n, remaining));
            }
            return sb.ToString();
        }

        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(timeoutMs);
        var stdoutTask = ReadBoundedAsync(process.StandardOutput, BuildOutputCap, timeout.Token);
        var stderrTask = ReadBoundedAsync(process.StandardError, BuildOutputCap, timeout.Token);
        var timedOut = false;
        // §3: an expired budget is -32008 with reason=timeout, never a status field.
        try
        {
            await process.WaitForExitAsync(timeout.Token);
        }
        catch (OperationCanceledException)
        {
            try { process.Kill(entireProcessTree: true); } catch (Exception) { /* already gone */ }
            // §3: a cancel is -32008 reason="cancelled", never a fabricated "timeout"
            // verdict for a build the runtime itself stopped.
            if (cancellationToken.IsCancellationRequested)
                throw new OumvException(
                    OumvErrorCode.RuntimeUnavailable,
                    "RUNTIME_UNAVAILABLE: request cancelled",
                    new Dictionary<string, object?> { ["reason"] = "cancelled" });
            timedOut = true;
        }
        stopwatch.Stop();

        string stdout;
        string stderr;
        try { stdout = await stdoutTask; } catch (OperationCanceledException) { stdout = string.Empty; }
        try { stderr = await stderrTask; } catch (OperationCanceledException) { stderr = string.Empty; }
        var diagnostics = ParseDiagnostics(stdout, stderr);
        if (timedOut)
        {
            throw new OumvException(-32008,
                $"RUNTIME_UNAVAILABLE: build timed out after {timeoutMs} ms",
                new Dictionary<string, object?> { ["reason"] = "timeout" });
        }
        var exitCode = process.ExitCode;
        return OumvJson.Obj(
            ("status", timedOut ? "timeout" : exitCode == 0 ? "passed" : "failed"),
            ("command", command),
            ("commandSource", source),
            ("exitCode", exitCode),
            ("diagnostics", diagnostics),
            ("durationMs", Math.Round(stopwatch.Elapsed.TotalMilliseconds, 3)),
            ("truncated", stdout.Length + stderr.Length > 64_000));
    }

    private static readonly System.Text.RegularExpressions.Regex DiagnosticPattern =
        new("^(?<file>[^\\r\\n:]+?)\\((?(?:\\d+),(?:\\d+)|:(?:\\d+))\\)?:\\s*(?<severity>error|warning)\\b(?<rest>.*)$",
            System.Text.RegularExpressions.RegexOptions.Compiled | System.Text.RegularExpressions.RegexOptions.IgnoreCase);

    private static JsonArray ParseDiagnostics(string stdout, string stderr)
    {
        var diagnostics = new JsonArray();
        var lines = (stderr + "\n" + stdout).Split('\n', StringSplitOptions.RemoveEmptyEntries);
        foreach (var raw in lines)
        {
            var line = raw.TrimEnd();
            if (line.Length == 0) continue;
            var match = DiagnosticPattern.Match(line);
            if (match.Success)
            {
                diagnostics.Add(OumvJson.Obj(
                    ("severity", match.Groups["severity"].Value.ToLowerInvariant()),
                    ("path", match.Groups["file"].Value.Trim()),
                    ("message", match.Groups["rest"].Value.Trim().TrimStart(':', ' '))));
            }
            else if (line.Contains(": error", StringComparison.OrdinalIgnoreCase))
            {
                diagnostics.Add(OumvJson.Obj(("severity", "error"), ("message", line)));
            }
            else if (line.Contains(": warning", StringComparison.OrdinalIgnoreCase))
            {
                diagnostics.Add(OumvJson.Obj(("severity", "warning"), ("message", line)));
            }
            if (diagnostics.Count >= 200) break;
        }
        return diagnostics;
    }

    /* ---------------------------------------------------- §14.2 oumv/query */

    private async Task<JsonNode> QueryAsync(JsonObject parameters, CancellationToken cancellationToken)
    {
        var sql = OumvJson.Str(parameters["sql"])?.Trim();
        if (string.IsNullOrEmpty(sql))
            throw OumvException.Validation("VALIDATION_FAILED: sql is required", new Dictionary<string, object?> { ["reason"] = "sql_required" });
        if (!IsReadOnlySql(sql))
        {
            throw new OumvException(OumvErrorCode.SecurityViolation,
                "SECURITY_VIOLATION: only read-only statements are allowed",
                new Dictionary<string, object?> { ["reason"] = "query_forbidden" });
        }
        var limit = Math.Clamp(OumvJson.Int(parameters["limit"]) ?? 100, 1, 1000);
        var outcome = await _sandbox.QueryAsync(_services, sql, limit, cancellationToken);

        var rows = new JsonArray();
        foreach (var row in outcome.Rows)
        {
            var cells = new JsonArray();
            foreach (var value in row) cells.Add(OumvJson.ToNode(value));
            rows.Add(cells);
        }
        var columns = new JsonArray();
        foreach (var column in outcome.Columns) columns.Add(JsonValue.Create(column));
        return OumvJson.Obj(
            ("columns", columns), ("rows", rows), ("rowCount", outcome.Rows.Count),
            ("truncated", outcome.Truncated), ("driver", _sandbox.Driver));
    }

    /// <summary>
    /// Null when the text is malformed, or when PostgreSQL, MySQL, SQLite and SQL Server
    /// would tokenize it differently: refused, never guessed.
    /// </summary>
    private static string? StripSqlCommentsAndStrings(string sql)
    {
        var sb = new System.Text.StringBuilder(sql.Length);
        var n = sql.Length;
        var i = 0;
        // Inside [...] SQLite and SQL Server read an identifier where PostgreSQL reads a
        // subscript. Both agree again at `]`, unless a literal or comment hides it.
        var inBracket = false;
        while (i < n)
        {
            var ch = sql[i];
            var next = i + 1 < n ? sql[i + 1] : '\0';
            var start = i;
            if (ch == '-' && next == '-')
            {
                // MySQL needs whitespace after `--`; otherwise it is arithmetic.
                if (i + 2 < n && !" \t\r\n\v\f".Contains(sql[i + 2])) return null;
                i += 2;
                while (i < n && sql[i] != '\n') i++;
                var comment = sql[start..i];
                if (comment.EndsWith('\r')) comment = comment[..^1];
                // PostgreSQL also ends the comment at a bare CR.
                if (comment.Contains('\r') || (inBracket && comment.Contains(']'))) return null;
                sb.Append(' ');
                continue;
            }
            if (ch == '#')
            {
                return null;
            }
            if (ch == '$')
            {
                if (next == '$') return null;
                if (char.IsLetter(next) || next == '_' || next >= '\u0080')
                {
                    var j = i + 2;
                    while (j < n && (char.IsLetterOrDigit(sql[j]) || sql[j] == '_' || sql[j] >= '\u0080')) j++;
                    if (j < n && sql[j] == '$') return null;
                }
            }
            if (ch == '/' && next == '*')
            {
                // MySQL / MariaDB executable comment.
                if (sql.AsSpan(i + 2).StartsWith("!") || sql.AsSpan(i + 2).StartsWith("M!")) return null;
                i += 2;
                var closed = false;
                while (i + 1 < n)
                {
                    if (sql[i] == '/' && sql[i + 1] == '*') return null;
                    if (sql[i] == '*' && sql[i + 1] == '/')
                    {
                        i += 2;
                        closed = true;
                        break;
                    }
                    i++;
                }
                if (!closed || (inBracket && sql[start..i].Contains(']'))) return null;
                sb.Append(' ');
                continue;
            }
            if (ch is '\'' or '"' or '`')
            {
                var quote = ch;
                i++;
                var closed = false;
                while (i < n)
                {
                    var cur = sql[i];
                    if (quote != '`' && cur == '\\' && i + 1 < n && sql[i + 1] == quote)
                    {
                        return null;
                    }
                    if (cur == quote)
                    {
                        if (i + 1 < n && sql[i + 1] == quote)
                        {
                            i += 2;
                            continue;
                        }
                        i++;
                        closed = true;
                        break;
                    }
                    i++;
                }
                if (!closed || (inBracket && sql[start..i].Contains(']'))) return null;
                sb.Append(quote == '\'' ? " ' ' " : " _QID_ ");
                continue;
            }
            if (ch == '[') inBracket = true;
            if (ch == ']')
            {
                // SQL Server escapes a bracket as ]]; elsewhere it closes two levels.
                if (next == ']') return null;
                inBracket = false;
            }
            sb.Append(ch);
            i++;
        }
        return sb.ToString();
    }

    private static bool IsReadOnlySql(string sql)
    {
        var rawStripped = StripSqlCommentsAndStrings(sql);
        if (rawStripped is null) return false;
        var stripped = System.Text.RegularExpressions.Regex.Replace(rawStripped, "\\s+", " ").Trim().ToUpperInvariant();
        while (stripped.EndsWith(';')) stripped = stripped[..^1].TrimEnd();
        if (string.IsNullOrEmpty(stripped)) return false;
        if (stripped.Contains(';')) return false;

        var match = System.Text.RegularExpressions.Regex.Match(stripped, "^[A-Z]+");
        if (!match.Success) return false;
        var keyword = match.Value;
        if (keyword is not ("SELECT" or "EXPLAIN" or "PRAGMA" or "WITH"))
            return false;

        if (System.Text.RegularExpressions.Regex.IsMatch(
                stripped,
                "\\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|REPLACE|MERGE|UPSERT|CALL|DO|SET|LOCK|EXEC|EXECUTE|ATTACH|DETACH|VACUUM|REINDEX|GRANT|REVOKE|COPY|LOAD|IMPORT|LOAD_FILE|LO_EXPORT|LO_IMPORT|PG_READ_FILE|PG_READ_BINARY_FILE|PG_LS_DIR|PG_STAT_FILE|PG_WRITE_FILE|DBLINK|DBLINK_EXEC|PG_TERMINATE_BACKEND|PG_CANCEL_BACKEND|SET_CONFIG|COMMIT|ROLLBACK|BEGIN|RELEASE|SAVEPOINT|WRITABLE_SCHEMA)\\b")
            || System.Text.RegularExpressions.Regex.IsMatch(stripped, "\\bINTO\\s+(OUTFILE|DUMPFILE)\\b")
            // A call through a quoted name ("pg_read_file"(...)) is invisible to the list above.
            || System.Text.RegularExpressions.Regex.IsMatch(stripped, "_QID_\\s*\\("))
        {
            return false;
        }

        if (keyword == "PRAGMA" && (stripped.Contains('=') || stripped.Contains('(')
            || System.Text.RegularExpressions.Regex.IsMatch(
                stripped,
                "^PRAGMA\\s+(?:[A-Z0-9_]+\\.)?(WRITABLE_SCHEMA|JOURNAL_MODE|SYNCHRONOUS|FOREIGN_KEYS|TEMP_STORE|LOCKING_MODE|AUTO_VACUUM|USER_VERSION|APPLICATION_ID|QUERY_ONLY|WAL_CHECKPOINT|BUSY_TIMEOUT|CACHE_SIZE|MMAP_SIZE|OPTIMIZE|INCREMENTAL_VACUUM|SHRINK_MEMORY|RECURSIVE_TRIGGERS|IGNORE_CHECK_CONSTRAINTS|TRUSTED_SCHEMA)\\b")))
        {
            return false;
        }

        return true;
    }

    private static (List<int> ChangedLines, string CompactDiff) OccConflictDiff(string expectedText, string actualText, int maxLines = 20)
    {
        var expLines = expectedText.Replace("\r\n", "\n").Split('\n');
        var actLines = actualText.Replace("\r\n", "\n").Split('\n');
        var limit = Math.Max(expLines.Length, actLines.Length);
        var changedLines = new List<int>();
        var diffLines = new List<string>();
        for (var i = 0; i < limit; i++)
        {
            var hasExp = i < expLines.Length;
            var hasAct = i < actLines.Length;
            var exp = hasExp ? expLines[i] : "";
            var act = hasAct ? actLines[i] : "";
            if (hasExp && hasAct && exp == act) continue;
            var lineNo = i + 1;
            changedLines.Add(lineNo);
            if (diffLines.Count < maxLines)
            {
                var expS = exp.Length > 120 ? exp[..120] : exp;
                var actS = act.Length > 120 ? act[..120] : act;
                if (hasExp && hasAct) diffLines.Add($"L{lineNo}: -{expS} | +{actS}");
                else if (!hasExp) diffLines.Add($"L{lineNo}: +{actS}");
                else diffLines.Add($"L{lineNo}: -{expS}");
            }
        }
        var compact = string.Join("\n", diffLines);
        if (compact.Length > 2048) compact = compact[..2033] + "\n...(truncated)";
        return (changedLines, compact);
    }

    private static Dictionary<string, string> ReadHeaders(JsonNode? node)
    {
        var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        if (node is JsonObject obj)
            foreach (var (key, value) in obj)
                if (OumvJson.Str(value) is { } text)
                    headers[key] = text;
        return headers;
    }
}

internal static class JsonObjectExtensions
{
    /// <summary>Adds an optional field only when it has a value.</summary>
    public static JsonObject With(this JsonObject obj, string key, object? value)
    {
        if (value is not null) obj[key] = OumvJson.ToNode(value);
        return obj;
    }
}
