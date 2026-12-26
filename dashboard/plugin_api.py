"""Hermes Memory UI shared Dashboard and Desktop plugin backend.

Mounted by Hermes at /api/plugins/hermes-memory-ui/.

Read-only inspection covers built-in memory files, holographic memory, Mem0,
Honcho, Mnemosyne, Hindsight, ByteRover, and Graphiti (via its MCP server) provider state. No mutation
endpoints are exposed intentionally. Memory writes should go through Hermes'
memory/fact_store tools or provider classes so validation, locking, FTS/HRR
maintenance, and provider-specific semantics are preserved.
"""
from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from contextlib import closing
from contextvars import copy_context
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from fastapi import APIRouter, Depends, HTTPException, Query
except Exception:  # Allows local syntax/import tests outside the dashboard.
    class APIRouter:  # type: ignore
        def __init__(self, *_args, **_kwargs):
            pass

        def get(self, *_args, **_kwargs):
            return lambda fn: fn

    def Depends(dependency=None, **_kwargs):  # type: ignore
        return dependency

    class HTTPException(Exception):  # type: ignore
        def __init__(self, status_code: int, detail: str):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    def Query(default=None, **_kwargs):  # type: ignore
        return default

async def _check_routed_profile(profile: Optional[str] = Query(None)):
    """Reject a named request if an older host did not bind it to that profile."""
    requested = (profile or "").strip()
    if not requested or requested.lower() == "current":
        return
    try:
        from hermes_constants import profile_name_for_home
    except ImportError as exc:
        raise HTTPException(status_code=501, detail="Profile routing is unavailable on this Hermes host.") from exc
    if profile_name_for_home(_hermes_home()) != requested:
        raise HTTPException(status_code=501, detail="Hermes did not route this request to the selected profile.")


router = APIRouter(dependencies=[Depends(_check_routed_profile)])


PLUGIN_VERSION = "0.8.1"
ENTRY_DELIMITER = "\n§\n"
DEFAULT_MEMORY_LIMIT = 2200
DEFAULT_USER_LIMIT = 1375
DEFAULT_FACT_LIMIT = 500
MAX_FACT_LIMIT = 2000
DEFAULT_MEM0_LIMIT = 500
MAX_MEM0_LIMIT = 2000
DEFAULT_HONCHO_LIMIT = 50
MAX_HONCHO_LIMIT = 100
DEFAULT_HINDSIGHT_LIMIT = 25
MAX_HINDSIGHT_LIMIT = 100
DEFAULT_MNEMOSYNE_LIMIT = 25
MAX_MNEMOSYNE_LIMIT = 100
DEFAULT_BYTEROVER_LIMIT = 10
MAX_BYTEROVER_LIMIT = 50
DEFAULT_BYTEROVER_QUERY_TIMEOUT = 60
DEFAULT_GRAPHITI_LIMIT = 25
MAX_GRAPHITI_LIMIT = 100
GRAPHITI_PROVIDER_NAME = "graphiti-mcp-memory"
GRAPHITI_API_KEY_ENV = "GRAPHITI_API_KEY"
GRAPHITI_DEFAULT_TIMEOUT = 30.0
DEFAULT_SESSION_SEARCH_LIMIT = 3
MAX_SESSION_SEARCH_LIMIT = 10
SESSION_SEARCH_SCAN_LIMIT = 50
SESSION_SOURCE_ALIASES = {
    "api": "api-server",
    "api-server": "api-server",
    "cli": "cli",
    "telegram": "telegram",
    "cron": "cron",
    "discord": "discord",
    "web": "web",
}
HINDSIGHT_DEFAULT_CLOUD_URL = "https://api.hindsight.vectorize.io"
HINDSIGHT_DEFAULT_LOCAL_URL = "http://localhost:8888"
VALID_HINDSIGHT_BUDGETS = {"low", "mid", "high"}
REDACTED = "[REDACTED]"
SECRET_QUERY_KEYS = {
    "access_token",
    "apikey",
    "api_key",
    "auth",
    "authorization",
    "bearer",
    "client_secret",
    "key",
    "password",
    "secret",
    "token",
}


def _is_secret_query_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
    return normalized in SECRET_QUERY_KEYS or any(
        part in SECRET_QUERY_KEYS for part in normalized.split("_")
    )


def _redact_url(value: str) -> str:
    """Redact URL userinfo and secret-looking query values before returning JSON."""
    try:
        parsed = urllib.parse.urlsplit(value)
    except Exception:
        return value
    if not parsed.scheme or not parsed.netloc:
        return value

    netloc = parsed.netloc
    if parsed.username is not None or parsed.password is not None:
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port is not None else ""
        netloc = f"{REDACTED}@{host}{port}"

    query_parts = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    redacted_query = urllib.parse.urlencode([
        (key, REDACTED if _is_secret_query_key(key) else value)
        for key, value in query_parts
    ]).replace("%5BREDACTED%5D", REDACTED)
    return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, redacted_query, parsed.fragment))


def _safe_error(exc: BaseException | str) -> str:
    """Return an error string safe for dashboard JSON responses."""
    text = str(exc)
    text = re.sub(r"https?://[^\s'\"<>]+", lambda match: _redact_url(match.group(0)), text)
    text = re.sub(r"(?i)\bBearer\s+[^\s,;]+", f"Bearer {REDACTED}", text)
    text = re.sub(
        r"(?i)\b(api[_-]?key|access[_-]?token|token|secret|password|authorization)\s*[:=]\s*[^\s,;&]+",
        lambda match: f"{match.group(1)}={REDACTED}",
        text,
    )
    return text


def _hermes_home() -> Path:
    """Return active Hermes home, respecting profiles when available."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home()).expanduser()
    except Exception:
        return Path(os.environ.get("HERMES_HOME", "~/.hermes")).expanduser()


def _read_yaml(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        try:
            import yaml
        except ImportError:
            # Newer Hermes runtimes provide their own YAML parser.
            import hermes_yaml as yaml
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8")) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load_simple_env_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not path.exists():
        return values
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            text = line.strip()
            if text.startswith("export "):
                text = text[7:].strip()
            if not text or text.startswith("#") or "=" not in text:
                continue
            key, value = text.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    except Exception:
        return {}
    return values


def _env_value(key: str, default: str = "") -> str:
    """Read an env-style value from the active profile's secret scope.

    ``os.environ`` belongs to the dashboard's launch profile and must never
    win while a request is routed to another profile. Hermes' secret resolver
    is context-local and includes the selected profile's ``.env`` and external
    secret sources. The local parser is retained only for compatibility with
    older, single-profile Hermes releases that lack that resolver.
    """
    try:
        from agent.secret_scope import get_secret
    except ImportError:
        value = os.environ.get(key)
        if value not in (None, ""):
            return str(value)
        file_env = _load_simple_env_file(_hermes_home() / ".env")
        return file_env.get(key, default)
    value = get_secret(key, None)
    return default if value in (None, "") else str(value)


def _profile_child_env() -> Dict[str, str]:
    """Build a credential-bearing child environment for the active profile.

    Current Hermes scrubs the launch profile and overlays only the selected
    profile's credentials. The fallback supports older single-profile hosts;
    explicit cross-profile requests are already refused by the dependency on
    those versions.
    """
    try:
        from tools.environments.local import served_profile_child_env
    except ImportError:
        env = os.environ.copy()
        for key, value in _load_simple_env_file(_hermes_home() / ".env").items():
            env.setdefault(key, value)
        env["HERMES_HOME"] = str(_hermes_home())
        return env
    return served_profile_child_env(
        target_home=_hermes_home(),
        inherit_credentials=True,
    )


def _truthy(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value in (None, ""):
        return default
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off"}
    return bool(value)


def _dig(data: Dict[str, Any], *keys: str, default: Any = None) -> Any:
    cur: Any = data
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur


KNOWN_MEMORY_PROVIDERS = ("holographic", "mem0", "honcho", "mnemosyne", "hindsight", "byterover")

# View names that a provider (directly, through its native provider name, or
# through ``provider_aliases``) can activate. Usually a view name is also the
# provider's registration name. The Graphiti view is different: its provider
# registers as ``graphiti-mcp-memory`` (see NATIVE_PROVIDER_NAMES) and the
# catalog also ships an unrelated ``graphiti`` provider, so the bare name is
# only an alias target and never activates the view by itself.
PROVIDER_VIEWS = KNOWN_MEMORY_PROVIDERS + ("graphiti",)

# Provider registration names whose view has a different name.
NATIVE_PROVIDER_NAMES = {"graphiti-mcp-memory": "graphiti"}


def _memory_provider(config: Dict[str, Any]) -> Optional[str]:
    """Return the memory provider whose view should be shown.

    ``memory.provider`` names the provider Hermes loads. A provider that wraps
    one of the supported providers (for example, a filtering or redacting
    wrapper) registers under its own name, so it would otherwise hide that
    provider's view. ``plugins.hermes-memory-ui.provider_aliases`` maps such a
    name to the supported provider whose view to show, e.g.
    ``{"my-wrapped-hindsight": "hindsight"}``. Only this plugin reads the
    mapping; Hermes still loads the provider named in ``memory.provider``.

    A supported provider name always shows its own view, so an alias is only
    looked up for names without one. Aliases that do not point to a supported
    view are ignored. A provider registered under a view name without being
    that view's provider (for example the independent ``graphiti`` provider)
    activates no view.
    """
    provider = _dig(config, "memory", "provider", default=None)
    if not isinstance(provider, str):
        return provider
    if provider in KNOWN_MEMORY_PROVIDERS:
        return provider
    native_view = NATIVE_PROVIDER_NAMES.get(provider)
    if native_view in PROVIDER_VIEWS:
        return native_view
    aliases = _dig(config, "plugins", "hermes-memory-ui", "provider_aliases", default={})
    if isinstance(aliases, dict):
        target = aliases.get(provider)
        if isinstance(target, str):
            target_view = NATIVE_PROVIDER_NAMES.get(target.strip(), target.strip().lower())
            if target_view in PROVIDER_VIEWS:
                return target_view
    if provider in PROVIDER_VIEWS:
        return None
    return provider


def _provider_mapped_from(config: Dict[str, Any], view: str) -> Optional[str]:
    """Return the configured wrapper name when ``view`` is shown through an alias.

    ``None`` means the view is not shown, or is shown because ``memory.provider``
    names it directly (or through its own native provider name). The UI uses
    this to label an aliased view as shown via the wrapper rather than as the
    active provider.
    """
    provider = _dig(config, "memory", "provider", default=None)
    if isinstance(provider, str) and provider != view and _memory_provider(config) == view:
        if NATIVE_PROVIDER_NAMES.get(provider) == view:
            return None
        return provider
    return None


def _memory_limits(config: Dict[str, Any]) -> Dict[str, int]:
    memory_cfg = config.get("memory", {}) if isinstance(config.get("memory"), dict) else {}
    # Keep a few aliases to survive config key naming changes across Hermes versions.
    memory_limit = (
        memory_cfg.get("memory_char_limit")
        or memory_cfg.get("memory_limit")
        or memory_cfg.get("agent_memory_char_limit")
        or DEFAULT_MEMORY_LIMIT
    )
    user_limit = (
        memory_cfg.get("user_char_limit")
        or memory_cfg.get("user_profile_char_limit")
        or memory_cfg.get("profile_char_limit")
        or DEFAULT_USER_LIMIT
    )
    try:
        memory_limit = int(memory_limit)
    except Exception:
        memory_limit = DEFAULT_MEMORY_LIMIT
    try:
        user_limit = int(user_limit)
    except Exception:
        user_limit = DEFAULT_USER_LIMIT
    return {"memory": memory_limit, "user": user_limit}


def _parse_entries(raw: str) -> List[str]:
    if not raw.strip():
        return []
    return [entry.strip() for entry in raw.split(ENTRY_DELIMITER) if entry.strip()]


def _read_builtin_store(store_id: str, filename: str, label: str, limit: int) -> Dict[str, Any]:
    path = _hermes_home() / "memories" / filename
    try:
        raw = path.read_text(encoding="utf-8") if path.exists() else ""
        entries = _parse_entries(raw)
        char_count = len(ENTRY_DELIMITER.join(entries)) if entries else 0
        stat = path.stat() if path.exists() else None
        return {
            "id": store_id,
            "label": label,
            "filename": filename,
            "path": str(path),
            "exists": path.exists(),
            "entries": entries,
            "entry_count": len(entries),
            "char_count": char_count,
            "char_limit": limit,
            "usage_percent": round((char_count / limit) * 100, 1) if limit else None,
            "modified_at": stat.st_mtime if stat else None,
            "error": None,
        }
    except Exception as exc:
        return {
            "id": store_id,
            "label": label,
            "filename": filename,
            "path": str(path),
            "exists": path.exists(),
            "entries": [],
            "entry_count": 0,
            "char_count": 0,
            "char_limit": limit,
            "usage_percent": 0,
            "modified_at": None,
            "error": _safe_error(exc),
        }


def _builtin_payload(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    limits = _memory_limits(config)
    stores = [
        _read_builtin_store("memory", "MEMORY.md", "Agent memory", limits["memory"]),
        _read_builtin_store("user", "USER.md", "User profile", limits["user"]),
    ]
    return {
        "hermes_home": str(_hermes_home()),
        "stores": stores,
        "total_entries": sum(s["entry_count"] for s in stores),
        "generated_at": time.time(),
    }


def _canonical_session_source(source: str) -> str:
    """Return the canonical Hermes session source for dashboard filter values."""
    if not isinstance(source, str):
        return ""
    stripped_source = source.strip()
    return SESSION_SOURCE_ALIASES.get(stripped_source.casefold(), stripped_source)


def _shape_session_message(message: Dict[str, Any], anchor_id: Optional[int] = None) -> Dict[str, Any]:
    entry = {
        "id": message.get("id"),
        "role": message.get("role"),
        "content": message.get("content"),
        "timestamp": message.get("timestamp"),
    }
    if message.get("tool_name"):
        entry["tool_name"] = message.get("tool_name")
    if message.get("tool_calls"):
        entry["tool_calls"] = message.get("tool_calls")
    if message.get("tool_call_id"):
        entry["tool_call_id"] = message.get("tool_call_id")
    if anchor_id is not None and message.get("id") == anchor_id:
        entry["anchor"] = True
    return {key: value for key, value in entry.items() if value is not None or key == "content"}


def _format_session_timestamp(value: Any) -> str:
    try:
        from tools.session_search_tool import _format_timestamp  # type: ignore

        return _format_timestamp(value)
    except Exception:
        return str(value or "unknown")


def _session_lineage_root(backend: Any, session_id: str) -> str:
    try:
        from tools.session_search_tool import _resolve_to_parent  # type: ignore

        root = _resolve_to_parent(backend, session_id)
        if isinstance(root, tuple):
            root = root[0]
        return root if isinstance(root, str) and root else session_id
    except Exception:
        return session_id


def _anchored_view(store: Any, session_id: str, message_id: Any) -> Dict[str, Any]:
    """The store's anchored view in the dict shape of the old SessionDB.get_anchored_view."""
    view = store.messages.read_anchored_view(session_id, message_id, window=5, bookend=3)

    def rows(records: Any) -> List[Dict[str, Any]]:
        return [
            {
                "id": record.id,
                "role": record.role,
                "content": record.content,
                "timestamp": record.timestamp,
                "tool_name": record.tool_name,
                "tool_calls": list(record.tool_calls),
                "tool_call_id": record.tool_call_id,
            }
            for record in records
        ]

    return {
        "window": rows(view.window),
        "messages_before": view.before,
        "messages_after": view.after,
        "bookend_start": rows(view.bookend_start),
        "bookend_end": rows(view.bookend_end),
    }


