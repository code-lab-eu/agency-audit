"""Sign-in to the dashboard with Phorge, and sign-out.

Phorge is the identity provider, through its OAuth 2.0 server (the application
"Agency Audit", whose redirect URI is ``settings.base_url`` + ``/auth/callback``):

1. ``GET /sign-in`` shows the sign-in page, with an optional message.
2. "Sign in with Phorge" leads to ``GET /auth/phorge``, which stores the page to
   return to (``next``) in the session and sends the browser to
   ``<phorge_url>/oauthserver/auth/``. The OAuth client of authlib keeps the
   ``state`` in the session too, and checks it in the callback.
3. Phorge returns the browser to ``GET /auth/callback`` with a ``code``, or with
   ``error=access_denied`` after "Do Not Authorize". The callback exchanges the
   code for an access token (``POST <phorge_url>/oauthserver/token/``, with the
   client id and secret as form fields), asks ``user.whoami`` who the user is,
   empties the session and stores the user in it.
4. ``POST /sign-out`` empties the session.

The session is the cookie of Starlette's ``SessionMiddleware``, signed with
``settings.session_secret``: it holds ``user``, with the ``phid`` and the name
of the user, and nothing else once the sign-in is complete. It ends 14 days after
the sign-in, or at "Sign out". The access token is used once, for
``user.whoami``, and never stored.

Every other page needs a session: :class:`RequireSignIn`, an ASGI middleware
inside ``SessionMiddleware``, refuses a request without one unless its path is
public (:data:`PUBLIC_PATHS`, :data:`PUBLIC_PREFIXES`), so a new route is
protected without a line of code. ``signed_in_user`` tells who is signed in.
"""

from __future__ import annotations

import json
import logging
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from authlib.common.errors import AuthlibBaseError
from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from agency_audit.config import settings
from agency_audit.phorge import CONDUIT_TIMEOUT, ConduitClient, ConduitError
from agency_audit.web.templating import templates

logger = logging.getLogger(__name__)

router = APIRouter()

#: The transport of the requests to Phorge, ``None`` for the network; a test sets an
#: ``httpx.MockTransport``.
phorge_transport: httpx.AsyncBaseTransport | None = None

#: The name of the OAuth client; authlib keeps its state under ``_state_phorge_*``.
_CLIENT_NAME = "phorge"

#: The messages of the sign-in page: the value of ``message``, the kind of its
#: alert and its text.
MESSAGES: dict[str, tuple[str, str]] = {
    "signed-out": ("info", "You are signed out."),
    "ended": ("info", "Your session has ended."),
    "cancelled": ("info", "You cancelled the sign-in."),
    "failed": ("error", "Phorge did not complete the sign-in. Try again in a moment."),
}


@dataclass(frozen=True)
class User:
    """The user of a session: the permanent id in Phorge and the name to show."""

    phid: str
    name: str


class SignInError(Exception):
    """Phorge answered, but not as a complete sign-in."""


def safe_next(value: str | None) -> str:
    """*value* when it is a path of the dashboard, else ``/``.

    A path starts with a single ``/`` and holds no backslash and no control
    character: ``//example.com`` and ``/\\example.com`` are addresses of another
    website for a browser.
    """
    if (
        value
        and value.startswith("/")
        and not value.startswith("//")
        and "\\" not in value
        and not any(unicodedata.category(char) == "Cc" for char in value)
    ):
        return value
    return "/"


def signed_in_user(request: Request) -> User | None:
    """The user signed in with the session of *request*, or ``None``."""
    data = request.session.get("user")
    if (
        isinstance(data, dict)
        and isinstance(data.get("phid"), str)
        and isinstance(data.get("name"), str)
    ):
        return User(phid=data["phid"], name=data["name"])
    return None


# The user of the session, whose name the top bar shows (base.html).
templates.env.globals["signed_in_user"] = signed_in_user


