using System.Security.Cryptography;
using System.Text;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

namespace TokenSafe.Oumv;

/// <summary>Pre-flight syntax guard result reported on the wire (spec §4.3).</summary>
public sealed record SyntaxCheck(string Status, string? Tool = null, string? Error = null);

/// <summary>
/// Workspace-jailed source access: OCC tokens, Roslyn syntax pre-flight, symbol
/// replacement, exact-snippet patches and backups. No policy decisions here — the
/// runtime owns guard order.
/// </summary>
public sealed class SourceEditor
{
    private static readonly CSharpParseOptions ParseOptions = new(LanguageVersion.Preview);
    private static readonly HashSet<string> EnvAllowlist = new(StringComparer.OrdinalIgnoreCase)
    {
        ".env.example", ".env.sample", ".env.template"
    };
    private static readonly HashSet<string> ExactSensitiveBasenames = new(StringComparer.OrdinalIgnoreCase)
    {
        ".npmrc", ".pypirc", ".netrc", "credentials.json", "service_account.json",
        "secrets.json", "secrets.yaml", "secrets.yml"
    };
    private static readonly string[] SensitiveKeyPrefixes = ["id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"];
    private static readonly string[] SensitiveExtensions = [".pem", ".key", ".p12", ".pfx", ".jks", ".keystore"];

    public SourceEditor(string workspaceRoot)
    {
        Root = Path.GetFullPath(workspaceRoot);
    }

    public string Root { get; }

    /// <summary>Canonical §12 sensitive-path policy matching oumv/fixtures/sensitive-paths.json.</summary>
    public static bool IsSensitivePath(string path)
    {
        var slash = path.Replace('\\', '/');
        var parts = slash.Split('/', StringSplitOptions.RemoveEmptyEntries)
            .Select(p => p.ToLowerInvariant())
            .ToArray();
        if (parts.Length == 0) return false;
        if (parts.Contains(".git", StringComparer.Ordinal)) return true;
        for (var i = 0; i + 1 < parts.Length; i++)
        {
            if (parts[i] == ".tokensafe" && parts[i + 1] == "keys") return true;
        }
        var name = parts[^1];
        if (name.StartsWith(".env", StringComparison.Ordinal) && !EnvAllowlist.Contains(name)) return true;
        if (ExactSensitiveBasenames.Contains(name)) return true;
        if (SensitiveKeyPrefixes.Any(p => name.StartsWith(p, StringComparison.Ordinal))) return true;
        if (SensitiveExtensions.Any(ext => name.EndsWith(ext, StringComparison.Ordinal))) return true;
        return false;
    }

    /// <summary>Resolves a wire path inside the workspace or throws -32003.</summary>
    public string Resolve(string path)
    {
        if (string.IsNullOrWhiteSpace(path))
            throw new OumvException(OumvErrorCode.InvalidParams, "INVALID_PARAMS: path is required");

        var candidate = Path.IsPathRooted(path)
            ? Path.GetFullPath(path)
            : Path.GetFullPath(Path.Combine(Root, path));

        var comparison = OperatingSystem.IsWindows() || OperatingSystem.IsMacOS() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
        var realRoot = RealPath(Root, 0);
        var realCandidate = RealPath(candidate, 0);
        if (!realCandidate.Equals(realRoot, comparison) && !realCandidate.StartsWith(realRoot + Path.DirectorySeparatorChar, comparison))
            throw OumvException.Security($"SECURITY_VIOLATION: path escapes the workspace root: {path}",
                new Dictionary<string, object?> { ["reason"] = "path_traversal" });
        if (IsSensitivePath(realCandidate) || IsSensitivePath(candidate))
            throw OumvException.Security($"SECURITY_VIOLATION: access to a credential file is blocked: {path}",
                new Dictionary<string, object?> { ["reason"] = "sensitive_path" });
        return candidate;
    }

    /// <summary>Canonical real path key for lock and duplicate-path checks across symlink aliases.</summary>
    public string CanonicalKey(string path) => RealPath(path, 0);

