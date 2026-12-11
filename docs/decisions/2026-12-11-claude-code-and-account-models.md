# 2026-12-11 (later) — Claude answers through the person's own Claude Code; ChatGPT lists the account's own models

**Owner:** project owner. **Status:** decided (11 December 2026). Amends
[Sign in with ChatGPT and with Claude](2026-12-11-chatgpt-and-claude-sign-ins.md) of the same day.

**Context.** The first live trial of the new sign-ins: ChatGPT worked; "claude refused sign in". The owner: "we dont
have claude api usage. we are signing in with our accounts that are under an enterprise plan. I want to basically
simulate the usage our harnesses are using" (a seat with a monthly Claude allowance, used through Claude Code). And of
ChatGPT: "for some reason I get gpt 5.5 and 5.4? … shouldn't I have access to 6.2 sol, 6.1 terra, 6.1 luna etc?"

The Console sign-in Wizard offered needs a Claude Console (API) organisation, which the company does not have; and the
ChatGPT model list was a list written into Wizard, not the account's.

**What Anthropic allows** (Claude Code docs, "Legal and compliance", read 11 December 2026): "Anthropic does not permit
third-party developers to offer Claude.ai login into their own applications, or to route requests through Free, Pro,
Max, or Ultra plan credentials on behalf of their users. Moreover, developers may not collect, store, or intermediate
Claude.ai credentials or session tokens — sign-in to a Claude account must complete through Anthropic's own flow."
What it names as allowed: "an end user signing in to the unmodified Claude Code binary with their own Claude
subscription", and "The Claude Code binary must not be modified."

**Decision.**
- **Wizard does not sign in to a Claude plan and does not imitate Claude Code.** No "Sign in with Claude", no Claude
  Code client id, no plan token pasted into or stored by Wizard (`claude setup-token` is not accepted either).
- **A Claude plan answers through the person's own installed Claude Code** (`wizard_agent/claude_code.py`, provider
  `claude-code`, "Claude Code" in Your account), the way Wizard already drives Gemini CLI. The person installs Claude
  Code and signs in to it themselves (`claude auth login`, Anthropic's own flow). For each question Wizard starts the
  unmodified program headless and reads its event stream:
  `claude -p --output-format stream-json --verbose --include-partial-messages --system-prompt-file … --tools ""
  --mcp-config … --strict-mcp-config --allowedTools mcp__wizard --permission-mode dontAsk --setting-sources ""
  --disable-slash-commands --no-session-persistence --effort … [--model …]`.
  So: Wizard's instructions; **none of Claude Code's own tools** (no file, shell or web tools); only Wizard's
  read-only tools, through Wizard's MCP server, with the run's token passed in the environment and never written to
  disk; no user settings, hooks, CLAUDE.md or other MCP servers of the person's; nothing kept as a Claude Code
  session. A run stops with `runtime_unavailable` if the program offers any tool that is not Wizard's, or if Wizard's
  MCP server did not connect. Usage is the person's own Claude Code usage under their plan.
- **Only for the person at their own PC.** The sign-in belongs to whoever runs Wizard on that PC, so Claude Code is
  offered to the installation's owner only (desktop install, or the local user), never to someone else who reaches a
  shared Wizard. It is never chosen for a person automatically: they press **Answer with Claude Code**.
- **Failures are Claude Code's own words, said at once.** A signed-out program is `claude_code_signin_required` ("run
  `claude auth login`"); an organisation that does not allow it, an account on hold, a used-up allowance or an unknown
  model end the run with what the program said instead of its minutes of retries. No other provider answers instead.
- **Models**: "Your plan's default" (no `--model`, so the plan's own default and its limits apply), or `fable`, `opus`,
  `sonnet`, `haiku` (`WIZARD_CLAUDE_CODE_MODELS`), or an id the person types.
- **The Claude Console sign-in is removed** (`claude_oauth.py`, its endpoints, `WIZARD_CLAUDE_OAUTH_CLIENT_ID`): it was
  refused on its only live trial, duplicated the API key for the organisations that could use it, and borrowed the
  client id of Anthropic's `ant` CLI. **Claude API** (an Anthropic API key, billed to an API organisation) stays for
  companies that have API usage.
- **ChatGPT models are the account's own.** After sign-in, and when Your account opens (kept ten minutes), Wizard
  reads `GET chatgpt.com/backend-api/codex/models?client_version=…` under the person's sign-in, as Codex CLI does, and
  offers the models the service marks for its picker, in its order; the first is the default. The service lists by
  client version: Wizard sends `0.166.0` (`WIZARD_CODEX_CLIENT_VERSION` to change it), so a model that needs a newer
  Codex is not listed until that number is raised. `WIZARD_CHATGPT_MODELS` is now only the list used when the service
  gives none, and the page says when that is the case.
- **Any model id can be typed** (Model → "Other model…") for every provider but Gemini: a model newer than a list is
  not blocked by Wizard; the provider accepts or refuses it.

**Not settled by the documents.** Anthropic's page addresses products offered to others and the person's own use of
Claude Code; it does not name an in-house tool that starts the person's own Claude Code for them, and says: "For
questions about permitted authentication methods for your use case, please contact sales." The company should confirm
this use with its Anthropic account team. Nothing in the documents describes a separate allowance for headless use: it
draws on the same plan usage as the person's other Claude Code work.

**Evidence.** `tests/unit/test_claude_code.py` and `tests/integration/test_claude_code_route.py` with a stand-in
`claude` program (flags, environment, the MCP configuration, the event mapping, sign-in and plan-limit failures said
at once, foreign tools refused, owner only, switched off by `WIZARD_MODEL_PROVIDERS`), and one test with the **real
Claude Code 2.1.345** against a scripted Messages API on a loopback port with a dummy key (layer `claude-code`, marker
`claude_code`): the request it really sent carried only `mcp__wizard__*` tools and Wizard's instructions, the tool
calls ran through Wizard's MCP server and produced evidence. `tests/integration/test_model_providers.py` for the
account's model list, typed ids, and the removed sign-in. **Not verified live:** no run under a real Claude plan
sign-in, and the ChatGPT model-list endpoint was taken from the Codex source, not called against OpenAI.
