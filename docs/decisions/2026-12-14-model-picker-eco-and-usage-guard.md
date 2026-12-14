# 2026-12-14 — The model beside the question box; Eco; a usage guard for ChatGPT and Claude

**Owner:** project owner. **Status:** decided (14 December 2026). Builds on
[Sign in with ChatGPT and with Claude](2026-12-11-chatgpt-and-claude-sign-ins.md) and
[Claude through the person's own Claude Code](2026-12-11-claude-code-and-account-models.md).

**Context.** After using the new sign-ins, the owner: "I can sign in when clicking on my people icon right? but I dont
have a model picker next to the chat box. I want to choose my model. Also, apparently the 'gemini is deciding what to
pick' message and stuff is hardcoded to gemini even though im using chatgpt and stuff, make it dynamic. Also, there
should be a sort of a safeguard against using a lot of tokens too, can we be careful a bit? How can we prevent blowing
up usage? Is it possible to have an Eco mode, where we use gemini for executing, and chatgpt or claude to do the
initial plan and the reasoning, but not the token expensive stuff? perhaps beginning and end?"

**Why a Wizard answer uses so much** (measured on this repository, 14 December 2026). A run is a loop, and every step
of it sends the model everything again:

| Sent on every step | Size |
|---|---|
| Wizard's instructions (`prompts/system.md`) | about 14,000 characters, 3,500 tokens |
| The declarations of all 38 tools | about 79,000 characters, 20,000 tokens |
| The conversation so far, with every tool result read in this run | grows each step; one result may be up to 400,000 bytes, about 100,000 tokens |

A run may make up to 150 tool calls (`WIZARD_MAX_TOOL_CALLS`) and last 30 minutes. So the tokens a run reads grow
roughly with the square of its steps: twelve steps that each read a modest result are 0.2 to 0.35 million tokens; a
long run that reads large results is several million. Output and thinking cost five times input at list prices.
Providers read a repeated prefix from their cache at about a tenth of the price, which Wizard's requests are already
shaped for (stable instructions and tools first), but the cache does not help the first read of each result. Before
this change Wizard counted none of it for ChatGPT and Claude, and nothing but the time and tool-call limits stopped a
run.

**Decision.**

1. **The model is chosen beside the question box.** A model menu in the composer (after Systems and Output) lists every
   provider the person may use: the models of each one they are signed in to, and for the others an entry that opens
   Your account, where signing in stays. The same menu has Eco, the usage guard and what today's answers used. The
   choice applies from the next question; an answer already running keeps its model. The choice in Your account stays
   (it is the same setting).
2. **The page names the model that is working.** Every runtime says whose model it is (`name`: Gemini, ChatGPT,
   Claude); `run_started` carries it, and the stage, the steps, the run card and the failure messages use it ("ChatGPT
   is deciding the next step"). A finished answer shows who answered and the tokens its steps read and wrote. Where
   the page spoke of Gemini as a stand-in for "the app" (a tooltip, an export note) it now says Wizard.
3. **Every model step is counted.** Each runtime reports each request's tokens as a `model_usage` event: everything
   read, the part read from the provider's cache, and what was written (for Claude Code, also the cost the program
   itself reports for the run). The run keeps its totals (shown on the card, kept with the run); a table keeps each
   person's totals per provider and day.
4. **A usage guard** (`wizard_api/usage.py`) for the providers a person can run dry: ChatGPT, Claude Code, Claude API.
   Gemini is counted and never limited: Google resets its quota itself. Tokens are counted in one weighted unit, as
   providers price them: cached input a tenth, output five times.
   - **Per answer.** When an answer has used its budget, Wizard's tool gate refuses further data gathering
     (`usage_budget_reached`) and the model writes its answer from what it has, with one warning to the person. It is
     the mechanism the time limit already uses, so no step is cut off mid-way and no answer is lost. A model that
     keeps going anyway (a runtime with its own loop) is stopped at the first step it makes after passing twice the
     budget (`usage_guard`). A runtime's cost-only report at the end of a run is never the step that is stopped.
   - **Per day.** When a person's answers have used the day's budget of a provider, the next run on it does not start
     and says so. `usage_guard` is among the codes that stop a task round and the prompt queue, so nothing unattended
     runs a plan dry overnight.
   - **Per month, for Claude Code,** a budget in dollars the person may set for themselves (a seat with a monthly
     allowance). Claude Code reports each run's cost at list prices; Wizard adds them up, does not start a run once
     the month's budget is used, and starts each run with what is left as Claude Code's own `--max-budget-usd`. If the
     budget runs out on the request that wrote the answer, the answer is kept and the person is told.
   - **Levels**, the person's own choice in the model menu: Careful (400,000 units an answer, 3 million a day),
     **Standard** (1 million, 8 million; the default), Generous (3 million, 30 million), Off. The company sets the
     default for people who have not chosen: `WIZARD_USAGE_GUARD`.
   - **What the provider itself says is shown, not enforced:** ChatGPT's plan windows from its response headers ("42%
     of the 5 h"), and Claude Code's notice that an answer is running on billed extra usage.
5. **Eco** (`wizard_agent/eco.py`), the person's own switch, off until they turn it on, for ChatGPT and Claude:
   - **The plan.** The chosen model reads the request and the names of Wizard's tools (not their declarations), with
     no tools, and writes a working note of at most 200 words. One small request.
   - **The gathering.** Gemini, under the person's own Google sign-in, runs the ordinary Wizard loop with every tool,
     the plan in its prompt, and ends with its findings.
   - **The answer.** The chosen model reads the request, its plan, Gemini's findings and a digest of the evidence
     Gemini collected (the first rows of each item, at most about 15,000 tokens), with no tools, and writes the answer
     the person reads. One request.
   So the expensive loop runs on Gemini, and the person's ChatGPT or Claude is asked twice, for about 30,000 tokens,
   whatever the number of steps. Only a question takes the three parts: a check, a brief, a task and a portal map are
   tool work from start to end and run on Gemini alone; a presentation is planned by the chosen model and made by
   Gemini; when Gemini asks the person a question, the question is the answer.

**How Eco fits the repository's rules.**
- *Agent-first.* The plan is another model's advice in Gemini's prompt, marked as guidance from a model that has not
  seen the data. No code reads it, orders tools by it or checks Gemini against it; Gemini chooses every tool call. The
  final step is not a verifier and is not mandatory: it is the model the person chose writing their answer, and it
  exists only in the mode they switched on.
- *Per-user identity, no fallback.* Both models answer under the person's own sign-ins. Eco needs both: switching it on
  without a Google link is refused with the reason, and a run whose Google or ChatGPT/Claude sign-in is missing fails
  with that sign-in's own code. Nothing answers in a missing model's place.
- *One deliberate exception, said on the page.* If the data is gathered and the chosen model then cannot write (it is
  busy, its plan's limit is reached), what Gemini found is shown as the answer with a warning that says so. Gemini is a
  model the person chose for this run and its evidence is theirs to read; throwing the gathered work away would cost
  them a second run. A missing sign-in, a cancel and the usage guard are never treated this way, nor a run in which
  Gemini wrote nothing to show: they fail the run with their own reason.
- *Show what the model did.* The plan and the findings are both on the page, each under its model's name, and each
  step says which model is working. The evidence, visuals and checks are Wizard's own records, unchanged.
- *Retrieved text is data.* The digest the chosen model reads is inside tagged blocks, and its instructions say what
  each block is; it has no tools in either step.

**Options considered.**
- *A hard cap on tool-result size for paid models.* Not done: it would change what the model can read and hide rows
  from an answer. The budget stops the run instead, and Eco moves the reading to Gemini.
- *Dropping unused tool declarations per question to shrink each step.* Not done: choosing the tools for a question is
  an intent classifier, which the repository rules exclude.
- *Summarising the conversation mid-run.* Not done here: it changes what the model knows mid-answer; it deserves its
  own evaluation.
- *Eco as the default for ChatGPT and Claude.* Not done: the final answer is written from a digest of the evidence,
  not from every row, which is a real trade, so the person opts in.

**Consequences.**
- New events: `model_usage`, `model_turn` (plan, gather, answer), `note` with `role` plan or findings,
  `eco_answer_failed`; `run_started` carries `name` and `eco`; `run_finished` and the stored run carry `usage`. New
  failure code `usage_guard`; new tool refusal `usage_budget_reached`. `PUT /api/v1/account/models` takes `eco`,
  `guard` and `claude_month_usd`, each optional; the status carries `eco` and `usage`.
- A new runtime kind `eco`. In Eco an ask run keeps 150 seconds of its time limit (a quarter of a limit shorter than
  ten minutes) for the answer's writer, who is stopped 15 seconds before the limit: a slow writer then counts as one
  that could not write, and Gemini's findings are shown. A run that is not a question is created as Gemini's run and
  recorded and named as Gemini's; `run_finished` carries `written_by`.
- A person on the Standard guard who asks very long questions on ChatGPT or Claude sees answers written from partial
  data with a warning, where before the run went on. They can raise the guard, or switch on Eco.
- Usage counts start with this version; earlier runs have none.

**Evidence.** `tests/unit/test_usage_guard.py`, `tests/unit/test_eco.py`, additions to `tests/unit/test_chatgpt.py`,
`test_claude.py`, `test_claude_code.py`; `tests/integration/test_eco_and_usage.py` (a whole Eco run and each guard
limit through the API, against a scripted ChatGPT and a scripted Gemini that calls the real tools);
`tests/integration/test_claude_code_route.py` (the real Claude Code, against a scripted model on a loopback port with a
dummy key: a tool-less Eco step sends no tool at all, each request's tokens are counted once, and `--max-budget-usd`
ends a run with `error_max_budget_usd`); `apps/web/src/components/ModelPicker.test.tsx`, `apps/web/src/eco.test.tsx`.

**Not verified live.** No Eco run and no usage count against a real ChatGPT or Claude sign-in (the build environment
has none to use): everything above ran against scripted models. The ChatGPT plan-window header names
(`x-codex-primary-used-percent` and the like) are taken from the Codex CLI source and were not seen in a live response;
when they are absent the line is simply not shown. The weighted unit follows list-price ratios; how a ChatGPT or Claude
plan meters its own allowance is the provider's, and may differ.