    /// <summary>
    /// Resolves symlinks for the jail comparison, ancestor by ancestor, including a
    /// missing leaf. Fails closed on symlink loops or unresolvable links.
    /// </summary>
    private static string RealPath(string path, int depth)
    {
        if (depth > 32)
            throw OumvException.Security($"SECURITY_VIOLATION: symlink loop detected: {path}",
                new Dictionary<string, object?> { ["reason"] = "path_traversal" });
        var full = Path.GetFullPath(path);
        var root = Path.GetPathRoot(full) ?? string.Empty;
        var segments = full[root.Length..].Split(
            new[] { Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar },
            StringSplitOptions.RemoveEmptyEntries);
        var current = root;
        for (var index = 0; index < segments.Length; index++)
        {
            var candidate = Path.Combine(current, segments[index]);
            var link = ResolveLink(candidate);
            if (link is not null)
            {
                current = RealPath(link.FullName, depth + 1);
                continue;
            }
            if (!File.Exists(candidate) && !Directory.Exists(candidate))
            {
                var missing = candidate;
                for (var rest = index + 1; rest < segments.Length; rest++)
                    missing = Path.Combine(missing, segments[rest]);
                return Path.GetFullPath(missing);
            }
            current = candidate;
        }
        return Path.GetFullPath(current);
    }

    /// <summary>Final target of one component link, or null when it is not a link. Fails closed on IO errors (loops/dangling errors).</summary>
    private static FileSystemInfo? ResolveLink(string candidate)
    {
        try
        {
            var fi = new FileInfo(candidate);
            if (fi.LinkTarget is not null)
            {
                var target = File.ResolveLinkTarget(candidate, returnFinalTarget: true);
                if (target is null)
                    throw OumvException.Security($"SECURITY_VIOLATION: unresolvable symlink: {candidate}",
                        new Dictionary<string, object?> { ["reason"] = "path_traversal" });
                return target;
            }
        }
        catch (OumvException) { throw; }
        catch (IOException)
        {
            throw OumvException.Security($"SECURITY_VIOLATION: symlink loop or unresolvable link: {candidate}",
                new Dictionary<string, object?> { ["reason"] = "path_traversal" });
        }
        catch (UnauthorizedAccessException)
        {
            throw OumvException.Security($"SECURITY_VIOLATION: cannot inspect path link: {candidate}",
                new Dictionary<string, object?> { ["reason"] = "path_traversal" });
        }
        try
        {
            var di = new DirectoryInfo(candidate);
            if (di.LinkTarget is not null)
            {
                var target = Directory.ResolveLinkTarget(candidate, returnFinalTarget: true);
                if (target is null)
                    throw OumvException.Security($"SECURITY_VIOLATION: unresolvable symlink: {candidate}",
                        new Dictionary<string, object?> { ["reason"] = "path_traversal" });
                return target;
            }
        }
        catch (OumvException) { throw; }
        catch (IOException)
        {
            throw OumvException.Security($"SECURITY_VIOLATION: symlink loop or unresolvable link: {candidate}",
                new Dictionary<string, object?> { ["reason"] = "path_traversal" });
        }
        catch (UnauthorizedAccessException)
        {
            throw OumvException.Security($"SECURITY_VIOLATION: cannot inspect path link: {candidate}",
                new Dictionary<string, object?> { ["reason"] = "path_traversal" });
        }
        return null;
    }

    /// <summary>Wire-relative path with forward slashes (what the result reports).</summary>
    public string Relative(string absolute) =>
        Path.GetRelativePath(Root, absolute).Replace(Path.DirectorySeparatorChar, '/');

    public static string Version(byte[] content) => OumvJson.Sha256(content);

    public string ReadText(string absolute) => File.ReadAllText(absolute, Encoding.UTF8);

    /// <summary>Roslyn parse over the staged content; non-C# files are skipped, not claimed.</summary>
    public SyntaxCheck Check(string absolute, string content)
    {
        if (!absolute.EndsWith(".cs", StringComparison.OrdinalIgnoreCase))
            return new SyntaxCheck("skipped");

        var tree = CSharpSyntaxTree.ParseText(content, ParseOptions, path: absolute);
        var error = tree.GetDiagnostics().FirstOrDefault(d => d.Severity == DiagnosticSeverity.Error);
        return error is null
            ? new SyntaxCheck("passed", "roslyn")
            : new SyntaxCheck("failed", "roslyn", error.ToString());
    }

    /// <summary>Replaces one type/member declaration with the given text (mode=symbol).</summary>
    public string ReplaceSymbol(string absolute, string source, string symbol, string replacement)
    {
        if (string.IsNullOrWhiteSpace(symbol))
            throw OumvException.Validation("VALIDATION_FAILED: symbol is required for mode=symbol",
                new Dictionary<string, object?> { ["reason"] = "symbol_required" });

        var root = CSharpSyntaxTree.ParseText(source, ParseOptions, path: absolute).GetRoot();
        var target = root.DescendantNodes()
            .OfType<MemberDeclarationSyntax>()
            .FirstOrDefault(member => Identifier(member) == symbol);

        if (target is null)
            throw OumvException.NotFound($"RESOURCE_NOT_FOUND: symbol {symbol} not found in {absolute}");

        return string.Concat(source.AsSpan(0, target.SpanStart), replacement, source.AsSpan(target.Span.End));
    }

