using System.Text.RegularExpressions;

namespace TokenSafe.Oumv;

/// <summary>PII-free structured database constraint violation (never row values or SQL text).</summary>
public sealed record ConstraintViolation(string Kind, string? Table = null, string? Column = null,
    string? Constraint = null, string? SqlState = null);

public sealed record TableDiff(string Table, int Inserted = 0, int Updated = 0, int Deleted = 0);

public static class DbConstraints
{
    public static ConstraintViolation? ParseConstraintViolation(Exception? ex)
    {
        for (var cur = ex; cur is not null; cur = cur.InnerException)
        {
            var msg = cur.Message ?? "";
            var low = msg.ToLowerInvariant();

            var m = Regex.Match(msg, @"NOT NULL constraint failed:\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)", RegexOptions.IgnoreCase);
            if (m.Success) return new ConstraintViolation("not_null", m.Groups[1].Value, m.Groups[2].Value);

            m = Regex.Match(msg, @"UNIQUE constraint failed:\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)", RegexOptions.IgnoreCase);
            if (m.Success) return new ConstraintViolation("unique", m.Groups[1].Value, m.Groups[2].Value);

            if (low.Contains("foreign key constraint failed"))
                return new ConstraintViolation("foreign_key");

            m = Regex.Match(msg, @"CHECK constraint failed:\s*([A-Za-z0-9_]+)", RegexOptions.IgnoreCase);
            if (m.Success) return new ConstraintViolation("check", Constraint: m.Groups[1].Value);

            // PostgreSQL SQLSTATE codes
            if (msg.Contains("23505") || low.Contains("violates unique constraint") || low.Contains("duplicate key value"))
                return EnrichPg(new ConstraintViolation("unique", SqlState: "23505"), msg);
            if (msg.Contains("23503") || low.Contains("violates foreign key constraint"))
                return EnrichPg(new ConstraintViolation("foreign_key", SqlState: "23503"), msg);
            if (msg.Contains("23502") || low.Contains("violates not-null constraint"))
                return EnrichPg(new ConstraintViolation("not_null", SqlState: "23502"), msg);
            if (msg.Contains("23514") || low.Contains("violates check constraint"))
                return EnrichPg(new ConstraintViolation("check", SqlState: "23514"), msg);

            // SQL Server error codes
            if (msg.Contains("2627") || msg.Contains("2601"))
                return new ConstraintViolation("unique", SqlState: msg.Contains("2627") ? "2627" : "2601");
            if (msg.Contains("547") && low.Contains("constraint"))
                return new ConstraintViolation("foreign_key", SqlState: "547");
            if (msg.Contains("515") && low.Contains("null"))
                return new ConstraintViolation("not_null", SqlState: "515");
        }
        return null;
    }

    private static ConstraintViolation EnrichPg(ConstraintViolation baseCv, string msg)
    {
        var cm = Regex.Match(msg, @"constraint\s+""([^""]+)""", RegexOptions.IgnoreCase);
        var tm = Regex.Match(msg, @"on\s+(?:relation|table)\s+""([^""]+)""", RegexOptions.IgnoreCase);
        var colm = Regex.Match(msg, @"column\s+""([^""]+)""", RegexOptions.IgnoreCase);
        return baseCv with
        {
            Constraint = cm.Success ? cm.Groups[1].Value : baseCv.Constraint,
            Table = tm.Success ? tm.Groups[1].Value : baseCv.Table,
            Column = colm.Success ? colm.Groups[1].Value : baseCv.Column,
        };
    }

    public static string ClassifyFaultOrigin(Exception? ex, bool sandboxActive)
    {
        if (ex is SideEffectBlockedException) return "sandbox";
        var text = ex?.ToString()?.ToLowerInvariant() ?? "";
        if (text.Contains("tokensafe.oumv") && text.Contains("sandbox")) return "sandbox";
        if (text.Contains("oumv_dry_run") || text.Contains("oumv_side_effect_blocked")) return "sandbox";
        if (text.Contains("tokensafe.oumv")) return "oumv_adapter";
        return "application";
    }
}
