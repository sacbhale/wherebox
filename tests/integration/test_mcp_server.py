"""The MCP server: its tools drive the same repositories as the web app; /mcp needs an OAuth
access token, which is a household session obtained through the normal login page."""

import base64
import hashlib
import json
import secrets
from contextlib import closing
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from app import mcp_server as m
from app.ai.fake import FakeProvider
from app.auth import oauth, passwords
from app.db.connection import connect
from app.main import create_app
from tests.capture_helpers import item, result, run
from tests.conftest import TEST_PASSWORD, TEST_USERNAME

BASE = "https://testserver"
CALLBACK = "http://127.0.0.1:33418/callback"
HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def tools(settings, conn, monkeypatch):
    """The tool functions, pointed at the migrated test database."""
    monkeypatch.setattr(m, "_settings", settings)
    return m


def test_locations_and_items_round_trip(tools):
    garage = tools.create_location("Garage")
    shelf = tools.create_location("Shelf 2", garage["short_code"])
    assert shelf["path"] == "Garage › Shelf 2"

    drill = tools.add_item("Cordless drill", shelf["short_code"], price="49.90")
    assert (drill["location_id"], drill["price_cents"]) == (shelf["id"], 4990)
    beans = tools.add_item("Beans", quantity=3, kind="consumable", category="Food")
    assert beans["location_path"] == "Inbox"

    assert [r["name"] for r in tools.search_items("dri")] == ["Cordless drill"]
    assert [r["name"] for r in tools.search_items(location_code=garage["short_code"])] == [
        "Cordless drill"
    ]
    assert [r["name"] for r in tools.search_items(category=" FOOD ")] == ["Beans"]
    assert tools.search_items(category="nope") == []

    updated = tools.update_item(beans["id"], notes="pantry", price="")
    assert (updated["notes"], updated["quantity"], updated["category_name"]) == (
        "pantry",
        3,
        "Food",
    )
    assert tools.adjust_quantity(beans["id"], -5)["quantity"] == 0
    assert tools.move_item(beans["id"], garage["short_code"])["location_id"] == garage["id"]
    assert tools.remove_item(beans["id"], "used_up")["deleted_reason"] == "used_up"
    assert tools.search_items("beans") == []
    assert tools.restore_item(beans["id"])["deleted_at"] is None

    loc = tools.get_location(garage["short_code"])
    assert [c["name"] for c in loc["children"]] == ["Shelf 2"]
    assert [i["name"] for i in loc["items"]] == ["Beans"]

    tools.rename_location(shelf["short_code"], "Top shelf")
    assert tools.move_location(shelf["short_code"])["path"] == "Top shelf"
    assert tools.delete_location(garage["short_code"]) == {"moved_locations": 0, "moved_items": 1}
    assert tools.get_item(beans["id"])["location_path"] == "Inbox"


def test_invalid_input_is_refused_with_the_form_messages(tools):
    with pytest.raises(ValueError, match="No location with code"):
        tools.add_item("Thing", "ZZZZ")
    with pytest.raises(ValueError, match=r"expiry_date: .*date.*price: .*number"):
        tools.add_item("Thing", price="abc", expiry_date="tomorrow")
    thing = tools.add_item("Thing")
    with pytest.raises(ValueError, match="name: Name is required"):
        tools.update_item(thing["id"], name="  ")
    with pytest.raises(ValueError, match="No live item"):
        tools.adjust_quantity(999, 1)
    with pytest.raises(ValueError, match="1-2000"):
        tools.capture_text(" ")


def test_text_capture_and_review(tools, settings):
    capture = tools.capture_text("two cartons of milk")
    assert capture["status"] == "queued"
    provider = FakeProvider([result([item("Milk", quantity=2), item("Thing", confidence=0.1)])])
    assert run(settings, provider)
    done = tools.get_capture(capture["id"])
    assert done["status"] == "done"
    assert done["outcome"][0]["n"] == 2

    flagged = {row["name"]: row["id"] for row in tools.get_review_queue()["flagged_items"]}
    assert "Thing" in flagged
    assert tools.resolve_review("keep_item", flagged["Thing"]) == "done"
    assert "Thing" not in [row["name"] for row in tools.get_review_queue()["flagged_items"]]
    with pytest.raises(ValueError, match="Nothing open"):
        tools.resolve_review("keep_item", flagged["Thing"])


# ---------------------------------------------------------------- /mcp and its OAuth login


@pytest.fixture
def http(make_settings):
    settings = make_settings(public_base_url=BASE, household_password=TEST_PASSWORD)
    with TestClient(create_app(settings), base_url=BASE) as client:
        yield client


def rpc(client: TestClient, token: str | None, method: str = "tools/list", params=None):
    headers = {**HEADERS, **({"Authorization": f"Bearer {token}"} if token else {})}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", json=body, headers=headers)


