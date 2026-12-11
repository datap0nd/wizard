"""Whose model answers: Gemini, ChatGPT or Claude, each under the person's own sign-in, and the model they chose.

Wizard was built on Gemini; the owner asked for ChatGPT and Claude sign-ins too, and for people to choose their model (11
Dec 2026). Every person signs in to the ones they use (Account) and chooses one of them and one of its models; their
runs are answered by that, and by nothing else: a sign-in that is missing or has run out is said as such, and no other
person's sign-in, and no other provider of their own, answers instead.

Gemini is the runtime the installation is configured with (WIZARD_AGENT_RUNTIME: the Code Assist API or Gemini CLI).
ChatGPT and Claude are runtimes of their own (wizard_agent.chatgpt, wizard_agent.claude). In replay mode there is one
runtime and nothing to choose. A company that allows only some of them says so in WIZARD_MODEL_PROVIDERS."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from wizard_agent.chatgpt import ChatGPTRuntime
from wizard_agent.claude import ClaudeRuntime
from wizard_agent.runtime import AgentRuntime
from wizard_agent.secret_box import SecretBox

from . import __version__
from .config import Settings
from .store import Store

NAMES = {"gemini": "Gemini", "chatgpt": "ChatGPT", "claude": "Claude"}


class UnknownChoice(ValueError):
    """A provider or model this Wizard does not offer, or a provider the person has not signed in to."""


class Providers:
    def __init__(self, settings: Settings, store: Store, secret_box: SecretBox, gemini: AgentRuntime,
                 gemini_for: Callable[[str], AgentRuntime] | None, gemini_linked: Callable[[str], bool], *,
                 chatgpt_transport: Any = None, claude_transport: Any = None, claude_oauth_transport: Any = None):
        self.settings, self.store, self.secret_box = settings, store, secret_box
        self.gemini = gemini
        # Builds the configured Gemini runtime for another of its models; None when the runtime was handed in whole (a
        # test's own), which then answers with its one model.
        self.gemini_for = gemini_for
        self.gemini_linked = gemini_linked
        self.enabled = gemini.kind != "replay"
        self.listed: tuple[str, ...] = tuple(settings.model_providers) if self.enabled else ("gemini",)
        self._transports = {"chatgpt": chatgpt_transport, "claude": claude_transport, "claude_oauth": claude_oauth_transport}
        self._runtimes: dict[tuple[str, str], AgentRuntime] = {("gemini", gemini.model): gemini}

    def models(self, provider: str) -> list[str]:
        """The models a provider offers, its default first."""
        if provider == "chatgpt":
            return list(self.settings.chatgpt_models)
        if provider == "claude":
            return list(self.settings.claude_models)
        if self.gemini_for is None or not self.enabled:
            return [self.gemini.model]
        return list(dict.fromkeys(m for m in (self.settings.model, self.settings.fallback_model) if m))

    def runtime(self, provider: str, model: str) -> AgentRuntime:
        """The runtime for a provider and model: one each, kept (they hold no person's state but their own caches)."""
        key = (provider, model)
        if key not in self._runtimes:
            settings, steps = self.settings, self.settings.max_tool_calls + 50
            if provider == "chatgpt":
                self._runtimes[key] = ChatGPTRuntime(model, self.secret_box, settings.thinking, proxy=settings.proxy,
                                                     transport=self._transports["chatgpt"], max_steps=steps,
                                                     version=__version__)
            elif provider == "claude":
                self._runtimes[key] = ClaudeRuntime(model, self.secret_box, settings.thinking, proxy=settings.proxy,
                                                    transport=self._transports["claude"],
                                                    oauth_transport=self._transports["claude_oauth"], max_steps=steps)
            else:
                assert self.gemini_for is not None
                self._runtimes[key] = self.gemini_for(model)
        return self._runtimes[key]

    def chatgpt(self) -> ChatGPTRuntime:
        runtime = self.runtime("chatgpt", self.models("chatgpt")[0])
        assert isinstance(runtime, ChatGPTRuntime)
        return runtime

    def claude(self) -> ClaudeRuntime:
        runtime = self.runtime("claude", self.models("claude")[0])
        assert isinstance(runtime, ClaudeRuntime)
        return runtime

    def signed_in(self, provider: str, user_id: str) -> bool:
        home = self.settings.user_home(user_id)
        if provider == "chatgpt":
            return self.chatgpt().signed_in(home) is not None
        if provider == "claude":
            return self.claude().credential(home) is not None
        return self.gemini_linked(user_id)

    def choice(self, user_id: str) -> tuple[str, str]:
        """The provider and model that answer this person. Until they choose: Gemini, unless they have signed in to
        another one only (so a person who uses ChatGPT alone never has to say so twice)."""
        chosen, models = self.store.model_choice(user_id) if self.enabled else (None, {})
        provider = chosen if chosen in self.listed else None
        if provider is None:
            provider = "gemini"
            if len(self.listed) > 1 and not self.gemini_linked(user_id):
                provider = next((p for p in self.listed[1:] if self.signed_in(p, user_id)), "gemini")
        offered = self.models(provider)
        model = models.get(provider)
        return provider, model if model in offered else offered[0]

    def choose(self, user_id: str, provider: str, model: str | None = None) -> None:
        if not self.enabled or provider not in self.listed:
            raise UnknownChoice(f"This Wizard does not offer {NAMES.get(provider, provider)}.")
        if model is not None and model not in self.models(provider):
            raise UnknownChoice(f"{NAMES[provider]} does not offer the model {model} here.")
        if provider != "gemini" and not self.signed_in(provider, user_id):
            raise UnknownChoice(f"Sign in with {NAMES[provider]} first.")
        _, models = self.store.model_choice(user_id)
        if model is not None:
            models[provider] = model
        self.store.save_model_choice(user_id, provider, models)

    def forget(self, user_id: str, provider: str) -> None:
        """The person signed out of a provider: if it was the one answering, the choice goes back to the default."""
        chosen, models = self.store.model_choice(user_id)
        if chosen == provider:
            self.store.save_model_choice(user_id, None, models)

    def runtime_for(self, user_id: str) -> AgentRuntime:
        provider, model = self.choice(user_id)
        return self.runtime(provider, model)

    def status(self, user_id: str) -> dict[str, Any]:
        """What Account shows: the providers this Wizard offers, who the person is signed in as, and what answers."""
        provider, model = self.choice(user_id)
        _, models = self.store.model_choice(user_id) if self.enabled else (None, {})
        listed = []
        for name in self.listed:
            offered = self.models(name)
            link = self.store.provider_link(user_id, name) if name != "gemini" else self.store.link(user_id)
            signed_in = self.signed_in(name, user_id)
            listed.append({
                "id": name, "name": NAMES[name], "signed_in": signed_in,
                "account": ((link.get("google_email") if name == "gemini" else link.get("account")) if link else None)
                if signed_in else None,
                "detail": (link.get("detail") if link and name != "gemini" else None) if signed_in else None,
                "method": (link.get("method") if link else None) if signed_in else None,
                "models": offered, "model": models.get(name) if models.get(name) in offered else offered[0]})
        return {"enabled": self.enabled, "provider": provider, "model": model, "providers": listed}
