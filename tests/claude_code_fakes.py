"""Stand-ins for the Claude Code tests. No Anthropic service is called and no real sign-in is used.

- ScriptedMessages: a Messages API on a loopback port that answers with scripted turns, for the real `claude` program
  (pointed at it with ANTHROPIC_BASE_URL and a dummy key).
- STUB: a small program that behaves like `claude` as Wizard starts it (auth status, --version, a headless run that
  loads the MCP server from --mcp-config and prints Claude Code's stream-json), for machines without Claude Code."""
from __future__ import annotations

import json
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DUMMY_KEY = "sk-ant-dummy-not-a-real-key"


def sse(blocks: list[dict[str, Any]], stop_reason: str, input_tokens: int = 100) -> bytes:
    events: list[dict[str, Any]] = [{"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": input_tokens, "output_tokens": 1}}}]
    for index, block in enumerate(blocks):
        if block["type"] == "text":
            events += [{"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}},
                       {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": block["text"]}}]
        else:
            events += [{"type": "content_block_start", "index": index, "content_block": {
                "type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}},
                {"type": "content_block_delta", "index": index, "delta": {
                    "type": "input_json_delta", "partial_json": json.dumps(block["input"])}}]
        events.append({"type": "content_block_stop", "index": index})
    events += [{"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None}, "usage": {"output_tokens": 30}},
               {"type": "message_stop"}]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


class ScriptedMessages:
    """Answers each streamed /v1/messages request with the next scripted turn: a list of blocks, or (status, error type,
    message) for a refusal. Requests are kept (body and headers) for the test to read. `input_tokens`: what each turn
    says it read (a large number makes the program count a large cost)."""

    def __init__(self, turns: list[Any], input_tokens: int = 100):
        self.turns, self.requests, self.headers = list(turns), [], []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                try:
                    body = json.loads(raw)
                except ValueError:
                    body = {}
                if "/v1/messages" not in self.path or "count_tokens" in self.path or not body.get("stream"):
                    self.send_response(404)
                    self.end_headers()
                    return
                fake.requests.append(body)
                fake.headers.append({k.lower(): v for k, v in self.headers.items()})
                turn = fake.turns[min(len(fake.requests), len(fake.turns)) - 1]
                if isinstance(turn, tuple):
                    payload = json.dumps({"type": "error", "error": {"type": turn[1], "message": turn[2]}}).encode()
                    self.send_response(turn[0])
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                stop = "tool_use" if any(b["type"] == "tool_use" for b in turn) else "end_turn"
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                self.wfile.write(sse(turn, stop, input_tokens))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def env(self) -> dict[str, str]:
        """What points the real program here and nowhere else."""
        return {"ANTHROPIC_BASE_URL": self.url, "ANTHROPIC_API_KEY": DUMMY_KEY, "NO_PROXY": "127.0.0.1,localhost",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1"}

    def close(self) -> None:
        self.server.shutdown()


STUB = r'''
import json, os, subprocess, sys

plan = json.loads(open(os.environ["STUB_PLAN"], encoding="utf-8").read())
args = sys.argv[1:]

def out(event):
    print(json.dumps(event), flush=True)

if args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": plan.get("signed_in", True), "authMethod": "claude.ai", "email": plan.get("email"),
                      "orgName": plan.get("org"), "subscriptionType": plan.get("plan")}))
    sys.exit(0 if plan.get("signed_in", True) else 1)
if args == ["--version"]:
    print("9.9.9 (Claude Code stub)")
    sys.exit(0)

def value(flag):
    return args[args.index(flag) + 1] if flag in args else None

with open(os.environ["STUB_PLAN"] + ".seen", "w", encoding="utf-8") as seen:
    json.dump({"args": args, "stdin": sys.stdin.read(), "system": open(value("--system-prompt-file"), encoding="utf-8").read(),
               "env": sorted(k for k in os.environ if k.startswith(("ANTHROPIC", "CLAUDE", "WIZARD")))}, seen)
mode = plan.get("mode", "ok")
tools, server = [], None
servers = json.loads(open(value("--mcp-config"), encoding="utf-8").read())["mcpServers"]
if mode not in ("nomcp", "auth") and "wizard" in servers:  # none is configured for a step without tools
    config = servers["wizard"]
    env = dict(os.environ)
    for key, text in config.get("env", {}).items():
        env[key] = os.environ.get(text[2:-1], "") if text.startswith("${") else text
    server = subprocess.Popen([config["command"], *config["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)

    def rpc(method, params, n=[0]):
        n[0] += 1
        server.stdin.write((json.dumps({"jsonrpc": "2.0", "id": n[0], "method": method, "params": params}) + "\n").encode())
        server.stdin.flush()
        return json.loads(server.stdout.readline())["result"]

    rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "stub", "version": "0"}})
    tools = ["mcp__wizard__" + t["name"] for t in rpc("tools/list", {})["tools"]]
if mode == "foreign":
    tools.append("Bash")
out({"type": "system", "subtype": "init", "session_id": "sess-1", "model": plan.get("model", "claude-opus-5-5"), "tools": tools,
     "mcp_servers": [{"name": "wizard", "status": "failed" if mode == "nomcp" else "connected"}] if "wizard" in servers else []})
if plan.get("overage"):
    out({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "isUsingOverage": True}})
if mode in ("auth", "busy"):
    error = "authentication_failed" if mode == "auth" else "overloaded"
    out({"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 10, "retry_delay_ms": 10,
         "error_status": 401 if mode == "auth" else 529, "error": error})
    if mode == "auth":
        import time
        time.sleep(60)  # the real program keeps retrying for minutes: Wizard must not wait for it
if mode == "limit":
    out({"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,
         "result": "You've hit your session limit · resets 3pm"})
    sys.exit(1)
for index, call in enumerate(plan.get("calls", [])):
    use = {"type": "tool_use", "id": f"toolu_{index}", "name": "mcp__wizard__" + call["name"], "input": call["input"]}
    out({"type": "assistant", "message": {"content": [use]}})
    result = rpc("tools/call", {"name": call["name"], "arguments": call["input"]})
    out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": use["id"],
                                                  "content": result["content"], "is_error": result.get("isError", False)}]}})
answer = plan.get("answer", "Done.")
for step in plan.get("requests", []):  # each request to Anthropic, as --include-partial-messages streams its usage
    out({"type": "stream_event", "event": {"type": "message_start", "message": {"usage": {
        k: v for k, v in step.items() if k != "output_tokens"}}}})
    out({"type": "stream_event", "event": {"type": "message_delta", "delta": {}, "usage": {"output_tokens": step["output_tokens"]}}})
    out({"type": "stream_event", "event": {"type": "message_stop"}})
if plan.get("partials", True):
    for piece in (answer[: len(answer) // 2], answer[len(answer) // 2:]):
        out({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": piece}}})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": answer}]}})
out({"type": "result", "subtype": "success", "is_error": False, "result": answer, "num_turns": 1,
     "usage": {"input_tokens": 100, "cache_read_input_tokens": 50, "output_tokens": 20}, **plan.get("result", {})})
if server:
    server.stdin.close()
    server.wait(10)
'''


def write_stub(folder: Path, plan: dict[str, Any]) -> tuple[Path, dict[str, str], Path]:
    """The stand-in `claude` in a folder, its environment, and where it writes what it was started with."""
    folder.mkdir(parents=True, exist_ok=True)
    program, plan_file = folder / "claude_stub.py", folder / "plan.json"
    program.write_text(STUB, encoding="utf-8")
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    launcher = folder / "claude"
    launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{program}" "$@"\n', encoding="utf-8")
    launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    return launcher, {"STUB_PLAN": str(plan_file)}, Path(str(plan_file) + ".seen")
