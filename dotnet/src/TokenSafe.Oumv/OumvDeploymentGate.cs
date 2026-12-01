namespace TokenSafe.Oumv;

/// <summary>
/// P0-5 deployment gate shared by the ASP.NET Core adapter.
///
/// OUMV exposes a mutation surface, so a production/staging deployment mounts the
/// middleware only when a session token is configured; a tokenless production app
/// keeps its own 404. <c>TOKENSAFE_OUMV_ENABLED=false</c> disables every tier.
/// </summary>
public static class OumvDeploymentGate
{
    /// <summary>True when the adapter may mount its transports.</summary>
    public static bool Enabled(string? environmentName, string? authToken, string? enabledFlag = null)
    {
        var flag = enabledFlag?.Trim();
        if (!string.IsNullOrEmpty(flag) &&
            (flag == "0" || flag.Equals("false", StringComparison.OrdinalIgnoreCase) ||
             flag.Equals("no", StringComparison.OrdinalIgnoreCase) ||
             flag.Equals("off", StringComparison.OrdinalIgnoreCase)))
        {
            return false;
        }
        if (!string.IsNullOrWhiteSpace(authToken)) return true;

        // The launcher marker is a development tier: `tokensafe run-backend` sets
        // it, a real deployment does not. Like Go's DetectEnvironment it only names
        // a tier when no explicit ASPNETCORE_ENVIRONMENT/DOTNET_ENVIRONMENT exists,
        // and it never lifts TOKENSAFE_OUMV_ENABLED=false.
        var explicitTier = (Environment.GetEnvironmentVariable("ASPNETCORE_ENVIRONMENT") ??
                            Environment.GetEnvironmentVariable("DOTNET_ENVIRONMENT"))?.Trim();
        var marker = Environment.GetEnvironmentVariable("TOKENSAFE_OUMV_AUTOMOUNT")?.Trim();
        if (string.IsNullOrEmpty(explicitTier) && (marker is "1" or "true" or "yes" or "on")) return true;

        // Development is opt-in and everything else is fail-closed: an absent or
        // unknown environment name is treated like production, so a misconfigured
        // host never exposes the unauthenticated surface by accident.
        var tier = environmentName?.Trim();
        if (string.IsNullOrEmpty(tier)) return false;
        return tier.Equals("Development", StringComparison.OrdinalIgnoreCase) ||
               tier.Equals("Dev", StringComparison.OrdinalIgnoreCase) ||
               tier.Equals("Test", StringComparison.OrdinalIgnoreCase) ||
               tier.Equals("Local", StringComparison.OrdinalIgnoreCase);
    }
}
