"""ChatGPT runtime: Wizard's agent loop over the backend OpenAI's Codex CLI uses, under the person's own ChatGPT sign-in.

"Sign in with ChatGPT" (openai_oauth.py) gives a token for the person's ChatGPT plan; the model is reached the way Codex
CLI reaches it (openai/codex, codex-rs/core: the Responses API at chatgpt.com/backend-api/codex, streamed, never stored).
No SDK speaks that sign-in, so this is plain HTTPS through Wizard's own outbound client (the OS certificate store and
the company proxy), pure Python like the Code Assist runtime. The model still chooses every tool call; Wizard only runs
them through the same registry, rights checks and evidence capture as every other runtime.

The conversation is kept here and sent whole at each step (`store: false`): the model's reasoning comes back encrypted
and is handed back unchanged, as Codex CLI does. A plan whose limit is used up is said at once, not waited for; a busy
server or a per-minute limit is waited for quietly, as for Gemini."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from . import openai_oauth, outbound
from .prompting import TITLE_PROMPT, clean_title, system_prompt
from .runtime import AgentFailure, AgentRequest, Emit, RuntimeKind, ToolBridge, model_usage
from .secret_box import SecretBox

API_BASE = "https://chatgpt.com/backend-api/codex"
DEFAULT_MODEL = "gpt-6.2-sol"
# The models offered when the account's own list cannot be read (catalog below); WIZARD_CHATGPT_MODELS replaces them.
MODELS = ("gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-astra", "gpt-5.5")
# The account's model list is asked for as Codex CLI asks (GET {base}/models?client_version=x.y.z): the service leaves
# out models that need a newer client than the version named. 0.166.0 is the level of Codex's newest bundled models on
# 11 Dec 2026, and Wizard uses nothing of the protocol beyond it; WIZARD_CODEX_CLIENT_VERSION names another.
CLIENT_VERSION = "0.166.0"
CATALOG_TTL_S = 600.0
MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")
SIGNIN_CODE = "chatgpt_signin_required"
MAX_STEPS = 200  # a runaway backstop, as for Gemini: the run's time limit and Wizard's tool checks end a long run
MAX_RETRIES = 8
RETRY_STATUSES = (429, 500, 502, 503, 504)
EMPTY_TRIES = 2
# The plan's own limit: not one a wait within the run gets past.
PLAN_LIMITS = ("usage_limit_reached", "usage_not_included", "insufficient_quota")
EFFORT = {"none": "low", "low": "low", "high": "high"}  # Wizard's thinking setting -> reasoning effort
NOT_RUN = {"error": {"code": "not_run", "message": "Not run: the person sent you a note while this step was running. "
                                                   "Read it and decide your next calls again."}}
ANSWER_NOW = {"error": {"code": "answer_now", "message": "No more tools in this run: write your answer now."}}
# The shared system prompt names Gemini in places (it was written for it): whoever answers, it means the model.
IDENTITY_NOTE = ("\n\nWhere these instructions or a tool's description say \"Gemini\", they mean you: the model answering "
                 "in Wizard.")
log = logging.getLogger("wizard.chatgpt")
sleep = asyncio.sleep  # one place to wait, so tests need not


@dataclass
class Refusal:
    """A request OpenAI would not act on now: worth another try after a wait."""
    status: int
    detail: str
    delay: float | None = None


@dataclass
class Reply:
    """One model turn: the items kept for the conversation, the tool calls, the words, token usage and how it ended."""
    items: list[dict[str, Any]] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    text: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    ended: str = ""  # "completed", "incomplete: <reason>", or "" when the stream stopped without saying
    limits: dict[str, Any] = field(default_factory=dict)  # the plan's own usage windows, as the response's headers say

    @property
    def empty(self) -> bool:
        return not self.calls and not self.text.strip()


def function_tools(tools: ToolBridge) -> list[dict[str, Any]]:
    return [{"type": "function", "name": t["name"], "description": t["description"], "parameters": t["inputSchema"],
             "strict": False} for t in tools.describe()]


def user_item(text: str) -> dict[str, Any]:
    return {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}


def kept_item(item: dict[str, Any]) -> dict[str, Any] | None:
    """An output item as it goes back in the next request. Nothing is stored on OpenAI's side, so the server's item ids
    mean nothing to it and are left out (as Codex CLI does); reasoning goes back as its encrypted content."""
    kind = item.get("type")
    if kind == "reasoning":
        if not item.get("encrypted_content"):
            return None
        return {"type": "reasoning", "summary": item.get("summary") or [], "encrypted_content": item["encrypted_content"]}
    if kind == "message":
        parts = [{"type": "output_text", "text": str(p.get("text") or "")} for p in item.get("content") or []
                 if isinstance(p, dict) and p.get("type") == "output_text"]
        return {"type": "message", "role": "assistant", "content": parts} if parts else None
    if kind == "function_call":
        return {"type": "function_call", "call_id": item.get("call_id"), "name": item.get("name"),
                "arguments": item.get("arguments") or "{}"}
    return None


def plan_limits(headers: Any) -> dict[str, Any]:
    """How much of the person's ChatGPT plan is used, as the service says in each response's headers (the ones Codex
    CLI reads: x-codex-primary-used-percent, -window-minutes, -reset-at, and the same for secondary). Empty when the
    service sends none: the numbers are shown to the person, never needed to answer."""
    windows = {}
    for name in ("primary", "secondary"):
        try:
            used = float(headers.get(f"x-codex-{name}-used-percent", ""))
        except (TypeError, ValueError):
            continue
        window: dict[str, Any] = {"used_percent": round(max(0.0, used), 1)}
        for key, header in (("window_minutes", f"x-codex-{name}-window-minutes"), ("reset_at", f"x-codex-{name}-reset-at")):
            raw = str(headers.get(header, "") or "")
            if raw.isdigit():
                window[key] = int(raw)
        windows[name] = window
    return windows


def error_words(status: int, body: str) -> tuple[str, str, float | None]:
    """OpenAI's error as (code, message, seconds until the limit resets or None), from a JSON error body."""
    try:
        data: Any = json.loads(body)
    except json.JSONDecodeError:
        data = None
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        detail = data.get("detail") if isinstance(data, dict) else None
        return "", " ".join(str(detail or body or f"HTTP {status}").split())[:600], None
    resets = error.get("resets_in_seconds")
    if resets is None and error.get("resets_at"):
        try:
            resets = max(0.0, float(error["resets_at"]) - time.time())
        except (TypeError, ValueError):
            resets = None
    return (str(error.get("code") or error.get("type") or ""), " ".join(str(error.get("message") or body).split())[:600],
            float(resets) if isinstance(resets, int | float) else None)


