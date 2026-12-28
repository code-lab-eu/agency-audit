"""Tests for the sign-in with Phorge and the sign-out (web/auth.py).

Phorge is simulated by an ``httpx.MockTransport`` (``FakePhorge``), set as
``auth.phorge_transport``: it answers the token request of the OAuth client and
the ``user.whoami`` call. The browser is an ``httpx.AsyncClient`` on an
``ASGITransport``, which keeps the session cookie and follows no redirect, so each
test reads the ``Location`` of every step.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import AsyncIterator
from urllib.parse import parse_qs, urlsplit

import asyncpg
import httpx
import pytest

from agency_audit.config import settings
from agency_audit.web import app as web_app
from agency_audit.web import auth
from agency_audit.web.app import app
from agency_audit.web.auth import safe_next

PHORGE = "https://phorge.test"
CLIENT_ID = "PHID-OASC-agencyaudit"
CLIENT_SECRET = "client-secret-value"
ACCESS_TOKEN = "access-token-value"
CODE = "authorization-code-value"
REAL_NAME = "Ana Ivanova"


class FakePhorge:
    """The OAuth server and the Conduit API of Phorge, with one answer each."""

    def __init__(self) -> None:
        self.token: httpx.Response | Exception = httpx.Response(
            200, json={"access_token": ACCESS_TOKEN, "expires_in": 3600}
        )
        self.whoami: httpx.Response | Exception = httpx.Response(
            200,
            json={
                "result": {"phid": "PHID-USER-ana", "userName": "ana", "realName": REAL_NAME},
                "error_code": None,
                "error_info": None,
            },
        )
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/oauthserver/token/":
            answer = self.token
        elif request.url.path == "/api/user.whoami":
            answer = self.whoami
        else:
            return httpx.Response(404)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def form(self, path: str) -> dict[str, str]:
        """The form fields of the request to *path*."""
        request = next(r for r in self.requests if r.url.path == path)
        return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


@pytest.fixture
def phorge(monkeypatch: pytest.MonkeyPatch) -> FakePhorge:
    fake = FakePhorge()
    monkeypatch.setattr(settings, "phorge_url", PHORGE)
    monkeypatch.setattr(settings, "phorge_oauth_client_id", CLIENT_ID)
    monkeypatch.setattr(settings, "phorge_oauth_client_secret", CLIENT_SECRET)
    monkeypatch.setattr(settings, "base_url", "http://testserver")
    monkeypatch.setattr(auth, "phorge_transport", httpx.MockTransport(fake.handle))
    return fake


@pytest.fixture
async def client(pool_conn: asyncpg.Connection) -> AsyncIterator[httpx.AsyncClient]:
    """A browser of the app, whose ``get_pool()`` returns the pool of ``pool_conn``."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        yield client


async def _start_sign_in(client: httpx.AsyncClient, next_path: str = "/countries") -> str:
    """Follow "Sign in with Phorge" of the sign-in page up to Phorge; return the state."""
    page = await client.get("/sign-in", params={"next": next_path})
    assert page.status_code == 200
    link = page.text.split('class="btn btn-primary sign-in-button" href="', 1)[1].split('"')[0]
    response = await client.get(link.replace("&amp;", "&"))
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == (
        f"{PHORGE}/oauthserver/auth/"
    )
    query = parse_qs(location.query)
    assert query["client_id"] == [CLIENT_ID]
    assert query["response_type"] == ["code"]
    assert query["redirect_uri"] == ["http://testserver/auth/callback"]
    return query["state"][0]


async def _sign_in(client: httpx.AsyncClient, next_path: str = "/countries") -> httpx.Response:
    state = await _start_sign_in(client, next_path)
    return await client.get("/auth/callback", params={"code": CODE, "state": state})


async def _is_signed_in(client: httpx.AsyncClient) -> bool:
    """Whether the sign-in page redirects, as it does with a session."""
    response = await client.get("/sign-in")
    return response.status_code == 303


