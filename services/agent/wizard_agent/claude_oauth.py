"""Per-user "Sign in with Claude": the Claude Console sign-in of Anthropic's own CLI (`ant auth login`), done in Wizard.

What it is, and is not. Anthropic gives other programs one browser sign-in: a Claude Console account (platform.claude.com),
whose usage is billed to that Console organisation like an API key's. It is separate from a claude.ai plan: Anthropic
does not let other applications answer under a Pro or Max subscription, so Wizard does not offer that (Max and Team plans
include API credits their owner can claim for a Console organisation). The other way in is an API key from the Console,
which the Account page also takes.

The flow is the CLI's (anthropics/anthropic-cli, pkg/cmd/cmd_auth.go): PKCE S256 with the Console's own code page as the
redirect, which shows `<code>#<state>` for the person to paste into Wizard, as Google's does for Gemini. The same public
client as the CLI, the way Wizard's Gemini sign-in uses Gemini CLI's; override it with WIZARD_CLAUDE_OAUTH_CLIENT_ID if
the company registers its own. The token endpoint is on the API host; the exchange is form-encoded, the refresh is JSON
with the `anthropic-beta: oauth-2025-04-20` header.

The person's password never reaches Wizard: Anthropic's pages handle sign-in, Wizard receives tokens only, stored per
user (SecretBox). The refresh token may change at a refresh, so the whole set is stored each time."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

# Published OAuth client of Anthropic's open-source CLI (`ant`). A public client: PKCE, no secret.
ANT_CLI_CLIENT_ID = "41077d10-94b8-4194-be48-d251e9eb21b4"
CONSOLE = "https://platform.claude.com"
API_BASE = "https://api.anthropic.com"
AUTHORIZE_ENDPOINT = f"{CONSOLE}/oauth/authorize"
TOKEN_ENDPOINT = f"{API_BASE}/v1/oauth/token"  # noqa: S105 - endpoint URL, not a secret
CODE_PAGE = f"{CONSOLE}/oauth/code/callback?app=anthropic-cli"
# The CLI's default scopes: the person's profile, model requests, and the developer platform's own resources. They
# cannot create an API key or spend outside the workspace the person picks at sign-in.
SCOPES = "user:profile user:inference user:developer"
OAUTH_BETA = "oauth-2025-04-20"
REFRESH_MARGIN_S = 120
API_KEYS_PAGE = f"{CONSOLE}/settings/keys"


class OAuthError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass
class Tokens:
    access_token: str
    refresh_token: str
    expires_at: float
    email: str = ""
    organization: str = ""  # the Console organisation that is billed
    workspace: str = ""     # the workspace the person picked, by name
    workspace_id: str = ""  # sent with every request

    def fresh(self) -> bool:
        return bool(self.access_token) and self.expires_at - time.time() > REFRESH_MARGIN_S

    def dumps(self) -> str:
        return json.dumps(asdict(self))

    @staticmethod
    def loads(text: str | None) -> Tokens | None:
        try:
            data = json.loads(text or "")
            return Tokens(str(data["access_token"]), str(data["refresh_token"]), float(data["expires_at"]),
                          *(str(data.get(key) or "") for key in ("email", "organization", "workspace", "workspace_id")))
        except (ValueError, KeyError, TypeError):
            return None


def client_id() -> str:
    return os.environ.get("WIZARD_CLAUDE_OAUTH_CLIENT_ID") or ANT_CLI_CLIENT_ID


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def start_link() -> tuple[str, str, str]:
    """Returns (authorize_url, state, code_verifier). Keep the verifier server-side; only the URL goes to the browser."""
    verifier = _b64url(secrets.token_bytes(64))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    state = secrets.token_hex(32)
    query = urlencode({"client_id": client_id(), "redirect_uri": CODE_PAGE, "response_type": "code", "scope": SCOPES,
                       "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
    return f"{AUTHORIZE_ENDPOINT}?{query}", state, verifier


def pasted_code(text: str) -> tuple[str, str | None]:
    """What the person pasted from the Console's code page, as (code, state or None): `<code>#<state>`, or the code."""
    code, _, state = text.strip().partition("#")
    return code.strip(), state.strip() or None


def _named(body: dict[str, Any], key: str, field: str) -> str:
    value = body.get(key)
    return str(value.get(field) or "") if isinstance(value, dict) else ""


def _tokens(body: dict[str, Any], previous: Tokens | None = None) -> Tokens:
    def kept(new: str, old: str) -> str:
        return new or (old if previous else "")
    old = previous or Tokens("", "", 0.0)
    return Tokens(str(body.get("access_token") or ""), kept(str(body.get("refresh_token") or ""), old.refresh_token),
                  time.time() + int(body.get("expires_in") or 3600),
                  kept(_named(body, "account", "email_address"), old.email),
                  kept(_named(body, "organization", "name"), old.organization),
                  kept(_named(body, "workspace", "name"), old.workspace),
                  kept(_named(body, "workspace", "id"), old.workspace_id))


async def exchange_code(http: httpx.AsyncClient, code: str, state: str, verifier: str) -> Tokens:
    response = await http.post(TOKEN_ENDPOINT, data={
        "grant_type": "authorization_code", "code": code.strip(), "code_verifier": verifier, "client_id": client_id(),
        "redirect_uri": CODE_PAGE, "state": state})
    if response.status_code != 200:
        raise OAuthError("code_exchange_failed", "Anthropic did not accept that code. Start the sign-in again and paste "
                                                 "the newest code the Console shows.")
    tokens = _tokens(response.json())
    if not tokens.access_token or not tokens.refresh_token:
        raise OAuthError("no_refresh_token", "Anthropic returned no sign-in to keep. Start the sign-in again.")
    return tokens


async def refresh(http: httpx.AsyncClient, tokens: Tokens) -> Tokens:
    """A fresh access token (the sign-in itself runs out some weeks after it was made; then the person signs in again)."""
    response = await http.post(TOKEN_ENDPOINT, headers={"anthropic-beta": OAUTH_BETA}, json={
        "grant_type": "refresh_token", "refresh_token": tokens.refresh_token, "client_id": client_id()})
    body = response.json() if response.status_code == 200 else {}
    if not isinstance(body, dict) or not body.get("access_token"):
        raise OAuthError("signin_expired", "Your Claude sign-in has run out or was removed. Sign in with Claude again.")
    return _tokens(body, tokens)
