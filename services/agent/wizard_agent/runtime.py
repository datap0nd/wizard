"""Runtime interface shared by the Gemini CLI, Code Assist, ChatGPT, Claude, Eco and replay runtimes."""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

RuntimeKind = Literal["gemini-cli", "code-assist", "replay", "chatgpt", "claude", "claude-code", "eco"]


class AgentFailure(Exception):
    """A user-presentable failure with a stable code (model outage, sign-in required, timeout...). `details` is what the
    run card's Error details shows: the facts behind the message (Google's own reason and words), label -> value."""

    def __init__(self, code: str, message: str, details: dict[str, str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def redact(text: str, *secrets: str) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    # Google access and refresh tokens and API keys; Anthropic keys and sign-in tokens (sk-ant-...); OpenAI's sign-in
    # tokens, which are JWTs (three base64url parts).
    return re.sub(r"(ya29\.[A-Za-z0-9_\-]+|1//[A-Za-z0-9_\-]{20,}|AIza[0-9A-Za-z_\-]{30,}|sk-ant-[A-Za-z0-9_\-]{16,}"
                  r"|eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,})", "[redacted]", text)


@dataclass
class Turn:
    question: str
    answer: str
    work: list[str] = field(default_factory=list)  # what Wizard read for that answer: tools, SQL, evidence, the person's notes


@dataclass
class AgentRequest:
    run_id: str
    user_id: str
    user_email: str
    user_home: Path
    prompt: str
    question: str
    kind: Literal["ask", "check", "recurring", "explore", "task"]
    history: list[Turn] = field(default_factory=list)
    run_token: str = ""
    internal_url: str = ""
    output: str = "analysis"  # what the person asked for (the composer's Output): analysis | presentation
    # What this run may still cost by the provider's own count, when the person set themselves a monthly budget for it
    # (Claude Code, which reports each run's cost): the program stops the run itself once it is spent.
    budget_usd: float | None = None


Emit = Callable[[str, dict[str, Any]], Awaitable[None]]


class ToolBridge(Protocol):
    """In-process tool execution through the run manager (same checks and evidence as the MCP path), and the notes the
    person sends while the run works."""

    async def call(self, name: str, arguments: dict[str, Any]) -> tuple[bool, str]: ...

    def describe(self) -> list[dict[str, Any]]: ...

    def evidence_index(self) -> list[dict[str, Any]]: ...

    def steers_waiting(self) -> bool:
        """The person sent a note (a steer) that Gemini has not read yet."""
        ...

    async def take_steers(self) -> list[str]:
        """The person's notes not yet handed to Gemini, as Gemini reads them; each is marked read on the page."""
        ...

    def answer_now(self) -> str | None:
        """Why Gemini must write its answer in the next step, without tools (the run's time is nearly up, or it was told
        to stop gathering data and kept calling tools); None while it may go on."""
        ...

    def step_took(self, seconds: float) -> None:
        """How long one model step took, waits for Google included: a slow run keeps more time back for its answer."""
        ...

    def seconds_left(self) -> float:
        """Seconds until the run's own time limit."""
        ...

    def handover(self) -> dict[str, Any]:
        """What the run has gathered so far, for a model that writes the answer without tools (Eco): `findings` (the
        words since the last step), `asked` (the model asked the person a question and ends its turn with it),
        `evidence` (a bounded digest of this run's evidence), `visuals` and `decks` (what was prepared) and `notes`
        (what the person said meanwhile)."""
        ...


def model_usage(provider: str, model: str, input_tokens: int, cached_tokens: int, output_tokens: int,
                **extra: Any) -> dict[str, Any]:
    """One model step's tokens, as every runtime reports them (the `model_usage` event). `input` counts everything the
    model read in the step, `cached` the part of it the provider read from its cache (billed at a fraction). `extra`:
    cost_usd (what the provider itself says the step cost, when it does), limits (the plan's own usage windows)."""
    payload = {"provider": provider, "model": model, "input": max(0, int(input_tokens)),
               "cached": max(0, min(int(cached_tokens), int(input_tokens))), "output": max(0, int(output_tokens))}
    payload.update({k: v for k, v in extra.items() if v is not None})
    return payload


class AgentRuntime(Protocol):
    kind: RuntimeKind
    model: str
    name: str  # whose model this is, as the person reads it on the page: Gemini, ChatGPT or Claude
    steering: bool  # the person's notes reach the model while the run works (otherwise a note stops it and asks again)

    def label(self) -> str: ...

    async def readiness(self, user_home: Path, user_email: str) -> dict[str, Any]: ...

    async def run(self, request: AgentRequest, emit: Emit, tools: ToolBridge, cancelled: Callable[[], bool]) -> None: ...


class Lead(Protocol):
    """A runtime that can also write one piece of text without tools: the plan and the final answer of an Eco run."""
    kind: RuntimeKind
    model: str
    name: str

    def label(self) -> str: ...

    async def readiness(self, user_home: Path, user_email: str) -> dict[str, Any]: ...

    async def think(self, request: AgentRequest, instructions: str, text: str, emit: Emit, cancelled: Callable[[], bool],
                    *, part: str, effort: str | None = None, stream: bool = True) -> str:
        """One answer to `text` under `instructions`, with no tools. `part` names it within the run (plan, answer);
        with `stream` its words are sent as text_delta events while it writes. Emits model_usage; raises AgentFailure."""
        ...
