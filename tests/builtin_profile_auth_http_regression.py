#!/usr/bin/env python3
"""Exercise memory and session search through Hermes' real HTTP auth layer.

Uses temporary profiles, the native ticket issuer/redemption and request guards,
plus the host's real plugin discovery and consent policy. ASGI supplies a local
socket peer; no gateway process, external providers, or user data are involved.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx

from profile_scope_http_regression import _hermes_agent_source


ROOT = Path(__file__).resolve().parents[1]
PLUGIN = "hermes-memory-ui"
BASE = f"/api/plugins/{PLUGIN}/builtin"
SEARCH = f"/api/plugins/{PLUGIN}/session-search"


def _profile(home: Path, marker: str, consent: str) -> None:
    (home / "memories").mkdir(parents=True)
    (home / "memories" / "MEMORY.md").write_text(marker, encoding="utf-8")
    (home / "memories" / "USER.md").write_text(f"user-{marker}", encoding="utf-8")
    (home / "profile.yaml").write_text(f"bot_title: {marker}\n", encoding="utf-8")
    (home / ".env").write_text(f"MEM0_USER_ID={marker}\nMEM0_API_KEY=secret-{marker}\n", encoding="utf-8")
    (home / "config.yaml").write_text(
        f"plugins:\n  {consent}: [{PLUGIN}]\n" if consent else "plugins: {}\n",
        encoding="utf-8",
    )


def _seed_sessions(home: Path, marker: str) -> tuple[int, int]:
    from persistence import SessionId
    from persistence.conversation.messages import NewMessage
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    root, child = SessionId("root"), SessionId("child")
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(root, "cli"))
        store.sessions.create(NewSession(child, "api-server", parent_session_id=root, model="child-model"))
        store.sessions.set_title(child, marker)
        older = store.messages.append(child, NewMessage("user", f"needle older {marker}", 1.0))
        newer = store.messages.append(child, NewMessage("assistant", f"needle newer {marker}", 2.0))
        # A global newest-first scan would be filled by the wrong source.
        for timestamp in range(3, 54):
            store.messages.append(root, NewMessage("user", "needle from CLI", float(timestamp)))
        tool = SessionId("tool-session")
        store.sessions.create(NewSession(tool, "tool"))
        store.messages.append(tool, NewMessage("user", "needle from tool", 54.0))
    return older, newer


async def _main() -> None:
    source = _hermes_agent_source()
    with tempfile.TemporaryDirectory(prefix="memory-ui-auth-") as temporary:
        # Set home before importing Hermes so its cached launch home, discovery
        # roots and native authorities all belong to this disposable fixture.
        os.environ["HOME"] = temporary
        os.environ["USERPROFILE"] = temporary
        # The host's pytest guard treats $HOME/.hermes as a production store.
        home = Path(temporary) / "hermes-home"
        os.environ["HERMES_HOME"] = str(home)
        os.environ["HERMES_DASHBOARD_SESSION_TOKEN"] = "fixture-dashboard-owner"
        # Keep the prepared interpreter when the child bootstraps in a disposable profile.
        install_state = Path(temporary) / "install-state"
        install_state.mkdir()
        os.environ["HERMES_INSTALL_STATE_DIR"] = str(install_state)
        logging.basicConfig(level=logging.WARNING)
        logging.getLogger("hermes_cli.plugins").setLevel(logging.INFO)
        other = home / "profiles" / "other"
        denied = home / "profiles" / "denied"
        unconsented = home / "profiles" / "unconsented"
        _profile(home, "A-PRIVATE", "enabled")
        _profile(other, "B-PRIVATE", "enabled")
        _profile(denied, "DENIED-PRIVATE", "disabled")
        _profile(unconsented, "UNCONSENTED-PRIVATE", "")
        for target in (home, other, denied, unconsented):
            shutil.copytree(ROOT / "dashboard", target / "plugins" / PLUGIN / "dashboard")
            for name in ("plugin.yaml", "__init__.py"):
                shutil.copyfile(ROOT / name, target / "plugins" / PLUGIN / name)
        sys.path.insert(0, str(source))
        ids = _seed_sessions(home, "A-PRIVATE")
        assert _seed_sessions(other, "B-PRIVATE") == ids
        from gateway.runtime_bootstrap import TicketStore
        from gateway.session_authorities import SessionAuthorities
        from hermes_cli import web_server as web
        from hermes_cli.web_server_dashboard import _mount_plugin_api_routes

        instance_id = "memory-ui-auth-fixture"
        homes = [home, other, denied, unconsented]
        registry = SessionAuthorities(home, multiplexed=True)
        for path in homes:
            registry.add(path, SimpleNamespace(profile_id=str(path), instance_id=instance_id))
        tickets = TicketStore(instance_id, frozenset(str(path) for path in homes))
        runner = SimpleNamespace(
            session_authorities=registry,
            session_ticket_store=tickets,
            session_runtime_descriptor={
                "state": "ready",
                "instance_id": instance_id,
                "served_profiles": [{"profile_id": str(path), "home": str(path)} for path in homes],
            },
            _draining=False,
        )
        app = web.app
        app.state.gateway_runner = runner
        _mount_plugin_api_routes()

        def native_headers(path: Path = home) -> dict[str, str]:
            ticket = tickets.mint(profile_id=str(path), subject="uid:fixture", purpose="native-http")
            return {"X-Hermes-Gateway-Ticket": ticket}

        def entries(response):
            assert response.status_code == 200, response.text
            return response.json()["stores"][0]["entries"]

        async def gateway_request(scope, receive, send):
            # The real gateway records the transport peer before HTTP middleware.
            scope["hermes.gateway_socket_peer"] = scope["client"]
            await app(scope, receive, send)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway_request), base_url="http://localhost") as client:
            assert (await client.get(BASE)).status_code == 401
            assert (await client.get(BASE, headers={"X-Hermes-Gateway-Ticket": "invalid"})).status_code == 401
            one_use = native_headers()
            assert entries(await client.get(BASE, headers=one_use)) == ["A-PRIVATE"]
            assert (await client.get(BASE, headers=one_use)).status_code == 401
            assert entries(await client.get(BASE, headers=native_headers(other))) == ["B-PRIVATE"]

            # The host authenticates and authorizes the named request before routing it.
            response = await client.get(f"{BASE}?profile=other", headers=native_headers())
            assert response.status_code == 403, (response.status_code, response.text)
            owner = {"X-Hermes-Session-Token": web._SESSION_TOKEN}
            assert entries(await client.get(f"{BASE}?profile=other", headers=owner)) == ["B-PRIVATE"]
            for profile, marker in (("other", "B-PRIVATE"), ("default", "A-PRIVATE")):
                response = await client.get(f"/api/plugins/{PLUGIN}/status?profile={profile}", headers=owner)
                assert response.status_code == 200, response.text
                assert response.json()["mem0"]["user_id"] == marker
                assert response.json()["mem0"]["api_key_present"] is True
                assert "secret-" not in response.text
            for name in ("denied", "unconsented"):
                response = await client.get(f"{BASE}?profile={name}", headers=owner)
                assert response.status_code == 404, (name, response.status_code, response.text)
                assert "PRIVATE" not in response.text
            # Legacy clients must not mistake the launch profile's data for their selection.
            assert (await client.get(f"{BASE}?memory_profile=other", headers=owner)).status_code == 400
            assert entries(await client.get(BASE, headers=owner)) == ["A-PRIVATE"]

            params = {"query": "needle", "source": "api", "limit": 1}
            assert (await client.get(SEARCH, params=params)).status_code == 401
            response = await client.get(SEARCH, params={**params, "profile": "other"}, headers=native_headers())
            assert response.status_code == 403, (response.status_code, response.text)
            for profile, marker, sort, word, message_id in (
                ("default", "A-PRIVATE", "newest", "newer", ids[1]),
                ("other", "B-PRIVATE", "newest", "newer", ids[1]),
                ("default", "A-PRIVATE", "oldest", "older", ids[0]),
            ):
                response = await client.get(SEARCH, params={**params, "profile": profile, "sort": sort}, headers=owner)
                assert response.status_code == 200, response.text
                data = response.json()
                assert data["error"] is None and data["count"] == 1, data
                result, = data["results"]
                assert (result["session_id"], result["parent_session_id"]) == ("child", "root")
                assert (result["source"], result["title"], result["model"]) == ("api-server", marker, "child-model")
                anchor, = [message for message in result["messages"] if message.get("anchor")]
                assert anchor["id"] == result["match_message_id"] == message_id
                assert anchor["content"] == f"needle {word} {marker}"
            response = await client.get(SEARCH, params={**params, "source": "tool"}, headers=owner)
            assert response.status_code == 200, response.text
            assert response.json()["error"] is None and response.json()["results"] == [], response.text
        print("builtin-profile auth HTTP regression: ok")


if __name__ == "__main__":
    asyncio.run(_main())