def _source_filtered_session_search(query: str, *, source: str, limit: int, sort: str) -> Dict[str, Any]:
    """Run source-aware session search without post-filtering a capped global result set."""
    try:
        from persistence_assembly import open_persistence_reader, profile_scope  # type: ignore
    except ModuleNotFoundError as exc:
        if exc.name != "persistence_assembly":
            raise
        from hermes_state import SessionDB  # type: ignore

        with closing(SessionDB(db_path=_hermes_home() / "state.db", read_only=True)) as db:
            return _search_sessions_by_source(db, query, source=source, limit=limit, sort=sort, legacy=True)
    with open_persistence_reader(profile_scope().profile_dir) as store:
        return _search_sessions_by_source(store, query, source=source, limit=limit, sort=sort)


def _search_sessions_by_source(
    backend: Any, query: str, *, source: str, limit: int, sort: str, legacy: bool = False,
) -> Dict[str, Any]:
    filters = dict(
        query=query,
        source_filter=[source],
        exclude_sources=["tool"],
        role_filter=["user", "assistant"],
        limit=SESSION_SEARCH_SCAN_LIMIT,
        offset=0,
    )
    if legacy:
        raw_results = backend.search_messages(sort=sort, **filters) or []
    else:
        from persistence.conversation.search import SearchSort  # type: ignore

        raw_results = [
            {"id": hit.message_id, "session_id": hit.session_id, "role": hit.role, "snippet": hit.snippet,
             "source": hit.source, "model": hit.model, "session_started": hit.session_started}
            for hit in backend.search.search_messages(
                sort=SearchSort(sort),
                fields=("id", "session_id", "role", "snippet", "source", "model", "session_started"),
                **filters,
            )
        ]
    seen_sessions: Dict[str, Dict[str, Any]] = {}
    for row in raw_results:
        raw_sid = row.get("session_id") or ""
        lineage_root = _session_lineage_root(backend, raw_sid)
        if lineage_root not in seen_sessions:
            seen_sessions[lineage_root] = row
        if len(seen_sessions) >= limit:
            break

    results: List[Dict[str, Any]] = []
    for lineage_root, match_info in seen_sessions.items():
        hit_sid = match_info.get("session_id") or lineage_root
        msg_id = match_info.get("id")
        try:
            view = (
                backend.get_anchored_view(hit_sid, msg_id, window=5, bookend=3) if legacy
                else _anchored_view(backend, hit_sid, msg_id)
            )
        except Exception:
            continue
        try:
            if legacy:
                session_meta = backend.get_session(hit_sid) or {}
            else:
                record = backend.sessions.get(hit_sid)
                session_meta = {
                    "started_at": record.started_at, "source": record.source,
                    "model": record.model, "title": record.title,
                } if record is not None else {}
        except Exception:
            session_meta = {}
        entry: Dict[str, Any] = {
            "session_id": hit_sid,
            "when": _format_session_timestamp(session_meta.get("started_at") or match_info.get("session_started")),
            "source": session_meta.get("source") or match_info.get("source") or source,
            "model": session_meta.get("model") or match_info.get("model") or "unknown",
            "title": session_meta.get("title") or None,
            "matched_role": match_info.get("role"),
            "match_message_id": msg_id,
            "snippet": match_info.get("snippet") or "",
            "bookend_start": [_shape_session_message(message) for message in (view.get("bookend_start") or [])],
            "messages": [_shape_session_message(message, anchor_id=msg_id) for message in (view.get("window") or [])],
            "bookend_end": [_shape_session_message(message) for message in (view.get("bookend_end") or [])],
            "messages_before": view.get("messages_before", 0),
            "messages_after": view.get("messages_after", 0),
        }
        if lineage_root and lineage_root != hit_sid:
            entry["parent_session_id"] = lineage_root
        results.append(entry)

    return {
        "success": True,
        "mode": "discover",
        "query": query,
        "results": results,
        "count": len(results),
        "sessions_searched": len(seen_sessions),
        "raw_matches_scanned": len(raw_results),
    }


def _session_search_payload(
    *,
    query: Optional[str],
    limit: int = DEFAULT_SESSION_SEARCH_LIMIT,
    sort: Optional[str] = "newest",
    source: Optional[str] = None,
) -> Dict[str, Any]:
    """Run Hermes session_search as an explicit read-only dashboard action."""
    query = query.strip() if isinstance(query, str) and query.strip() else ""
    source = _canonical_session_source(source) if isinstance(source, str) and source.strip() else ""
    try:
        limit = int(limit or DEFAULT_SESSION_SEARCH_LIMIT)
    except Exception:
        limit = DEFAULT_SESSION_SEARCH_LIMIT
    limit = max(1, min(limit, MAX_SESSION_SEARCH_LIMIT))
    sort = sort if sort in {"newest", "oldest"} else "newest"

    base: Dict[str, Any] = {
        "id": "session_search",
        "label": "Session search",
        "mode": "read-only/query-only",
        "query": query,
        "source": source,
        "limit": limit,
        "sort": sort,
        "results": [],
        "count": 0,
        "unfiltered_count": 0,
        "error": None,
        "generated_at": time.time(),
    }
    if not query:
        base["error"] = "Query is required for session search."
        return base
    try:
        if source:
            data = _source_filtered_session_search(query, source=source, limit=limit, sort=sort)
        else:
            from tools.session_search_tool import session_search as run_session_search  # type: ignore

            raw = run_session_search(query=query, limit=limit, sort=sort, role_filter="user,assistant")
            data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict):
            base["error"] = "Session search returned an unexpected response."
            return base
        if data.get("success") is False:
            base["error"] = _safe_error(data.get("error") or data.get("message") or "Session search failed.")
            return base
        results = data.get("results") if isinstance(data.get("results"), list) else []
        base["unfiltered_count"] = len(results)
        results = results[:limit]
        base.update({
            "operation": data.get("mode") or "discover",
            "results": results,
            "count": len(results),
            "message": data.get("message") or "",
        })
    except Exception as exc:
        base["error"] = _safe_error(exc)
    return base


def _resolve_holographic_db(config: Dict[str, Any]) -> Path:
    home = _hermes_home()
    db_path = _dig(config, "plugins", "hermes-memory-store", "db_path", default=None)
    if not db_path:
        db_path = str(home / "memory_store.db")
    if isinstance(db_path, str):
        db_path = db_path.replace("$HERMES_HOME", str(home)).replace("${HERMES_HOME}", str(home))
        return Path(db_path).expanduser()
    return home / "memory_store.db"


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    # SQLite URI read-only mode prevents accidental writes from this dashboard plugin.
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _safe_like(text: str) -> str:
    return f"%{text.replace('%', '').replace('_', '')}%"


def _holographic_payload(
    config: Optional[Dict[str, Any]] = None,
    *,
    limit: int = DEFAULT_FACT_LIMIT,
    category: Optional[str] = None,
    min_trust: float = 0.0,
    search: Optional[str] = None,
) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    db_path = _resolve_holographic_db(config)
    provider = _memory_provider(config)
    category = category if isinstance(category, str) and category.strip() else None
    search = search if isinstance(search, str) and search.strip() else None
    try:
        min_trust = float(min_trust or 0.0)
    except Exception:
        min_trust = 0.0
    try:
        limit = int(limit or DEFAULT_FACT_LIMIT)
    except Exception:
        limit = DEFAULT_FACT_LIMIT
    limit = max(1, min(limit, MAX_FACT_LIMIT))

    base: Dict[str, Any] = {
        "id": "holographic",
        "label": "Holographic memory",
        "provider_configured": provider == "holographic",
        "provider_mapped_from": _provider_mapped_from(config, "holographic"),
        "db_path": str(db_path),
        "exists": db_path.exists(),
        "facts": [],
        "fact_count": 0,
        "total_facts": 0,
        "categories": [],
        "entities_count": 0,
        "memory_banks_count": 0,
        "limit": limit,
        "error": None,
        "generated_at": time.time(),
    }

    if not db_path.exists():
        return base

    try:
        with _connect_readonly(db_path) as conn:
            try:
                base["total_facts"] = int(conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0])
            except Exception:
                base["total_facts"] = 0
            try:
                base["entities_count"] = int(conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0])
            except Exception:
                base["entities_count"] = 0
            try:
                base["memory_banks_count"] = int(conn.execute("SELECT COUNT(*) FROM memory_banks").fetchone()[0])
            except Exception:
                base["memory_banks_count"] = 0
            try:
                rows = conn.execute(
                    """
                    SELECT category, COUNT(*) AS count
                    FROM facts
                    GROUP BY category
                    ORDER BY count DESC, category ASC
                    """
                ).fetchall()
                base["categories"] = [{"category": r["category"] or "general", "count": r["count"]} for r in rows]
            except Exception:
                base["categories"] = []

            where = ["trust_score >= ?"]
            params: List[Any] = [float(min_trust or 0.0)]
            if category:
                where.append("category = ?")
                params.append(category)
            if search:
                where.append("(content LIKE ? OR tags LIKE ?)")
                like = _safe_like(search)
                params.extend([like, like])
            params.append(limit)
            sql = f"""
                SELECT fact_id, content, category, tags, trust_score,
                       retrieval_count, helpful_count, created_at, updated_at
                FROM facts
                WHERE {' AND '.join(where)}
                ORDER BY fact_id ASC
                LIMIT ?
            """
            facts = [dict(row) for row in conn.execute(sql, params).fetchall()]
            base["facts"] = facts
            base["fact_count"] = len(facts)
    except Exception as exc:
        base["error"] = _safe_error(exc)

    return base


def _expand_path(value: Optional[str], home: Optional[Path] = None) -> Optional[Path]:
    if not value or not isinstance(value, str):
        return None
    home = home or _hermes_home()
    expanded = value.replace("$HERMES_HOME", str(home)).replace("${HERMES_HOME}", str(home))
    return Path(expanded).expanduser()


