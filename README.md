# mcpproxy: Config-Driven MCP Host

> **⚠️ Disclaimer:** This software is **experimental** and provided **as-is**, with no
> guarantees of security, stability, or fitness for any particular purpose. It has not
> undergone a security audit. Do not expose it to untrusted networks or use it to handle
> sensitive data in production. See [LICENSE](LICENSE) for the full MIT license terms.

A Dockerized, config-driven MCP server with a built-in web UI.  
Each tool **provider** is a single YAML file under `tools/`. The YAML contains:

- The Python code for all tool functions (embedded directly in the file)
- One or more tool declarations that reference those functions
- Per-tool input schemas, secrets, and auth metadata
- Or a `package:` block to delegate to any existing MCP subprocess server — launched
  via `npx`, `uvx`, `python -m`, or any installed binary
- Or a `package:` + `repository:` pair to clone a git repo, run build commands, and
  spawn the resulting stdio MCP server — useful for servers distributed only as source
- Or a `package:` block running the [`mcp-remote`](https://www.npmjs.com/package/mcp-remote)
  bridge to reach a **remote, OAuth-protected** server (e.g. the official Asana MCP) — the
  bridge walks you through the OAuth flow and refreshes the token automatically. The web UI's
  **Remote MCP Server** wizard option builds this for you from just the server URL.

`server.py` loads every YAML at startup, installs declared `requirements` (pip packages),
runs `setup_commands`, then registers each tool automatically — no Python files to
maintain separately, no changes to `server.py` needed when adding new tools.

By default this setup runs **in the background**: the MCP server starts accepting
requests immediately while each provider's dependencies install. A tool whose provider
is still installing returns a structured **retry directive** instead of blocking — see
[Non-blocking startup](#non-blocking-startup) below.

Three **built-in tools** (`mcpproxy__listfiles`, `mcpproxy__getfile` and
`mcpproxy__deletefile`) are always registered without any YAML config.  They give LLMs
access to a configurable directory (default: `/app/files`, mountable as a Docker volume)
— useful for retrieving screenshots and snapshots produced by package providers such as
Playwright MCP, and for cleaning those artefacts up afterwards.  The first two are
read-only; `mcpproxy__deletefile` removes one file, empty directory, or symlink
permanently and can be withheld entirely with `MCPPROXY_ENABLE_DELETEFILE=0`.

## Tool names advertised to the LLM

Every tool is advertised to MCP clients as **`<provider>__<tool>`** — the provider
name (the YAML filename without the `.yaml` extension, normalized to `[a-zA-Z0-9-]`)
joined to the tool's own `name` by a double underscore. For example, a YAML file
`tools/playwright.yaml` declaring a tool `browser_navigate` is exposed to the LLM
as `playwright__browser_navigate`. This guarantees that tools from different
providers cannot collide, even if they happen to share a name.

The three built-in tools follow the same convention: `mcpproxy__listfiles`,
`mcpproxy__getfile` and `mcpproxy__deletefile`. The `name:` field in your YAML stays
unprefixed — the prefix is added automatically when the tool is registered.

## Ports

| Port | Service |
|---|---|
| **8888** | MCP endpoint — `http://localhost:8888/mcp` |
| **8889** | Web UI & OpenAI-compatible tools endpoint — `http://localhost:8889` |
| **8766** | Optional, loopback only: the colab-mcp WebSocket when the Colab provider is used (see [Part 3.1](#part-31-servers-that-add-tools-while-running-google-colab)). |
| **8887** | Loopback-only OAuth callback for containerized `mcp-remote` bridges. Bound by `mcp-remote` itself, not by mcpproxy, and only while a flow is pending — see [Manual OAuth callback](#manual-oauth-callback). |

## Message correlation

One MCP message is one line, but a line is not necessarily the reply to the request just
sent: servers emit notifications (logging, progress, cancellation) whenever they like, and a
reply that arrives after its caller timed out is still queued behind it. mcpproxy matches
replies to requests by JSON-RPC id, so a notification is never mistaken for a response, a
late reply is discarded rather than becoming the next call's answer, and a non-JSON line on
stdout (a wrapper script's banner, say) is recorded for diagnostics instead of failing the
call in flight.

## Message size

One MCP message is one line on the subprocess's stdout, and asyncio caps a line at 64 KiB by
default. Servers with large tool lists (Asana's, for one) exceed that on the `initialize` or
`tools/list` reply, which used to surface as
`Separator is found, but chunk is longer than limit` and made the server unusable.

mcpproxy reads with a 16 MiB ceiling instead. Raise it with `MCPPROXY_STREAM_LIMIT` (bytes) if
a server sends something larger; the error message names the variable when it happens.

## Non-blocking startup

Provider setup — cloning/building repository providers, `pip install`-ing each
provider's `requirements`, and running its `setup_commands` (e.g.
`npx playwright install chrome`) — can take a long time. Rather than block the
MCP server until all of that finishes, mcpproxy **registers every tool up front
and runs the setup in the background**:

- The MCP endpoint on `8888` and the UI on `8889` come up **immediately**, and the UI
  stays responsive throughout: slow work started from it (dependency installs, repository
  clones, build commands) runs on worker threads rather than the request loop that also
  serves the provider list, status polling and the pending-auth banner.
- The OAuth callback forwarders bind before any of that, so an authorization callback
  arriving mid-startup still has somewhere to land.
- `mcp-remote` bridges are warmed **concurrently**. One that needs a browser holds its
  spawn open for its whole `--auth-timeout` window, so warming them in sequence let a
  single such provider stop every later one from being warmed at all — those stayed in
  neither state and the UI reported them as `unknown` for as long as the human took.

While a bridge is mid-authorization, introspecting the same provider (opening it in the
editor, or the wizard's re-scan) is refused rather than starting a second `mcp-remote`
process — two would overwrite each other's stored PKCE verifier. That is reported as a
state, with the authorization link that unblocks it, not as an error.
- Every tool is advertised right away, so MCP clients see the full tool list at
  once.
- A call to a tool whose provider is **still installing** returns a structured
  retry directive instead of failing or hanging:

  ```json
  {
    "ok": false,
    "tool": "playwright__browser_navigate",
    "status": "initializing",
    "retry_after_seconds": 15,
    "message": "Tool 'playwright__browser_navigate' is not ready yet — provider 'playwright' is still installing its dependencies. Wait ~15s and call this tool again."
  }
  ```

  The calling LLM reads the message and retries shortly. The built-in tools
  (`mcpproxy__listfiles` / `mcpproxy__getfile` / `mcpproxy__deletefile`) are always
  ready immediately.

- If a provider's setup **fails**, its tools return `"status": "failed"` with the
  error at call time (the rest of the server stays up).

Knobs:

| Variable | Default | Meaning |
|---|---|---|
| `MCPPROXY_BACKGROUND_SETUP` | `1` | Set to `0` to run setup synchronously before the server starts (the old blocking behaviour). |
| `MCPPROXY_INIT_RETRY_SECONDS` | `15` | Seconds advertised in the `retry_after_seconds` field of the directive. |
| `MCPPROXY_ENABLE_DELETEFILE` | `1` | Set to `0` to leave `mcpproxy__deletefile` unregistered, keeping the built-in file surface read-only. See [Built-in file tool environment variables](#built-in-file-tool-environment-variables). |

Startup stays fast across restarts because pip/uv/npm caches and cloned repos are
persisted via Docker volumes — see [Volumes & caching](#volumes--caching).

## Layout

```text
.
├── Dockerfile
├── docker-compose.yml              ← base: named volumes (prod/CI)
├── docker-compose.override.yml     ← dev: bind mounts (auto-merged locally)
├── run_local.sh                    ← interactive local setup + launch
├── requirements.txt
├── requirements-dev.txt            ← test dependencies
├── server.py
├── config.py                       ← shared env-var config (imported by all modules)
├── process_runner.py               ← spawns & proxies any stdio MCP subprocess
├── builtin_tools.py                ← built-in mcpproxy__listfiles / getfile / deletefile tools
├── rest_provider.py                ← REST providers + OAuth token stores (shared by code providers)
├── code_auth.py                    ← managed sign-in (auth: block) for code providers
├── device_code_auth.py             ← device-code sign-in, refresh, encrypted token cache
├── frontend/
│   └── app.py                      ← FastAPI UI server (port 8889)
├── .env.example
├── handlers/
│   └── elicitation.py              ← shared mid-call input helper
├── tests/
│   ├── conftest.py
│   ├── test_server.py
│   ├── test_frontend.py
│   ├── test_with_ollama.sh         ← quick end-to-end MCP + Ollama sanity check
│   ├── mcp_interactive.sh          ← interactive tool picker & tester
│   └── ollama_agent.py             ← agentic tool-calling loop (Python)
└── tools/                          ← gitignored; mount at runtime
    └── <your-provider>.yaml        ← provider: code + tool declarations
```

`tools/` is gitignored — it is never committed and is mounted into the container at runtime.

## Web UI

Open **`http://localhost:8889`** in your browser after starting the server.

### Tools tab

- Browse all loaded providers (left panel)
- Click any provider to open its fields in a form editor
- Edit documentation, code, and per-tool fields (name, description, parameters)
- Add or remove tools with the **+ Add Tool** / **✕** buttons
- **Enable / disable** individual tools with the switch in each tool card's header.
  A disabled tool is kept in YAML (as `enabled: false`) but not registered with MCP
  and not shown to the LLM — toggle it back on later without re-typing the schema.
- **Function / Tool-name menu** — when mcpproxy can discover the legal set of names
  (`async def` symbols in your code, or `tools/list` returned by a package's
  stdio server), the field becomes a dropdown plus an **Other…** option so you can
  pick from the menu or type a custom value. Discovery runs automatically when you
  open a provider, when the code changes, and when the package command field loses
  focus; the **↻ Re-scan** button forces a refresh. Failure is silent — the
  dropdown just falls back to "Other…" so you can always free-type.
- **Save** — write the file; restart MCP server to reload
- **🔑 Secrets** — manage `.env` values for every variable the provider declares:
  per-tool `secrets.env`, `package.env_keys`, `repository.env_keys`, and REST auth `*_env`.
  Saving takes effect on the next tool call; no restart is needed for a secret.
  **⟳ Reload secrets** (in the same dialog) re-reads `.env` on demand and reports which
  variable *names* changed, for when the file was edited outside the UI
- **⚙ Settings** (navbar) — the server name reported to MCP clients (`MCP_SERVER_NAME`).
  It is only a display name: tool names are namespaced from each provider's YAML filename,
  so changing it cannot break a provider. Applied on the next restart, and the dialog says
  so while a saved value is not yet live.
- **Delete** — remove the provider YAML

### New Provider wizard

Click **+ New Provider** and choose a provider type. Each mode card carries a short
*"Best for…"* hint with concrete examples so it's clear which one fits your situation:

| Type | Best for | Description |
|---|---|---|
| **Remote MCP Server** | Hosted SaaS tools that already speak MCP (Asana, Linear, Notion, GitHub) where you just have a URL | Paste a remote, OAuth-protected MCP server URL; mcpproxy bridges it with `npx -y mcp-remote <url>`, introspects its tools, and handles auth automatically. |
| **Package** | Published MCP servers you install and run locally (Playwright, filesystem, Slack) | Enter any command that launches a stdio MCP server (`npx`, `uvx`, `python -m`, or an installed binary). When you click **Next**, mcpproxy auto-introspects the command and pre-populates the tool list; if introspection fails you can still proceed and add tools by hand. |
| **Repository** | MCP servers distributed as source you build yourself | Provide a git URL and a list of build commands. mcpproxy clones the repo, runs the build commands, then introspects the resulting stdio MCP server. The URL and build commands are persisted in YAML so the repo can be re-cloned and re-built automatically on every container restart. |
| **REST / OAuth API** | Any plain web API with no prebuilt MCP server (Stripe, OpenWeather, internal services) | Point at a REST API: a base URL plus an OpenAPI spec (imported into tools automatically) or hand-entered endpoints, with optional OAuth. Each endpoint becomes an MCP tool. See [REST / OAuth providers](#rest--oauth-providers). |
| **Python code** | Quick custom logic, glue, or calculations you write inline | Write `async def` functions; the UI lists the ones it finds as you type. Each becomes a tool entry. |

After the provider step, the wizard shows a **Secrets** step: any `secrets.env` entries
in the provider are listed, and you can fill in their values to save them directly to `.env`.

### Manual OAuth callback

OAuth providers redirect the approving browser to a `localhost` callback. That resolves to
whichever machine the *browser* is on — so authorizing from a laptop while mcpproxy runs on a
server leaves the authorization code stranded in an address bar that failed to load.

Every place the UI asks you to authorize also offers a manual path: the pending-auth banner, the
**🔐 Re-authorize** button on a package provider, the **🔐 Authorize** buttons for REST and
`oauth:` providers, and the New Provider wizard. Each opens the same dialog:

1. Pick the provider.
2. Paste the whole URL from the browser's address bar (a bare `code=…&state=…` works too).
3. Press **Deliver callback**.

What happens next depends on which flow it is, because the two differ in who holds the PKCE
verifier:

- **`mcp-remote` bridges** hold their own, so mcpproxy cannot exchange the code. It replays the
  callback against the loopback listener the bridge is still waiting on inside the container.
- **REST `authorization_code` providers and `oauth:` blocks** keep their state in mcpproxy, so
  the code is exchanged in process.

An authorization link and its callback listener expire together, and the banner disappears with
them. **🔄 Restart & get a new link** re-spawns the bridge and hands back a fresh link — use it
whenever a link went stale before you got to it.

The dialog also exposes [callback listener diagnostics](#verifying-the-callback-chain).

> The pasted URL contains a live, single-use authorization code. mcpproxy never logs it, never
> returns it, and clears the field as soon as it is submitted — but it is a secret in transit, and
> codes expire in about a minute, so paste promptly.

### Browse providers catalog

The **🗂 Browse** button (next to **+ New Provider**) opens a searchable catalog of known
MCP servers and REST/OpenAPI APIs. Pick one and click **Configure →** — it opens the New
Provider wizard with the right mode selected and the URL or OpenAPI spec pre-filled, then
the usual introspection flow runs as if you'd typed it by hand.

The catalog is **hybrid**:

- A **curated list** is bundled in the repo at `frontend/catalog.json` — the offline-safe
  default. Add or edit entries there (each is either a `mcp_remote` entry with a `url`, or
  a `rest_openapi` entry with an `openapi_url`).
- Ticking **Probe live registries** also queries external sources — the official
  [MCP registry](https://registry.modelcontextprotocol.io), [Smithery](https://smithery.ai)
  (needs `SMITHERY_API_KEY`), and [APIs.guru](https://apis.guru) for OpenAPI specs. Sources
  are fetched concurrently with per-source error isolation and a short cache, so one slow or
  unavailable registry never blocks the others or the curated list.

`/api/catalog` only ever contacts that fixed set of registry hosts (it takes no caller-supplied
URL), and the server never fetches a catalog entry's own URL — that only happens through the
existing, already-guarded wizard introspection. Knobs: `MCPPROXY_CATALOG_LIVE` (set `0` to
disable live probing entirely), `MCPPROXY_CATALOG_TTL` (cache seconds, default `900`),
`MCPPROXY_CATALOG_TIMEOUT` (per-request seconds, default `8`), `MCPPROXY_CATALOG_MAX_PER_SOURCE`
(entry cap per live source, default `150`).

### Secrets manager

The **🔑 Secrets** button (also available in the wizard's final step) reads all `secrets.env`
entries from the selected provider, shows which variables are already set in `.env`, and lets
you fill in or update missing values — all without leaving the browser.

### Files manager

The **📁 Files** navbar button opens a file browser over the volume-mounted directories
(`tools`, `files`, and `repos` — i.e. `/app/tools`, `/app/files`, `/app/repos` in the
container). From the browser you can:

- **Browse** with a root selector and clickable breadcrumb navigation
- **📁 New folder** — create subdirectories (e.g. `tools/secrets/`)
- **⬆ Upload** — drop one or more files into the current directory (e.g. a Google
  `client_secret.json` for the [OAuth bootstrap](#oauth-token-file-bootstrap-oauth-block))
- **Download** any file by clicking it
- **🗑 Delete** files and directories (non-empty directories ask before deleting recursively)

All paths are validated against the whitelisted roots (directory-traversal and
symlink-escape attempts are rejected), and uploads stream to disk with a size cap
(`MCPPROXY_MAX_UPLOAD_BYTES`, default 50 MB).

### Provider status badges

While background setup is running, the left-panel provider list shows live badges:

| Badge | Meaning |
|---|---|
| **⏳ initializing** (yellow) | Provider dependencies are still installing; tools are advertised but return a retry directive until setup finishes. |
| **✗ setup failed** (red, with tooltip) | Provider setup failed. Hover the badge for the setup error. Other providers remain available. |
| *(no setup badge)* | Provider setup completed. For remote OAuth bridges, this does not by itself prove account authentication; inspect `auth_status` or call a read-only identity tool. |

The badges are updated every 4 seconds via `GET /api/provider-status`. A provider stays
marked **⏳ initializing** for as long as it needs — it is never changed to "failed" because
of timing alone; only an actual exception during setup produces the red badge.

### Registered tools list

The **📋 Tools** navbar button opens a read-only panel showing every tool currently
exposed by the proxy, grouped by provider. Each provider section shows:

- A status badge (⏳ initializing / ✓ ready / ✗ failed)
- The number of tools it contributes
- Each tool's short name and description

A filter box narrows results by tool name or description. This panel is useful for a
quick audit of what the LLM can currently see, especially during startup when some
providers may still be initializing.

Under the hood it reads the same `GET /v1/tools` endpoint as the tool tester, plus
`GET /api/provider-status` for the readiness information.

```
GET /api/provider-status
```

Returns per-provider setup state and, for `mcp-remote` bridges, authentication state:

```json
{
  "ok": true,
  "providers": {
    "playwright": {
      "status": "ready",
      "setup_status": "ready",
      "auth_status": null,
      "error": null
    },
    "asana": {
      "status": "ready",
      "setup_status": "ready",
      "auth_status": "authorization_required",
      "error": null
    }
  }
}
```

`status` remains the backward-compatible setup value: `"pending"`, `"ready"`, or
`"failed"`. `setup_status` makes that meaning explicit. `auth_status` is `null` for
ordinary providers and one of `"unknown"`, `"authorization_required"`, or
`"authenticated"` for `mcp-remote` providers. `"authenticated"` means a live MCP
initialize handshake succeeded in the current proxy process; use a read-only identity
tool for end-to-end account verification. The endpoint returns
`{"ok": true, "providers": {}}` when no background states are registered.

### Tool tester

The **🧪 Test Tools** navbar button lists every registered tool, grouped by provider,
with a filter box. Selecting a tool generates an argument form straight from its JSON
input schema — enums become dropdowns, booleans checkboxes, numbers/strings typed
inputs, and objects/arrays a raw-JSON textarea — with required/optional badges,
descriptions, and defaults pre-filled. **▶ Invoke** runs the tool and pretty-prints the
result (with error styling on failure), so you can exercise a provider end-to-end
without connecting an LLM client.

The registry is populated at server startup, so after creating or editing a provider,
restart and reopen the dialog (an empty list shows a one-click restart hint).

Under the hood the tester uses the **OpenAI-compatible tools endpoints** on the UI port,
which any OpenAI-style caller (e.g. OpenWebUI tool servers) can also use directly:

- `GET /v1/tools` — every registered tool in OpenAI function-calling schema format
- `POST /v1/tools/{tool_name}/invoke` — call a tool with `{"arguments": {...}}`;
  returns `{"type": "tool_result", "content": [...], "is_error": bool}`

### Setup Commands

Each provider has a **Setup Commands** list (editable in the editor panel, saved to YAML).
These shell commands run automatically every time the MCP server starts — perfect for
installing browser binaries, downloading data, or any one-time setup that must survive a
Docker restart.

Example — for a Playwright package provider:
```
npx playwright install chrome
```

Commands run in order in the background (see [Non-blocking startup](#non-blocking-startup)) —
the server accepts connections immediately and the provider's tools return a retry directive
until its setup finishes. The subprocess package itself is launched lazily on the first tool
call, so the browser binary is always ready when needed.

> **After editing and saving** a provider's command or setup steps, click **Restart MCP Server**
> (the yellow bar that appears after saving) to apply the changes.
>
> This does **not** apply to secrets. A value saved under **🔑 Secrets** is picked up on the
> next tool call, so a rotated credential needs no restart. What still needs one is anything
> read at import time: the server name, ports, `MCPPROXY_FILES_DIR` / `REPOS_DIR` /
> `REST_AUTH_DIR`, and the tuning knobs listed under
> [Non-blocking startup](#non-blocking-startup).

## REST / OAuth providers

A **REST provider** wraps an HTTP/REST API directly — no Python and no separate MCP
server needed. A provider YAML with a `rest:` block declares a base URL, an `auth:`
block, and a set of endpoints; each endpoint becomes an MCP tool. mcpproxy builds the
HTTP request (path/query/body), attaches authentication, and returns the JSON response.

Create one through the **+ New Provider → REST / OAuth API** wizard. You can **import an
OpenAPI spec** (URL or file — OpenAPI 3.x or Swagger 2.0) to generate the endpoints and tools automatically, or
enter endpoints by hand. OpenAPI specs are expanded into concrete endpoints when the
provider is created, so startup stays fast and offline.

After creation, the editor lets you **edit everything inline** — the base URL, the auth
block, default headers (sent on every request), and the endpoint list (method, path, and
which params go in the path / query / body). Adding or removing an endpoint keeps its
paired tool in sync (endpoints map 1:1 to tools by name), and **⟳ Sync params to tool
schema** regenerates a tool's input schema from its endpoint's params.

Large responses are **truncated** to a bounded preview (with a `truncated` flag) so a
single call can't flood the model's context — tune or disable via `MCPPROXY_REST_MAX_BYTES`.

### Authentication

The `auth.type` field selects how requests are authenticated. Secrets are normally referenced
by **environment-variable name** (the `*_env` fields) and filled in via the Secrets UI / `.env`.
Bearer tokens may instead be read from a protected file with `token_file`. Secret values are
never written directly into provider YAML.

| `auth.type` | Fields | Behaviour |
|---|---|---|
| `none` | — | No authentication. |
| `bearer` | Exactly one of `token_env` or `token_file` | Adds the standard bearer `Authorization` header. `token_file` is read at request time and surrounding whitespace is removed. |
| `api_key` | `value_env`, plus either `header` (default `X-Api-Key`) or `in: query` + `name` | Sends the secret in a custom header, or as a query parameter when `in: query`. |
| `client_credentials` | `token_url`, `client_id_env`, `client_secret_env`, `scopes` | OAuth2 client-credentials. Token is fetched, cached, and auto-refreshed on expiry/401. |
| `authorization_code` | `authorize_url`, `token_url`, `client_id_env`, `client_secret_env` (optional for PKCE), `scopes` | Interactive OAuth2 + PKCE. Click **🔐 Authorize** in the editor to complete the browser flow; tokens are cached and refreshed automatically. |

For `authorization_code`, register the redirect URI **`<MCPPROXY_OAUTH_REDIRECT_BASE>/oauth/callback`**
(default `http://localhost:8889/oauth/callback`) with your OAuth provider. Tokens are cached
under `MCPPROXY_REST_AUTH_DIR` (default `/app/.rest-auth`, gitignored).

To use a different redirect for one provider only (for example one that cannot register a
localhost URL), set `redirect_uri` (a full URL) or `redirect_uri_env` (a variable holding one)
in its `auth` block. A redirect that this UI does not serve is completed by pasting the
address the browser lands on into **paste callback URL**; see
[Per-provider redirect](#managed-sign-in-for-code-providers-auth-block).

#### When a credential is rejected

The two OAuth types self-heal: an expiry check runs before every request, and a `401` triggers
one forced token refresh and a retry. `bearer` and `api_key` cannot, because a static key has
nothing to refresh. So that a rejected credential is not merely an opaque upstream string, a
`401` or `403` returns a directive naming what to fix:

```json
{
  "ok": false,
  "tool": "list_issues",
  "status": 401,
  "error": "HTTP 401: {\"detail\":\"token expired\"}",
  "auth_error": "rejected",
  "credential": "environment variable GITHUB_TOKEN",
  "retryable": false,
  "message": "Provider 'github' rejected the credential for 'list_issues' (HTTP 401). It is set, so it has most likely expired, been revoked, or been rotated elsewhere. Ask the user to update environment variable GITHUB_TOKEN in the mcpproxy Secrets UI; the new value takes effect on the next call, with no restart needed. Do not retry this tool until they confirm they have updated it."
}
```

| `auth_error` | When | What it tells the model |
|---|---|---|
| `rejected` | `401` on `bearer` / `api_key` | The key is set but was not accepted, so it has expired, been revoked, or been rotated. Names the variable or token file to update. |
| `forbidden` | `403` on `bearer` / `api_key` | The key works but the operation is not permitted, so this is a missing scope rather than expiry. Retrying will not help. |
| `reauthorization_required` | `401`/`403` on an OAuth type | A token refresh was already attempted and also rejected, so the stored grant is revoked or re-scoped. Re-authorize the provider. |

`credential` names the **source** (`environment variable NAME`, or `token file PATH`), never a
value. `status` remains the HTTP integer, and `error` keeps the truncated upstream body, so
anything already reading those is unaffected. A `403` deliberately does **not** trigger a token
refresh: an ordinary permission denial would otherwise cause a pointless token round-trip.

Both bearer credential sources are editable in the UI — the provider editor and the **New
Provider** wizard each offer a *Token env var* and a *…or token file* field, and exactly one
must be set.

Filling in the credentials: the **🔑 Secrets** dialog lists a REST provider's auth secrets
alongside its per-tool ones, so `token_env` / `value_env` / `client_id_env` /
`client_secret_env` can be written to `.env` from the browser. When a provider uses
`token_file`, the same dialog shows the declared path with a ✓/✗ indicator and writes the
value there directly (mode `0600`) — the path always comes from the provider YAML, never
from the browser, and must resolve inside a mounted root (`tools` / `files` / `repos`) or
`MCPPROXY_REST_AUTH_DIR`.

**⟳ Refresh auth** (next to 🔑 Secrets, and in the Secrets dialog) forces the credential to be
re-resolved on demand:

| Auth | What the button does |
|---|---|
| `client_credentials`, `authorization_code` | Fetches a fresh token immediately. If re-consent is needed, it returns the authorize URL and opens it rather than failing. |
| `bearer`, `api_key` | Nothing to refresh — but the env var or token file is re-read, so you get a straight answer about whether the credential is actually readable. |
| top-level `oauth:` block | Exchanges the stored `refresh_token` for a new access token and rewrites `token_file` in place. |

### Example

```yaml
rest:
  base_url: https://api.example.com/v1
  headers:
    Accept: application/json
  auth:
    type: client_credentials
    token_url: https://auth.example.com/oauth/token
    client_id_env: EXAMPLE_CLIENT_ID
    client_secret_env: EXAMPLE_CLIENT_SECRET
    scopes: [read, write]
  endpoints:
    - name: get_user
      method: GET
      path: /users/{user_id}
      path_params: [user_id]
      query_params: [include]
      body_params: []
    - name: create_item
      method: POST
      path: /items
      path_params: []
      query_params: []
      body_params: [title, body]

requirements: [httpx]

tools:
  - name: get_user
    description: Fetch a user by id.
    input_schema:
      type: object
      properties:
        user_id: {type: string}
        include: {type: string}
      required: [user_id]
  - name: create_item
    description: Create an item.
    input_schema:
      type: object
      properties:
        title: {type: string}
        body:  {type: string}
      required: [title]
```

Each tool's `name` maps 1:1 to an endpoint's `name`. REST providers depend on `httpx`
(installed by default).

At startup, OAuth-backed REST providers are **warmed**: `client_credentials` tokens are
fetched and cached, and `authorization_code` providers that have no usable token surface
their **🔐 Authorize** link in the banner immediately, rather than only after the first
failed tool call. (Disable with `MCPPROXY_WARM_REMOTE=0`.) Set `warm_on_start: false` in a
provider's `auth` block to keep the silent refresh of an existing token but never start a
sign-in at boot.

Config knobs: `MCPPROXY_REST_AUTH_DIR`, `MCPPROXY_OAUTH_REDIRECT_BASE`,
`MCPPROXY_REST_TIMEOUT` (per-request HTTP timeout), `MCPPROXY_REST_MAX_BYTES` (max
response size before truncation; 0 disables), and `MCPPROXY_OAUTH_FLOW_TTL` (seconds an
in-flight authorization attempt stays valid; default 600).

### OAuth token-file bootstrap (`oauth:` block)

Some providers — typically **code providers** using Google client libraries — need a
user-consent OAuth token *file* (e.g. `gmail_token.json` minted from
`client_secret.json`) rather than header injection. Instead of running
`InstalledAppFlow` on a machine with a browser and copying the files in, declare the
need in the provider YAML and let mcpproxy run the flow:

```yaml
oauth:
  type: google            # the only supported type today
  client_secret_file: /app/tools/secrets/client_secret.json
  token_file: /app/tools/secrets/gmail_token.json
  scopes:
    - https://www.googleapis.com/auth/gmail.settings.basic
    - https://www.googleapis.com/auth/gmail.labels
  # optional: prompt (default "consent"), login_hint
```

How it works:

1. Create a Google OAuth client (Desktop **installed** type is easiest) in the Google
   Cloud Console, download `client_secret.json`, and upload it via the **📁 Files**
   manager (e.g. into `tools/secrets/`).
2. At startup (and via the **🔐 Authorize** button in the provider editor), mcpproxy
   checks `token_file`. If no usable token exists, the consent URL — built with PKCE,
   `access_type=offline`, and `prompt=consent` — appears in the yellow pending-auth
   banner.
3. Click it, approve in Google, and the browser is redirected to mcpproxy's
   `/oauth/callback`, which exchanges the code and writes `token_file` in exactly the
   format `google.oauth2.credentials.Credentials.from_authorized_user_file()` accepts.
4. Your provider code reads the token file as usual; the Google client libraries refresh
   the access token automatically from the stored `refresh_token` at call time. If the
   token is ever revoked, the 🔐 badge and banner reappear — re-authorizing is one click.

Redirect URI: Desktop ("installed") Google clients accept `http://localhost:8889/oauth/callback`
without registration (browse the UI via localhost when authorizing). "Web" clients must
have the exact URI registered — set `MCPPROXY_OAUTH_REDIRECT_BASE` if the UI is served
from a different origin. Note `prompt=consent` is the default because Google only issues
a refresh_token on a full consent screen, not on silent re-approval.

### Managed sign-in for code providers (`auth:` block)

A **code provider** can let mcpproxy handle its sign-in instead of carrying its own OAuth
code. Declare a top-level `auth:` block. It uses the same schema as a REST provider's
`rest.auth`, plus a built-in `device_code` type. mcpproxy then resolves the credential
before every call and passes it to the handler as the hidden argument you name in
`inject_as`. Providers without the block, or with an `auth:` block lacking `type` or
`inject_as`, behave exactly as before.

| `auth.type` | What the handler receives |
|---|---|
| `bearer` | The token from `token_env` or `token_file` |
| `api_key` | The value of `value_env` |
| `client_credentials` | An access token, fetched and refreshed automatically |
| `authorization_code` | An access token from the browser sign-in (PKCE), refreshed automatically with refresh-token rotation |
| `device_code` | Access tokens from a device-code sign-in, one or more resources (see below) |

```yaml
documentation: Files in an example service (managed authorization_code sign-in).
auth:
  type: authorization_code
  inject_as: access_token            # required: the handler argument that receives the token
  authorize_url: https://account.example.com/oauth2/authorize
  token_url: https://api.example.com/oauth2/token
  client_id_env: EXAMPLE_CLIENT_ID
  client_secret_env: EXAMPLE_CLIENT_SECRET
  scopes: []
  redirect_uri: https://app.example.com/   # optional: overrides MCPPROXY_OAUTH_REDIRECT_BASE for this provider
  # redirect_uri_env: EXAMPLE_REDIRECT_URI # optional: the same, read from an environment variable
  # retry_on_401: true                     # default: refresh once and retry once after a 401
  # warm_on_start: false                   # default for code providers: sign in on first use
requirements:
  - httpx
code: |
  import httpx

  async def whoami(context, access_token):
      async with httpx.AsyncClient(timeout=30) as client:
          resp = await client.get("https://api.example.com/2.0/users/me",
                                  headers={"Authorization": "Bearer " + access_token})
      if resp.status_code >= 400:
          return {"ok": False, "status": resp.status_code, "error": resp.text[:300]}
      return {"ok": True, "user": resp.json()}

  async def create_folder(context, access_token, name: str, parent_id: str = "0"):
      # A write tool that makes more than one upstream call checks its token first,
      # so a 401 cannot arrive after part of the change was written.
      await context["mcpproxy_auth"].get_token()
      return {"ok": True, "created": name, "parent": parent_id}
tools:
  - name: whoami
    function: whoami
    description: The signed-in user.
    input_schema:
      type: object
      properties: {}
  - name: create_folder
    function: create_folder
    description: WRITE. Create a folder.
    retry_on_401: false                # opt this tool out of the automatic retry
    input_schema:
      type: object
      properties:
        name: {type: string}
        parent_id: {type: string}
      required: [name]
```

**When sign-in is needed**, the tool call returns a result instead of raising, and the link is
published to the UI's pending-authorization banner:

```json
{"ok": false, "status": "authorization_required", "tool": "whoami",
 "authorize_url": "https://account.example.com/oauth2/authorize?...",
 "redirect_uri": "https://app.example.com/", "manual_callback_required": true,
 "message": "Sign-in required for 'files'. Open authorize_url and approve ..."}
```

The editor's **🔐 Authorize** button (`POST /api/rest-authorize`) works for these providers
as it does for REST providers, and so does **⟳ Refresh auth**. Tokens are cached in
`MCPPROXY_REST_AUTH_DIR/<provider>.json`, the same file and format a REST provider uses.

**Refresh contract.** If a handler returns a dict with an integer `status` (or `status_code`)
of `401` and `ok` not true, or raises an exception carrying 401 (such as
`httpx.HTTPStatusError`), mcpproxy forces one token refresh and calls the handler exactly
once more. This applies to `client_credentials`, `authorization_code` and `device_code`;
static credentials are never retried. `auth.retry_on_401: false` turns the retry off for a
whole provider, and `retry_on_401: false` on a tool turns it off for that tool. A retry is
safe only when a 401 means nothing happened. A write tool that makes several upstream
calls should either check its credential first (one cheap authenticated read, or
`await context["mcpproxy_auth"].get_token()`) or opt out, so a 401 partway through a change
is never followed by a repeat of the part already written.

**The `context["mcpproxy_auth"]` hook** lets a handler drive auth itself. It offers
`await get_token(resource=None, force_refresh=False)`, `await status()`,
`await login(resource=None)`, `await logout()`, and, for `authorization_code`,
`await complete_authorization(callback_url)`, which finishes a sign-in from the address the
browser landed on (for chat clients that cannot reach the UI's paste dialog; the state must
belong to this provider and the code is never echoed). If `get_token` needs a sign-in, the
call still ends with the structured `authorization_required` result above.

**Sign-in tools.** Every tool of the provider receives the credential, so while signed out a
tool returns `authorization_required` without running. A tool that manages the sign-in itself
(status, login, finish-login, logout) sets `auth_inject: false`: it receives no credential,
runs while signed out, and still gets `context["mcpproxy_auth"]`.

```yaml
documentation: Sign-in tools for a managed authorization_code provider.
auth:
  type: authorization_code
  inject_as: access_token
  authorize_url: https://account.example.com/oauth2/authorize
  token_url: https://api.example.com/oauth2/token
  client_id_env: EXAMPLE_CLIENT_ID
  redirect_uri: https://app.example.com/
code: |
  async def auth_status(context, reauthorize: bool = False):
      auth = context["mcpproxy_auth"]
      return await (auth.login() if reauthorize else auth.status())

  async def complete_login(context, redirect_url: str):
      return await context["mcpproxy_auth"].complete_authorization(redirect_url)
tools:
  - name: auth_status
    function: auth_status
    description: Sign-in status; reauthorize=true starts a new sign-in.
    auth_inject: false
    input_schema:
      type: object
      properties:
        reauthorize: {type: boolean}
  - name: complete_login
    function: complete_login
    description: Finish the sign-in from the address the browser landed on.
    auth_inject: false
    input_schema:
      type: object
      properties:
        redirect_url: {type: string}
      required: [redirect_url]
```

**Name clashes are rejected.** An `inject_as` name may not equal any tool parameter or any
`secrets.env` / `secrets.headers` argument. The editor's validator reports it, and a
hand-edited file with a clash fails that provider's setup with a clear error. A credential
can never silently overwrite an argument, or be overwritten by one.

**Per-provider redirect.** `redirect_uri` (or `redirect_uri_env`) is also accepted in a REST
provider's `rest.auth`. The value is stored with the in-flight flow, so the token exchange
uses exactly the URI the authorize request used. Use it when the provider cannot register a
localhost redirect. A redirect that mcpproxy does not serve (any host other than this UI)
**can only be completed through the manual-callback paste path**. After approving, the browser
lands on the provider's page with `code=` and `state=` in the address. Copy that full address
into **paste callback URL** in the banner or editor promptly, because such codes often expire
within a minute. The paste is matched to its flow by `state`. A paste naming a different
provider than the flow belongs to is refused, and the code is never echoed or logged.

**Startup.** `warm_on_start: false` is the default for code providers. A restart refreshes an
existing token silently but never starts a sign-in, so the banner is not filled with links for
providers nobody is using; the sign-in starts on first use or from the editor. Set
`warm_on_start: true` to surface the link at boot. REST providers keep their existing
default of `true`, and accept `warm_on_start: false` too.

#### Device-code sign-in (`type: device_code`)

The OAuth 2.0 device authorization grant suits identity providers that issue public client
ids and when no redirect can reach mcpproxy. The user opens a page and types a short code.
One sign-in can serve several **resources** (APIs): mcpproxy redeems the shared refresh token
once per resource scope set, caches one access token per resource, and always persists the
newest refresh token.

```yaml
documentation: Mail and notes (managed device-code sign-in, encrypted per caller).
auth:
  type: device_code
  inject_as:                          # resource -> handler argument (or one name for default_resource)
    api: api_token
    notes: notes_token
  device_authorization_url: https://login.example.com/{tenant}/oauth2/v2.0/devicecode
  token_url: https://login.example.com/{tenant}/oauth2/v2.0/token
  tenant: organizations               # fills {tenant}; or tenant_env: EXAMPLE_TENANT
  client_id: 00000000-0000-0000-0000-000000000001   # a public client id
  # client_id_env: EXAMPLE_CLIENT_ID  # tried first when set
  fallback_client_ids:                # tried in order when a client cannot start a sign-in
    - 00000000-0000-0000-0000-000000000002
  default_resource: api
  resources:
    api:
      scopes: https://api.example.com/.default offline_access      # requested when redeeming
      login_scopes: User.Read Mail.ReadWrite offline_access        # requested at sign-in (default: scopes)
    notes:
      scopes: https://notes.example.com/Notes.ReadWrite offline_access
  extra_token_params: {}              # optional extra form fields for token requests
  consent_errors: [AADSTS65001]       # optional: error / error_description text meaning "needs consent"
  consent_error_codes: [65001, 65004, 65005]   # optional: numeric error_codes meaning the same
  encrypt_with_secret: caller_key     # optional: encrypt the cache with this secrets argument
code: |
  async def me(context, caller_key, api_token=None):
      return {"ok": True, "signed_in": bool(api_token)}

  async def list_notebooks(context, caller_key, notes_token=None):
      return {"ok": True, "signed_in": bool(notes_token)}
tools:
  - name: me
    function: me
    description: The signed-in user.
    auth_resources: [api]             # optional: inject only these resources' tokens
    input_schema:
      type: object
      properties: {}
    secrets:
      env:
        caller_key: EXAMPLE_CALLER_KEY
      headers:
        caller_key: X-Example-Key
  - name: list_notebooks
    function: list_notebooks
    description: List notebooks.
    auth_resources: [notes]
    input_schema:
      type: object
      properties: {}
    secrets:
      env:
        caller_key: EXAMPLE_CALLER_KEY
      headers:
        caller_key: X-Example-Key
```

How it behaves:

- **First use** (or **Sign in** in the editor's *Managed sign-in* box) requests a device code,
  trying `client_id_env`, `client_id`, then each `fallback_client_ids` entry. It returns
  `{ok: false, status: "authorization_required", verification_uri, user_code, expires_in,
  resource, retry_after_seconds, message}`, and shows the page and code in the UI banner.
  Calling again while a sign-in is pending returns the same code.
- **A background poller** waits out `authorization_pending`, adds 5 seconds per
  `slow_down`, and stops on `expired_token` or `access_denied`/`authorization_declined`.
  Once the user approves, it saves the token, so the next call simply works.
- **Silent refresh with rotation.** Expired access tokens are refreshed from the cached
  refresh token, and a rotated refresh token replaces the old one at once. An `invalid_grant`
  starts a fresh sign-in.
- **Alternative sign-in scopes.** To offer a narrower sign-in (for example when a tenant has
  not granted consent for the full set), declare an extra resource whose `login_scopes` are
  the narrower set and whose `scopes` match the main resource, and sign in with it
  (`login(resource="api_reduced")`, or `resource` in `/api/device-auth/login`). It creates the
  shared sign-in, and the real resources are redeemed from it as usual.
- **Separate consent per resource.** If redeeming the shared refresh token for a resource fails
  with a consent error (`consent_required`, `interaction_required`, or anything listed in
  `consent_errors` / `consent_error_codes`), mcpproxy starts a sign-in for that resource alone
  and keeps its refresh token in its own slot. The shared sign-in is untouched.
- **Cache.** `MCPPROXY_REST_AUTH_DIR/<provider>.device.json` (or `cache_file:`), written
  atomically with mode `0600`.
- **Encryption at rest** (`encrypt_with_secret`, optional) names a hidden argument that
  every tool declares under `secrets.env` and/or `secrets.headers`. Its value (a per-caller
  header, or the environment fallback) is the key. The cache is AES-256-GCM encrypted under a
  key derived with HKDF-SHA256 from that value and a random per-file salt, with a fresh nonce
  on every write. A verifier makes a wrong key fail cleanly with
  `status: "key_mismatch"` rather than a decryption error, and a missing key gives
  `status: "no_credential"`. A different key cannot replace an existing sign-in; sign out
  first. This needs the `cryptography` package (in `requirements.txt`), imported only when a
  provider encrypts.
- **UI endpoints:** `POST /api/device-auth/login {name, resource?, key?}`,
  `POST /api/device-auth/status {name, key?}` (also `GET ?name=`), and
  `POST /api/device-auth/logout {name}`. **Sign out works without the key, or with a wrong
  one**: it deletes the cache and cancels pending sign-ins. `GET /api/pending-auth` adds
  `device_pending` with each provider's `verification_uri` and `user_code`.

**The caller key and the UI.** `key` in those request bodies is used for that one request
only: it is never stored, logged, or included in a reply. When a sign-in started with a key
completes in the background, the poller holds only the derived encryption material for that
cache file, never the key, and drops it when the flow ends. Without a `key`, the environment
fallback of the `encrypt_with_secret` mapping is used. Because these endpoints accept a
secret, **keep the mcpproxy UI on loopback (or behind authentication)**; never expose it on an
untrusted network.

#### Migrating a hand-rolled provider

A code provider that imports `rest_provider.AuthCodeTokenStore` itself, or carries its own
device-code, refresh and cache code, can usually drop all of it:

1. Move the endpoint URLs, client id variables and scopes into a top-level `auth:` block, and
   add `inject_as` naming a new handler argument. Add that argument to each handler. Make
   sure the name is not already a tool parameter or secrets argument.
2. Replace the provider's own token helper with the injected argument. Replace its "please
   sign in" result with nothing: mcpproxy returns `authorization_required` itself.
3. For a redirect the provider cannot point at localhost, set `redirect_uri` instead of
   rewriting in-flight flows. For several APIs behind one sign-in, list them under
   `resources` and map them in `inject_as`.
4. Keep any `auth_status` / `login` / `logout` tools as thin wrappers over
   `context["mcpproxy_auth"]`, or drop them in favour of the editor's buttons.
5. An `authorization_code` provider keeps its cached sign-in, because the cache file
   (`<provider>.json`) and format are the same. A device-code provider uses a new cache file
   (`<provider>.device.json`), so its users sign in once more after migrating.

## Secrets

Each tool provider YAML declares its required environment variables under `secrets.env`:

```yaml
tools:
  - name: my_tool
    ...
    secrets:
      env:
        api_key: MY_SERVICE_API_KEY   # handler arg → env var name
```

The server injects the value of `MY_SERVICE_API_KEY` from the environment at call time.
The LLM never sees the value — it is not in the tool schema.

### Caller-provided secrets (`secrets.headers`)

A tool may additionally name an HTTP request header as a source for the same hidden
argument. This lets each MCP client supply its own credential over the MCP HTTP transport,
while clients that do not send the header keep using the configured environment value:

```yaml
tools:
  - name: my_tool
    function: my_tool
    description: Example tool using caller-specific credentials.
    input_schema:
      type: object
      properties:
        resource_id:
          type: string
      required: [resource_id]
    secrets:
      env:
        api_key: MY_SERVICE_API_KEY
      headers:
        api_key: X-MCPProxy-Service-Key
```

An MCP client can then optionally send, on its MCP HTTP requests:

```
X-MCPProxy-Service-Key: <caller credential>
```

This lets one MCP client send its own credential in the header while other clients
keep using the same mcpproxy endpoint with the server's environment credential, without
ever possessing the caller's credential.

For each hidden argument, resolution works as follows:

1. **Header first.** If the header is present with a non-empty value, that value is
   injected. Header names are matched case-insensitively (`x-mcpproxy-service-key` works),
   and a missing, empty, or whitespace-only header counts as absent.
2. **Environment fallback.** Otherwise `MY_SERVICE_API_KEY` is used, exactly as for an
   `env`-only tool. Either mapping may also be used on its own; an `env`-only tool behaves
   precisely as it always has.
3. **Neither available.** The call fails with a missing-secret error that names the
   configured header and variable, never their values.

**One-time fallback after an explicit 401/403.** When the caller credential was used *and*
the environment fallback is set, mcpproxy retries the call exactly once with the
environment credential, but only if the first attempt was explicitly rejected with HTTP 401
or 403. Explicit means a handler result carrying a numeric `status`/`status_code` of 401 or
403 that is not marked `ok: true` (the shape REST providers return, e.g.
`{"ok": false, "status": 401, ...}`), or an exception carrying such a status (for example
`httpx.HTTPStatusError`). A request rejected at authentication never reached authorization,
so repeating it is safe even for tools that modify data. If the fallback is also rejected,
that final result is returned; there is never a third attempt. When several arguments came
from headers, the retry swaps all of them to their fallbacks at once (and is skipped unless
every one of them has a fallback); retries are never combinatorial.

**Nothing else is retried:** not other 4xx responses (400, 404, 429, ...), not 5xx, not
network failures or timeouts, not validation errors or other exceptions, and not a plain
`{"ok": false}` result. Error text such as "unauthorized" is not interpreted. A handler that
catches its own HTTP errors and returns only `{"ok": false, "error": "..."}` therefore gets
header precedence and environment fallback, but no 401/403 retry; to opt in, include the
numeric `status` in that error result.

**Security implications.**

- The secret argument stays out of the MCP tool schema and description, so neither the
  value nor the parameter is ever LLM-visible. Headers are read per request from the
  FastMCP request context, so concurrent clients never see each other's credentials.
- Errors and logs name only header and variable names. Handler error messages and logged
  tracebacks returned through the tool wrapper have any injected secret value replaced by
  `[REDACTED]`, and incoming request headers are never logged.
- **Credentials in transport headers are only as private as the transport.** Protect the
  MCP endpoint with TLS (for example behind a TLS-terminating reverse proxy) whenever
  traffic leaves a trusted local host or network.
- Anyone who can reach the endpoint *without* the header is served with the environment
  credential, exactly as before. The header lets a client use a different identity; it does
  not restrict access to the endpoint.
- The REST tool-tester endpoint (`POST /v1/tools/{name}/invoke`) is not an MCP request and
  always uses the environment fallback.

In the provider editor, each secret row has an optional third field for the header name;
editing and re-saving a provider preserves both mappings.

### Rotating a secret

`.env` is the source of truth, and the proxy re-reads it whenever the file changes. A key
rotated through the Secrets UI (or edited on disk) therefore takes effect on the **next tool
call**, with no restart. The re-read costs one `stat()` per call and only re-parses when the
file has actually changed.

Three consequences worth knowing:

<longcat_arg_value>- Values are pushed into the proxy's own environment for its own use. A spawned server no
  longer inherits it wholesale: a name in `.env` reaches a package provider only when it is
  declared under `package.env_keys` (that was already true), and the same is now true of a
  secret added through this panel after startup, which arrives on the next spawn because the
  file is re-read and wins over the process environment.
- A key **deleted** from `.env` is removed from the process environment too, so the file stays
  authoritative. A value that something else has since overwritten is left alone.
- An already-running provider subprocess keeps the environment it was spawned with; it picks up
  the new value when it is next spawned. For an `mcp-remote` bridge, **🔐 Re-authorize** forces
  that respawn without restarting the proxy.

Only variable *names* are ever reported back: `GET /api/env` masks values to `***`, and both
`POST /api/env` and `POST /api/env/reload` return names alone.

**Ways to set secret values:**

1. **Web UI Secrets manager** — open `http://localhost:8889`, select a provider, click **🔑 Secrets**.
   Values are written to `.env` automatically.
2. **Wizard** — the final step of the **+ New Provider** wizard lists all required secrets and saves them to `.env`.
3. **Manually** — copy `.env.example` to `.env` and add your values:

```bash
cp .env.example .env
# Add entries like: MY_SERVICE_API_KEY=your-value-here
```

4. **run_local.sh** — prompts for all missing values and writes `.env`.

The `.env` file is consumed by Docker Compose via `env_file`. Credentials are never part of the MCP tool schema, so they are not exposed as LLM-visible tool arguments. Do not commit `.env`.

## Run locally

```bash
./run_local.sh
```

The script will:
1. Generate `.env.example` from the YAML tool files if it doesn't exist.
2. Prompt for any missing or placeholder values and write `.env`.
3. Override `MCP_TOOL_CONFIG_DIR` to the correct local path.
4. Create `.venv`, install dependencies, and start the server.

The Web UI and OpenAI-compatible tools endpoint are available at `http://localhost:8889`; the MCP endpoint is at `http://localhost:8888/mcp`.

## Run with Docker

### Pull and run the pre-built image from GHCR

Every push to `main` publishes a fresh image to the GitHub Container Registry.
You don't need to clone the repo or build anything.

```bash
docker pull ghcr.io/billjr99/mcpproxy:latest
```

**Minimum run command** — bind-mount your `tools/` directory and pass secrets via an env file.
`handlers/` is baked into the image; no mount needed.

```bash
docker run -d --rm \
  -p 8888:8888 -p 8889:8889 -p 127.0.0.1:8887:8887 -p 127.0.0.1:8766:8766 \
  --env-file .env \
  -e MCP_REMOTE_CONFIG_DIR=/app/.mcp-auth \
  -e MCPPROXY_CALLBACK_FORWARD_PORTS=8887 \
  -v "$(pwd)/tools":/app/tools \
  --name mcpproxy \
  ghcr.io/billjr99/mcpproxy:latest
```

**Run with persistent caches and artefacts** — add named volumes so cloned repos,
package caches, and provider output files survive container restarts:

```bash
docker run -d --rm \
  -p 8888:8888 -p 8889:8889 -p 127.0.0.1:8887:8887 -p 127.0.0.1:8766:8766 \
  --env-file .env \
  -e MCP_REMOTE_CONFIG_DIR=/app/.mcp-auth \
  -e MCPPROXY_CALLBACK_FORWARD_PORTS=8887 \
  -v "$(pwd)/tools":/app/tools \
  -v mcpproxy-files:/app/files \
  -v mcpproxy-repos:/app/repos \
  -v mcpproxy-cache:/root/.cache \
  -v mcpproxy-npm:/root/.npm \
  -v mcpproxy-uv-tools:/root/.local/share/uv \
  -v mcpproxy-mcp-auth:/app/.mcp-auth \
  -v mcpproxy-rest-auth:/app/.rest-auth \
  -e MCP_REMOTE_CONFIG_DIR=/app/.mcp-auth \
  --name mcpproxy \
  ghcr.io/billjr99/mcpproxy:latest
```

The `mcpproxy-mcp-auth` volume holds the OAuth token cache for `mcp-remote` bridge
providers (e.g. the official Asana MCP). Persist it and you authorize once, then the
token refreshes silently; drop it and you re-authorize on every fresh container. The
callback is published only on host loopback (`127.0.0.1:8887`) and forwarded inside
the container to `mcp-remote`'s loopback-only listener. Omit the callback mapping and
forwarder setting if you have no OAuth-bridge providers.

**Safe image upgrades:** pull `ghcr.io/billjr99/mcpproxy:latest`, recreate the
container with the same mounts, named volumes, environment settings, and port mappings,
then verify ports `8888`, `8889`, and loopback-only `8887`. Reusing
`mcpproxy-mcp-auth:/app/.mcp-auth` is what preserves OAuth authorization across the
replacement. Confirm the deployed source revision without reading environment values:

```bash
docker inspect mcpproxy \
  --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'
docker ps --filter name=mcpproxy \
  --format '{{.Names}} {{.State}} {{.Ports}}'
```

If a stopped old container is retained temporarily for rollback, disable its restart
policy or remove it after verification. Host watchdogs that start every stopped
container can otherwise restart the rollback copy and cause port conflicts.

Every volume above is optional — omit any subset and that path falls back to the
container's ephemeral writable layer. See **[Volumes & caching](#volumes--caching)**
below for what each one covers and the cold-start speedup it provides.

MCP endpoint: **`http://localhost:8888/mcp`**  
Web UI & OpenAI-compatible tools endpoint: **`http://localhost:8889`**

The `-d` flag runs the container as a daemon and returns you to the shell immediately.
Follow logs with `docker logs -f mcpproxy`; stop the container with `docker stop mcpproxy`.

> **Note:** `tools/` is never baked into the image and must be supplied at runtime via a volume mount.
> `handlers/` is part of the image — no mount required.

**Run from a persistent home directory** — store tools and secrets in `~/.config/mcpproxy` so
you can run the image from any working directory and the web UI can read and write `.env`.
This is the recommended day-to-day command — it combines the persistent home directory
with the named cache volumes:

```bash
# First time only — create the directory and an empty .env
mkdir -p ~/.config/mcpproxy/tools
touch ~/.config/mcpproxy/.env

docker run -d \
  -p 8888:8888 -p 8889:8889 -p 127.0.0.1:8887:8887 -p 127.0.0.1:8766:8766 \
  --env-file "$HOME/.config/mcpproxy/.env" \
  -e MCP_ENV_FILE=/app/.env \
  -e MCP_REMOTE_CONFIG_DIR=/app/.mcp-auth \
  -e MCPPROXY_CALLBACK_FORWARD_PORTS=8887 \
  -v "$HOME/.config/mcpproxy/tools:/app/tools" \
  -v "$HOME/.config/mcpproxy/.env:/app/.env" \
  -v mcpproxy-files:/app/files \
  -v mcpproxy-repos:/app/repos \
  -v mcpproxy-cache:/root/.cache \
  -v mcpproxy-npm:/root/.npm \
  -v mcpproxy-uv-tools:/root/.local/share/uv \
  -v mcpproxy-mcp-auth:/app/.mcp-auth \
  -v mcpproxy-rest-auth:/app/.rest-auth \
  --name mcpproxy \
  ghcr.io/billjr99/mcpproxy:latest
```

> **Migrating from `~/.mcpproxy`:** earlier versions of this README kept these files in
> `~/.mcpproxy`. The layout inside the directory is unchanged, so moving it is enough:
>
> ```bash
> docker stop mcpproxy && docker rm mcpproxy
> mkdir -p ~/.config
> mv ~/.mcpproxy ~/.config/mcpproxy
> # then re-run the docker run command above
> ```
>
> The named volumes (`mcpproxy-mcp-auth`, `mcpproxy-rest-auth`, caches, …) are not
> affected, so saved OAuth tokens and caches carry over.

The `mcpproxy-rest-auth` volume persists OAuth tokens for REST `authorization_code`
providers (see [REST / OAuth providers](#rest--oauth-providers)) so you authorize once
rather than on every fresh container. Omit it if you don't use REST OAuth providers.

#### `.env`: the two flags it needs, and why

The `.env` file is referenced **twice** above, and each reference does a different job —
both point at the **same local file** on your host:

| Flag | Local path → target | What it does |
| ---- | ------------------- | ------------ |
| `--env-file "$HOME/.config/mcpproxy/.env"` | host file, parsed by Docker | Reads the file and injects each `KEY=value` line as an **environment variable** in the container at startup. |
| `-v "$HOME/.config/mcpproxy/.env:/app/.env"` | host file → `/app/.env` | Bind-**mounts the file itself** into the container so the proxy can read it directly (via `MCP_ENV_FILE`, which the image defaults to `/app/.env`) and pass values to the MCP tool subprocesses it spawns. It also lets the web UI's **🔑 Secrets** panel read and write values live. |

Notes:
- In **both** flags, the path is your **local** `.env` on the host — `--env-file` takes the
  host path directly, and the **left** side of `-v host:container` is the host path while
  the **right** side (`/app/.env`) is where it appears inside the container.
- The file must already exist (hence the `touch` above). If it's missing, `--env-file`
  errors that the file isn't found, and the `-v` mount would create a *directory* named
  `.env` instead.
- Docker does **not** expand `~` inside double quotes, so use `$HOME` instead.
- `-e MCP_ENV_FILE=/app/.env` is shown for clarity, but it's optional — the image already
  defaults `MCP_ENV_FILE` to `/app/.env`. You only *need* it if you mount the file somewhere
  else.

> **Can't (or don't want to) bind-mount the `.env` file directly?** Some setups — rootless
> Docker, SELinux, or hosts where binding a single non-existent file silently creates a
> *directory* — make a file-level mount awkward. In that case bind-mount the **directory**
> instead and point `MCP_ENV_FILE` at the file inside it. Mount the directory somewhere
> outside `/app` (so it doesn't shadow the image's contents) and set `MCP_ENV_FILE`
> accordingly:
>
> ```bash
> docker run -d \
>   --restart unless-stopped \
>   -p 8888:8888 -p 8889:8889 -p 127.0.0.1:8887:8887 -p 127.0.0.1:8766:8766 \
>   --env-file "$HOME/.config/mcpproxy/.env" \
>   -e MCP_ENV_FILE=/run/secrets/mcpproxy.env \
>   -e MCP_REMOTE_CONFIG_DIR=/app/.mcp-auth \
>   -e MCPPROXY_CALLBACK_FORWARD_PORTS=8887 \
>   -v "$HOME/.config/mcpproxy/tools:/app/tools" \
>   -v "$HOME/.config/mcpproxy/.env:/run/secrets/mcpproxy.env:ro" \
>   -v mcpproxy-files:/app/files \
>   -v mcpproxy-repos:/app/repos \
>   -v mcpproxy-cache:/root/.cache \
>   -v mcpproxy-npm:/root/.npm \
>   -v mcpproxy-uv-tools:/root/.local/share/uv \
>   -v mcpproxy-mcp-auth:/app/.mcp-auth \
>   -v mcpproxy-rest-auth:/app/.rest-auth \
>   --name mcpproxy \
>   ghcr.io/billjr99/mcpproxy:latest
> ```
>
> To mount the whole directory rather than the single file, replace the
> `-v "$HOME/.config/mcpproxy/.env:/run/secrets/mcpproxy.env:ro"` line with
> `-v "$HOME/.config/mcpproxy:/run/secrets:ro"` (the `.env` then appears at
> `/run/secrets/.env`, so set `-e MCP_ENV_FILE=/run/secrets/.env`). Note that a read-only
> (`:ro`) mount means the web UI's **🔑 Secrets** panel can't write changes back; drop `:ro`
> if you want live edits to persist.

The `mcpproxy-mcp-auth` volume holds the OAuth token cache for `mcp-remote` bridge
providers (e.g. the official Asana MCP); persist it and you authorize once. Keep the
callback mapping bound to host loopback. Omit any volume you don't need; each falls
back to the container's ephemeral writable layer.

Available tags:

| Tag | When updated |
|---|---|
| `latest` | Every push to `main` |
| `main` | Every push to `main` |
| `vX.Y.Z` | On a version tag |
| `sha-<short>` | Per-commit SHA |

### Local development (bind mounts)

`docker-compose.override.yml` is merged automatically when you run `docker compose`
without a `-f` flag:

```bash
# First run: build and start
docker compose up --build

# Subsequent runs
docker compose up

# Run in the background
docker compose up -d

# Follow logs
docker compose logs -f

# Stop
docker compose down
```

Restart the container to pick up changes to tool YAML files:

```bash
docker compose restart mcp-host
```

Or use the **Restart MCP Server** button in the web UI (`POST /api/restart`). It reloads in
process, without exiting: new provider YAMLs are registered, edited ones are re-registered and
their subprocesses respawn on the next call, deleted ones are removed, and unchanged ones are left
alone. The response lists what was `added`, `changed` and `removed`, plus any per-provider `errors` (a provider that failed to load is retried on the next restart; concurrent restarts run one at a time), so containers that join this
one's network (a browser sidecar, for example) keep working. Settings read at start-up (ports,
the env file, the server name) still need a container restart. MCP clients see the new tool list
the next time they list tools.

### Production / CI (named volumes)

Populate the tools volume once before the first run:

```bash
docker run --rm \
  -v mcpproxy-tools:/dst \
  -v "$(pwd)/tools":/src:ro \
  alpine sh -c "cp -r /src/. /dst/"
```

Then start with only the base file:

```bash
docker compose -f docker-compose.yml up -d
```

### Environment variables and secrets

```bash
cp .env.example .env
# edit .env — set required values
```

Or use the web UI's Secrets manager at `http://localhost:8889`.

Docker Compose reads `.env` via `env_file:`. The file is never copied into the image. Do not commit `.env`.

### Custom ports

```bash
MCP_HOST_PORT=9000 UI_HOST_PORT=9001 docker compose up
```

### Volumes & caching

`docker-compose.yml` declares eight named volumes. Only the first is required —
the rest persist caches, artefacts, and OAuth tokens that would otherwise be
re-downloaded, re-built, or re-authorized on every fresh container.

| Container path | Volume | Holds | Without it (cold start) |
|---|---|---|---|
| `/app/tools` | `mcpproxy-tools` | Provider YAML configs | **Required** — the proxy has nothing to serve. |
| `/app/files` | `mcpproxy-files` | Provider output artefacts (Playwright screenshots, snapshots, …) surfaced via `mcpproxy__listfiles` / `mcpproxy__getfile`, and removable via `mcpproxy__deletefile` | Files vanish on container removal. |
| `/app/repos` | `mcpproxy-repos` | Cloned git workdirs + their build artefacts (`node_modules`, `dist`, …) for repository-mode providers | Re-clones and re-runs every `build_commands` on each start (seconds to several minutes per repo). |
| `/root/.cache` | `mcpproxy-cache` | XDG caches: pip wheels, uv wheels, Playwright browser binaries (`ms-playwright`) | pip/uvx re-download wheels; `npx playwright install chrome` re-fetches ~150 MB. |
| `/root/.npm` | `mcpproxy-npm` | npm/npx package cache | npx re-downloads packages from the npm registry on first call. |
| `/root/.local/share/uv` | `mcpproxy-uv-tools` | uvx per-tool venvs | uvx re-creates per-tool venvs from cached wheels. |
| `/app/.mcp-auth` | `mcpproxy-mcp-auth` | OAuth token cache (access + refresh tokens) for `mcp-remote` bridge providers, e.g. the official Asana MCP (`MCP_REMOTE_CONFIG_DIR`). Kept out of `/app/files` so tokens are neither readable by `mcpproxy__getfile` nor removable by `mcpproxy__deletefile`. | Re-authorize through the browser on every fresh container. Only relevant if you run an OAuth-bridge provider. |
| `/app/.rest-auth` | `mcpproxy-rest-auth` | OAuth token cache for REST `authorization_code` providers. | Re-authorize REST OAuth providers on every fresh container. |

`docker-compose.yml` sets `restart: unless-stopped`. **Restart MCP Server** in the UI works by
sending `SIGTERM` to the proxy's own process, so without a restart policy the container would
stop and never return. Set it to `no` if you would rather a stopped container stay stopped.

The image pins `PIP_CACHE_DIR=/root/.cache/pip` and `UV_CACHE_DIR=/root/.cache/uv`
so the pip and uv wheel caches always land inside the persisted `mcpproxy-cache`
volume, even if `HOME`/XDG defaults change.

In dev (`docker-compose.override.yml`), `mcpproxy-tools`, `mcpproxy-files`,
`mcpproxy-repos`, and `mcpproxy-mcp-auth` are replaced with bind mounts (`./tools`,
`./files`, `./repos`, `./.mcp-auth`) so you can inspect or edit them from the host
(`./.mcp-auth` is gitignored — it holds live tokens). The three cache volumes remain
named volumes even in dev — they're opaque package-manager state, not files you read.

For ephemeral / CI runs, drop any subset of volumes — the proxy still works,
just slower on the first tool call after each cold start.

---

## Connecting AI clients to this MCP server

The MCP endpoint is `http://localhost:8888/mcp` (or replace `localhost` with your
Docker host IP / domain for remote access).

### Claude Code (Anthropic CLI)

Add the server as a named MCP entry using the HTTP transport:

```bash
claude mcp add --transport http mcpproxy http://localhost:8888/mcp
```

Or add it project-locally (stored in `.mcp.json` in the project root):

```bash
claude mcp add --transport http --scope project mcpproxy http://localhost:8888/mcp
```

Verify it is registered:

```bash
claude mcp list
```

Claude Code will now list and call your tools automatically during any chat session.

### Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json`
(macOS) or `%APPDATA%\Claude\claude_desktop_config.json` (Windows):

```json
{
  "mcpServers": {
    "mcpproxy": {
      "url": "http://localhost:8888/mcp",
      "transport": "http"
    }
  }
}
```

Restart Claude Desktop — your tools appear in the tools panel.

### Cursor

Open **Cursor Settings → Features → MCP** and add a server entry:

```json
{
  "mcpServers": {
    "mcpproxy": {
      "url": "http://localhost:8888/mcp",
      "transport": "http"
    }
  }
}
```

### Cline (VS Code extension)

In VS Code, open the Cline sidebar → **MCP Servers** tab → **Add MCP Server**:

- **Transport**: `HTTP / SSE`
- **URL**: `http://localhost:8888/mcp`
- **Name**: `mcpproxy`

### Continue (VS Code / JetBrains extension)

Add to `.continue/config.json`:

```json
{
  "mcpServers": [
    {
      "name": "mcpproxy",
      "transport": {
        "type": "http",
        "url": "http://localhost:8888/mcp"
      }
    }
  ]
}
```

### OpenCode

Add to your `opencode.json` (or `~/.config/opencode/config.json`):

```json
{
  "mcp": {
    "servers": {
      "mcpproxy": {
        "url": "http://localhost:8888/mcp",
        "type": "remote"
      }
    }
  }
}
```

### Windsurf

Open **Windsurf Settings → Cascade → MCP** and add:

```json
{
  "mcpServers": {
    "mcpproxy": {
      "serverUrl": "http://localhost:8888/mcp"
    }
  }
}
```

### Zed

In `~/.config/zed/settings.json`:

```json
{
  "context_servers": {
    "mcpproxy": {
      "command": {
        "path": "npx",
        "args": ["-y", "@modelcontextprotocol/server-fetch"],
        "env": {}
      }
    }
  }
}
```

> **Note:** Zed currently supports stdio-based MCP servers natively. For HTTP-transport
> servers, use an MCP-to-stdio bridge such as `mcp-remote`:
> ```bash
> npx -y mcp-remote http://localhost:8888/mcp
> ```
> Then point Zed at that bridge command.

### Ollama (tool-calling models)

Ollama itself does not speak MCP — use the included `tests/ollama_agent.py` script,
which bridges MCP → Ollama tool-calling automatically:

```bash
python3 tests/ollama_agent.py "List the tools you have available"
```

The script queries `http://localhost:11434/api/tags` for available models, shows a
numbered selection menu, then drives a full agentic tool-calling loop.

Override defaults with environment variables:

```bash
OLLAMA_BASE=http://mymachine:11434 \
OLLAMA_MODEL=qwen3:14b \
MCP_BASE=http://localhost:8888/mcp \
python3 tests/ollama_agent.py "Do something useful"
```

### Models without native MCP support (Pi, Hermes, GPT-4o, etc.)

For any model that does not support MCP natively, you can describe the available tools
in the system prompt or at the start of a conversation. List the MCP endpoint and paste
in the JSON schema from `tools/list`:

```bash
# Fetch the tool schemas
curl -s http://localhost:8888/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' \
  | python3 -m json.tool
```

Example system prompt snippet:

```
You have access to the following tools via an MCP server at http://localhost:8888/mcp.
To call a tool, output a JSON block with the tool name and arguments; I will execute
the call and paste the result back.

Tools:
<paste tools/list output here>
```

Then manually relay tool calls and results between the model and the MCP server during
the conversation.

---

## Test scripts

### `tests/test_with_ollama.sh` — quick sanity check

Runs MCP initialize → tools/list (and optionally tools/call) and asks Ollama to
summarise the results.

```bash
bash tests/test_with_ollama.sh

# Override defaults
MCP_URL=http://localhost:8888/mcp \
OLLAMA_MODEL=qwen3:14b \
RUN_REAL_TOOL=1 \
bash tests/test_with_ollama.sh
```

### `tests/mcp_interactive.sh` — interactive tool tester

Pick any registered tool, get prompted for parameters, call the tool, and get an Ollama
summary of the result. Secrets are checked for presence only — values are never printed.

```bash
bash tests/mcp_interactive.sh

# Override defaults
MCP_URL=http://localhost:8888/mcp \
UI_URL=http://localhost:8889 \
OLLAMA_URL=http://localhost:11434 \
bash tests/mcp_interactive.sh
```

### `tests/ollama_agent.py` — agentic loop

Drives a full agentic tool-calling loop: MCP initialize → tools/list → Ollama chat with
tool schemas → execute tool_calls → feed results back → repeat until a final text answer.

```bash
python3 tests/ollama_agent.py "Go to https://example.com and summarise the page"

# Override defaults
OLLAMA_BASE=http://localhost:11434 \
OLLAMA_MODEL=llama3.2 \
MCP_BASE=http://localhost:8888/mcp \
python3 tests/ollama_agent.py "What tools do you have?"
```

---

## Running unit tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest tests/ -v
```

Tests cover `server.py` (pure helpers), `frontend/app.py` (all API endpoints), and
`builtin_tools.py` (file listing, retrieval, and deletion).
CI runs on every push via `.github/workflows/tests.yml`.

`requirements-dev.txt` includes `google-auth` because one REST OAuth test reads a
token file back with Google's real `Credentials.from_authorized_user_file` rather
than a stub, to prove the file mcpproxy writes is one the library actually accepts.
It is a test-only dependency; the proxy itself does not import it.

---

## Security notes

- Do not commit `.env`.
- Do not enable `debug: true` outside of local testing.
- The web UI has no authentication — run it on a trusted network only.
- The device-code sign-in endpoints (`/api/device-auth/*`) accept a caller encryption key in
  the request body. It is used for that request only and never stored, logged, or returned,
  but it still crosses the UI's HTTP connection: keep the UI on loopback or behind
  authentication.
- All three built-in file tools are confined to `MCPPROXY_FILES_DIR` and cannot reach
  any other directory. Injected traversal is refused: `../` sequences, absolute paths,
  and symlinked parent directories that point outside the base are all rejected before
  any read or delete happens. `tests/test_builtin_tools.py::TestContainment` runs a
  battery of traversal payloads against every tool and asserts nothing outside the base
  is ever read or removed.
- Secrets in `.env` are re-read into the proxy's environment when the file changes. A spawned
  server gets only its own declared names from it plus the proxy's settings, so a secret added
  after startup reaches a package provider exactly when it is declared under
  `package.env_keys`; one that is not declared stays inside the proxy. Keep unrelated
  credentials out of a `.env` shared with providers you do not trust.
- Deleting a key from `.env` removes it from the running process environment, so the file stays
  authoritative. A value something else has overwritten in the meantime is left untouched.
- The built-in `mcpproxy__deletefile` tool permanently deletes files under
  `MCPPROXY_FILES_DIR`, and both the MCP endpoint and the web UI that can invoke it
  are unauthenticated. Set `MCPPROXY_ENABLE_DELETEFILE=0` on any deployment whose
  files volume holds data you cannot regenerate.

---

## Tutorial: adding a new tool

Every provider is a single YAML file under `tools/`.

### Part 1 — a simple tool with no secrets

#### Step 1 — create `tools/ping.yaml`

```yaml
code: |
  import datetime
  from typing import Any

  async def ping(context: dict[str, Any], message: str = "hello") -> dict[str, Any]:
      return {
          "ok": True,
          "echo": message,
          "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
      }

tools:
  - name: ping
    function: ping
    description: Echo a message back with a server-side UTC timestamp.
    input_schema:
      type: object
      properties:
        message:
          type: string
          default: "hello"
          description: The text to echo back.
      required: []
```

#### Step 2 — restart and test

```bash
./run_local.sh
```

```bash
# The provider file is tools/ping.yaml, so the advertised tool name is "ping__ping".
curl -s -X POST http://localhost:8888/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"ping__ping","arguments":{"message":"world"}}}'
```

---

### Part 2 — a tool with injected secrets

```yaml
code: |
  import urllib.request, json, traceback
  from typing import Any

  async def get_weather(context, latitude, longitude, api_key):
      try:
          url = f"https://api.open-meteo.com/v1/forecast?latitude={latitude}&longitude={longitude}&current_weather=true"
          with urllib.request.urlopen(url, timeout=10) as r:
              data = json.loads(r.read())
          return {"ok": True, **data.get("current_weather", {})}
      except Exception as e:
          traceback.print_exc()
          return {"ok": False, "error": str(e)}

tools:
  - name: get_weather
    function: get_weather
    description: Return current weather at a coordinate.
    input_schema:
      type: object
      properties:
        latitude:
          type: number
        longitude:
          type: number
      required: [latitude, longitude]
    secrets:
      env:
        api_key: WEATHER_API_KEY
```

Add `WEATHER_API_KEY=replace-me` to `.env.example` and `.env` (or use the Secrets manager in the UI).

---

### Part 3 — a package provider (no code required)

Use the **+ New Provider → Package** wizard in the web UI, or create the YAML manually.
Any command that spawns a stdio MCP server works — `npx`, `uvx`, `python -m`, or an
installed binary:

```yaml
# ── npx (Node.js, no install needed) ─────────────────────────────────────────
package:
  command: npx @playwright/mcp@latest --headless --isolated --output-dir /app/files/playwright

setup_commands:
  - npx playwright install chrome   # installs browser on every startup
                                    # (cached in /root/.cache/ms-playwright via the
                                    #  mcpproxy-cache volume — only re-downloads on
                                    #  a fresh, unmounted container)

tools:
  # Populated automatically when the wizard introspects the command — or fill manually
  - name: browser_navigate                # advertised as playwright__browser_navigate
    description: Navigate to a URL in a browser.
    input_schema:
      type: object
      properties:
        url:
          type: string
          description: The URL to navigate to.
      required: [url]
```

```yaml
# ── uvx (Python package, no install needed) ───────────────────────────────────
package:
  command: uvx mcp-server-fetch

tools: []   # auto-populated by the wizard's introspection step
```

```yaml
# ── pip-installed Python module ───────────────────────────────────────────────
package:
  command: python -m mcp_server_github

requirements:
  - mcp-server-github   # installed by pip before the server starts

tools: []
```

```yaml
# ── globally installed npm binary ─────────────────────────────────────────────
package:
  command: mcp-server-github

setup_commands:
  - npm install -g @modelcontextprotocol/server-github

tools: []
```

> **`--headless`** runs Chromium without a visible window — required inside Docker or any
> headless server environment. Remove it if you want to watch the browser on a desktop.
> **`--isolated`** gives each session its own browser context (no shared cookies/storage).

The server spawns the process, performs the MCP handshake once, then forwards every tool
call to it. The process is reused across calls (started lazily on the first tool call).

### Part 3.1: servers that add tools while running (Google Colab)

Some MCP servers change their tool list after they start, and announce it with the
`notifications/tools/list_changed` message. mcpproxy watches for that message from
package providers. After the tool call during which it arrives, mcpproxy asks the
server for its tool list again, then:

- registers each new tool as `<provider>__<tool>`, with the description and input
  schema the server reports;
- removes tools it added this way that the server no longer lists (tools declared in
  the YAML are never removed, and tools marked `enabled: false` are never added);
- sends `notifications/tools/list_changed` to the client that made the call, so the
  client fetches the new list. Other connected clients see the new tools on their
  next `tools/list`.

mcpproxy also lists the tools again when the server process restarts, if it added
tools at run time, because the new process may not offer them yet. If listing fails,
the next call tries again. A client that ignores `list_changed` still sees the new
tools after it reconnects or lists tools again.

Google's [colab-mcp](https://github.com/googlecolab/colab-mcp) server (Apache-2.0)
works this way: it starts with one tool, and adds the notebook tools only once a
Colab page in a browser connects to it. It also expects a desktop browser on the same
machine, so the image includes `colab_mcp_launcher.py`, which runs colab-mcp in the
container with three changes:

- its WebSocket listens on a fixed port, `COLAB_MCP_PORT` (default `8766`), bound to
  `COLAB_MCP_BIND` (default `0.0.0.0` inside the container);
- it never tries to open a browser;
- it adds a tool, `get_colab_connection_url`, that returns the Colab URL to open.

colab-mcp's own checks are unchanged: the socket accepts only the Colab origins,
requires the one-time token from the URL, and takes one connection at a time.

```yaml
# tools/colab-mcp.yaml
documentation: |
  Drives a Google Colab notebook open in your browser. Call
  get_colab_connection_url, open the URL in a browser signed in to Google
  (with the SSH tunnel below running), then call open_colab_browser_connection.
package:
  command: >-
    uv run --no-project --python 3.13
    --with git+https://github.com/googlecolab/colab-mcp@v1.0.2
    python /app/colab_mcp_launcher.py
tools:
  - name: get_colab_connection_url
    description: Returns the Colab URL that connects a browser tab to this server.
    input_schema: {type: object, properties: {}}
  - name: open_colab_browser_connection
    description: Waits up to 60 seconds for the Colab tab to connect and unlocks the notebook tools. Returns true when connected.
    input_schema: {type: object, properties: {}}
```

Publish the port on the host's loopback only, and use the same number on both sides,
because the Colab page connects to `ws://localhost:<port>` with the port from the URL:

```bash
docker run ... -p 127.0.0.1:8766:8766 ... ghcr.io/billjr99/mcpproxy:latest
```

The Colab page runs in your own browser, so the WebSocket must reach your browser's
machine as `localhost:8766`. If mcpproxy runs on another machine, forward the port
over SSH before you open the URL, and keep the tunnel open for the session:

```bash
ssh -N -L 8766:127.0.0.1:8766 you@mcpproxy-host
```

Each session:

1. Start the tunnel (skip it if the browser runs on the mcpproxy host).
2. The agent calls `colab-mcp__get_colab_connection_url` and gives you the URL.
3. Open the URL in a browser signed in to Google. Chrome may ask to let the page reach
   devices on your local network; allow it for `colab.research.google.com`.
4. The agent calls `colab-mcp__open_colab_browser_connection`. It returns `true` once
   the page has connected, and the notebook tools appear as `colab-mcp__<tool>`.
5. When you finish, close the tab and stop the tunnel. The token changes whenever the
   server restarts.

Security notes:

- The URL carries a token that lets anyone who can reach the port drive your notebook.
  Do not paste it into shared places. mcpproxy itself does not print tool results.
- Never publish the port on a LAN or public interface. Keep it on `127.0.0.1` and use
  SSH to reach it.
- Whatever runs in the notebook runs on Google's machines under your Google account.

To skip the tunnel and the copy-and-paste, run the browser next to mcpproxy instead; see
Part 3.1.1.

### Part 3.1.1: Colab without an SSH tunnel (a browser container)

The SSH tunnel in Part 3.1 is needed because the Colab page runs in a browser on another
machine. The alternative is to run the browser next to mcpproxy: a Chromium container that
shares mcpproxy's network namespace. Inside it, the Colab page reaches colab-mcp's WebSocket
as `localhost:8766`, so no tunnel is needed for Colab sessions, and the launcher can open
the Colab tab itself, so nobody opens a URL by hand. Colab still asks for consent in the page
("Connect to a local Colab MCP server", with Cancel and Connect) before it connects: either
someone clicks Connect in the browser's web desktop each session, or, with
`COLAB_MCP_AUTO_CONNECT=1`, the launcher clicks it.

Which to choose:

- **Desktop browser and SSH tunnel (Part 3.1):** uses your own browser and Google profile.
  You start a tunnel and open the URL every session.
- **Browser container (this part):** you sign in to Google once, in the container's
  browser, through its web desktop page. After that, an agent opens the Colab tab for each
  session, and you click Connect in Colab's consent dialog on the web desktop, or let the
  launcher click it (`COLAB_MCP_AUTO_CONNECT=1`) and do nothing at all. The container's profile then holds a signed-in Google session (see the
  security notes below).

The example uses the [LinuxServer.io Chromium image](https://github.com/linuxserver/docker-chromium)
(GPL-3.0), which shows the browser on a web desktop page ([Selkies](https://github.com/selkies-project/selkies),
MPL-2.0). Pin the image by digest and update it on purpose. No GPU is needed.

**1. A browser policy file.** Chromium reads managed policies from
`/etc/chromium/policies/managed/`. This one lets only the Colab pages reach local
addresses (so Chrome does not ask), blocks the browser from opening mcpproxy's own ports,
and turns off password saving, sync and downloads:

```json
{
  "LocalNetworkAccessAllowedForUrls": ["https://colab.research.google.com", "https://colab.google.com"],
  "URLBlocklist": ["localhost:8887", "localhost:8888", "localhost:8889", "127.0.0.1:8887", "127.0.0.1:8888", "127.0.0.1:8889"],
  "PasswordManagerEnabled": false,
  "AutofillAddressEnabled": false,
  "AutofillCreditCardEnabled": false,
  "SyncDisabled": true,
  "BrowserSignin": 0,
  "DownloadRestrictions": 3
}
```

`BrowserSignin: 0` blocks Chrome-level sign-in and sync, so passwords and history from the
Google account never come down into the profile. Signing in to Google on web pages, which
Colab needs, still works. Check `chrome://policy` after the first start.

**2. The Colab browser.** It joins mcpproxy's network namespace, keeps its profile in a named
volume, and listens for remote control (CDP) on `127.0.0.1:9222` and for the web desktop on
`127.0.0.1:3001`, both inside the namespace only:

```bash
docker volume create colab-browser-profile
docker run -d --name colab-browser --restart unless-stopped \
  --network container:mcpproxy \
  --memory 2g --cpus 1.5 --shm-size 1g \
  -e PUID=1000 -e PGID=1000 -e TZ=Etc/UTC \
  -e SELKIES_ADDR=127.0.0.1 \
  -e HARDEN_DESKTOP=true -e SELKIES_ENABLE_SHARING=false -e SELKIES_ENABLE_CLIPBOARD=in \
  -e CHROME_CLI="--remote-debugging-port=9222 --user-data-dir=/config/colab-profile" \
  -v colab-browser-profile:/config \
  -v /path/to/policy-colab:/etc/chromium/policies/managed:ro \
  lscr.io/linuxserver/chromium@sha256:<digest>
```

`--network container:mcpproxy` ties the browser to the mcpproxy container: when mcpproxy is
restarted or recreated, restart the browser container too (`docker restart colab-browser`),
or it loses its network.

**3. The provider YAML.** Point the launcher at the browser with `COLAB_MCP_BROWSER_CDP`:

```yaml
package:
  command: >-
    env COLAB_MCP_BROWSER_CDP=http://127.0.0.1:9222
    uv run --no-project --python 3.13
    --with git+https://github.com/googlecolab/colab-mcp@v1.0.2
    python /app/colab_mcp_launcher.py
```

The tab opens Colab's scratch notebook, which keeps the runtime type you last chose there
(Runtime, Change runtime type), so pick a GPU once in that browser if you want one.
`COLAB_MCP_NOTEBOOK_URL` (optional) opens another notebook instead, keeping the connection
part of the address. Use a notebook stored in your own Google Drive
(`https://colab.research.google.com/drive/<file id>`), for example a copy of
`assets/colab-gpu-t4.ipynb` from this repository, whose metadata asks for a T4. Do not point
it at a notebook on GitHub: Colab then shows "Warning: This notebook was not authored by
Google" and runs no cell until someone clicks Run anyway.

With `COLAB_MCP_BROWSER_CDP` set, `open_colab_browser_connection` opens the Colab tab in
that browser (closing the tab it opened last time) and waits up to 60 seconds for it to
connect; click Connect in Colab's consent dialog within that time. If it times out, the tab
stays open: click Connect, then call `open_colab_browser_connection` again.

`COLAB_MCP_AUTO_CONNECT=1` makes the launcher click Connect itself. After opening the tab it
watches that tab only, for up to `COLAB_MCP_AUTO_CONNECT_TIMEOUT` seconds (default 45), and
clicks only the single Connect button of an open dialog titled "Connect to a local Colab MCP
server", and only on `colab.research.google.com`; it never clicks anything else, and stops
if the tab shows another site. This skips the consent click that Colab asks a person to
make, so turn it on only for a browser you control and are content to let agents connect
without you. Add it to the command next to `COLAB_MCP_BROWSER_CDP`. If the
browser cannot be reached, it returns `false` after 60 seconds and the launcher logs one
line without the URL; `get_colab_connection_url` still works for the tunnel route.

Compute: on Colab's free tier the T4 costs nothing, but Colab may refuse a GPU when the free
allowance is used up, and the runtime then runs on CPU. If your Google plan includes Colab
compute units, agents may use the included units (for example to switch to a faster GPU
when a job needs one), but only the included units: never buy compute units, turn on
pay-as-you-go, or upgrade a plan for an agent session. When the GPU or the included units
run out, work on CPU or stop. The Colab Resources panel shows the remaining units.

**4. Viewing the web desktop.** You need the page once, to sign in to Google, and later only
to watch or to sign in again. The desktop listens on the namespace's loopback, which the host
cannot reach directly, so run `scripts/browser_desktop_relay.py` on the host. It listens on
the host's `127.0.0.1:3001` and forwards each connection into the container through
`docker exec` (run it as a service so it survives reboots). Reach it from another machine
with SSH:

```bash
python3 scripts/browser_desktop_relay.py colab-browser:3001 agent-browser:3011
# on your own machine:
ssh -N -L 3001:127.0.0.1:3001 you@mcpproxy-host
# then open https://localhost:3001 and accept the self-signed certificate
```

Because the desktop is never published beyond loopback, it has no password; anyone who can
run `docker exec` on the host already has full control of the container anyway. If you
publish it any other way, set `CUSTOM_USER` and `PASSWORD` first.

**5. A separate browser for agents (optional).** Agents should never browse inside the
signed-in Google session. To give them a browser you can watch, run a second container with
an empty profile, its own ports and a smaller cap, and point the Playwright provider at it:

```bash
docker run -d --name agent-browser --restart unless-stopped \
  --network container:mcpproxy \
  --memory 1g --cpus 1 --shm-size 512m \
  -e PUID=1000 -e PGID=1000 -e TZ=Etc/UTC \
  -e SELKIES_ADDR=127.0.0.1 -e CUSTOM_PORT=3010 -e CUSTOM_HTTPS_PORT=3011 \
  -e HARDEN_DESKTOP=true -e SELKIES_ENABLE_SHARING=false -e SELKIES_ENABLE_CLIPBOARD=in \
  -e CHROME_CLI="--remote-debugging-port=9223 --user-data-dir=/tmp/agent-profile" \
  -v /path/to/policy-agent:/etc/chromium/policies/managed:ro \
  lscr.io/linuxserver/chromium@sha256:<digest>
```

```yaml
# tools/playwright.yaml (command only; the tools come from introspection)
package:
  command: npx -y @playwright/mcp@0.0.87 --cdp-endpoint http://127.0.0.1:9223 --output-dir /app/files/playwright
```

With `--cdp-endpoint`, Playwright attaches to that browser instead of launching its own, so
`--headless`, `--isolated` and the `npx playwright install chrome` setup step no longer
apply. Give the agent browser a policy that blocks local addresses (for example
`"URLBlocklist": ["localhost", "127.0.0.1", "[::1]", "0.0.0.0", "file://*"]`) and turns off
password saving and sync. Its web desktop is on port 3011; forward it the same way as 3001.
Never point a browser-control server at the Colab browser's port 9222.

Security notes for the browser container:

- **The profile volume is a secret.** It holds the Google session cookies. Do not copy it,
  back it up unencrypted, or let agents read it. Prefer a Google account used only for
  Colab; if you use your main account, anything that can reach port 9222 can act as you in
  Google.
- **CDP is full control of the browser and has no password.** Keep it on `127.0.0.1` inside
  the namespace and never publish it. Every process in the mcpproxy container (every
  provider) can reach it, so install only providers you trust and pin their versions.
- **Revoking:** sign out in the web desktop, remove the device under your Google account's
  security settings, or delete the container and the `colab-browser-profile` volume.
- Public work only, as in Part 3.1. Stop the container when you are not using Colab; the
  profile stays in the volume.

---

### Part 3.25 — a remote, OAuth-protected server (e.g. the official Asana MCP)

Some MCP servers are remote, OAuth-protected HTTP endpoints rather than stdio packages.
The official Asana V2 MCP endpoint is `https://mcp.asana.com/v2/mcp`. mcpproxy reaches it
through the [`mcp-remote`](https://www.npmjs.com/package/mcp-remote) stdio bridge.

Asana V2 does **not** support dynamic client registration for custom clients. Create an
Asana MCP app first, register the exact callback URI
`http://localhost:8887/oauth/callback`, and keep its app credentials in an untracked file:

```text
tools/
└── secrets/
    └── asana/
        └── client_info.json
```

```json
{
  "client_id": "<ASANA_MCP_CLIENT_ID>",
  "client_secret": "<ASANA_MCP_CLIENT_SECRET>"
}
```

Set the file to owner-readable only (`chmod 600` on POSIX hosts). Never put the values in
the provider YAML, command line, image, README, or Git. The `tools/` tree is gitignored by
this repository and must be mounted at runtime.

Use a pinned bridge version, the static client-info file, an explicit protected resource,
and the fixed callback port:

```yaml
package:
  command: >-
    npx -y mcp-remote@0.1.38
    https://mcp.asana.com/v2/mcp
    8887
    --static-oauth-client-info @/app/tools/secrets/asana/client_info.json
    --resource https://mcp.asana.com/v2
    --auth-timeout 600

tools:
  - name: get_me      # advertised as asana__get_me; add/introspect the remaining tools
    description: Return the Asana user that the authorized token belongs to.
    input_schema: { type: object, properties: {} }
```

`mcp-remote` reads the JSON file directly, so the client secret does not appear in the
process argument list. On first use it prints an authorization URL and waits for the
callback. After authorization it refreshes the access token automatically.

mcpproxy waits out the command's own `--auth-timeout` (plus a small margin) before giving up
on the handshake, so a slow browser flow does not get its callback listener killed underneath
it. With no such flag the wait is `MCPPROXY_AUTH_INIT_TIMEOUT` (default 300s), which also acts
as a floor.

#### Passing a token instead of doing OAuth

Not every remote MCP server uses `mcp-remote`'s OAuth flow. Some — the GitHub Copilot
endpoint among them — authenticate with a token in a header and do **not** support dynamic
client registration, so letting `mcp-remote` fall back to OAuth ends in
`Incompatible auth server: does not support dynamic client registration`.

`mcp-remote` substitutes `${VAR}` in a `--header` value **itself, inside the child process**,
so the variable has to be present in that child's environment. Declare it under
`package.env_keys` and put the value in `.env`:

```yaml
package:
  command: >-
    npx -y mcp-remote https://api.githubcopilot.com/mcp/
    --header Authorization:${GITHUB_MCP_AUTH_HEADER}
    --header X-MCP-Toolsets:all
  env_keys:
    - GITHUB_MCP_AUTH_HEADER
```

```bash
# .env — the full header value, not just the token
GITHUB_MCP_AUTH_HEADER="Bearer ghp_..."
```

The quotes matter here: `run_local.sh` loads the file with `set -a; source`, so an unquoted
`Bearer ghp_...` would assign only `Bearer` and then try to run the rest as a command. The
Secrets manager quotes values for you whenever they contain a space or another character the
shell would act on, and leaves ordinary settings unquoted; one level of quoting is enough,
and mcpproxy strips it before handing the value to the bridge.

<longcat_arg_value>`env_keys` makes the value re-read from `MCP_ENV_FILE` on every spawn, and that file wins
over the process environment, so a secret you add through the **🔑 Secrets** manager takes
effect on the next spawn rather than only after a container restart. A variable that came
from the shell instead is still inherited for a declared key; without a declaration, a
variable is picked up only if it was in `.env` when the container started (compose loads it
via `env_file`; nothing re-reads it afterwards).

Everything else in mcpproxy's own environment is withheld from the child. The proxy carries
credentials for *every* provider, so a plain inherited environment handed all of them to
each spawned server; the fix keeps the ordinary settings a command needs and takes out the
secrets:

| reaches the server | does not |
| --- | --- |
| `PATH`, `HOME`, the shell's other settings (`TZ`, cache dirs, proxies, certificate paths, npm/XDG settings) | every name in `.env` |
| this provider's declared `env_keys` | every credential name any loaded provider declares (code `secrets.env`, REST/auth `*_env`) |
| `LANG`, `MCP_REMOTE_CONFIG_DIR` | the proxy's own settings (`MCP_TOOL_CONFIG_DIR`, `MCPPROXY_*`, `MCP_UI_*`, …) |
| | any other variable whose name contains `authorization`, `api_key`/`apikey`, `token` or `password` |

The last row is deliberately narrow (it does not match a bare `..._KEY`), because a generic
word such as `key` would strip settings a server names for its own use. Spawn prints the
**names** it withheld, once per provider, and tells you to declare one under
`package.env_keys`/`repository.env_keys` to pass it; no value is ever printed. Add a setting
that a provider genuinely needs (say `UV_CACHE_DIR` for a uvx-based server) to that list and
it is passed again.

mcpproxy checks the value before spawning and refuses with a specific complaint when it is
missing, set-but-empty, or wrapped in quotes — all of which reach the server as a broken
header and come back as a 401 that `mcp-remote` then reports as an unrelated OAuth failure.
If the credential is well-formed but the server rejects it anyway, the resulting
"does not support dynamic client registration" error is reported as *the credential was
rejected*, naming the variable, rather than advising you to register an OAuth client you do
not need.

Failures appear both as a **✗ bridge failed** badge on the provider and in a banner across
the top, since a badge on an unselected row is easy to miss.

> `secrets.env` is a different mechanism and does **not** apply here: on a package provider it
> injects the value as a *tool-call argument*, not an environment variable.

A bridge configured this way does not use OAuth, so the editor hides **🔐 Re-authorize** for it —
re-running that flow against a server without dynamic client registration only fails. Manage the
credential under **🔑 Secrets** instead.

#### Docker callback forwarding

`mcp-remote@0.1.38` intentionally listens on `127.0.0.1` inside the container. Ordinary
Docker port publishing reaches the container's non-loopback interface, so a mapping alone
cannot reach that listener. mcpproxy's callback forwarder bridges the published container
interface port to the same port on container loopback.

The deployment must include both settings:

```bash
-p 127.0.0.1:8887:8887 \
-e MCPPROXY_CALLBACK_FORWARD_PORTS=8887
```

Keep the host mapping on `127.0.0.1`; do not publish OAuth callback ports on all interfaces.
`docker-compose.yml` includes the mapping and forwarder setting by default.

Forwarders also start for any callback port a provider's command declares, so the YAML and
`MCPPROXY_CALLBACK_FORWARD_PORTS` cannot silently disagree. They are started before dependency
installs, provider bootstrap or bridge warm-up, and a callback arriving before its bridge has
bound the port is held (up to `MCPPROXY_CALLBACK_WAIT_SECONDS`, default 60) rather than dropped —
an authorization code is single-use, so failing fast would lose it. If the wait elapses, the
browser gets a page explaining what happened instead of an empty reply.

#### Verifying the callback chain

`GET /api/oauth-callback-status` (also rendered under **Callback listener diagnostics** in the
manual-callback dialog) reports what each configured bridge's callback port is, where that port
came from, and whether anything is actually listening on it.

Read `listening` against `pending_authorization`:

| listening | pending | meaning |
|---|---|---|
| yes | yes | the bridge is waiting — both the automatic redirect and a manual paste will work |
| no | yes | the URL was printed but the listener is gone (handshake given up, window expired, spawn restarting) — restart the flow, then act promptly |
| yes | no | something holds the port but this command has no pending flow: a stale bridge, another provider on the same port, or a flow that already finished. A replay is refused. |
| no | no | idle and healthy |

A port that is `configured` for forwarding but missing from `forwarders` means published Docker
traffic cannot reach the listener at all — only the automatic redirect is affected; a manual
paste still works.

Note that **curling the published port proves nothing**: the forwarder binds the container
interface unconditionally and only then discovers whether anything is behind it, so a dead
listener shows up as an empty reply rather than a refused connection. The probe that means
something is against `127.0.0.1:<port>` *inside* the container, which is what this endpoint does.

#### Persisting the token cache

Set `MCP_REMOTE_CONFIG_DIR=/app/.mcp-auth` and mount the `mcpproxy-mcp-auth` volume there.
This directory contains live access and refresh tokens and is intentionally separate from
`/app/files` and `tools/secrets`. Keep the volume across container recreation so a new image
does not require another grant.

#### One-time authorization and headless use

1. Trigger an Asana tool or let startup warm the bridge. mcpproxy surfaces the authorization
   link in the pending-auth UI without writing the sensitive URL to normal logs.
2. Open the link in a browser running on the same machine as Docker, approve access, and let
   Asana redirect to `http://localhost:8887/oauth/callback`.
3. If authorization is completed on another device, its `localhost` is that device, not the
   Docker host. Click **📋 Paste callback URL** in the pending-auth banner, pick the provider,
   paste the whole URL from the browser's address bar, and press **Deliver callback** — mcpproxy
   replays it against the bridge's loopback listener inside the container. (Pasting the URL into
   a browser on the Docker host still works if you have one.) Treat that URL as a secret because
   it contains a short-lived code; mcpproxy never logs it. See
   [Manual OAuth callback](#manual-oauth-callback).
4. Verify `asana__get_me`, then recreate the container with the same auth volume and verify it
   again without reauthorization.

mcpproxy also re-warms these bridges on an interval (`MCPPROXY_REFRESH_INTERVAL`, default
3600 seconds; `0` disables). mcp-remote renews an access token when it is used, so a bridge
nobody calls for days can let its refresh token lapse and force a browser round-trip that a
periodic touch avoids. A bridge that is mid-authorization is skipped rather than restarted, so
a link you are part-way through stays valid. Renewal only surfaces a prompt when it genuinely
could not complete on its own.

On startup mcpproxy warms configured `mcp-remote` bridges. With a valid cache, refresh is
silent. If authorization is required, the UI shows a pending-auth banner. A provider's
**ready** setup badge means dependencies loaded successfully; it does not by itself prove
that the remote account is authenticated. Verify authentication with a harmless read-only
tool such as `get_me`.

---

### Part 3.5 — a repository provider (clone + build + introspect)

For MCP servers that are published only as source code (no `npx` / `uvx` / pip distribution),
use a **repository provider**. mcpproxy will:

1. `git clone` the repo into a workdir under `MCPPROXY_REPOS_DIR` (default `/app/repos/<provider>`).
2. Run each entry of `build_commands` inside that workdir (e.g. `npm install`, `npm run build`).
3. Spawn the `package.command` from inside the workdir and introspect tools the same way as a
   package provider.
4. Re-run steps 1–3 on every server start so ephemeral containers always have a fresh build.

#### Adding one via the wizard

1. Click **+ New Provider** → choose **📂 Repository**.
2. Fill in:
   - **Provider name** — e.g. `linkedin`.
   - **Git URL** — `https://github.com/felipfr/linkedin-mcpserver` (https or ssh).
   - **Ref** *(optional)* — branch, tag, or commit SHA. Defaults to the repo's default branch.
   - **Build commands** — one per row. For most Node/TypeScript MCP repos: `npm install`, then `npm run build`. Click **⚡ Pre-fill Node/TS** to drop these in automatically along with the spawn command.
   - **Spawn command** — the stdio MCP launch command. For the compiled-TS pattern above, use `node build/index.js` (the `npm run build` step compiles `src/*.ts` → `build/*.js`). Runs inside the workdir.
3. Click **Next** — mcpproxy clones, builds, and introspects. The tool list is auto-populated.

> **Recommended for Node/TypeScript repos** (covers `linkedin-mcpserver` and most fastmcp-style projects):
>
> | Field | Value |
> |---|---|
> | Build commands | `npm install`<br>`npm run build` |
> | Spawn command | `node build/index.js` |
>
> The **⚡ Pre-fill Node/TS** button in the wizard's Build commands header populates all three at once.

> **Do not** put `npm run start:dev`, `npm start`, or any other long-running server command in **Build commands** — those go in **Spawn command**. Build commands must terminate; mcpproxy enforces a `MCPPROXY_BUILD_TIMEOUT` (default 600s) and aborts a hanging build.

#### YAML produced

```yaml
package:
  command: node build/index.js        # spawn command, run inside the workdir
repository:
  url: https://github.com/felipfr/linkedin-mcpserver
  ref: main                           # optional
  workdir: /app/repos/linkedin        # optional — defaults to <REPOS_DIR>/<provider>
  build_commands:
    - npm install
    - npm run build
  env_keys:                            # auto-discovered from .env.example
    - LINKEDIN_CLIENT_ID               # values live in MCP_ENV_FILE
    - LINKEDIN_CLIENT_SECRET           # (the proxy's .env) and are written
                                       # into <workdir>/.env on every build / spawn
tools:
  - name: search_jobs                 # advertised as linkedin__search_jobs
    description: Search LinkedIn job postings.
    input_schema:
      type: object
      properties:
        query: {type: string, description: "Search query"}
      required: [query]
```

The `package.command` is what spawns the MCP server (just like a regular package provider).
The new `repository:` block tells the server **how to materialize the workdir on startup**.

#### Secrets from `.env.example`

If the cloned repo contains a `.env.example` (or `.env.sample` / `.env.template`)
at its root, mcpproxy parses it after the clone step and surfaces every
`KEY=` line in two places:

1. The wizard's **Secrets** step (so you can fill in values immediately).
2. The provider's `repository.env_keys` list in YAML (editable in the
   **📂 Repository** editor box).

A plain `package:` provider can declare the same thing as `package.env_keys` — see
[Passing a token instead of doing OAuth](#passing-a-token-instead-of-doing-oauth).

<longcat_arg_value>Values themselves live in `MCP_ENV_FILE` (the proxy's `.env`) — the same
storage every other secret uses. The values are passed two ways, both of them
filtered: nothing another provider or the proxy itself owns reaches this server
(see [Passing a token instead of doing OAuth](#passing-a-token-instead-of-doing-oauth)
for the exact list).

At spawn time and on every restart, the server:

1. Starts from its own environment and removes the names it must withhold:
   every key in `MCP_ENV_FILE`, every credential name any loaded provider
   declares, and the proxy's own settings.
2. Adds back this provider's `repository.env_keys`, taking each value from
   `MCP_ENV_FILE` when it is there (a secret saved through the UI reaches the
   next spawn) and from the process environment otherwise.
3. Writes a `.env` file inside `<workdir>` containing only the keys that
   are actually set (empty / unset keys are skipped).
4. Passes the same values as environment variables to the spawned MCP
   subprocess.

This covers both server styles: code that calls `dotenv.config()` /
`tsx --env-file=.env` reads the on-disk file, while code that reads
`process.env.X` / `os.environ[X]` sees the env vars directly.

#### Build failures while secrets are missing

A common failure mode: a build command like `npm install` triggers a
`postinstall` script that requires secrets, but the user hasn't filled
them in yet. mcpproxy's wizard handles this gracefully:

- The clone step runs first, then `.env.example` is parsed.
- If a build command then fails, the wizard surfaces the error inline
  and **still** continues to the Secrets step with the discovered keys.
- After you fill in the secrets and save, `materialize_repository`
  re-runs the build on the next server start — with `<workdir>/.env`
  now populated — and the build succeeds.

#### Editing a repository provider

The editor shows a **📂 Repository** box with the git URL, ref, build
commands, and the auto-discovered env keys list.
- **↻ Re-clone & build** — re-runs `git pull` (or `git clone` on a fresh
  container) and the build commands, then re-introspects the spawn
  command. Newly-discovered env keys are merged into the list.
- **↻ Re-scan** on the env keys row — re-parses `.env.example` without
  re-running the build (useful if you've just pulled a new commit
  that adds variables).
- After saving, click **Restart MCP Server** to apply changes — on
  startup the server walks every repository provider, re-clones / pulls
  / re-builds, writes `<workdir>/.env`, then registers tools.

#### Environment variables

| Variable | Default | Description |
|---|---|---|
| `MCPPROXY_REPOS_DIR` | `/app/repos` | Base directory for cloned repos. |

The default `docker-compose.yml` mounts the `mcpproxy-repos` named volume here
(or `./repos` in dev via the override file) so cloned trees and their build
artefacts (`node_modules`, `dist`, …) survive container restarts. See
[Volumes & caching](#volumes--caching) for the full list.

Drop the volume entry for ephemeral / disposable containers — every container
start will re-clone and re-build into the container's writable layer.

#### Lifecycle on container restart

On every server start, `server.py` walks each YAML provider and:
- If the spec has a `repository:` block, runs `git clone` (or `git pull` if the workdir
  already contains `.git`), then re-runs every entry in `build_commands` with
  `cwd=<workdir>`.
- Then runs the standard `requirements:` (pip) and `setup_commands:` lists.
- Then registers the tools and spawns the MCP subprocess (lazily, on first tool call).

#### Security notes

- Build commands run as the server user with full shell-style splitting via `shlex.split`.
  Do **not** paste untrusted commands.
- The git URL is passed directly to `git clone`. Private repos require SSH keys or a
  credential helper to be configured inside the container.

#### Troubleshooting

| Symptom | What to check |
|---|---|
| Clone hangs or fails | The container must have outbound HTTPS / SSH to the git host. For SSH, mount your `~/.ssh` and configure `known_hosts`. |
| `npm install` / build fails | View container stdout: `docker compose logs -f`. All build output is streamed unbuffered. |
| Spawn / introspect fails | The repo must produce a working stdio MCP server. Check the spawn command resolves inside the workdir (e.g. `dist/main.js` only exists after a successful build). |
| Tools not appearing after edit | Click **Restart MCP Server** so the YAML is re-loaded and the workdir re-materialized. |

---

### pip Requirements vs setup_commands

| Feature | Use for |
|---|---|
| `requirements:` | pip packages to install in the Python environment (`httpx`, `requests`, etc.) |
| `setup_commands:` | Any other one-time setup — browser binaries, npm installs, data downloads |

Both run on every server startup (pip is a no-op if the package is already installed).

---

### Part 4 — multiple tools in one provider

A single YAML file can declare any number of tools sharing the same `code` block.

---

### Part 5 — error handling

Return `{"ok": True, ...}` on success, `{"ok": False, "error": "..."}` on failure. Never let an exception propagate — wrap the entire function body in `try/except`.

---

### Part 6 — calling blocking libraries with `asyncio.to_thread`

Handler functions are `async`, but many Python libraries block the event loop. Use `asyncio.to_thread()` to run them safely in a thread pool.

```python
result = await asyncio.to_thread(_fetch_sync, arg1, arg2)
```

---

### Part 7 — prompting the user mid-call (elicitation)

```python
from handlers.elicitation import request_text_input_with_fallback

sms_result = await request_text_input_with_fallback(
    context=context,
    field_name="sms_code",
    message="We sent an SMS to your phone.",
    description="Enter the six-digit code.",
)
```

---

### Part 8 — persisting state between calls

Write state to a well-known file path and read it on the next call.

---

### Part 9 — reading files produced by package providers

Package providers (e.g. Playwright MCP) often write files to disk — screenshots (PNG),
accessibility snapshots (JSON), downloaded pages (HTML) — that the LLM would otherwise
have no way to retrieve, and that nothing would ever clean up.

mcpproxy ships three **built-in utility tools** that are always registered, with no YAML
config file required:

| Tool | Description |
|---|---|
| `mcpproxy__listfiles` | List files and subdirectories inside the files base directory |
| `mcpproxy__getfile` | Read a file from the files base directory (UTF-8 text or base64) |
| `mcpproxy__deletefile` | Permanently delete one file, one already-empty directory, or one symlink from the files base directory |

**Default base directory:** `/app/files` inside Docker (mounted as the
`mcpproxy-files` named volume, or `./files` in dev — see
[Volumes & caching](#volumes--caching)). Override with the `MCPPROXY_FILES_DIR`
environment variable. `run_local.sh` automatically sets it to `./files` under the
repo root when running outside Docker.

Each package provider should write its artefacts under its own subdirectory of
the base — e.g. Playwright is launched with
`npx @playwright/mcp@latest … --output-dir /app/files/playwright` so screenshots
land at `/app/files/playwright/screenshot.png`.

> **Note (migrating from earlier versions):** the default was previously
> `.playwright-mcp` (relative to the cwd, i.e. `/app/.playwright-mcp` inside
> Docker). If you have a custom `tools/playwright.yaml`, either add the
> `--output-dir /app/files/playwright` flag to its spawn command, or set
> `MCPPROXY_FILES_DIR=/app/.playwright-mcp` to keep the old layout.

Only files **inside** the base directory are accessible — path-traversal attempts
(`../`) are rejected. `mcpproxy__listfiles` and `mcpproxy__getfile` are read-only.
`mcpproxy__deletefile` is the one built-in that mutates the filesystem: it unlinks a
single file, or removes a directory only when that directory is already empty, and it
refuses both non-empty directories and the base directory itself. There is no recursive
delete, so no single call can destroy a subtree, and there is no trash or undo.

A **symlink** is deleted as a link: the link inside the base directory disappears and
whatever it pointed at is left untouched, even when the target sits outside the base or
no longer exists. Only the final path component is treated this way — a symlinked
*parent* directory is still resolved, so a link cannot be used to reach outside the base.
`mcpproxy__getfile` differs here: it reads *through* a link, and therefore refuses one
whose target lies outside the base.

#### Built-in file tool environment variables

| Variable | Default | Description |
|---|---|---|
| `MCPPROXY_FILES_DIR` | `/app/files` | Base directory the three built-in file tools operate on. Nothing outside it is reachable. `run_local.sh` sets it to `./files` under the repo root when running outside Docker. |
| `MCPPROXY_ENABLE_DELETEFILE` | `1` | Set to `0` (also accepts `false`, `no`, `off`, or an empty value) to leave `mcpproxy__deletefile` unregistered, keeping the built-in file surface read-only. Read once at startup, so changing it requires a server restart. |

Built-in tools bypass the per-tool `enabled: false` switch that YAML providers have, so
`MCPPROXY_ENABLE_DELETEFILE` is the only way to withhold the delete tool. Set it in
`docker-compose.yml` under the service's `environment:` block, or pass `-e` at run time:

```yaml
environment:
  MCPPROXY_FILES_DIR: "/app/files"
  MCPPROXY_ENABLE_DELETEFILE: "0"   # keep the built-in file tools read-only
```

#### Example workflow with Playwright

1. Ask the LLM to navigate to a page and take a screenshot via the Playwright MCP provider.
2. Playwright writes `screenshot.png` to `/app/files/playwright/` (because its spawn
   command includes `--output-dir /app/files/playwright`).
3. Ask the LLM to call `mcpproxy__listfiles` with `path="playwright"` — it returns the file list.
4. Ask the LLM to call `mcpproxy__getfile` with `path="playwright/screenshot.png"` — it returns
   the PNG as a base64 string that the LLM can describe or pass to a vision model.
5. Once the artefact is no longer needed, ask the LLM to call `mcpproxy__deletefile` with
   the same `path="playwright/screenshot.png"` — the files volume does not clean itself up.

The `path` value from step 3 is passed verbatim to both step 4 and step 5; all three tools
interpret it identically, relative to the base directory.

#### `mcpproxy__listfiles` parameters

| Parameter | Type | Required | Default | Description |
|---|---|---|---|---|
| `path` | string | No | `""` | Subdirectory to list, relative to the base dir. Omit to list the root. |

Returns an object with `ok`, `base_dir`, `path`, and `entries` (list of `{name, type, size}`).

#### `mcpproxy__getfile` parameters

| Parameter | Type | Required | Default | Description |
|---|---|---|---|---|
| `path` | string | **Yes** | — | File path, relative to the base dir. |
| `encoding` | string | No | `"auto"` | `"auto"` tries UTF-8, falls back to base64. `"text"` forces UTF-8. `"base64"` always base64. |

Returns an object with `ok`, `path`, `size`, `content`, and `encoding`.

#### `mcpproxy__deletefile` parameters

| Parameter | Type | Required | Default | Description |
|---|---|---|---|---|
| `path` | string | **Yes** | — | Path to the file, relative to the base dir. A directory is accepted only when it is already empty. A symlink removes the link, not its target. |

Returns an object with `ok`, `path` (echoed as passed), `type` (`"file"`, `"directory"`
or `"symlink"`), `size` (bytes the entry occupied before removal, `0` for a directory),
and `deleted`. Returns `ok: false` with an `error` for a missing path, a non-empty
directory, a path outside the base directory, or the base directory itself. Registered
only when `MCPPROXY_ENABLE_DELETEFILE` is not disabled.

#### Changing the base directory

```bash
# In docker-compose.override.yml or as -e flag
MCPPROXY_FILES_DIR=/app/data
```

Or mount a different volume / host directory at the target path:

```yaml
volumes:
  - ./playwright-output:/app/files   # bind-mount host dir at the default location
```

By default `docker-compose.yml` mounts the named volume `mcpproxy-files` at
`/app/files`, and `docker-compose.override.yml` swaps that for `./files` in dev.

---

### YAML provider reference

```yaml
documentation: |                   # optional — shown in the web UI; markdown friendly
  Describe what this provider does, its tools, secrets, and any usage notes.

# ── Python code provider ──────────────────────────────────────────────────────

code: |                            # Python source — executed once at startup
  # Import anything, define helpers and async tool functions.

# ── Package provider (mutually exclusive with code) ───────────────────────────
# Supports any command: npx, uvx, python -m, or an installed binary.

package:
  command: string                  # e.g. "npx @playwright/mcp@latest --isolated --output-dir /app/files/playwright"
                                   #      "uvx mcp-server-fetch"
                                   #      "python -m mcp_server_github"
                                   #      "mcp-server-github"

# ── Repository provider (clone + build, spawned from inside the workdir) ──────
# When `repository:` is present, the `package.command` above is run with cwd
# set to the cloned workdir.  Clone + build re-runs on every server start.

repository:
  url: string                      # e.g. "https://github.com/owner/repo"
  ref: string                      # optional — branch, tag, or commit SHA
  workdir: string                  # optional — defaults to <MCPPROXY_REPOS_DIR>/<provider>
  build_commands:                  # shell commands run in <workdir> before spawn
    - npm install
    - npm run build
  env_keys:                        # optional — KEY names whose values live
    - MY_API_KEY                   # in MCP_ENV_FILE.  A .env file is written
    - SECRET_TOKEN                 # into <workdir> before every build / spawn.
                                   # Auto-discovered from .env.example.

# ── Shared optional fields (all provider types) ───────────────────────────────

requirements:                      # pip packages installed before the server starts
  - package-name
  - package-name==1.2.3

setup_commands:                    # shell commands run on every server startup
  - npx playwright install chrome  # (e.g. browser binaries, npm global installs)
  - echo "server ready"

# ── Tool declarations (required) ──────────────────────────────────────────────

tools:
  - name: string                   # tool name as written here; the LLM sees
                                   # "<provider>__<name>" (e.g. playwright__browser_navigate)
    function: string               # async function name from code block (code providers only)
    description: string            # shown to the LLM
    enabled: true                  # optional (default true); set false to keep the tool
                                   # in YAML but not advertise / register it
    documentation: string          # optional per-tool notes shown in the web UI
    input_schema:                  # JSON Schema
      type: object
      properties:
        arg_name:
          type: string|number|integer|boolean|array|object
          description: string
          default: any
      required: [arg_name]
    secrets:
      env:                         # optional
        handler_arg: ENV_VAR_NAME
      headers:                     # optional — caller header wins over env
        handler_arg: X-Header-Name
    auth:                          # optional — forwarded to context["auth"]
      any_key: any_value
    retry_on_401: false            # optional (code providers with managed auth):
                                   # no refresh-and-retry after a 401 for this tool
    auth_resources: [name]         # optional (device_code): resources injected here
    auth_inject: false             # optional (managed auth): run without the credential
                                   # (sign-in status / login / finish-login tools)

# ── Managed sign-in (code providers only; optional) ───────────────────────────
# See "Managed sign-in for code providers".  Inert without both type and inject_as.

auth:
  type: authorization_code         # bearer | api_key | client_credentials |
                                   # authorization_code | device_code
  inject_as: access_token          # handler argument (device_code: or {resource: arg})
  # ...the fields of that type (same as rest.auth), plus optional
  # redirect_uri / redirect_uri_env, retry_on_401, warm_on_start
```

