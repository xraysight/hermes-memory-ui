

# Hermes Memory UI Plugin

![The Nous Girl mascot emerges from a laptop and helps a user find saved facts](docs/assets/hermes-memory-ui-view.png)

Read-only [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin for inspecting memory in Hermes Dashboard and Hermes Desktop.

The Dashboard and Desktop interfaces are separate delivery artifacts. They share only the profile-aware Python backend API.

Current scope:

- Built-in memory:
  * `MEMORY.md` - agent notes / environment facts / project conventions
  * `USER.md` - user profile / preferences
- Session search:
  * explicit read-only search over previous Hermes sessions via Hermes' `session_search` tool
  * optional source/type filter such as CLI, Telegram, cron, Discord, web, or API sessions
- External memory providers:
  * Holographic memory:
    + local SQLite fact store, default: `$HERMES_HOME/memory_store.db`
    + facts, categories, trust scores, retrieval counters, timestamps
  * Mem0 memory:
    + read-only Mem0 Platform memories via Hermes' `mem0` provider config
    + memories, user/agent scope, scores returned by search, timestamps, metadata
  * Honcho memory:
    + read-only Honcho workspace, host, peer, and provider configuration state
    + user/AI peer cards, representations, conclusions, and context search
  * Mnemosyne memory:
    + read-only local SQLite store inspection for episodes, facts, instructions, gists, and graph rows
    + explicit recall and injected-context preview through the Hermes Mnemosyne provider
  * Hindsight memory:
    + read-only/query-only Hindsight provider configuration state
    + explicit recall and reflect actions; no automatic retain/write flow
    + contents view via the official Hindsight client for memory units and retained source documents
  * ByteRover memory:
    + read-only ByteRover CLI (`brv`) project status and registered locations
    + explicit BM25 search and optional query/synthesis action; no curate/write flow
  * Graphiti memory:
    + read-only view of a Graphiti MCP server configured for the `graphiti-mcp-memory` provider
    + recent episodes (`get_episodes`), explicit semantic fact search (`search_memory_facts`) and entity search (`search_nodes`)
    + no add/delete/clear/build/summarize calls; the Graphiti MCP endpoint is queried only through its MCP tools

This plugin is intentionally read-only. It does not add, edit, replace, or remove memories. That is deliberate: writes should go through Hermes' `memory` and `fact_store` tools or provider classes so validation, locking, mirroring, FTS, HRR vectors, and memory-bank maintenance are preserved.

## Screenshots

Current screenshots show the Hermes Dashboard interface. The Hermes Desktop interface exposes the same memory sources through a native full-page view.

Built-in memory view:

![Hermes Memory UI built-in memory view](docs/assets/hermes-memory-dashboard1.png)

Holographic memory view:

![Hermes Memory UI holographic memory view](docs/assets/hermes-memory-dashboard2.png)

Mem0 memory view:

![Hermes Memory UI Mem0 memory view](docs/assets/hermes-memory-dashboard3.png)

Honcho memory view:

![Hermes Memory UI Honcho memory view](docs/assets/hermes-memory-dashboard4.png)

Hindsight memory view:

![Hermes Memory UI Hindsight memory view](docs/assets/hermes-memory-dashboard5.png)

Mnemosyne memory view:

![Hermes Memory UI Mnemosyne memory view](docs/assets/hermes-memory-dashboard7.png)

ByteRover memory view:

![Hermes Memory UI ByteRover memory view](docs/assets/hermes-memory-dashboard6.png)

## Requirements

- Hermes Agent **1.1.0 or later** with Hermes Dashboard or Hermes Desktop. Version 0.9.0 uses the [Python plugin SDK](https://hermes-agent.nousresearch.com/docs/developer-guide/plugins/sdk). For an older host, stay on [v0.8.1](https://github.com/xraysight/hermes-memory-ui/releases/tag/v0.8.1).
- For Dashboard: [dashboard plugin support](https://hermes-agent.nousresearch.com/docs/user-guide/features/extending-the-dashboard).
- For Desktop: [Hermes Desktop Plugin SDK](https://hermes-agent.nousresearch.com/docs/developer-guide/desktop-plugin-sdk).
- Optional: external memory provider enabled.

The built-in memory view shows the entries Hermes makes available to the selected profile. An external memory provider section is shown only when `memory.provider` names that provider, or names a wrapper mapped to it with [`provider_aliases`](#wrapped-memory-providers). Below, "selected" means either case. On hosts that expose the provider disable check, Memory UI hides the view and blocks reads and queries when Hermes reports the provider or its wrapper as disabled for that profile.

## Dashboard and Desktop delivery

- `dashboard/` is a web Dashboard plugin with its own manifest, tracked browser bundle, and stylesheet.
- `desktop/plugin.js` is a standalone, uncompiled ESM disk plugin. It imports only the Hermes Desktop SDK, React, and the JSX runtime; it does not require an npm build.
- The Desktop plugin registers the `/memory` full-page route, a `Memory` sidebar item, and an `Open Memory` command-palette action.
- Desktop requests use the plugin-scoped, profile-aware `ctx.rest` client. That client reaches the same `/api/plugins/hermes-memory-ui/` backend used by Dashboard.
- Desktop follows the focused chat’s connection and profile. Switching either resets filters, the built-in profile selection and search results.

The Desktop UI and Python backend are enabled separately. The regular plugin must be installed and present in `plugins.enabled` so Hermes mounts `dashboard/plugin_api.py`; copying or enabling only the Desktop disk plugin is not sufficient.

The provider settings listed under `optional_env` in `plugin.yaml` are not installation requirements. The backend reads them through the SDK for the profile serving the request. It does not set or delete secrets.

## Installation

The default profile lives at `~/.hermes`. A named profile lives at `~/.hermes/profiles/<name>`; use `hermes -p <name> ...` for plugin commands and set `HERMES_HOME="$HOME/.hermes/profiles/<name>"` for the copy commands below.

### Install directly from GitHub

```bash
hermes plugins install xraysight/hermes-memory-ui --enable
```

This installs and enables the shared backend plus the Dashboard interface.

To enable the Hermes Desktop interface, copy the disk plugin to `$HERMES_HOME/desktop-plugins/hermes-memory-ui/plugin.js`:

```bash
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
mkdir -p "$HERMES_HOME/desktop-plugins/hermes-memory-ui"
cp "$HERMES_HOME/plugins/hermes-memory-ui/desktop/plugin.js" \
  "$HERMES_HOME/desktop-plugins/hermes-memory-ui/plugin.js"
```

Hermes Desktop inventories the UI separately under `Settings → Plugins`; enable `Hermes Memory UI` there if it is disabled.

### Update existing installation

```bash
hermes plugins update hermes-memory-ui
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
mkdir -p "$HERMES_HOME/desktop-plugins/hermes-memory-ui"
cp "$HERMES_HOME/plugins/hermes-memory-ui/desktop/plugin.js" \
  "$HERMES_HOME/desktop-plugins/hermes-memory-ui/plugin.js"
```

The second copy step is required because Dashboard/general plugins and Desktop disk plugins use separate delivery directories.

### Install from a local checkout

From this repository directory:

```bash
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
mkdir -p "$HERMES_HOME/plugins/hermes-memory-ui"
cp plugin.yaml __init__.py "$HERMES_HOME/plugins/hermes-memory-ui/"
cp -R dashboard "$HERMES_HOME/plugins/hermes-memory-ui/"
mkdir -p "$HERMES_HOME/desktop-plugins/hermes-memory-ui"
cp desktop/plugin.js "$HERMES_HOME/desktop-plugins/hermes-memory-ui/plugin.js"
```

Make sure `hermes-memory-ui` is enabled as a regular Hermes plugin so its Python backend can be mounted. The Desktop UI toggle does not enable backend code.

### Reload the interfaces

#### Dashboard

If the dashboard is already running, force plugin discovery:

```bash
curl http://127.0.0.1:9119/api/dashboard/plugins/rescan
```

Then refresh the browser. A new `Memory` tab should appear.

If the plugin API route returns 404 after installing, restart the dashboard. Hermes mounts plugin backend routes at dashboard startup.

```bash
hermes dashboard
```

or stop/start your existing dashboard process/service.

#### Desktop

Hermes Desktop watches its plugin directory and normally hot-reloads `plugin.js`. If the `Memory` navigation item does not appear, run `Reload desktop plugins` from the command palette and check `Settings → Plugins`.

If it still fails to load, run `hermes logs gui -f`. If the Desktop UI loads but its scoped API calls return 404, restart the Hermes gateway after confirming that `hermes-memory-ui` is present in `plugins.enabled`; backend routes are mounted at gateway startup.

## Development and repository layout

- `desktop/` contains the production Desktop disk plugin source. Keep it as uncompiled ESM without JSX syntax or unsupported imports.
- `dashboard/` contains the Dashboard manifest, shared Python API, and tracked `dist/` browser assets. `dashboard/dist/` is release content, not a disposable local build directory.
- `tests/` contains the Python test suite and production Desktop VM smoke harness.

Run the checks from the repository root with a Hermes Agent source checkout next to it (CI uses v1.1.0). The test environment includes the dependencies for the host's HTTP integration tests.

```bash
git diff --check
node --check desktop/plugin.js
node --experimental-vm-modules tests/desktop_plugin_smoke.mjs desktop/plugin.js
export HERMES_AGENT_SOURCE="${HERMES_AGENT_SOURCE:-$PWD/../hermes-agent}"
export PYTHONPATH="$HERMES_AGENT_SOURCE"
uv venv --python 3.12
uv pip install -r tests/requirements.txt
.venv/bin/python -m hermes_cli.main plugins manifest . --check
.venv/bin/python -m hermes_cli.main plugins validate . --require-sdk
HERMES_HOST_PYTHON="$PWD/.venv/bin/python" .venv/bin/python -m pytest -q -rs
```

## What the UI shows

Both interfaces expose the same configured providers, snapshot filters, visible data, and explicit provider operations, although each uses controls native to its host:

- Snapshot `search` and `limit` apply across providers; `category` and `min_trust` apply only to Holographic facts.
- Hindsight exposes contents, recall, and reflect. Mnemosyne exposes contents, recall with temporal weight, and prefetch preview. ByteRover exposes snapshot search and explicit query/synthesis. Graphiti exposes recent episodes plus semantic fact/entity search.
- Session search is always user-triggered and supports a source filter. Desktop also exposes newest/oldest sorting; Dashboard currently submits newest-first.
- Dashboard and Desktop both call the same query-only endpoints. Neither interface exposes provider retain, remember, curate, update, or delete operations.

Top summary:

- built-in entry count
- active Hermes home
- snapshot generation time
- holographic total fact count only when the `holographic` view is selected
- Mem0 memory count only when the `mem0` view is selected
- Honcho peer-card fact count only when the `honcho` view is selected
- Mnemosyne episode count only when the `mnemosyne` view is selected
- Hindsight bank/status only when the `hindsight` view is selected
- ByteRover registered location count only when the `byterover` view is selected
- Graphiti group only when the `graphiti` view is selected

Built-in memory section:

- Profile / bot selector for the active profile and other profiles authorized by the host in both Dashboard and Desktop
- Agent memory card (`MEMORY.md`)
- User profile card (`USER.md`)
- path, file existence, modification time
- entry count and char usage bar
- parsed entries

The built-in selector changes only the two file cards. Provider and session views follow the active host profile. Dashboard and Desktop list profiles using the host's own profile list. Appearance in that list does not grant access: reads of a named profile require host support for profile-scoped plugin REST on the current backend and consent from the target profile. The selector does not switch Desktop connections. Each card shows the returned file path and character limit; a failed or stale response does not replace the selected profile's files. Use Refresh to reload both the list and the files.

Session search section:

- explicit query box for previous Hermes sessions
- optional session type/source filter
- results in the selected order (newest first by default) with snippets and short message context
- no automatic search on page load and no memory writes

Holographic memory section, displayed only when the `holographic` view is selected:

- DB existence
- whether the view is selected, and the wrapper name when it is shown through an alias
- total facts
- facts shown after filters
- entity count
- memory bank count
- filters for search, category, min trust, and limit; click `Apply / refresh` to run them
- fact cards with category, trust score, counters, content, tags, timestamps

Mem0 memory section, displayed when the `mem0` view is selected:

- whether the view is selected, and the wrapper name when it is shown through an alias
- whether an API key is present and configured `user_id` and `agent_id`
- memories returned by `get_all()` or `search()` after clicking `Apply / refresh` button
- memory cards with score, user/agent scope, content, timestamps, and metadata

Honcho memory section, displayed when the `honcho` view is selected:

- whether the view is selected, and the wrapper name when it is shown through an alias
- resolved host, workspace, user peer, AI peer, recall mode, and session strategy
- whether an API key or self-hosted/base URL is configured, without exposing secrets
- user and AI peer cards
- user and AI representations
- conclusions returned for user and AI peers
- context search after clicking `Apply / refresh` button

Mnemosyne memory section, displayed when the `mnemosyne` view is selected:

- whether the view is selected, and the wrapper name when it is shown through an alias
- local data directory and SQLite DB path
- table counts for episodic memory, Memoria facts/instructions/preferences/timelines, gists, triples, and vector row indexes
- memory and fact cards from the local SQLite store, with search and limit filters
- explicit `Recall` query button for ranked memory retrieval through Hermes' Mnemosyne provider
- explicit `Preview inject` button for the exact prefetch/auto-inject context returned by the provider
- no remember/sleep/update/forget/import/export endpoint

Hindsight memory section, displayed when the `hindsight` view is selected:

- whether the view is selected, and the wrapper name when it is shown through an alias
- resolved mode, bank, budget, memory mode, and auto-retain/auto-recall flags
- whether API/LLM keys are present, without exposing secrets
- explicit `Recall` query button for ranked memory retrieval
- explicit `Reflect` query button for synthesis over memories
- automatically displayed Hindsight contents with a manual reload action for extracted memory units plus retained source documents; documents list their metadata only and load their full text when expanded
- no retain/write endpoint

ByteRover memory section, displayed when the `byterover` view is selected:

- whether the view is selected, and the wrapper name when it is shown through an alias
- whether the `brv` CLI is available
- configured project root and optional search scope
- registered ByteRover locations
- explicit BM25 `Search / refresh` action through `brv search --format json`
- explicit `Run query` action through `brv query --format json`
- no `curate`, `review approve`, version-control, sync, or write endpoints

Graphiti memory section, displayed when the `graphiti` view is selected:

- whether the view is selected, and the wrapper name when it is shown through an alias
- MCP endpoint URL (secrets redacted), `group_id`, and whether the MCP Python SDK is available
- recent episodes loaded automatically through `get_episodes` (up to the selected limit, max 100 per request), with an optional substring filter and a manual reload action
- explicit semantic search through `search_memory_facts` and `search_nodes`; invalidated/expired facts are tagged so stale edges are recognizable
- no add, delete, clear, community-build, or summary calls

## Graphiti configuration

The view reads the same settings as the `graphiti-mcp-memory` memory provider:

```yaml
memory:
  provider: graphiti-mcp-memory
  graphiti-mcp-memory:
    url: https://graphiti.example.com/mcp
    group_id: shared        # optional; defaults to hermes-<profile>
    timeout: 30           # optional; seconds for a single MCP request
```

`GRAPHITI_API_KEY` (in the active profile's `.env`) is sent as a bearer token when present; it is never returned to the UI. Wrapping providers can show this view through `plugins.hermes-memory-ui.provider_aliases`. The backend needs the MCP Python SDK (`mcp`) in the serving Hermes environment and reaches the endpoint with the standard Streamable HTTP transport. All routes are read-only and call only `get_episodes`, `search_memory_facts`, and `search_nodes`.

The view reads this section directly, like the other provider views; it does not import or execute the provider plugin during `status`/`snapshot` reads. `url` is normalized the way the provider documents: `/mcp` is appended to the URL *path* (and a trailing slash removed) while query parameters and fragments are preserved untouched. `group_id` defaults to the provider's per-profile `hermes-<profile>` namespace. `timeout` applies to interactive view requests only (default 30 s). The Graphiti view participates in `plugins.hermes-memory-ui.provider_aliases` through the same resolution helpers as the other views: it is activated only by `memory.provider: graphiti-mcp-memory` or an explicitly configured wrapper alias (not by the independent `graphiti` provider), and aliases for names that are already supported providers are ignored.

## Holographic DB path resolution

The plugin reads the DB path from:

```yaml
plugins:
  hermes-memory-store:
    db_path: ...
```

If not configured, it falls back to:

```text
$HERMES_HOME/memory_store.db
```

`$HERMES_HOME`, `${HERMES_HOME}`, and `~` are expanded.

The SQLite connection is opened in read-only mode using `mode=ro`.

## Mem0 configuration

Mem0 support follows Hermes' bundled `mem0` memory provider convention:

- put secrets in `$HERMES_HOME/.env`, especially `MEM0_API_KEY`
- put non-secret Mem0 scope/config in `$HERMES_HOME/mem0.json`

Example `$HERMES_HOME/.env`:

```bash
MEM0_API_KEY=your-key
```

Example `$HERMES_HOME/mem0.json`:

```json
{
  "user_id": "hermes-user",
  "agent_id": "hermes",
  "rerank": true
}
```

Environment values also supported by Hermes' provider:

- `MEM0_API_KEY`
- `MEM0_USER_ID`
- `MEM0_AGENT_ID`
- `MEM0_RERANK`

`mem0.json` may technically override these values if fields are present, matching Hermes' provider behavior, but keeping `api_key` in `.env` is the recommended safer layout. The API key is only used server-side to instantiate `mem0.MemoryClient`; it is never returned in plugin responses.
The plugin performs read-only calls:

- `client.get_all(filters={"user_id": ...})` when no search query is provided
- `client.search(query=..., filters={"user_id": ...}, rerank=..., top_k=...)` when search is provided

## Honcho configuration

Honcho support follows Hermes' bundled `honcho` memory provider convention and reuses Hermes' provider helpers for config resolution and client creation. Supported config locations are resolved by Hermes, including:

- `$HERMES_HOME/honcho.json`
- `~/.hermes/honcho.json`
- `~/.honcho/config.json`
- environment variables such as `HONCHO_API_KEY`, `HONCHO_BASE_URL`, and `HONCHO_ENVIRONMENT`

This fallback order is intentional in Hermes' Honcho provider contract. For named profiles, Hermes derives a profile-specific Honcho host key and selects its matching host block; the UI mirrors that resolution instead of imposing different path rules. A profile-local `$HERMES_HOME/honcho.json` still has highest priority.

Honcho is a workspace/peer/session memory system rather than a flat memory list. The UI therefore shows peer cards, representations, conclusions, and context search rather than claiming a complete list of all memories. The API key is only used server-side through Hermes' Honcho provider helpers; it is never returned in plugin responses.

The plugin performs read-only calls such as:

- `HonchoClientConfig.from_global_config()` and `get_honcho_client(...)`
- `client.peer(...)` for user and AI peers
- `peer.context(target=..., search_query=..., search_top_k=...)`
- `peer.representation(...)` or peer card fallbacks when needed
- `peer.conclusions_of(target).list(...)`

It does not call Honcho dialectic reasoning (`peer.chat()` / `honcho_reasoning`) automatically from page load or `/snapshot`.

## Mnemosyne configuration

Mnemosyne support follows Hermes' Mnemosyne memory provider convention. The plugin reads non-secret state from:

- `memory.provider: mnemosyne` in `$HERMES_HOME/config.yaml`
- `$HERMES_HOME/mnemosyne/data/mnemosyne.db` by default
- optional `memory.mnemosyne.data_dir` / `memory.mnemosyne.db_path`
- optional environment variables such as `MNEMOSYNE_DATA_DIR`, `MNEMOSYNE_DB_PATH`, `MNEMOSYNE_PREFETCH_CONTENT_CHARS`, and `MNEMOSYNE_AUTO_SLEEP_ENABLED`

The SQLite connection is opened in read-only mode using `mode=ro`. The backend reads ordinary text tables such as `episodic_memory`, `memoria_facts`, `memoria_instructions`, `memoria_preferences`, `memoria_timelines`, `gists`, and `triples`. It deliberately does not query sqlite-vec virtual tables directly; it only counts their rowid side tables when present so the UI works without loading sqlite-vec into the serving Hermes process.

The plugin performs query-only provider calls:

- `MnemosyneMemoryProvider.initialize(...)`
- `provider.handle_tool_call("mnemosyne_recall", ...)` for explicit recall
- `provider.prefetch(...)` for injected-context preview

It does not expose `mnemosyne_remember`, `mnemosyne_sleep`, `mnemosyne_update`, `mnemosyne_forget`, `mnemosyne_import`, or any other write/maintenance tool.

## Wrapped memory providers

If `memory.provider` names a provider that wraps one of the supported providers (for example, a filtering or redacting wrapper that registers under its own name), map it to the provider it wraps so its view is shown:

```yaml
plugins:
  hermes-memory-ui:
    provider_aliases:
      my-wrapped-hindsight: hindsight
```

Only this plugin reads `provider_aliases`; Hermes still loads the provider named in `memory.provider`, and `/status` still reports that name as `memory_provider`. The target must be one of `holographic`, `mem0`, `honcho`, `mnemosyne`, `hindsight`, `byterover`, or `graphiti`; other entries are ignored. The Graphiti view is backed by the `graphiti-mcp-memory` provider (targeting either `graphiti` or `graphiti-mcp-memory` works), and the catalog's independent `graphiti` provider is a different provider: `memory.provider: graphiti` does not activate the view unless explicitly mapped through `provider_aliases`. A supported provider name always shows its own view, so an alias whose key is a supported name (for example `mem0: hindsight`) is ignored.

The mapped view is a view of the wrapped provider, not of the active provider:

- It reads the wrapped provider's configuration and data directly, so filters, redaction, or other changes the wrapper applies are not applied to what the plugin shows.
- The UI labels it "shown via `<wrapper>`" rather than as the active provider. `/snapshot` and `/status` mark it with `provider_configured: true` and set `provider_mapped_from` to the wrapper name (`null` when no alias was used).
- For Hindsight, opening the view automatically fetches bank contents, and in `local_embedded` mode a refused loopback connection can start the local daemon (see [Hindsight configuration](#hindsight-configuration)). This happens even though Hermes loads the wrapper rather than Hindsight.

## Hindsight configuration

Hindsight support uses the active Hermes `hindsight` memory provider, whether installed from the catalog or bundled by an older host. The plugin reads configuration from the active Hermes profile:

- `$HERMES_HOME/hindsight/config.json`
- environment variables such as `HINDSIGHT_MODE`, `HINDSIGHT_API_URL`, `HINDSIGHT_DAEMON_URL`, `HINDSIGHT_BANK_ID`, and `HINDSIGHT_BUDGET`

The daemon/API endpoint is resolved with this precedence:

```text
hindsight/config.json api_url > scoped HINDSIGHT_API_URL > scoped HINDSIGHT_DAEMON_URL > mode default
```

For `local_embedded` (also selected by the `local` alias), the mode default is the optional `hindsight_embed` SDK's `get_embed_manager().get_url(profile)`, using the configured profile name or `hermes`. This resolves the named profile's port from SDK configuration, metadata, or allocation; a named profile may use a port other than 8888. If the SDK is unavailable or its lookup fails, the plugin reads `HINDSIGHT_API_PORT` from `~/.hindsight/profiles/<profile>.env` for a safe profile name and valid port, then falls back to `http://localhost:8888`. The env fallback cannot recover a port after an env rewrite removes that key; the SDK remains authoritative when available. It does not guarantee preservation of a deleted custom port. `local_external` defaults to `http://localhost:8888`, and `cloud` defaults to the Hindsight Cloud URL. Explicit endpoint overrides skip SDK and profile env discovery in every mode.

Endpoint discovery does not start or stop a daemon, initialize the provider, or call its API. The SDK manager constructor may create `~/.hindsight/profiles` while resolving the URL. A remote endpoint, for example `HINDSIGHT_DAEMON_URL=http://192.168.42.20:8888`, is used as configured and does not trigger local daemon startup.

Opening the Hindsight section automatically loads its contents. If a local embedded loopback connection is refused, reset, or disconnected, that read path may run `hindsight-embed daemon start` and retry once with a fresh client. Each attempt closes its client. Authentication, validation, and normal HTTP errors are not retried. Remote, `local_external`, and `cloud` endpoints never start a daemon. "Read-only" means the plugin exposes no memory mutation operation; local process startup can still occur during a contents read.

When local daemon startup is needed, the plugin resolves `hindsight-embed` from `PATH`, the current Python environment, Hermes' bundled venv under `$HERMES_HOME/hermes-agent/venv/bin`, the default `~/.hermes/hermes-agent/venv/bin`, or `~/.local/bin`. If the binary cannot be found, the error includes safe diagnostics for `PATH`, `sys.executable`, and checked paths.

Secrets such as `HINDSIGHT_API_KEY` and `HINDSIGHT_LLM_API_KEY` are only detected as boolean `*_present` flags and are never returned in plugin responses. Hindsight is query-oriented rather than a complete list API, so the interfaces only call recall/reflect after the user clicks a button. `/snapshot` includes status/config only; the interfaces may separately load the read-only `/hindsight/contents` view on page mount.

Recall and reflect resolve Hermes' installed Hindsight provider through the host provider resolver, with a bundled import fallback for older hosts that lack that resolver. Contents use the official `hindsight_client` SDK. The calls are:

- `HindsightMemoryProvider.initialize(...)`
- `client.arecall(...)` for explicit recall
- `client.areflect(...)` for explicit reflection
- `Hindsight(...).memory.list_memories(...)` for visible memory units
- `Hindsight(...).documents.list_documents(...)` for retained source document metadata, including server-side search
- `Hindsight(...).documents.get_document(...)` for the full text of one document, only when its row is expanded
- `Hindsight(...).banks.get_agent_stats(...)` for bank counts/status

Recall and reflect show only native Hindsight results. Retained source documents are displayed separately in the contents view; they are not used as a fallback for recall or reflect.

It does not expose `hindsight_retain` or any write UI.

## ByteRover configuration

Since Hermes Agent v0.23.6, the ByteRover memory provider is an [unsupported Hermes Labs plugin](https://hermes-agent.nousresearch.com/docs/user-guide/features/memory-providers#byterover-and-retaindb-hermes-labs), not bundled with Hermes. Memory UI does not load that provider. It runs the separately installed `brv` CLI on the machine serving the plugin API. By default, it looks for `brv` on that process's `PATH`. If it is not there, set `brv_path` or `BRV_PATH` to the executable's absolute path.

Set `project_root` to an existing project directory. To view the Hermes provider's existing tree, point it at `$HERMES_HOME/byterover` in the profile you want to inspect. Memory UI expands `$HERMES_HOME` to that profile's home but does not choose this directory automatically. If you already point to another ByteRover project, keep that path.

Example `$HERMES_HOME/byterover.json` for the Hermes provider's tree:

```json
{
  "brv_path": "brv",
  "project_root": "$HERMES_HOME/byterover",
  "query_timeout": 60
}
```

You can also configure these settings under `plugins.hermes-memory-ui.byterover` in Hermes config or use these environment variables:

- `BRV_PATH`
- `BYTEROVER_PROJECT_ROOT`
- `BYTEROVER_SEARCH_SCOPE`
- `BYTEROVER_QUERY_TIMEOUT`

The plugin runs these inspection/query commands from `project_root`. It does not launch `brv` if the directory is missing or invalid:

- `brv locations --format json`
- `brv status --format json`
- `brv search QUERY --format json --limit N [--scope ...]`
- `brv query QUERY --format json` only after the user clicks `Run query`

`brv locations` lists registered projects from ByteRover's own registry, not just projects in the selected Hermes profile. Connecting to the ByteRover daemon can register a project even when the requested command only reads data.

The query timeout controls how long the backend waits for the ByteRover subprocess; it is not passed as a `brv` CLI option.

It does not expose `brv curate`, `brv review approve`, version-control, push/pull, sync, or other mutation commands.

## API documentation

Backend routes, query parameters, and `curl` examples are documented in [README-API.md](README-API.md).

## Security notes

The plugin displays memory content. Treat this as private data.

Hermes plugin API routes are intended for trusted Dashboard or Desktop clients. Do not expose the serving dashboard or gateway publicly with untrusted plugins installed unless you understand the risk.

This plugin does not expose mutation endpoints, but it can reveal personal preferences, environment details, project facts, and other durable context stored in memory.

## Design decisions

### Why read-only first?

Memory writes are semantically loaded:

- Built-in memory has limits, delimiter parsing, locking, duplicate handling, and prompt-injection scanning.
- Holographic facts maintain FTS indexes, entity links, HRR vectors, trust scores, and memory banks.
- Mnemosyne maintains embeddings, Memoria-derived structured tables, graph rows, sleep/consolidation flows, and provider-level recall semantics.
- Built-in `memory(add)` may mirror into holographic memory, but `replace`, `remove`, and direct file edits do not reliably mirror.

An interface that writes directly to files or SQLite can silently corrupt memory semantics.

### Why plugin backend instead of direct browser access?

The Dashboard browser and Desktop renderer cannot and should not read local files or SQLite directly. Hermes mounts `dashboard/plugin_api.py` separately from the SDK declaration in `__init__.py`. The backend resolves services for each authorized request and exposes the same read-only JSON API to both clients.

## Potential roadmap

Plugin extensions to consider (**feel free to contribute!**):

1. Safer mutation endpoints
   - built-in add/replace/remove via `tools.memory_tool.MemoryStore`
   - holographic add/update/remove via `plugins.memory.holographic.store.MemoryStore`
   - explicit warnings around mirroring and conflict semantics

2. Adapter abstraction
   - `BuiltinAdapter`
   - `HolographicAdapter`
   - `Mem0Adapter`
   - `HonchoAdapter`
   - `HindsightAdapter`
   - `MnemosyneAdapter`
   - `ByteroverAdapter`

3. Diff and hygiene tools
   - find duplicates
   - compare built-in entries mirrored to holographic facts
   - identify stale/low-trust facts
   - identify facts with no entities

4. Export
   - JSON export
   - Markdown export
   - redacted export for sharing/debugging

5. Better search
   - FTS5 query mode for holographic facts
   - entity filter
   - tag filter
   - date ranges

6. Optional surface integrations
   - small Dashboard memory usage widget in `config:top`
   - Desktop status-bar memory usage indicator
   - warning badge when built-in memory is near char limit

## Troubleshooting

### The Dashboard Memory tab does not appear

Check plugin discovery:

```bash
curl http://127.0.0.1:9119/api/dashboard/plugins | jq
```

Force rescan:

```bash
curl http://127.0.0.1:9119/api/dashboard/plugins/rescan
```

Verify the file exists:

```bash
test -f ~/.hermes/plugins/hermes-memory-ui/dashboard/manifest.json && echo ok
```

### Backend endpoint returns 404

Confirm that `hermes-memory-ui` is present in `plugins.enabled`. Backend routes are mounted at process startup, so restart `hermes dashboard` for the Dashboard interface or the Hermes gateway used by Desktop.

### The Desktop Memory page does not appear

Check that `$HERMES_HOME/desktop-plugins/hermes-memory-ui/plugin.js` exists and that the folder name matches the exported plugin ID, then open `Settings → Plugins` and enable `Hermes Memory UI`. If needed, run `Reload desktop plugins` from the command palette and inspect `hermes logs gui -f`.

### Holographic section says DB missing

Check whether the DB exists:

```bash
test -f ~/.hermes/memory_store.db && echo exists
```

If you configured a custom path, inspect:

```bash
hermes config
```

Look for:

```yaml
plugins:
  hermes-memory-store:
    db_path: ...
```

### Browser console says SDK is undefined

The plugin script is loading before or outside the Hermes dashboard plugin runtime, or the dashboard crashed earlier. Refresh the dashboard and inspect browser devtools console/network.

## Current limitations

- Read-only only.
- Holographic search uses simple SQL `LIKE`, not FTS5 query syntax yet.
- Mem0 API mode depends on the `mem0ai` package being installed in the serving Hermes environment and a configured Mem0 API key.
- Local `mem0.Memory` stores are not supported; this plugin mirrors Hermes' current cloud/API-oriented Mem0 provider.
- Honcho support depends on Hermes' bundled Honcho provider helpers and a configured Honcho API key or base URL.
- Hindsight recall and reflect require an installed Hermes Hindsight provider (catalog or older bundled copy) and a configured Hindsight Cloud/local setup. Contents require `hindsight_client`; embedded endpoint discovery uses `hindsight_embed` when available and has a limited env/default fallback.
- ByteRover requires the `brv` CLI in the serving Hermes environment and an explicit, existing project directory for all CLI operations.
- No pagination yet; use `limit` filter.

## License

MIT License. See [LICENSE](LICENSE).
