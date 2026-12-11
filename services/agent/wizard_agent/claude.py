"""Claude runtime: Wizard's agent loop over Anthropic's Messages API, under the person's own Claude sign-in or API key.

Requests go through Anthropic's own Python SDK (`anthropic`), which is imported only when Claude is used: a PC whose
Application Control blocks one of the SDK's files loses Claude, not Wizard. The credential is the person's own, from
"Sign in with Claude" (the Claude Console sign-in, claude_oauth.py) or an API key they pasted; both are billed to their
Console organisation, never to a claude.ai plan. The SDK is given exactly that credential, so nothing in the service's
environment (ANTHROPIC_API_KEY, a profile on disk) ever answers for someone else.

Claude chooses every tool call; Wizard only runs them through the same registry, rights checks and evidence capture as
every other runtime. Each step is streamed. Claude's thinking is adaptive and its blocks go back unchanged; history is
only ever appended to. A request Anthropic's safety classifiers decline is retried on Anthropic's side on the model it
recommends (`fallbacks: "default"`); the run records the model that answered."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from . import claude_oauth, outbound
from .prompting import TITLE_PROMPT, clean_title, system_prompt
from .runtime import AgentFailure, AgentRequest, Emit, RuntimeKind, ToolBridge
from .secret_box import SecretBox

API_BASE = claude_oauth.API_BASE
DEFAULT_MODEL = "claude-opus-5-5"
# What the Account page offers; WIZARD_CLAUDE_MODELS replaces the list when Anthropic's models change.
MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2")
SIGNIN_CODE = "claude_signin_required"
MAX_STEPS = 200  # a runaway backstop, as for Gemini: the run's time limit and Wizard's tool checks end a long run
MAX_TOKENS = 64000
MAX_WAITS = 6    # rounds of waiting for a busy or rate-limited API, after the SDK's own two retries
BAD_JSON_TRIES = 2
EMPTY_TRIES = 2
FALLBACK_BETA = "server-side-fallback-2026-07-01"
EFFORT = {"none": "low", "low": "low", "high": "high"}  # Wizard's thinking setting -> effort (thinking is adaptive)
NOT_RUN = ("Not run: the person sent you a note while this step was running. Read it and decide your next calls again.")
ANSWER_NOW = "No more tools in this run: write your answer now."
CUT_OFF = "Not run: your reply reached its output limit before this call was complete. Write the call again."
# The shared system prompt names Gemini in places (it was written for it): whoever answers, it means the model.
IDENTITY_NOTE = ("\n\nWhere these instructions or a tool's description say \"Gemini\", they mean you: the model answering "
                 "in Wizard.")
log = logging.getLogger("wizard.claude")
sleep = asyncio.sleep  # one place to wait, so tests need not


def claude_tools(tools: ToolBridge) -> list[dict[str, Any]]:
    """Wizard's tools as Claude reads them. Their inputs stream as they are written; the registry checks every call's
    arguments against the tool's own schema before anything runs, so a cut-off input is refused, not run."""
    return [{"name": t["name"], "description": t["description"], "input_schema": t["inputSchema"],
             "eager_input_streaming": True} for t in tools.describe()]


def _error_words(error: Any) -> str:
    body = getattr(error, "body", None)
    inner = body.get("error") if isinstance(body, dict) else None
    words = str(inner.get("message") or "") if isinstance(inner, dict) else ""
    return " ".join((words or str(getattr(error, "message", "") or error)).split())[:800]


def _said(error: Any, model: str) -> dict[str, str]:
    details = {"Anthropic's reply": f"HTTP {getattr(error, 'status_code', '?')}: {_error_words(error)}", "Model": model}
    request_id = getattr(error, "request_id", None)
    if request_id:
        details["Request id"] = str(request_id)
    return details


def retry_delay(hint: float | None, attempt: int) -> float:
    backoff = min(30.0, 5.0 * 2 ** attempt)
    return min(120.0, max(backoff, hint or 0.0)) * (1 + 0.2 * random.random())  # noqa: S311 - jitter


@dataclass
class Credential:
    """The person's own way in: an API key, or the tokens of their Console sign-in."""
    key: str | None = None
    tokens: claude_oauth.Tokens | None = None