# --- The complete sign-in and sign-out ---------------------------------------------


async def test_sign_in_returns_to_next_and_sign_out_ends_the_session(
    client: httpx.AsyncClient, phorge: FakePhorge
) -> None:
    response = await _sign_in(client, "/countries")

    assert response.status_code == 303
    assert response.headers["location"] == "/countries"
    page = await client.get(response.headers["location"])
    assert page.status_code == 200
    assert f'<span class="topbar-user-name">{REAL_NAME}</span>' in page.text
    assert 'action="/sign-out"' in page.text

    # The requests that Phorge received.
    token_form = phorge.form("/oauthserver/token/")
    assert token_form["client_id"] == CLIENT_ID
    assert token_form["client_secret"] == CLIENT_SECRET
    assert token_form["code"] == CODE
    assert token_form["grant_type"] == "authorization_code"
    assert token_form["redirect_uri"] == "http://testserver/auth/callback"
    assert phorge.form("/api/user.whoami")["access_token"] == ACCESS_TOKEN

    signed_out = await client.post("/sign-out")

    assert signed_out.status_code == 303
    assert signed_out.headers["location"] == "/sign-in?message=signed-out"
    page = await client.get("/countries")
    assert page.status_code == 303
    assert page.headers["location"] == "/sign-in?next=%2Fcountries"
    message = await client.get(signed_out.headers["location"])
    assert "You are signed out." in message.text
    assert REAL_NAME not in message.text


async def test_session_cookie_is_http_only_and_same_site_lax(
    client: httpx.AsyncClient, phorge: FakePhorge
) -> None:
    """SameSite=Lax keeps the cookie off the POST requests of other websites."""
    response = await _sign_in(client)

    cookie = response.headers["set-cookie"].lower()
    assert cookie.startswith("session=")
    assert "samesite=lax" in cookie
    assert "httponly" in cookie
    assert "max-age=1209600" in cookie


async def test_session_holds_only_the_user_after_the_sign_in(
    client: httpx.AsyncClient, phorge: FakePhorge
) -> None:
    """The access token, the state and ``next`` do not stay in the session."""
    await _sign_in(client)

    # The cookie is the signed base64 of the JSON of the session: "<data>.<time>.<sig>".
    data = client.cookies["session"].split(".", 1)[0]
    assert json.loads(base64.b64decode(data)) == {
        "user": {"phid": "PHID-USER-ana", "name": REAL_NAME}
    }


@pytest.mark.parametrize("path", ["/", "/sign-in", "/auth/phorge"])
async def test_signed_in_requests_set_no_cookie(
    client: httpx.AsyncClient, phorge: FakePhorge, path: str
) -> None:
    """The 14 days of a session count from the sign-in: no request renews the cookie."""
    await _sign_in(client)

    response = await client.get(path)

    assert response.status_code in (200, 303)
    assert "set-cookie" not in response.headers


@pytest.mark.parametrize("path", ["/sign-in", "/auth/phorge"])
async def test_signed_in_user_goes_to_next(
    client: httpx.AsyncClient, phorge: FakePhorge, path: str
) -> None:
    await _sign_in(client)
    requests_before = len(phorge.requests)

    response = await client.get(path, params={"next": "/websites?country=BG"})

    assert response.status_code == 303
    assert response.headers["location"] == "/websites?country=BG"
    assert len(phorge.requests) == requests_before


async def test_page_without_session_returns_to_it_after_the_sign_in(
    client: httpx.AsyncClient, phorge: FakePhorge
) -> None:
    response = await client.get("/website/5?x=1")

    assert response.status_code == 303
    location = response.headers["location"]
    assert location == "/sign-in?next=%2Fwebsite%2F5%3Fx%3D1"
    assert "set-cookie" not in response.headers
    page = await client.get(location)
    assert 'href="/auth/phorge?next=%2Fwebsite%2F5%3Fx%3D1"' in page.text

    signed_in = await _sign_in(client, parse_qs(urlsplit(location).query)["next"][0])

    assert signed_in.status_code == 303
    assert signed_in.headers["location"] == "/website/5?x=1"


