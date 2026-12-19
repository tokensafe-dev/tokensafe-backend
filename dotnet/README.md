# TokenSafe.Oumv.AspNetCore

The OUMV (Universal Agent-Runtime Protocol) adapter for ASP.NET Core. It serves the
protocol from inside the app: JSON-RPC over HTTP, an SSE event stream and a WebSocket
binding, all backed by the app's own endpoints.

Certified **Level 3 (92/92)** on fixtures v33 / wire 1.11.0, plus SSE (93/93) and
WebSocket (81/81) transport certificates that include the pushed `state` events.
The optional surface beyond the core pillars — `oumv/previewEdit`, `oumv/index`, `oumv/query`,
`oumv/build`, `oumv/cancel` — is implemented and proven by its capability cases,
and the transport auth refusals (401 + `-32007` before dispatch) are part of the
certificate.

## Install

```bash
dotnet add package TokenSafe.Oumv.AspNetCore
```

Targets `net8.0` and `net10.0`.

## Mount (one line, or two with EF Core)

```csharp
var builder = WebApplication.CreateBuilder(args);
builder.Services.AddControllers();
builder.Services.AddTokensafe();          // required only for the EF Core rollback sandbox

var app = builder.Build();
app.UseWebSockets();                      // for the WS binding
app.UseTokensafe();                       // JSON-RPC at /__oumv/rpc, SSE at /__oumv/events
```

`AddTokensafe()` is optional for apps without EF Core: `UseTokensafe()` then builds the
runtime with every default. It is needed when you want
`verify.sandbox: {mode:"rollback"}`, because ASP.NET Core does not expose the service
collection after `Build()` and DbContext discovery needs it.

`tokensafe inject` writes exactly this pair between `// tokensafe:oumv:begin/end`
markers and can revert it byte for byte.

## What is certified

| Pillar | What the adapter does |
| :--- | :--- |
| `oumv/handshake` | 1.11.0, `sessionTtlSeconds` (1..86400, clamped), `ttlSeconds` echo, `mutate.multiFile`/`mutate.preview`, `verify.build`, `index.symbols`, `observeQuery.readOnly` (with a DbContext), `sessions.ttlSeconds`/`sessions.cancel`, `verify.sandboxRollback` when EF Core is present, `transports: [http, sse, ws]` |
| `oumv/observe` | L0 process pulse, L1 endpoint surface from `EndpointDataSource` (minimal APIs and MVC alike) with `limit`/`cursor`, L2 route contract with runtime evidence, L3 source + sha256 OCC token, L4 recorded request traces |
| `oumv/understand` | `impact` over the live route table, `causality` from recorded traces (never fabricated: `observed` is false until an execution is seen) |
| `oumv/getSource` | whole file, `startLine`/`endLine` window, `symbol` via Roslyn, `ifVersion` dedup pointer |
| `oumv/applyEdit` | `replace`/`create`/`patch`/`symbol`/`delete`/`rename`, OCC on every existing file, Roslyn syntax pre-flight, exact-snippet hunks, and the atomic `edits` batch with `data.editIndex`/`data.rolledBack` |
| `oumv/verify` | in-memory dispatch through the real `RequestDelegate` (model binding, filters, DI), multi-step, and the EF Core rollback sandbox |
| `oumv/previewEdit` | applyEdit's guard chain (jail, existence, OCC, hunks, Roslyn pre-flight) as a dry run: `status: PREVIEW`, `applied: false`, one `previews[]` entry per item; nothing is written |
| `oumv/index` | repo-wide symbol search over source files, ranked exact > prefix > suffix > substring, `limit` + `truncated`, `filesScanned` |
| `oumv/query` | `observeQuery.readOnly`: one SELECT/EXPLAIN/PRAGMA/WITH/VALUES/SHOW/DESCRIBE statement over the discovered DbContext's connection inside a rolled-back transaction; a write or stacked statement answers `-32003` + `reason: query_forbidden` |
| `oumv/build` | runs the project-declared build (`commands.build` in `.tokensafe/oumv.json`, then a `Makefile` target or `dotnet build`), `OumvOptions.BuildCommand`, or `params.command`, in the workspace root; returns `status`/`command`/`commandSource`/`exitCode`/`diagnostics`; nothing declared keeps an honest `skipped` with a reason |
| `oumv/cancel` | cooperative `requestId` cancellation (`target: "last"` alias); an unknown or finished id answers `cancelled: false`, never an error |

## EF Core sandbox

`AddTokensafe()` scans the service collection for every `AddDbContext<T>()` registration.
A `verify` with `sandbox: {mode:"rollback"}` then:

1. creates one DI scope,
2. opens a transaction on each discovered `DbContext`,
3. dispatches the request with `X-TokenSafe-Dry-Run: true`,
4. rolls every transaction back and reports what it actually observed.

`rollbackStatus` is `verified` only when transactions were opened and every rollback
call succeeded; `not_applicable` when no DbContext exists (and then the capability is not
advertised at all). `queries` is omitted: the adapter does not wrap the EF command
pipeline, and inventing a count would be a false claim.

## Workspace and safety

The path jail is anchored at `OumvOptions.WorkspaceRoot` (default: the content root).
Edits are OCC-checked, syntax-checked before the first write, and keep a copy of the
previous bytes under `.tokensafe/backups/`. Set `EnableMutations = false` to mount a
read-only adapter.

Session token (§12): `OumvOptions.AuthToken` defaults to the `TOKENSAFE_OUMV_AUTH_TOKEN`
environment variable (then `OUMV_TOKEN`), which is how `tokensafe run-backend` hands it
over; a value set in code wins. With a token every RPC/SSE/WS request must send
`X-OUMV-Session-Token` (or `Authorization: Bearer`), otherwise `401` + `-32007`.

Cross-site guard (RPC, `OPTIONS` preflight, SSE and WS): an `Origin` must be loopback
(`localhost`, `*.localhost`, `127.0.0.0/8`, `[::1]`; http/https, any port) or listed in
`OumvOptions.AllowedOrigins` / `OUMV_ALLOWED_ORIGINS`; `Origin: null` is refused. Without
`AuthToken` the `Host` name must be loopback or listed in `OumvOptions.AllowedHosts` /
`OUMV_ALLOWED_HOSTS` (DNS rebinding guard). A refusal is `403` + `-32007`
(`reason: origin_not_allowed` / `host_not_allowed`) with no CORS headers; an accepted
origin is reflected in `Access-Control-Allow-Origin` with `Vary: Origin`, never `*`.

## Certification

```bash
OUMV_REPO=../agent-oumv ./certify.sh
```

Builds `certapp/` (minimal APIs + one classic controller + EF Core SQLite), runs it on a
throwaway workspace and writes `certification/dotnet-aspnetcore.json`,
`certification/transports/dotnet-aspnetcore-sse.json` and
`certification/transports/dotnet-aspnetcore-ws.json`.
