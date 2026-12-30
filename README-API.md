# Hermes Memory UI API

Shared backend API reference for the [Hermes Memory UI Plugin](README.md).

The API is intended for the plugin's Hermes Dashboard and Hermes Desktop interfaces. All exposed operations are read-only or query-only; the plugin does not expose memory mutation endpoints.

## Base route

Hermes mounts this plugin under:

```text
/api/plugins/hermes-memory-ui/
```

Plugin backend routes are mounted when the serving Hermes process starts. If a route returns 404 immediately after installing or updating the plugin, restart the dashboard or gateway used by the active interface.

Dashboard calls these routes through its authenticated API client. Desktop uses profile-aware, namespace-relative calls such as `ctx.rest('/snapshot')`; Desktop plugin code should not hard-code the base route.

## Profile scope

On hosts that support profile-scoped plugin REST, Hermes consumes the optional `profile` query parameter and applies its authentication, plugin enablement and profile routing before the handler reads any data. The plugin does not switch the profile itself. Its provider and session views use the active host selection; a named request whose profile does not match the home provided by Hermes fails rather than reading the launch profile's data.

Profile routing does not override provider-side sharing. Profiles configured with the same remote account and scope identifiers (for example a Mem0 user, Honcho workspace/peers, or Hindsight bank) share that provider data by design.

## Disabled providers

`provider_configured` indicates selection, not availability. On hosts with `plugins.memory.memory_provider_turned_off`, the backend checks both the configured wrapper (if any) and the underlying provider in the selected profile. A disabled view returns only `provider_configured`, `provider_mapped_from`, `provider_disabled: true` and an `error`, including in `/status`, `/snapshot` and direct provider requests. No provider data is read. Older hosts retain their previous behavior (`provider_disabled: false`).

## Available endpoints

### GET `/status`

Returns plugin status, active Hermes home, configured memory provider, built-in memory paths, holographic DB path, Mem0 configuration status, Honcho configuration status, Mnemosyne configuration status, Hindsight configuration status, ByteRover CLI/configuration status, and Graphiti MCP endpoint/group configuration status.

Example:

```bash
curl http://127.0.0.1:9119/api/plugins/hermes-memory-ui/status | jq
```

### GET `/builtin`

Returns parsed built-in memory stores:

- `memory` from `$HERMES_HOME/memories/MEMORY.md`
- `user` from `$HERMES_HOME/memories/USER.md`

The backend reads each store through the profile's `Services.curated_memory` and splits entries on the SDK delimiter. If Hermes returns empty content (including when built-in memory is disabled), the backend does not bypass that decision by reading the file directly.

The response includes entry count, char count, configured/default char limits, usage percentage, file path, and modified timestamp.

To inspect another profile on the same backend, use `/builtin?profile=<name>`. Hermes authorizes that request for the target profile and checks that the target permits this plugin. A host profile listing is discovery only, not evidence of consent. The legacy `memory_profile` parameter rejects a named selection with HTTP 400 instead of silently showing the active profile.

### GET `/session-search`

Runs an explicit read-only search over previous Hermes sessions. Unfiltered queries use Hermes' `session_search` tool. Source-filtered queries use the persistence reader for filtering before the limit, sorting and message windows, and the SDK for session metadata. This endpoint is not called from `/snapshot` or page load; the UI calls it only after the user submits a query.

Query parameters:

- `query`: required search query
- `limit`: 1-10, default 3
- `sort`: `newest` or `oldest`, default `newest`
- `source`: optional exact source/type filter, e.g. `cli`, `telegram`, `cron`, `discord`, `web`, or `api-server` (`api` is accepted as an alias)

Example:

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/session-search?query=dashboard&limit=3&sort=newest' | jq
```

### GET `/holographic`

Returns facts from holographic SQLite memory.

Query parameters:

- `limit`: 1-2000, default 500
- `category`: optional category filter, e.g. `user_pref`, `project`, `tool`, `general`
- `min_trust`: 0.0-1.0, default 0.0
- `search`: optional substring search over `content` and `tags`

Example:

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/holographic?limit=100&min_trust=0.3' | jq
```

### GET `/mem0`

Returns read-only memories from the Mem0 Platform API.

Query parameters:

- `limit`: 1-2000, default 500
- `search`: optional search query; uses Mem0 semantic search

Example:

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/mem0?limit=100&search=dashboard' | jq
```

### GET `/honcho`

Returns read-only Honcho provider state, user/AI peer cards, representations, conclusions, and optional context search.

Query parameters:

- `limit`: 1-100, default 50
- `search`: optional context search query

Example:

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/honcho?limit=25&search=dashboard' | jq
```

### GET `/mnemosyne`

Returns Mnemosyne provider status plus read-only local store contents.

### GET `/mnemosyne/contents`

Lists Mnemosyne local SQLite memory and fact rows. This is read-only.

Query parameters:

- `search`: optional text filter applied to visible memory/fact text and metadata columns
- `limit`: optional, defaults to 25, capped at 100

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/mnemosyne/contents?search=dashboard&limit=25' | jq
```

### GET `/mnemosyne/recall`

Runs explicit Mnemosyne recall through the Hermes provider.

Query parameters:

- `query`: required query string
- `limit`: 1-100, default 25
- `temporal_weight`: 0.0-1.0, default 0.2

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/mnemosyne/recall?query=dashboard&limit=25&temporal_weight=0.2' | jq
```

### GET `/mnemosyne/prefetch`