class ClaudeRuntime:
    kind: RuntimeKind = "claude"
    steering = True  # Wizard runs the loop, so a note joins the conversation before the next step

    def __init__(self, model: str, secret_box: SecretBox, thinking: str = "high", api_base: str = API_BASE,
                 transport: Any = None, oauth_transport: httpx.AsyncBaseTransport | None = None,
                 proxy: str | None = None, max_steps: int = MAX_STEPS):
        self.model = model
        self.secret_box = secret_box
        self.effort = EFFORT.get(thinking, "medium")
        self.api_base = api_base
        self.transport = transport              # the SDK's HTTP transport (httpx2), for tests
        self.oauth_transport = oauth_transport  # the sign-in's (httpx), for tests
        self.proxy = proxy
        self.max_steps = max(MAX_STEPS, max_steps)
        self._refreshing: dict[str, asyncio.Lock] = {}  # one refresh at a time per person

    def label(self) -> str:
        return f"Claude API · {self.model}"

    @staticmethod
    def token_path(user_home: Path) -> Path:
        return user_home / "secrets" / "claude_tokens.bin"

    @staticmethod
    def key_path(user_home: Path) -> Path:
        return user_home / "secrets" / "anthropic_api_key.bin"

    def credential(self, user_home: Path) -> Credential | None:
        key = (self.secret_box.read(self.key_path(user_home)) or "").strip()
        if key:
            return Credential(key=key)
        tokens = claude_oauth.Tokens.loads(self.secret_box.read(self.token_path(user_home)))
        return Credential(tokens=tokens) if tokens else None

    async def readiness(self, user_home: Path, user_email: str) -> dict[str, Any]:
        if self.credential(user_home) is None:
            return {"ready": False, "reason": "Sign in with Claude (or add an Anthropic API key) to ask questions.",
                    "code": SIGNIN_CODE}
        try:
            import anthropic  # noqa: F401 - only checks that the SDK loads on this PC
        except Exception as error:  # noqa: BLE001 - a blocked file surfaces as ImportError or OSError
            return {"ready": False, "reason": f"Claude's library could not be loaded on this PC ({type(error).__name__}: "
                                              f"{str(error)[:200]}). Choose Gemini or ChatGPT in Account."}
        return {"ready": True, "reason": None}

    async def _tokens_for(self, user_home: Path, force: bool = False) -> claude_oauth.Tokens:
        """The person's own sign-in tokens, refreshed when the access token is about to expire (or was refused)."""
        path = self.token_path(user_home)
        async with self._refreshing.setdefault(str(path), asyncio.Lock()):
            tokens = claude_oauth.Tokens.loads(self.secret_box.read(path))
            if tokens is None:
                raise AgentFailure(SIGNIN_CODE, "Sign in with Claude before asking questions.")
            if tokens.fresh() and not force:
                return tokens
            http = (httpx.AsyncClient(timeout=30, transport=self.oauth_transport) if self.oauth_transport
                    else await asyncio.to_thread(outbound.client, claude_oauth.TOKEN_ENDPOINT, override=self.proxy))
            try:
                async with http:
                    tokens = await claude_oauth.refresh(http, tokens)
            except claude_oauth.OAuthError as error:
                raise AgentFailure(SIGNIN_CODE, error.message) from None
            except httpx.HTTPError as error:
                raise AgentFailure("network_error", outbound.explain(error, claude_oauth.TOKEN_ENDPOINT, self.proxy)) from None
            self.secret_box.write(path, tokens.dumps())
            return tokens

    async def _client(self, user_home: Path) -> tuple[Any, dict[str, Any]]:
        """Anthropic's client for this person alone, and what every model request of theirs carries (their workspace).
        The credential is given explicitly, so the SDK reads none from the environment or a profile on disk."""
        import anthropic
        from anthropic.lib.credentials import AccessToken

        credential = self.credential(user_home)
        if credential is None:
            raise AgentFailure(SIGNIN_CODE, "Sign in with Claude (or add an Anthropic API key) before asking questions.")
        if self.transport is not None:
            http = anthropic.DefaultAsyncHttpxClient(transport=self.transport)
        else:
            proxy, _ = await asyncio.to_thread(outbound.proxy_for, self.api_base, self.proxy)
            http = anthropic.DefaultAsyncHttpxClient(verify=outbound.ssl_context(), proxy=proxy, trust_env=False)
        common: dict[str, Any] = {"base_url": self.api_base, "http_client": http, "timeout": 600.0, "max_retries": 2}
        if credential.key:
            return anthropic.AsyncAnthropic(api_key=credential.key, **common), {}
        runtime = self

        async def signed_in(*, force_refresh: bool = False) -> Any:
            tokens = await runtime._tokens_for(user_home, force=force_refresh)
            return AccessToken(tokens.access_token, int(tokens.expires_at))

        workspace = credential.tokens.workspace_id if credential.tokens else ""
        return anthropic.AsyncAnthropic(credentials=signed_in, **common), ({"workspace_id": workspace} if workspace else {})

    def _failure(self, error: Any) -> AgentFailure:
        """Anthropic's error as the person reads it."""
        import anthropic
        said = _said(error, self.model)
        words = _error_words(error).lower()
        if isinstance(error, anthropic.AuthenticationError):
            return AgentFailure(SIGNIN_CODE, "Anthropic no longer accepts your sign-in or API key. Sign in with Claude "
                                             "again (Account).", said)
        if "credit balance" in words:
            return AgentFailure("model_quota", "Your Claude Console organisation has no API credits left. Add credits in "
                                               "the Console (Billing), then ask again.", said)
        if isinstance(error, anthropic.PermissionDeniedError):
            return AgentFailure("model_permission_denied", "Anthropic refused the request for your account (check that "
                                                           f"your workspace may use {self.model}).", said)
        if isinstance(error, anthropic.NotFoundError):
            return AgentFailure("model_error", f"Anthropic does not know the model {self.model}. Choose another model in "
                                               "Account.", said)
        if getattr(error, "status_code", 0) == 429:
            return AgentFailure("model_capacity", f"Anthropic kept refusing requests for {self.model} (rate limit). Try "
                                                  "again in a few minutes.", said)
        if getattr(error, "status_code", 0) >= 500:
            return AgentFailure("model_capacity", f"Anthropic's API was busy or failed for {self.model}. Try again in a "
                                                  "few minutes.", said)
        return AgentFailure("model_error", f"Claude did not accept the request ({getattr(error, 'status_code', '?')}).",
                            said)

    def _network(self, error: Exception) -> AgentFailure:
        cause = error.__cause__ or error
        if isinstance(cause, AgentFailure):  # the person's sign-in could not be refreshed: the SDK wraps what it raised
            return cause
        route = outbound.describe(self.api_base, self.proxy)
        return AgentFailure("network_error",
                            f"Wizard could not reach api.anthropic.com. Route: {route}. If your network needs a different "
                            f"proxy, set WIZARD_PROXY=http://host:port in .env and restart. ({type(cause).__name__}: "
                            f"{str(cause)[:200]})", {"Network error": f"{type(cause).__name__}: {cause}"[:1000]})

    async def check(self, user_home: Path) -> None:
        """Whether Anthropic accepts the person's credential: one free request (the model's own entry). Raises
        AgentFailure when it does not, so a mistyped API key is refused when it is saved, not at the first question."""
        import anthropic
        client, _ = await self._client(user_home)
        try:
            async with client:
                await client.models.retrieve(self.model)
        except anthropic.NotFoundError:
            return  # the credential was accepted; the model is a choice the person can change
        except anthropic.APIConnectionError as error:
            raise self._network(error) from None
        except anthropic.APIStatusError as error:
            raise self._failure(error) from None

    async def title(self, user_home: Path, user_id: str, run_id: str, question: str) -> str | None:
        """A short name for a new chat, from its first question: one small request beside the answer, at low effort.
        None when Claude cannot say: the chat keeps its question as its name."""
        try:
            import anthropic
        except Exception:  # noqa: BLE001 - the SDK does not load on this PC: the answer says so, the name is skipped
            return None
        try:
            client, extra = await self._client(user_home)
            async with client:
                message = await client.beta.messages.create(
                    model=self.model, max_tokens=2000, output_config={"effort": "low"},
                    messages=[{"role": "user", "content": TITLE_PROMPT.format(question=question[:4000])}], **extra)
        except (AgentFailure, anthropic.AnthropicError, ValueError) as error:
            log.info("run %s: no title from Claude (%s)", run_id, type(error).__name__)
            return None
        if message.stop_reason != "end_turn":
            return None
        return clean_title("".join(block.text for block in message.content if block.type == "text"))

    async def run(self, request: AgentRequest, emit: Emit, tools: ToolBridge, cancelled: Any) -> None:
        import anthropic
        client, extra = await self._client(request.user_home)
        credential = self.credential(request.user_home)
        try:
            async with client:
                if credential and not credential.key:  # a sign-in that has run out is said before anything is sent
                    await self._tokens_for(request.user_home)
                await self._run(client, extra, request, emit, tools, cancelled)
        except anthropic.APIConnectionError as error:
            raise self._network(error) from None
        except anthropic.APIStatusError as error:
            raise self._failure(error) from None

    async def _turn(self, client: Any, extra: dict[str, Any], state: _Run, emit: Emit) -> Any:
        """One model turn, streamed: Claude's words reach the page as they are written; the whole message comes back.
        A busy or rate-limited API is waited for (not shown: the log and Error details keep it) after the SDK's own
        retries; a tool input the SDK cannot read at all is asked for again."""
        import anthropic
        waits = bad_json = 0
        while True:
            try:
                async with client.beta.messages.stream(
                        model=self.model, max_tokens=MAX_TOKENS, system=system_prompt() + IDENTITY_NOTE,
                        messages=state.messages, tools=state.tools,
                        # Declared but not callable once the answer is due: earlier calls stay valid, no new one is made.
                        tool_choice={"type": "none" if state.final else "auto"},
                        thinking={"type": "adaptive"}, output_config={"effort": self.effort},
                        cache_control={"type": "ephemeral"},  # each step re-reads the conversation so far from the cache
                        # A request the safety classifiers decline is retried by Anthropic on the model it recommends.
                        betas=[FALLBACK_BETA], fallbacks="default", **extra) as stream:
                    async for event in stream:
                        if event.type == "text" and event.text:
                            await emit("text_delta", {"text": event.text, "delta": True})
                    return await stream.get_final_message()
            except ValueError as error:  # a tool input that is not JSON at all: nothing to answer, so ask again
                bad_json += 1
                log.warning("run %s: Claude wrote a tool input that could not be read (%s)", state.request.run_id, error)
                if bad_json > BAD_JSON_TRIES:
                    raise AgentFailure("model_error", "Claude kept writing a tool call that could not be read.",
                                       {"Model": self.model}) from None
            except anthropic.APIStatusError as error:
                busy = error.status_code == 429 or error.status_code >= 500
                if not busy or "credit balance" in _error_words(error).lower() or waits + 1 >= MAX_WAITS:
                    raise
                header = error.response.headers.get("retry-after", "") if error.response is not None else ""
                delay = retry_delay(float(header) if header.replace(".", "", 1).isdigit() else None, waits)
                reason = "rate" if error.status_code == 429 else "busy"
                log.info("run %s: waiting %.0f s for Claude (%s, round %d of %d)", state.request.run_id, delay, reason,
                         waits + 1, MAX_WAITS)
                await emit("model_wait", {"seconds": round(delay, 1), "reason": reason, "models": [self.model],
                                          "round": waits + 1})
                await sleep(delay)
                waits += 1

    async def _run(self, client: Any, extra: dict[str, Any], request: AgentRequest, emit: Emit, tools: ToolBridge,
                   cancelled: Any) -> None:
        state = _Run(request, [{"role": "user", "content": [{"type": "text", "text": request.prompt}]}],
                     claude_tools(tools))
        answered_by = self.model
        await emit("agent_session", {"session_id": request.run_id, "model": self.model})
        totals = {"tool_calls": 0, "input_tokens": 0, "output_tokens": 0}
        empty = 0
        for step in range(1, self.max_steps + 1):
            if cancelled():
                raise AgentFailure("cancelled", "The run was cancelled.")
            # The person's notes join the turn Claude reads next (after the tool results), and a system they switched on
            # mid-run brings its tools. Tools are never taken away mid-run: a switched-off system's tools refuse.
            state.note(await tools.take_steers())
            state.tools = claude_tools(tools)
            # The run's time is nearly up (or Claude was told to stop and kept calling tools): this step writes the
            # answer with tools off. Why is said as a system message after the conversation so far, which stays as it is.
            notice = None if state.final else tools.answer_now()
            if notice:
                state.final = True
                state.messages.append({"role": "system", "content": notice})
                log.info("run %s step %d: the answer is due; tools are off for this step", request.run_id, step)
                await emit("status", {"message": "Writing the answer with what Wizard has found"})
            began = time.monotonic()
            message = await self._turn(client, extra, state, emit)
            tools.step_took(time.monotonic() - began)
            usage = message.usage
            totals["input_tokens"] += (int(usage.input_tokens or 0) + int(usage.cache_read_input_tokens or 0)
                                       + int(usage.cache_creation_input_tokens or 0))
            totals["output_tokens"] += int(usage.output_tokens or 0)
            calls = [block for block in message.content if block.type == "tool_use"]
            log.info("run %s step %d on %s: %s input tokens, %d tool call(s), stop %s", request.run_id, step,
                     message.model, totals["input_tokens"], len(calls), message.stop_reason)
            if message.model and message.model != answered_by:  # Anthropic answered on its fallback model: say which
                answered_by = message.model
                await emit("agent_session", {"session_id": request.run_id, "model": answered_by})
            if message.stop_reason == "refusal":  # checked before anything of the turn is read or run
                details = getattr(message, "stop_details", None)
                category = str(getattr(details, "category", "") or "")
                raise AgentFailure("model_refused", "Claude declined this request" + (f" ({category})" if category else "")
                                   + ". Anthropic's safety checks stopped it, on the fallback model too; rephrase the "
                                   "question or choose another model in Account.",
                                   {"Stop reason": "refusal", "Category": category or "none given", "Model": answered_by,
                                    "Step": str(step)})
            if message.stop_reason == "model_context_window_exceeded":
                raise AgentFailure("model_error", "The conversation grew past what Claude can read at once. Start a new "
                                                  "chat for the next question.", {"Model": answered_by, "Step": str(step)})
            text = "".join(block.text for block in message.content if block.type == "text").strip()
            if not calls and not text and message.stop_reason != "pause_turn":
                empty += 1
                if empty >= EMPTY_TRIES:
                    raise AgentFailure("empty_answer", f"Claude sent back an empty turn {empty} times in a row: no answer "
                                                       "and no request for data.",
                                       {"Stop reason": str(message.stop_reason), "Model": answered_by,
                                        "Step": f"{step} (after {totals['tool_calls']} tool calls)"})
                log.warning("run %s step %d: a turn with neither text nor a tool call (%s)", request.run_id, step,
                            message.stop_reason)
                continue  # nothing was added to the conversation: the same turn is asked for again
            empty = 0
            state.messages.append({"role": "assistant", "content": message.content})  # thinking blocks included, unchanged
            if not calls:
                if message.stop_reason == "max_tokens":
                    await emit("warning", {"message": "Claude's answer reached its length limit and stops there."})
                if message.stop_reason == "pause_turn" or tools.steers_waiting():
                    # A note came while Claude wrote: it reads the note and goes on.
                    state.note(await tools.take_steers(), new_turn=message.stop_reason != "pause_turn")
                    continue
                await emit("agent_stats", {"stats": totals})
                return
            results = []
            for call in calls:
                results.append(await self._result(call, message.stop_reason == "max_tokens", state, tools, totals))
            state.messages.append({"role": "user", "content": results})
        raise AgentFailure("too_many_steps", f"Claude used more than {self.max_steps} steps without finishing.")

    @staticmethod
    async def _result(call: Any, cut_off: bool, state: _Run, tools: ToolBridge, totals: dict[str, int]) -> dict[str, Any]:
        """What a tool call gets back: the tool's own JSON, or why it was not run."""
        def refused(why: str) -> dict[str, Any]:
            return {"type": "tool_result", "tool_use_id": call.id, "content": why, "is_error": True}
        if state.final:  # tools are off: a call written anyway is not run
            return refused(ANSWER_NOW)
        if cut_off:  # the input may be half written: never run it
            return refused(CUT_OFF)
        if tools.steers_waiting():
            return refused(NOT_RUN)
        if not isinstance(call.input, dict):
            return refused(json.dumps({"INVALID_JSON": json.dumps(call.input, default=str)[:2000]}))
        totals["tool_calls"] += 1
        ok, text = await tools.call(str(call.name), dict(call.input))
        if ok:
            return {"type": "tool_result", "tool_use_id": call.id, "content": text}
        return refused(json.dumps({"error": json.loads(text).get("error")}))


@dataclass
class _Run:
    """What one run carries between its steps. The conversation is only ever appended to."""
    request: AgentRequest
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    final: bool = False  # the answer is due: the steps from now on may not call tools

    def note(self, notes: list[str], new_turn: bool = False) -> None:
        """The person's notes, in the turn Claude reads next: after the tool results of the last user turn, or as a turn
        of their own after something Claude wrote."""
        if not notes:
            return
        blocks = [{"type": "text", "text": note} for note in notes]
        last = self.messages[-1]
        if last["role"] == "system":  # nothing may come between a system message and Claude's reply to it
            last = self.messages[-2]
        if last["role"] == "user" and not new_turn:
            last["content"].extend(blocks)
        else:
            self.messages.append({"role": "user", "content": blocks})