def sign_in_url(message: str | None = None, next_path: str | None = None) -> str:
    """The address of the sign-in page, with *message* and *next_path* when given."""
    params: dict[str, str] = {}
    if message is not None:
        params["message"] = message
    if next_path is not None:
        params["next"] = next_path
    return f"/sign-in?{urlencode(params)}"


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _phorge_client() -> Any:
    """The OAuth client of authlib for the Phorge application, from the settings."""
    base = settings.phorge_url.rstrip("/")
    oauth = OAuth()
    return oauth.register(
        _CLIENT_NAME,
        client_id=settings.phorge_oauth_client_id,
        client_secret=settings.phorge_oauth_client_secret,
        authorize_url=f"{base}/oauthserver/auth/",
        access_token_url=f"{base}/oauthserver/token/",
        client_kwargs={
            "token_endpoint_auth_method": "client_secret_post",
            "timeout": CONDUIT_TIMEOUT,
            "transport": phorge_transport,
        },
    )


def _redirect_uri() -> str:
    return f"{settings.base_url.rstrip('/')}/auth/callback"


def _forget_sign_in(session: dict[str, Any]) -> None:
    """Remove what a sign-in that did not complete left in *session*: the state that
    authlib keeps, and ``next``."""
    for key in [k for k in session if k.startswith(f"_state_{_CLIENT_NAME}_")]:
        session.pop(key)
    session.pop("next", None)


async def _phorge_user(request: Request) -> User:
    """The user of the callback *request*: exchange its code and call ``user.whoami``.

    Raises what authlib raises for the code, ``httpx.HTTPError`` and
    ``json.JSONDecodeError`` for the answers of Phorge, ``ConduitError`` for an
    error of ``user.whoami``, and :class:`SignInError` for an answer without the
    expected fields.
    """
    token = await _phorge_client().authorize_access_token(request)
    access_token = token.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise SignInError("the token answer has no access_token")
    conduit = ConduitClient(
        settings.phorge_url, access_token=access_token, transport=phorge_transport
    )
    result = await conduit.user_whoami()
    if not isinstance(result, dict):
        raise SignInError("user.whoami answered without a user")
    phid = result.get("phid")
    real_name = result.get("realName")
    user_name = result.get("userName")
    if not isinstance(phid, str) or not phid:
        raise SignInError("user.whoami answered without a phid")
    # Phorge can be set up not to require a real name; the user name is never empty.
    if isinstance(real_name, str) and real_name:
        return User(phid=phid, name=real_name)
    if isinstance(user_name, str) and user_name:
        return User(phid=phid, name=user_name)
    raise SignInError("user.whoami answered without a realName")


# --- The sign-in that every page requires -----------------------------------------

#: The paths that answer without a session: ``/health`` for the monitoring, ``/mcp``,
#: which the reverse proxy protects with its password, and the steps of the sign-in.
PUBLIC_PATHS = frozenset({"/health", "/mcp", "/sign-in", "/auth/phorge", "/auth/callback"})

#: The prefixes of the paths that answer without a session: the stylesheet of the
#: sign-in page.
PUBLIC_PREFIXES = ("/static/",)


def is_public(path: str) -> bool:
    """Whether a request for *path* answers without a session."""
    return path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)


def _path_and_query(path: str, query: str) -> str:
    return f"{path or '/'}?{query}" if query else path or "/"


def refusal(request: Request) -> Response:
    """The answer to *request*, which needs a session and has none.

    - An htmx request gets 401 with ``HX-Redirect`` to the sign-in page with
      "Your session has ended." and, as ``next``, the page open in the browser
      (``HX-Current-URL``): htmx follows ``HX-Redirect`` before it looks at the
      status, and swaps nothing. htmx ignores ``HX-Redirect`` when it restores a
      page of its history, so that request is answered as a GET.
    - A GET or HEAD gets 303 to the sign-in page, with the page asked for as
      ``next``.
    - Any other method, such as "Sign out" on a page left open, gets 303 to the
      sign-in page with "Your session has ended.", without ``next``: the sign-in
      cannot repeat the action.
    """
    headers = request.headers
    if "hx-request" in headers and "hx-history-restore-request" not in headers:
        current = headers.get("hx-current-url")
        next_path = None
        if current is not None:
            parts = urlsplit(current)
            next_path = _path_and_query(parts.path, parts.query)
        return Response(status_code=401, headers={"HX-Redirect": sign_in_url("ended", next_path)})
    if request.method in ("GET", "HEAD"):
        return _redirect(
            sign_in_url(next_path=_path_and_query(request.url.path, request.url.query))
        )
    return _redirect(sign_in_url("ended"))


