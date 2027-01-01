using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;

namespace TokenSafe.Oumv;

public sealed record AssertionMismatch(string Path, string Op, object? Expected, object? Received, string Message);

/// <summary>Declarative assertion evaluator for oumv/verify (TS-INT-10, TS-INT-22 parity).</summary>
public static class VerifyExpect
{
    public static (string Status, List<AssertionMismatch> Mismatches) Evaluate(
        JsonObject? expect, int statusCode, JsonNode? body)
    {
        var mismatches = new List<AssertionMismatch>();
        if (expect is null || expect.Count == 0)
            return ("not_checked", mismatches);

        if (expect["statusCode"] is JsonNode scNode)
        {
            var expected = new List<int>();
            if (scNode is JsonValue jv && jv.TryGetValue<int>(out var single)) expected.Add(single);
            else if (scNode is JsonArray arr)
            {
                foreach (var item in arr)
                    if (item is JsonValue iv && iv.TryGetValue<int>(out var v)) expected.Add(v);
            }
            if (expected.Count > 0 && !expected.Contains(statusCode))
            {
                mismatches.Add(new AssertionMismatch("statusCode", "in", expected, statusCode,
                    $"Expected statusCode in [{string.Join(",", expected)}], got {statusCode}"));
            }
        }

        if (expect["fields"] is JsonObject fields)
        {
            foreach (var (path, expectedVal) in fields)
            {
                var (found, actual) = ResolvePath(body, path);
                if (!found || !JsonNode.DeepEquals(actual, expectedVal))
                {
                    mismatches.Add(new AssertionMismatch(path, "eq", expectedVal?.ToJsonString(), actual?.ToJsonString(),
                        $"Field {path} mismatch"));
                }
            }
        }

        if (expect["predicates"] is JsonArray preds)
        {
            foreach (var predNode in preds.OfType<JsonObject>())
            {
                var path = OumvJson.Str(predNode["path"]) ?? "";
                var op = OumvJson.Str(predNode["op"]) ?? "eq";
                var expected = predNode["value"];
                var (found, actual) = ResolvePath(body, path);
                if (!CheckPredicate(op, found, actual, expected))
                {
                    mismatches.Add(new AssertionMismatch(path, op, expected?.ToJsonString(), actual?.ToJsonString(),
                        $"Predicate {path} {op} failed"));
                }
            }
        }

        if (mismatches.Count > 0) return ("failed", mismatches);
        // This runtime does not run state or sqlInvariants; an assertion nobody ran is not a pass.
        var hasUnchecked = expect["state"] is JsonObject { Count: > 0 } || expect["sqlInvariants"] is JsonArray { Count: > 0 };
        return (hasUnchecked ? "not_checked" : "passed", mismatches);
    }

    private static (bool Found, JsonNode? Value) ResolvePath(JsonNode? root, string path)
    {
        if (root is null || string.IsNullOrWhiteSpace(path)) return (false, null);
        var cur = root;
        foreach (var part in path.Split('.', StringSplitOptions.RemoveEmptyEntries))
        {
            if (cur is JsonObject obj && obj.TryGetPropertyValue(part, out var next))
                cur = next;
            else if (cur is JsonArray arr && int.TryParse(part, out var idx) && idx >= 0 && idx < arr.Count)
                cur = arr[idx];
            else
                return (false, null);
        }
        return (true, cur);
    }

    private static bool CheckPredicate(string op, bool found, JsonNode? actual, JsonNode? expected) => op switch
    {
        "exists" => found && actual is not null,
        "eq" => found && JsonNode.DeepEquals(actual, expected),
        "neq" => !found || !JsonNode.DeepEquals(actual, expected),
        "contains" => found && actual is not null && expected is not null &&
                      actual.ToString().Contains(expected.ToString(), StringComparison.Ordinal),
        "regex" => found && actual is not null && expected is not null &&
                   Regex.IsMatch(actual.ToString(), expected.ToString()),
        "gt" or "gte" or "lt" or "lte" => CompareNumeric(op, actual, expected),
        "in" => found && expected is JsonArray arr && arr.Any(item => JsonNode.DeepEquals(item, actual)),
        _ => false,
    };

    private static bool CompareNumeric(string op, JsonNode? a, JsonNode? b)
    {
        if (a is null || b is null) return false;
        if (!double.TryParse(a.ToString(), out var da) || !double.TryParse(b.ToString(), out var db)) return false;
        return op switch
        {
            "gt" => da > db,
            "gte" => da >= db,
            "lt" => da < db,
            "lte" => da <= db,
            _ => false,
        };
    }
}