async def test_sign_out_without_session_says_the_session_ended(
    client: httpx.AsyncClient,
) -> None:
    """The "Sign out" of a page left open until its session ended."""
    response = await client.post("/sign-out")

    assert response.status_code == 303
    assert response.headers["location"] == "/sign-in?message=ended"
    page = await client.get(response.headers["location"])
    assert "Your session has ended." in page.text


# --- The sign-in page --------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "alert", "text"),
    [
        ("signed-out", "alert-info", "You are signed out."),
        ("ended", "alert-info", "Your session has ended."),
        ("cancelled", "alert-info", "You cancelled the sign-in."),
        ("failed", "alert-danger", "Phorge did not complete the sign-in. Try again in a moment."),
    ],
)
async def test_sign_in_page_shows_message(
    client: httpx.AsyncClient, message: str, alert: str, text: str
) -> None:
    page = await client.get("/sign-in", params={"message": message})

    assert page.status_code == 200
    assert f'<div class="alert {alert} sign-in-alert"' in page.text
    assert text in page.text


@pytest.mark.parametrize("message", ["", "other", "signed-out "])
async def test_sign_in_page_without_known_message_shows_none(
    client: httpx.AsyncClient, message: str
) -> None:
    page = await client.get("/sign-in", params={"message": message})

    assert page.status_code == 200
    assert "sign-in-alert" not in page.text


async def test_sign_in_page_has_no_top_bar_and_carries_next(client: httpx.AsyncClient) -> None:
    page = await client.get("/sign-in", params={"next": "/website/5?x=1"})

    assert page.status_code == 200
    assert "topbar" not in page.text
    assert '<h1 class="page-title">Sign in</h1>' in page.text
    assert 'href="/auth/phorge?next=%2Fwebsite%2F5%3Fx%3D1"' in page.text


def test_sign_in_page_shares_the_environment_of_the_dashboard() -> None:
    """``sign_in.html`` extends ``base.html``, so it renders with the environment that
    holds the globals of ``base.html``, those of ``app.py`` and ``auth.py`` alike."""
    assert auth.templates is web_app.templates
    for name in ("signed_in_user", "platform_tag", "radar_tag"):
        assert name in auth.templates.env.globals


# --- next --------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["https://example.com", "//example.com", "/\\example.com"])
async def test_next_outside_the_dashboard_leads_to_root(
    client: httpx.AsyncClient, phorge: FakePhorge, value: str
) -> None:
    page = await client.get("/sign-in", params={"next": value})
    assert 'href="/auth/phorge?next=%2F"' in page.text

    response = await _sign_in(client, value)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    redirect = await client.get("/sign-in", params={"next": value})
    assert redirect.headers["location"] == "/"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("/countries", "/countries"),
        ("/website/5?x=1#top", "/website/5?x=1#top"),
        ("/", "/"),
        (None, "/"),
        ("", "/"),
        ("countries", "/"),
        ("https://example.com", "/"),
        ("//example.com", "/"),
        ("/\\example.com", "/"),
        ("/countries\\..", "/"),
        ("/\t/example.com", "/"),
        ("/countries\r\nSet-Cookie: x=1", "/"),
        ("/\x7fexample", "/"),
        ("/\x85example", "/"),
    ],
)
def test_safe_next(value: str | None, expected: str) -> None:
    assert safe_next(value) == expected


