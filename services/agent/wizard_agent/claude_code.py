"""Claude Code runtime: the person's own installed Claude Code, run headless for one question, with Wizard's tools.

The owner (11 Dec 2026): the company has no Claude API usage; people sign in to Claude Code with accounts on the
company's Enterprise plan, and Wizard should use Claude the way those harnesses do. Anthropic does not let another app
take the plan sign-in itself, or collect or keep its tokens: a person signs in to the unmodified Claude Code, through
Claude Code's own flow. So Wizard does exactly that and nothing more. It starts the `claude` program the person
installed and signed in to, as the person, and reads its event stream. Wizard never sees, stores or sends the sign-in:
Claude Code makes every request to Anthropic itself, as itself, and the usage is whatever the person's plan gives
Claude Code.

What Wizard controls is what that Claude Code may do in a run (checked against Claude Code 2.1.345):
- `--tools ""` removes every built-in tool (shell, files, web, subagents); `--strict-mcp-config` with `--mcp-config`
  loads Wizard's MCP server and no other; `--permission-mode dontAsk` with `--allowedTools mcp__wizard` runs Wizard's
  read-only tools and refuses anything else without asking.
- `--system-prompt-file` puts Wizard's analyst instructions in place of the coding instructions; `--setting-sources ""`
  and `--disable-slash-commands` leave out the person's and any project's settings, hooks, skills and commands (an
  organisation's managed settings still apply, as they must); the run starts in an empty folder of its own and keeps no
  session (`--no-session-persistence`).
- The question goes in over stdin, the run token over the environment, never argv.
- Credentials in Wizard's own environment (ANTHROPIC_API_KEY and the like) are not passed on: the person's Claude Code
  sign-in answers, not whatever the service happened to be started with.

Only for a person at their own PC: on a shared server the `claude` there would be one sign-in for everyone."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .gemini_cli import kill_tree
from .prompting import system_prompt
from .runtime import AgentFailure, AgentRequest, Emit, RuntimeKind, ToolBridge, model_usage, redact
from .stream_json import parse_line

log = logging.getLogger("wizard.claude_code")

SIGNIN_CODE = "claude_code_signin_required"
DEFAULT = "default"  # no --model: Claude Code answers with the model the person's plan and settings give it
# Claude Code's own names for the newest model of each family, so the list does not go stale; a full model id works too.
MODELS = (DEFAULT, "fable", "opus", "sonnet", "haiku")
SERVER = "wizard"  # the MCP server's name: Claude sees Wizard's tools as mcp__wizard__<name>
EFFORT = {"none": "low", "low": "low", "high": "high"}
STATUS_TTL_S = 60.0
# The person's own environment, as far as Claude Code needs it to find its installation, its sign-in and the network.
# Anything else (above all ANTHROPIC_* and CLAUDE_CODE_OAUTH_TOKEN from Wizard's own environment) stays behind.
PASSTHROUGH_ENV = ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "LANG", "LC_ALL", "TZ", "HTTPS_PROXY", "HTTP_PROXY",
                   "NO_PROXY", "https_proxy", "http_proxy", "no_proxy", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
                   "PROGRAMFILES", "PROGRAMDATA", "SYSTEMDRIVE", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
                   "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "USERNAME",
                   "USER", "LOGNAME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
                   "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_GIT_BASH_PATH", "CLAUDE_CODE_CERT_STORE")
IDENTITY_NOTE = ("\n\nWhere these instructions or a tool's description say \"Gemini\", they mean you: the model answering "
                 "in Wizard. Your tools are Wizard's, served to you as mcp__wizard__<name>: where these instructions name "
                 "a tool (for example wizard_list_sources), call it under that name with the mcp__wizard__ prefix. You "
                 "have no shell, no files and no web access here, and you are not writing code: you are the analyst.")
# What Claude Code says is wrong when a request to Anthropic is refused (system/api_retry "error"), and what Wizard does.
# Claude Code keeps retrying each for minutes; the ones no retry can mend end the run at once.
FATAL = {
    "authentication_failed": (SIGNIN_CODE, "Claude Code's sign-in on this PC is missing or has expired. Open a terminal, "
                                           "run `claude auth login`, and ask again."),
    "oauth_org_not_allowed": ("model_permission_denied", "Your organisation does not allow this Claude sign-in here."),
    "account_on_hold": ("model_permission_denied", "Anthropic has put this Claude account on hold."),
    "billing_error": ("model_quota", "Anthropic refused the request for billing reasons: your Claude plan has no usage "
                                     "left for this, or it is not paid up."),
    "invalid_request": ("model_rejected_request", "Anthropic rejected the request Claude Code sent."),
    "model_not_found": ("model_not_found", "Your Claude plan does not offer this model. Choose another in Your account."),
}
WAITING = {"rate_limit": "rate limit", "overloaded": "Anthropic is busy", "server_error": "Anthropic had an error"}


@dataclass
class ClaudeCodeConfig:
    model: str = DEFAULT
    cli: str | None = None          # WIZARD_CLAUDE_CODE: the claude program; None looks where its installers put it
    python: str = sys.executable
    shim_command: list[str] = field(default_factory=lambda: ["-m", "wizard_connectors.mcp_shim"])
    thinking: str = "high"
    timeout_s: int = 1800
    proxy: str | None = None        # a proxy URL for Claude Code, when Wizard was given one; None leaves the person's own
    diagnostics: bool = True
    # Tests only: extra environment for the program (a scripted model's address), added after the passthrough.
    extra_env: dict[str, str] = field(default_factory=dict)


def find_cli(explicit: str | None = None) -> str | None:
    """The person's `claude`: the configured path, the one on PATH, or where the native and npm installers put it."""
    candidates: list[str | None] = [explicit] if explicit else []
    candidates.append(shutil.which("claude"))
    home = Path(os.environ.get("USERPROFILE") or os.environ.get("HOME") or "~").expanduser()
    names = ("claude.exe", "claude.cmd") if sys.platform == "win32" else ("claude",)
    for folder in (home / ".local" / "bin", home / ".claude" / "local", home / "AppData" / "Roaming" / "npm"):
        candidates += [str(folder / name) for name in names]
    return next((c for c in candidates if c and Path(c).is_file()), None)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _tokens(usage: dict[str, Any]) -> tuple[int, int, int]:
    """Anthropic's usage as (everything read, the part read from the cache, written)."""
    cached = int(usage.get("cache_read_input_tokens") or 0)
    return (int(usage.get("input_tokens") or 0) + cached + int(usage.get("cache_creation_input_tokens") or 0), cached,
            int(usage.get("output_tokens") or 0))


