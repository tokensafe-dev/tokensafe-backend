using System.Text.RegularExpressions;
using Microsoft.AspNetCore.Http;

namespace TokenSafe.Oumv;

/// <summary>
/// Browser cross-site policy shared by every OUMV binding (HTTP RPC, preflight, SSE, WS):
/// <list type="bullet">
///   <item>an <c>Origin</c>, when present, must be loopback (<c>localhost</c>, <c>*.localhost</c>,
///   <c>127.0.0.0/8</c>, <c>[::1]</c>; http/https, any port) or exactly match the allowlist;
///   the literal <c>null</c> is refused;</item>
///   <item>without a token the <c>Host</c> name must be loopback or allowlisted, so a
///   DNS-rebound name cannot reach a tokenless runtime;</item>
///   <item>CORS reflects the accepted origin only, never <c>*</c>.</item>
/// </list>
/// Allowlists come from <see cref="OumvOptions.AllowedOrigins"/>/<see cref="OumvOptions.AllowedHosts"/>
/// plus the <c>OUMV_ALLOWED_ORIGINS</c>/<c>OUMV_ALLOWED_HOSTS</c> environment variables.
/// </summary>
public sealed class OumvCrossSiteGuard
{
    public const string OriginNotAllowed = "origin_not_allowed";
    public const string HostNotAllowed = "host_not_allowed";

    private static readonly Regex Ipv4 = new(@"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$", RegexOptions.CultureInvariant);

    private readonly HashSet<string> _origins;
    private readonly HashSet<string> _hosts;

    public OumvCrossSiteGuard(OumvOptions options)
        : this(
            options.AllowedOrigins.Concat(Split(Environment.GetEnvironmentVariable("OUMV_ALLOWED_ORIGINS"))),
            options.AllowedHosts.Concat(Split(Environment.GetEnvironmentVariable("OUMV_ALLOWED_HOSTS"))))
    {
    }

    public OumvCrossSiteGuard(IEnumerable<string> allowedOrigins, IEnumerable<string> allowedHosts)
    {
        _origins = new HashSet<string>(
            allowedOrigins.SelectMany(Split).Where(o => o != "*"),
            StringComparer.OrdinalIgnoreCase);
        _hosts = new HashSet<string>(allowedHosts.SelectMany(Split).Where(h => h != "*"), StringComparer.OrdinalIgnoreCase);
    }

    /// <summary>Comma-separated list → trimmed entries without a trailing slash.</summary>
    public static IEnumerable<string> Split(string? raw)
    {
        if (string.IsNullOrWhiteSpace(raw)) yield break;
        foreach (var part in raw.Split(','))
        {
            var entry = part.Trim().TrimEnd('/');
            if (entry.Length > 0) yield return entry;
        }
    }

    /// <summary>
    /// Null when the request may proceed; otherwise the refusal reason
    /// (<see cref="OriginNotAllowed"/> or <see cref="HostNotAllowed"/>).
    /// </summary>
    public string? Check(HttpRequest request, bool tokenConfigured)
    {
        if (!tokenConfigured && (!request.Host.HasValue || string.IsNullOrWhiteSpace(request.Host.Host) || !IsHostAllowed(request.Host)))
            return HostNotAllowed;
        var fetchSite = request.Headers["Sec-Fetch-Site"].ToString().Trim();
        var isCrossSite = fetchSite.Equals("cross-site", StringComparison.OrdinalIgnoreCase);
        var hasOrigin = request.Headers.TryGetValue("Origin", out var originValues);
        if (hasOrigin)
        {
            var origin = originValues.ToString().Trim().TrimEnd('/');
            if (!IsOriginAllowed(origin)) return OriginNotAllowed;
            if (isCrossSite && !_origins.Contains(origin)) return OriginNotAllowed;
        }
        else if (isCrossSite && !tokenConfigured)
        {
            return OriginNotAllowed;
        }
        return null;
    }

    /// <summary>Reflects an accepted Origin (call only after <see cref="Check"/> returned null).</summary>
    public static void ApplyCors(HttpContext context)
    {
        if (!context.Request.Headers.TryGetValue("Origin", out var origin)) return;
        context.Response.Headers["Access-Control-Allow-Origin"] = origin.ToString().Trim();
        context.Response.Headers.Append("Vary", "Origin");
    }

    public bool IsOriginAllowed(string origin)
    {
        var normalized = origin.Trim().TrimEnd('/');
        if (normalized.Length == 0 || normalized.Equals("null", StringComparison.OrdinalIgnoreCase) || normalized == "*") return false;
        if (_origins.Contains(normalized)) return true;
        if (!Uri.TryCreate(normalized, UriKind.Absolute, out var uri)) return false;
        if (uri.Scheme != Uri.UriSchemeHttp && uri.Scheme != Uri.UriSchemeHttps) return false;
        // An origin is scheme://host[:port] and nothing else.
        var authorityEnd = normalized.IndexOf("//", StringComparison.Ordinal) + 2;
        var rest = normalized[authorityEnd..];
        if (rest.Length == 0 || rest.IndexOfAny(['/', '?', '#', '@', '\\']) >= 0) return false;
        return IsLoopbackName(uri.Host);
    }

    public bool IsHostAllowed(HostString host)
    {
        var name = host.Host;
        if (IsLoopbackName(name)) return true;
        return _hosts.Contains(host.Value!) || _hosts.Contains(name.Trim('[', ']'));
    }

    public static bool IsLoopbackName(string? host)
    {
        if (string.IsNullOrWhiteSpace(host)) return false;
        var h = host.Trim().ToLowerInvariant();
        if (h.StartsWith('[') && h.EndsWith(']')) h = h[1..^1];
        if (h == "localhost" || h.EndsWith(".localhost", StringComparison.Ordinal)) return true;
        if (h is "::1" or "0:0:0:0:0:0:0:1") return true;
        var match = Ipv4.Match(h);
        if (!match.Success) return false;
        for (var group = 1; group <= 4; group++)
        {
            if (int.Parse(match.Groups[group].Value, System.Globalization.CultureInfo.InvariantCulture) > 255) return false;
        }
        return int.Parse(match.Groups[1].Value, System.Globalization.CultureInfo.InvariantCulture) == 127;
    }
}
