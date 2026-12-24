# TokenSafe Backend

**Backend adapters for OUMV — the Universal Agent-Runtime Protocol.**

Give AI agents a structured way to **observe**, **understand**, **mutate** and **verify** an existing backend application — without replacing its framework.

<!-- certification-badge:start -->
[![OUMV conformance: 14 adapters at Level 3](https://img.shields.io/badge/OUMV_certified_L3-14_adapters-10B981)](#certification)
<!-- certification-badge:end -->
[![OUMV wire](https://img.shields.io/badge/OUMV_wire-1.11.0-orange)](https://github.com/tokensafe-dev/oumv/blob/main/spec/SPEC.md)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

---

## What is tokensafe-backend?

OUMV (Observe, Understand, Mutate, Verify) is a protocol for AI agents to interact with running applications through a standard interface. `tokensafe-backend` is where backend applications meet that protocol: a set of **adapters** and runtimes for the server frameworks teams already run.

You keep your framework. A Gin, chi or `net/http` service keeps its router; an Express, Fastify, Next.js or Elysia app keeps its handlers; FastAPI, Starlette, Flask and Django keep their routes; ASP.NET Core keeps its endpoints; Spring Boot and Laravel/Symfony keep their projects. You add one mount call (or start a sidecar where a library dependency is not possible), and the application starts answering the OUMV wire on `/__oumv/rpc`.

An agent or MCP client then talks to the *running application* — not to a copy of its source tree. It can:

- list the routes the framework actually serves and the schema each route accepts;
- pull the handler source for one endpoint instead of crawling the repository;
- apply a guarded edit under optimistic concurrency control;
- dispatch a request in-process and see the structured result and evidence.

The native Go runtime (`tokensafe.New()`) still lives in this repository, but as a **reference implementation** used by tests and examples — see [Reference Go Runtime](#reference-go-runtime).

---

## How it works

```
   AI Agent / MCP Client
            │
            │  OUMV JSON-RPC 2.0   (HTTP POST · SSE · WebSocket · stdio)
            ▼
   ┌───────────────────────────────────────────────────────────┐
   │  Backend adapter — one per framework                      │
   │  observe · understand · mutate · verify                   │
   │  guard chain · workspace jail · deployment gate           │
   └───────────────────────────────────────────────────────────┘
            │  framework-native introspection + in-process dispatch
            ▼
   Existing backend application
   (Gin · chi · net/http · Express · Fastify · Next.js · Elysia ·
    FastAPI · Starlette · Flask · Django · ASP.NET Core ·
    Spring Boot sidecar · Laravel/Symfony sidecar)
```

Every adapter exposes the **same protocol contract**: the same method names, the same error codes, the same handshake shape, the same guard order for edits. What differs per adapter is the implementation underneath — how routes are discovered (a Gin engine's route table, ASP.NET Core's `EndpointDataSource`, a static annotation scan in the sidecars) and what the framework can execute in-process (a real FastAPI route, an EF Core `DbContext`, a PHP `php -l` check).

---

## Supported integrations

Fourteen adapters are certified against the language-neutral conformance suite, all at **Level 3** on `fixtureVersion` 33 / wire 1.11.0. Counts below are derived from `certification/*.json` and reproduced in CI; the per-certificate tables live in [docs/CERTIFICATION_MATRIX.md](docs/CERTIFICATION_MATRIX.md).

| Language | Framework | Package / entry point | Integration model | Transports | Certification |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Go | Gin | `go/pkg/adapters/gin` — `ginAdapter.Mount` / `AutoMount` | In-process | HTTP, SSE, WS | Level 3 · [go-gin.json](certification/go-gin.json) |
| Go | chi | `go/pkg/adapters/chi` — `chiAdapter.Mount` / `AutoMount` | In-process | HTTP, SSE, WS | Level 3 · [go-chi.json](certification/go-chi.json) |
| Go | `net/http` | `go/pkg/adapters/stdhttp` — `stdhttp.NewServeMux` | In-process (mux wrapper) | HTTP, SSE, WS | Level 3 · [go-stdhttp.json](certification/go-stdhttp.json) + [SSE](certification/transports/go-stdhttp-sse.json) / [WS](certification/transports/go-stdhttp-ws.json) |
| Node.js | Express | `tokensafe-backend-node` — `mountTokensafe` | In-process | HTTP, SSE, WS | Level 3 · [node-express.json](certification/node-express.json) + [SSE](certification/transports/node-express-sse.json) / [WS](certification/transports/node-express-ws.json) |
| Node.js | Fastify | `tokensafe-backend-node` — `registerTokensafe` | In-process | HTTP, SSE, WS | Level 3 · [node-fastify.json](certification/node-fastify.json) + [SSE](certification/transports/node-fastify-sse.json) / [WS](certification/transports/node-fastify-ws.json) |
| Node.js | Next.js App Router | `tokensafe-backend-node` — `createNextRouteHandlers` | In-process Route Handlers | HTTP, SSE | Level 3 · [next-app-router.json](certification/next-app-router.json) |
| Bun | Elysia | `tokensafe-backend-node/elysia` — `oumv()` plugin | In-process | HTTP, SSE, WS | Level 3 · [bun-elysia.json](certification/bun-elysia.json) + [SSE](certification/transports/bun-elysia-sse.json) / [WS](certification/transports/bun-elysia-ws.json) |
| Python | FastAPI | `tokensafe-backend-python` — `mount_tokensafe` | In-process | HTTP, SSE, WS | Level 3 · [python-fastapi.json](certification/python-fastapi.json) + [SSE](certification/transports/python-fastapi-sse.json) / [WS](certification/transports/python-fastapi-ws.json) |
| Python | Starlette | `mount_tokensafe_starlette` | In-process | HTTP, SSE, WS | Level 3 · [python-starlette.json](certification/python-starlette.json) + [SSE](certification/transports/python-starlette-sse.json) / [WS](certification/transports/python-starlette-ws.json) |
| Python | Flask (WSGI) | `tokensafe_python.adapters.flask` — `mount_tokensafe` | In-process (WSGI wrapper) | HTTP | Level 3 · [python-flask.json](certification/python-flask.json) |
| Python | Django (WSGI) | `tokensafe_python.adapters.django` — `mount_tokensafe` | In-process (WSGI wrapper) | HTTP | Level 3 · [python-django.json](certification/python-django.json) |
| .NET | ASP.NET Core (minimal APIs + MVC) | `TokenSafe.Oumv.AspNetCore` — `AddTokensafe()` / `UseTokensafe()` | In-process middleware | HTTP, SSE, WS | Level 3 · [dotnet-aspnetcore.json](certification/dotnet-aspnetcore.json) + [SSE](certification/transports/dotnet-aspnetcore-sse.json) / [WS](certification/transports/dotnet-aspnetcore-ws.json) |
| Java | Spring Boot | `java/src/dev/tokensafe/oumv/OumvSpring.java` | **Sidecar** (JDK single-file launcher, static annotation scan) | HTTP, stdio | Level 3 · [java-spring.json](certification/java-spring.json) + [stdio](certification/transports/java-spring-stdio.json) |
| PHP | Laravel, Symfony | `php/bin/oumv-php` | **Sidecar** (dependency-free PHP, static tokenizer scan) | HTTP, stdio | Level 3 · [php-laravel.json](certification/php-laravel.json) (stdio); HTTP wire: [Level 1 probe](certification/transports/php-laravel-http-wire.json) |

Reading the matrix:

- **In-process** adapters mount into the application's own process and introspect the framework's live route table. **Middleware** (ASP.NET Core) is the same model through `app.UseTokensafe()`. **Sidecars** (Spring, Laravel/Symfony) are separate processes that scan the project statically; they are not equivalent to the in-process adapters — they never boot the framework, so L4 traces exist only when `--app-url` points at the running application and `verify` dispatches to it over HTTP.
- **Transports in the table are the ones the adapter mounts.** A transport also has a separate certificate when it was exercised by the fixture suite over that binding — see the per-adapter links and [docs/CERTIFICATION_MATRIX.md](docs/CERTIFICATION_MATRIX.md). Go's Gin and chi adapters mount SSE and WebSocket, but only `net/http` carries separate SSE/WS certificates today.
- **stdio is a first-class transport elsewhere**: node-stdio (Level 3, 75/75), python-stdio (Level 3, 71/71) and the Spring/PHP sidecars. Go's stdio transport exists (`go/pkg/transport/stdio.go`, `go/cmd/oumv-mcp`) but has no committed certificate.
- **Next.js browser bridge is development-only.** `bridge: true` adds client-component visibility while a page is attached; both bridge route handlers answer `404` when `NODE_ENV=production`. It has two evidence reports — a scripted-page probe (95/95) and a real headless-Chrome session (88/88) — under `certification/next-app-router-bridge-sim.json` and `certification/browser/next-app-router-browser.json`.

---

## The four OUMV capabilities

The protocol is four pillars. Which parts are common and which are adapter-specific:

### Observe

Common across every adapter:

| Level | What it returns |
| :--- | :--- |
| L0 | Process pulse: service name, version, framework, runtime, uptime |
| L1 | Route surface: method + path for every route the framework serves |
| L2 | Route contract: parameters, request/response schema where the framework exposes one |
| L3 | Source: handler source for one endpoint with `startLine`/`endLine` and a sha256 OCC version |
| L4 | Recorded traces: real request executions with status, duration and errors |

Adapter-specific: the schema source differs (Pydantic in FastAPI, Roslyn-reflected types in .NET, validation tags in Go, static extraction in the sidecars), and **L4 exists only where requests really run through the app** — in-process adapters record them; a sidecar without `--app-url` answers `-32006` rather than fabricating a trace.

### Understand

- **`impact`** — what a change to a route, schema or handler touches, computed over the live route table.
- **`causality`** — why a recorded request failed, derived from L4 traces. `observed` stays `false` until an execution has actually been seen.
- Static analysis depth is adapter-specific: the Go adapter uses `go/parser` + `go/types`, ASP.NET Core uses Roslyn, Node parses with `@babel/parser`, Python with `ast`.

### Mutate

- **Guarded edits** (`oumv/applyEdit`, `oumv/previewEdit`) across `replace`, `create`, `patch`, `symbol`, `delete`, `rename` — with the same guard order in every adapter: path jail → file existence → OCC version check → syntax/type pre-flight → write.
- **Optimistic concurrency control**: every edit carries the `expectedVersion` (sha256) returned by `observe L3`; a stale version is rejected with `-32001` and nothing is written.
- **Pre-flight checks** differ per language: Go compiles the patched file in memory with `go/types`; .NET checks with Roslyn; Node parses with `@babel/parser`; Python with `ast.parse`; PHP with `php -l`; Java with `javac` (configurable via `--verify-cmd`).
- **Workspace boundaries** are enforced by every adapter: the workspace root is a jail, and sensitive files (`.env`, `.git`, SSH keys) are refused.

### Verify

- **In-process dispatch** where the framework allows it: Go re-enters the router, ASP.NET Core runs the endpoint's real `RequestDelegate` on a synthetic `HttpContext`, FastAPI/Starlette dispatch through ASGI, Express/Fastify re-enter the app, Django/Flask through WSGI.
- **Transactional dry-run & ephemeral DB sandboxes**:
  - `sandbox: { mode: "rollback" }` runs in one rolled-back transaction across Go (`pkg/db`), Python (SQLAlchemy), ASP.NET Core (`EfCoreSandbox`), Node (enhanced Prisma with `P2002`/`P2003` mapping, Drizzle, TypeORM `QueryRunner`), Spring (`OumvSandboxFilter` + `OumvDataSourceBeanPostProcessor` / `OumvDryRunDataSourceProxy`), and PHP/Laravel (`OumvSandbox`). Reports `DEFERRABLE` checks, `PRAGMA foreign_keys`, redacted `tableDiffs`, and PII-free `constraintViolation`. `rollbackStatus: "verified"` is set only when rollback was actually observed.
  - `sandbox: { mode: "ephemeral" }` runs multi-transaction flows that need real commits inside an isolated disposable database or schema clone (SQLite file clone, H2 in-memory, PostgreSQL temp schema via `OumvEphemeralDb` / Go & Python ephemeral helpers; Spring sidecar `--sandbox-ephemeral`).
- **Assertions & fault attribution**: supports declarative `expect` (`statusCode`, `fields`, `predicates`, `state`, `sqlInvariants`) separating `transportStatus` from `assertionStatus`, and classifies failures via `faultOrigin` (`application` | `oumv_adapter` | `sandbox`). ASP.NET Core ships full parity via `VerifyExpect.cs`, `DbConstraints.cs`, and `OumvOutboundSideEffectHandler.cs`.
- **Outbound side-effect guards**: pass `sideEffects: { mode: "fail_closed" | "record_stub" | "allow", allowHosts }` plus `sandboxSession` / `traceparent` to block or stub external HTTP and broker publishes while forwarding `X-OUMV-Sandbox-Session` and W3C `traceparent` to loopback/allowlisted services (Go `NewSandboxRoundTripper` / `GuardBrokerPublish`, Python `intercept_outbound_side_effects`, Node `runWithSideEffectGuard`, Java `OumvOutboundGuard`, .NET `OumvOutboundSideEffectHandler`).
- **Structured result**: status, duration, response body and per-phase timings. Sidecars verify by dispatching to the running application over HTTP (`--app-url`) or by running the configured command.
- **Honest limits**: a sandbox rollback covers only the transaction it opened. Unguarded side effects outside that transaction (queued jobs, emitted events, third-party HTTP calls, files written to disk) are **not** rolled back and are not claimed to be unless intercepted via outbound side-effect guards or isolated in `ephemeral` mode.

---

## Quickstarts

### Go / Gin

```bash
go get github.com/tokensafe-dev/tokensafe-backend/go@v0.24.4
```

```go
package main

import (
	"log"

	"github.com/gin-gonic/gin"
	ginAdapter "github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/gin"
)

func main() {
	r := gin.Default()
	r.GET("/api/orders", listOrders) // your existing routes

	// Development only: mounts route discovery, L4 tracing, in-process verify
	// and POST /__oumv/rpc on loopback. Outside APP_ENV=development nothing mounts.
	if err := ginAdapter.AutoMountAndServe(r, "127.0.0.1:8080"); err != nil {
		log.Fatal(err)
	}
}
```

For explicit control (a named service, a database sandbox, a token) build the runtime yourself:

```go
rt := oumv.NewRuntime(oumv.Config{Name: "orders-api", WorkspaceDir: "."})
ginAdapter.Mount(r, rt, ginAdapter.Options{DB: sqlDB}) // DB enables verify.sandbox + oumv/query
```

`go/` is a nested Go module, so it resolves against `go/vX.Y.Z` tags only.

### Node.js / Express

```bash
npm install tokensafe-backend-node
```

```ts
import express from 'express';
import { OumvRuntime, mountTokensafe, tracingMiddleware } from 'tokensafe-backend-node';

const app = express();
const runtime = new OumvRuntime({ workspaceDir: process.cwd() });
app.use(tracingMiddleware(runtime)); // L4 traces for every request
app.get('/api/orders', listOrders);

const oumv = mountTokensafe(app, { runtime }); // POST /__oumv/rpc + GET /__oumv/events
const server = app.listen(3000, '127.0.0.1');
const ws = oumv.attachWebSocket(server); // optional WebSocket binding
```

Fastify is `await registerTokensafe(app, { runtime })`; Elysia is the `oumv()` plugin from `tokensafe-backend-node/elysia`. Locally, set `APP_ENV=development` — outside a development tier the adapter mounts only when a token is configured.

### Python / FastAPI

```bash
pip install "tokensafe-backend-python @ git+https://github.com/tokensafe-dev/tokensafe-backend.git#subdirectory=python"
```

```python
from fastapi import FastAPI
from tokensafe_python import mount_tokensafe

app = FastAPI(title="Store API")

# Introspects routes and Pydantic schemas, mounts /__oumv/rpc, wires the
# SQLAlchemy rollback sandbox when an engine is discoverable.
mount_tokensafe(app)

@app.get("/api/products")
def list_products():
    return [{"id": "prod-1", "name": "Coffee Beans", "price": 14.50}]
```

Requires Python ≥ 3.10. Starlette apps use `mount_tokensafe_starlette`; Flask and Django mount their own `mount_tokensafe` from `tokensafe_python.adapters.flask` / `.django` (HTTP only — WSGI hosts). A headless stdio mode exists: `python -m tokensafe_python.stdio --workspace /path/to/app`.

### .NET / ASP.NET Core

```bash
dotnet add package TokenSafe.Oumv.AspNetCore
```

```csharp
var builder = WebApplication.CreateBuilder(args);
builder.Services.AddControllers();
builder.Services.AddTokensafe(); // scans DI for DbContexts → enables verify.sandbox

var app = builder.Build();
app.UseWebSockets();             // for the WebSocket binding
app.UseTokensafe();              // JSON-RPC /__oumv/rpc, SSE /__oumv/events

app.MapGet("/api/orders", (AppDbContext db) => Results.Json(db.Orders.ToList()));
app.MapControllers();
app.Run();
```

Targets `net8.0` and `net10.0`. `AddTokensafe()` is optional without EF Core; `UseTokensafe()` then runs with defaults.

### More integrations

```go
// chi
r := chi.NewRouter()
r.Get("/api/orders", listOrders)
chiAdapter.Mount(r, rt)

// net/http
mux := stdhttp.NewServeMux(rt)
mux.HandleFunc("GET /api/orders", listOrders)
mux.Mount("/__oumv/rpc")
```

```ts
// Next.js App Router — app/api/tokensafe/route.ts
import { createNextRouteHandlers } from 'tokensafe-backend-node';
const handlers = createNextRouteHandlers({ verifyFetch: (request) => dispatchMyRoutes(request) });
export const POST = handlers.POST;
export const GET = handlers.GET;
```

```ts
// Elysia (Bun)
import { Elysia } from 'elysia';
import { oumv } from 'tokensafe-backend-node/elysia';

const app = new Elysia()
  .get('/api/orders', () => ({ orders: [] }))
  .use(oumv({ authToken: process.env.OUMV_TOKEN }));
```

```bash
# Spring Boot sidecar (JDK 17+; scans annotations, never boots the app)
java java/src/dev/tokensafe/oumv/OumvSpring.java --root /path/to/spring-app --port 7331 \
  --token "$OUMV_TOKEN" --app-url http://127.0.0.1:8080

# Laravel / Symfony sidecar (PHP 8.1+, no Composer)
php bin/oumv-php --root /path/to/app --stdio --app-url http://127.0.0.1:8000
```

`--app-url` is what lifts a sidecar to Level 3: `verify` dispatches to the running application and the real response becomes an L4 trace.

---

## Reference Go Runtime

`tokensafe.New()` is the native Go runtime the adapters are built on. It is documented here as a reference implementation — for tests, examples, and for services that want the runtime without a framework adapter. It is not the recommended adoption path.

```go
app := tokensafe.New()

tokensafe.Post(app, "/api/v1/orders", func(c *tokensafe.Context, req CreateOrderReq) (*OrderResp, error) {
	c.Status(http.StatusCreated)
	return &OrderResp{ID: "ord-1", Item: req.Item, Amount: req.Amount, Status: "PENDING"}, nil
})

// In-memory dispatch without binding a port
res := app.Simulate(http.MethodGet, "/api/v1/orders/ord-1", nil)
app.Run(":8080")
```

The Go module also carries the pieces adapters are assembled from: `go/pkg/oumv` (runtime, config, sessions), `go/pkg/transport` (HTTP, SSE, WebSocket, stdio), `go/pkg/mutate` (OCC patcher + compiler guard), `go/pkg/db` (transactional sandbox) and `go/pkg/conformance` (fixture runner).

---

## Security and deployment model

OUMV exposes a mutation surface, so every implementation **fails closed**.

### Development versus production

| Deployment | Behaviour |
| :--- | :--- |
| Development tier | Enabled on loopback with all four pillars |
| Anything else (staging, production, unset, unknown) | Nothing is mounted; the app keeps its own `404` |
| Non-development **with** `TOKENSAFE_OUMV_AUTH_TOKEN` | Mounted, every binding requires the token |
| `TOKENSAFE_OUMV_ENABLED=false` | Disabled in every tier |

What counts as the development tier is per implementation, and the differences matter:

| Implementation | Tier variables read | Development tier |
| :--- | :--- | :--- |
| Go (`oumv.DetectEnvironment`) | `APP_ENV`, `ENVIRONMENT`, `GO_ENV` | `development`, `local` |
| Python (`tokensafe_python.env`) | `APP_ENV`, `ENVIRONMENT`, `FLASK_ENV`, `DJANGO_ENV`, `ENV` | `development`, `dev`, `local`, `localhost`, `test` |
| .NET (`OumvDeploymentGate`) | `ASPNETCORE_ENVIRONMENT`, `DOTNET_ENVIRONMENT` | `Development`, `Dev`, `Test`, `Local` |
| Node.js | delegated to `tokensafe-oumv` runtime-core (`APP_ENV` / `ENVIRONMENT`) | development tiers, or a configured token |
| Spring / PHP sidecars | no tier variable — it is an explicit process you launch | always on for the process; loopback bind + cross-site guard |

Python and .NET also honour the launcher marker `TOKENSAFE_OUMV_AUTOMOUNT=1` (written by `tokensafe run-backend`) when no explicit tier is set; an explicit production tier always wins. Python additionally lets an in-process client (ASGI test transport, Django test client) through only with `TOKENSAFE_OUMV_IN_PROCESS=1`.

### Rules enforced at startup

1. **Fail-closed default** — an unset or unknown environment is treated as production and the RPC endpoint is not mounted.
2. **Non-loopback needs a token** — binding to a non-loopback interface fails (or answers `403` with `reason: token_required_non_loopback` on the sidecars) unless a token is configured.
3. **No wildcard CORS with auth** — `*` is rejected when a token is required or in production; an accepted `Origin` is reflected with `Vary: Origin`.
4. **Cross-site guard** — without a token, `Host` must be loopback or explicitly allow-listed (DNS-rebinding guard); `Origin: null` is refused.
5. **Transport auth covers every binding** — a configured token is required on the HTTP POST, the SSE stream, the WebSocket upgrade and stdio; a missing, invalid or wrong-scheme credential answers `401` with the `-32007` envelope before dispatch.
6. **Workspace jail and sensitive files** — path traversal (`../`) and reads/edits of `.env`, `.git`, SSH keys and similar files are refused.

Development tooling is not a production endpoint: never expose `/__oumv/rpc` to public production traffic. If you want observability without mutation in a deployed environment, use a read-only deployment.

### Read-only deployments (spec §8.5)

Read-only is a **shape of the runtime, not a check inside it**: the writing methods are never registered, so a call answers `-32601 METHOD_NOT_FOUND` and cannot be reached at all. The handshake advertises `capabilities.readOnly: true` and omits `mutate`/`verify`. Absent: `oumv/mutate`, `oumv/applyEdit`, `oumv/previewEdit`, `oumv/verify`, `oumv/build`, plus the `mutation.*` extensions. Reading stays: `handshake`, `disconnect`, `observe`, `understand`, `getSource`, `index`, `cancel`, `query`.

| Stack | Switch |
| :--- | :--- |
| Go (gin / chi / stdhttp) | `TOKENSAFE_OUMV_READ_ONLY=1`, or `TOKENSAFE_OUMV_MUTATE=false TOKENSAFE_OUMV_VERIFY=false` |
| Python (FastAPI / Starlette / Flask / Django) | `mount_tokensafe(app, read_only=True)`, or `TOKENSAFE_OUMV_READ_ONLY=1` |
| Node.js | `TOKENSAFE_OUMV_READ_ONLY=1`, `createReadOnlyRuntime()`, or `capabilities: { mutate: false, verify: false }` |
| ASP.NET Core | `AddTokensafe(o => o.ReadOnly = true)`, or `TOKENSAFE_OUMV_READ_ONLY=1` |
| Spring / PHP sidecars | `--read-only` |

Each runtime has a committed read-only certificate (`certification/*-readonly.json`), a second run of the same suite with the writing pillars off.

### Rollback scope — what a dry-run does and does not undo

A transactional sandbox opens a transaction, runs the handler with the dry-run marker, and rolls that transaction back. `rollbackStatus: "verified"` is reported only when the rollback was observed. That guarantee is scoped to the transaction: side effects a handler performs outside it — message queues, outbound HTTP calls, caches, files, emails — are **not** rolled back, and the protocol does not claim they are. For multi-transaction flows that must commit, opt into `sandbox: { mode: "ephemeral" }` against a disposable database or schema clone. To stop or capture external HTTP and broker calls during dry-run checks, enable the outbound side-effect guard (`sideEffects.mode = "fail_closed"` or `"record_stub"`).

---

## Certification

<!-- certification:start -->
**14 adapters certified at Level 3** against 78 language-neutral conformance fixtures (`fixtureVersion` 33), each over the transport an agent actually uses. Generated from `certification/*.json` by `scripts/render_certification.py`; CI fails when this block or the header badge no longer matches the reports.

| Adapter | Framework | Transport exercised | Fixtures | Level | Cases | Report |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `bun-elysia` | Elysia (Bun) | Bun `POST /__oumv/rpc` + SSE/WS | v33 | **3** | 92/92 | [certification/bun-elysia.json](certification/bun-elysia.json) |
| `dotnet-aspnetcore` | ASP.NET Core | ASP.NET Core `POST /__oumv/rpc` | v33 | **3** | 92/92 | [certification/dotnet-aspnetcore.json](certification/dotnet-aspnetcore.json) |
| `go-chi` | chi | HTTP `POST /__oumv/rpc` | v33 | **3** | 89/89 | [certification/go-chi.json](certification/go-chi.json) |
| `go-gin` | Gin | HTTP `POST /__oumv/rpc` | v33 | **3** | 89/89 | [certification/go-gin.json](certification/go-gin.json) |
| `go-stdhttp` | net/http | HTTP `POST /__oumv/rpc` | v33 | **3** | 89/89 | [certification/go-stdhttp.json](certification/go-stdhttp.json) |
| `java-spring` | Spring Boot | JDK `POST /__oumv/rpc` + stdio | v33 | **3** | 89/89 | [certification/java-spring.json](certification/java-spring.json) |
| `next-app-router` | Next.js App Router | Web `Request`/`Response` `POST /__oumv/rpc` | v33 | **3** | 92/92 | [certification/next-app-router.json](certification/next-app-router.json) |
| `node-express` | Express | Node `POST /__oumv/rpc` | v33 | **3** | 89/89 | [certification/node-express.json](certification/node-express.json) |
| `node-fastify` | Fastify | Node `POST /__oumv/rpc` | v33 | **3** | 89/89 | [certification/node-fastify.json](certification/node-fastify.json) |
| `php-laravel` | Laravel / Symfony | PHP `POST /__oumv/rpc` + stdio | v33 | **3** | 78/78 | [certification/php-laravel.json](certification/php-laravel.json) |
| `python-django` | Django (WSGI) | WSGI `POST /__oumv/rpc` | v33 | **3** | 89/89 | [certification/python-django.json](certification/python-django.json) |
| `python-fastapi` | FastAPI | ASGI `POST /__oumv/rpc` | v33 | **3** | 89/89 | [certification/python-fastapi.json](certification/python-fastapi.json) |
| `python-flask` | Flask (WSGI) | WSGI `POST /__oumv/rpc` | v33 | **3** | 89/89 | [certification/python-flask.json](certification/python-flask.json) |
| `python-starlette` | Starlette | ASGI `POST /__oumv/rpc` | v33 | **3** | 89/89 | [certification/python-starlette.json](certification/python-starlette.json) |

Counted separately, never folded into the adapter total: 14 read-only profiles (§8.5), 6 workspace-policy profiles (§14.2), 18 optional-transport certificates, 3 production-gate certificates (§8). Per-report counts and levels: [docs/CERTIFICATION_MATRIX.md](docs/CERTIFICATION_MATRIX.md).
<!-- certification:end -->

**What Level 3 means.** The conformance suite is language-neutral and fixture-driven; each certificate records which cases ran, which passed, and which were skipped. Levels are cumulative and a skipped case never counts as a pass — a missing capability caps the claim instead of inflating it. Level 3 requires, over the transport an agent actually uses:

- a passing handshake and wire-shape validation;
- live route observation with source retrieval and an OCC version token;
- a guarded edit rejected on a stale version and on a syntax error;
- an in-process (or dispatched) `verify` with structured evidence;
- **L4 request traces from real executions** — which is why a source-level sidecar only reaches Level 3 when `--app-url` gives it a live application.

**What it does not mean.** Certification is protocol-conformance evidence. It does not prove your application is correct, secure, or free of side effects, and it is not a performance claim.

**Reproducing locally** (CI re-derives every report in the `certification` job and diffs it against the committed files):

```bash
# Go adapters
cd go && CERT_OUT_DIR=../certification go test ./pkg/adapters -run TestAdapterCertification

# Python — HTTP and stdio
cd python && CERT_OUT_DIR=../certification .venv/bin/python -m pytest -q tests/test_conformance.py tests/test_stdio.py

# Node adapters — HTTP, stdio, SSE and WS
cd node && CERT_OUT_DIR=../certification pnpm test

# Sidecars and ASP.NET Core (each boots the real framework application)
cd java && ./certify.sh
cd ../php && ./certify.sh
cd ../dotnet && ./certify.sh
```

The README block above, the header badge and [docs/CERTIFICATION_MATRIX.md](docs/CERTIFICATION_MATRIX.md) are all generated from `certification/*.json` (`scripts/render_certification.py`, `scripts/certification_matrix.py`); CI fails when any of them is stale.

---

## Benchmarks

Measured and simulated results are kept apart on purpose.

### Measured — real agent runs

[`go/benchmark/OUMV_AGENT_MATRIX_V8.md`](go/benchmark/OUMV_AGENT_MATRIX_V8.md) is the current measured matrix:

| | |
| :--- | :--- |
| Model | `deepseek-chat`, temperature 0 |
| Tasks | 5 regression tasks in a throwaway copy of `tokensafe-backend/go` (one deliberate regression each) plus 200 generated service files |
| Runs | 5 per task per arm — 75 sessions, $0.3354 spent |
| Oracle | 12 assertions re-run after every agent step (`go test ./benchmark -run TestGroundTruthOracleVanilla`) |
| Arms | `baseline` file/search/command tools · `tokensafe` the product MCP server · `oumv` the shipped Go adapter |
| Measurement | tokens and cost from the provider's `usage` payload |

| Arm | Solved | Mean steps | Mean input | Mean output | Cost/run |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 18/25 | 8.2 | 82,647 | 1,633 | $0.0093 |
| `tokensafe` | 25/25 | 4.2 | 22,032 | 501 | $0.0026 |
| `oumv` | 25/25 | 3.2 | 9,007 | 547 | $0.0015 |

`oumv` vs `baseline`: −89.1% input, −84.4% cost, −60.5% steps. `tokensafe` vs `baseline`: −73.3% input, −71.9% cost, −48.3% steps.

Limits: one model, one language (Go), five synthetic regression tasks, five runs per cell. The number measures the adapter plus the product loop on that task family — it is not a general productivity claim, and the `tokensafe` arm measures the TokenSafe **product**, not the OUMV protocol. Per-task tables, method and the earlier runs (v4–v7) are in [`go/benchmark/`](go/benchmark/).

### Deterministic protocol-level numbers

No model involved — these come from `tokensafe bench-oumv --mechanics`, and count characters or milliseconds:

- one `observe L3` call resolves an endpoint to its handler body in **721 chars**, where search + read costs **5,115 chars**;
- an in-process `verify` takes **1.2 ms** (27 ms including the helper process), against **~3.1 s** for a test-oracle run;
- a stale `expectedVersion` is rejected with `-32001`, a syntactically broken edit with `-32002`.

### Simulated — method demonstration only

[`go/benchmark/THREE_ARM_REPORT.md`](go/benchmark/THREE_ARM_REPORT.md) is a three-arm order-processing sandbox in which **only the `oumv` arm is measured** (real JSON-RPC round trips, bytes counted, 740 tokens, 5 turns). The `baseline` and `tokensafe` rows come from fixture traces (`go/benchmark/traces`) and are labelled SIMULATED. It is a model of the intended workflow and must not be quoted as a performance result.

The older AUB scorecard's 24.6× figure was derived from those fixture traces and is **not** published as a result; the raw write-up remains in [`go/benchmark/BENCHMARK_REPORT.md`](go/benchmark/BENCHMARK_REPORT.md) for methodology review only.

Reproduce locally:

```bash
cd go
go test ./benchmark/three_arm            # three-arm method demonstration
CERT_OUT_DIR=/tmp/out go test ./benchmark/three_arm
go run ./benchmark/cmd/main.go           # CLI benchmark runner
```

---

## Advanced capabilities

- **Compiler pre-flight (Go)** — `go/pkg/mutate` patches a symbol in memory and type-checks the result with `go/parser` + `go/types`; a patch that does not compile is rejected before the file is touched.
- **Database sandbox** — Go `pkg/db` over `database/sql`, Python SQLAlchemy, EF Core `DbContext` discovery, Node db/prisma detection. `oumv/query` offers read-only SQL over the same connection; writes are refused with `-32003`.
- **In-memory verification** — `.NET` runs the endpoint's real `RequestDelegate` on a synthetic `HttpContext`; Go re-enters the router; Python dispatches through ASGI/WSGI. No network hop.
- **AST-based edits** — symbol-level replacement rather than text replacement, with OCC version checks and automatic backups under `.tokensafe/backups/`.
- **Runtime causality** — `oumv/understand` derives causality from recorded traces only; `observed` stays `false` until a real execution is in the ring.
- **Build and cancel** — `oumv/build` runs a project-declared build command (or an allow-listed one), answering an honest `skipped` when nothing is declared; `oumv/cancel` is cooperative and `requestId`-scoped.
- **Discovery descriptor (spec §9.2)** — a mounted runtime with a known origin writes `~/.tokensafe/runtimes/<hash>.json` (mode `0600`, outside the repository) so agents find it without configuration.
- **CLI scaffolding** — the `tokensafe` CLI (separate repository) provides `tokensafe inject` (adds the adapter call between markers and reverts on failure) and `tokensafe create <name> --template go`. The adapters do not require it.

Detailed implementation documentation lives next to each adapter: [`go/`](go/), [`node/README.md`](node/README.md), [`python/README.md`](python/README.md), [`dotnet/README.md`](dotnet/README.md), [`java/README.md`](java/README.md), [`php/README.md`](php/README.md).

---

## License

| Path | License |
| :--- | :--- |
| Repository and Go module (`go/`) | [Apache-2.0](LICENSE) |
| Python runtime (`python/`) | Apache-2.0 from 0.5.0 ([python/LICENSE](python/LICENSE)) |

The Python runtime shipped under MIT up to and including 0.3.0. That grant is irrevocable for copies already distributed, but new versions ship under Apache-2.0, matching the Go module and the rest of the stack. Versions ≤ 0.3.0 keep their MIT metadata; nothing is back-dated.

"OUMV Certified" and the certification badge are marks and are not licensed by either grant — see [TRADEMARK.md](https://github.com/tokensafe-dev/oumv/blob/main/TRADEMARK.md).
