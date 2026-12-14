"""Whose model answers: Gemini, ChatGPT or Claude, each under the person's own sign-in, and the model they chose.

Wizard was built on Gemini; the owner asked for ChatGPT and Claude sign-ins too, and for people to choose their model (11
Dec 2026). Every person signs in to the ones they use (Account) and chooses one of them and one of its models; their
runs are answered by that, and by nothing else: a sign-in that is missing or has run out is said as such, and no other
person's sign-in, and no other provider of their own, answers instead.

- Gemini is the runtime the installation is configured with (WIZARD_AGENT_RUNTIME: the Code Assist API or Gemini CLI).
- ChatGPT is the person's own ChatGPT sign-in (wizard_agent.chatgpt); its models are the account's own list.
- Claude Code is the person's own installed and signed-in Claude Code (wizard_agent.claude_code), which is how a Claude
  plan (Enterprise, Team, Max, Pro) answers: Wizard holds no Claude sign-in. Only for the person at their own PC.
- Claude is the person's own Anthropic API key (wizard_agent.claude), for organisations with API usage.

Eco (wizard_agent.eco) is a way to use ChatGPT or Claude sparingly: the person's chosen model plans a question and
writes its answer, and Gemini, under their own Google sign-in, does the data work in between. It is the person's
choice, off until they switch it on, and needs both sign-ins: a missing one fails the run and says which.

In replay mode there is one runtime and nothing to choose. A company that allows only some of them says so in
WIZARD_MODEL_PROVIDERS."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from wizard_agent.chatgpt import ChatGPTRuntime
from wizard_agent.claude import ClaudeRuntime
from wizard_agent.claude_code import ClaudeCodeConfig, ClaudeCodeRuntime
from wizard_agent.eco import EcoRuntime
from wizard_agent.runtime import AgentRuntime
from wizard_agent.secret_box import SecretBox

from . import __version__
from .config import MODEL_ID, Settings
from .store import Store
from .usage import UsageGuard

NAMES = {"gemini": "Gemini", "chatgpt": "ChatGPT", "claude-code": "Claude Code", "claude": "Claude API"}


class UnknownChoice(ValueError):
    """A provider or model this Wizard does not offer, or a provider the person has not signed in to."""


class Providers:
    def __init__(self, settings: Settings, store: Store, secret_box: SecretBox, gemini: AgentRuntime,
                 gemini_for: Callable[[str], AgentRuntime] | None, gemini_linked: Callable[[str], bool], *,
                 at_own_pc: Callable[[str], bool] | None = None, shim: list[str] | None = None,
                 chatgpt_transport: Any = None,
                 claude_transport: Any = None, claude_code_env: dict[str, str] | None = None,
                 guard: UsageGuard | None = None):
        self.settings, self.store, self.secret_box = settings, store, secret_box
        self.guard = guard or UsageGuard(store, settings.usage_guard)
        self.gemini = gemini
        # Builds the configured Gemini runtime for another of its models; None when the runtime was handed in whole (a
        # test's own), which then answers with its one model.
        self.gemini_for = gemini_for
        self.gemini_linked = gemini_linked
        self.enabled = gemini.kind != "replay"
        self.listed: tuple[str, ...] = tuple(settings.model_providers) if self.enabled else ("gemini",)
        # Claude Code answers under the sign-in of whoever runs Wizard: offered only to the person at their own PC,
        # never to someone else who reaches this Wizard.
        self.at_own_pc = at_own_pc or (lambda user_id: False)
        self._shim = shim
        self._transports = {"chatgpt": chatgpt_transport, "claude": claude_transport}
        self._claude_code_env = claude_code_env or {}
        self._runtimes: dict[tuple[str, str], AgentRuntime] = {("gemini", gemini.model): gemini}
        self._ecos: dict[tuple[str, str, str], EcoRuntime] = {}

    def offered_to(self, user_id: str) -> tuple[str, ...]:
        """The providers this person may use here."""
        return tuple(p for p in self.listed if p != "claude-code" or self.at_own_pc(user_id))

    def models(self, provider: str, user_id: str | None = None) -> list[dict[str, str]]:
        """The models a provider offers this person ([{id, name}]), its default first."""
        if provider == "chatgpt":
            known = self.chatgpt().known_models(self.settings.user_home(user_id)) if user_id else None
            return known or [{"id": m, "name": m} for m in self.settings.chatgpt_models]
        if provider == "claude-code":
            return [{"id": m, "name": "Your plan’s default" if m == "default" else m} for m in self.settings.claude_code_models]
        if provider == "claude":
            return [{"id": m, "name": m} for m in self.settings.claude_models]
        if self.gemini_for is None or not self.enabled:
            return [{"id": self.gemini.model, "name": self.gemini.model}]
        return [{"id": m, "name": m} for m in dict.fromkeys((self.settings.model, self.settings.fallback_model)) if m]

    def runtime(self, provider: str, model: str) -> AgentRuntime:
        """The runtime for a provider and model: one each, kept (they hold no person's state but their own caches)."""
        key = (provider, model)
        if key not in self._runtimes:
            settings, steps = self.settings, self.settings.max_tool_calls + 50
            if provider == "chatgpt":
                self._runtimes[key] = ChatGPTRuntime(model, self.secret_box, settings.thinking, proxy=settings.proxy,
                                                     transport=self._transports["chatgpt"], max_steps=steps,
                                                     version=__version__,
                                                     client_version=settings.codex_client_version)
            elif provider == "claude-code":
                config = ClaudeCodeConfig(model=model, cli=settings.claude_code, thinking=settings.thinking,
                                          timeout_s=settings.run_timeout_s, proxy=settings.proxy,
                                          diagnostics=settings.diagnostics, extra_env=dict(self._claude_code_env))
                if self._shim:
                    config.shim_command = list(self._shim)
                self._runtimes[key] = ClaudeCodeRuntime(config)
            elif provider == "claude":
                self._runtimes[key] = ClaudeRuntime(model, self.secret_box, settings.thinking, proxy=settings.proxy,
                                                    transport=self._transports["claude"], max_steps=steps)
            else:
                assert self.gemini_for is not None
                self._runtimes[key] = self.gemini_for(model)
        return self._runtimes[key]

    def chatgpt(self) -> ChatGPTRuntime:
        runtime = self.runtime("chatgpt", self.settings.chatgpt_models[0])
        assert isinstance(runtime, ChatGPTRuntime)
        return runtime

    def claude(self) -> ClaudeRuntime:
        runtime = self.runtime("claude", self.settings.claude_models[0])
        assert isinstance(runtime, ClaudeRuntime)
        return runtime

    def claude_code(self) -> ClaudeCodeRuntime:
        runtime = self.runtime("claude-code", self.settings.claude_code_models[0])
        assert isinstance(runtime, ClaudeCodeRuntime)
        return runtime

    def signed_in(self, provider: str, user_id: str) -> bool:
        home = self.settings.user_home(user_id)
        if provider == "chatgpt":
            return self.chatgpt().signed_in(home) is not None
        if provider == "claude-code":
            return bool(self.claude_code().status()["signed_in"])
        if provider == "claude":
            return self.claude().credential(home) is not None
        return self.gemini_linked(user_id)

    def _model(self, provider: str, user_id: str, kept: dict[str, str]) -> str:
        """The person's model for a provider: the one they chose (one of the list, or an id of their own typing for a
        provider other than Gemini), else the provider's default."""
        offered = [m["id"] for m in self.models(provider, user_id)]
        chosen = kept.get(provider)
        if chosen in offered or (chosen and provider != "gemini" and MODEL_ID.match(chosen)):
            return str(chosen)
        return offered[0]

    def choice(self, user_id: str) -> tuple[str, str]:
        """The provider and model that answer this person. Until they choose: Gemini, unless they have signed in to
        another one only (so a person who uses ChatGPT alone never has to say so twice). Claude Code is never chosen
        for them: being signed in to it is not asking Wizard to use it."""
        chosen, models = self.store.model_choice(user_id) if self.enabled else (None, {})
        listed = self.offered_to(user_id)
        provider = chosen if chosen in listed else None
        if provider is None:
            provider = "gemini"
            if len(listed) > 1 and not self.gemini_linked(user_id):
                provider = next((p for p in listed[1:] if p != "claude-code" and self.signed_in(p, user_id)), "gemini")
        return provider, self._model(provider, user_id, models)

    def choose(self, user_id: str, provider: str, model: str | None = None) -> None:
        if not self.enabled or provider not in self.offered_to(user_id):
            raise UnknownChoice(f"This Wizard does not offer {NAMES.get(provider, provider)}.")
        if model is not None and model not in [m["id"] for m in self.models(provider, user_id)] and (
                provider == "gemini" or not MODEL_ID.match(model)):
            raise UnknownChoice(f"{NAMES[provider]} does not offer the model {model} here.")
        if provider != "gemini" and not self.signed_in(provider, user_id):
            raise UnknownChoice("Sign in to Claude Code on this PC first." if provider == "claude-code"
                                else f"Sign in with {NAMES[provider]} first.")
        _, models = self.store.model_choice(user_id)
        if model is not None:
            models[provider] = model
        self.store.save_model_choice(user_id, provider, models)

    def forget(self, user_id: str, provider: str) -> None:
        """The person signed out of a provider: if it was the one answering, the choice goes back to the default."""
        chosen, models = self.store.model_choice(user_id)
        if chosen == provider:
            self.store.save_model_choice(user_id, None, models)

    def eco(self, user_id: str) -> dict[str, Any]:
        """Eco for this person: whether they switched it on, whether it applies to the model they chose, and if it
        cannot be used now, why."""
        if not self.enabled:
            return {"on": False, "wanted": False, "available": False, "reason": "Replay mode has one recorded model."}
        provider, _ = self.choice(user_id)
        wanted = bool(self.guard.options(user_id).get("eco"))
        reason = None
        if provider == "gemini":
            reason = "Eco is for ChatGPT and Claude. Gemini already does all the work when it answers."
        elif not self.gemini_linked(user_id):
            reason = "Link your Google account first: in Eco, Gemini gathers the data."
        _, kept = self.store.model_choice(user_id)
        return {"on": wanted and provider != "gemini", "wanted": wanted, "available": reason is None, "reason": reason,
                "worker": {"name": "Gemini", "model": self._model("gemini", user_id, kept)}}

    def options(self, user_id: str, *, eco: bool | None = None, guard: str | None = None,
                claude_month_usd: float | None = None) -> None:
        """The person's Eco switch, usage guard and monthly Claude budget (0 clears it)."""
        if not self.enabled:
            raise UnknownChoice("Replay mode has nothing to choose.")
        if eco:
            state = self.eco(user_id)
            if not state["available"]:
                raise UnknownChoice(str(state["reason"]))
        try:
            self.guard.choose(user_id, eco=eco, guard=guard, claude_month_usd=claude_month_usd or None,
                              clear_month=claude_month_usd is not None and claude_month_usd <= 0)
        except ValueError as error:
            raise UnknownChoice(str(error)) from None

    def runtime_for(self, user_id: str) -> AgentRuntime:
        provider, model = self.choice(user_id)
        runtime = self.runtime(provider, model)
        if provider == "gemini" or not self.guard.options(user_id).get("eco"):
            return runtime
        # Eco: the chosen model plans and writes; Gemini, on the person's own Gemini model, gathers. A Google sign-in
        # that is missing is said by the run (EcoRuntime.readiness); nothing else gathers instead.
        _, kept = self.store.model_choice(user_id)
        worker = self.runtime("gemini", self._model("gemini", user_id, kept))
        key = (provider, model, worker.model)
        if key not in self._ecos:
            self._ecos[key] = EcoRuntime(runtime, worker)  # type: ignore[arg-type]
        return self._ecos[key]

    async def refresh(self, user_id: str, fresh: bool = False, *, models: bool = True) -> None:
        """Brings what the page shows up to date with the providers themselves: the ChatGPT account's own model list
        (read as Codex reads it, and kept for ten minutes; `models` False leaves it), and whether Claude Code is
        installed and signed in (asked of the program in a thread: it takes a moment to start)."""
        import asyncio

        home: Path = self.settings.user_home(user_id)
        listed = self.offered_to(user_id)
        if models and "chatgpt" in listed and self.chatgpt().signed_in(home) is not None:
            await self.chatgpt().catalog(home, fresh)
        if "claude-code" in listed:
            await asyncio.to_thread(self.claude_code().status, fresh)

    def status(self, user_id: str) -> dict[str, Any]:
        """What Account shows: the providers this Wizard offers, who the person is signed in as, and what answers."""
        provider, model = self.choice(user_id)
        _, kept = self.store.model_choice(user_id) if self.enabled else (None, {})
        home = self.settings.user_home(user_id)
        listed = []
        for name in self.offered_to(user_id):
            offered = self.models(name, user_id)
            entry: dict[str, Any] = {"id": name, "name": NAMES[name]}
            if name == "claude-code":
                told = self.claude_code().known()  # brought up to date by refresh(), off the event loop
                entry.update(signed_in=told["signed_in"], installed=told["installed"], account=told["account"],
                             detail=told["detail"], method=told["method"])
            else:
                link = self.store.provider_link(user_id, name) if name != "gemini" else self.store.link(user_id)
                signed_in = self.signed_in(name, user_id)
                entry.update(
                    signed_in=signed_in,
                    account=((link.get("google_email") if name == "gemini" else link.get("account")) if link else None)
                    if signed_in else None,
                    detail=(link.get("detail") if link and name != "gemini" else None) if signed_in else None,
                    method=(link.get("method") if link else None) if signed_in else None)
            if name == "chatgpt":
                # Whether the list is the account's own (read from OpenAI) or the built-in one.
                entry["models_source"] = "account" if self.chatgpt().known_models(home) else "built-in"
            mine = self._model(name, user_id, kept)
            if mine not in [m["id"] for m in offered]:
                offered = [*offered, {"id": mine, "name": mine}]  # an id of the person's own typing
            entry.update(models=offered, model=mine, custom=name != "gemini")
            listed.append(entry)
        return {"enabled": self.enabled, "provider": provider, "model": model, "providers": listed,
                "eco": self.eco(user_id), "usage": self.guard.summary(user_id)}