def _load_mem0_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Load non-secret Mem0 configuration for read-only dashboard access."""
    home = _hermes_home()
    config_path = home / "mem0.json"
    file_cfg: Dict[str, Any] = {}
    if config_path.exists():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8")) or {}
            file_cfg = data if isinstance(data, dict) else {}
        except Exception:
            file_cfg = {}

    def pick(key: str, env_key: str, default: Any = None) -> Any:
        value = _env_value(env_key, default)
        if key in file_cfg and file_cfg.get(key) not in (None, ""):
            value = file_cfg.get(key)
        return value

    api_key = pick("api_key", "MEM0_API_KEY", "")
    rerank = pick("rerank", "MEM0_RERANK", True)
    if isinstance(rerank, str):
        rerank = rerank.strip().lower() not in {"0", "false", "no", "off"}
    return {
        "config_path": str(config_path),
        "config_exists": config_path.exists(),
        "api_key_present": bool(api_key),
        "user_id": pick("user_id", "MEM0_USER_ID", "hermes-user"),
        "agent_id": pick("agent_id", "MEM0_AGENT_ID", "hermes"),
        "rerank": rerank,
        # Keep the real value private and local to the API call path.
        "_api_key": api_key,
    }


def _unwrap_mem0_results(response: Any) -> List[Any]:
    if isinstance(response, dict):
        results = response.get("results", response.get("memories", []))
        return results if isinstance(results, list) else []
    if isinstance(response, list):
        return response
    return []


def _normalize_mem0_memory(item: Any, index: int) -> Dict[str, Any]:
    if isinstance(item, str):
        return {"id": str(index + 1), "memory": item, "score": None, "created_at": None, "updated_at": None, "metadata": {}}
    if not isinstance(item, dict):
        return {"id": str(index + 1), "memory": str(item), "score": None, "created_at": None, "updated_at": None, "metadata": {}}
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    return {
        "id": item.get("id") or item.get("memory_id") or item.get("uuid") or str(index + 1),
        "memory": item.get("memory") or item.get("text") or item.get("content") or "",
        "score": item.get("score"),
        "created_at": item.get("created_at") or item.get("createdAt"),
        "updated_at": item.get("updated_at") or item.get("updatedAt"),
        "user_id": item.get("user_id") or item.get("userId"),
        "agent_id": item.get("agent_id") or item.get("agentId"),
        "metadata": metadata,
    }


def _filter_mem0_memories(memories: List[Dict[str, Any]], search: Optional[str], limit: int) -> List[Dict[str, Any]]:
    if search:
        needle = search.casefold()
        memories = [m for m in memories if needle in str(m.get("memory", "")).casefold()]
    return memories[:limit]


def _mem0_payload(
    config: Optional[Dict[str, Any]] = None,
    *,
    limit: int = DEFAULT_MEM0_LIMIT,
    search: Optional[str] = None,
) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    provider = _memory_provider(config)
    mem0_cfg = _load_mem0_config(config)
    search = search if isinstance(search, str) and search.strip() else None
    try:
        limit = int(limit or DEFAULT_MEM0_LIMIT)
    except Exception:
        limit = DEFAULT_MEM0_LIMIT
    limit = max(1, min(limit, MAX_MEM0_LIMIT))

    base: Dict[str, Any] = {
        "id": "mem0",
        "label": "Mem0 memory",
        "provider_configured": provider == "mem0",
        "provider_mapped_from": _provider_mapped_from(config, "mem0"),
        "mode": "read-only",
        "config_path": mem0_cfg["config_path"],
        "config_exists": mem0_cfg["config_exists"],
        "api_key_present": mem0_cfg["api_key_present"],
        "user_id": mem0_cfg["user_id"],
        "agent_id": mem0_cfg["agent_id"],
        "memories": [],
        "memory_count": 0,
        "total_memories": 0,
        "limit": limit,
        "search": search or "",
        "error": None,
        "generated_at": time.time(),
    }

    try:
        if not mem0_cfg["api_key_present"]:
            base["error"] = "Mem0 API key not configured. Set MEM0_API_KEY in $HERMES_HOME/.env or the process environment."
            return base

        try:
            from mem0 import MemoryClient  # type: ignore
        except ImportError:
            base["error"] = "mem0 package not installed in the dashboard environment. Install mem0ai."
            return base

        client = MemoryClient(api_key=mem0_cfg["_api_key"])
        filters = {"user_id": mem0_cfg["user_id"]}
        if search:
            response = client.search(query=search, filters=filters, rerank=mem0_cfg["rerank"], top_k=limit)
        else:
            response = client.get_all(filters=filters)
        all_memories = [_normalize_mem0_memory(item, index) for index, item in enumerate(_unwrap_mem0_results(response))]
        base["total_memories"] = len(all_memories)
        base["memories"] = _filter_mem0_memories(all_memories, None, limit)
        base["memory_count"] = len(base["memories"])
    except Exception as exc:
        base["error"] = _safe_error(exc)

    return base


def _normalize_honcho_card(card: Any) -> List[str]:
    if not card:
        return []
    if isinstance(card, (list, tuple)):
        return [str(item) for item in card if item]
    return [str(card)]


def _object_to_dict(item: Any) -> Dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)
    model_dump = getattr(item, "model_dump", None)
    if callable(model_dump):
        try:
            data = model_dump()
            return data if isinstance(data, dict) else {}
        except Exception:
            pass
    as_dict = getattr(item, "dict", None)
    if callable(as_dict):
        try:
            data = as_dict()
            return data if isinstance(data, dict) else {}
        except Exception:
            pass
    result: Dict[str, Any] = {}
    for key in ("id", "content", "created_at", "updated_at", "session_id", "metadata"):
        if hasattr(item, key):
            value = getattr(item, key)
            if not callable(value):
                result[key] = value
    return result


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    iso = getattr(value, "isoformat", None)
    if callable(iso):
        try:
            return iso()
        except Exception:
            pass
    return str(value)


def _normalize_honcho_conclusion(item: Any, index: int) -> Dict[str, Any]:
    data = _object_to_dict(item)
    content = data.get("content") or data.get("text") or data.get("body") or ""
    return {
        "id": data.get("id") or data.get("conclusion_id") or data.get("uuid") or str(index + 1),
        "content": str(content),
        "created_at": _json_safe(data.get("created_at") or data.get("createdAt")),
        "updated_at": _json_safe(data.get("updated_at") or data.get("updatedAt")),
        "session_id": data.get("session_id") or data.get("sessionId"),
        "metadata": _json_safe(data.get("metadata") if isinstance(data.get("metadata"), dict) else {}),
    }


def _honcho_config_payload(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    provider = _memory_provider(config)
    fallback_path = _hermes_home() / "honcho.json"
    base: Dict[str, Any] = {
        "provider_configured": provider == "honcho",
        "provider_mapped_from": _provider_mapped_from(config, "honcho"),
        "config_path": str(fallback_path),
        "config_exists": fallback_path.exists(),
        "api_key_present": bool(_env_value("HONCHO_API_KEY")),
        "base_url_present": bool(_env_value("HONCHO_BASE_URL")),
        "enabled": False,
        "host": _env_value("HERMES_HONCHO_HOST", "hermes"),
        "workspace": "hermes",
        "user_peer": "user",
        "ai_peer": "hermes",
        "environment": _env_value("HONCHO_ENVIRONMENT", "production"),
        "recall_mode": "hybrid",
        "session_strategy": "per-directory",
        "save_messages": None,
        "write_frequency": None,
        "context_tokens": None,
        "dialectic_depth": None,
        "dialectic_reasoning_level": None,
        "dialectic_dynamic": None,
        "dialectic_max_chars": None,
        "observation_mode": None,
        "user_observe_me": None,
        "user_observe_others": None,
        "ai_observe_me": None,
        "ai_observe_others": None,
        "explicitly_configured": False,
        "_client_config": None,
        "_import_error": None,
    }
    try:
        _honcho_client = _honcho_client_module()
        HonchoClientConfig, resolve_config_path = _honcho_client.HonchoClientConfig, _honcho_client.resolve_config_path

        cfg = HonchoClientConfig.from_global_config()
        path = resolve_config_path()
        base.update({
            "config_path": str(path),
            "config_exists": Path(path).exists(),
            "api_key_present": bool(getattr(cfg, "api_key", None)),
            "base_url_present": bool(getattr(cfg, "base_url", None)),
            "enabled": bool(getattr(cfg, "enabled", False)),
            "host": getattr(cfg, "host", None) or "hermes",
            "workspace": getattr(cfg, "workspace_id", None) or "hermes",
            "user_peer": getattr(cfg, "peer_name", None) or "user",
            "ai_peer": getattr(cfg, "ai_peer", None) or getattr(cfg, "host", None) or "hermes",
            "environment": getattr(cfg, "environment", None) or "production",
            "recall_mode": getattr(cfg, "recall_mode", None) or "hybrid",
            "session_strategy": getattr(cfg, "session_strategy", None) or "per-directory",
            "save_messages": getattr(cfg, "save_messages", None),
            "write_frequency": getattr(cfg, "write_frequency", None),
            "context_tokens": getattr(cfg, "context_tokens", None),
            "dialectic_depth": getattr(cfg, "dialectic_depth", None),
            "dialectic_reasoning_level": getattr(cfg, "dialectic_reasoning_level", None),
            "dialectic_dynamic": getattr(cfg, "dialectic_dynamic", None),
            "dialectic_max_chars": getattr(cfg, "dialectic_max_chars", None),
            "observation_mode": getattr(cfg, "observation_mode", None),
            "user_observe_me": getattr(cfg, "user_observe_me", None),
            "user_observe_others": getattr(cfg, "user_observe_others", None),
            "ai_observe_me": getattr(cfg, "ai_observe_me", None),
            "ai_observe_others": getattr(cfg, "ai_observe_others", None),
            "explicitly_configured": getattr(cfg, "explicitly_configured", False),
            "_client_config": cfg,
        })
    except Exception as exc:
        base["_import_error"] = f"Honcho provider helpers unavailable: {_safe_error(exc)}"
    return base


def _call_peer_context(peer_obj: Any, *, target: str, search: Optional[str], limit: int) -> Dict[str, Any]:
    representation = ""
    card: List[str] = []
    try:
        kwargs: Dict[str, Any] = {"target": target}
        if search:
            kwargs["search_query"] = search
            kwargs["search_top_k"] = limit
        try:
            ctx = peer_obj.context(**kwargs)
        except TypeError:
            kwargs.pop("search_top_k", None)
            ctx = peer_obj.context(**kwargs)
        representation = getattr(ctx, "representation", None) or getattr(ctx, "peer_representation", None) or ""
        card = _normalize_honcho_card(getattr(ctx, "peer_card", None))
    except Exception:
        pass
    if not representation:
        try:
            representation = peer_obj.representation(target=target) or ""
        except Exception:
            representation = ""
    if not card:
        try:
            getter = getattr(peer_obj, "get_card", None) or getattr(peer_obj, "card", None)
            if callable(getter):
                card = _normalize_honcho_card(getter(target=target))
        except Exception:
            card = []
    return {"representation": str(representation or ""), "card": card}


def _list_honcho_conclusions(
    observer_peer: Any, target_peer_id: str, limit: int
) -> Tuple[List[Dict[str, Any]], int]:
    """Return ``(newest-first conclusions, total count)``.

    Honcho's Python SDK returns a ``SyncPage`` from
    ``ConclusionScope.list(page, size)`` whose ``.total`` attribute reflects
    the full population in the database, not just the current page. Surfacing
    that total lets the dashboard show the real population (e.g. 2076)
    instead of ``len(items)`` (which is bounded by ``MAX_HONCHO_LIMIT``).

    Items are sorted newest-first defensively so the "showing N latest" hint
    in the UI stays correct even if the SDK ever changes its default order.
    """
    try:
        scope = observer_peer.conclusions_of(target_peer_id)
        try:
            page = scope.list(page=1, size=limit, reverse=True)
        except TypeError:
            page = scope.list(page=1, size=limit)
        if hasattr(page, "items") and hasattr(page, "total"):
            raw_items = list(page.items or [])
            # Fallback when total is missing or None — guard against
            # backends that report 0/None despite having items.
            total = int(getattr(page, "total", None) or len(raw_items))
        else:
            raw_items = list(page or [])
            total = len(raw_items)
        normalized = [
            _normalize_honcho_conclusion(item, index)
            for index, item in enumerate(raw_items[:limit])
        ]
        try:
            normalized.sort(key=lambda c: c.get("created_at") or "", reverse=True)
        except Exception:
            pass
        return normalized, total
    except Exception:
        return [], 0


def _honcho_search_results(base: Dict[str, Any], search: Optional[str], limit: int) -> List[Dict[str, Any]]:
    """Return visible, deterministic text matches for the dashboard search box.

    Honcho's `peer.context(search_query=...)` may still return the same peer card
    shape, especially with local/self-hosted demo data or missing embeddings. The
    dashboard should nevertheless show that Apply/Refresh used the submitted
    query, so expose lightweight read-only matches from the already returned card
    and conclusion text.
    """
    if not search:
        return []
    needle = search.casefold()
    results: List[Dict[str, Any]] = []
    for scope_key, label in (("user", "User peer"), ("ai", "AI peer")):
        peer = base.get(scope_key, {}) if isinstance(base.get(scope_key), dict) else {}
        peer_id = peer.get("peer_id") or scope_key
        for index, item in enumerate(peer.get("card") or []):
            text = str(item)
            if needle in text.casefold():
                results.append({"source": f"{label} card", "peer_id": peer_id, "id": str(index + 1), "content": text})
        representation = str(peer.get("representation") or "")
        if representation and needle in representation.casefold():
            results.append({"source": f"{label} representation", "peer_id": peer_id, "id": "representation", "content": representation})
        for conclusion in peer.get("conclusions") or []:
            text = str(conclusion.get("content", "")) if isinstance(conclusion, dict) else str(conclusion)
            if needle in text.casefold():
                results.append({
                    "source": f"{label} conclusion",
                    "peer_id": peer_id,
                    "id": str(conclusion.get("id", len(results) + 1)) if isinstance(conclusion, dict) else str(len(results) + 1),
                    "content": text,
                })
    return results[:limit]


def _honcho_peer_id(name: str) -> str:
    # Match Honcho's peer normalization, not its session-title slug.
    return re.sub(r"[^a-zA-Z0-9_-]", "-", name)


def _honcho_payload(
    config: Optional[Dict[str, Any]] = None,
    *,
    limit: int = DEFAULT_HONCHO_LIMIT,
    search: Optional[str] = None,
) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    honcho_cfg = _honcho_config_payload(config)
    user_peer_id = _honcho_peer_id(str(honcho_cfg["user_peer"] or "").strip() or "user")
    ai_peer_id = _honcho_peer_id(str(honcho_cfg["ai_peer"] or honcho_cfg["host"] or "hermes"))
    search = search if isinstance(search, str) and search.strip() else None
    try:
        limit = int(limit or DEFAULT_HONCHO_LIMIT)
    except Exception:
        limit = DEFAULT_HONCHO_LIMIT
    limit = max(1, min(limit, MAX_HONCHO_LIMIT))
    base: Dict[str, Any] = {
        "id": "honcho",
        "label": "Honcho memory",
        "provider_configured": honcho_cfg["provider_configured"],
        "provider_mapped_from": honcho_cfg["provider_mapped_from"],
        "mode": "read-only",
        "config_path": honcho_cfg["config_path"],
        "config_exists": honcho_cfg["config_exists"],
        "api_key_present": honcho_cfg["api_key_present"],
        "base_url_present": honcho_cfg["base_url_present"],
        "enabled": honcho_cfg["enabled"],
        "host": honcho_cfg["host"],
        "workspace": honcho_cfg["workspace"],
        "user_peer": honcho_cfg["user_peer"],
        "ai_peer": honcho_cfg["ai_peer"],
        "environment": honcho_cfg["environment"],
        "recall_mode": honcho_cfg["recall_mode"],
        "session_strategy": honcho_cfg["session_strategy"],
        "save_messages": honcho_cfg["save_messages"],
        "write_frequency": honcho_cfg["write_frequency"],
        "context_tokens": honcho_cfg["context_tokens"],
        "dialectic_depth": honcho_cfg["dialectic_depth"],
        "dialectic_reasoning_level": honcho_cfg["dialectic_reasoning_level"],
        "dialectic_dynamic": honcho_cfg["dialectic_dynamic"],
        "dialectic_max_chars": honcho_cfg["dialectic_max_chars"],
        "observation_mode": honcho_cfg["observation_mode"],
        "user_observe_me": honcho_cfg["user_observe_me"],
        "user_observe_others": honcho_cfg["user_observe_others"],
        "ai_observe_me": honcho_cfg["ai_observe_me"],
        "ai_observe_others": honcho_cfg["ai_observe_others"],
        "explicitly_configured": honcho_cfg["explicitly_configured"],
        "user": {"peer_id": user_peer_id, "card": [], "representation": "", "conclusions": [], "total_conclusions": 0, "total_card_facts": 0},
        "ai": {"peer_id": ai_peer_id, "card": [], "representation": "", "conclusions": [], "total_conclusions": 0, "total_card_facts": 0},
        "search_results": [],
        "search_result_count": 0,
        "limit": limit,
        "search": search or "",
        "error": None,
        "generated_at": time.time(),
    }
    cfg = honcho_cfg.get("_client_config")
    if cfg is None:
        base["error"] = honcho_cfg.get("_import_error") or "Honcho provider helpers are not available in the dashboard environment."
        return base
    if not (honcho_cfg["api_key_present"] or honcho_cfg["base_url_present"]):
        base["error"] = "Honcho API key or base URL is not configured. Run 'hermes honcho setup' or set HONCHO_API_KEY / HONCHO_BASE_URL."
        return base
    try:
        get_honcho_client = _honcho_client_module().get_honcho_client

        client = get_honcho_client(cfg)
        user_peer_obj = client.peer(user_peer_id)
        ai_peer_obj = client.peer(ai_peer_id)
        base["user"].update(_call_peer_context(user_peer_obj, target=user_peer_id, search=search, limit=limit))
        base["ai"].update(_call_peer_context(ai_peer_obj, target=ai_peer_id, search=search, limit=limit))
        user_concs, user_total = _list_honcho_conclusions(ai_peer_obj, user_peer_id, limit)
        ai_concs, ai_total = _list_honcho_conclusions(ai_peer_obj, ai_peer_id, limit)
        base["user"]["conclusions"] = user_concs
        base["user"]["total_conclusions"] = user_total
        base["user"]["total_card_facts"] = len(base["user"].get("card") or [])
        base["ai"]["conclusions"] = ai_concs
        base["ai"]["total_conclusions"] = ai_total
        base["ai"]["total_card_facts"] = len(base["ai"].get("card") or [])
        base["search_results"] = _honcho_search_results(base, search, limit)
        base["search_result_count"] = len(base["search_results"])
    except Exception as exc:
        base["error"] = _safe_error(exc)
    return base


def _resolve_mnemosyne_data_dir(config: Dict[str, Any]) -> Path:
    memory_cfg = config.get("memory", {}) if isinstance(config.get("memory"), dict) else {}
    mnemosyne_cfg = memory_cfg.get("mnemosyne", {}) if isinstance(memory_cfg.get("mnemosyne"), dict) else {}
    configured = (
        mnemosyne_cfg.get("data_dir")
        or mnemosyne_cfg.get("path")
        or _env_value("MNEMOSYNE_DATA_DIR", "")
        or str(_hermes_home() / "mnemosyne" / "data")
    )
    return _expand_path(str(configured), _hermes_home()) or (_hermes_home() / "mnemosyne" / "data")


def _resolve_mnemosyne_db_path(config: Dict[str, Any]) -> Path:
    memory_cfg = config.get("memory", {}) if isinstance(config.get("memory"), dict) else {}
    mnemosyne_cfg = memory_cfg.get("mnemosyne", {}) if isinstance(memory_cfg.get("mnemosyne"), dict) else {}
    configured = mnemosyne_cfg.get("db_path") or _env_value("MNEMOSYNE_DB_PATH", "")
    if configured:
        path = _expand_path(str(configured), _hermes_home())
        if path:
            return path
    return _resolve_mnemosyne_data_dir(config) / "mnemosyne.db"


def _load_mnemosyne_config(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    data_dir = _resolve_mnemosyne_data_dir(config)
    db_path = _resolve_mnemosyne_db_path(config)
    prefetch_chars = _env_value("MNEMOSYNE_PREFETCH_CONTENT_CHARS", "")
    return {
        "provider_configured": _memory_provider(config) == "mnemosyne",
        "provider_mapped_from": _provider_mapped_from(config, "mnemosyne"),
        "config_path": str(_hermes_home() / "config.yaml"),
        "data_dir": str(data_dir),
        "db_path": str(db_path),
        "db_exists": db_path.exists(),
        "prefetch_content_chars": prefetch_chars,
        "auto_sleep_enabled": _truthy(_env_value("MNEMOSYNE_AUTO_SLEEP_ENABLED", "true"), True),
    }


def _mnemosyne_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ? LIMIT 1",
            (table,),
        ).fetchone() is not None
    except Exception:
        return False


def _quote_sqlite_identifier(identifier: str) -> str:
    """Return a safely double-quoted SQLite identifier."""
    return '"' + identifier.replace('"', '""') + '"'


def _mnemosyne_table_count(conn: sqlite3.Connection, table: str) -> int:
    if not _mnemosyne_table_exists(conn, table):
        return 0
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {_quote_sqlite_identifier(table)}").fetchone()[0])
    except Exception:
        return 0


def _mnemosyne_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    try:
        quoted_table = _quote_sqlite_identifier(table)
        return [str(row["name"]) for row in conn.execute(f"PRAGMA table_info({quoted_table})").fetchall()]
    except Exception:
        return []


def _json_object(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _mnemosyne_order_clause(columns: List[str], preferred: List[str]) -> str:
    for column in preferred:
        if column in columns:
            return f"ORDER BY {_quote_sqlite_identifier(column)} DESC"
    return ""


def _mnemosyne_where(search: Optional[str], columns: List[str], candidates: List[str]) -> tuple[str, List[Any]]:
    if not search:
        return "", []
    available = [column for column in candidates if column in columns]
    if not available:
        return "", []
    where = "WHERE " + " OR ".join(f"{_quote_sqlite_identifier(column)} LIKE ?" for column in available)
    return where, [_safe_like(search)] * len(available)


def _normalize_mnemosyne_memory(row: Dict[str, Any], index: int) -> Dict[str, Any]:
    metadata = _json_object(row.get("metadata_json"))
    text = row.get("content") or row.get("text") or row.get("memory") or ""
    return {
        "id": row.get("id") or row.get("rowid") or str(index + 1),
        "text": str(text),
        "score": row.get("score"),
        "type": row.get("memory_type") or row.get("source") or "memory",
        "source": row.get("source") or "",
        "timestamp": row.get("timestamp"),
        "created_at": row.get("created_at"),
        "session_id": row.get("session_id"),
        "importance": row.get("importance"),
        "tier": row.get("tier"),
        "recall_count": row.get("recall_count"),
        "last_recalled": row.get("last_recalled"),
        "scope": row.get("scope"),
        "channel_id": row.get("channel_id"),
        "trust_tier": row.get("trust_tier"),
        "metadata": _json_safe(metadata),
    }


def _mnemosyne_fact_text(table: str, row: Dict[str, Any]) -> str:
    if table == "memoria_facts":
        key = str(row.get("key") or "").strip()
        value = str(row.get("value") or "").strip()
        if key and value:
            return f"{key}: {value}"
        return value or key or str(row.get("context_snippet") or "")
    if table == "memoria_instructions":
        return str(row.get("instruction") or "")
    if table == "memoria_preferences":
        return str(row.get("preference") or "")
    if table == "memoria_timelines":
        return str(row.get("description") or "")
    if table == "memoria_kg":
        return " ".join(str(row.get(key) or "") for key in ("subject", "predicate", "object")).strip()
    if table == "triples":
        return " ".join(str(row.get(key) or "") for key in ("subject", "predicate", "object")).strip()
    if table == "gists":
        return str(row.get("text") or "")
    if table == "consolidated_facts":
        return " ".join(str(row.get(key) or "") for key in ("subject", "predicate", "object")).strip()
    if table == "facts":
        return " ".join(str(row.get(key) or "") for key in ("subject", "predicate", "object")).strip()
    return str(row.get("content") or row.get("value") or row.get("text") or "")


def _normalize_mnemosyne_fact(table: str, row: Dict[str, Any], index: int) -> Dict[str, Any]:
    row_id = row.get("id") or row.get("fact_id") or row.get("event_id") or str(index + 1)
    timestamp = row.get("timestamp") or row.get("date") or row.get("created_at")
    metadata = {
        key: value
        for key, value in row.items()
        if key not in {"id", "fact_id", "event_id", "content", "text", "value"}
    }
    return {
        "id": row_id,
        "text": _mnemosyne_fact_text(table, row),
        "score": row.get("importance") or row.get("confidence"),
        "type": table,
        "source": row.get("source") or row.get("session_id") or "",
        "timestamp": timestamp,
        "created_at": row.get("created_at"),
        "metadata": _json_safe(metadata),
    }


def _mnemosyne_fetch_memories(
    conn: sqlite3.Connection,
    *,
    limit: int,
    search: Optional[str],
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for table in ("episodic_memory", "working_memory", "memories"):
        if len(rows) >= limit or not _mnemosyne_table_exists(conn, table):
            continue
        columns = _mnemosyne_columns(conn, table)
        selected = [
            column
            for column in (
                "rowid",
                "id",
                "content",
                "source",
                "timestamp",
                "session_id",
                "importance",
                "metadata_json",
                "created_at",
                "tier",
                "memory_type",
                "recall_count",
                "last_recalled",
                "scope",
                "channel_id",
                "trust_tier",
            )
            if column in columns
        ]
        if not selected:
            continue
        where, params = _mnemosyne_where(search, columns, ["content", "source", "session_id", "metadata_json"])
        order = _mnemosyne_order_clause(columns, ["timestamp", "created_at", "rowid", "id"])
        quoted_table = _quote_sqlite_identifier(table)
        quoted_columns = ", ".join(_quote_sqlite_identifier(column) for column in selected)
        sql = f"SELECT {quoted_columns} FROM {quoted_table} {where} {order} LIMIT ?"
        try:
            fetched = [dict(row) for row in conn.execute(sql, params + [limit - len(rows)]).fetchall()]
        except Exception:
            fetched = []
        rows.extend(fetched)
    return [_normalize_mnemosyne_memory(row, index) for index, row in enumerate(rows[:limit])]


def _mnemosyne_fetch_facts(
    conn: sqlite3.Connection,
    *,
    limit: int,
    search: Optional[str],
) -> List[Dict[str, Any]]:
    specs = [
        ("memoria_facts", ["id", "session_id", "fact_type", "key", "value", "context_snippet", "importance", "timestamp"], ["key", "value", "context_snippet"]),
        ("memoria_instructions", ["id", "session_id", "instruction", "active", "topic", "context_snippet"], ["instruction", "topic", "context_snippet"]),
        ("memoria_preferences", ["id", "session_id", "preference", "topic", "evolution", "context_snippet"], ["preference", "topic", "context_snippet"]),
        ("memoria_timelines", ["event_id", "session_id", "date", "description", "source"], ["description", "source", "date"]),
        ("memoria_kg", ["id", "session_id", "subject", "predicate", "object", "confidence"], ["subject", "predicate", "object"]),
        ("triples", ["id", "subject", "predicate", "object", "valid_from", "source", "confidence", "created_at"], ["subject", "predicate", "object", "source"]),
        ("gists", ["id", "text", "timestamp", "participants_json", "location", "emotion", "time_scope", "memory_id", "created_at"], ["text", "participants_json", "location", "emotion"]),
        ("consolidated_facts", ["id", "subject", "predicate", "object", "confidence", "mention_count", "first_seen", "last_seen", "veracity"], ["subject", "predicate", "object"]),
        ("facts", ["fact_id", "session_id", "subject", "predicate", "object", "timestamp", "confidence", "created_at"], ["subject", "predicate", "object"]),
    ]
    rows: List[tuple[str, Dict[str, Any]]] = []
    for table, desired, search_columns in specs:
        if len(rows) >= limit or not _mnemosyne_table_exists(conn, table):
            continue
        columns = _mnemosyne_columns(conn, table)
        selected = [column for column in desired if column in columns]
        if not selected:
            continue
        where, params = _mnemosyne_where(search, columns, search_columns)
        order = _mnemosyne_order_clause(columns, ["timestamp", "date", "created_at", "id", "event_id", "fact_id"])
        quoted_table = _quote_sqlite_identifier(table)
        quoted_columns = ", ".join(_quote_sqlite_identifier(column) for column in selected)
        sql = f"SELECT {quoted_columns} FROM {quoted_table} {where} {order} LIMIT ?"
        try:
            fetched = [dict(row) for row in conn.execute(sql, params + [limit - len(rows)]).fetchall()]
        except Exception:
            fetched = []
        rows.extend((table, row) for row in fetched)
    return [_normalize_mnemosyne_fact(table, row, index) for index, (table, row) in enumerate(rows[:limit])]


def _mnemosyne_config_payload(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = _load_mnemosyne_config(config)
    cfg.update({
        "id": "mnemosyne",
        "label": "Mnemosyne memory",
        "mode": "read-only/query-only",
        "error": None,
        "generated_at": time.time(),
    })
    return cfg


def _mnemosyne_contents_payload(
    config: Optional[Dict[str, Any]] = None,
    *,
    limit: int = DEFAULT_MNEMOSYNE_LIMIT,
    search: Optional[str] = None,
) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    try:
        limit = int(limit or DEFAULT_MNEMOSYNE_LIMIT)
    except Exception:
        limit = DEFAULT_MNEMOSYNE_LIMIT
    limit = max(1, min(limit, MAX_MNEMOSYNE_LIMIT))
    search = search if isinstance(search, str) and search.strip() else None
    base = _mnemosyne_config_payload(config)
    base.update({
        "operation": "contents",
        "limit": limit,
        "search": search or "",
        "table_counts": {},
        "memories": [],
        "memory_count": 0,
        "total_memories": 0,
        "facts": [],
        "fact_count": 0,
        "total_facts": 0,
        "vector_rows": 0,
    })
    db_path = Path(str(base["db_path"]))
    if not db_path.exists():
        return base
    try:
        with _connect_readonly(db_path) as conn:
            count_tables = [
                "episodic_memory",
                "working_memory",
                "memories",
                "memoria_facts",
                "memoria_instructions",
                "memoria_preferences",
                "memoria_timelines",
                "memoria_kg",
                "gists",
                "triples",
                "consolidated_facts",
                "facts",
                "scratchpad",
                "vec_episodes_rowids",
                "vec_facts_rowids",
            ]
            counts = {table: _mnemosyne_table_count(conn, table) for table in count_tables}
            base["table_counts"] = counts
            base["total_memories"] = counts.get("episodic_memory", 0) + counts.get("working_memory", 0) + counts.get("memories", 0)
            base["total_facts"] = (
                counts.get("memoria_facts", 0)
                + counts.get("memoria_instructions", 0)
                + counts.get("memoria_preferences", 0)
                + counts.get("memoria_timelines", 0)
                + counts.get("memoria_kg", 0)
                + counts.get("gists", 0)
                + counts.get("triples", 0)
                + counts.get("consolidated_facts", 0)
                + counts.get("facts", 0)
            )
            base["vector_rows"] = counts.get("vec_episodes_rowids", 0) + counts.get("vec_facts_rowids", 0)
            base["memories"] = _mnemosyne_fetch_memories(conn, limit=limit, search=search)
            base["memory_count"] = len(base["memories"])
            base["facts"] = _mnemosyne_fetch_facts(conn, limit=limit, search=search)
            base["fact_count"] = len(base["facts"])
    except Exception as exc:
        base["error"] = _safe_error(exc)
    return base


def _mnemosyne_provider_class(module: Any) -> Any:
    provider_cls = getattr(module, "MnemosyneMemoryProvider", None)
    if provider_cls is not None:
        return provider_cls
    # Catalog wrappers re-export registration hooks, not the provider class.
    # Inspect the hook's defining module; never invoke registration to find it.
    register = module.register_memory_provider
    implementation = importlib.import_module(register.__module__)
    return implementation.MnemosyneMemoryProvider


def _load_mnemosyne_provider_class() -> Any:
    # Newer hosts resolve catalog-installed providers outside plugins.memory.
    # Only older hosts without the resolver use the legacy import paths below.
    try:
        from plugins.memory import import_provider_module  # type: ignore
    except ImportError:
        pass
    else:
        return _mnemosyne_provider_class(import_provider_module("mnemosyne"))

    errors: List[str] = []
    try:
        from plugins.memory.mnemosyne import MnemosyneMemoryProvider  # type: ignore

        return MnemosyneMemoryProvider
    except Exception as exc:
        errors.append(f"plugins.memory.mnemosyne: {_safe_error(exc)}")

    plugin_file = _hermes_home() / "plugins" / "mnemosyne" / "__init__.py"
    if plugin_file.exists():
        try:
            spec = importlib.util.spec_from_file_location("hermes_memory_ui_mnemosyne_plugin", plugin_file)
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return _mnemosyne_provider_class(module)
        except Exception as exc:
            errors.append(f"{plugin_file}: {_safe_error(exc)}")

    for package_name in ("mnemosyne_hermes", "hermes_memory_provider"):
        try:
            return _mnemosyne_provider_class(importlib.import_module(package_name))
        except Exception as exc:
            errors.append(f"{package_name}: {_safe_error(exc)}")

    raise RuntimeError("Mnemosyne provider is not available in the dashboard environment: " + "; ".join(errors))


def _make_mnemosyne_provider() -> Any:
    provider_cls = _load_mnemosyne_provider_class()
    provider = provider_cls()
    provider.initialize(session_id="dashboard", hermes_home=str(_hermes_home()), platform="dashboard")
    return provider


def _decode_mnemosyne_response(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"results": parsed}
        except Exception:
            return {"context": value}
    return {"result": _json_safe(value)}


def _normalize_mnemosyne_result(item: Any, index: int) -> Dict[str, Any]:
    data = _object_to_dict(item)
    if not data and isinstance(item, str):
        data = {"content": item}
    text = data.get("content") or data.get("text") or data.get("memory") or data.get("summary") or ""
    metadata = data.get("metadata") if isinstance(data.get("metadata"), dict) else data.get("metadata_json")
    return {
        "id": data.get("id") or data.get("memory_id") or data.get("uuid") or str(index + 1),
        "text": str(text),
        "score": data.get("score") or data.get("similarity") or data.get("importance"),
        "type": data.get("memory_type") or data.get("type") or data.get("source") or "memory",
        "source": data.get("source") or "",
        "timestamp": data.get("timestamp") or data.get("created_at"),
        "metadata": _json_safe(_json_object(metadata) if isinstance(metadata, str) else (metadata if isinstance(metadata, dict) else {})),
    }


def _mnemosyne_payload(
    config: Optional[Dict[str, Any]] = None,
    *,
    query: Optional[str] = None,
    limit: int = DEFAULT_MNEMOSYNE_LIMIT,
    temporal_weight: float = 0.2,
    mode: str = "status",
) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    query = query if isinstance(query, str) and query.strip() else None
    try:
        limit = int(limit or DEFAULT_MNEMOSYNE_LIMIT)
    except Exception:
        limit = DEFAULT_MNEMOSYNE_LIMIT
    limit = max(1, min(limit, MAX_MNEMOSYNE_LIMIT))
    try:
        temporal_weight = float(temporal_weight)
    except Exception:
        temporal_weight = 0.2
    temporal_weight = max(0.0, min(1.0, temporal_weight))
    base = _mnemosyne_config_payload(config)
    base.update({
        "operation": mode,
        "query": query or "",
        "limit": limit,
        "temporal_weight": temporal_weight,
        "results": [],
        "result_count": 0,
        "context": "",
        "context_char_count": 0,
        "result_source": "",
    })
    if mode == "status":
        return base
    if mode not in {"recall", "prefetch"}:
        base["error"] = f"Unsupported Mnemosyne operation: {mode}"
        return base
    if not query:
        base["error"] = "Query is required for Mnemosyne recall/prefetch."
        return base
    provider = None
    try:
        provider = _make_mnemosyne_provider()
        if mode == "prefetch":
            try:
                context = provider.prefetch(query, session_id="dashboard")
            except TypeError:
                context = provider.prefetch(query)
            base["context"] = str(context or "")
            base["context_char_count"] = len(base["context"])
            base["result_source"] = "mnemosyne_prefetch"
            return base
        response = provider.handle_tool_call(
            "mnemosyne_recall",
            {"query": query, "limit": limit, "temporal_weight": temporal_weight},
        )
        decoded = _decode_mnemosyne_response(response)
        if decoded.get("error"):
            base["error"] = _safe_error(decoded.get("error"))
        raw_results = decoded.get("results") or decoded.get("memories") or decoded.get("matches") or []
        if isinstance(raw_results, dict):
            raw_results = list(raw_results.values())
        if not isinstance(raw_results, list):
            raw_results = []
        base["results"] = [_normalize_mnemosyne_result(item, index) for index, item in enumerate(raw_results[:limit])]
        base["result_count"] = len(base["results"])
        base["result_source"] = "mnemosyne_recall"
    except Exception as exc:
        base["error"] = _safe_error(exc)
    finally:
        shutdown = getattr(provider, "shutdown", None) if provider is not None else None
        if callable(shutdown):
            try:
                import contextlib
                import io
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    shutdown()
            except Exception:
                pass
    return base


def _load_hindsight_config(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Load non-secret Hindsight configuration for dashboard inspection."""
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    home = _hermes_home()
    profile_path = home / "hindsight" / "config.json"
    file_cfg: Dict[str, Any] = {}
    config_path = profile_path
    config_exists = profile_path.exists()
    if config_exists:
        file_cfg = _read_json(profile_path)

    mode = str(file_cfg.get("mode") or _env_value("HINDSIGHT_MODE", "cloud") or "cloud")
    if mode == "local":
        mode = "local_embedded"
    profile = str(file_cfg.get("profile") or "hermes")
    api_key = file_cfg.get("apiKey") or file_cfg.get("api_key") or _env_value("HINDSIGHT_API_KEY", "")
    llm_key = file_cfg.get("llmApiKey") or file_cfg.get("llm_api_key") or _env_value("HINDSIGHT_LLM_API_KEY", "")
    explicit_url = (
        file_cfg.get("api_url")
        or _env_value("HINDSIGHT_API_URL", "")
        or _env_value("HINDSIGHT_DAEMON_URL", "")
    )
    if explicit_url:
        api_url = explicit_url
    elif mode == "local_embedded":
        api_url = _hindsight_embedded_url(profile)
    elif mode == "local_external":
        api_url = HINDSIGHT_DEFAULT_LOCAL_URL
    else:
        api_url = HINDSIGHT_DEFAULT_CLOUD_URL
    banks = file_cfg.get("banks") if isinstance(file_cfg.get("banks"), dict) else {}
    hermes_bank = banks.get("hermes") if isinstance(banks.get("hermes"), dict) else {}
    bank_id = file_cfg.get("bank_id") or hermes_bank.get("bankId") or _env_value("HINDSIGHT_BANK_ID", "hermes")
    bank_template = file_cfg.get("bank_id_template", "") or ""
    budget = file_cfg.get("recall_budget") or file_cfg.get("budget") or hermes_bank.get("budget") or _env_value("HINDSIGHT_BUDGET", "mid")
    if budget not in VALID_HINDSIGHT_BUDGETS:
        budget = "mid"
    return {
        "provider_configured": _memory_provider(config) == "hindsight",
        "provider_mapped_from": _provider_mapped_from(config, "hindsight"),
        "config_path": str(config_path),
        "config_exists": bool(config_exists),
        "mode": mode,
        "api_url": _redact_url(str(api_url)),
        "api_key_present": bool(api_key),
        "llm_key_present": bool(llm_key),
        "llm_provider": file_cfg.get("llm_provider") or "",
        "llm_model": file_cfg.get("llm_model") or "",
        "llm_base_url_present": bool(file_cfg.get("llm_base_url") or _env_value("HINDSIGHT_API_LLM_BASE_URL", "")),
        "bank_id": str(bank_id or "hermes"),
        "bank_id_template": str(bank_template),
        "bank_mission": file_cfg.get("bank_mission", ""),
        "bank_retain_mission": file_cfg.get("bank_retain_mission") or "",
        "recall_budget": budget,
        "recall_prefetch_method": file_cfg.get("recall_prefetch_method") or file_cfg.get("prefetch_method") or "recall",
        "recall_max_tokens": file_cfg.get("recall_max_tokens", 4096),
        "recall_max_input_chars": file_cfg.get("recall_max_input_chars", 800),
        "recall_tags": file_cfg.get("recall_tags") or None,
        "recall_tags_match": file_cfg.get("recall_tags_match", "any"),
        "memory_mode": file_cfg.get("memory_mode", "hybrid"),
        "auto_retain": _truthy(file_cfg.get("auto_retain"), True),
        "auto_recall": _truthy(file_cfg.get("auto_recall"), True),
        "retain_async": _truthy(file_cfg.get("retain_async"), True),
        "retain_every_n_turns": file_cfg.get("retain_every_n_turns", 1),
        "timeout": file_cfg.get("timeout") if file_cfg.get("timeout") is not None else _env_value("HINDSIGHT_TIMEOUT", "120"),
        "idle_timeout": file_cfg.get("idle_timeout") if file_cfg.get("idle_timeout") is not None else _env_value("HINDSIGHT_IDLE_TIMEOUT", "300"),
        "profile": profile,
        "_api_url": str(api_url),
        "_api_key": api_key,
        "_file_config": file_cfg,
    }