    /// <summary>Returns the exact source span of one type/member declaration.</summary>
    public string ExtractSymbol(string absolute, string source, string symbol)
    {
        var root = CSharpSyntaxTree.ParseText(source, ParseOptions, path: absolute).GetRoot();
        var target = root.DescendantNodes()
            .OfType<MemberDeclarationSyntax>()
            .FirstOrDefault(member => Identifier(member) == symbol);
        if (target is null)
            throw OumvException.NotFound($"RESOURCE_NOT_FOUND: symbol {symbol} not found in {absolute}");
        return source[target.SpanStart..target.Span.End];
    }

    private static string? Identifier(MemberDeclarationSyntax member) => member switch
    {
        BaseTypeDeclarationSyntax type => type.Identifier.ValueText,
        MethodDeclarationSyntax method => method.Identifier.ValueText,
        PropertyDeclarationSyntax property => property.Identifier.ValueText,
        ConstructorDeclarationSyntax constructor => constructor.Identifier.ValueText,
        DelegateDeclarationSyntax @delegate => @delegate.Identifier.ValueText,
        _ => null,
    };

    /// <summary>
    /// Splices exact snippets in order into the evolving text. A target occurring
    /// zero times is -32009; more than once without replaceAll is -32011 with the
    /// occurrence lines, so the agent can narrow instead of guessing.
    /// </summary>
    public string ApplyHunks(string text, JsonArray? hunks)
    {
        if (hunks is null || hunks.Count == 0)
            throw OumvException.Validation("VALIDATION_FAILED: hunks is required for mode=patch",
                new Dictionary<string, object?> { ["reason"] = "hunks_required" });

        var current = text;
        for (var index = 0; index < hunks.Count; index++)
        {
            var hunk = hunks[index] as JsonObject
                ?? throw OumvException.Validation($"VALIDATION_FAILED: hunk {index} must be an object");

            var target = OumvJson.Str(hunk["target"]) ?? string.Empty;
            var replacement = OumvJson.Str(hunk["replacement"]) ?? string.Empty;
            if (target.Length == 0)
                throw OumvException.Validation($"VALIDATION_FAILED: hunk {index} has an empty target",
                    new Dictionary<string, object?> { ["reason"] = "target_required", ["hunk"] = index });

            var (start, end) = Window(current, hunk, index);
            var region = current[start..end];
            var count = CountOccurrences(region, target);
            if (count == 0)
            {
                var data = new Dictionary<string, object?>
                {
                    ["reason"] = "target_not_found",
                    ["hunk"] = index,
                };
                // Wire 1.7.0: a miss is actionable. If the target exists in the file
                // but outside the requested window, say where it is; otherwise name
                // the nearest resembling lines and the window that would contain them.
                var outside = OccurrenceDetails(current, target, 0);
                if (outside.Count > 0)
                {
                    var lineCount = LineCount(current);
                    var hintStart = Math.Max(1, outside[0].Line - 3);
                    var hintEnd = Math.Min(lineCount, outside[0].Line + NewlineCount(target) + 2);
                    data["occurrences"] = OccurrenceArray(outside);
                    data["suggestedWindow"] = OumvJson.Obj(("startLine", hintStart), ("endLine", hintEnd));
                }
                else
                {
                    var (nearest, window) = NearestLineMatches(current, target);
                    if (nearest.Count > 0)
                    {
                        data["nearest"] = OccurrenceArray(nearest);
                        data["suggestedWindow"] = window;
                    }
                }
                throw OumvException.NotFound(
                    $"RESOURCE_NOT_FOUND: hunk {index} target does not occur in the file", data);
            }

            if (count > 1 && !OumvJson.Bool(hunk["replaceAll"]))
            {
                var lines = new List<int>();
                var position = 0;
                while (lines.Count < 5)
                {
                    var found = region.IndexOf(target, position, StringComparison.Ordinal);
                    if (found < 0) break;
                    lines.Add(LineNumberAt(current, start + found));
                    position = found + target.Length;
                }
                throw OumvException.Validation(
                        $"VALIDATION_FAILED: hunk {index} target occurs {count} times; narrow it with startLine/endLine or set replaceAll",
                        new Dictionary<string, object?>
                        {
                            ["reason"] = "target_not_unique", ["hunk"] = index, ["count"] = count, ["lines"] = lines,
                        });
            }

            var spliced = OumvJson.Bool(hunk["replaceAll"])
                ? region.Replace(target, replacement, StringComparison.Ordinal)
                : ReplaceFirst(region, target, replacement);
            current = string.Concat(current.AsSpan(0, start), spliced, current.AsSpan(end));
        }

        return current;
    }

