# 2026-12-11 — Sign in with ChatGPT and with Claude; each person chooses their model

**Owner:** project owner. **Status:** decided (11 December 2026). **Amended the same day** by
[Claude answers through the person's own Claude Code](2026-12-11-claude-code-and-account-models.md): the Claude Console
sign-in below was removed after its first live trial, a Claude plan answers through the person's own Claude Code, and
the ChatGPT models are read from the account.

**Context.** Wizard answered with Gemini only, under each person's own company Google sign-in, and with one model for
everyone (the in-app model picker was removed on 20 October 2026). The owner: "Need to be able to sign in with chatgpt
and claude. Please do it." and, the same day, "allow people to select what model to use."

**Decision.**
- **Three sign-ins, one per person each.** Your account (the person icon) has a section per provider: Gemini (as
  before), ChatGPT and Claude. Each is the person's own account, kept encrypted on the PC that runs Wizard
  (`secrets/chatgpt_tokens.bin`, `secrets/claude_tokens.bin`, `secrets/anthropic_api_key.bin` in that person's own
  folder), and never another person's: a missing sign-in fails with "sign in" and nothing falls back to another
  provider or another person. The identity rule in AGENTS.md now says so for every provider.
- **Each person chooses the provider and the model** in Your account → Model: any provider they are signed in to, and
  one of its models (Gemini: the configured model and the other one; ChatGPT and Claude: the lists in
  `WIZARD_CHATGPT_MODELS` and `WIZARD_CLAUDE_MODELS`). The choice is stored per person (`model_choices`) and applies to
  the next question; a running answer keeps the model it started with. Signing in to a provider selects it. This
  replaces "one model for everyone" from 20 October.
- **Sign in with ChatGPT** is the sign-in OpenAI's Codex CLI uses (OAuth with PKCE against `auth.openai.com`, OpenAI's
  public Codex client id, answers from `chatgpt.com/backend-api/codex/responses` under the person's ChatGPT plan). On
  the person's own PC the browser comes back to Wizard on `localhost:1455` and the sign-in finishes by itself; on a
  shared server, or when that port is taken, the person pastes the address the browser ended on. Wizard names itself
  honestly (`originator: wizard`), not as Codex.
- **Sign in with Claude is the Claude Console sign-in, not a claude.ai plan.** Anthropic does not let other apps answer
  under a Pro or Max subscription, so Wizard does not imitate Claude Code's sign-in. It uses the Console OAuth that
  Anthropic's `ant` CLI uses (`platform.claude.com`, the CLI's public client id, the code shown on the Console page is
  pasted into Wizard), or an **Anthropic API key** the person pastes (checked with Anthropic before it is kept). Either
  way usage is billed to that Console organisation. The page says so. The API key is the route that needs nothing
  from Anthropic's side to keep working; both client ids can be replaced with the company's own
  (`WIZARD_OPENAI_OAUTH_CLIENT_ID`, `WIZARD_CLAUDE_OAUTH_CLIENT_ID`).
- **Same tools, same rules.** Both runtimes run Wizard's own loop over the same read-only tools, with the same rights
  checks inside the tools, steering, "answer now", the run limits and the evidence trail. Claude is called through
  Anthropic's official Python SDK (Messages API, streaming, adaptive thinking, prompt caching, refusal fallbacks on:
  when a safety classifier declines, Anthropic may answer with another of its models, and the run records which);
  ChatGPT through plain HTTPS, because no SDK speaks that sign-in. Both go through Wizard's outbound proxy and
  certificate settings; neither reads credentials from the environment.
- **A company can switch providers off.** With ChatGPT or Claude, a person's questions and what Wizard reads to answer
  them go to OpenAI or Anthropic under whichever account that person signed in with; `WIZARD_GOOGLE_DOMAINS` restricts
  only Google accounts. `WIZARD_MODEL_PROVIDERS` (Settings → Gemini model, developer mode) lists the providers people
  may use; `gemini` alone turns the other two off, and their sections and endpoints disappear.
- **Replay mode** (no model) offers none of this.

**Consequences.** One new runtime dependency, `anthropic` (with `httpx2`, `jiter` and three small pure-Python
packages), in the portable Windows runtime; it is imported only when Claude is used. `scripts/lock_portable.py` now
judges Windows-only requirements for the Windows target, so it can be run on Linux without dropping pywin32.

**Evidence.** `tests/unit/test_chatgpt.py`, `tests/unit/test_claude.py` and `tests/integration/test_model_providers.py`
(scripted OpenAI, Anthropic and Console servers: the sign-in links and PKCE, pasted codes, token exchange, refresh and
rotation, the tool loop, steering, answer-now, limits and waits, refusals and the fallback model, no credentials from
the environment, per-person isolation, no cross-provider or cross-person fallback, the model choice, the API key
check, providers switched off); `apps/web/src/components/ModelAccounts.test.tsx`. **Not verified against the live
services:** neither sign-in could be exercised against OpenAI or Anthropic from the build environment.