def _hindsight_embedded_url(profile: str) -> str:
    """Resolve a named embedded daemon endpoint without starting the daemon."""
    # Match the SDK's profile-name rules while excluding path separators.
    if not profile.replace("-", "").replace("_", "").isalnum():
        return HINDSIGHT_DEFAULT_LOCAL_URL
    try:
        from hindsight_embed import get_embed_manager  # type: ignore
        return str(get_embed_manager().get_url(profile))
    except Exception:
        pass

    profile_env = Path.home() / ".hindsight" / "profiles" / f"{profile}.env"
    port_text = _load_simple_env_file(profile_env).get("HINDSIGHT_API_PORT", "")
    if re.fullmatch(r"[0-9]{1,5}", port_text):
        port = int(port_text)
        if 1 <= port <= 65535:
            return f"http://127.0.0.1:{port}"
    return HINDSIGHT_DEFAULT_LOCAL_URL


def _normalize_hindsight_result(item: Any, index: int) -> Dict[str, Any]:
    data = _object_to_dict(item)

    def attr(name: str, default: Any = None) -> Any:
        if name in data:
            return data.get(name)
        value = getattr(item, name, default)
        return default if callable(value) else value

    text = attr("text") or attr("content") or attr("memory") or attr("document") or ""
    metadata = attr("metadata", {})
    return {
        "id": attr("id") or attr("document_id") or attr("uuid") or str(index + 1),
        "text": str(text),
        "score": attr("score") or attr("relevance") or attr("similarity"),
        "type": attr("type") or attr("kind"),
        "metadata": _json_safe(metadata if isinstance(metadata, dict) else {}),
    }