def said(event: dict[str, Any]) -> str:
    """The words of a failed result: Claude Code puts them in `result` or `errors`."""
    errors = event.get("errors")
    parts = [str(event.get("result") or "")] + ([str(e) for e in errors] if isinstance(errors, list) else [])
    return " ".join(p for p in parts if p).strip()


def classify(text: str, status: int | None) -> tuple[str, str]:
    """A failed run's stable code and a sentence for the person, from what Claude Code said."""
    low = text.lower()
    if status == 401 or any(w in low for w in ("not logged in", "please run /login", "invalid api key", "oauth token",
                                               "authentication_error", "auth login")):
        return FATAL["authentication_failed"]
    if any(w in low for w in ("hit your", "usage limit", "limit reached", "out of extra usage", "credit balance")):
        return "model_quota", ("Your Claude plan's usage for now is used up" + (f": {text[:300]}" if text else ".")
                               + " Ask again once it resets, or choose another model in Your account.")
    if status == 403 or "permission" in low:
        return "model_permission_denied", f"Anthropic refused this for your account: {text[:300] or 'no reason given'}"
    if status == 404 or ("model" in low and any(w in low for w in ("not found", "does not exist", "not available"))):
        return FATAL["model_not_found"]
    if status in (429, 529) or (status or 0) >= 500 or "overloaded" in low:
        return "model_capacity", "Anthropic is busy or limiting requests right now. Try again in a few minutes."
    return "model_error", f"Claude Code stopped with an error{': ' + text[:400] if text else '.'}"