    private static (int Start, int End) Window(string text, JsonObject hunk, int index)
    {
        var startLine = OumvJson.Int(hunk["startLine"]);
        var endLine = OumvJson.Int(hunk["endLine"]);
        if (startLine is null && endLine is null) return (0, text.Length);

        var lines = text.Split('\n');
        var start = Math.Max(1, startLine ?? 1);
        var end = endLine ?? lines.Length;
        if (start > lines.Length) start = lines.Length;
        if (end > lines.Length) end = lines.Length;
        if (end < start)
            throw OumvException.Validation("VALIDATION_FAILED: endLine precedes startLine",
                new Dictionary<string, object?> { ["reason"] = "inverted_line_range", ["hunk"] = index });

        var offsets = new int[lines.Length];
        var running = 0;
        for (var i = 0; i < lines.Length; i++)
        {
            offsets[i] = running;
            running += lines[i].Length + 1;
        }
        return (offsets[start - 1], offsets[end - 1] + lines[end - 1].Length);
    }

    private static int LineNumberAt(string text, int offset)
    {
        var line = 1;
        for (var i = 0; i < offset && i < text.Length; i++)
            if (text[i] == '\n') line++;
        return line;
    }

    private static int CountOccurrences(string haystack, string needle)
    {
        var count = 0;
        var position = 0;
        while ((position = haystack.IndexOf(needle, position, StringComparison.Ordinal)) >= 0)
        {
            count++;
            position += needle.Length;
        }
        return count;
    }

    /// <summary>One ambiguous or nearby hunk match: absolute 1-based line and its text.</summary>
    private sealed record Occurrence(int Line, string Text);

    private static JsonArray OccurrenceArray(IReadOnlyList<Occurrence> occurrences)
    {
        var array = new JsonArray();
        foreach (var occurrence in occurrences)
            array.Add(OumvJson.Obj(("line", occurrence.Line), ("text", occurrence.Text)));
        return array;
    }

    /// <summary>
    /// Reports up to five matches of <paramref name="target"/> with absolute line
    /// numbers (wire 1.7.0), so a caller can scope a hunk without another read.
    /// </summary>
    private static List<Occurrence> OccurrenceDetails(string region, string target, int lineOffset)
    {
        var occurrences = new List<Occurrence>();
        var offset = 0;
        while (occurrences.Count < 5)
        {
            var found = region.IndexOf(target, offset, StringComparison.Ordinal);
            if (found < 0) break;
            var line = lineOffset + 1 + CountNewlinesPrefix(region, found);
            var lineStart = found == 0 ? 0 : region.LastIndexOf('\n', found - 1) + 1;
            var lineEnd = region.IndexOf('\n', found);
            if (lineEnd < 0) lineEnd = region.Length;
            var text = region[lineStart..lineEnd].Trim();
            if (text.Length > 200) text = text[..200];
            occurrences.Add(new Occurrence(line, text));
            offset = found + target.Length;
        }
        return occurrences;
    }

