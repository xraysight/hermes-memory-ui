import contextvars
import importlib.util
import os
from datetime import datetime
import json
import sqlite3
import sys
import types
from enum import Enum
from pathlib import Path

import pytest


PLUGIN_API = Path(__file__).resolve().parents[1] / "dashboard" / "plugin_api.py"


def load_plugin_api(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setitem(sys.modules, "hindsight_embed", None)
    # Install the storage interface explicitly in source-filtered search tests.
    monkeypatch.setitem(sys.modules, "persistence_assembly", None)
    spec = importlib.util.spec_from_file_location("plugin_api_under_test", PLUGIN_API)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    services = types.SimpleNamespace(profile_home=tmp_path, curated_memory=lambda target: "", secrets=os.environ)
    module._request_services = contextvars.ContextVar("test_services", default=services)
    module._profile_child_env = lambda: {
        "PATH": os.environ.get("PATH", ""), "HERMES_HOME": str(tmp_path),
        "FAKE_BRV_LOG": os.environ.get("FAKE_BRV_LOG", ""),
    }
    return module


@pytest.mark.parametrize("pyyaml_available", [True, False], ids=["legacy-pyyaml", "host-yaml"])
def test_config_reads_memory_settings_with_available_yaml_parser(monkeypatch, tmp_path, pyyaml_available):
    import yaml

    if pyyaml_available:
        # Older hosts have PyYAML but no Hermes parser module.
        monkeypatch.setitem(sys.modules, "hermes_yaml", None)
    else:
        # Use a real YAML parser behind the host interface, without requiring
        # Hermes core in the standalone test environment.
        host_yaml = types.ModuleType("hermes_yaml")
        host_yaml.safe_load = yaml.safe_load
        monkeypatch.setitem(sys.modules, "hermes_yaml", host_yaml)
        monkeypatch.setitem(sys.modules, "yaml", None)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "memory:\n"
        "  provider: holographic\n"
        "  memory_char_limit: 9000\n"
        "  user_char_limit: 3000\n",
        encoding="utf-8",
    )
    module = load_plugin_api(monkeypatch, tmp_path)

    assert module._read_yaml(config_path) == {
        "memory": {
            "provider": "holographic",
            "memory_char_limit": 9000,
            "user_char_limit": 3000,
        },
    }
    builtin = module._builtin_payload()
    assert {store["id"]: store["char_limit"] for store in builtin["stores"]} == {
        "memory": 9000,
        "user": 3000,
    }
    assert module._holographic_payload()["provider_configured"] is True


def test_session_search_payload_uses_hermes_session_search_tool_without_source(monkeypatch, tmp_path):
    calls = []

    fake_tools = types.ModuleType("tools")
    fake_session_search_tool = types.ModuleType("tools.session_search_tool")

    def fake_session_search(**kwargs):
        calls.append(kwargs)
        return json.dumps({
            "success": True,
            "mode": "discover",
            "query": kwargs["query"],
            "count": 2,
            "results": [{
                "session_id": "s1",
                "title": "Memory UI work",
                "when": "now",
                "source": "cli",
                "match_message_id": 42,
                "snippet": "session search result",
                "messages": [{"id": 42, "role": "user", "content": "find memory"}],
            }, {
                "session_id": "s2",
                "title": "Telegram memory UI work",
                "when": "now",
                "source": "telegram",
                "match_message_id": 43,
                "snippet": "telegram result",
                "messages": [{"id": 43, "role": "user", "content": "find memory from telegram"}],
            }],
        })

    setattr(fake_session_search_tool, "session_search", fake_session_search)
    monkeypatch.setitem(sys.modules, "tools", fake_tools)
    monkeypatch.setitem(sys.modules, "tools.session_search_tool", fake_session_search_tool)

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._session_search_payload(query="memory", limit=99, sort="newest")

    assert payload["error"] is None
    assert payload["count"] == 2
    assert payload["source"] == ""
    assert [item["session_id"] for item in payload["results"]] == ["s1", "s2"]
    assert calls == [{"query": "memory", "limit": 10, "sort": "newest", "role_filter": "user,assistant"}]


@pytest.mark.parametrize("source,canonical", [("api", "api-server"), ("Telegram", "telegram"), ("Paperclip", "Paperclip")])
def test_session_search_payload_canonicalizes_source(monkeypatch, tmp_path, source, canonical):
    calls = []
    module = load_plugin_api(monkeypatch, tmp_path)
    monkeypatch.setattr(module, "_source_filtered_session_search", lambda query, **kwargs: (
        calls.append(kwargs) or {"success": True, "results": []}
    ))

    payload = module._session_search_payload(query="memory", source=source)

    assert payload["error"] is None
    assert payload["source"] == canonical
    assert calls == [{"source": canonical, "limit": 3, "sort": "newest"}]


def test_session_lineage_follows_delegated_parent_and_caches_metadata(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)
    parents = {"child": "delegate", "delegate": "root", "root": None}
    calls = []

    def get(session_id):
        calls.append(session_id)
        return types.SimpleNamespace(parent_session_id=parents[session_id])

    cache = {}
    reader = types.SimpleNamespace(get=get)
    assert module._session_lineage_root(reader, "child", cache) == "root"
    assert module._session_lineage_root(reader, "delegate", cache) == "root"
    assert calls == ["child", "delegate", "root"]


@pytest.mark.parametrize("sort,read_error", [
    ("newest", False), ("oldest", False), pytest.param("newest", True, id="reader-failure"),
])
def test_session_search_payload_uses_persistence_without_legacy_module(monkeypatch, tmp_path, sort, read_error):
    calls = []

    class SearchSort(Enum):
        NEWEST = "newest"
        OLDEST = "oldest"

    def search_messages(**kwargs):
        calls.append(("search_messages", kwargs))
        if read_error:
            raise RuntimeError("Search index unavailable")
        hit = dict(role="user", source="telegram", model="test-model", session_started=123, snippet="telegram result")
        return (
            types.SimpleNamespace(message_id=43, session_id="s2", **hit),
            types.SimpleNamespace(message_id=44, session_id="s3", **hit),
        )

    def get_session(session_id):
        calls.append(("get_session", session_id))
        if session_id == "s1":
            return types.SimpleNamespace(source="cli", title="Root", started_at=100, model="root-model", parent_session_id=None)
        return types.SimpleNamespace(source="telegram", title="Telegram memory UI work", started_at=123, model="test-model", parent_session_id="s1")

    def record(message_id, role, content, timestamp, **tool_fields):
        fields = {"tool_name": None, "tool_calls": (), "tool_call_id": None, **tool_fields}
        return types.SimpleNamespace(id=message_id, role=role, content=content, timestamp=timestamp, **fields)

    class FakeMessages:
        def read_anchored_view(self, session_id, message_id, *, window=5, bookend=3, keep_roles=("user", "assistant")):
            calls.append(("read_anchored_view", session_id, message_id, window, bookend))
            return types.SimpleNamespace(
                window=(
                    record(42, "assistant", "earlier turn", 2.5, tool_calls=({"id": "call-1"},)),
                    record(message_id, "user", "find memory from telegram", 3.5),
                ),
                before=7,
                after=2,
                bookend_start=(record(1, "user", "first turn", 1.5),),
                bookend_end=(record(99, "tool", "last turn", 9.5, tool_name="lookup", tool_call_id="call-1"),),
            )

    store = types.SimpleNamespace(
        messages=FakeMessages(),
        search=types.SimpleNamespace(search_messages=search_messages),
        sessions=types.SimpleNamespace(get=lambda _sid: pytest.fail("raw session metadata read")),
    )

    class FakeReader:
        def __init__(self, target):
            calls.append(("open_persistence_reader", target))

        def __enter__(self):
            return store

        def __exit__(self, *_exc_info):
            calls.append(("close",))
            return False

    search_module = types.ModuleType("persistence.conversation.search")
    setattr(search_module, "SearchSort", SearchSort)
    monkeypatch.setitem(sys.modules, "persistence.conversation.search", search_module)

    module = load_plugin_api(monkeypatch, tmp_path)
    fake_persistence = types.ModuleType("persistence_assembly")
    fake_persistence.open_persistence_reader = FakeReader
    monkeypatch.setitem(sys.modules, "persistence_assembly", fake_persistence)

    module._request_services.get().sessions = types.SimpleNamespace(get=get_session)
    payload = module._session_search_payload(query="memory", limit=3, sort=sort, source="telegram")

    if read_error:
        assert payload["error"] == "Search index unavailable"
        assert payload["results"] == []
        assert calls[-1] == ("close",)
        return

    assert payload["error"] is None
    assert payload["count"] == 1
    result = payload["results"][0]
    assert result["session_id"] == "s2"
    assert result["parent_session_id"] == "s1"
    assert result["title"] == "Telegram memory UI work"
    assert (result["source"], result["model"]) == ("telegram", "test-model")
    assert result["when"] == datetime.fromtimestamp(123).strftime("%B %d, %Y at %I:%M %p")
    assert result["bookend_start"] == [{"id": 1, "role": "user", "content": "first turn", "timestamp": 1.5}]
    assert result["messages"] == [
        {"id": 42, "role": "assistant", "content": "earlier turn", "timestamp": 2.5, "tool_calls": [{"id": "call-1"}]},
        {"id": 43, "role": "user", "content": "find memory from telegram", "timestamp": 3.5, "anchor": True},
    ]
    assert result["bookend_end"] == [
        {"id": 99, "role": "tool", "content": "last turn", "timestamp": 9.5, "tool_name": "lookup", "tool_call_id": "call-1"},
    ]
    assert (result["messages_before"], result["messages_after"]) == (7, 2)
    search_kwargs = calls[1][1]
    assert search_kwargs["sort"] is SearchSort(sort)
    assert search_kwargs["source_filter"] == ["telegram"]
    assert search_kwargs["exclude_sources"] == ["tool"]
    assert search_kwargs["role_filter"] == ["user", "assistant"]
    assert search_kwargs["limit"] == module.SESSION_SEARCH_SCAN_LIMIT
    assert calls == [
        ("open_persistence_reader", tmp_path),
        ("search_messages", search_kwargs),
        ("get_session", "s2"),
        ("get_session", "s1"),
        ("get_session", "s3"),
        ("read_anchored_view", "s2", 43, 5, 3),
        ("close",),
    ]


def test_session_search_does_not_fall_back_on_broken_persistence_import(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)
    monkeypatch.delitem(sys.modules, "persistence_assembly")
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "persistence_assembly.py").write_text("import missing_persistence_dependency\n", encoding="utf-8")

    payload = module._session_search_payload(query="memory", source="telegram")

    assert "missing_persistence_dependency" in payload["error"]
    assert payload["results"] == []


