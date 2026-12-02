using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace TokenSafe.Oumv;

/// <summary>
/// Spec §9.2 discovery registry: <c>~/.tokensafe/runtimes/&lt;sha256(realpath(workspace))[:16]&gt;.json</c>.
/// The file is shared with the frontend writer, so a write only replaces the
/// <c>backend</c> entry (unknown keys and <c>frontend</c> survive) and a delete
/// removes the file only when nothing else is registered for the workspace.
/// </summary>
public static class OumvDescriptorRegistry
{
    private static readonly JsonSerializerOptions WriteOptions = new() { WriteIndented = true };

    /// <summary>TokenSafe home: explicit override, then TOKENSAFE_HOME, then the user profile.</summary>
    public static string Home(string? overrideHome = null)
    {
        if (!string.IsNullOrWhiteSpace(overrideHome)) return overrideHome!;
        var env = Environment.GetEnvironmentVariable("TOKENSAFE_HOME");
        if (!string.IsNullOrWhiteSpace(env)) return env;
        return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".tokensafe");
    }

    /// <summary>
    /// realpath(3) parity: symlinks are resolved component-wise, so macOS
    /// <c>/var</c> hashes as <c>/private/var</c> exactly like Python's
    /// <c>os.path.realpath</c> and Go's <c>filepath.EvalSymlinks</c>.
    /// </summary>
    public static string RealPath(string path) => RealPath(path, 0);

    private static string RealPath(string path, int depth)
    {
        var full = Path.GetFullPath(path);
        if (OperatingSystem.IsWindows() || depth > 32) return full;
        var root = Path.GetPathRoot(full) ?? "/";
        var current = root;
        var rest = full[root.Length..];
        foreach (var segment in rest.Split(Path.DirectorySeparatorChar, StringSplitOptions.RemoveEmptyEntries))
        {
            var next = Path.Combine(current, segment);
            try
            {
                var info = new DirectoryInfo(next);
                if (info.Exists && info.LinkTarget is not null)
                {
                    var resolved = info.ResolveLinkTarget(returnFinalTarget: true);
                    // A link may point into a path that itself has a symlinked prefix
                    // (a temp dir under /var is the everyday case), so the target is
                    // canonicalized from the root again.
                    if (resolved is not null) next = RealPath(resolved.FullName, depth + 1);
                }
            }
            catch (IOException) { /* a dangling link keeps its literal path */ }
            catch (UnauthorizedAccessException) { }
            current = next;
        }
        return current;
    }

    /// <summary><c>~/.tokensafe/runtimes/&lt;hash16&gt;.json</c> for the canonical workspace path.</summary>
    public static string DescriptorPath(string workspace, string? home = null)
    {
        var canonical = RealPath(workspace);
        var hash = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(canonical)))
            .ToLowerInvariant()[..16];
        return Path.Combine(Home(home), "runtimes", hash + ".json");
    }

    /// <summary>Writes (or merges) the backend entry and returns the file it wrote.</summary>
    public static string Write(string workspace, OumvOptions options, string publicUrl, string? home = null)
    {
        var canonical = RealPath(workspace);
        var path = DescriptorPath(canonical, home);
        var directory = Path.GetDirectoryName(path);
        if (!string.IsNullOrEmpty(directory)) Directory.CreateDirectory(directory);

        var registry = ReadRegistry(path);
        var backend = new JsonObject
        {
            ["type"] = "backend",
            ["name"] = options.Name,
            ["version"] = options.Version,
            ["url"] = publicUrl,
            ["workspace"] = canonical,
            ["capabilities"] = new JsonObject
            {
                ["observeLevels"] = new JsonArray { "L0", "L1", "L2", "L3", "L4" },
                ["transports"] = new JsonArray { "http", "sse", "ws" },
            },
            ["startedAt"] = DateTimeOffset.UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ"),
        };
        if (!string.IsNullOrEmpty(options.AuthToken))
        {
            backend["authToken"] = options.AuthToken;
            // Legacy alias for one MINOR (§9.2, wire 1.11.0).
            backend["sessionToken"] = options.AuthToken;
        }
        registry["backend"] = backend;
        registry["workspaceRoot"] = canonical;
        registry["pid"] = Environment.ProcessId;
        registry["updatedAt"] = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
        WriteAtomic(path, registry);
        return path;
    }

    /// <summary>Removes only this profile's entry; the file goes when nothing else is left.</summary>
    public static void Delete(string workspace, string? home = null)
    {
        var path = DescriptorPath(workspace, home);
        if (!File.Exists(path)) return;
        JsonObject registry;
        try
        {
            registry = ReadRegistry(path);
        }
        catch (IOException)
        {
            return;
        }
        registry.Remove("backend");
        if (registry["frontend"] is null)
        {
            try { File.Delete(path); } catch (IOException) { }
            return;
        }
        registry["updatedAt"] = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
        WriteAtomic(path, registry);
    }

    private static JsonObject ReadRegistry(string path)
    {
        if (!File.Exists(path)) return new JsonObject();
        try
        {
            return JsonNode.Parse(File.ReadAllText(path)) as JsonObject ?? new JsonObject();
        }
        catch (JsonException)
        {
            // A corrupt registry must never block startup; the next write replaces it.
            return new JsonObject();
        }
        catch (IOException)
        {
            return new JsonObject();
        }
    }

    private static void WriteAtomic(string path, JsonObject registry)
    {
        var temp = path + ".tmp";
        File.WriteAllText(temp, registry.ToJsonString(WriteOptions) + "\n");
        if (!OperatingSystem.IsWindows())
        {
            File.SetUnixFileMode(temp, UnixFileMode.UserRead | UnixFileMode.UserWrite);
        }
        File.Move(temp, path, overwrite: true);
    }
}
