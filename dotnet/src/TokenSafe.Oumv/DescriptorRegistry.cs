using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace TokenSafe.Oumv;

/// <summary>
/// Spec §9.2 discovery registry: <c>~/.tokensafe/runtimes/&lt;sha256(realpath(workspace))[:16]&gt;.json</c>.
/// Also provides the canonical cross-language O_EXCL JSON lockfile helper matching
/// <c>oumv/packages/runtime-core/src/file-lock.ts</c>.
/// </summary>
public static class OumvDescriptorRegistry
{
    private static readonly JsonSerializerOptions WriteOptions = new() { WriteIndented = true };
    private static readonly TimeSpan ReclaimStale = TimeSpan.FromSeconds(5);
    private static readonly TimeSpan EmptyLockGrace = TimeSpan.FromSeconds(2);

    /// <summary>TokenSafe home: explicit override, then TOKENSAFE_HOME, then the user profile.</summary>
    public static string Home(string? overrideHome = null)
    {
        if (!string.IsNullOrWhiteSpace(overrideHome)) return Path.GetFullPath(overrideHome!);
        var env = Environment.GetEnvironmentVariable("TOKENSAFE_HOME");
        if (!string.IsNullOrWhiteSpace(env)) return Path.GetFullPath(env);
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

    /// <summary>Canonical cross-language lock path: <c>$TOKENSAFE_HOME/locks/&lt;sha256(realpath(abs))[:16]&gt;.lock</c>.</summary>
    public static string LockPathForFile(string filePath, string? home = null)
    {
        var canonical = RealPath(filePath);
        var hash = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(canonical)))
            .ToLowerInvariant()[..16];
        return Path.Combine(Home(home), "locks", hash + ".lock");
    }

    /// <summary>Writes (or merges) the backend entry and returns the file it wrote.</summary>
    public static string Write(string workspace, OumvOptions options, string publicUrl, string? home = null)
    {
        var canonical = RealPath(workspace);
        var path = DescriptorPath(canonical, home);
        EnsurePrivateDir(Path.GetDirectoryName(path));

        using var _ = AcquireLockFile(path + ".lock", TimeSpan.FromSeconds(10), TimeSpan.FromSeconds(10));
        var registry = ReadRegistry(path);
        var backend = new JsonObject
        {
            ["type"] = "backend",
            ["name"] = options.Name,
            ["version"] = options.Version,
            ["url"] = publicUrl,
            ["pid"] = Environment.ProcessId,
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

    /// <summary>Removes only this profile's entry when owned by this PID; the file goes when nothing else is left.</summary>
    public static void Delete(string workspace, string? home = null)
    {
        var path = DescriptorPath(workspace, home);
        if (!File.Exists(path)) return;
        using var _ = AcquireLockFile(path + ".lock", TimeSpan.FromSeconds(10), TimeSpan.FromSeconds(10));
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
        if (registry["backend"] is JsonObject be && be["pid"] is JsonValue pidVal && pidVal.TryGetValue<int>(out var ownerPid))
        {
            if (ownerPid > 0 && ownerPid != Environment.ProcessId && IsPidAlive(ownerPid))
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
            return new JsonObject();
        }
        catch (IOException)
        {
            return new JsonObject();
        }
    }

    private static void WriteAtomic(string path, JsonObject registry)
    {
        var dir = Path.GetDirectoryName(path);
        EnsurePrivateDir(dir);
        var temp = Path.Combine(dir ?? ".", $".{Path.GetFileName(path)}.{Environment.ProcessId}.{Convert.ToHexString(RandomNumberGenerator.GetBytes(6)).ToLowerInvariant()}.tmp");
        var bytes = Encoding.UTF8.GetBytes(registry.ToJsonString(WriteOptions) + "\n");
        try
        {
            WritePrivateNewFile(temp, bytes);
            File.Move(temp, path, overwrite: true);
        }
        catch
        {
            try { File.Delete(temp); } catch (IOException) { }
            throw;
        }
    }

    internal static void EnsurePrivateDir(string? dir)
    {
        if (string.IsNullOrEmpty(dir)) return;
        Directory.CreateDirectory(dir);
        if (!OperatingSystem.IsWindows())
        {
            try
            {
                File.SetUnixFileMode(dir, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
            }
            catch (PlatformNotSupportedException) { }
        }
    }

    internal static void WritePrivateNewFile(string path, byte[] bytes)
    {
        var options = new FileStreamOptions
        {
            Mode = FileMode.CreateNew,
            Access = FileAccess.Write,
            Share = FileShare.None,
        };
        if (!OperatingSystem.IsWindows())
        {
            options.UnixCreateMode = UnixFileMode.UserRead | UnixFileMode.UserWrite;
        }
        using var fs = new FileStream(path, options);
        fs.Write(bytes, 0, bytes.Length);
        fs.Flush(flushToDisk: true);
    }

    private static bool IsPidAlive(int pid)
    {
        if (pid <= 0) return false;
        if (OperatingSystem.IsWindows()) return true;
        try
        {
            using var proc = System.Diagnostics.Process.GetProcessById(pid);
            return !proc.HasExited;
        }
        catch (ArgumentException)
        {
            return false;
        }
        catch (InvalidOperationException)
        {
            return false;
        }
        catch (Exception)
        {
            return true;
        }
    }

    private static JsonObject? ReadLockMeta(string lockPath)
    {
        try
        {
            var raw = File.ReadAllText(lockPath, Encoding.UTF8).Trim();
            if (raw.Length == 0) return null;
            return JsonNode.Parse(raw) as JsonObject;
        }
        catch
        {
            return null;
        }
    }

    private static bool IsLockStale(string lockPath, TimeSpan staleAfter)
    {
        DateTime mtime;
        try
        {
            if (!File.Exists(lockPath)) return false;
            mtime = File.GetLastWriteTimeUtc(lockPath);
        }
        catch
        {
            return false;
        }
        var meta = ReadLockMeta(lockPath);
        if (meta is not null)
        {
            if (meta["pid"] is JsonValue pidVal && pidVal.TryGetValue<int>(out var pid) && pid > 0 && !OperatingSystem.IsWindows() && !IsPidAlive(pid))
                return true;
            if (meta["startedAt"] is JsonValue startedVal && startedVal.TryGetValue<long>(out var startedAt) && startedAt > 0)
            {
                if (DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - startedAt > staleAfter.TotalMilliseconds)
                    return true;
            }
            return false;
        }
        var grace = staleAfter > EmptyLockGrace ? staleAfter : EmptyLockGrace;
        return DateTime.UtcNow - mtime > grace;
    }

    private static bool TryReclaimLock(string lockPath, TimeSpan staleAfter)
    {
        if (!IsLockStale(lockPath, staleAfter)) return false;
        var reclaimPath = lockPath + ".reclaim";
        var guardHeld = false;
        try
        {
            try
            {
                WritePrivateNewFile(reclaimPath, Array.Empty<byte>());
                guardHeld = true;
            }
            catch (IOException) when (File.Exists(reclaimPath))
            {
                if (DateTime.UtcNow - File.GetLastWriteTimeUtc(reclaimPath) > ReclaimStale)
                {
                    try { File.Delete(reclaimPath); } catch (IOException) { }
                    WritePrivateNewFile(reclaimPath, Array.Empty<byte>());
                    guardHeld = true;
                }
            }
            if (!guardHeld) return false;
            if (!File.Exists(lockPath)) return true;
            if (!IsLockStale(lockPath, staleAfter)) return false;
            File.Delete(lockPath);
            return true;
        }
        catch
        {
            return false;
        }
        finally
        {
            if (guardHeld)
            {
                try { File.Delete(reclaimPath); } catch (IOException) { }
            }
        }
    }

    /// <summary>Acquires an exclusive cross-language O_EXCL JSON lockfile with .reclaim guard and owner-token release.</summary>
    public static IDisposable AcquireLockFile(string lockPath, TimeSpan timeout, TimeSpan staleAfter)
    {
        EnsurePrivateDir(Path.GetDirectoryName(lockPath));
        var token = Convert.ToHexString(RandomNumberGenerator.GetBytes(16)).ToLowerInvariant();
        var meta = new JsonObject
        {
            ["pid"] = Environment.ProcessId,
            ["startedAt"] = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds(),
            ["token"] = token,
        };
        var bytes = Encoding.UTF8.GetBytes(meta.ToJsonString());
        var deadline = DateTimeOffset.UtcNow + timeout;
        while (true)
        {
            try
            {
                WritePrivateNewFile(lockPath, bytes);
                return new LockHandle(lockPath, token);
            }
            catch (IOException) when (File.Exists(lockPath))
            {
                if (TryReclaimLock(lockPath, staleAfter)) continue;
                if (DateTimeOffset.UtcNow >= deadline)
                    throw new TimeoutException($"Timed out acquiring lock {lockPath}");
                Thread.Sleep(10);
            }
        }
    }

    public static IDisposable AcquireCanonicalFileLocks(IEnumerable<string> targetPaths)
    {
        var sorted = targetPaths
            .Select(p => LockPathForFile(p))
            .Distinct(StringComparer.Ordinal)
            .OrderBy(p => p, StringComparer.Ordinal)
            .ToList();
        var held = new List<IDisposable>(sorted.Count);
        try
        {
            foreach (var lp in sorted)
                held.Add(AcquireLockFile(lp, TimeSpan.FromSeconds(5), TimeSpan.FromSeconds(60)));
            return new MultiLockHandle(held);
        }
        catch
        {
            for (var i = held.Count - 1; i >= 0; i--) held[i].Dispose();
            throw;
        }
    }

    private sealed class LockHandle(string lockPath, string token) : IDisposable
    {
        private int _disposed;

        public void Dispose()
        {
            if (Interlocked.Exchange(ref _disposed, 1) != 0) return;
            try
            {
                var info = ReadLockMeta(lockPath);
                var fileToken = info?["token"]?.GetValue<string>();
                if (info is null || fileToken is null || fileToken == token)
                    File.Delete(lockPath);
            }
            catch { }
        }
    }

    private sealed class MultiLockHandle(List<IDisposable> handles) : IDisposable
    {
        public void Dispose()
        {
            for (var i = handles.Count - 1; i >= 0; i--) handles[i].Dispose();
        }
    }
}
