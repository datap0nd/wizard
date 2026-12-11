"""Per-user "Sign in with ChatGPT": the sign-in OpenAI's open-source Codex CLI uses, under the person's own ChatGPT plan.

The flow is the installed-app PKCE flow of Codex CLI (openai/codex, Apache-2.0: codex-rs/login): the browser signs in at
auth.openai.com and comes back to http://localhost:1455/auth/callback with a code. On the person's own PC Wizard listens
there for the minute the sign-in takes (`Callback`); anywhere else (Wizard on a server, the port in use) the browser
shows a page it cannot open, and the person pastes that page's address into Wizard instead. The same public client as
Codex CLI, the way Wizard's Gemini sign-in uses Gemini CLI's (google_oauth.py); override it with
WIZARD_OPENAI_OAUTH_CLIENT_ID if the company registers its own.

The person's password never reaches Wizard: OpenAI's pages handle sign-in, Wizard receives tokens only. OpenAI's refresh
token changes at every refresh, so the whole set is stored per user (SecretBox) each time."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import html
import json
import logging
import os
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

# Published installed-app OAuth client of the open-source Codex CLI. A public client: PKCE, no secret.
CODEX_CLI_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
AUTHORIZE_ENDPOINT = "https://auth.openai.com/oauth/authorize"
TOKEN_ENDPOINT = "https://auth.openai.com/oauth/token"  # noqa: S105 - endpoint URL, not a secret
CALLBACK_PORT = 1455
CALLBACK_PATH = "/auth/callback"
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}{CALLBACK_PATH}"
SCOPES = "openid profile email offline_access"
ORIGINATOR = "wizard"  # who is asking, said honestly: Wizard is not Codex CLI
REFRESH_MARGIN_S = 120
AUTH_CLAIM = "https://api.openai.com/auth"
PROFILE_CLAIM = "https://api.openai.com/profile"
log = logging.getLogger("wizard.chatgpt")


class OAuthError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class Tokens:
    access_token: str
    refresh_token: str
    expires_at: float
    account_id: str = ""  # the ChatGPT account (workspace) the sign-in is for: sent with every request
    email: str = ""
    plan: str = ""

    def fresh(self) -> bool:
        return bool(self.access_token) and self.expires_at - time.time() > REFRESH_MARGIN_S

    def dumps(self) -> str:
        return json.dumps(asdict(self))

    @staticmethod
    def loads(text: str | None) -> Tokens | None:
        try:
            data = json.loads(text or "")
            return Tokens(str(data["access_token"]), str(data["refresh_token"]), float(data["expires_at"]),
                          str(data.get("account_id") or ""), str(data.get("email") or ""), str(data.get("plan") or ""))
        except (ValueError, KeyError, TypeError):
            return None


def client_id() -> str:
    return os.environ.get("WIZARD_OPENAI_OAUTH_CLIENT_ID") or CODEX_CLI_CLIENT_ID


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def start_link() -> tuple[str, str, str]:
    """Returns (authorize_url, state, code_verifier). Keep the verifier server-side; only the URL goes to the browser."""
    verifier = _b64url(secrets.token_bytes(64))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    state = secrets.token_hex(32)
    query = urlencode({"response_type": "code", "client_id": client_id(), "redirect_uri": REDIRECT_URI, "scope": SCOPES,
                       "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
                       "id_token_add_organizations": "true", "codex_cli_simplified_flow": "true",
                       "originator": ORIGINATOR})
    return f"{AUTHORIZE_ENDPOINT}?{query}", state, verifier


def pasted_code(text: str) -> tuple[str, str | None]:
    """What the person pasted, as (code, state or None): the address the browser ended on
    (http://localhost:1455/auth/callback?code=...&state=...), its query alone, `code#state`, or the bare code."""
    text = text.strip()
    if "code=" in text:
        query = parse_qs(urlsplit(text).query if "://" in text else text.lstrip("?"))
        states = query.get("state")
        return (query.get("code") or [""])[0].strip(), states[0] if states else None
    code, _, state = text.partition("#")
    return code.strip(), state.strip() or None


def claims(token: str) -> dict[str, Any]:
    """A JWT's claims, unverified: it came from OpenAI's token endpoint over TLS, and names the account only."""
    try:
        body = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return data if isinstance(data, dict) else {}
    except (IndexError, ValueError):
        return {}


def _tokens(body: dict[str, Any], previous: Tokens | None = None) -> Tokens:
    access = str(body.get("access_token") or "")
    token_claims, id_claims = claims(access), claims(str(body.get("id_token") or ""))
    auth = token_claims.get(AUTH_CLAIM) or id_claims.get(AUTH_CLAIM) or {}
    profile = token_claims.get(PROFILE_CLAIM) or {}
    email = str(id_claims.get("email") or (profile.get("email") if isinstance(profile, dict) else "") or "")
    account_id = str(auth.get("chatgpt_account_id") or "") if isinstance(auth, dict) else ""
    plan = str(auth.get("chatgpt_plan_type") or "") if isinstance(auth, dict) else ""
    return Tokens(access, str(body.get("refresh_token") or (previous.refresh_token if previous else "")),
                  time.time() + int(body.get("expires_in") or 3600),
                  account_id or (previous.account_id if previous else ""), email or (previous.email if previous else ""),
                  plan or (previous.plan if previous else ""))


async def exchange_code(http: httpx.AsyncClient, code: str, verifier: str) -> Tokens:
    response = await http.post(TOKEN_ENDPOINT, data={
        "grant_type": "authorization_code", "client_id": client_id(), "code": code.strip(), "code_verifier": verifier,
        "redirect_uri": REDIRECT_URI})
    if response.status_code != 200:
        raise OAuthError("code_exchange_failed", "OpenAI did not accept that sign-in. Start it again and, if the "
                                                 "browser ends on a page it cannot open, paste that page's address.")
    tokens = _tokens(response.json())
    if not tokens.access_token or not tokens.refresh_token:
        raise OAuthError("no_refresh_token", "OpenAI returned no sign-in to keep. Start the sign-in again.")
    if not tokens.account_id:
        raise OAuthError("no_chatgpt_account", "That OpenAI sign-in has no ChatGPT account with it. Sign in with the "
                                               "account your ChatGPT plan is on.")
    return tokens


async def refresh(http: httpx.AsyncClient, tokens: Tokens) -> Tokens:
    """A fresh access token. OpenAI returns a new refresh token with it; the old one stops working, so the caller stores
    what this returns at once."""
    response = await http.post(TOKEN_ENDPOINT, data={
        "grant_type": "refresh_token", "refresh_token": tokens.refresh_token, "client_id": client_id()})
    body = response.json() if response.status_code == 200 else {}
    if not isinstance(body, dict) or not body.get("access_token"):
        raise OAuthError("signin_expired", "Your ChatGPT sign-in could not be refreshed. Sign in with ChatGPT again.")
    return _tokens(body, tokens)


PAGE = ("<!doctype html><meta charset=utf-8><title>Wizard</title><body style=\"font:16px system-ui;margin:3em auto;"
        "max-width:32em\"><h1 style=\"font-size:1.3em\">{title}</h1><p>{text}</p>")


class Callback:
    """The listener the browser comes back to after "Sign in with ChatGPT", on this PC only (127.0.0.1:1455). It hands the
    code and state to `on_code`, which finishes the sign-in and says how it went; then it closes. It also closes by
    itself after `lifetime_s`. Nothing is listening the rest of the time."""

    def __init__(self, on_code: Callable[[str, str], Awaitable[tuple[bool, str]]], port: int = CALLBACK_PORT,
                 lifetime_s: float = 600.0):
        self.on_code, self.port, self.lifetime_s = on_code, port, lifetime_s
        self._server: asyncio.Server | None = None
        self._closer: asyncio.Task[None] | None = None
        self._stopping: asyncio.Task[None] | None = None

    @property
    def listening(self) -> bool:
        return self._server is not None

    async def start(self) -> bool:
        """True when the listener is up (it stays up for a second sign-in started meanwhile); False when the port is
        taken (Codex CLI signing in at the same moment, say): the person pastes the address instead."""
        if self._closer:
            self._closer.cancel()
        if self._server is None:
            try:
                self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
                self.port = self._server.sockets[0].getsockname()[1]  # the port it got, when it was asked for any (tests)
            except OSError as error:
                log.info("ChatGPT sign-in: no listener on port %d (%s); the address is pasted instead", self.port, error)
                return False
        self._closer = asyncio.get_running_loop().create_task(self._close_later())
        return True

    async def _close_later(self) -> None:
        await asyncio.sleep(self.lifetime_s)
        self._closer = None
        await self.stop()

    async def stop(self) -> None:
        if self._closer:
            self._closer.cancel()
            self._closer = None
        server, self._server = self._server, None
        if server is not None:
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        done = False
        try:
            line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
            while (await asyncio.wait_for(reader.readline(), 10)).strip():  # the headers: not needed
                pass
            parts = line.split()
            target = urlsplit(parts[1]) if len(parts) >= 2 and parts[0] == "GET" else None
            query = parse_qs(target.query) if target else {}
            code, state = (query.get("code") or [""])[0], (query.get("state") or [""])[0]
            if target is None or target.path != CALLBACK_PATH:
                status, title, text = "404 Not Found", "Nothing here", "This address only finishes a ChatGPT sign-in."
            elif not code or not state:
                reason = (query.get("error_description") or query.get("error") or ["no code came back"])[0]
                status, title, text = "400 Bad Request", "The sign-in did not finish", f"OpenAI said: {reason}"
            else:
                done, text = await self.on_code(code, state)
                status = "200 OK" if done else "400 Bad Request"
                title = "You are signed in to ChatGPT" if done else "The sign-in did not finish"
                text = text or "Close this tab and go back to Wizard."
            page = PAGE.format(title=html.escape(title), text=html.escape(text)).encode("utf-8")
            writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: {len(page)}\r\n"
                         "Cache-Control: no-store\r\nConnection: close\r\n\r\n".encode("ascii") + page)
            await writer.drain()
        except (TimeoutError, OSError, ValueError, IndexError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        if done:
            self._stopping = asyncio.get_running_loop().create_task(self.stop())  # the listener's work is done