    /// <summary>
    /// Finds up to five lines that resemble the hunk target when the target itself
    /// does not occur anywhere in the file (wire 1.7.0): exact &gt; substring &gt;
    /// shared 6+ character prefix, probed with at most the three longest non-comment
    /// target lines. The suggested window brackets the best match.
    /// </summary>
    private static (List<Occurrence> Nearest, JsonObject? Window) NearestLineMatches(string text, string target)
    {
        var probes = new List<string>();
        foreach (var line in target.Split('\n'))
        {
            var trimmed = line.Trim();
            if (trimmed.Length >= 6 && !trimmed.StartsWith("//", StringComparison.Ordinal))
                probes.Add(trimmed);
        }
        if (probes.Count == 0) return (new List<Occurrence>(), null);
        // The most distinctive lines make the best probes; keep at most three.
        probes = probes.OrderByDescending(probe => probe.Length).Take(3).ToList();

        var matches = new List<(int Line, string Text, int Score)>();
        var lines = text.Split('\n');
        for (var index = 0; index < lines.Length; index++)
        {
            var trimmed = lines[index].Trim();
            if (trimmed.Length == 0) continue;
            var score = 0;
            foreach (var probe in probes)
            {
                var current = trimmed == probe
                    ? 4
                    : trimmed.Contains(probe, StringComparison.Ordinal) ||
                      probe.Contains(trimmed, StringComparison.Ordinal)
                        ? 3
                        : CommonPrefixLen(trimmed, probe) >= 6 ? 2 : 0;
                if (current > score) score = current;
            }
            if (score == 0) continue;
            matches.Add((index + 1, trimmed, score));
        }
        if (matches.Count == 0) return (new List<Occurrence>(), null);

        var nearest = matches
            .OrderByDescending(match => match.Score)
            .ThenBy(match => match.Line)
            .Take(5)
            .Select(match => new Occurrence(match.Line, match.Text.Length > 200 ? match.Text[..200] : match.Text))
            .ToList();
        var start = Math.Max(1, nearest[0].Line - 3);
        var end = Math.Min(LineCount(text), nearest[0].Line + NewlineCount(target) + 2);
        return (nearest, OumvJson.Obj(("startLine", start), ("endLine", end)));
    }

    private static int CommonPrefixLen(string a, string b)
    {
        var limit = Math.Min(a.Length, b.Length);
        var index = 0;
        while (index < limit && a[index] == b[index]) index++;
        return index;
    }

    private static int NewlineCount(string text) => text.Count(character => character == '\n');

    private static int LineCount(string text) => NewlineCount(text) + 1;

    private static int CountNewlinesPrefix(string text, int end)
    {
        var count = 0;
        for (var index = 0; index < end && index < text.Length; index++)
            if (text[index] == '\n') count++;
        return count;
    }

    private static string ReplaceFirst(string text, string target, string replacement)
    {
        var index = text.IndexOf(target, StringComparison.Ordinal);
        return index < 0 ? text : string.Concat(text.AsSpan(0, index), replacement, text.AsSpan(index + target.Length));
    }

    /// <summary>
    /// Writes bytes through a same-directory temp file + rename: a crash or a
    /// concurrent reader sees the old bytes or the new bytes, never a truncation
    /// (File.WriteAllText truncates first, so a SIGKILL mid-write tore the file).
    /// </summary>
    public void Write(string absolute, string content) =>
        WriteBytes(absolute, new UTF8Encoding(false).GetBytes(content));

    public void WritePreservingBom(string absolute, string content, bool hasUtf8Bom)
    {
        var payload = new UTF8Encoding(false).GetBytes(content);
        if (!hasUtf8Bom)
        {
            WriteBytes(absolute, payload);
            return;
        }
        var withBom = new byte[3 + payload.Length];
        withBom[0] = 0xEF;
        withBom[1] = 0xBB;
        withBom[2] = 0xBF;
        Buffer.BlockCopy(payload, 0, withBom, 3, payload.Length);
        WriteBytes(absolute, withBom);
    }

    public static void WriteBytes(string absolute, byte[] bytes)
    {
        var directory = Path.GetDirectoryName(absolute);
        if (!string.IsNullOrEmpty(directory)) Directory.CreateDirectory(directory);
        var temp = Path.Combine(
            directory ?? ".",
            $".{Path.GetFileName(absolute)}.{Environment.ProcessId}.{Guid.NewGuid():N}.tmp");
        try
        {
            using (var stream = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                stream.Write(bytes, 0, bytes.Length);
                stream.Flush(flushToDisk: true);
            }
            File.Move(temp, absolute, overwrite: true);
        }
        catch
        {
            try { File.Delete(temp); } catch { /* best effort */ }
            throw;
        }
    }

    /// <summary>Keeps the previous bytes under .tokensafe/backups and returns the relative path.</summary>
    public string? Backup(string absolute, byte[] previous)
    {
        try
        {
            var directory = Path.Combine(Root, ".tokensafe", "backups");
            Directory.CreateDirectory(directory);
            var name = $"{Convert.ToHexString(SHA256.HashData(previous))[..8].ToLowerInvariant()}_{Path.GetFileName(absolute)}.bak";
            var path = Path.Combine(directory, name);
            File.WriteAllBytes(path, previous);
            return Relative(path);
        }
        catch
        {
            return null; // a backup is advisory; OCC still protects the write
        }
    }
}
