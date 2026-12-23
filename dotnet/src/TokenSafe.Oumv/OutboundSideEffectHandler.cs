using System.Net;
using System.Text;

namespace TokenSafe.Oumv;

public sealed record SideEffectRecord(string Kind, string Target, string Action,
    string? Method = null, string? Topic = null, string? Summary = null);

public sealed class SideEffectBlockedException : InvalidOperationException
{
    public SideEffectBlockedException(string message) : base(message) { }
}

public sealed class SideEffectScope
{
    public string Mode { get; init; } = "fail_closed";
    public HashSet<string> AllowHosts { get; init; } = new(StringComparer.OrdinalIgnoreCase);
    public string? SandboxSession { get; init; }
    public string? Traceparent { get; init; }
    public List<SideEffectRecord> Captured { get; } = new();
    public bool Blocked { get; set; }

    public bool IsHostAllowed(Uri? uri)
    {
        if (uri is null) return false;
        var host = uri.Host.ToLowerInvariant();
        if (host is "127.0.0.1" or "localhost" or "::1") return true;
        var hostPort = uri.IsDefaultPort ? host : $"{host}:{uri.Port}";
        return AllowHosts.Contains(host) || AllowHosts.Contains(hostPort);
    }
}

/// <summary>
/// HttpClient DelegatingHandler enforcing OUMV outbound side-effect policy during sandboxed verify.
/// Propagates X-OUMV-Sandbox-Session and traceparent to loopback/allowlisted hosts.
/// </summary>
public sealed class OumvOutboundSideEffectHandler : DelegatingHandler
{
    private static readonly AsyncLocal<SideEffectScope?> ActiveScope = new();

    public OumvOutboundSideEffectHandler() { }
    public OumvOutboundSideEffectHandler(HttpMessageHandler innerHandler) : base(innerHandler) { }

    public static SideEffectScope? Current => ActiveScope.Value;

    public static IDisposable Enter(SideEffectScope scope)
    {
        var prev = ActiveScope.Value;
        ActiveScope.Value = scope;
        return new ScopeRestore(prev);
    }

    private sealed class ScopeRestore(SideEffectScope? prev) : IDisposable
    {
        public void Dispose() => ActiveScope.Value = prev;
    }

    protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        var scope = ActiveScope.Value;
        if (scope is null) return await base.SendAsync(request, cancellationToken);

        var uri = request.RequestUri;
        var target = uri is null ? "" : $"{uri.Authority}{uri.AbsolutePath}";
        var method = request.Method.Method;

        if (scope.IsHostAllowed(uri))
        {
            if (!string.IsNullOrEmpty(scope.SandboxSession))
                request.Headers.TryAddWithoutValidation("X-OUMV-Sandbox-Session", scope.SandboxSession);
            if (!string.IsNullOrEmpty(scope.Traceparent))
                request.Headers.TryAddWithoutValidation("traceparent", scope.Traceparent);
            scope.Captured.Add(new SideEffectRecord("http", target, "allowed", Method: method));
            return await base.SendAsync(request, cancellationToken);
        }

        if (scope.Mode == "allow")
        {
            scope.Captured.Add(new SideEffectRecord("http", target, "allowed", Method: method));
            return await base.SendAsync(request, cancellationToken);
        }

        if (scope.Mode == "record_stub")
        {
            scope.Captured.Add(new SideEffectRecord("http", target, "stubbed", Method: method, Summary: "outbound HTTP stubbed by sandbox"));
            return new HttpResponseMessage(HttpStatusCode.OK)
            {
                Content = new StringContent("{\"oumv_stub\":true}", Encoding.UTF8, "application/json"),
            };
        }

        scope.Blocked = true;
        scope.Captured.Add(new SideEffectRecord("http", target, "blocked", Method: method, Summary: "outbound HTTP blocked by fail_closed sandbox"));
        throw new SideEffectBlockedException($"OUMV_SIDE_EFFECT_BLOCKED: {method} {target}");
    }

    public static void GuardBrokerPublish(string broker, string topic)
    {
        var scope = ActiveScope.Value;
        if (scope is null) return;
        var target = $"{broker}://{topic}";
        if (scope.Mode == "allow")
        {
            scope.Captured.Add(new SideEffectRecord("broker", target, "allowed", Topic: topic));
            return;
        }
        if (scope.Mode == "record_stub")
        {
            scope.Captured.Add(new SideEffectRecord("broker", target, "stubbed", Topic: topic, Summary: "broker publish suppressed by sandbox"));
            return;
        }
        scope.Blocked = true;
        scope.Captured.Add(new SideEffectRecord("broker", target, "blocked", Topic: topic, Summary: "broker publish blocked by fail_closed sandbox"));
        throw new SideEffectBlockedException($"OUMV_SIDE_EFFECT_BLOCKED: broker {target}");
    }
}