# --- A sign-in that does not complete ----------------------------------------------


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("access_denied", "cancelled"),
        ("wrong_state", "failed"),
        ("no_code", "failed"),
        ("token_400", "failed"),
        ("token_502", "failed"),
        ("token_not_json", "failed"),
        ("token_without_access_token", "failed"),
        ("connection_refused", "failed"),
        ("whoami_error_code", "failed"),
        ("whoami_without_phid", "failed"),
    ],
)
async def test_sign_in_that_does_not_complete(
    client: httpx.AsyncClient,
    phorge: FakePhorge,
    caplog: pytest.LogCaptureFixture,
    case: str,
    message: str,
) -> None:
    if case == "token_400":
        phorge.token = httpx.Response(400, json={"error": "invalid_grant"})
    elif case == "token_502":
        phorge.token = httpx.Response(502, text="Bad Gateway")
    elif case == "token_not_json":
        phorge.token = httpx.Response(200, text="<html>Phorge</html>")
    elif case == "token_without_access_token":
        phorge.token = httpx.Response(200, json={})
    elif case == "connection_refused":
        phorge.token = httpx.ConnectError("Connection refused")
    elif case == "whoami_error_code":
        phorge.whoami = httpx.Response(
            200,
            json={"result": None, "error_code": "ERR-INVALID-AUTH", "error_info": "expired"},
        )
    elif case == "whoami_without_phid":
        phorge.whoami = httpx.Response(200, json={"result": {"realName": REAL_NAME}})

    state = await _start_sign_in(client, "/countries")
    params = {"code": CODE, "state": state}
    if case == "access_denied":
        params = {"error": "access_denied", "state": state}
    elif case == "wrong_state":
        params["state"] = "another-state"
    elif case == "no_code":
        del params["code"]

    with caplog.at_level(logging.INFO, logger="agency_audit.web.auth"):
        response = await client.get("/auth/callback", params=params)

    assert response.status_code == 303
    assert response.headers["location"] == f"/sign-in?message={message}&next=%2Fcountries"
    assert not await _is_signed_in(client)
    page = await client.get("/countries")
    assert page.headers["location"] == "/sign-in?next=%2Fcountries"
    # The log of the app; the test's own httpx client logs the callback URL.
    logged = [r.getMessage() for r in caplog.records if r.name.startswith("agency_audit")]
    assert logged
    for value in (CODE, ACCESS_TOKEN, CLIENT_SECRET):
        assert not any(value in line for line in logged)


async def test_sign_in_that_does_not_complete_leaves_no_state(
    client: httpx.AsyncClient, phorge: FakePhorge
) -> None:
    """The session keeps neither the state nor ``next`` of a cancelled sign-in, so
    that a callback with the same state fails."""
    state = await _start_sign_in(client)
    await client.get("/auth/callback", params={"error": "access_denied", "state": state})

    response = await client.get("/auth/callback", params={"code": CODE, "state": state})

    assert response.headers["location"] == "/sign-in?message=failed&next=%2F"
    assert not any(r.url.path == "/oauthserver/token/" for r in phorge.requests)


async def test_whoami_without_real_name_shows_user_name(
    client: httpx.AsyncClient, phorge: FakePhorge
) -> None:
    phorge.whoami = httpx.Response(
        200, json={"result": {"phid": "PHID-USER-ana", "userName": "ana", "realName": ""}}
    )

    await _sign_in(client)

    page = await client.get("/countries")
    assert '<span class="topbar-user-name">ana</span>' in page.text


@pytest.mark.parametrize("missing", ["phorge_oauth_client_id", "phorge_oauth_client_secret"])
async def test_sign_in_without_client_settings_fails(
    client: httpx.AsyncClient,
    phorge: FakePhorge,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    missing: str,
) -> None:
    monkeypatch.setattr(settings, missing, "")

    with caplog.at_level(logging.ERROR, logger="agency_audit.web.auth"):
        response = await client.get("/auth/phorge", params={"next": "/countries"})

    assert response.status_code == 303
    assert response.headers["location"] == "/sign-in?message=failed&next=%2Fcountries"
    assert f"AGENCY_AUDIT_{missing.upper()}" in caplog.text
    assert "set-cookie" not in response.headers