Returns the injected-context preview generated by Mnemosyne prefetch.

Query parameters:

- `query`: required query string

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/mnemosyne/prefetch?query=dashboard' | jq
```

### GET `/byterover`

Returns read-only ByteRover CLI status, registered locations, and optional BM25 search results.

No ByteRover subprocess is launched without an existing directory configured as `project_root`; `project_exists` reports whether that path is a directory. `locations` comes from the ByteRover registry and is not filtered by Hermes profile.

Query parameters:

- `limit`: 1-50, default 10
- `search`: optional search query; uses `brv search --format json`

Example:

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/byterover?limit=10&search=dashboard' | jq
```

### GET `/byterover/query`

Runs explicit ByteRover query/synthesis. This may invoke ByteRover's configured model; it is never called automatically on page load.

Query parameters:

- `query`: required question string
- `timeout`: 1-300 seconds, default 60; controls the backend subprocess deadline and is not forwarded as a `brv` CLI option

Example:

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/byterover/query?query=dashboard&timeout=60' | jq
```

### GET `/hindsight`

Returns Hindsight provider status/config only. It does not run recall, reflect, or daemon startup. Embedded endpoint discovery may construct the optional SDK manager, which can create `~/.hindsight/profiles`.

### GET `/hindsight/contents`

Lists Hindsight memory units and retained source documents through the official `hindsight_client` SDK. It does not mutate memory. For a local embedded loopback transport failure, it may start the daemon and retry once. The UI loads it for the Hindsight section and also provides a manual `Refresh contents` action.

Documents are returned as metadata only: `text` is empty, `text_loaded` is `false`, and `metadata` carries `text_length`, `memory_unit_count`, timestamps, tags, and `matched_fields`. Retained conversations can be very large, so the full text is not fetched here; use `/hindsight/document` when a document is expanded.

Query parameters:

- `search`: optional text filter. Memory units are filtered by the Hindsight `list_memories` search. Documents are filtered by the server's `list_documents` search, which matches document IDs and, on Hindsight 1.1 or newer, the full document text (not just a preview). `metadata.matched_fields` reports what matched. Older servers match document IDs only.
- `limit`: optional, defaults to 25, capped at 100

### GET `/hindsight/document`

Loads the full text of one retained source document through `get_document`. It does not mutate memory. The UI calls it only when a document row is expanded.

Query parameters:

- `document_id`: required document ID (passed as a query parameter because IDs may contain `/`)

The response has the usual Hindsight status fields plus `document`, which has the same shape as a `/hindsight/contents` document with `text` filled in and `text_loaded: true`, or `null` with `error` set. Hermes retains whole chats as a JSON list of `{role, content, timestamp}` messages; when the text parses that way, `messages` holds them (otherwise it is `[]`) so the UI can show a transcript instead of raw JSON.

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/hindsight/contents?search=dashboard&limit=25' | jq
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/hindsight/document?document_id=my-session' | jq
```

### GET `/hindsight/recall`

Runs explicit Hindsight recall.

Query parameters:

- `query`: required query string
- `limit`: 1-100, default 25

Example:

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/hindsight/recall?query=dashboard&limit=25' | jq
```

### GET `/hindsight/reflect`

Runs explicit Hindsight reflect/synthesis.

Query parameters:

- `query`: required query string

Example:

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/hindsight/reflect?query=dashboard' | jq
```

### GET `/graphiti`

Returns read-only Graphiti provider status plus recent episodes from the configured Graphiti MCP server (`get_episodes`). The endpoint URL comes from `memory.graphiti-mcp-memory.url` (read directly from config; the `/mcp` suffix is added to the URL path while query/fragment are preserved), the group from `memory.graphiti-mcp-memory.group_id` (default `hermes-<profile>`), and the optional bearer token from `GRAPHITI_API_KEY`. No mutating Graphiti tool is ever called.

Query parameters:

- `limit`: 1-100, default 25; the backend requests one extra episode to report `has_more`
- `search`: optional case-insensitive substring filter applied to the fetched episodes (name, content, and source metadata)

The response includes `episodes` (normalized with `id`, `type`, `title`, `content`, `created_at`, `metadata`), `episode_count`, `has_more`, and Graphiti configuration fields (`url` with secrets redacted, `group_id`, `mcp_available`, `provider_configured`, `provider_mapped_from`).

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/graphiti?limit=25&search=Graphiti' | jq
```

### GET `/graphiti/search`

Runs explicit semantic search through the Graphiti MCP server: `search_memory_facts` and `search_nodes`.

Query parameters:

- `query`: required search string
- `limit`: 1-100, default 25 (maximum facts and nodes requested)

The response includes `facts` (normalized entity edges with `tags` such as `invalid`/`expired` when the edge is no longer current) and `nodes` (entity summaries with labels as tags). A partial failure in one of the two calls is reported in `error` while the other result is still returned.

```bash
curl 'http://127.0.0.1:9119/api/plugins/hermes-memory-ui/graphiti/search?query=Graphiti&limit=25' | jq
```

### GET `/snapshot`

Combined payload used by the UI. Accepts the same query parameters as `/holographic`; `limit` and `search` are also applied to Mem0, Honcho, Mnemosyne, and ByteRover, with Honcho and Mnemosyne internally capped at 100 and ByteRover capped at 50. Hindsight and Graphiti in `/snapshot` are status/config only and do not call their backends.

```bash
curl http://127.0.0.1:9119/api/plugins/hermes-memory-ui/snapshot | jq
```