def test_mem0_config_hides_api_key_and_uses_memory_client(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: mem0\n", encoding="utf-8")
    (tmp_path / "mem0.json").write_text(
        json.dumps({"user_id": "xraysight-test", "agent_id": "hermes-test"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MEM0_API_KEY", "secret-token")

    calls = []

    class FakeMemoryClient:
        def __init__(self, api_key):
            calls.append(("init", api_key))

        def get_all(self, filters):
            calls.append(("get_all", filters))
            return {"results": [{"id": "1", "memory": "Mem0 dashboard integration works"}]}

    fake_mem0 = types.ModuleType("mem0")
    fake_mem0.MemoryClient = FakeMemoryClient
    monkeypatch.setitem(sys.modules, "mem0", fake_mem0)

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._mem0_payload(limit=5)

    assert payload["provider_configured"] is True
    assert payload["api_key_present"] is True
    assert payload["user_id"] == "xraysight-test"
    assert payload["agent_id"] == "hermes-test"
    assert payload["memory_count"] == 1
    assert payload["memories"][0]["memory"] == "Mem0 dashboard integration works"
    assert "secret-token" not in json.dumps(payload)
    assert calls == [("init", "secret-token"), ("get_all", {"user_id": "xraysight-test"})]


def test_mem0_search_uses_search_endpoint(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: mem0\n", encoding="utf-8")
    (tmp_path / "mem0.json").write_text(json.dumps({"user_id": "u1"}), encoding="utf-8")
    monkeypatch.setenv("MEM0_API_KEY", "secret-token")

    calls = []

    class FakeMemoryClient:
        def __init__(self, api_key):
            calls.append(("init", api_key))

        def search(self, query, filters, rerank, top_k):
            calls.append(("search", query, filters, rerank, top_k))
            return [{"id": "s1", "memory": "searched memory", "score": 0.91}]

    fake_mem0 = types.ModuleType("mem0")
    fake_mem0.MemoryClient = FakeMemoryClient
    monkeypatch.setitem(sys.modules, "mem0", fake_mem0)

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._mem0_payload(search="dashboard", limit=7)

    assert payload["memory_count"] == 1
    assert payload["memories"][0]["score"] == 0.91
    assert calls == [("init", "secret-token"), ("search", "dashboard", {"user_id": "u1"}, True, 7)]


def test_provider_error_messages_are_redacted(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: mem0\n", encoding="utf-8")
    (tmp_path / "mem0.json").write_text(json.dumps({"user_id": "u1"}), encoding="utf-8")
    monkeypatch.setenv("MEM0_API_KEY", "secret-token")

    class FakeMemoryClient:
        def __init__(self, api_key):
            pass

        def get_all(self, filters):
            raise RuntimeError(
                "request failed: Bearer secret-token "
                "https://user:pass@example.test/v1?api_key=secret-token&token=abc123"
            )

    fake_mem0 = types.ModuleType("mem0")
    fake_mem0.MemoryClient = FakeMemoryClient
    monkeypatch.setitem(sys.modules, "mem0", fake_mem0)

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._mem0_payload(limit=5)

    assert payload["error"]
    dumped = json.dumps(payload)
    assert "secret-token" not in dumped
    assert "user:pass" not in dumped
    assert "abc123" not in dumped
    assert "[REDACTED]" in payload["error"]


def install_fake_honcho_client(monkeypatch, tmp_path, calls):
    fake_plugins = types.ModuleType("plugins")
    fake_memory = types.ModuleType("plugins.memory")
    fake_honcho = types.ModuleType("plugins.memory.honcho")
    fake_client = types.ModuleType("plugins.memory.honcho.client")

    class FakeConfig:
        host = "hermes.test"
        workspace_id = "workspace-test"
        api_key = "honcho-secret"
        base_url = "https://honcho.local"
        environment = "production"
        peer_name = "xraysight"
        ai_peer = "hermes"
        enabled = True
        recall_mode = "hybrid"
        session_strategy = "per-directory"
        save_messages = True
        write_frequency = "async"
        context_tokens = 2048
        dialectic_depth = 2
        dialectic_reasoning_level = "low"
        dialectic_dynamic = True
        dialectic_max_chars = 600
        observation_mode = "directional"
        user_observe_me = True
        user_observe_others = True
        ai_observe_me = True
        ai_observe_others = True
        explicitly_configured = True

        @classmethod
        def from_global_config(cls):
            calls.append(("from_global_config",))
            return cls()

    class FakeConclusionScope:
        def __init__(self, observer, target):
            self.observer = observer
            self.target = target

        def list(self, page=1, size=50, reverse=False, **kwargs):
            calls.append(("conclusions", self.observer, self.target, page, size, reverse))
            return [types.SimpleNamespace(id=f"{self.target}-c1", content=f"Conclusion about {self.target}", created_at="2026-01-01T00:00:00Z")]

    class FakePeer:
        def __init__(self, peer_id):
            self.peer_id = peer_id

        def context(self, **kwargs):
            calls.append(("context", self.peer_id, kwargs))
            return types.SimpleNamespace(
                representation=f"Representation for {self.peer_id}",
                peer_card=[f"Card fact for {self.peer_id}"],
            )

        def conclusions_of(self, target):
            calls.append(("conclusions_of", self.peer_id, target))
            return FakeConclusionScope(self.peer_id, target)

    class FakeHonchoClient:
        def peer(self, peer_id):
            calls.append(("peer", peer_id))
            return FakePeer(peer_id)

    def get_honcho_client(config):
        calls.append(("get_honcho_client", config.host, config.workspace_id, config.api_key))
        return FakeHonchoClient()

    def resolve_config_path():
        return tmp_path / "honcho.json"

    fake_client.HonchoClientConfig = FakeConfig
    fake_client.get_honcho_client = get_honcho_client
    fake_client.resolve_config_path = resolve_config_path
    monkeypatch.setitem(sys.modules, "plugins", fake_plugins)
    monkeypatch.setitem(sys.modules, "plugins.memory", fake_memory)
    monkeypatch.setitem(sys.modules, "plugins.memory.honcho", fake_honcho)
    monkeypatch.setitem(sys.modules, "plugins.memory.honcho.client", fake_client)


# --- Regression tests for _list_honcho_conclusions -------------------------
#
# The dashboard used to render `len(conclusions)` as if it were the database
# total. These tests pin the contract that:
#   1. SyncPage-like objects with `.items` and `.total` surface `.total`.
#   2. Plain-list fallback paths report `len(items)`.
#   3. The function uses the page's items as-is and does not iterate or
#      fetch additional pages (no surprise N+1 calls against the SDK).


class _FakeSyncPage:
    """Minimal stand-in for honcho.pagination.SyncPage."""

    def __init__(self, items, total):
        self.items = items
        self.total = total


def _make_observer_peer(returned_page, calls):
    """Build a fake observer peer whose `conclusions_of(...).list(...)`
    returns ``returned_page`` and records every call into ``calls``."""

    class _Scope:
        def __init__(self, target):
            self.target = target

        def list(self, page=1, size=50, reverse=False, **kwargs):
            calls.append(("list", self.target, page, size, reverse))
            return returned_page

    class _Observer:
        def conclusions_of(self, target):
            calls.append(("conclusions_of", target))
            return _Scope(target)

    return _Observer()


def _conclusion(idx, created_at="2026-01-01T00:00:00Z"):
    return types.SimpleNamespace(
        id=f"c-{idx}",
        content=f"conclusion {idx}",
        created_at=created_at,
    )


def test_list_honcho_conclusions_uses_syncpage_total(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)
    page = _FakeSyncPage(items=[_conclusion(1), _conclusion(2)], total=2076)
    calls = []
    observer = _make_observer_peer(page, calls)

    items, total = module._list_honcho_conclusions(observer, "xraysight", limit=50)

    assert total == 2076
    assert len(items) == 2
    assert [c["content"] for c in items] == ["conclusion 1", "conclusion 2"]
    # Only one page request — no accidental pagination loop.
    list_calls = [c for c in calls if c[0] == "list"]
    assert len(list_calls) == 1


def test_list_honcho_conclusions_falls_back_to_len_items(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)
    # Plain list — no `.items` / `.total` attributes; older SDK shape.
    plain = [_conclusion(1), _conclusion(2), _conclusion(3)]
    calls = []
    observer = _make_observer_peer(plain, calls)

    items, total = module._list_honcho_conclusions(observer, "xraysight", limit=50)

    assert total == 3
    assert len(items) == 3
    list_calls = [c for c in calls if c[0] == "list"]
    assert len(list_calls) == 1


def test_list_honcho_conclusions_falls_back_when_total_is_none(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)
    # SyncPage with `total=None` despite non-empty items — guard against
    # backends that omit pagination metadata.
    page = _FakeSyncPage(items=[_conclusion(1), _conclusion(2)], total=None)
    calls = []
    observer = _make_observer_peer(page, calls)

    items, total = module._list_honcho_conclusions(observer, "xraysight", limit=50)

    assert total == 2  # not 0
    assert len(items) == 2


def test_list_honcho_conclusions_does_not_fetch_extra_pages(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)
    # Even when total >> page size, the function must use only the page
    # items it was given, not call .list() repeatedly.
    page = _FakeSyncPage(items=[_conclusion(i) for i in range(50)], total=2076)
    calls = []
    observer = _make_observer_peer(page, calls)

    items, total = module._list_honcho_conclusions(observer, "xraysight", limit=50)

    assert total == 2076
    assert len(items) == 50
    list_calls = [c for c in calls if c[0] == "list"]
    assert len(list_calls) == 1, f"expected single page fetch, got {list_calls}"


def test_honcho_payload_hides_api_key_and_fetches_peer_context(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: honcho\n", encoding="utf-8")
    (tmp_path / "honcho.json").write_text(json.dumps({"apiKey": "honcho-secret"}), encoding="utf-8")
    calls = []
    install_fake_honcho_client(monkeypatch, tmp_path, calls)

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._honcho_payload(limit=5, search="xraysight")

    assert payload["provider_configured"] is True
    assert payload["api_key_present"] is True
    assert payload["base_url_present"] is True
    assert payload["workspace"] == "workspace-test"
    assert payload["host"] == "hermes.test"
    assert payload["user_peer"] == "xraysight"
    assert payload["ai_peer"] == "hermes"
    assert payload["user"]["card"] == ["Card fact for xraysight"]
    assert payload["ai"]["representation"] == "Representation for hermes"
    assert payload["user"]["conclusions"][0]["content"] == "Conclusion about xraysight"
    assert payload["search_result_count"] == 3
    assert [result["source"] for result in payload["search_results"]] == ["User peer card", "User peer representation", "User peer conclusion"]
    assert "honcho-secret" not in json.dumps(payload)
    assert ("context", "xraysight", {"target": "xraysight", "search_query": "xraysight", "search_top_k": 5}) in calls
    assert ("context", "hermes", {"target": "hermes", "search_query": "xraysight", "search_top_k": 5}) in calls


def test_honcho_payload_uses_provider_peer_ids(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: honcho\n", encoding="utf-8")
    calls = []
    install_fake_honcho_client(monkeypatch, tmp_path, calls)
    config = sys.modules["plugins.memory.honcho.client"].HonchoClientConfig
    monkeypatch.setattr(config, "peer_name", " Owner  Name ")
    monkeypatch.setattr(config, "ai_peer", "-RU  Risk-")

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._honcho_payload(limit=5, search="Risk")

    assert payload["error"] is None
    assert [call for call in calls if call[0] == "peer"] == [
        ("peer", "Owner--Name"), ("peer", "-RU--Risk-"),
    ]
    assert [(call[1], call[2]["target"]) for call in calls if call[0] == "context"] == [
        ("Owner--Name", "Owner--Name"), ("-RU--Risk-", "-RU--Risk-"),
    ]
    assert [call for call in calls if call[0] == "conclusions_of"] == [
        ("conclusions_of", "-RU--Risk-", "Owner--Name"),
        ("conclusions_of", "-RU--Risk-", "-RU--Risk-"),
    ]
    assert (payload["user_peer"], payload["ai_peer"]) == (" Owner  Name ", "-RU  Risk-")
    assert (payload["user"]["peer_id"], payload["ai"]["peer_id"]) == ("Owner--Name", "-RU--Risk-")
    assert [item["peer_id"] for item in payload["search_results"]] == ["-RU--Risk-"] * 3


def test_honcho_payload_resolves_externally_installed_provider(monkeypatch, tmp_path):
    """Honcho installed as a catalog plugin is not importable as plugins.memory.honcho.

    Hermes loads it under a synthetic namespace and exposes it through
    plugins.memory.import_provider_module, the same resolver used for Hindsight.
    """
    (tmp_path / "config.yaml").write_text("memory:\n  provider: honcho\n", encoding="utf-8")
    (tmp_path / "honcho.json").write_text(json.dumps({"apiKey": "honcho-secret"}), encoding="utf-8")
    calls = []
    install_fake_honcho_client(monkeypatch, tmp_path, calls)
    external_client = sys.modules["plugins.memory.honcho.client"]
    external_client.__name__ = "_hermes_user_memory.honcho__source_test.client"
    monkeypatch.delitem(sys.modules, "plugins.memory.honcho")
    monkeypatch.delitem(sys.modules, "plugins.memory.honcho.client")
    resolved = []

    def import_provider_module(name, submodule=None):
        resolved.append((name, submodule))
        return external_client

    sys.modules["plugins.memory"].import_provider_module = import_provider_module

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._honcho_payload(limit=5)

    assert payload["error"] is None
    assert payload["provider_configured"] is True
    assert payload["user"]["card"] == ["Card fact for xraysight"]
    assert ("honcho", "client") in resolved
    assert "honcho-secret" not in json.dumps(payload)


def test_honcho_snapshot_and_status_include_provider_without_secrets(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: honcho\n", encoding="utf-8")
    (tmp_path / "honcho.json").write_text(json.dumps({"apiKey": "honcho-secret"}), encoding="utf-8")
    calls = []
    install_fake_honcho_client(monkeypatch, tmp_path, calls)

    module = load_plugin_api(monkeypatch, tmp_path)
    import asyncio

    snapshot = asyncio.run(module.snapshot(limit=5))
    status = asyncio.run(module.status())

    assert snapshot["honcho"]["provider_configured"] is True
    assert status["honcho"]["provider_configured"] is True
    assert status["honcho"]["api_key_present"] is True
    assert "honcho-secret" not in json.dumps(snapshot)
    assert "honcho-secret" not in json.dumps(status)


def test_honcho_missing_sdk_returns_error(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: honcho\n", encoding="utf-8")
    for name in list(sys.modules):
        if name == "plugins" or name.startswith("plugins.memory.honcho"):
            monkeypatch.delitem(sys.modules, name, raising=False)

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._honcho_payload(limit=5)

    assert payload["provider_configured"] is True
    assert payload["api_key_present"] is False
    assert payload["error"]
    assert "Honcho" in payload["error"]



def install_fake_hindsight_provider(monkeypatch, calls):
    fake_plugins = types.ModuleType("plugins")
    fake_memory = types.ModuleType("plugins.memory")
    fake_hindsight = types.ModuleType("plugins.memory.hindsight")

    class FakeProvider:
        def initialize(self, **kwargs):
            calls.append(("initialize", kwargs))
            self._bank_id = "test-bank"
            self._budget = "high"
            self._recall_max_tokens = 1234
            self._recall_tags = ["dashboard"]
            self._recall_tags_match = "all"
            self._recall_types = None

        def _run_hindsight_operation(self, fn):
            calls.append(("run",))
            return fn(self)

        def arecall(self, **kwargs):
            calls.append(("arecall", kwargs))
            return types.SimpleNamespace(results=[
                types.SimpleNamespace(id="r1", text="Hindsight memory result", score=0.87, metadata={"source": "test"}),
                types.SimpleNamespace(id="r2", text="Second result", score=0.42, metadata={}),
            ])

        def areflect(self, **kwargs):
            calls.append(("areflect", kwargs))
            return types.SimpleNamespace(text="Hindsight reflection")

        def shutdown(self):
            calls.append(("shutdown",))

    fake_hindsight.HindsightMemoryProvider = FakeProvider
    monkeypatch.setitem(sys.modules, "plugins", fake_plugins)
    monkeypatch.setitem(sys.modules, "plugins.memory", fake_memory)
    monkeypatch.setitem(sys.modules, "plugins.memory.hindsight", fake_hindsight)
    return fake_memory, fake_hindsight


def test_hindsight_config_status_hides_keys_and_reads_local_config(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({
        "mode": "local_embedded",
        "apiKey": "hindsight-secret",
        "llm_api_key": "llm-secret",
        "llm_provider": "ollama",
        "llm_model": "nemotron-3-super:cloud",
        "bank_id": "dashboard-bank",
        "recall_budget": "high",
        "memory_mode": "hybrid",
        "auto_retain": False,
        "auto_recall": False,
    }), encoding="utf-8")

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._hindsight_payload(mode="status")

    assert payload["provider_configured"] is True
    assert payload["config_exists"] is True
    assert payload["mode"] == "local_embedded"
    assert payload["api_url"] == "http://localhost:8888"
    assert payload["api_key_present"] is True
    assert payload["llm_key_present"] is True
    assert payload["bank_id"] == "dashboard-bank"
    assert payload["recall_budget"] == "high"
    assert payload["auto_retain"] is False
    assert payload["auto_recall"] is False
    dumped = json.dumps(payload)
    assert "hindsight-secret" not in dumped
    assert "llm-secret" not in dumped


def test_provider_alias_shows_wrapped_provider_view(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: wrapped-hindsight\n"
        "plugins:\n"
        "  hermes-memory-ui:\n"
        "    provider_aliases:\n"
        "      wrapped-hindsight: hindsight\n",
        encoding="utf-8",
    )

    module = load_plugin_api(monkeypatch, tmp_path)
    config = module._read_yaml(tmp_path / "config.yaml")

    assert module._memory_provider(config) == "hindsight"
    assert module._hindsight_payload(mode="status")["provider_configured"] is True
    assert module._honcho_config_payload(config)["provider_configured"] is False


def test_provider_without_alias_keeps_its_own_name(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: wrapped-hindsight\n", encoding="utf-8")

    module = load_plugin_api(monkeypatch, tmp_path)
    config = module._read_yaml(tmp_path / "config.yaml")

    assert module._memory_provider(config) == "wrapped-hindsight"
    assert module._hindsight_payload(mode="status")["provider_configured"] is False


@pytest.mark.parametrize(
    "aliases",
    [
        "      wrapped-hindsight: not-a-provider\n",
        "      wrapped-hindsight: 42\n",
        "      other-wrapper: hindsight\n",
    ],
    ids=["unknown-target", "non-string-target", "different-name"],
)
def test_provider_alias_ignores_invalid_or_unrelated_entries(monkeypatch, tmp_path, aliases):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: wrapped-hindsight\n"
        "plugins:\n"
        "  hermes-memory-ui:\n"
        "    provider_aliases:\n" + aliases,
        encoding="utf-8",
    )

    module = load_plugin_api(monkeypatch, tmp_path)

    assert module._memory_provider(module._read_yaml(tmp_path / "config.yaml")) == "wrapped-hindsight"
    assert module._hindsight_payload(mode="status")["provider_configured"] is False


def test_provider_alias_does_not_change_reported_memory_provider(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: wrapped-hindsight\n"
        "plugins:\n"
        "  hermes-memory-ui:\n"
        "    provider_aliases:\n"
        "      wrapped-hindsight: hindsight\n",
        encoding="utf-8",
    )

    module = load_plugin_api(monkeypatch, tmp_path)
    config = module._read_yaml(tmp_path / "config.yaml")

    assert module._dig(config, "memory", "provider") == "wrapped-hindsight"


PROVIDER_VIEWS = ("holographic", "mem0", "honcho", "mnemosyne", "hindsight", "byterover", "graphiti")


def _configured_views(payload):
    return sorted(view for view in PROVIDER_VIEWS if payload[view]["provider_configured"] is True)


def test_provider_alias_api_shows_wrapped_view_and_keeps_reported_name(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: wrapped-hindsight\n"
        "plugins:\n"
        "  hermes-memory-ui:\n"
        "    provider_aliases:\n"
        "      wrapped-hindsight: hindsight\n",
        encoding="utf-8",
    )

    module = load_plugin_api(monkeypatch, tmp_path)
    import asyncio

    snapshot = asyncio.run(module.snapshot(limit=5))
    status = asyncio.run(module.status())

    assert status["memory_provider"] == "wrapped-hindsight"
    assert _configured_views(snapshot) == ["hindsight"]
    assert _configured_views(status) == ["hindsight"]
    assert snapshot["hindsight"]["provider_mapped_from"] == "wrapped-hindsight"
    assert status["hindsight"]["provider_mapped_from"] == "wrapped-hindsight"
    for view in PROVIDER_VIEWS:
        if view != "hindsight":
            assert snapshot[view]["provider_mapped_from"] is None
            assert status[view]["provider_mapped_from"] is None


@pytest.mark.parametrize("name", ["wrapped-hindsight", "hindsight"])
def test_disabled_wrapper_or_target_blocks_hindsight(monkeypatch, tmp_path, name):
    import asyncio

    (tmp_path / "config.yaml").write_text(
        "memory: {provider: wrapped-hindsight}\n"
        "plugins:\n  hermes-memory-ui:\n    provider_aliases: {wrapped-hindsight: hindsight}\n",
        encoding="utf-8",
    )
    module = load_plugin_api(monkeypatch, tmp_path)
    calls = []
    memory, _ = install_fake_hindsight_provider(monkeypatch, calls)
    memory.memory_provider_turned_off = lambda provider: provider == name
    monkeypatch.setattr(module, "_hindsight_client_call", lambda *_: calls.append("client"))
    monkeypatch.setattr(module, "_ensure_hindsight_local_daemon", lambda *_: calls.append("daemon"))
    status = asyncio.run(module.status())
    snapshot = asyncio.run(module.snapshot(limit=5))
    assert status["memory_provider"] == "wrapped-hindsight"
    results = [
        status["hindsight"], snapshot["hindsight"], module._hindsight_contents_payload(),
        module._hindsight_document_payload("doc"), module._hindsight_payload(query="q", mode="recall"),
        module._hindsight_payload(query="q", mode="reflect"),
    ]
    assert calls == []
    for result in results:
        assert result["provider_configured"] is True
        assert result["provider_mapped_from"] == "wrapped-hindsight"
        assert result["provider_disabled"] is True
        assert "disabled" in result["error"]


def test_disabled_providers_skip_all_adapters_including_unselected(monkeypatch, tmp_path):
    import asyncio

    import httpx
    from fastapi import FastAPI

    (tmp_path / "config.yaml").write_text("memory: {provider: graphiti-mcp-memory}\n", encoding="utf-8")
    module = load_plugin_api(monkeypatch, tmp_path)
    memory = types.ModuleType("plugins.memory")
    disabled = (set(PROVIDER_VIEWS) - {"graphiti"}) | {"graphiti-mcp-memory"}
    memory.memory_provider_turned_off = disabled.__contains__
    monkeypatch.setitem(sys.modules, "plugins.memory", memory)
    for loader in ("_resolve_holographic_db", "_load_mem0_config", "_honcho_config_payload",
                   "_load_mnemosyne_config", "_load_hindsight_config", "_load_byterover_config", "_load_graphiti_config"):
        monkeypatch.setattr(module, loader, lambda *_: pytest.fail("disabled adapter accessed"))

    app = FastAPI()
    app.include_router(module._routes)

    async def check_routes():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for path in ("/status", "/snapshot"):
                data = (await client.get(path)).json()
                assert _configured_views(data) == ["graphiti"]
                assert all(data[view]["provider_disabled"] for view in PROVIDER_VIEWS)
            for route in module._routes.routes:
                if route.path.split("/")[1] in PROVIDER_VIEWS:
                    response = await client.get(route.path, params={"query": "q", "document_id": "doc"})
                    assert response.json()["provider_disabled"] is True, route.path

    asyncio.run(check_routes())


def test_provider_alias_never_overrides_a_supported_provider_name(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: mem0\n"
        "plugins:\n"
        "  hermes-memory-ui:\n"
        "    provider_aliases:\n"
        "      mem0: hindsight\n",
        encoding="utf-8",
    )

    module = load_plugin_api(monkeypatch, tmp_path)
    import asyncio

    snapshot = asyncio.run(module.snapshot(limit=5))
    status = asyncio.run(module.status())

    assert status["memory_provider"] == "mem0"
    assert _configured_views(snapshot) == ["mem0"]
    assert _configured_views(status) == ["mem0"]
    assert snapshot["mem0"]["provider_mapped_from"] is None
    assert status["mem0"]["provider_mapped_from"] is None


def test_direct_provider_is_not_marked_as_mapped(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")

    module = load_plugin_api(monkeypatch, tmp_path)
    import asyncio

    status = asyncio.run(module.status())

    assert _configured_views(status) == ["hindsight"]
    assert status["hindsight"]["provider_mapped_from"] is None


def test_hindsight_uses_daemon_url_for_split_host_without_managing_local_daemon(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_embedded"}), encoding="utf-8")
    monkeypatch.setenv("HINDSIGHT_DAEMON_URL", "http://192.168.42.20:8888")

    module = load_plugin_api(monkeypatch, tmp_path)
    cfg = module._load_hindsight_config()

    assert cfg["_api_url"] == "http://192.168.42.20:8888"
    assert cfg["api_url"] == "http://192.168.42.20:8888"
    assert module._hindsight_should_manage_local_daemon(cfg) is False
    assert module._ensure_hindsight_local_daemon(cfg) is None


def test_hindsight_endpoint_precedence_prefers_file_then_api_env_then_daemon_env(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_embedded"}), encoding="utf-8")
    monkeypatch.setenv("HINDSIGHT_DAEMON_URL", "http://192.168.42.20:8888")

    module = load_plugin_api(monkeypatch, tmp_path)
    assert module._load_hindsight_config()["_api_url"] == "http://192.168.42.20:8888"

    monkeypatch.setenv("HINDSIGHT_API_URL", "http://192.168.42.30:8888")
    assert module._load_hindsight_config()["_api_url"] == "http://192.168.42.30:8888"

    cfg_path.write_text(json.dumps({"mode": "local_embedded", "api_url": "http://192.168.42.40:8888"}), encoding="utf-8")
    assert module._load_hindsight_config()["_api_url"] == "http://192.168.42.40:8888"


def test_hindsight_native_home_is_isolated_on_windows(monkeypatch, tmp_path):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "launch-home"))
    module = load_plugin_api(monkeypatch, tmp_path)
    assert module.os.environ["HOME"] == str(tmp_path)
    assert module.os.environ["USERPROFILE"] == str(tmp_path)


@pytest.mark.parametrize("profile", ["work", "_work", "-work", "工作"])
def test_hindsight_embedded_endpoint_uses_sdk_profile_url(monkeypatch, tmp_path, profile):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_embedded", "profile": profile}), encoding="utf-8")
    module = load_plugin_api(monkeypatch, tmp_path)
    calls = []
    sdk = types.ModuleType("hindsight_embed")

    class Manager:
        def get_url(self, profile):
            calls.append(profile)
            return "http://127.0.0.1:9177"

    sdk.get_embed_manager = lambda: Manager()
    monkeypatch.setitem(sys.modules, "hindsight_embed", sdk)

    cfg = module._load_hindsight_config()
    assert cfg["_api_url"] == "http://127.0.0.1:9177"
    assert cfg["api_url"] == "http://127.0.0.1:9177"
    assert calls == [profile]


def test_hindsight_sdk_resolves_port_after_profile_env_loses_port_key(monkeypatch, tmp_path):
    profile_env = tmp_path / ".hindsight" / "profiles" / "hermes.env"
    profile_env.parent.mkdir(parents=True)
    profile_env.write_text("HINDSIGHT_API_PORT=9177\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_embedded"}), encoding="utf-8")
    module = load_plugin_api(monkeypatch, tmp_path)
    sdk = types.ModuleType("hindsight_embed")
    calls = []

    class Manager:
        def get_url(self, profile):
            calls.append(profile)
            return "http://127.0.0.1:9177"

    sdk.get_embed_manager = lambda: Manager()
    monkeypatch.setitem(sys.modules, "hindsight_embed", sdk)
    assert module._load_hindsight_config()["_api_url"] == "http://127.0.0.1:9177"
    profile_env.write_text("HINDSIGHT_LLM_PROVIDER=openai\n", encoding="utf-8")
    assert module._load_hindsight_config()["_api_url"] == "http://127.0.0.1:9177"
    assert calls == ["hermes", "hermes"]


def test_hindsight_sdk_url_is_redacted_in_public_status(monkeypatch, tmp_path):
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_embedded"}), encoding="utf-8")
    module = load_plugin_api(monkeypatch, tmp_path)
    sdk = types.ModuleType("hindsight_embed")
    sdk.get_embed_manager = lambda: types.SimpleNamespace(
        get_url=lambda _profile: "http://user:pass@127.0.0.1:9177/?token=hindsight-secret-token"
    )
    monkeypatch.setitem(sys.modules, "hindsight_embed", sdk)

    status = module._hindsight_payload(mode="status")
    assert status["api_url"] == "http://[REDACTED]@127.0.0.1:9177/?token=[REDACTED]"
    assert "hindsight-secret-token" not in json.dumps(status) and "user:pass" not in json.dumps(status)


def test_hindsight_explicit_and_nonembedded_urls_skip_sdk_discovery(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    module = load_plugin_api(monkeypatch, tmp_path)
    sdk = types.ModuleType("hindsight_embed")
    discoveries = []
    sdk.get_embed_manager = lambda: discoveries.append("unexpected discovery") or types.SimpleNamespace(
        get_url=lambda _profile: "http://127.0.0.1:9177"
    )
    monkeypatch.setitem(sys.modules, "hindsight_embed", sdk)
    cfg_path.write_text(json.dumps({"mode": "local_embedded", "api_url": "https://user:pass@example.test/?token=private"}), encoding="utf-8")
    cfg = module._load_hindsight_config()
    assert cfg["_api_url"] == "https://user:pass@example.test/?token=private"
    assert "private" not in cfg["api_url"] and "user:pass" not in cfg["api_url"]
    cfg_path.write_text(json.dumps({"mode": "local_embedded"}), encoding="utf-8")
    monkeypatch.setenv("HINDSIGHT_DAEMON_URL", "http://192.0.2.20:8888")
    assert module._load_hindsight_config()["_api_url"] == "http://192.0.2.20:8888"
    monkeypatch.setenv("HINDSIGHT_API_URL", "http://192.0.2.30:8888")
    assert module._load_hindsight_config()["_api_url"] == "http://192.0.2.30:8888"
    monkeypatch.delenv("HINDSIGHT_API_URL")
    monkeypatch.delenv("HINDSIGHT_DAEMON_URL")
    cfg_path.write_text(json.dumps({"mode": "local_external"}), encoding="utf-8")
    assert module._load_hindsight_config()["_api_url"] == "http://localhost:8888"
    cfg_path.write_text(json.dumps({"mode": "cloud"}), encoding="utf-8")
    assert module._load_hindsight_config()["_api_url"] == module.HINDSIGHT_DEFAULT_CLOUD_URL
    assert discoveries == []


@pytest.mark.parametrize("assignment", ["HINDSIGHT_API_PORT=9333", "export HINDSIGHT_API_PORT=9333"])
@pytest.mark.parametrize("profile", ["work", "_work", "-work", "工作"])
def test_hindsight_embedded_env_port_fallback_without_sdk(monkeypatch, tmp_path, profile, assignment):
    profile_env = tmp_path / ".hindsight" / "profiles" / f"{profile}.env"
    profile_env.parent.mkdir(parents=True)
    profile_env.write_text(assignment + "\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_embedded", "profile": profile}), encoding="utf-8")
    module = load_plugin_api(monkeypatch, tmp_path)

    assert module._load_hindsight_config()["_api_url"] == "http://127.0.0.1:9333"


def test_hindsight_embedded_env_port_fallback_after_sdk_failure(monkeypatch, tmp_path):
    profile_env = tmp_path / ".hindsight" / "profiles" / "hermes.env"
    profile_env.parent.mkdir(parents=True)
    profile_env.write_text("HINDSIGHT_API_PORT=9444\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local"}), encoding="utf-8")
    module = load_plugin_api(monkeypatch, tmp_path)
    sdk = types.ModuleType("hindsight_embed")
    sdk.get_embed_manager = lambda: (_ for _ in ()).throw(RuntimeError("SDK unavailable"))
    monkeypatch.setitem(sys.modules, "hindsight_embed", sdk)

    assert module._load_hindsight_config()["_api_url"] == "http://127.0.0.1:9444"


def test_hindsight_embedded_env_fallback_isolated_by_home(monkeypatch, tmp_path):
    for name, port in (("first", 9333), ("second", 9444)):
        home = tmp_path / name
        profile_env = home / ".hindsight" / "profiles" / "work.env"
        profile_env.parent.mkdir(parents=True)
        profile_env.write_text(f"HINDSIGHT_API_PORT={port}\n", encoding="utf-8")
        cfg_path = home / "hindsight" / "config.json"
        cfg_path.parent.mkdir()
        cfg_path.write_text(json.dumps({"mode": "local_embedded", "profile": "work"}), encoding="utf-8")
        module = load_plugin_api(monkeypatch, home)
        assert module._load_hindsight_config()["_api_url"] == f"http://127.0.0.1:{port}"


def test_hindsight_unsafe_profile_skips_sdk_lookup(monkeypatch, tmp_path):
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_embedded", "profile": "../other"}), encoding="utf-8")
    module = load_plugin_api(monkeypatch, tmp_path)
    sdk = types.ModuleType("hindsight_embed")
    calls = []
    sdk.get_embed_manager = lambda: types.SimpleNamespace(
        get_url=lambda profile: calls.append(profile) or "http://127.0.0.1:9177"
    )
    monkeypatch.setitem(sys.modules, "hindsight_embed", sdk)

    assert module._load_hindsight_config()["_api_url"] == module.HINDSIGHT_DEFAULT_LOCAL_URL
    assert calls == []


@pytest.mark.parametrize("profile,port", [
    ("../other", "9333"),
    ("work/name", "9333"),
    ("work", "0"),
    ("work", "65536"),
    ("work", "not-a-port"),
    ("work", "9" * 5000),
])
def test_hindsight_embedded_env_fallback_rejects_unsafe_profile_or_port(monkeypatch, tmp_path, profile, port):
    profile_env = tmp_path / ".hindsight" / "profiles" / "work.env"
    profile_env.parent.mkdir(parents=True)
    profile_env.write_text(f"HINDSIGHT_API_PORT={port}\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_embedded", "profile": profile}), encoding="utf-8")
    module = load_plugin_api(monkeypatch, tmp_path)

    assert module._load_hindsight_config()["_api_url"] == module.HINDSIGHT_DEFAULT_LOCAL_URL


def test_hindsight_local_daemon_uses_resolved_binary_when_path_is_constrained(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_embedded", "profile": "test-profile"}), encoding="utf-8")
    fake_bin = tmp_path / "venv" / "bin"
    fake_bin.mkdir(parents=True)
    fake_executable = fake_bin / "python"
    fake_executable.write_text("", encoding="utf-8")
    fake_hindsight_embed = fake_bin / "hindsight-embed"
    fake_hindsight_embed.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_hindsight_embed.chmod(0o755)
    calls = []

    module = load_plugin_api(monkeypatch, tmp_path)
    monkeypatch.setattr(module.sys, "executable", str(fake_executable))
    monkeypatch.setattr(module.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "stale-profile"))

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    cfg = module._load_hindsight_config()

    assert module._ensure_hindsight_local_daemon(cfg) is None
    assert calls[0][0] == [str(fake_hindsight_embed), "-p", "test-profile", "daemon", "start"]
    assert calls[0][1]["env"]["HERMES_HOME"] == str(tmp_path)
    assert calls[0][1]["text"] is True
    assert calls[0][1]["encoding"] == "utf-8"
    assert calls[0][1]["errors"] == "replace"
    assert calls[0][1]["timeout"] == 60
    assert calls[0][1]["creationflags"] == getattr(module.subprocess, "CREATE_NO_WINDOW", 0)


def test_hindsight_daemon_start_decodes_invalid_output_and_redacts_error(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)
    real_run = module.subprocess.run
    monkeypatch.setattr(module, "_resolve_hindsight_embed", lambda: ("synthetic-daemon", {}))

    def run_synthetic(_cmd, **kwargs):
        return real_run(
            [sys.executable, "-B", "-c", "import sys; sys.stderr.buffer.write(b'\\xffdaemon reported api_key=private\\n'); sys.exit(1)"],
            **kwargs,
        )

    monkeypatch.setattr(module.subprocess, "run", run_synthetic)

    error = module._ensure_hindsight_local_daemon({"mode": "local_embedded", "profile": "work", "_api_url": "http://127.0.0.1:9333"})

    assert "daemon reported" in error
    assert "api_key=[REDACTED]" in error
    assert "private" not in error


def test_hindsight_local_daemon_reports_safe_diagnostics_when_binary_missing(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_embedded"}), encoding="utf-8")

    module = load_plugin_api(monkeypatch, tmp_path)
    monkeypatch.setenv("PATH", "/nonexistent")
    missing_python = tmp_path / "missing" / "python"
    missing_binary = tmp_path / "missing" / "hindsight-embed"
    monkeypatch.setattr(module.sys, "executable", str(missing_python))
    monkeypatch.setattr(module, "_hindsight_embed_candidates", lambda: [missing_binary])
    cfg = module._load_hindsight_config()

    error = module._ensure_hindsight_local_daemon(cfg)

    assert "hindsight-embed command not found" in error
    assert "checked_paths" in error
    assert str(missing_binary) in error
    assert "api_key" not in error.lower()
    assert "secret" not in error.lower()


def test_hindsight_api_url_is_redacted_in_public_payloads(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({
        "mode": "cloud",
        "api_url": "https://user:pass@example.test/v1?api_key=url-secret&token=tok-secret&debug=true",
        "apiKey": "hindsight-secret",
        "bank_id": "dashboard-bank",
    }), encoding="utf-8")

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._hindsight_payload(mode="status")

    assert payload["api_url"] == "https://[REDACTED]@example.test/v1?api_key=[REDACTED]&token=[REDACTED]&debug=true"
    dumped = json.dumps(payload)
    assert "user:pass" not in dumped
    assert "url-secret" not in dumped
    assert "tok-secret" not in dumped
    assert "hindsight-secret" not in dumped


def test_hindsight_api_url_redacts_hyphenated_secret_query_keys(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)

    redacted = module._redact_url(
        "https://example.test/v1?api-key=first&client-secret=second&access-token=third&debug=true"
    )

    assert redacted == (
        "https://example.test/v1?api-key=[REDACTED]&client-secret=[REDACTED]"
        "&access-token=[REDACTED]&debug=true"
    )


def test_hindsight_api_url_redacts_prefixed_secret_query_keys(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)

    redacted = module._redact_url(
        "https://example.test/v1?x-api-key=first&oauth-token=second&debug=true"
    )

    assert redacted == (
        "https://example.test/v1?x-api-key=[REDACTED]&oauth-token=[REDACTED]&debug=true"
    )


def test_hindsight_config_does_not_fall_back_outside_active_profile(monkeypatch, tmp_path):
    system_home = tmp_path / "system-home"
    legacy_path = system_home / ".hindsight" / "config.json"
    legacy_path.parent.mkdir(parents=True)
    legacy_path.write_text(
        json.dumps({"apiKey": "other-profile-secret", "bank_id": "other-profile-bank"}),
        encoding="utf-8",
    )
    active_profile = tmp_path / "active-profile"
    active_profile.mkdir()
    module = load_plugin_api(monkeypatch, active_profile)
    monkeypatch.setenv("HOME", str(system_home))
    monkeypatch.setenv("USERPROFILE", str(system_home))
    config = module._load_hindsight_config()

    assert config["config_path"] == str(active_profile / "hindsight" / "config.json")
    assert config["config_exists"] is False
    assert config["bank_id"] == "hermes"
    assert "other-profile-secret" not in json.dumps(config)


def test_hindsight_recall_and_reflect_use_provider_without_retain(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "cloud", "apiKey": "secret", "bank_id": "test-bank", "recall_budget": "high"}), encoding="utf-8")
    calls = []
    install_fake_hindsight_provider(monkeypatch, calls)

    module = load_plugin_api(monkeypatch, tmp_path)
    recall = module._hindsight_payload(query="dashboard", limit=1, mode="recall")
    reflect = module._hindsight_payload(query="dashboard", mode="reflect")

    assert recall["result_count"] == 1
    assert recall["results"][0]["text"] == "Hindsight memory result"
    assert recall["results"][0]["score"] == 0.87
    assert reflect["reflection"] == "Hindsight reflection"
    assert ("arecall", {"bank_id": "test-bank", "query": "dashboard", "budget": "high", "max_tokens": 1234, "tags": ["dashboard"], "tags_match": "all"}) in calls
    assert ("areflect", {"bank_id": "test-bank", "query": "dashboard", "budget": "high"}) in calls
    assert "secret" not in json.dumps(recall)
    assert not any(call and call[0] == "aretain" for call in calls)


def test_hindsight_catalog_resolver_serves_recall_and_reflect(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    calls = []
    memory, catalog = install_fake_hindsight_provider(monkeypatch, calls)
    catalog.__name__ = "_hermes_user_memory.hindsight__source_test"
    memory.import_provider_module = lambda name: calls.append(("resolve", name)) or catalog
    monkeypatch.delitem(sys.modules, "plugins.memory.hindsight")
    module = load_plugin_api(monkeypatch, tmp_path)

    recall = module._hindsight_payload(query="dashboard", mode="recall")
    reflect = module._hindsight_payload(query="dashboard", mode="reflect")

    assert recall["error"] is None and recall["result_count"] == 2
    assert reflect["error"] is None and reflect["reflection"] == "Hindsight reflection"
    assert [call for call in calls if call[0] == "resolve"] == [("resolve", "hindsight")] * 2
    assert [call for call in calls if call[0] == "shutdown"] == [("shutdown",)] * 2
    assert ("initialize", {"session_id": "dashboard", "hermes_home": str(tmp_path), "platform": "dashboard"}) in calls


def test_hindsight_resolver_failure_is_redacted_without_bundled_fallback(monkeypatch, tmp_path):
    memory, bundled = install_fake_hindsight_provider(monkeypatch, [])

    def fail(_name):
        raise RuntimeError("provider failed at https://user:pass@example.test/?api_key=hindsight-secret-token")

    memory.import_provider_module = fail
    module = load_plugin_api(monkeypatch, tmp_path)
    result = module._hindsight_payload(query="dashboard", mode="recall")

    assert "provider failed" in result["error"]
    assert "hindsight-secret-token" not in json.dumps(result)
    assert "user:pass" not in json.dumps(result)
    assert "[REDACTED]" in result["error"]


def test_hindsight_snapshot_and_status_include_config_without_querying(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_external", "api_key": "secret", "api_url": "http://127.0.0.1:8888", "bank_id": "snap-bank"}), encoding="utf-8")

    module = load_plugin_api(monkeypatch, tmp_path)
    import asyncio

    snapshot = asyncio.run(module.snapshot(limit=5))
    status = asyncio.run(module.status())

    assert snapshot["hindsight"]["provider_configured"] is True
    assert snapshot["hindsight"]["operation"] == "status"
    assert snapshot["hindsight"]["results"] == []
    assert status["hindsight"]["provider_configured"] is True
    assert status["hindsight"]["mode"] == "local_external"
    assert status["hindsight"]["bank_id"] == "snap-bank"
    assert "secret" not in json.dumps(snapshot)
    assert "secret" not in json.dumps(status)



def test_hindsight_contents_lists_client_memories_and_documents(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_external", "api_url": "http://127.0.0.1:8888", "bank_id": "demo-bank"}), encoding="utf-8")
    calls = []

    class FakeApi:
        def __init__(self, name):
            self.name = name

        async def get_agent_stats(self, **kwargs):
            calls.append(("stats", kwargs))
            return types.SimpleNamespace(total_nodes=1, total_documents=1)

        async def list_memories(self, **kwargs):
            calls.append(("list_memories", kwargs))
            return types.SimpleNamespace(items=[types.SimpleNamespace(id="m1", text="Hindsight dashboard memory", type="world")], total=1)

        async def list_documents(self, **kwargs):
            calls.append(("list_documents", kwargs))
            return types.SimpleNamespace(items=[types.SimpleNamespace(id="d1", text_length=32, memory_unit_count=0)], total=1)

        async def get_document(self, **kwargs):
            calls.append(("get_document", kwargs))
            return types.SimpleNamespace(id="d1", original_text="Dashboard source document", memory_unit_count=0, tags=["demo"])

    class FakeHindsight:
        def __init__(self, base_url, api_key=None, timeout=300.0, user_agent=None):
            calls.append(("init", base_url, api_key, timeout, user_agent))
            self.banks = FakeApi("banks")
            self.memory = FakeApi("memory")
            self.documents = FakeApi("documents")

        async def aclose(self):
            calls.append(("close",))

    fake_client = types.ModuleType("hindsight_client")
    fake_client.Hindsight = FakeHindsight
    monkeypatch.setitem(sys.modules, "hindsight_client", fake_client)
    module = load_plugin_api(monkeypatch, tmp_path)

    payload = module._hindsight_contents_payload(limit=10, search="dashboard")

    assert payload["memory_count"] == 1
    assert payload["document_count"] == 1
    assert payload["memories"][0]["text"] == "Hindsight dashboard memory"
    doc = payload["documents"][0]
    assert doc["id"] == "d1"
    assert doc["text"] == ""
    assert doc["text_loaded"] is False
    assert doc["metadata"]["text_length"] == 32
    assert any(call[0] == "list_memories" for call in calls)
    assert any(call[0] == "list_documents" for call in calls)
    assert not any(call[0] == "get_document" for call in calls)
    assert not any("/v1/default" in str(call) for call in calls)


def install_fake_hindsight_documents(monkeypatch, tmp_path, calls, items, full_text):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "local_external", "api_url": "http://127.0.0.1:8888", "bank_id": "demo-bank"}), encoding="utf-8")

    class FakeApi:
        async def get_agent_stats(self, **kwargs):
            return types.SimpleNamespace(total_nodes=0, total_documents=len(items))

        async def list_memories(self, **kwargs):
            return types.SimpleNamespace(items=[], total=0)

        async def list_documents(self, **kwargs):
            calls.append(("list_documents", kwargs))
            return types.SimpleNamespace(items=items, total=len(items))

        async def get_document(self, **kwargs):
            calls.append(("get_document", kwargs))
            return types.SimpleNamespace(id=kwargs["document_id"], original_text=full_text, memory_unit_count=2, tags=["chat"])

    class FakeHindsight:
        def __init__(self, base_url, api_key=None, timeout=300.0, user_agent=None):
            self.banks = self.memory = self.documents = FakeApi()

        async def aclose(self):
            pass

    fake_client = types.ModuleType("hindsight_client")
    fake_client.Hindsight = FakeHindsight
    monkeypatch.setitem(sys.modules, "hindsight_client", fake_client)
    return load_plugin_api(monkeypatch, tmp_path)


def test_hindsight_contents_never_fetches_full_document_text(monkeypatch, tmp_path):
    calls = []
    items = [
        types.SimpleNamespace(id=f"chat-{n}", text_length=50_000, memory_unit_count=3, tags=["chat"], matched_fields=None)
        for n in range(30)
    ]
    module = install_fake_hindsight_documents(monkeypatch, tmp_path, calls, items, "x" * 50_000)

    payload = module._hindsight_contents_payload(limit=25)

    assert payload["document_count"] == 25
    assert payload["total_documents"] == 30
    assert [call[0] for call in calls] == ["list_documents"]
    assert calls[0][1]["limit"] == 25
    assert calls[0][1]["q"] is None
    assert len(json.dumps(payload)) < 20_000
    assert all(doc["text"] == "" and doc["metadata"]["text_length"] == 50_000 for doc in payload["documents"])


def test_hindsight_contents_search_is_delegated_to_server_text_match(monkeypatch, tmp_path):
    calls = []
    items = [types.SimpleNamespace(id="chat-7", text_length=90_000, memory_unit_count=1, tags=[], matched_fields=["original_text"])]
    module = install_fake_hindsight_documents(monkeypatch, tmp_path, calls, items, "needle deep inside")

    payload = module._hindsight_contents_payload(limit=10, search="needle")

    assert calls == [("list_documents", {"bank_id": "demo-bank", "q": "needle", "limit": 10, "offset": 0, "_request_timeout": calls[0][1]["_request_timeout"]})]
    assert [doc["id"] for doc in payload["documents"]] == ["chat-7"]
    assert payload["documents"][0]["metadata"]["matched_fields"] == ["original_text"]


def test_hindsight_document_route_is_a_sync_handler(monkeypatch, tmp_path):
    # A sync def runs in FastAPI's threadpool, so a slow Hindsight call cannot block the event loop.
    import inspect
    module = install_fake_hindsight_documents(monkeypatch, tmp_path, [], [], "x")
    assert not inspect.iscoroutinefunction(module.hindsight_document)


def test_hindsight_document_payload_loads_full_text_for_one_document(monkeypatch, tmp_path):
    calls = []
    module = install_fake_hindsight_documents(monkeypatch, tmp_path, calls, [], "full conversation " * 1000)

    payload = module._hindsight_document_payload("chat/7")

    assert [call[0] for call in calls] == ["get_document"]
    assert calls[0][1]["document_id"] == "chat/7"
    assert payload["document"]["id"] == "chat/7"
    assert payload["document"]["text"] == "full conversation " * 1000
    assert payload["document"]["text_loaded"] is True
    assert payload["error"] is None


def test_hindsight_document_payload_parses_retained_conversations_into_messages(monkeypatch, tmp_path):
    transcript = json.dumps([
        {"role": "user", "content": "User: hello", "timestamp": "2026-12-10T23:02:02+11:00"},
        {"role": "tool", "content": "Tool call: web_search(query=x)\\nTool call: skill_view(name=y)"},
        {"role": "assistant", "content": "Assistant: line one\\nline two"},
        "not a message",
    ])
    module = install_fake_hindsight_documents(monkeypatch, tmp_path, [], [], transcript)

    document = module._hindsight_document_payload("chat-1")["document"]

    assert document["text"] == transcript
    assert document["messages"] == [
        {"role": "user", "content": "User: hello", "timestamp": "2026-12-10T23:02:02+11:00"},
        {"role": "tool", "content": "Tool call: web_search(query=x)\nTool call: skill_view(name=y)", "timestamp": None},
        {"role": "assistant", "content": "Assistant: line one\nline two", "timestamp": None},
    ]


@pytest.mark.parametrize("text", ["plain prose document", '{"role": "user"}', "[1, 2]", "[]", "[{bad json"])
def test_hindsight_document_payload_leaves_non_conversations_as_text(monkeypatch, tmp_path, text):
    module = install_fake_hindsight_documents(monkeypatch, tmp_path, [], [], text)

    document = module._hindsight_document_payload("doc-1")["document"]

    assert document["text"] == text
    assert document["messages"] == []


def test_hindsight_document_payload_requires_an_id(monkeypatch, tmp_path):
    calls = []
    module = install_fake_hindsight_documents(monkeypatch, tmp_path, calls, [], "")

    payload = module._hindsight_document_payload("  ")

    assert payload["document"] is None
    assert "document_id" in payload["error"]
    assert calls == []


@pytest.mark.parametrize("transport_error", [
    ConnectionResetError("connection reset by peer"),
    type("ClientConnectorError", (OSError,), {"__module__": "aiohttp.client_exceptions"})("Cannot connect to host localhost:9177"),
    RuntimeError("Cannot connect to host localhost:9177"),
])
def test_hindsight_contents_retries_transport_with_fresh_closed_client(monkeypatch, tmp_path, transport_error):
    module = load_plugin_api(monkeypatch, tmp_path)
    calls = []
    client_module = types.ModuleType("hindsight_client")

    class Client:
        def __init__(self, **kwargs):
            self.number = len([call for call in calls if call[0] == "init"]) + 1
            calls.append(("init", self.number, kwargs["base_url"]))

        async def aclose(self):
            calls.append(("close", self.number))

    client_module.Hindsight = Client
    monkeypatch.setitem(sys.modules, "hindsight_client", client_module)
    monkeypatch.setattr(module, "_resolve_hindsight_embed", lambda: ("synthetic-daemon", {}))
    monkeypatch.setattr(module.subprocess, "run", lambda *_args, **_kwargs: calls.append(("start",)) or types.SimpleNamespace(returncode=0))

    async def fetch(client):
        calls.append(("fetch", client.number))
        if client.number == 1:
            raise transport_error
        return "ready"

    cfg = {"mode": "local_embedded", "profile": "work", "_api_url": "http://127.0.0.1:9177"}
    assert module._hindsight_client_call(cfg, fetch) == "ready"
    assert calls == [
        ("init", 1, "http://127.0.0.1:9177"), ("fetch", 1), ("close", 1),
        ("start",), ("init", 2, "http://127.0.0.1:9177"), ("fetch", 2), ("close", 2),
    ]


def test_hindsight_contents_winerror_64_retries_once_and_closes_both(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)
    events = []
    client_module = types.ModuleType("hindsight_client")

    class Client:
        def __init__(self, **_kwargs):
            events.append("init")

        async def aclose(self):
            events.append("close")

    client_module.Hindsight = Client
    monkeypatch.setitem(sys.modules, "hindsight_client", client_module)
    monkeypatch.setattr(module, "_ensure_hindsight_local_daemon", lambda _cfg: events.append("start") or None)

    async def fail(_client):
        events.append("fetch")
        error = OSError("The specified network name is no longer available")
        error.winerror = 64
        raise error

    cfg = {"mode": "local_embedded", "_api_url": "http://localhost:9177"}
    with pytest.raises(OSError):
        module._hindsight_client_call(cfg, fail)
    assert events == ["init", "fetch", "close", "start", "init", "fetch", "close"]


@pytest.mark.parametrize("mode,url,error", [
    ("local_external", "http://127.0.0.1:8888", ConnectionRefusedError("connection refused")),
    ("cloud", "https://example.test", ConnectionResetError("connection reset")),
    ("local_embedded", "https://example.test", ConnectionResetError("connection reset")),
    ("local_embedded", "http://localhost:9177", RuntimeError("authentication failed")),
    ("local_embedded", "http://localhost:9177", ValueError("invalid request")),
    ("local_embedded", "http://localhost:9177", type("HttpError", (Exception,), {"status_code": 401})("connection refused")),
    ("local_embedded", "http://localhost:9177", type("ApiException", (Exception,), {"status": 403})("Cannot connect to upstream LLM")),
])
def test_hindsight_contents_does_not_retry_remote_or_nontransport(monkeypatch, tmp_path, mode, url, error):
    module = load_plugin_api(monkeypatch, tmp_path)
    events = []
    client_module = types.ModuleType("hindsight_client")

    class Client:
        def __init__(self, **_kwargs):
            events.append("init")

        async def aclose(self):
            events.append("close")

    client_module.Hindsight = Client
    monkeypatch.setitem(sys.modules, "hindsight_client", client_module)
    monkeypatch.setattr(module, "_ensure_hindsight_local_daemon", lambda _cfg: events.append("start") or None)

    async def fail(_client):
        events.append("fetch")
        raise error

    with pytest.raises(type(error)):
        module._hindsight_client_call({"mode": mode, "_api_url": url}, fail)
    assert events == ["init", "fetch", "close"]


def test_hindsight_contents_start_failure_stops_after_first_client(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)
    events = []
    client_module = types.ModuleType("hindsight_client")

    class Client:
        def __init__(self, **_kwargs):
            events.append("init")

        async def aclose(self):
            events.append("close")

    client_module.Hindsight = Client
    monkeypatch.setitem(sys.modules, "hindsight_client", client_module)
    monkeypatch.setattr(module, "_ensure_hindsight_local_daemon", lambda _cfg: events.append("start") or "daemon failed")

    async def fail(_client):
        events.append("fetch")
        raise ConnectionRefusedError("connection refused")

    with pytest.raises(RuntimeError, match="daemon failed"):
        module._hindsight_client_call({"mode": "local_embedded", "_api_url": "http://localhost:9177"}, fail)
    assert events == ["init", "fetch", "close", "start"]


def test_hindsight_recall_does_not_fall_back_to_documents(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: hindsight\n", encoding="utf-8")
    cfg_path = tmp_path / "hindsight" / "config.json"
    cfg_path.parent.mkdir()
    cfg_path.write_text(json.dumps({"mode": "cloud", "apiKey": "secret", "bank_id": "test-bank", "recall_budget": "high"}), encoding="utf-8")
    install_fake_hindsight_provider(monkeypatch, [])
    module = load_plugin_api(monkeypatch, tmp_path)

    class EmptyRecallProvider:
        _bank_id = "test-bank"
        _budget = "high"
        _recall_max_tokens = 1234
        _recall_tags = None
        _recall_tags_match = "any"
        _recall_types = None

        def _run_hindsight_operation(self, fn):
            return fn(self)

        def arecall(self, **kwargs):
            return types.SimpleNamespace(results=[])

    monkeypatch.setattr(module, "_make_hindsight_provider", lambda: EmptyRecallProvider())

    def fake_contents(*_args, **_kwargs):
        raise AssertionError("recall should not query source documents as fallback")

    monkeypatch.setattr(module, "_hindsight_contents_payload", fake_contents)
    payload = module._hindsight_payload(query="dashboard", limit=5, mode="recall")

    assert payload["result_source"] == "hindsight_recall"
    assert payload["result_count"] == 0
    assert payload["results"] == []
    assert "secret" not in json.dumps(payload)

def create_mnemosyne_db(tmp_path):
    db_dir = tmp_path / "mnemosyne" / "data"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "mnemosyne.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE episodic_memory (
            rowid INTEGER,
            id TEXT,
            content TEXT,
            source TEXT,
            timestamp TEXT,
            session_id TEXT,
            importance REAL,
            metadata_json TEXT,
            created_at TEXT,
            tier INTEGER,
            memory_type TEXT,
            recall_count INTEGER,
            trust_tier TEXT
        )
        """
    )
    conn.execute(
        """
        INSERT INTO episodic_memory
        VALUES (1, 'm1', 'Mnemosyne dashboard memory about recall quality', 'test', '2026-05-20T10:00:00Z',
                's1', 0.9, '{"topic":"dashboard"}', '2026-05-20T10:00:00Z', 1, 'experience', 2, 'STATED')
        """
    )
    conn.execute(
        """
        CREATE TABLE memoria_facts (
            id INTEGER,
            session_id TEXT,
            fact_type TEXT,
            key TEXT,
            value TEXT,
            context_snippet TEXT,
            importance REAL,
            timestamp TEXT
        )
        """
    )
    conn.execute(
        """
        INSERT INTO memoria_facts
        VALUES (1, 's1', 'preference', 'memory_provider', 'mnemosyne',
                'dashboard should show Mnemosyne facts', 0.8, '2026-05-20T10:00:01Z')
        """
    )
    conn.execute("CREATE TABLE vec_episodes_rowids (rowid INTEGER, id TEXT, chunk_id INTEGER, chunk_offset INTEGER)")
    conn.execute("INSERT INTO vec_episodes_rowids VALUES (1, 'm1', 1, 0)")
    conn.commit()
    conn.close()
    return db_path


def test_mnemosyne_sql_identifier_quoting_handles_unusual_names_and_search(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)
    table = 'memory "archive" / α'
    content_column = 'content "quoted" / β'
    order_column = 'created at "UTC"'
    quoted_table = module._quote_sqlite_identifier(table)
    quoted_content = module._quote_sqlite_identifier(content_column)
    quoted_order = module._quote_sqlite_identifier(order_column)

    assert quoted_table == '"memory ""archive"" / α"'
    assert quoted_content == '"content ""quoted"" / β"'

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(f"CREATE TABLE {quoted_table} ({quoted_content} TEXT, {quoted_order} TEXT)")
    conn.executemany(
        f"INSERT INTO {quoted_table} VALUES (?, ?)",
        [("first needle", "2026-01-01"), ("newest needle", "2026-02-01"), ("unrelated", "2026-03-01")],
    )

    assert module._mnemosyne_table_exists(conn, table) is True
    assert module._mnemosyne_table_count(conn, table) == 3
    assert module._mnemosyne_columns(conn, table) == [content_column, order_column]

    where, params = module._mnemosyne_where("needle", [content_column], [content_column])
    order = module._mnemosyne_order_clause([order_column], [order_column])
    rows = conn.execute(
        f"SELECT {quoted_content} FROM {quoted_table} {where} {order}",
        params,
    ).fetchall()

    assert params == ["%needle%"]
    assert [row[content_column] for row in rows] == ["newest needle", "first needle"]

    injection_where, injection_params = module._mnemosyne_where(
        'needle" OR 1=1 --',
        [content_column],
        [content_column],
    )
    assert conn.execute(
        f"SELECT {quoted_content} FROM {quoted_table} {injection_where}",
        injection_params,
    ).fetchall() == []


def install_fake_mnemosyne_provider(monkeypatch, calls):
    fake_plugins = types.ModuleType("plugins")
    fake_memory = types.ModuleType("plugins.memory")
    fake_mnemosyne = types.ModuleType("plugins.memory.mnemosyne")

    class FakeProvider:
        def __init__(self):
            calls.append(("construct",))

        def initialize(self, session_id, **kwargs):
            calls.append(("initialize", session_id, kwargs))

        def handle_tool_call(self, tool_name, args, **kwargs):
            calls.append(("handle_tool_call", tool_name, args, kwargs))
            return json.dumps({
                "query": args["query"],
                "count": 1,
                "results": [{
                    "id": "r1",
                    "content": "Mnemosyne recall result",
                    "score": 0.93,
                    "source": "episodic_memory",
                    "metadata": {"scope": "dashboard"},
                }],
            })

        def prefetch(self, query, session_id=""):
            calls.append(("prefetch", query, session_id))
            return "Injected Mnemosyne context for " + query

        def shutdown(self):
            calls.append(("shutdown",))

    fake_mnemosyne.MnemosyneMemoryProvider = FakeProvider
    monkeypatch.setitem(sys.modules, "plugins", fake_plugins)
    monkeypatch.setitem(sys.modules, "plugins.memory", fake_memory)
    monkeypatch.setitem(sys.modules, "plugins.memory.mnemosyne", fake_mnemosyne)


def test_mnemosyne_loader_uses_catalog_resolver_without_lifecycle(monkeypatch, tmp_path):
    calls = []
    install_fake_mnemosyne_provider(monkeypatch, calls)
    catalog = sys.modules["plugins.memory.mnemosyne"]
    monkeypatch.setitem(sys.modules, "plugins.memory.mnemosyne", None)
    memory = sys.modules["plugins.memory"]
    memory.import_provider_module = lambda name: calls.append(("resolve", name)) or catalog
    module = load_plugin_api(monkeypatch, tmp_path)

    assert module._load_mnemosyne_provider_class() is catalog.MnemosyneMemoryProvider
    assert calls == [("resolve", "mnemosyne")]


@pytest.mark.parametrize("use_resolver", [True, False])
def test_mnemosyne_loader_unwraps_catalog_registration_without_calling_it(monkeypatch, tmp_path, use_resolver):
    calls = []
    install_fake_mnemosyne_provider(monkeypatch, calls)
    provider_cls = sys.modules["plugins.memory.mnemosyne"].MnemosyneMemoryProvider
    implementation_file = tmp_path / "mnemosyne_hermes.py"
    implementation_file.write_text(
        "def register_memory_provider(ctx):\n"
        "    calls.append(('register_memory_provider',))\n"
        "    raise AssertionError('Registration must not run during class loading')\n"
        "register = register_memory_provider\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("mnemosyne_hermes", implementation_file)
    assert spec is not None and spec.loader is not None
    implementation = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(implementation)
    implementation.MnemosyneMemoryProvider = provider_cls
    implementation.calls = calls
    monkeypatch.setitem(sys.modules, "mnemosyne_hermes", implementation)
    monkeypatch.setitem(sys.modules, "plugins.memory.mnemosyne", None)
    monkeypatch.setitem(sys.modules, "hermes_memory_provider", None)
    plugin_file = tmp_path / "plugins" / "mnemosyne" / "__init__.py"
    plugin_file.parent.mkdir(parents=True)
    plugin_file.write_text(
        "from mnemosyne_hermes import register, register_memory_provider\n"
        "__all__ = ['register', 'register_memory_provider']\n",
        encoding="utf-8",
    )
    if use_resolver:
        spec = importlib.util.spec_from_file_location("fixture_mnemosyne_catalog", plugin_file)
        assert spec is not None and spec.loader is not None
        wrapper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wrapper)
        memory = sys.modules["plugins.memory"]
        memory.import_provider_module = lambda name: calls.append(("resolve", name)) or wrapper
    module = load_plugin_api(monkeypatch, tmp_path)

    assert module._load_mnemosyne_provider_class() is implementation.MnemosyneMemoryProvider
    assert calls == ([("resolve", "mnemosyne")] if use_resolver else [])

    recall = module._mnemosyne_payload(query="catalog", limit=2, mode="recall")
    prefetch = module._mnemosyne_payload(query="catalog", mode="prefetch")
    assert recall["error"] is None
    assert recall["results"][0]["text"] == "Mnemosyne recall result"
    assert prefetch["error"] is None
    assert prefetch["context"] == "Injected Mnemosyne context for catalog"
    assert sum(call[0] == "construct" for call in calls) == 2
    assert sum(call[0] == "initialize" for call in calls) == 2
    assert sum(call[0] == "shutdown" for call in calls) == 2
    assert not any(call[0] == "register_memory_provider" for call in calls)


@pytest.mark.parametrize("error_type", [ImportError, RuntimeError])
def test_mnemosyne_resolver_errors_do_not_use_legacy_fallback(monkeypatch, tmp_path, error_type):
    calls = []
    install_fake_mnemosyne_provider(monkeypatch, calls)
    module = load_plugin_api(monkeypatch, tmp_path)

    def fail(name):
        calls.append(("resolve", name))
        raise error_type("catalog provider unavailable: api_key=fixture-secret")

    sys.modules["plugins.memory"].import_provider_module = fail
    with pytest.raises(error_type, match="catalog provider unavailable"):
        module._load_mnemosyne_provider_class()
    payload = module._mnemosyne_payload(query="catalog", mode="recall")
    assert "catalog provider unavailable" in payload["error"]
    assert "fixture-secret" not in payload["error"]
    assert calls == [("resolve", "mnemosyne"), ("resolve", "mnemosyne")]


@pytest.mark.parametrize("package_name", ["mnemosyne_hermes", "hermes_memory_provider"])
def test_mnemosyne_loader_supports_standalone_packages_on_older_hosts(monkeypatch, tmp_path, package_name):
    calls = []
    install_fake_mnemosyne_provider(monkeypatch, calls)
    implementation = sys.modules["plugins.memory.mnemosyne"]
    monkeypatch.setitem(sys.modules, "plugins.memory.mnemosyne", None)
    monkeypatch.setitem(sys.modules, "mnemosyne_hermes", None)
    monkeypatch.setitem(sys.modules, "hermes_memory_provider", None)
    monkeypatch.setitem(sys.modules, package_name, implementation)
    module = load_plugin_api(monkeypatch, tmp_path)

    assert module._load_mnemosyne_provider_class() is implementation.MnemosyneMemoryProvider
    assert calls == []


def test_mnemosyne_contents_reads_local_db_without_writes(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: mnemosyne\n", encoding="utf-8")
    db_path = create_mnemosyne_db(tmp_path)

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._mnemosyne_contents_payload(limit=5, search="dashboard")

    assert payload["provider_configured"] is True
    assert payload["db_path"] == str(db_path)
    assert payload["db_exists"] is True
    assert payload["table_counts"]["episodic_memory"] == 1
    assert payload["total_memories"] == 1
    assert payload["vector_rows"] == 1
    assert payload["memory_count"] == 1
    assert payload["memories"][0]["text"] == "Mnemosyne dashboard memory about recall quality"
    assert payload["fact_count"] == 1
    assert payload["facts"][0]["type"] == "memoria_facts"
    assert payload["facts"][0]["text"] == "memory_provider: mnemosyne"


def test_mnemosyne_recall_and_prefetch_use_provider_without_remember(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: mnemosyne\n", encoding="utf-8")
    calls = []
    install_fake_mnemosyne_provider(monkeypatch, calls)

    module = load_plugin_api(monkeypatch, tmp_path)
    recall = module._mnemosyne_payload(query="dashboard", limit=2, temporal_weight=0.5, mode="recall")
    prefetch = module._mnemosyne_payload(query="dashboard", mode="prefetch")

    assert recall["result_source"] == "mnemosyne_recall"
    assert recall["result_count"] == 1
    assert recall["results"][0]["text"] == "Mnemosyne recall result"
    assert recall["results"][0]["score"] == 0.93
    assert prefetch["result_source"] == "mnemosyne_prefetch"
    assert prefetch["context"] == "Injected Mnemosyne context for dashboard"
    assert ("handle_tool_call", "mnemosyne_recall", {"query": "dashboard", "limit": 2, "temporal_weight": 0.5}, {}) in calls
    assert ("prefetch", "dashboard", "dashboard") in calls
    assert not any(call and call[0] == "mnemosyne_remember" for call in calls)


def test_mnemosyne_snapshot_and_status_include_provider(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("memory:\n  provider: mnemosyne\n", encoding="utf-8")
    create_mnemosyne_db(tmp_path)

    module = load_plugin_api(monkeypatch, tmp_path)
    import asyncio

    snapshot = asyncio.run(module.snapshot(limit=5))
    status = asyncio.run(module.status())

    assert snapshot["mnemosyne"]["provider_configured"] is True
    assert snapshot["mnemosyne"]["memory_count"] == 1
    assert status["mnemosyne"]["provider_configured"] is True
    assert status["mnemosyne"]["db_exists"] is True

def write_fake_brv(tmp_path):
    script = tmp_path / "fake-brv"
    log_path = tmp_path / "brv-calls.jsonl"
    script.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
log = Path(os.environ.get('FAKE_BRV_LOG', ''))
if log:
    with log.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd()}) + '\\n')
cmd = sys.argv[1] if len(sys.argv) > 1 else ''
if cmd == 'locations':
    print(json.dumps({'success': True, 'command': 'locations', 'data': {'locations': [{'projectPath': '/workspace/demo', 'contextTreePath': '/workspace/demo/.brv/context-tree', 'isInitialized': True}]}}))
elif cmd == 'status':
    project = ''
    if '--project-root' in sys.argv:
        project = sys.argv[sys.argv.index('--project-root') + 1]
    print(json.dumps({'success': True, 'command': 'status', 'data': {'projectPath': project or os.getcwd(), 'isInitialized': True, 'contextTreePath': (project or os.getcwd()) + '/.brv/context-tree'}}))
elif cmd == 'search':
    query = sys.argv[2]
    print(json.dumps({'success': True, 'command': 'search', 'data': {'status': 'completed', 'totalFound': 1, 'results': [{'path': 'docs/memory.md', 'score': 0.91, 'excerpt': 'Hermes Memory UI supports ByteRover search for ' + query}]}}))
elif cmd == 'query':
    query = sys.argv[2]
    print(json.dumps({'success': True, 'command': 'query', 'data': {'status': 'completed', 'result': 'Answer about ' + query, 'matchedDocs': [{'path': 'docs/memory.md'}], 'taskId': 'task-1', 'topScore': 0.88}}))
else:
    print(json.dumps({'success': False, 'data': {'error': 'unknown command ' + cmd}}))
    sys.exit(1)
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, log_path


def test_byterover_payload_uses_brv_status_locations_and_search(monkeypatch, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    brv, log_path = write_fake_brv(tmp_path)
    monkeypatch.setenv("FAKE_BRV_LOG", str(log_path))
    (tmp_path / "config.yaml").write_text("memory:\n  provider: byterover\n", encoding="utf-8")
    (tmp_path / "byterover.json").write_text(json.dumps({"brv_path": str(brv), "project_root": str(project), "search_scope": "docs/"}), encoding="utf-8")

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._byterover_payload(limit=3, search="dashboard")

    assert payload["provider_configured"] is True
    assert payload["brv_available"] is True
    assert payload["project_root"] == str(project)
    assert payload["location_count"] == 1
    assert payload["status"]["projectPath"] == str(project)
    assert payload["result_count"] == 1
    assert payload["total_found"] == 1
    assert payload["results"][0]["path"] == "docs/memory.md"
    assert payload["results"][0]["score"] == 0.91
    calls = [json.loads(line)["argv"] for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert ["locations", "--format", "json"] in calls
    assert ["status", "--format", "json"] in calls
    assert not any(call[:1] == ["status"] and "--project-root" in call for call in calls)
    assert ["search", "dashboard", "--format", "json", "--limit", "3", "--scope", "docs/"] in calls


def test_byterover_query_is_explicit_and_status_includes_provider(monkeypatch, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    brv, log_path = write_fake_brv(tmp_path)
    monkeypatch.setenv("FAKE_BRV_LOG", str(log_path))
    (tmp_path / "config.yaml").write_text("memory:\n  provider: byterover\n", encoding="utf-8")
    (tmp_path / "byterover.json").write_text(json.dumps({"brv_path": str(brv), "project_root": str(project)}), encoding="utf-8")

    module = load_plugin_api(monkeypatch, tmp_path)
    import asyncio

    snapshot = asyncio.run(module.snapshot(limit=5))
    status = asyncio.run(module.status())
    query = module._byterover_query_payload("What is memory UI?")

    assert snapshot["byterover"]["provider_configured"] is True
    assert snapshot["byterover"]["results"] == []
    assert status["byterover"]["provider_configured"] is True
    assert status["byterover"]["brv_available"] is True
    assert query["answer"] == "Answer about What is memory UI?"
    assert query["matched_docs"] == [{"path": "docs/memory.md"}]
    calls = [json.loads(line)["argv"] for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert ["query", "What is memory UI?", "--format", "json"] in calls



def test_byterover_query_parses_json_lines_completed_event(monkeypatch, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    script = tmp_path / "fake-brv-jsonl"
    log_path = tmp_path / "brv-jsonl-calls.jsonl"
    script.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
log = Path(os.environ.get('FAKE_BRV_LOG', ''))
if log:
    with log.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd()}) + '\\n')
cmd = sys.argv[1] if len(sys.argv) > 1 else ''
if cmd == 'locations':
    print(json.dumps({'success': True, 'command': 'locations', 'data': {'locations': []}}))
elif cmd == 'status':
    print(json.dumps({'success': True, 'command': 'status', 'data': {'projectPath': os.getcwd(), 'isInitialized': True}}))
elif cmd == 'query':
    query = sys.argv[2]
    print(json.dumps({'event': 'thinking', 'message': 'working'}))
    print(json.dumps({'event': 'response', 'delta': 'partial'}))
    print(json.dumps({'event': 'completed', 'result': 'JSONL answer about ' + query, 'matchedDocs': [{'path': 'docs/jsonl.md'}], 'taskId': 'jsonl-task', 'topScore': 0.77}))
else:
    print(json.dumps({'success': True, 'data': {}}))
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("FAKE_BRV_LOG", str(log_path))
    (tmp_path / "config.yaml").write_text("memory:\n  provider: byterover\n", encoding="utf-8")
    (tmp_path / "byterover.json").write_text(json.dumps({"brv_path": str(script), "project_root": str(project)}), encoding="utf-8")

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._byterover_query_payload("How does JSONL work?")

    assert payload["error"] is None
    assert payload["answer"] == "JSONL answer about How does JSONL work?"
    assert payload["answer_summary"] == "JSONL answer about How does JSONL work?"
    assert payload["matched_docs"] == [{"path": "docs/jsonl.md"}]
    assert payload["task_id"] == "jsonl-task"
    assert payload["top_score"] == 0.77


def test_byterover_context_tree_excerpt_rejects_sibling_prefix_paths(monkeypatch, tmp_path):
    project = tmp_path / "project"
    context_root = project / ".brv" / "context-tree"
    sibling_root = project / ".brv" / "context-tree2"
    context_root.mkdir(parents=True)
    sibling_root.mkdir(parents=True)
    secret_file = sibling_root / "secret.md"
    secret_file.write_text("SECRET outside context tree", encoding="utf-8")

    module = load_plugin_api(monkeypatch, tmp_path)
    result = module._normalize_byterover_result(
        {"path": "../context-tree2/secret.md", "excerpt": "safe fallback excerpt"},
        0,
        "secret",
        str(project),
    )

    dumped = json.dumps(result)
    assert "SECRET outside context tree" not in dumped
    assert result["excerpt"] == "safe fallback excerpt"


@pytest.mark.parametrize("project_kind", ["missing", "file"])
def test_byterover_invalid_project_never_launches_project_commands(monkeypatch, tmp_path, project_kind):
    project = tmp_path / "invalid-project"
    if project_kind == "file":
        project.touch()
    brv, log_path = write_fake_brv(tmp_path)
    monkeypatch.setenv("FAKE_BRV_LOG", str(log_path))
    (tmp_path / "byterover.json").write_text(json.dumps({"brv_path": str(brv), "project_root": str(project)}), encoding="utf-8")
    module = load_plugin_api(monkeypatch, tmp_path)

    payload = module._byterover_payload(search="dashboard")
    query = module._byterover_query_payload("What is memory UI?")

    assert not log_path.exists(), "invalid project must not launch even brv locations"
    for data in (payload, query):
        assert data["project_exists"] is False
        assert "project_root is not a valid directory" in data["error"]


def test_byterover_search_requires_project_root_to_avoid_creating_context(monkeypatch, tmp_path):
    brv, log_path = write_fake_brv(tmp_path)
    monkeypatch.setenv("FAKE_BRV_LOG", str(log_path))
    (tmp_path / "config.yaml").write_text("memory:\n  provider: byterover\n", encoding="utf-8")
    (tmp_path / "byterover.json").write_text(json.dumps({"brv_path": str(brv)}), encoding="utf-8")

    module = load_plugin_api(monkeypatch, tmp_path)
    payload = module._byterover_payload(limit=3, search="dashboard")
    query = module._byterover_query_payload("What is memory UI?")

    assert payload["provider_configured"] is True
    assert payload["locations"] == []
    assert payload["results"] == []
    assert "project_root is not configured" in payload["error"]
    assert "project_root is not configured" in query["error"]
    assert not log_path.exists(), "no project must not launch even brv locations"


def test_graphiti_config_and_episode_payload(monkeypatch, tmp_path):
    monkeypatch.setenv("GRAPHITI_API_KEY", "secret-graphiti-token")
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: graphiti-mcp-memory\n"
        "  graphiti-mcp-memory:\n"
        "    url: https://graphiti.example.com/mcp?token=hidden-url-secret\n"
        "    group_id: shared\n",
        encoding="utf-8",
    )
    calls = []

    def fake_call(cfg, tool, arguments, timeout=None):
        calls.append((tool, arguments))
        assert tool == "get_episodes"
        return {"message": "Episodes retrieved successfully", "episodes": [
            {
                "uuid": "e1",
                "name": "Hermes turn 1",
                "content": "User: alpha\n\nAssistant: beta",
                "created_at": "2026-12-23T05:00:00Z",
                "source": "text",
                "source_description": "source=hermes; kind=turn",
                "group_id": "shared",
            },
            {
                "uuid": "e2",
                "name": "Hermes turn 2",
                "content": "User: gamma\n\nAssistant: delta",
                "created_at": "2026-12-23T04:00:00Z",
                "source": "text",
                "source_description": "source=hermes; kind=turn",
                "group_id": "shared",
            },
        ]}

    module = load_plugin_api(monkeypatch, tmp_path)
    monkeypatch.setattr(module, "_graphiti_call_tool", fake_call)
    monkeypatch.setattr(module, "_graphiti_mcp_available", lambda: True)

    cfg = module._load_graphiti_config()
    assert cfg["provider_configured"] is True
    assert cfg["provider_mapped_from"] is None
    assert cfg["api_key_present"] is True
    assert cfg["group_id"] == "shared"

    payload = module._graphiti_payload(limit=1)
    assert payload["episode_count"] == 1
    assert payload["has_more"] is True
    assert payload["episodes"][0]["id"] == "e1"
    assert payload["episodes"][0]["type"] == "episode"
    assert payload["episodes"][0]["content"].startswith("User: alpha")
    assert payload["provider_configured"] is True
    dumped = json.dumps(payload)
    assert "secret-graphiti-token" not in dumped
    assert "hidden-url-secret" not in dumped
    assert calls == [("get_episodes", {"group_ids": ["shared"], "max_episodes": 2})]

    filtered = module._graphiti_payload(limit=5, search="gamma")
    assert [item["id"] for item in filtered["episodes"]] == ["e2"]
    assert filtered["episode_count"] == 1
    assert filtered["has_more"] is False


def test_graphiti_search_payload_normalizes_facts_and_nodes(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: graphiti-mcp-memory\n"
        "  graphiti-mcp-memory:\n"
        "    url: https://graphiti.example.com/mcp\n"
        "    group_id: shared\n",
        encoding="utf-8",
    )
    calls = []

    def fake_call(cfg, tool, arguments, timeout=None):
        calls.append((tool, arguments))
        if tool == "search_memory_facts":
            return {"facts": [
                {
                    "uuid": "f1",
                    "name": "USES",
                    "fact": "Hermes uses Graphiti",
                    "created_at": "2026-12-23T05:00:00Z",
                    "valid_at": "2026-12-20T00:00:00Z",
                    "invalid_at": None,
                    "expired_at": None,
                    "group_id": "shared",
                    "episodes": ["e1"],
                },
                {"uuid": "f2", "name": "INVALID", "fact": "old claim", "invalid_at": "2026-12-22T00:00:00Z"},
            ]}
        if tool == "search_nodes":
            return {"nodes": [{
                "uuid": "n1",
                "name": "Graphiti",
                "labels": ["Entity"],
                "summary": "shared memory",
                "created_at": "2026-12-19T00:00:00Z",
            }]}
        raise AssertionError(tool)

    module = load_plugin_api(monkeypatch, tmp_path)
    monkeypatch.setattr(module, "_graphiti_call_tool", fake_call)
    monkeypatch.setattr(module, "_graphiti_mcp_available", lambda: True)

    payload = module._graphiti_search_payload("graphiti", limit=3)

    assert payload["error"] is None
    assert payload["fact_count"] == 2
    assert payload["facts"][0]["content"] == "Hermes uses Graphiti"
    assert payload["facts"][0]["tags"] == []
    assert payload["facts"][1]["tags"] == ["invalid"]
    assert payload["node_count"] == 1
    assert payload["nodes"][0]["title"] == "Graphiti"
    assert payload["nodes"][0]["content"] == "shared memory"
    assert payload["nodes"][0]["tags"] == ["Entity"]
    assert [call[0] for call in calls] == ["search_memory_facts", "search_nodes"]
    assert all(call[1]["group_ids"] == ["shared"] for call in calls)


def test_graphiti_alias_and_status_snapshot_include_view(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: wrapped-graphiti\n"
        "  graphiti-mcp-memory:\n"
        "    url: https://graphiti.example.com/mcp\n"
        "    group_id: shared\n"
        "plugins:\n"
        "  hermes-memory-ui:\n"
        "    provider_aliases:\n"
        "      wrapped-graphiti: graphiti\n",
        encoding="utf-8",
    )
    module = load_plugin_api(monkeypatch, tmp_path)
    import asyncio

    snapshot = asyncio.run(module.snapshot(limit=5))
    status = asyncio.run(module.status())

    assert snapshot["graphiti"]["provider_configured"] is True
    assert snapshot["graphiti"]["provider_mapped_from"] == "wrapped-graphiti"
    assert status["graphiti"]["provider_configured"] is True
    assert status["graphiti"]["provider_mapped_from"] == "wrapped-graphiti"
    assert status["graphiti"]["group_id"] == "shared"
    assert "mcp_available" in snapshot["graphiti"]
    dumped = json.dumps({"snapshot": snapshot, "status": status})
    assert "api_key" not in snapshot["graphiti"]


def test_graphiti_config_normalizes_url_and_defaults_group_without_provider(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: graphiti-mcp-memory\n"
        "  graphiti-mcp-memory:\n"
        "    url: https://graphiti.example.com/\n",
        encoding="utf-8",
    )
    module = load_plugin_api(monkeypatch, tmp_path)

    cfg = module._load_graphiti_config()

    assert cfg["url"] == "https://graphiti.example.com/mcp"
    assert cfg["group_id"] == "hermes-default"
    assert cfg["timeout"] == 30.0


def test_graphiti_config_does_not_import_provider_plugin(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: graphiti-mcp-memory\n"
        "  graphiti-mcp-memory:\n"
        "    url: https://graphiti.example.com/\n",
        encoding="utf-8",
    )
    marker = tmp_path / "provider-imported.marker"
    plugin_dir = tmp_path / "plugins" / "graphiti-mcp-memory"
    plugin_dir.mkdir(parents=True)
    # Importing the plugin leaves a side effect that survives a caught
    # exception; a plain `raise` could be swallowed and still pass.
    (plugin_dir / "__init__.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('imported', encoding='utf-8')\n",
        encoding="utf-8",
    )
    module = load_plugin_api(monkeypatch, tmp_path)

    cfg = module._load_graphiti_config()
    payload = module._graphiti_config_payload()

    assert cfg["url"] == "https://graphiti.example.com/mcp"
    assert cfg["group_id"] == "hermes-default"
    assert payload["url"] == "https://graphiti.example.com/mcp"
    assert not marker.exists(), "passive config reads must not import the provider plugin"


def test_graphiti_view_inactive_for_independent_graphiti_provider(monkeypatch, tmp_path):
    # The catalog also ships an unrelated `graphiti` provider; switching to it
    # must not activate this view (nor reuse the leftover graphiti-mcp-memory
    # endpoint).
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: graphiti\n"
        "  graphiti-mcp-memory:\n"
        "    url: https://graphiti.example.com/mcp\n"
        "    group_id: shared\n",
        encoding="utf-8",
    )
    module = load_plugin_api(monkeypatch, tmp_path)
    import asyncio

    config = module._read_yaml(tmp_path / "config.yaml")
    snapshot = asyncio.run(module.snapshot(limit=5))
    status = asyncio.run(module.status())

    assert module._memory_provider(config) is None
    assert module._provider_mapped_from(config, "graphiti") is None
    assert snapshot["graphiti"]["provider_configured"] is False
    assert snapshot["graphiti"]["provider_mapped_from"] is None
    assert status["graphiti"]["provider_configured"] is False
    assert status["graphiti"]["provider_mapped_from"] is None


def test_ensure_graphiti_mcp_url_normalizes_path_only(monkeypatch, tmp_path):
    module = load_plugin_api(monkeypatch, tmp_path)
    normalize = module._ensure_graphiti_mcp_url

    assert normalize("") == ""
    assert normalize("https://example.com") == "https://example.com/mcp"
    assert normalize("https://example.com/graphiti/") == "https://example.com/graphiti/mcp"
    assert normalize("https://example.com/graphiti?token=abc") == "https://example.com/graphiti/mcp?token=abc"
    assert normalize("https://example.com/mcp?token=abc") == "https://example.com/mcp?token=abc"
    assert normalize("https://example.com/mcp/?token=abc#frag") == "https://example.com/mcp?token=abc#frag"


def test_graphiti_connection_uses_normalized_url_and_redacts_credentials(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: graphiti-mcp-memory\n"
        "  graphiti-mcp-memory:\n"
        "    url: https://graphiti.example.com?token=secret-graphiti-query\n",
        encoding="utf-8",
    )
    seen_urls = []

    async def fake_call(url, api_key, timeout, tool, arguments):
        seen_urls.append(url)
        return {"episodes": []}

    module = load_plugin_api(monkeypatch, tmp_path)
    monkeypatch.setattr(module, "_graphiti_call_async", fake_call)
    monkeypatch.setattr(module, "_graphiti_mcp_available", lambda: True)

    payload = module._graphiti_payload(limit=2)

    assert payload["error"] is None
    assert seen_urls == ["https://graphiti.example.com/mcp?token=secret-graphiti-query"]
    assert payload["url"] == "https://graphiti.example.com/mcp?token=[REDACTED]"
    assert "secret-graphiti-query" not in json.dumps(payload)


def test_graphiti_matches_native_provider_and_ignores_aliases_for_supported_providers(monkeypatch, tmp_path):
    config_text = (
        "memory:\n"
        "  provider: mem0\n"
        "plugins:\n"
        "  hermes-memory-ui:\n"
        "    provider_aliases:\n"
        "      mem0: graphiti\n"
    )
    (tmp_path / "config.yaml").write_text(config_text, encoding="utf-8")
    module = load_plugin_api(monkeypatch, tmp_path)
    config = module._read_yaml(tmp_path / "config.yaml")

    # A supported provider name never gets redirected by an alias.
    assert module._memory_provider(config) == "mem0"
    import asyncio

    snapshot = asyncio.run(module.snapshot(limit=5))
    assert snapshot["graphiti"]["provider_configured"] is False
    assert snapshot["graphiti"]["provider_mapped_from"] is None
    assert snapshot["mem0"]["provider_configured"] is True
    assert snapshot["mem0"]["provider_mapped_from"] is None


def test_graphiti_native_provider_name_maps_to_view_without_wrapper_label(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: graphiti-mcp-memory\n"
        "  graphiti-mcp-memory:\n"
        "    url: https://graphiti.example.com/mcp\n",
        encoding="utf-8",
    )
    module = load_plugin_api(monkeypatch, tmp_path)
    config = module._read_yaml(tmp_path / "config.yaml")

    assert module._memory_provider(config) == "graphiti"
    assert module._provider_mapped_from(config, "graphiti") is None


def test_graphiti_alias_can_target_native_provider_name(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text(
        "memory:\n"
        "  provider: wrapped-graphiti\n"
        "  graphiti-mcp-memory:\n"
        "    url: https://graphiti.example.com/mcp\n"
        "plugins:\n"
        "  hermes-memory-ui:\n"
        "    provider_aliases:\n"
        "      wrapped-graphiti: graphiti-mcp-memory\n",
        encoding="utf-8",
    )
    module = load_plugin_api(monkeypatch, tmp_path)
    config = module._read_yaml(tmp_path / "config.yaml")

    assert module._memory_provider(config) == "graphiti"
    assert module._provider_mapped_from(config, "graphiti") == "wrapped-graphiti"