class ClaudeCodeRuntime:
    kind: RuntimeKind = "claude-code"
    name = "Claude"
    steering = False  # the question goes in once over stdin: a note stops the run and asks again

    def __init__(self, config: ClaudeCodeConfig):
        self.config = config
        self.model = config.model
        self.effort = EFFORT.get(config.thinking, "high")
        self._status: tuple[float, dict[str, Any]] | None = None
        self._version: str | None = None

    # Status ------------------------------------------------------------------------------------------------------------
    def cli(self) -> str | None:
        return find_cli(self.config.cli)

    def label(self) -> str:
        return f"Claude Code · {'your plan’s model' if self.model == DEFAULT else self.model}"

    def _env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k in PASSTHROUGH_ENV}
        env.update({"NO_COLOR": "1", "FORCE_COLOR": "0", "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1"})
        if self.config.proxy and self.config.proxy != "direct":
            for name in ("https_proxy", "http_proxy"):
                env.pop(name, None)
            env["HTTPS_PROXY"] = env["HTTP_PROXY"] = self.config.proxy
            env["NO_PROXY"] = ",".join(filter(None, [env.get("NO_PROXY") or env.pop("no_proxy", ""), "127.0.0.1,localhost"]))
        env.update(self.config.extra_env)
        return env

    def _ask_cli(self, *args: str, timeout: int = 30) -> subprocess.CompletedProcess[str] | None:
        cli = self.cli()
        if not cli:
            return None
        flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
        try:
            return subprocess.run([cli, *args], capture_output=True, text=True, timeout=timeout, env=self._env(),
                                  stdin=subprocess.DEVNULL, creationflags=flags, encoding="utf-8", errors="replace")
        except (OSError, subprocess.TimeoutExpired) as error:
            log.warning("claude %s: %s", args[0] if args else "", type(error).__name__)
            return None

    def version(self) -> str | None:
        if self._version is None:
            out = self._ask_cli("--version")
            self._version = out.stdout.strip().splitlines()[0][:60] if out and out.returncode == 0 and out.stdout.strip() else ""
        return self._version or None

    def status(self, fresh: bool = False) -> dict[str, Any]:
        """Whether Claude Code is installed and signed in on this PC, from `claude auth status` (its own answer; Wizard
        reads no credential). Kept for a minute: the page asks often and the program takes a moment to start."""
        if not fresh and self._status and time.monotonic() - self._status[0] < STATUS_TTL_S:
            return self._status[1]
        cli = self.cli()
        status: dict[str, Any] = {"installed": bool(cli), "signed_in": False, "account": None, "detail": None, "method": None}
        if cli:
            out = self._ask_cli("auth", "status", "--json", timeout=15)
            try:
                told = json.loads(out.stdout) if out and out.stdout.strip().startswith("{") else {}
            except ValueError:
                told = {}
            status["signed_in"] = bool(told.get("loggedIn"))
            status["method"] = told.get("authMethod") if isinstance(told.get("authMethod"), str) else None
            status["account"] = next((str(told[k]) for k in ("email", "emailAddress") if told.get(k)), None)
            plan = next((str(told[k]) for k in ("subscriptionType", "plan") if told.get(k)), None)
            organisation = next((str(told[k]) for k in ("orgName", "organizationName") if told.get(k)), None)
            status["detail"] = " · ".join(p for p in (organisation, plan) if p) or None
        self._status = (time.monotonic(), status)
        return status

    def known(self) -> dict[str, Any]:
        """The last answer, however old: for a page that is being drawn and must not wait for a program to start."""
        return self._status[1] if self._status else self.status()

    async def readiness(self, user_home: Path, user_email: str) -> dict[str, Any]:
        status = await asyncio.to_thread(self.status)
        if not status["installed"]:
            return {"ready": False, "code": "runtime_unavailable",
                    "reason": "Claude Code is not installed on this PC. Install it, sign in, then choose it again."}
        if not status["signed_in"]:
            return {"ready": False, "code": SIGNIN_CODE,
                    "reason": "Sign in to Claude Code on this PC first: open a terminal and run `claude auth login`."}
        return {"ready": True, "reason": None}

    # Run ---------------------------------------------------------------------------------------------------------------
    def command(self, cli: str, workdir: Path, *, bare: bool = False, effort: str | None = None,
                budget_usd: float | None = None) -> list[str]:
        """`bare`: a step with no tools at all (an Eco run's plan or answer): no MCP server is loaded either."""
        cmd = [cli, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
               "--system-prompt-file", str(workdir / "wizard-system.md"),
               "--tools", "", "--mcp-config", str(workdir / "wizard-mcp.json"), "--strict-mcp-config"]
        if not bare:
            cmd += ["--allowedTools", f"mcp__{SERVER}"]
        cmd += ["--permission-mode", "dontAsk", "--setting-sources", "",
                "--disable-slash-commands", "--no-session-persistence", "--effort", effort or self.effort]
        if budget_usd:  # the person's own monthly budget: Claude Code stops the run itself when what is left is spent
            cmd += ["--max-budget-usd", f"{max(0.01, budget_usd):.2f}"]
        if self.model != DEFAULT:
            cmd += ["--model", self.model]
        return cmd

    def prepare(self, workdir: Path, instructions: str | None = None, bare: bool = False) -> None:
        workdir.mkdir(parents=True, exist_ok=True)
        (workdir / "wizard-system.md").write_text(instructions or system_prompt() + IDENTITY_NOTE, encoding="utf-8")
        # The run token is not written here: Claude Code fills ${...} from its own environment when it starts the server.
        server = {"command": self.config.python, "args": [*self.config.shim_command, "--scope", "all"],
                  "env": {"WIZARD_RUN_TOKEN": "${WIZARD_RUN_TOKEN}", "WIZARD_INTERNAL_URL": "${WIZARD_INTERNAL_URL}"}}
        servers = {} if bare else {SERVER: server}
        (workdir / "wizard-mcp.json").write_text(json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")

    async def run(self, request: AgentRequest, emit: Emit, tools: ToolBridge, cancelled: Any) -> None:
        await self._exec(request, emit, cancelled, prompt=request.prompt)

    async def think(self, request: AgentRequest, instructions: str, text: str, emit: Emit, cancelled: Any, *,
                    part: str, effort: str | None = None, stream: bool = True) -> str:
        """One answer without tools from the person's own Claude Code: the plan or the final answer of an Eco run. The
        program starts with no tool and no MCP server at all."""
        words: list[str] = []

        async def collect(kind: str, payload: dict[str, Any]) -> None:
            if kind == "text_delta":
                words.append(str(payload.get("text") or ""))
                if not stream:
                    return
            if kind not in ("agent_session", "agent_stats"):  # the run's own session and totals are the gathering model's
                await emit(kind, payload)

        await self._exec(request, collect, cancelled, prompt=text, instructions=instructions, bare=True, effort=effort)
        written = "".join(words).strip()
        if not written:
            raise AgentFailure("empty_answer", f"Claude sent back nothing for the {part}.", {"Model": self.model})
        return written

    async def _exec(self, request: AgentRequest, emit: Emit, cancelled: Any, *, prompt: str,
                    instructions: str | None = None, bare: bool = False, effort: str | None = None) -> None:
        cli = self.cli()
        if not cli:
            raise AgentFailure("runtime_unavailable", "Claude Code is not installed on this PC.")
        workdir = request.user_home / "runs" / request.run_id
        await asyncio.to_thread(self.prepare, workdir, instructions, bare)
        env = self._env()
        if not bare:
            env["WIZARD_RUN_TOKEN"] = request.run_token
            env["WIZARD_INTERNAL_URL"] = request.internal_url
        flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
        command = self.command(cli, workdir, bare=bare, effort=effort, budget_usd=request.budget_usd)
        try:
            proc = subprocess.Popen(command, cwd=workdir, env=env, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags,
                                    start_new_session=sys.platform != "win32")
        except OSError as error:
            raise AgentFailure("runtime_unavailable", f"Claude Code could not start: {error.strerror}.") from None

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, str | None]] = asyncio.Queue()
        stderr_tail: deque[str] = deque(maxlen=200)
        stdout_other: deque[str] = deque(maxlen=60)
        started = time.monotonic()

        def pump(stream: Any, tag: str) -> None:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", errors="replace")
                if tag == "err":
                    stderr_tail.append(line.rstrip())
                else:
                    loop.call_soon_threadsafe(queue.put_nowait, ("out", line))
            loop.call_soon_threadsafe(queue.put_nowait, (f"eof-{tag}", None))

        for stream, tag in ((proc.stdout, "out"), (proc.stderr, "err")):
            threading.Thread(target=pump, args=(stream, tag), daemon=True).start()
        try:
            assert proc.stdin is not None
            proc.stdin.write((prompt + "\n").encode("utf-8"))
            proc.stdin.close()
        except OSError:
            pass

        seen = _Seen(bare=bare)
        deadline = time.monotonic() + self.config.timeout_s
        open_streams = 2
        try:
            while open_streams:
                if cancelled():
                    raise AgentFailure("cancelled", "The run was cancelled.")
                if time.monotonic() > deadline:
                    raise AgentFailure("timeout", f"Claude did not finish within {self.config.timeout_s} seconds.")
                try:
                    tag, line = await asyncio.wait_for(queue.get(), timeout=0.5)
                except TimeoutError:
                    continue
                if tag.startswith("eof"):
                    open_streams -= 1
                    continue
                event = parse_line(line or "")
                if event is None:
                    if (line or "").strip():
                        stdout_other.append((line or "").rstrip())
                    continue
                await self._event(event, seen, emit)
            await asyncio.to_thread(proc.wait, 30)
        except AgentFailure as failure:
            if proc.poll() is None:
                kill_tree(proc.pid)
            if failure.code not in ("cancelled", "usage_guard"):
                await emit("diagnostic", self._diagnostic(request, cli, proc.returncode, started, failure.code, seen,
                                                          stderr_tail, stdout_other))
            raise
        finally:
            if proc.poll() is None:
                kill_tree(proc.pid)
            await asyncio.to_thread(self._tidy, workdir)
        result = seen.result
        usage = _dict((result or {}).get("usage"))
        if result:  # what the stream's own messages did not show (a Claude Code without partial messages), and the cost
            cost = result.get("total_cost_usd")
            total = _tokens(usage)
            await emit("model_usage", model_usage(
                "claude-code", seen.model or self.model, total[0] - seen.spent[0], max(0, total[1] - seen.spent[1]),
                total[2] - seen.spent[2], cost_usd=round(float(cost), 6) if isinstance(cost, int | float) else None))
        ok = bool(result and result.get("subtype") == "success" and not result.get("is_error"))
        # Claude Code's own stop at --max-budget-usd (seen from 2.1: subtype error_max_budget_usd, budget_exhausted).
        spent_out = bool(result and ("budget" in str(result.get("subtype") or "")
                                     or result.get("terminal_reason") == "budget_exhausted"))
        if spent_out and result and result.get("stop_reason") == "end_turn":
            # The budget ran out on the request that wrote the answer: the answer is whole, and the person is told.
            ok = True
            await emit("warning", {"message": "This answer used up what was left of the monthly Claude budget you set "
                                              f"(about ${request.budget_usd or 0:.2f})."})
        code, message = "ok", ""
        if not ok:
            status = result.get("api_error_status") if result else None
            words = said(result) if result else " ".join(list(stdout_other)[-5:] + list(stderr_tail)[-20:])
            code, message = classify(redact(words, request.run_token), status if isinstance(status, int) else None)
            if spent_out:
                code, message = "usage_guard", ("This answer reached what is left of the monthly Claude budget you set "
                                                f"(about ${request.budget_usd or 0:.2f}) before it was written. Raise it "
                                                "in the model menu beside the question box, or choose another model.")
        if self.config.diagnostics or not ok:
            await emit("diagnostic", self._diagnostic(request, cli, proc.returncode, started, code, seen, stderr_tail,
                                                      stdout_other))
        if not ok:
            raise AgentFailure(code, message)
        await emit("agent_stats", {"stats": {"tool_calls": seen.calls, "input_tokens": _tokens(usage)[0],
                                             "output_tokens": int(usage.get("output_tokens") or 0)},
                                   "exit_code": proc.returncode})

    async def _spent(self, usage: dict[str, Any], seen: _Seen, emit: Emit) -> None:
        """One request Claude Code made to Anthropic, as its stream reported it."""
        step = _tokens(usage)
        seen.spent = [seen.spent[i] + step[i] for i in range(3)]
        await emit("model_usage", model_usage("claude-code", seen.model or self.model, *step))

    async def _event(self, event: dict[str, Any], seen: _Seen, emit: Emit) -> None:
        """One line of Claude Code's stream. Wizard's own record of each tool call (made when the MCP server calls back)
        stays the authority for what a tool did; these events show the person what Claude is doing."""
        kind, subtype = event["type"], event.get("subtype")
        if kind == "system" and subtype == "init":
            servers = _list(event.get("mcp_servers"))
            ours = next((s for s in servers if isinstance(s, dict) and s.get("name") == SERVER), None)
            if not seen.bare and (not ours or ours.get("status") != "connected"):
                raise AgentFailure("runtime_unavailable", "Claude Code could not start Wizard's tools "
                                   f"({(ours or {}).get('status') or 'the server did not load'}). Ask again; if it "
                                   "keeps happening, your organisation's Claude Code settings may not allow them.")
            foreign = [t for t in _list(event.get("tools")) if isinstance(t, str) and not t.startswith(f"mcp__{SERVER}__")]
            if foreign:
                # A Claude Code that still offers its own tools (a newer version, managed settings): refuse rather than
                # let a model with a shell or the web answer a question about company data.
                raise AgentFailure("runtime_unavailable", "This Claude Code still offers tools of its own "
                                   f"({', '.join(foreign[:4])}); Wizard runs it only with Wizard's read-only tools.")
            seen.model = str(event.get("model") or "") or None
            await emit("agent_session", {"session_id": event.get("session_id"), "model": seen.model or self.model})
        elif kind == "system" and subtype == "api_retry":
            error = str(event.get("error") or "unknown")
            status = event.get("error_status")
            if error in FATAL:
                raise AgentFailure(*FATAL[error])
            if error not in WAITING and isinstance(status, int) and 400 <= status < 500 and status != 429:
                raise AgentFailure(*classify(error, status))
            await emit("model_wait", {"seconds": round(float(event.get("retry_delay_ms") or 0) / 1000, 1),
                                      "reason": WAITING.get(error, error), "models": [seen.model or self.model],
                                      "round": int(event.get("attempt") or 1)})
        elif kind == "rate_limit_event":
            info = _dict(event.get("rate_limit_info"))
            if info.get("isUsingOverage") and not seen.overage:
                seen.overage = True
                await emit("warning", {"message": "Your Claude plan's included usage is used up: Claude Code says this "
                                                  "answer is running on extra usage, which is billed."})
            elif info.get("status") == "allowed_warning" and not seen.warned:
                seen.warned = True
                await emit("warning", {"message": "Your Claude plan's usage limit is close."})
        elif kind == "stream_event":
            inner = _dict(event.get("event"))
            delta = _dict(inner.get("delta"))
            if inner.get("type") == "content_block_delta" and delta.get("type") == "text_delta" and delta.get("text"):
                seen.streamed = True
                await emit("text_delta", {"text": delta["text"], "delta": True})
            # Each request's tokens: what it read when it starts, what it wrote when it ends.
            elif inner.get("type") == "message_start":
                seen.request = dict(_dict(_dict(inner.get("message")).get("usage")))
            elif inner.get("type") == "message_delta" and seen.request is not None:
                seen.request.update({k: v for k, v in _dict(inner.get("usage")).items() if isinstance(v, int)})
            elif inner.get("type") == "message_stop" and seen.request is not None:
                usage, seen.request = seen.request, None
                await self._spent(usage, seen, emit)
        elif kind == "assistant":
            message = _dict(event.get("message"))
            if event.get("error") in FATAL:
                raise AgentFailure(*FATAL[str(event["error"])])
            for block in _list(message.get("content")):
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text") and not seen.streamed:
                    await emit("text_delta", {"text": block["text"], "delta": True})  # a Claude Code without partials
                elif block.get("type") == "tool_use":
                    seen.calls += 1
                    name = str(block.get("name") or "")
                    await emit("model_tool_trace", {"phase": "use", "tool_id": block.get("id"),
                                                    "name": name.removeprefix(f"mcp__{SERVER}__"),
                                                    "parameters": block.get("input") or {}})
        elif kind == "user":
            message = _dict(event.get("message"))
            for block in _list(message.get("content")):
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    await emit("model_tool_trace", {"phase": "result", "tool_id": block.get("tool_use_id"),
                                                    "status": "error" if block.get("is_error") else "success", "error": None})
        elif kind == "result":
            seen.result = event

    @staticmethod
    def _tidy(workdir: Path) -> None:
        for name in ("wizard-mcp.json", "wizard-system.md"):
            try:
                (workdir / name).unlink()
            except OSError:
                pass

    def _diagnostic(self, request: AgentRequest, cli: str, exit_code: int | None, started: float, outcome: str,
                    seen: _Seen, stderr: deque[str], stdout_other: deque[str]) -> dict[str, Any]:
        result = seen.result or {}
        payload = {
            "source": "claude-code", "outcome": outcome, "exit_code": exit_code,
            "elapsed_s": round(time.monotonic() - started, 1),
            "setup": {"cli": f"{self.version() or 'Claude Code (version unknown)'} at {cli}", "model": seen.model or self.model,
                      "effort": self.effort, "proxy": self.config.proxy or "the person's own"},
            "result": {k: result.get(k) for k in ("subtype", "is_error", "api_error_status", "terminal_reason", "num_turns",
                                                 "permission_denials", "errors") if k in result},
            "stdout_other": list(stdout_other), "stderr": list(stderr),
        }
        return json.loads(redact(json.dumps(payload, default=str), request.run_token))


@dataclass
class _Seen:
    """What one run's stream has shown so far."""
    result: dict[str, Any] | None = None
    model: str | None = None
    calls: int = 0
    streamed: bool = False
    warned: bool = False
    overage: bool = False
    bare: bool = False  # a step with no tools: Wizard's MCP server is not loaded
    request: dict[str, Any] | None = None  # the usage of the request being streamed
    spent: list[int] = field(default_factory=lambda: [0, 0, 0])  # input, cached, output tokens reported so far
