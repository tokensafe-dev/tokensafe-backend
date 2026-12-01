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
        var productionLike =
            string.Equals(environmentName, "Production", StringComparison.OrdinalIgnoreCase) ||
            string.Equals(environmentName, "Staging", StringComparison.OrdinalIgnoreCase);
        return !productionLike || !string.IsNullOrWhiteSpace(authToken);
    }
}