def _hindsight_should_manage_local_daemon(cfg: Dict[str, Any]) -> bool:
    if cfg.get("mode") != "local_embedded":
        return False
    parsed = urllib.parse.urlparse(str(cfg.get("_api_url") or HINDSIGHT_DEFAULT_LOCAL_URL))
    return parsed.hostname in {"127.0.0.1", "localhost", "::1"}


def _hindsight_embed_candidates() -> List[Path]:
    candidates: List[Path] = []
    which = shutil.which("hindsight-embed")
    if which:
        candidates.append(Path(which))
    try:
        candidates.append(Path(sys.executable).with_name("hindsight-embed"))
    except Exception:
        pass
    candidates.extend([
        _hermes_home() / "hermes-agent" / "venv" / "bin" / "hindsight-embed",
        Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "hindsight-embed",
        Path.home() / ".local" / "bin" / "hindsight-embed",
    ])

    seen = set()
    unique: List[Path] = []
    for candidate in candidates:
        text = str(candidate)
        if text and text not in seen:
            unique.append(candidate)
            seen.add(text)
    return unique


def _resolve_hindsight_embed() -> tuple[Optional[str], Dict[str, Any]]:
    candidates = _hindsight_embed_candidates()
    checked = [str(path) for path in candidates]
    resolved = None
    for path in candidates:
        if path.exists() and os.access(path, os.X_OK):
            resolved = str(path)
            break
    diagnostics = {
        "PATH": os.environ.get("PATH", ""),
        "sys_executable": sys.executable,
        "checked_paths": checked,
        "resolved_path": resolved,
    }
    return resolved, diagnostics