def register(client: TestClient) -> str:
    response = client.post(
        "/register",
        json={
            "redirect_uris": [CALLBACK],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": "Test agent",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


def start(client: TestClient, client_id: str, redirect_uri: str = CALLBACK):
    """/authorize with PKCE; returns (response, code_verifier)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    response = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
        },
        follow_redirects=False,
    )
    return response, verifier


def login(client: TestClient, next_url: str) -> None:
    response = client.post(
        "/login",
        data={"username": TEST_USERNAME, "password": TEST_PASSWORD, "next": next_url},
        headers={"Origin": BASE},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def consent(client: TestClient, consent_url: str, allow: str = "yes") -> dict[str, list[str]]:
    request_id = parse_qs(urlsplit(consent_url).query)["request"][0]
    response = client.post(
        "/oauth/consent",
        data={"request": request_id, "allow": allow},
        headers={"Origin": BASE},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    target = urlsplit(response.headers["location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == CALLBACK
    return parse_qs(target.query)


def token(client: TestClient, client_id: str, code: str, verifier: str):
    return client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )


def sign_in(client: TestClient) -> str:
    """The whole agent login: register, authorize, log in, allow, exchange the code."""
    client_id = register(client)
    response, verifier = start(client, client_id)
    login(client, response.headers["location"])
    query = consent(client, response.headers["location"])
    issued = token(client, client_id, query["code"][0], verifier)
    assert issued.status_code == 200, issued.text
    return issued.json()["access_token"]


def test_agent_logs_in_once_and_uses_the_session(http):
    assert http.get("/.well-known/oauth-protected-resource/mcp").json()["authorization_servers"]
    metadata = http.get("/.well-known/oauth-authorization-server").json()
    assert metadata["registration_endpoint"] == f"{BASE}/register"

    refused = rpc(http, None)
    assert refused.status_code == 401
    expected = 'resource_metadata="https://testserver/.well-known/oauth-protected-resource/mcp"'
    assert expected in refused.headers["WWW-Authenticate"]

    client_id = register(http)
    response, verifier = start(http, client_id)
    assert response.status_code == 302, response.text
    consent_url = response.headers["location"]
    assert consent_url.startswith("/oauth/consent?request=")
    # No browser session yet: the normal login page comes first, then back to the consent.
    to_login = http.get(consent_url, follow_redirects=False)
    assert to_login.headers["location"].startswith("/login?next=")
    login(http, consent_url)
    page = http.get(consent_url)
    assert "Test agent" in page.text and "127.0.0.1:33418" in page.text

    query = consent(http, consent_url)
    assert query["state"] == ["xyz"]
    issued = token(http, client_id, query["code"][0], verifier)
    assert issued.status_code == 200, issued.text
    body = issued.json()
    # A session, not a timed token: used until /mcp says 401, then the agent logs in again.
    assert body.get("refresh_token") is None and body.get("expires_in") is None
    assert token(http, client_id, query["code"][0], verifier).status_code == 400  # single use

    access = body["access_token"]
    listed = rpc(http, access)
    assert listed.status_code == 200, listed.text
    names = {tool["name"] for tool in listed.json()["result"]["tools"]}
    assert {"search_items", "add_item", "capture_text", "resolve_review"} <= names
    added = rpc(http, access, "tools/call", {"name": "add_item", "arguments": {"name": "Ladder"}})
    assert json.loads(added.json()["result"]["content"][0]["text"])["name"] == "Ladder"


def test_a_password_change_signs_agents_out(http):
    access = sign_in(http)
    assert rpc(http, access).status_code == 200
    conn = connect(http.app.state.settings.db_path)
    passwords.set_password(conn, "a new password")
    conn.close()
    assert rpc(http, access).status_code == 401


def test_deny_and_unregistered_redirects(http):
    client_id = register(http)
    response, _ = start(http, client_id)
    login(http, response.headers["location"])
    assert consent(http, response.headers["location"], allow="no")["error"] == ["access_denied"]
    # A redirect_uri the agent did not register is refused outright (no redirect to it).
    bad, _ = start(http, client_id, redirect_uri="https://evil.example/cb")
    assert bad.status_code == 400


def test_consent_needs_same_origin_and_a_live_request(http):
    client_id = register(http)
    response, _ = start(http, client_id)
    login(http, response.headers["location"])
    request_id = parse_qs(urlsplit(response.headers["location"]).query)["request"][0]
    forged = http.post("/oauth/consent", data={"request": request_id, "allow": "yes"})
    assert forged.status_code == 403  # no Origin: the CSRF check
    assert http.get("/oauth/consent?request=nope").status_code == 400


def test_mcp_refuses_other_sites_and_bad_tokens(http):
    access = sign_in(http)
    evil = {**HEADERS, "Authorization": f"Bearer {access}", "Origin": "https://evil.example"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert http.post("/mcp", json=body, headers=evil).status_code == 403
    assert rpc(http, "not-a-token").status_code == 401


def test_mcp_is_off_without_https(make_settings):
    settings = make_settings(public_base_url="http://192.168.1.5:8000")
    with TestClient(create_app(settings)) as client:
        assert rpc(client, None).status_code == 503
        assert client.get("/.well-known/oauth-authorization-server").status_code != 200


def test_registrations_are_bounded_without_locking_anyone_out(http):
    first = register(http)
    for _ in range(oauth.MAX_CLIENTS):
        register(http)  # the last one still succeeds
    with closing(connect(http.app.state.settings.db_path)) as conn:
        count = conn.execute("SELECT count(*) FROM oauth_clients").fetchone()[0]
        assert count == oauth.MAX_CLIENTS
        assert oauth.get_client(conn, first) is None  # the oldest was dropped
    assert sign_in(http)