def _about(seconds: float | None) -> str:
    if not seconds:
        return ""
    minutes = round(seconds / 60)
    if minutes < 90:
        return f" (back in about {max(1, minutes)} min)"
    return f" (back in about {minutes / 60:.0f} h)" if minutes < 48 * 60 else f" (back in about {minutes / 1440:.0f} days)"


def retry_delay(hint: float | None, attempt: int) -> float:
    backoff = min(30.0, 3.0 * 2 ** attempt)
    return min(120.0, max(backoff, hint or 0.0)) * (1 + 0.2 * random.random())  # noqa: S311 - jitter


class ChatGPTRuntime:
    kind: RuntimeKind = "chatgpt"
    name = "ChatGPT"
    steering = True  # Wizard runs the loop, so a note joins the conversation before the next step

    def __init__(self, model: str, secret_box: SecretBox, thinking: str = "high", api_base: str = API_BASE,
                 transport: httpx.AsyncBaseTransport | None = None, proxy: str | None = None, max_steps: int = MAX_STEPS,
                 version: str = "dev", client_version: str | None = None):
        self.model = model
        self.client_version = client_version or CLIENT_VERSION
        self.secret_box = secret_box
        self.effort = EFFORT.get(thinking, "medium")
        self.api_base = api_base
        self.transport = transport
        self.proxy = proxy
        self.max_steps = max(MAX_STEPS, max_steps)
        self.user_agent = f"wizard/{version}"
        self._refreshing: dict[str, asyncio.Lock] = {}  # one refresh at a time per person: the refresh token changes

    def label(self) -> str:
        return f"ChatGPT sign-in · {self.model}"

    @staticmethod
    def catalog_path(user_home: Path) -> Path:
        return user_home / "chatgpt-models.json"

    def known_models(self, user_home: Path) -> list[dict[str, str]] | None:
        """The account's own models as last read ([{id, name}], the account's default first), or None if never read."""
        try:
            kept = json.loads(self.catalog_path(user_home).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        models = kept.get("models") if isinstance(kept, dict) else None
        if not isinstance(models, list):
            return None
        return [{"id": m["id"], "name": str(m.get("name") or m["id"])} for m in models
                if isinstance(m, dict) and isinstance(m.get("id"), str) and MODEL_ID.match(m["id"])] or None

    async def catalog(self, user_home: Path, fresh: bool = False) -> list[dict[str, str]] | None:
        """Reads the models this person's ChatGPT account may use, as Codex CLI does, and keeps the list in their folder.
        The models the service marks for its picker, in its own order. None (and the last list stays) when the person
        is not signed in or the service does not answer: the list is a convenience, never a reason to fail."""
        path = self.catalog_path(user_home)
        try:
            if not fresh and time.time() - path.stat().st_mtime < CATALOG_TTL_S:
                return self.known_models(user_home)
        except OSError:
            pass
        if self.signed_in(user_home) is None:
            return None
        try:
            async with self._http() as http:
                tokens = await self._tokens_for(http, user_home)
                headers = {k: v for k, v in self._headers(tokens, "models").items() if k not in ("session_id", "Accept")}
                response = await http.get(f"{self.api_base}/models", params={"client_version": self.client_version},
                                          headers={**headers, "Accept": "application/json"}, timeout=15.0)
            response.raise_for_status()
            listed = response.json().get("models")
        except (AgentFailure, httpx.HTTPError, ValueError, AttributeError) as error:
            log.info("chatgpt models: not read (%s)", type(error).__name__ if not isinstance(error, httpx.HTTPStatusError)
                     else f"HTTP {error.response.status_code}")
            return None
        shown = [m for m in listed if isinstance(m, dict) and isinstance(m.get("slug"), str) and MODEL_ID.match(m["slug"])
                 and m.get("visibility", "list") == "list"] if isinstance(listed, list) else []
        shown.sort(key=lambda m: int(m["priority"]) if isinstance(m.get("priority"), int) else 10**6)
        models = [{"id": m["slug"], "name": str(m.get("display_name") or m["slug"])[:80]} for m in shown]
        if not models:
            return None
        await asyncio.to_thread(path.write_text, json.dumps({"models": models}), "utf-8")
        return models

    @staticmethod
    def token_path(user_home: Path) -> Path:
        return user_home / "secrets" / "chatgpt_tokens.bin"

    def signed_in(self, user_home: Path) -> openai_oauth.Tokens | None:
        return openai_oauth.Tokens.loads(self.secret_box.read(self.token_path(user_home)))

    async def readiness(self, user_home: Path, user_email: str) -> dict[str, Any]:
        if self.signed_in(user_home) is None:
            return {"ready": False, "reason": "Sign in with ChatGPT to ask questions.", "code": SIGNIN_CODE}
        return {"ready": True, "reason": None}

    def _http(self) -> httpx.AsyncClient:
        timeout = httpx.Timeout(300.0, connect=20.0)
        if self.transport:
            return httpx.AsyncClient(timeout=timeout, transport=self.transport)
        return outbound.client(self.api_base, override=self.proxy, timeout=timeout)

    async def _tokens_for(self, http: httpx.AsyncClient, user_home: Path, force: bool = False) -> openai_oauth.Tokens:
        """The person's own tokens, refreshed when the access token is about to expire (or was refused: `force`). The
        new set is stored before it is used, because OpenAI's refresh token changes with every refresh."""
        path = self.token_path(user_home)
        async with self._refreshing.setdefault(str(path), asyncio.Lock()):
            tokens = self.signed_in(user_home)
            if tokens is None:
                raise AgentFailure(SIGNIN_CODE, "Sign in with ChatGPT before asking questions.")
            if tokens.fresh() and not force:
                return tokens
            try:
                tokens = await openai_oauth.refresh(http, tokens)
            except openai_oauth.OAuthError as error:
                raise AgentFailure(SIGNIN_CODE, error.message) from None
            self.secret_box.write(path, tokens.dumps())
            return tokens

    def _headers(self, tokens: openai_oauth.Tokens, session: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {tokens.access_token}", "chatgpt-account-id": tokens.account_id,
                "originator": openai_oauth.ORIGINATOR, "User-Agent": self.user_agent,
                "OpenAI-Beta": "responses=experimental", "Accept": "text/event-stream", "session_id": session}

    def _body(self, session: str, items: list[dict[str, Any]], tools: list[dict[str, Any]], final_note: str = "",
              effort: str | None = None, instructions: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model, "store": False, "stream": True,
            "instructions": (instructions or system_prompt() + IDENTITY_NOTE) + (f"\n\n{final_note}" if final_note else ""),
            "input": items, "include": ["reasoning.encrypted_content"], "prompt_cache_key": session,
            "reasoning": {"effort": effort or self.effort, "summary": "auto"}, "text": {"verbosity": "medium"}}
        if tools:
            # Declared but not callable once the answer is due: earlier turns' calls stay valid, no new one is written.
            body.update(tools=tools, tool_choice="none" if final_note else "auto", parallel_tool_calls=True)
        return body

    async def _request(self, http: httpx.AsyncClient, tokens: openai_oauth.Tokens, session: str, body: dict[str, Any],
                       emit: Emit | None) -> Reply | Refusal:
        """One model turn as OpenAI streamed it, or a refusal worth another try."""
        reply = Reply()
        async with http.stream("POST", f"{self.api_base}/responses", json=body,
                               headers=self._headers(tokens, session)) as response:
            if response.status_code >= 400:
                text = (await response.aread()).decode("utf-8", "replace")
                code, message, resets = error_words(response.status_code, text)
                said = {"OpenAI's reply": f"HTTP {response.status_code}: {message}", "Model": self.model}
                if response.status_code == 401:
                    raise _Unauthorized(message)
                if code in PLAN_LIMITS or (response.status_code == 429 and resets and resets > 300):
                    raise AgentFailure("model_quota", f"Your ChatGPT plan's limit for {self.model} is used up"
                                                      f"{_about(resets)}. Try again once it resets, or choose another "
                                                      "model in Account.", said)
                if response.status_code in RETRY_STATUSES:
                    retry_after = response.headers.get("retry-after", "")
                    return Refusal(response.status_code, message, float(retry_after) if retry_after.isdigit() else resets)
                if response.status_code == 403:
                    raise AgentFailure("model_permission_denied", "ChatGPT refused the request for your account (check "
                                                                  "that your plan includes this model).", said)
                hint = (" Choose another model in Account." if response.status_code in (400, 404) and "model" in
                        message.lower() else "")
                raise AgentFailure("model_error", f"ChatGPT did not accept the request ({response.status_code})." + hint,
                                   said)
            reply.limits = plan_limits(response.headers)
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    event = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                refusal = await self._consume(event, reply, emit)
                if refusal is not None:
                    return refusal
        return reply

    async def _consume(self, event: dict[str, Any], reply: Reply, emit: Emit | None) -> Refusal | None:
        kind = str(event.get("type") or "")
        if kind == "response.output_text.delta":
            delta = str(event.get("delta") or "")
            reply.text += delta
            if delta and emit:
                await emit("text_delta", {"text": delta, "delta": True})
        elif kind == "response.output_item.done" and isinstance(event.get("item"), dict):
            item = event["item"]
            kept = kept_item(item)
            if kept:
                reply.items.append(kept)
            if item.get("type") == "function_call":
                reply.calls.append(item)
        elif kind in ("response.completed", "response.done", "response.incomplete"):
            response: dict[str, Any] = event["response"] if isinstance(event.get("response"), dict) else {}
            reply.usage = dict(response.get("usage") or {})
            reason = (response.get("incomplete_details") or {}).get("reason") if kind == "response.incomplete" else None
            reply.ended = f"incomplete: {reason or 'no reason given'}" if kind == "response.incomplete" else "completed"
        elif kind in ("response.failed", "error"):
            response = event["response"] if isinstance(event.get("response"), dict) else {}
            error = response.get("error") if kind == "response.failed" else event
            error = error if isinstance(error, dict) else {}
            code, message = str(error.get("code") or error.get("type") or ""), str(error.get("message") or "no message")
            said = {"OpenAI's reply": f"{code or 'error'}: {message}"[:1000], "Model": self.model}
            if code in PLAN_LIMITS:
                raise AgentFailure("model_quota", f"Your ChatGPT plan's limit for {self.model} is used up. Try again once "
                                                  "it resets, or choose another model in Account.", said)
            if code in ("rate_limit_exceeded", "server_error", "server_is_overloaded", "slow_down", ""):
                return Refusal(0, message)
            raise AgentFailure("model_error", f"ChatGPT stopped the answer: {message[:300]}", said)
        return None

    async def _step(self, http: httpx.AsyncClient, state: _Run, items: list[dict[str, Any]], emit: Emit) -> Reply:
        """One step of the run. A sign-in OpenAI refuses is refreshed once; a busy server or a per-minute limit is
        waited for (not shown: the log and Error details keep it), up to MAX_RETRIES tries."""
        refreshed = False
        for attempt in range(MAX_RETRIES):
            session = state.session or state.request.run_id
            body = self._body(session, items, state.tools, state.final_note, state.effort, state.instructions)
            try:
                result = await self._request(http, state.tokens, session, body, emit)
            except _Unauthorized as error:
                if refreshed:
                    raise AgentFailure(SIGNIN_CODE, "ChatGPT no longer accepts your sign-in. Sign in with ChatGPT again.",
                                       {"OpenAI's reply": f"HTTP 401: {error}"[:1000]}) from None
                state.tokens, refreshed = await self._tokens_for(http, state.request.user_home, force=True), True
                continue
            if isinstance(result, Reply):
                return result
            if attempt + 1 >= MAX_RETRIES:
                raise AgentFailure("model_capacity", f"ChatGPT kept refusing requests for {self.model} (busy, or a "
                                                     "per-minute limit). Try again in a few minutes.",
                                   {"OpenAI's reply": f"HTTP {result.status or '?'}: {result.detail}"[:1000],
                                    "Tries": str(MAX_RETRIES), "Model": self.model})
            delay = retry_delay(result.delay, attempt)
            log.info("run %s: waiting %.0f s for ChatGPT (HTTP %s: %s; try %d of %d)", state.request.run_id, delay,
                     result.status or "?", result.detail[:200], attempt + 1, MAX_RETRIES)
            await emit("model_wait", {"seconds": round(delay, 1), "reason": "rate" if result.status == 429 else "busy",
                                      "models": [self.model], "round": attempt + 1})
            await sleep(delay)
        raise AssertionError("unreachable")

    async def title(self, user_home: Path, user_id: str, run_id: str, question: str) -> str | None:
        """A short name for a new chat, from its first question: one small request beside the answer, with little
        thinking. None when ChatGPT cannot say: the chat keeps its question as its name."""
        body = self._body(f"{run_id}-title", [user_item(TITLE_PROMPT.format(question=question[:4000]))], [], effort="low")
        body["instructions"] = "You name chats. Reply with the name only."
        try:
            async with self._http() as http:
                tokens = await self._tokens_for(http, user_home)
                reply = await self._request(http, tokens, f"{run_id}-title", body, None)
        except (AgentFailure, _Unauthorized, httpx.HTTPError, ValueError) as error:
            log.info("run %s: no title from ChatGPT (%s)", run_id, error)
            return None
        return clean_title(reply.text) if isinstance(reply, Reply) else None

    async def run(self, request: AgentRequest, emit: Emit, tools: ToolBridge, cancelled: Any) -> None:
        try:
            await self._run(request, emit, tools, cancelled)
        except httpx.HTTPError as error:
            raise AgentFailure("network_error", outbound.explain(error, self.api_base, self.proxy),
                               {"Network error": f"{type(error).__name__}: {error}"[:1000]}) from None

    async def _spent(self, reply: Reply, emit: Emit) -> None:
        """What one step cost, for the page and Wizard's usage guard (ChatGPT counts cached input inside input)."""
        usage = reply.usage
        cached = (usage.get("input_tokens_details") or {}).get("cached_tokens") if isinstance(
            usage.get("input_tokens_details"), dict) else 0
        await emit("model_usage", model_usage("chatgpt", self.model, int(usage.get("input_tokens") or 0), int(cached or 0),
                                              int(usage.get("output_tokens") or 0), limits=reply.limits or None))

    async def think(self, request: AgentRequest, instructions: str, text: str, emit: Emit, cancelled: Any, *,
                    part: str, effort: str | None = None, stream: bool = True) -> str:
        """One answer without tools, under the person's own sign-in: the plan or the final answer of an Eco run."""
        async def quiet(kind: str, payload: dict[str, Any]) -> None:
            if stream or kind != "text_delta":
                await emit(kind, payload)
        try:
            async with self._http() as http:
                state = _Run(request, await self._tokens_for(http, request.user_home), [],
                             session=f"{request.run_id}-{part}", instructions=instructions, effort=effort)
                items = [user_item(text)]
                reply = await self._step(http, state, items, quiet)
                await self._spent(reply, emit)
                if reply.empty and not cancelled():  # asked once more, as in a run
                    reply = await self._step(http, state, items, quiet)
                    await self._spent(reply, emit)
        except httpx.HTTPError as error:
            raise AgentFailure("network_error", outbound.explain(error, self.api_base, self.proxy),
                               {"Network error": f"{type(error).__name__}: {error}"[:1000]}) from None
        if not reply.text.strip():
            raise AgentFailure("empty_answer", f"ChatGPT sent back nothing for the {part}.",
                               {"How the turn ended": reply.ended or "the stream stopped without saying", "Model": self.model})
        return reply.text.strip()

    async def _run(self, request: AgentRequest, emit: Emit, tools: ToolBridge, cancelled: Any) -> None:
        async with self._http() as http:
            state = _Run(request, await self._tokens_for(http, request.user_home), function_tools(tools))
            await emit("agent_session", {"session_id": request.run_id, "model": self.model})
            items: list[dict[str, Any]] = [user_item(request.prompt)]
            totals = {"tool_calls": 0, "input_tokens": 0, "output_tokens": 0}
            for step in range(1, self.max_steps + 1):
                if cancelled():
                    raise AgentFailure("cancelled", "The run was cancelled.")
                if not state.tokens.fresh():  # a run may outlast the access token: a fresh one under the same sign-in
                    state.tokens = await self._tokens_for(http, request.user_home)
                # The person's notes join the conversation before the next step, and a system they switched on mid-run
                # brings its tools. Tools are never taken away mid-run: a switched-off system's tools refuse.
                items.extend(user_item(note) for note in await tools.take_steers())
                state.tools = function_tools(tools)
                # The run's time is nearly up (or the model was told to stop and kept calling tools): this step writes the
                # answer with tools off. Why goes in the instructions, not the person's turn.
                notice = None if state.final_note else tools.answer_now()
                if notice:
                    state.final_note = notice
                    log.info("run %s step %d: the answer is due; tools are off for this step", request.run_id, step)
                    await emit("status", {"message": "Writing the answer with what Wizard has found"})
                began = time.monotonic()
                reply = await self._step(http, state, items, emit)
                await self._spent(reply, emit)
                tries = 1
                while reply.empty:
                    if cancelled():
                        raise AgentFailure("cancelled", "The run was cancelled.")
                    if tries >= EMPTY_TRIES:
                        raise AgentFailure("empty_answer", f"ChatGPT sent back an empty turn {tries} times in a row: no "
                                                           "answer and no request for data.",
                                           {"How the turn ended": reply.ended or "the stream stopped without saying",
                                            "Step": f"{step} (after {totals['tool_calls']} tool calls)", "Model": self.model})
                    log.warning("run %s step %d: a turn with neither text nor a tool call (%s)", request.run_id, step,
                                reply.ended or "stream cut off")
                    reply, tries = await self._step(http, state, items, emit), tries + 1
                    await self._spent(reply, emit)
                tools.step_took(time.monotonic() - began)
                totals["input_tokens"] += int(reply.usage.get("input_tokens") or 0)
                totals["output_tokens"] += int(reply.usage.get("output_tokens") or 0)
                log.info("run %s step %d on %s: %s input tokens, %d tool call(s)", request.run_id, step, self.model,
                         reply.usage.get("input_tokens", "?"), len(reply.calls))
                items.extend(reply.items)
                if not reply.calls:
                    if tools.steers_waiting():  # a note came while the model wrote: it reads the note and goes on
                        items.extend(user_item(note) for note in await tools.take_steers())
                        continue
                    await emit("agent_stats", {"stats": totals})
                    return
                for call in reply.calls:
                    items.append({"type": "function_call_output", "call_id": call.get("call_id"),
                                  "output": await self._result(call, state, tools, totals)})
            raise AgentFailure("too_many_steps", f"ChatGPT used more than {self.max_steps} steps without finishing.")

    @staticmethod
    async def _result(call: dict[str, Any], state: _Run, tools: ToolBridge, totals: dict[str, int]) -> str:
        """What a tool call gets back, as text: the tool's own JSON, or why it was not run."""
        if state.final_note:  # tools are off: a call written anyway is not run
            return json.dumps(ANSWER_NOW)
        if tools.steers_waiting():
            return json.dumps(NOT_RUN)
        try:
            arguments = json.loads(str(call.get("arguments") or "{}"))
        except json.JSONDecodeError:
            arguments = None
        if not isinstance(arguments, dict):
            return json.dumps({"error": {"code": "invalid_arguments", "message": "The arguments were not a JSON object. "
                                                                                 "Write the call again."}})
        totals["tool_calls"] += 1
        ok, text = await tools.call(str(call.get("name")), arguments)
        return text if ok else json.dumps({"error": json.loads(text).get("error")})


@dataclass
class _Run:
    """What one run carries between its steps."""
    request: AgentRequest
    tokens: openai_oauth.Tokens
    tools: list[dict[str, Any]]
    final_note: str = ""  # why the answer is due: from then on the steps may not call tools
    session: str = ""  # the cache key and session id of the requests; the run's id unless it is a part of an Eco run
    instructions: str | None = None  # in place of Wizard's system prompt (an Eco run's plan)
    effort: str | None = None


class _Unauthorized(Exception):
    """OpenAI answered 401: the access token is refreshed once before the sign-in is called expired."""