def _ensure_hindsight_local_daemon(cfg: Dict[str, Any]) -> Optional[str]:
    """Best-effort start for local_embedded Hindsight before client calls."""
    if not _hindsight_should_manage_local_daemon(cfg):
        return None
    profile = str(cfg.get("profile") or "hermes")
    binary, diagnostics = _resolve_hindsight_embed()
    diagnostics.update({"profile": profile, "mode": cfg.get("mode")})
    if not binary:
        safe_diagnostics = _safe_error(json.dumps(diagnostics, sort_keys=True))
        return f"hindsight-embed command not found in dashboard environment; diagnostics={safe_diagnostics}"
    cmd = [binary, "-p", profile, "daemon", "start"]
    env = _profile_child_env()
    try:
        result = subprocess.run(
            cmd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        safe_diagnostics = _safe_error(json.dumps(diagnostics, sort_keys=True))
        return f"hindsight-embed command not found in dashboard environment; diagnostics={safe_diagnostics}"
    except Exception as exc:
        return f"Could not start local Hindsight daemon: {_safe_error(exc)}"
    if result.returncode not in (0,):
        output = (result.stderr or result.stdout or "").strip()
        return _safe_error(output) or f"hindsight-embed daemon start exited with {result.returncode}"
    return None


def _run_coro_blocking(coro: Any) -> Any:
    """Run a coroutine from sync dashboard helper code, even inside FastAPI's event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    result: Dict[str, Any] = {}

    def runner() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:  # pragma: no cover - re-raised in caller thread
            result["error"] = exc

    # Provider code may resolve profile-local credentials inside this worker.
    # A new thread does not inherit ContextVars unless they are copied.
    context = copy_context()
    thread = threading.Thread(target=lambda: context.run(runner), daemon=True)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _hindsight_timeout_seconds(cfg: Dict[str, Any]) -> float:
    try:
        return float(cfg.get("timeout") or 120)
    except Exception:
        return 120.0


def _hindsight_connection_failed(exc: BaseException) -> bool:
    if any(getattr(exc, attr, None) is not None for attr in ("status_code", "status", "response")):
        return False
    if isinstance(exc, ConnectionError) or getattr(exc, "winerror", None) == 64:
        return True
    message = str(exc).lower()
    if any(marker in message for marker in (
        "connection refused", "cannot connect", "connect call failed",
        "winerror 64", "specified network name is no longer available",
    )):
        return True
    module_name = type(exc).__module__
    return module_name.startswith(("httpx", "httpcore", "requests.exceptions", "aiohttp.client_exceptions")) and type(exc).__name__ in {
        "ConnectError", "ReadError", "RemoteProtocolError", "ConnectionError", "ClientConnectionError",
        "ServerDisconnectedError", "ClientOSError",
    }


def _hindsight_client_call(cfg: Dict[str, Any], fn: Callable[[Any], Any]) -> Any:
    """Call the official Hindsight client for read-only inspection operations."""

    async def invoke() -> Any:
        from hindsight_client import Hindsight  # type: ignore

        client = Hindsight(
            base_url=str(cfg.get("_api_url") or HINDSIGHT_DEFAULT_LOCAL_URL).rstrip("/"),
            api_key=cfg.get("_api_key") or None,
            timeout=_hindsight_timeout_seconds(cfg),
            user_agent=f"hermes-memory-ui-dashboard/{PLUGIN_VERSION}",
        )
        try:
            return await fn(client)
        finally:
            await client.aclose()

    try:
        return _run_coro_blocking(invoke())
    except Exception as exc:
        if _hindsight_should_manage_local_daemon(cfg) and _hindsight_connection_failed(exc):
            start_error = _ensure_hindsight_local_daemon(cfg)
            if start_error:
                raise RuntimeError(start_error) from exc
            return _run_coro_blocking(invoke())
        raise


def _hindsight_conversation_messages(text: str) -> List[Dict[str, Any]]:
    """Parse a Hermes-retained conversation (a JSON list of role/content messages).

    Hermes retains whole chats as one JSON array per document. Returns ``[]``
    for anything else so the caller falls back to the raw text.
    """
    if not text.lstrip().startswith("["):
        return []
    try:
        raw = json.loads(text)
    except ValueError:
        return []
    messages: List[Dict[str, Any]] = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("content"), str):
            continue
        content = entry["content"]
        if "\n" not in content:
            # Retained content often carries literal backslash-n sequences.
            content = content.replace("\\n", "\n")
        messages.append({
            "role": str(entry.get("role") or ""),
            "content": content,
            "timestamp": entry.get("timestamp"),
        })
    return messages


def _normalize_hindsight_document(item: Any, index: int, *, full_text: bool = False) -> Dict[str, Any]:
    """Normalize a Hindsight document.

    List rows carry metadata only (no text). ``full_text=True`` marks a row
    fetched through ``get_document``; otherwise ``text`` is empty and the UI
    loads the full text on demand via ``/hindsight/document``.
    """
    data = item if isinstance(item, dict) else _object_to_dict(item)

    def attr(name: str, default: Any = None) -> Any:
        if isinstance(data, dict) and name in data:
            return data.get(name)
        value = getattr(item, name, default)
        return default if callable(value) else value

    text = attr("original_text") or attr("text") or attr("content") or ""
    doc_metadata = attr("document_metadata", {}) or attr("metadata", {}) or {}
    return {
        "id": attr("id") or attr("document_id") or str(index + 1),
        "text": str(text),
        "text_loaded": full_text,
        "messages": _hindsight_conversation_messages(str(text)) if full_text else [],
        "type": "document",
        "score": None,
        "metadata": {
            "source": "hindsight_client_documents",
            "memory_unit_count": attr("memory_unit_count"),
            "text_length": attr("text_length") or len(str(text)),
            "matched_fields": attr("matched_fields") or [],
            "created_at": _json_safe(attr("created_at")),
            "updated_at": _json_safe(attr("updated_at")),
            "tags": attr("tags", []) or [],
            "retain_params": _json_safe(attr("retain_params")),
            "document_metadata": _json_safe(doc_metadata if isinstance(doc_metadata, dict) else {}),
        },
    }


def _hindsight_contents_payload(
    config: Optional[Dict[str, Any]] = None,
    *,
    limit: int = DEFAULT_HINDSIGHT_LIMIT,
    search: Optional[str] = None,
) -> Dict[str, Any]:
    """List visible Hindsight memory units and source documents via hindsight_client."""
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    cfg = _load_hindsight_config(config)
    try:
        limit = int(limit or DEFAULT_HINDSIGHT_LIMIT)
    except Exception:
        limit = DEFAULT_HINDSIGHT_LIMIT
    limit = max(1, min(limit, MAX_HINDSIGHT_LIMIT))
    search = search if isinstance(search, str) and search.strip() else None
    bank_id = str(cfg.get("bank_id") or "hermes")
    base = _hindsight_config_payload(config)
    base.update({
        "operation": "contents",
        "search": search or "",
        "limit": limit,
        "memories": [],
        "memory_count": 0,
        "total_memories": 0,
        "documents": [],
        "document_count": 0,
        "total_documents": 0,
        "stats": {},
    })
    try:
        async def fetch_contents(client: Any) -> Dict[str, Any]:
            stats_resp = await client.banks.get_agent_stats(
                bank_id=bank_id,
                _request_timeout=_hindsight_timeout_seconds(cfg),
            )
            memories_resp = await client.memory.list_memories(
                bank_id=bank_id,
                q=search,
                limit=limit,
                offset=0,
                _request_timeout=_hindsight_timeout_seconds(cfg),
            )
            # Document text is large (whole conversations), so list rows stay
            # metadata-only and the search is delegated to the server, which
            # matches IDs and (Hindsight >= 1.1) document text.
            docs_resp = await client.documents.list_documents(
                bank_id=bank_id,
                q=search,
                limit=limit,
                offset=0,
                _request_timeout=_hindsight_timeout_seconds(cfg),
            )
            docs_items = list(getattr(docs_resp, "items", None) or [])
            detailed_docs = [_normalize_hindsight_document(item, index) for index, item in enumerate(docs_items[:limit])]
            memories_items = list(getattr(memories_resp, "items", None) or [])
            return {
                "stats": _json_safe(_object_to_dict(stats_resp)),
                "memories": [_normalize_hindsight_result(item, index) for index, item in enumerate(memories_items[:limit])],
                "total_memories": getattr(memories_resp, "total", len(memories_items)) or len(memories_items),
                "documents": detailed_docs,
                "total_documents": getattr(docs_resp, "total", len(docs_items)) or len(docs_items),
            }

        content = _hindsight_client_call(cfg, fetch_contents)
        base["stats"] = content.get("stats", {})
        base["memories"] = content.get("memories", [])
        base["memory_count"] = len(base["memories"])
        base["total_memories"] = content.get("total_memories", base["memory_count"])
        base["documents"] = content.get("documents", [])
        base["document_count"] = len(base["documents"])
        base["total_documents"] = content.get("total_documents", base["document_count"])
    except Exception as exc:
        base["error"] = _safe_error(exc)
    return base


def _hindsight_document_payload(
    document_id: str,
    config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Load the full text of one Hindsight source document (on demand)."""
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    cfg = _load_hindsight_config(config)
    document_id = document_id.strip() if isinstance(document_id, str) else ""
    base = _hindsight_config_payload(config)
    base.update({"operation": "document", "document_id": document_id, "document": None})
    if not document_id:
        base["error"] = "document_id is required."
        return base
    bank_id = str(cfg.get("bank_id") or "hermes")
    try:
        async def fetch_document(client: Any) -> Any:
            return await client.documents.get_document(
                bank_id=bank_id,
                document_id=document_id,
                _request_timeout=_hindsight_timeout_seconds(cfg),
            )

        doc = _hindsight_client_call(cfg, fetch_document)
        base["document"] = _normalize_hindsight_document(doc, 0, full_text=True)
    except Exception as exc:
        base["error"] = _safe_error(exc)
    return base


def _honcho_client_module() -> Any:
    """Honcho client module from whichever copy is installed (core or catalog plugin)."""
    memory = importlib.import_module("plugins.memory")
    resolver = getattr(memory, "import_provider_module", None)
    if callable(resolver):
        return resolver("honcho", "client")
    return importlib.import_module("plugins.memory.honcho.client")


def _make_hindsight_provider() -> Any:
    memory = importlib.import_module("plugins.memory")
    resolver = getattr(memory, "import_provider_module", None)
    if callable(resolver):
        provider_module = resolver("hindsight")
    else:
        provider_module = importlib.import_module("plugins.memory.hindsight")

    provider = provider_module.HindsightMemoryProvider()
    provider.initialize(session_id="dashboard", hermes_home=str(_hermes_home()), platform="dashboard")
    return provider


def _hindsight_config_payload(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = _load_hindsight_config(config)
    public = {k: v for k, v in cfg.items() if not k.startswith("_")}
    public.update({
        "id": "hindsight",
        "label": "Hindsight memory",
        "mode_label": "query-only",
        "generated_at": time.time(),
        "error": None,
    })
    return public


def _hindsight_payload(
    config: Optional[Dict[str, Any]] = None,
    *,
    query: Optional[str] = None,
    limit: int = DEFAULT_HINDSIGHT_LIMIT,
    mode: str = "status",
) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    query = query if isinstance(query, str) and query.strip() else None
    try:
        limit = int(limit or DEFAULT_HINDSIGHT_LIMIT)
    except Exception:
        limit = DEFAULT_HINDSIGHT_LIMIT
    limit = max(1, min(limit, MAX_HINDSIGHT_LIMIT))
    base = _hindsight_config_payload(config)
    base.update({
        "operation": mode,
        "query": query or "",
        "limit": limit,
        "results": [],
        "result_count": 0,
        "reflection": "",
    })
    if mode == "status":
        return base
    if mode not in {"recall", "reflect"}:
        base["error"] = f"Unsupported Hindsight operation: {mode}"
        return base
    if not query:
        base["error"] = "Query is required for Hindsight recall/reflect."
        return base
    provider = None
    try:
        provider = _make_hindsight_provider()
        if mode == "reflect":
            response = provider._run_hindsight_operation(
                lambda client: client.areflect(bank_id=provider._bank_id, query=query, budget=provider._budget)
            )
            base["reflection_source"] = "hindsight_reflect"
            base["reflection"] = str(getattr(response, "text", "") or "")
            return base
        recall_kwargs: Dict[str, Any] = {
            "bank_id": provider._bank_id,
            "query": query,
            "budget": provider._budget,
            "max_tokens": provider._recall_max_tokens,
        }
        if getattr(provider, "_recall_tags", None):
            recall_kwargs["tags"] = provider._recall_tags
            recall_kwargs["tags_match"] = provider._recall_tags_match
        if getattr(provider, "_recall_types", None):
            recall_kwargs["types"] = provider._recall_types
        response = provider._run_hindsight_operation(lambda client: client.arecall(**recall_kwargs))
        raw_results = list(getattr(response, "results", None) or [])[:limit]
        base["results"] = [_normalize_hindsight_result(item, index) for index, item in enumerate(raw_results)]
        base["result_source"] = "hindsight_recall"
        base["result_count"] = len(base["results"])
    except Exception as exc:
        base["error"] = _safe_error(exc)
    finally:
        shutdown = getattr(provider, "shutdown", None) if provider is not None else None
        if callable(shutdown):
            try:
                import contextlib
                import io
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    shutdown()
            except Exception:
                pass
    return base


def _load_byterover_config(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Load non-secret ByteRover CLI configuration for read-only dashboard access."""
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    home = _hermes_home()
    config_path = home / "byterover.json"
    file_cfg = _read_json(config_path)
    plugin_cfg = _dig(config, "plugins", "hermes-memory-ui", "byterover", default={})
    if not isinstance(plugin_cfg, dict):
        plugin_cfg = {}

    def pick(key: str, env_key: str, default: Any = "") -> Any:
        value = _env_value(env_key, default)
        if key in plugin_cfg and plugin_cfg.get(key) not in (None, ""):
            value = plugin_cfg.get(key)
        if key in file_cfg and file_cfg.get(key) not in (None, ""):
            value = file_cfg.get(key)
        return value

    brv_path = str(pick("brv_path", "BRV_PATH", "brv"))
    if os.path.basename(brv_path) == brv_path:
        resolved_brv = shutil.which(brv_path)
    else:
        expanded_brv = _expand_path(brv_path, home)
        resolved_brv = str(expanded_brv) if expanded_brv and expanded_brv.exists() else None
    project_root = str(pick("project_root", "BYTEROVER_PROJECT_ROOT", "") or "")
    if project_root:
        expanded = _expand_path(project_root, home)
        project_root = str(expanded) if expanded else project_root
    search_scope = str(pick("search_scope", "BYTEROVER_SEARCH_SCOPE", "") or "")
    try:
        query_timeout = int(pick("query_timeout", "BYTEROVER_QUERY_TIMEOUT", DEFAULT_BYTEROVER_QUERY_TIMEOUT))
    except Exception:
        query_timeout = DEFAULT_BYTEROVER_QUERY_TIMEOUT
    return {
        "config_path": str(config_path),
        "config_exists": config_path.exists(),
        "brv_path": brv_path,
        "resolved_brv_path": resolved_brv or "",
        "brv_available": bool(resolved_brv),
        "project_root": project_root,
        "project_exists": bool(project_root and Path(project_root).is_dir()),
        "search_scope": search_scope,
        "query_timeout": max(1, min(query_timeout, 300)),
    }


def _parse_byterover_json_output(raw: str) -> Any:
    """Parse ByteRover JSON output, accepting both single JSON and JSON-lines events."""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        pass

    events: List[Any] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except Exception:
            return {"raw": raw}
    if not events:
        return {"raw": raw}

    completed = None
    for event in events:
        if not isinstance(event, dict):
            continue
        marker = str(event.get("event") or event.get("status") or "").lower()
        if marker == "completed":
            completed = event
    if isinstance(completed, dict):
        data = completed.get("data") if isinstance(completed.get("data"), dict) else completed
        return {"success": True, "data": data, "events": events}
    return {"success": True, "data": events[-1] if isinstance(events[-1], dict) else {"events": events}, "events": events}


def _run_byterover_command(cfg: Dict[str, Any], args: List[str], *, timeout: int = 30) -> Dict[str, Any]:
    brv = cfg.get("resolved_brv_path") or cfg.get("brv_path") or "brv"
    if not cfg.get("brv_available"):
        return {"ok": False, "error": "brv command not found. Install ByteRover CLI or set BRV_PATH.", "data": None}
    cwd = cfg.get("project_root")
    try:
        # Even locations connects to the daemon with a project and can register it.
        if not cwd or not Path(cwd).is_dir():
            return {"ok": False, "error": "ByteRover project_root is not a valid directory.", "data": None}
        result = subprocess.run(
            [str(brv), *args],
            cwd=cwd,
            env=_profile_child_env(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:
        return {"ok": False, "error": _safe_error(exc), "data": None}

    raw = (result.stdout or result.stderr or "").strip()
    parsed: Any = _parse_byterover_json_output(raw) if raw else None
    if result.returncode != 0:
        return {"ok": False, "error": _safe_error(raw or f"brv exited with {result.returncode}"), "data": parsed}
    if isinstance(parsed, dict) and parsed.get("success") is False:
        err = _dig(parsed, "data", "error", default=None) or parsed.get("error") or raw
        return {"ok": False, "error": _safe_error(err), "data": parsed}
    return {"ok": True, "error": None, "data": parsed}


def _unwrap_byterover_data(payload: Any) -> Dict[str, Any]:
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload["data"]
    return payload if isinstance(payload, dict) else {}


def _compact_byterover_excerpt(text: str, query: Optional[str], *, radius: int = 180) -> str:
    """Return a short search snippet around the first query keyword hit."""
    text = re.sub(r"\n{3,}", "\n\n", str(text or "")).strip()
    if not text:
        return ""
    terms = []
    if query:
        terms = [term for term in re.findall(r"[\w-]{3,}", query, flags=re.UNICODE) if term.lower() not in {"what", "which", "where", "when", "does", "with", "from", "about", "project"}]
    lowered = text.lower()
    facts_match = re.search(r"## Facts\s*(.*?)(?:\n## |\n---\n|\Z)", text, flags=re.IGNORECASE | re.DOTALL)
    if facts_match and terms:
        matching_facts = []
        for line in facts_match.group(1).splitlines():
            stripped = line.strip()
            if (
                stripped.startswith("- ")
                and any(term.lower() in stripped.lower() for term in terms)
                and "preferred search" not in stripped.lower()
            ):
                matching_facts.append(stripped[2:].strip().rstrip(".") + ".")
        if matching_facts:
            return " ".join(matching_facts[:3])

    hit = -1
    for term in sorted(terms, key=len, reverse=True):
        hit = lowered.find(term.lower())
        if hit >= 0:
            break
    if hit < 0:
        if len(text) <= radius * 2:
            return text
        return text[: radius * 2].rstrip() + "…"

    start = max(0, hit - radius)
    end = min(len(text), hit + radius)
    # Prefer line/sentence boundaries when close enough, so snippets don't start mid-word.
    boundary_start = max(text.rfind("\n", 0, start + 1), text.rfind(". ", 0, start + 1))
    if boundary_start >= 0 and hit - boundary_start <= radius + 80:
        start = boundary_start + (2 if text[boundary_start:boundary_start + 2] == ". " else 1)
    boundary_end_candidates = [pos for pos in (text.find("\n", end), text.find(". ", end)) if pos >= 0]
    if boundary_end_candidates:
        boundary_end = min(boundary_end_candidates)
        if boundary_end - hit <= radius + 120:
            end = boundary_end + (1 if text[boundary_end:boundary_end + 2] == ". " else 0)
    snippet = text[start:end].strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet.rstrip() + "…"
    return snippet


def _normalize_byterover_result(item: Any, index: int, query: Optional[str] = None, project_root: Optional[str] = None) -> Dict[str, Any]:
    if not isinstance(item, dict):
        return {"id": str(index + 1), "path": "", "score": None, "excerpt": _compact_byterover_excerpt(str(item), query), "raw_excerpt": str(item), "metadata": {}}
    text = item.get("excerpt") or item.get("snippet") or item.get("content") or item.get("text") or item.get("summary") or ""
    path = item.get("path") or item.get("file") or item.get("source") or ""
    raw_text = str(text)
    full_text = ""
    if project_root and path:
        try:
            candidate = Path(project_root) / ".brv" / "context-tree" / str(path)
            resolved = candidate.resolve()
            root = (Path(project_root) / ".brv" / "context-tree").resolve()
            if resolved.exists() and resolved.is_file():
                try:
                    resolved.relative_to(root)
                except ValueError:
                    full_text = ""
                else:
                    full_text = resolved.read_text(encoding="utf-8", errors="replace")
        except Exception:
            full_text = ""
    compact = _compact_byterover_excerpt(full_text or raw_text, query)
    return {
        "id": str(item.get("id") or path or index + 1),
        "path": path,
        "title": item.get("title") or item.get("name") or "",
        "score": item.get("score") or item.get("rank") or item.get("similarity"),
        "excerpt": compact,
        "raw_excerpt": raw_text if raw_text != compact else "",
        "metadata": _json_safe({k: v for k, v in item.items() if k not in {"id", "path", "file", "source", "title", "name", "score", "rank", "similarity", "excerpt", "snippet", "content", "text", "summary"}}),
    }


def _compact_byterover_answer(query: str, answer: str) -> str:
    """Derive a short display answer from ByteRover's often-verbose query output."""
    if not answer:
        return ""
    query_l = query.lower()

    facts_match = re.search(r"## Facts\s*(.*?)(?:\n## |\n---\n|\Z)", answer, flags=re.IGNORECASE | re.DOTALL)
    facts: List[str] = []
    if facts_match:
        for line in facts_match.group(1).splitlines():
            stripped = line.strip()
            if stripped.startswith("- "):
                facts.append(stripped[2:].strip())

    if facts:
        if "codename" in query_l:
            codename_fact = next((fact for fact in facts if "codename" in fact.lower()), "")
            if codename_fact:
                codename_match = re.search(r"codename\s+is\s+([^.;`]+)", codename_fact, flags=re.IGNORECASE)
                codename = codename_match.group(1).strip() if codename_match else ""
                if codename and codename.lower() not in query_l:
                    return f"No. The project codename is {codename}."
                return codename_fact.rstrip(".") + "."
        if "owner" in query_l or "owns" in query_l or "who" in query_l:
            owner_fact = next((fact for fact in facts if "owner" in fact.lower()), "")
            if owner_fact:
                return owner_fact.rstrip(".") + "."
        if "retention" in query_l or "expire" in query_l or "sync" in query_l:
            retention = [
                fact.rstrip(".") + "."
                for fact in facts
                if any(term in fact.lower() for term in ("retention", "expire", "sync"))
                and "preferred search" not in fact.lower()
            ]
            if retention:
                return " ".join(retention[:3])

        query_terms = {term for term in re.findall(r"[a-z0-9][a-z0-9_-]{2,}", query_l) if term not in {"what", "which", "where", "when", "does", "with", "from", "about", "project"}}
        ranked = []
        for fact in facts:
            fact_l = fact.lower()
            score = sum(1 for term in query_terms if term in fact_l)
            if score:
                ranked.append((score, fact))
        if ranked:
            ranked.sort(key=lambda item: item[0], reverse=True)
            return " ".join(fact.rstrip(".") + "." for _score, fact in ranked[:2])
        return facts[0].rstrip(".") + "."

    summary_match = re.search(r"\*\*Summary\*\*:\s*(.*?)(?:\n\n|\Z)", answer, flags=re.IGNORECASE | re.DOTALL)
    if summary_match:
        return summary_match.group(1).strip()
    return answer.strip().splitlines()[0][:500]


def _byterover_payload(
    config: Optional[Dict[str, Any]] = None,
    *,
    limit: int = DEFAULT_BYTEROVER_LIMIT,
    search: Optional[str] = None,
) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    provider = _memory_provider(config)
    cfg = _load_byterover_config(config)
    search = search if isinstance(search, str) and search.strip() else None
    try:
        limit = int(limit or DEFAULT_BYTEROVER_LIMIT)
    except Exception:
        limit = DEFAULT_BYTEROVER_LIMIT
    limit = max(1, min(limit, MAX_BYTEROVER_LIMIT))

    base: Dict[str, Any] = {
        "id": "byterover",
        "label": "ByteRover memory",
        "provider_configured": provider == "byterover",
        "provider_mapped_from": _provider_mapped_from(config, "byterover"),
        "mode": "read-only",
        "config_path": cfg["config_path"],
        "config_exists": cfg["config_exists"],
        "brv_available": cfg["brv_available"],
        "brv_path": cfg["resolved_brv_path"] or cfg["brv_path"],
        "project_root": cfg["project_root"],
        "project_exists": cfg["project_exists"],
        "search_scope": cfg["search_scope"],
        "locations": [],
        "location_count": 0,
        "status": {},
        "results": [],
        "result_count": 0,
        "total_found": 0,
        "search": search or "",
        "limit": limit,
        "error": None,
        "generated_at": time.time(),
    }

    if not cfg["brv_available"]:
        base["error"] = "brv command not found. Install ByteRover CLI or set BRV_PATH."
        return base
    if not cfg["project_root"]:
        if search:
            base["error"] = "ByteRover project_root is not configured. Set project_root in $HERMES_HOME/byterover.json or BYTEROVER_PROJECT_ROOT before running search."
        return base

    locations = _run_byterover_command(cfg, ["locations", "--format", "json"], timeout=20)
    if locations["ok"]:
        data = _unwrap_byterover_data(locations["data"])
        locs = data.get("locations", []) if isinstance(data, dict) else []
        base["locations"] = [_json_safe(item) for item in (locs if isinstance(locs, list) else [])]
        base["location_count"] = len(base["locations"])
    elif locations["error"]:
        base["error"] = locations["error"]

    status = _run_byterover_command(cfg, ["status", "--format", "json"], timeout=20)
    if status["ok"]:
        base["status"] = _json_safe(_unwrap_byterover_data(status["data"]))
    elif status["error"] and not base["error"]:
        base["error"] = status["error"]

    if search:
        search_args = ["search", search, "--format", "json", "--limit", str(limit)]
        if cfg.get("search_scope"):
            search_args.extend(["--scope", str(cfg["search_scope"])])
        found = _run_byterover_command(cfg, search_args, timeout=30)
        if found["ok"]:
            data = _unwrap_byterover_data(found["data"])
            results = data.get("results", []) if isinstance(data, dict) else []
            results = results if isinstance(results, list) else []
            base["results"] = [_normalize_byterover_result(item, index, search, cfg.get("project_root")) for index, item in enumerate(results[:limit])]
            base["result_count"] = len(base["results"])
            base["total_found"] = data.get("totalFound", base["result_count"]) if isinstance(data, dict) else base["result_count"]
        elif found["error"]:
            base["error"] = found["error"]

    return base


def _byterover_query_payload(
    query: str,
    config: Optional[Dict[str, Any]] = None,
    *,
    timeout: Optional[int] = None,
) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    cfg = _load_byterover_config(config)
    base = _byterover_payload(config, limit=DEFAULT_BYTEROVER_LIMIT, search=None)
    base.update({"operation": "query", "query": query, "answer": "", "answer_summary": "", "matched_docs": [], "task_id": None})
    if not query.strip():
        base["error"] = "Query is required."
        return base
    if not cfg.get("project_root"):
        base["error"] = "ByteRover project_root is not configured. Set project_root in $HERMES_HOME/byterover.json or BYTEROVER_PROJECT_ROOT before running query."
        return base
    command_timeout = int(timeout or cfg.get("query_timeout") or DEFAULT_BYTEROVER_QUERY_TIMEOUT)
    result = _run_byterover_command(
        cfg,
        ["query", query, "--format", "json"],
        timeout=command_timeout + 5,
    )
    if not result["ok"]:
        base["error"] = result["error"]
        return base
    data = _unwrap_byterover_data(result["data"])
    base["answer"] = str(data.get("result") or data.get("answer") or "") if isinstance(data, dict) else ""
    base["answer_summary"] = _compact_byterover_answer(query, base["answer"])
    base["matched_docs"] = _json_safe(data.get("matchedDocs", [])) if isinstance(data, dict) else []
    base["task_id"] = data.get("taskId") if isinstance(data, dict) else None
    base["top_score"] = data.get("topScore") if isinstance(data, dict) else None
    return base


# Graphiti (mode: read-only). The Graphiti MCP server exposes episodes, facts
# (entity edges) and entity nodes over Streamable HTTP. The plugin never calls
# mutating tools (add_memory, add_triplet, delete_episode, delete_entity_edge,
# clear_graph, build_communities, summarize_saga).


def _default_graphiti_group_id(home: Optional[Path] = None) -> str:
    """Per-profile default namespace: ``hermes-<profile>``.

    Matches the graphiti-mcp-memory provider's documented default: the
    directory name under ``.../profiles/<name>``, else ``default``.
    """
    resolved = (home or _hermes_home()).expanduser()
    profile = "default"
    if resolved.parent.name == "profiles" and resolved.name:
        profile = resolved.name
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", profile).strip("-") or "default"
    return f"hermes-{slug}"


def _ensure_graphiti_mcp_url(url: str) -> str:
    """Normalize the provider endpoint like the provider: the ``/mcp`` suffix
    belongs to the URL *path*; query and fragment are preserved untouched."""
    url = (url or "").strip()
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return url
    if not parsed.scheme and not parsed.netloc:
        # Not an absolute URL (unexpected); keep the original string.
        return url
    path = parsed.path or ""
    if not path.endswith("/mcp") and not path.endswith("/mcp/"):
        path = path.rstrip("/") + "/mcp"
    elif path.endswith("/mcp/"):
        path = path[:-1]
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment)
    )


def _graphiti_mcp_available() -> bool:
    try:
        return importlib.util.find_spec("mcp") is not None
    except Exception:
        return False


def _load_graphiti_config(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    home = _hermes_home()
    config_path = home / "config.yaml"
    section = _dig(config, "memory", GRAPHITI_PROVIDER_NAME, default={})
    section = section if isinstance(section, dict) else {}
    url = _ensure_graphiti_mcp_url(str(section.get("url") or "").strip())
    group_id = (
        str(section.get("group_id") or "").strip()
        or _default_graphiti_group_id(home)
    )
    # The provider defaults to 180 s; the view honors an explicit ``timeout``
    # but keeps a shorter 30 s default so interactive searches fail fast.
    try:
        timeout = float(section.get("timeout") or 0)
    except Exception:
        timeout = 0.0
    if timeout <= 0:
        timeout = GRAPHITI_DEFAULT_TIMEOUT
    api_key = _env_value(GRAPHITI_API_KEY_ENV, "") if url else ""
    configured = _memory_provider(config) == "graphiti"
    mapped_from = _provider_mapped_from(config, "graphiti")
    return {
        "config_path": str(config_path),
        "config_exists": config_path.exists(),
        "url": url,
        "group_id": group_id,
        "timeout": timeout,
        "api_key": api_key,
        "api_key_present": bool(api_key),
        "mcp_available": _graphiti_mcp_available(),
        "provider_configured": configured,
        "provider_mapped_from": mapped_from,
    }


def _graphiti_config_payload(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = _load_graphiti_config(config)
    return {
        "mode": "read-only",
        "config_path": cfg["config_path"],
        "config_exists": cfg["config_exists"],
        "url": _redact_url(cfg["url"]),
        "group_id": cfg["group_id"],
        "timeout": cfg["timeout"],
        "api_key_present": cfg["api_key_present"],
        "mcp_available": cfg["mcp_available"],
        "provider_configured": cfg["provider_configured"],
        "provider_mapped_from": cfg["provider_mapped_from"],
    }


def _graphiti_parse_mcp_result(result: Any) -> Dict[str, Any]:
    """Normalize an MCP CallToolResult from either SDK 1.x or 2.x."""
    is_error = bool(getattr(result, "isError", False) or getattr(result, "is_error", False))
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    parsed: Any
    if structured is not None:
        parsed = dict(structured) if isinstance(structured, dict) else {"result": structured}
    else:
        text_parts: List[str] = []
        for item in getattr(result, "content", None) or []:
            text = getattr(item, "text", None)
            if text is not None:
                text_parts.append(text)
        text = "\n".join(text_parts).strip()
        if not text:
            return {"error": "MCP tool returned an error"} if is_error else {"result": None}
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = {"text": text}
    if isinstance(parsed, dict) and set(parsed) == {"result"} and isinstance(parsed["result"], dict):
        parsed = dict(parsed["result"])
    if isinstance(parsed, dict):
        if is_error and not parsed.get("error"):
            parsed = {**parsed, "error": str(parsed.get("message") or "MCP tool returned an error")}
        return parsed
    return {"result": parsed, **({"error": "MCP tool returned an error"} if is_error else {})}


def _graphiti_http_client_class() -> Any:
    try:
        import httpx2

        return httpx2.AsyncClient
    except Exception:
        import httpx

        return httpx.AsyncClient


async def _graphiti_call_async(
    url: str,
    api_key: str,
    timeout: float,
    tool: str,
    arguments: Dict[str, Any],
) -> Dict[str, Any]:
    from mcp import ClientSession

    try:
        from mcp.client.streamable_http import streamable_http_client as transport_client

        takes_http_client = True
    except ImportError:  # MCP SDK 1.x
        from mcp.client.streamable_http import streamablehttp_client as transport_client

        takes_http_client = False

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None

    async def _call(streams: Any) -> Dict[str, Any]:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, arguments)
            return _graphiti_parse_mcp_result(result)

    if takes_http_client:
        client_class = _graphiti_http_client_class()
        async with client_class(headers=headers, timeout=timeout) as http_client:
            async with transport_client(url, http_client=http_client) as streams:
                return await _call(streams)
    async with transport_client(url, headers=headers, timeout=timeout) as streams:
        return await _call(streams)


def _graphiti_call_tool(
    cfg: Dict[str, Any],
    tool: str,
    arguments: Dict[str, Any],
    *,
    timeout: Optional[float] = None,
) -> Dict[str, Any]:
    url = str(cfg.get("url") or "").strip()
    if not url:
        raise RuntimeError("Graphiti MCP endpoint is not configured (memory.graphiti-mcp-memory.url).")
    if not _graphiti_mcp_available():
        raise RuntimeError("The MCP Python SDK (mcp) is not available in this Hermes environment.")
    request_timeout = float(timeout or cfg.get("timeout") or GRAPHITI_DEFAULT_TIMEOUT)
    return _run_coro_blocking(_graphiti_call_async(url, str(cfg.get("api_key") or ""), request_timeout, tool, arguments))


def _normalize_graphiti_episode(item: Any, index: int) -> Dict[str, Any]:
    item = item if isinstance(item, dict) else {}
    metadata = {
        key: item.get(key)
        for key in ("source", "source_description", "group_id")
        if item.get(key) not in (None, "")
    }
    return {
        "id": item.get("uuid") or f"episode-{index + 1}",
        "uuid": item.get("uuid"),
        "type": "episode",
        "title": item.get("name") or f"Episode #{index + 1}",
        "content": item.get("content") or "",
        "created_at": item.get("created_at"),
        "metadata": metadata,
    }


def _normalize_graphiti_fact(item: Any, index: int) -> Dict[str, Any]:
    item = item if isinstance(item, dict) else {}
    tags = []
    if item.get("invalid_at"):
        tags.append("invalid")
    if item.get("expired_at"):
        tags.append("expired")
    metadata = {
        key: item.get(key)
        for key in (
            "group_id",
            "source_node_uuid",
            "target_node_uuid",
            "episodes",
            "valid_at",
            "invalid_at",
            "expired_at",
            "reference_time",
        )
        if item.get(key) not in (None, "", [])
    }
    return {
        "id": item.get("uuid") or f"fact-{index + 1}",
        "uuid": item.get("uuid"),
        "type": "fact",
        "title": item.get("name") or "FACT",
        "content": item.get("fact") or "",
        "created_at": item.get("created_at"),
        "tags": tags,
        "metadata": metadata,
    }


def _normalize_graphiti_node(item: Any, index: int) -> Dict[str, Any]:
    item = item if isinstance(item, dict) else {}
    labels = item.get("labels") if isinstance(item.get("labels"), list) else []
    metadata = {
        key: item.get(key)
        for key in ("group_id", "attributes")
        if item.get(key) not in (None, "", {})
    }
    return {
        "id": item.get("uuid") or f"entity-{index + 1}",
        "uuid": item.get("uuid"),
        "type": "entity",
        "title": item.get("name") or f"Entity #{index + 1}",
        "content": item.get("summary") or "",
        "created_at": item.get("created_at"),
        "tags": [str(label) for label in labels if label],
        "metadata": metadata,
    }


def _graphiti_payload(
    config: Optional[Dict[str, Any]] = None,
    *,
    limit: int = DEFAULT_GRAPHITI_LIMIT,
    search: Optional[str] = None,
) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    cfg = _load_graphiti_config(config)
    base = _graphiti_config_payload(config)
    query = (search or "").strip()
    base.update({
        "operation": "contents",
        "episodes": [],
        "episode_count": 0,
        "has_more": False,
        "search": query or None,
        "error": None,
    })
    wanted = max(1, min(int(limit or DEFAULT_GRAPHITI_LIMIT), MAX_GRAPHITI_LIMIT))
    if not cfg["url"]:
        base["error"] = "Graphiti MCP endpoint is not configured (memory.graphiti-mcp-memory.url)."
        return base
    if not cfg["mcp_available"]:
        base["error"] = "The MCP Python SDK (mcp) is not available in this Hermes environment."
        return base
    try:
        raw = _graphiti_call_tool(
            cfg,
            "get_episodes",
            {"group_ids": [cfg["group_id"]], "max_episodes": wanted + 1},
        )
    except Exception as exc:
        base["error"] = _safe_error(exc)
        return base
    if isinstance(raw, dict) and raw.get("error"):
        base["error"] = _safe_error(str(raw.get("error")))
    raw_items = raw.get("episodes") if isinstance(raw, dict) else None
    raw_items = raw_items if isinstance(raw_items, list) else []
    normalized = [_normalize_graphiti_episode(item, index) for index, item in enumerate(raw_items)]
    if query:
        needle = query.casefold()
        normalized = [
            episode for episode in normalized
            if needle in f"{episode.get('title') or ''}\n{episode.get('content') or ''}".casefold()
            or needle in json.dumps(episode.get("metadata") or {}, ensure_ascii=False).casefold()
        ]
    has_more = len(normalized) > wanted
    episodes = normalized[:wanted]
    base["episodes"] = episodes
    base["episode_count"] = len(episodes)
    base["has_more"] = has_more
    return base


def _graphiti_search_payload(
    query: str,
    config: Optional[Dict[str, Any]] = None,
    *,
    limit: int = DEFAULT_GRAPHITI_LIMIT,
) -> Dict[str, Any]:
    config = config if config is not None else _read_yaml(_hermes_home() / "config.yaml")
    cfg = _load_graphiti_config(config)
    base = _graphiti_config_payload(config)
    text = (query or "").strip()
    base.update({
        "operation": "search",
        "query": text,
        "facts": [],
        "nodes": [],
        "fact_count": 0,
        "node_count": 0,
        "error": None,
    })
    wanted = max(1, min(int(limit or DEFAULT_GRAPHITI_LIMIT), MAX_GRAPHITI_LIMIT))
    if not text:
        base["error"] = "Query is required."
        return base
    if not cfg["url"]:
        base["error"] = "Graphiti MCP endpoint is not configured (memory.graphiti-mcp-memory.url)."
        return base
    if not cfg["mcp_available"]:
        base["error"] = "The MCP Python SDK (mcp) is not available in this Hermes environment."
        return base
    errors: List[str] = []
    try:
        facts_raw = _graphiti_call_tool(
            cfg,
            "search_memory_facts",
            {"query": text, "group_ids": [cfg["group_id"]], "max_facts": wanted},
        )
    except Exception as exc:
        facts_raw = {}
        errors.append(f"facts: {_safe_error(exc)}")
    if isinstance(facts_raw, dict) and facts_raw.get("error"):
        errors.append(f"facts: {_safe_error(str(facts_raw.get('error')))}")
    fact_items = facts_raw.get("facts") if isinstance(facts_raw, dict) else None
    fact_items = fact_items if isinstance(fact_items, list) else []
    base["facts"] = [_normalize_graphiti_fact(item, index) for index, item in enumerate(fact_items[:wanted])]
    base["fact_count"] = len(base["facts"])
    try:
        nodes_raw = _graphiti_call_tool(
            cfg,
            "search_nodes",
            {"query": text, "group_ids": [cfg["group_id"]], "max_nodes": wanted},
        )
    except Exception as exc:
        nodes_raw = {}
        errors.append(f"nodes: {_safe_error(exc)}")
    if isinstance(nodes_raw, dict) and nodes_raw.get("error"):
        errors.append(f"nodes: {_safe_error(str(nodes_raw.get('error')))}")
    node_items = nodes_raw.get("nodes") if isinstance(nodes_raw, dict) else None
    node_items = node_items if isinstance(node_items, list) else []
    base["nodes"] = [_normalize_graphiti_node(item, index) for index, item in enumerate(node_items[:wanted])]
    base["node_count"] = len(base["nodes"])
    if errors:
        base["error"] = "; ".join(errors)
    return base


@router.get("/status")
async def status() -> Dict[str, Any]:
    home = _hermes_home()
    config = _read_yaml(home / "config.yaml")
    db_path = _resolve_holographic_db(config)
    mem0_cfg = _load_mem0_config(config)
    honcho_cfg = _honcho_config_payload(config)
    mnemosyne_cfg = _load_mnemosyne_config(config)
    hindsight_cfg = _load_hindsight_config(config)
    byterover_cfg = _load_byterover_config(config)
    graphiti_cfg = _graphiti_config_payload(config)
    return {
        "plugin": "hermes-memory-ui",
        "version": PLUGIN_VERSION,
        "mode": "read-only",
        "hermes_home": str(home),
        "config_path": str(home / "config.yaml"),
        "memory_provider": _dig(config, "memory", "provider", default=None),
        "builtin": {
            "memory_path": str(home / "memories" / "MEMORY.md"),
            "memory_exists": (home / "memories" / "MEMORY.md").exists(),
            "user_path": str(home / "memories" / "USER.md"),
            "user_exists": (home / "memories" / "USER.md").exists(),
        },
        "holographic": {
            "db_path": str(db_path),
            "db_exists": db_path.exists(),
            "provider_configured": _memory_provider(config) == "holographic",
            "provider_mapped_from": _provider_mapped_from(config, "holographic"),
        },
        "mem0": {
            "config_path": mem0_cfg["config_path"],
            "config_exists": mem0_cfg["config_exists"],
            "api_key_present": mem0_cfg["api_key_present"],
            "user_id": mem0_cfg["user_id"],
            "agent_id": mem0_cfg["agent_id"],
            "provider_configured": _memory_provider(config) == "mem0",
            "provider_mapped_from": _provider_mapped_from(config, "mem0"),
        },
        "honcho": {
            "config_path": honcho_cfg["config_path"],
            "config_exists": honcho_cfg["config_exists"],
            "api_key_present": honcho_cfg["api_key_present"],
            "base_url_present": honcho_cfg["base_url_present"],
            "enabled": honcho_cfg["enabled"],
            "host": honcho_cfg["host"],
            "workspace": honcho_cfg["workspace"],
            "user_peer": honcho_cfg["user_peer"],
            "ai_peer": honcho_cfg["ai_peer"],
            "recall_mode": honcho_cfg["recall_mode"],
            "session_strategy": honcho_cfg["session_strategy"],
            "provider_configured": _memory_provider(config) == "honcho",
            "provider_mapped_from": _provider_mapped_from(config, "honcho"),
        },
        "mnemosyne": {
            "config_path": mnemosyne_cfg["config_path"],
            "data_dir": mnemosyne_cfg["data_dir"],
            "db_path": mnemosyne_cfg["db_path"],
            "db_exists": mnemosyne_cfg["db_exists"],
            "prefetch_content_chars": mnemosyne_cfg["prefetch_content_chars"],
            "auto_sleep_enabled": mnemosyne_cfg["auto_sleep_enabled"],
            "provider_configured": mnemosyne_cfg["provider_configured"],
            "provider_mapped_from": mnemosyne_cfg["provider_mapped_from"],
        },
        "byterover": {
            "config_path": byterover_cfg["config_path"],
            "config_exists": byterover_cfg["config_exists"],
            "brv_available": byterover_cfg["brv_available"],
            "brv_path": byterover_cfg["resolved_brv_path"] or byterover_cfg["brv_path"],
            "project_root": byterover_cfg["project_root"],
            "project_exists": byterover_cfg["project_exists"],
            "search_scope": byterover_cfg["search_scope"],
            "provider_configured": _memory_provider(config) == "byterover",
            "provider_mapped_from": _provider_mapped_from(config, "byterover"),
        },
        "hindsight": {
            "config_path": hindsight_cfg["config_path"],
            "config_exists": hindsight_cfg["config_exists"],
            "mode": hindsight_cfg["mode"],
            "api_url": hindsight_cfg["api_url"],
            "api_key_present": hindsight_cfg["api_key_present"],
            "llm_key_present": hindsight_cfg["llm_key_present"],
            "llm_provider": hindsight_cfg["llm_provider"],
            "llm_model": hindsight_cfg["llm_model"],
            "bank_id": hindsight_cfg["bank_id"],
            "bank_id_template": hindsight_cfg["bank_id_template"],
            "recall_budget": hindsight_cfg["recall_budget"],
            "memory_mode": hindsight_cfg["memory_mode"],
            "auto_retain": hindsight_cfg["auto_retain"],
            "auto_recall": hindsight_cfg["auto_recall"],
            "provider_configured": hindsight_cfg["provider_configured"],
            "provider_mapped_from": hindsight_cfg["provider_mapped_from"],
        },
        "graphiti": {
            "config_path": graphiti_cfg["config_path"],
            "config_exists": graphiti_cfg["config_exists"],
            "url": graphiti_cfg["url"],
            "group_id": graphiti_cfg["group_id"],
            "api_key_present": graphiti_cfg["api_key_present"],
            "mcp_available": graphiti_cfg["mcp_available"],
            "provider_configured": graphiti_cfg["provider_configured"],
            "provider_mapped_from": graphiti_cfg["provider_mapped_from"],
        },
        "generated_at": time.time(),
    }


@router.get("/builtin")
async def builtin(memory_profile: Optional[str] = None) -> Dict[str, Any]:
    if (memory_profile or "").strip().lower() not in {"", "current"}:
        raise HTTPException(status_code=400, detail="Use Hermes' profile parameter; memory_profile is no longer supported.")
    return _builtin_payload()


@router.get("/session-search")
async def session_search_endpoint(
    query: str = Query(...),
    limit: int = Query(DEFAULT_SESSION_SEARCH_LIMIT, ge=1, le=MAX_SESSION_SEARCH_LIMIT),
    sort: str = Query("newest"),
    source: Optional[str] = Query(None),
) -> Dict[str, Any]:
    return _session_search_payload(query=query, limit=limit, sort=sort, source=source or None)


@router.get("/holographic")
async def holographic(
    limit: int = Query(DEFAULT_FACT_LIMIT, ge=1, le=MAX_FACT_LIMIT),
    category: Optional[str] = Query(None),
    min_trust: float = Query(0.0, ge=0.0, le=1.0),
    search: Optional[str] = Query(None),
) -> Dict[str, Any]:
    return _holographic_payload(limit=limit, category=category or None, min_trust=min_trust, search=search or None)


@router.get("/mem0")
async def mem0(
    limit: int = Query(DEFAULT_MEM0_LIMIT, ge=1, le=MAX_MEM0_LIMIT),
    search: Optional[str] = Query(None),
) -> Dict[str, Any]:
    return _mem0_payload(limit=limit, search=search or None)


@router.get("/honcho")
async def honcho(
    limit: int = Query(DEFAULT_HONCHO_LIMIT, ge=1, le=MAX_HONCHO_LIMIT),
    search: Optional[str] = Query(None),
) -> Dict[str, Any]:
    return _honcho_payload(limit=limit, search=search or None)


@router.get("/byterover")
async def byterover(
    limit: int = Query(DEFAULT_BYTEROVER_LIMIT, ge=1, le=MAX_BYTEROVER_LIMIT),
    search: Optional[str] = Query(None),
) -> Dict[str, Any]:
    return _byterover_payload(limit=limit, search=search or None)


@router.get("/byterover/query")
async def byterover_query(
    query: str = Query(...),
    timeout: int = Query(DEFAULT_BYTEROVER_QUERY_TIMEOUT, ge=1, le=300),
) -> Dict[str, Any]:
    return _byterover_query_payload(query=query, timeout=timeout)


@router.get("/hindsight")
async def hindsight() -> Dict[str, Any]:
    return _hindsight_payload(mode="status")


@router.get("/hindsight/contents")
async def hindsight_contents(
    limit: int = Query(DEFAULT_HINDSIGHT_LIMIT, ge=1, le=MAX_HINDSIGHT_LIMIT),
    search: Optional[str] = Query(None),
) -> Dict[str, Any]:
    return _hindsight_contents_payload(limit=limit, search=search or None)


@router.get("/hindsight/document")
def hindsight_document(  # sync on purpose: FastAPI runs it in a threadpool so a slow Hindsight call does not block the event loop
    document_id: str = Query(..., min_length=1),
) -> Dict[str, Any]:
    return _hindsight_document_payload(document_id)


@router.get("/hindsight/recall")
async def hindsight_recall(
    query: str = Query(...),
    limit: int = Query(DEFAULT_HINDSIGHT_LIMIT, ge=1, le=MAX_HINDSIGHT_LIMIT),
) -> Dict[str, Any]:
    return _hindsight_payload(query=query, limit=limit, mode="recall")


@router.get("/hindsight/reflect")
async def hindsight_reflect(
    query: str = Query(...),
) -> Dict[str, Any]:
    return _hindsight_payload(query=query, limit=1, mode="reflect")


@router.get("/mnemosyne")
async def mnemosyne() -> Dict[str, Any]:
    return _mnemosyne_contents_payload()


@router.get("/mnemosyne/contents")
async def mnemosyne_contents(
    limit: int = Query(DEFAULT_MNEMOSYNE_LIMIT, ge=1, le=MAX_MNEMOSYNE_LIMIT),
    search: Optional[str] = Query(None),
) -> Dict[str, Any]:
    return _mnemosyne_contents_payload(limit=limit, search=search or None)


@router.get("/mnemosyne/recall")
async def mnemosyne_recall(
    query: str = Query(...),
    limit: int = Query(DEFAULT_MNEMOSYNE_LIMIT, ge=1, le=MAX_MNEMOSYNE_LIMIT),
    temporal_weight: float = Query(0.2, ge=0.0, le=1.0),
) -> Dict[str, Any]:
    return _mnemosyne_payload(query=query, limit=limit, temporal_weight=temporal_weight, mode="recall")


@router.get("/mnemosyne/prefetch")
async def mnemosyne_prefetch(
    query: str = Query(...),
) -> Dict[str, Any]:
    return _mnemosyne_payload(query=query, mode="prefetch")


@router.get("/graphiti")
def graphiti_episodes(
    limit: int = Query(DEFAULT_GRAPHITI_LIMIT, ge=1, le=MAX_GRAPHITI_LIMIT),
    search: Optional[str] = Query(None),
) -> Dict[str, Any]:
    # Sync on purpose: FastAPI runs it in a threadpool so the MCP round-trip
    # does not block the event loop.
    return _graphiti_payload(limit=limit, search=search or None)


@router.get("/graphiti/search")
def graphiti_search(
    query: str = Query(..., min_length=1),
    limit: int = Query(DEFAULT_GRAPHITI_LIMIT, ge=1, le=MAX_GRAPHITI_LIMIT),
) -> Dict[str, Any]:
    return _graphiti_search_payload(query=query, limit=limit)


@router.get("/snapshot")
async def snapshot(
    limit: int = Query(DEFAULT_FACT_LIMIT, ge=1, le=MAX_FACT_LIMIT),
    category: Optional[str] = Query(None),
    min_trust: float = Query(0.0, ge=0.0, le=1.0),
    search: Optional[str] = Query(None),
) -> Dict[str, Any]:
    config = _read_yaml(_hermes_home() / "config.yaml")
    return {
        "plugin": "hermes-memory-ui",
        "version": PLUGIN_VERSION,
        "mode": "read-only",
        "builtin": _builtin_payload(config),
        "holographic": _holographic_payload(
            config,
            limit=limit,
            category=category or None,
            min_trust=min_trust,
            search=search or None,
        ),
        "mem0": _mem0_payload(config, limit=limit, search=search or None),
        "honcho": _honcho_payload(config, limit=limit, search=search or None),
        "mnemosyne": _mnemosyne_contents_payload(config, limit=limit, search=search or None),
        "byterover": _byterover_payload(config, limit=limit, search=search or None),
        "hindsight": _hindsight_payload(config, mode="status"),
        "graphiti": _graphiti_config_payload(config),
        "generated_at": time.time(),
    }