class RequireSignIn:
    """The ASGI middleware that requires a session for every path but the public ones.

    It runs inside ``SessionMiddleware``, which puts the session in the scope. A
    refused request never reaches its route; :func:`refusal` answers it. A plain
    ASGI class rather than ``BaseHTTPMiddleware``, so that the MCP application gets
    its requests unchanged. Every scope other than ``http`` passes unchanged: the
    ``lifespan`` scope, which has no path and no session, starts the session manager
    of ``/mcp``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or is_public(scope["path"]):
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        if signed_in_user(request) is not None:
            await self.app(scope, receive, send)
            return
        await refusal(request)(scope, receive, send)


# --- Routes ------------------------------------------------------------------------


@router.get("/sign-in", response_class=HTMLResponse)
async def sign_in(request: Request) -> Response:
    """The sign-in page; with a session, a redirect to ``next``."""
    next_path = safe_next(request.query_params.get("next"))
    if signed_in_user(request):
        return _redirect(next_path)
    message = MESSAGES.get(request.query_params.get("message", ""))
    response: Response = templates.TemplateResponse(
        request,
        "sign_in.html",
        {
            "message": message,
            "phorge_url": f"/auth/phorge?{urlencode({'next': next_path})}",
        },
    )
    return response


@router.get("/auth/phorge")
async def auth_phorge(request: Request) -> Response:
    """Send the browser to Phorge to sign in, and come back to ``next`` after."""
    next_path = safe_next(request.query_params.get("next"))
    if signed_in_user(request):
        return _redirect(next_path)
    missing = [
        f"AGENCY_AUDIT_{name.upper()}"
        for name in ("phorge_oauth_client_id", "phorge_oauth_client_secret")
        if not getattr(settings, name)
    ]
    if missing:
        logger.error("Sign-in with Phorge is not set up: %s empty", " and ".join(missing))
        return _redirect(sign_in_url("failed", next_path))
    request.session["next"] = next_path
    response: Response = await _phorge_client().authorize_redirect(request, _redirect_uri())
    return response


@router.get("/auth/callback")
async def auth_callback(request: Request) -> Response:
    """Complete the sign-in that Phorge returns, and go to the stored ``next``."""
    session = request.session
    next_path = safe_next(session.get("next"))
    try:
        user = await _phorge_user(request)
    except OAuthError as exc:
        _forget_sign_in(session)
        if exc.error == "access_denied":
            logger.info("A sign-in with Phorge was cancelled")
            return _redirect(sign_in_url("cancelled", next_path))
        logger.error("Phorge did not complete a sign-in: %s: %s", type(exc).__name__, exc)
        return _redirect(sign_in_url("failed", next_path))
    except (
        AuthlibBaseError,
        httpx.HTTPError,
        json.JSONDecodeError,
        ConduitError,
        SignInError,
    ) as exc:
        # None of these messages holds the code, the token or the secret: authlib and
        # Conduit name the error, httpx the request without its form fields.
        _forget_sign_in(session)
        logger.error("Phorge did not complete a sign-in: %s: %s", type(exc).__name__, exc)
        return _redirect(sign_in_url("failed", next_path))
    session.clear()
    session["user"] = {"phid": user.phid, "name": user.name}
    logger.info("Signed in with Phorge: %s", user.phid)
    return _redirect(next_path)


@router.post("/sign-out")
async def sign_out(request: Request) -> Response:
    """End the session of the dashboard; that of Phorge stays."""
    request.session.clear()
    return _redirect(sign_in_url("signed-out"))
