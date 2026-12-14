"""Usage guard: what each person's answers use of ChatGPT and Claude, and the limits that keep one from using it all.

The owner (14 Dec 2026): "there should be a sort of a safeguard against using a lot of tokens ... How can we prevent
blowing up usage?" A Wizard run is a loop: every step sends the model the instructions, every tool's declaration and
the whole conversation so far, with every tool result read until then. So a run's cost grows with its steps and with
what it read, and a long run on a large model can use a day's worth of a plan. Gemini answers under a quota Google
resets by itself; ChatGPT and Claude plans, and an API key, are what a person can run dry, so the guard is for those.

Every runtime reports each model step's tokens (the `model_usage` event). The guard counts them in one unit, weighted
the way providers price them: input read from the provider's cache counts a tenth, output five times.

- Per answer: once an answer has used its budget, Wizard's tool gate stops the gathering and the model writes its
  answer from what it has (the same mechanism as the time limit). At twice the budget the run is stopped.
- Per day: once the person's answers have used the day's budget for a provider, the next run on it does not start, and
  says so. Tasks, portal maps and the prompt queue stop there too, so nothing unattended runs a plan dry.
- Per month, for Claude Code alone, which reports what each run would cost at list prices: a budget in dollars the
  person may set for themselves (a plan with a monthly allowance).

A person chooses how careful the guard is (Careful, Standard, Generous, Off) beside the question box; the company sets
the default (WIZARD_USAGE_GUARD). Nothing here chooses a tool or a route for the model: it is a budget, like the limits
on time and tool calls."""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from .store import Store

PAID = ("chatgpt", "claude-code", "claude")  # the providers a person can run dry; Gemini's quota is Google's to reset
CACHED_WEIGHT = 0.1
OUTPUT_WEIGHT = 5.0
HARD_STOP = 2.0  # a run is stopped at this many times its answer budget (a model that keeps going after it was told)
MAX_MONTH_USD = 100_000.0
NAMES = {"gemini": "Gemini", "chatgpt": "ChatGPT", "claude-code": "Claude Code", "claude": "Claude API"}


@dataclass(frozen=True)
class Level:
    id: str
    name: str
    answer: int | None  # units one answer may use before it must be written; None: no limit
    day: int | None     # units a person's answers may use of one provider in a day
    about: str


LEVELS = (
    Level("careful", "Careful", 400_000, 3_000_000, "Short runs: about a dozen steps an answer."),
    Level("standard", "Standard", 1_000_000, 8_000_000, "Room for a long question; stops a run that keeps reading."),
    Level("generous", "Generous", 3_000_000, 30_000_000, "For heavy work. A long run on a large model costs a lot."),
    Level("off", "Off", None, None, "No limit but the plan's own."),
)
BY_ID = {level.id: level for level in LEVELS}
DEFAULT = "standard"


def units(input_tokens: int, cached: int, output: int) -> int:
    """Tokens in one unit, weighted as providers price them: cached input a tenth, output five times."""
    return round(max(0, input_tokens - cached) + cached * CACHED_WEIGHT + output * OUTPUT_WEIGHT)


def provider_of(kind: str) -> str:
    """The provider a runtime's steps are counted under."""
    return kind if kind in PAID else "gemini"


def short(count: float) -> str:
    """A token count as the page says it: 950, 12k, 1.4M."""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M".replace(".0M", "M")
    return f"{count / 1000:.0f}k" if count >= 1000 else f"{count:.0f}"


def local_day(when: datetime | None = None) -> date:
    return (when or datetime.now().astimezone()).date()


class UsageGuard:
    def __init__(self, store: Store, default: str = DEFAULT):
        self.store = store
        self.default = default if default in BY_ID else DEFAULT
        # The plan's own windows as the provider last said them (ChatGPT's response headers): person -> provider -> said.
        self._limits: dict[str, dict[str, dict[str, Any]]] = {}

    # The person's choices ------------------------------------------------------------------------------------------------
    def options(self, user_id: str) -> dict[str, Any]:
        return self.store.model_options(user_id)

    def level(self, user_id: str) -> Level:
        return BY_ID.get(str(self.options(user_id).get("guard") or ""), BY_ID[self.default])

    def month_cap(self, user_id: str) -> float | None:
        """The monthly Claude Code budget the person set for themselves, in dollars; None: none."""
        cap = self.options(user_id).get("claude_month_usd")
        return float(cap) if isinstance(cap, int | float) and cap > 0 else None

    def choose(self, user_id: str, *, guard: str | None = None, claude_month_usd: float | None = None,
               clear_month: bool = False, eco: bool | None = None) -> None:
        options = self.options(user_id)
        if guard is not None:
            if guard not in BY_ID:
                raise ValueError(f"The usage guard is one of {', '.join(BY_ID)}.")
            options["guard"] = guard
        if clear_month:
            options.pop("claude_month_usd", None)
        elif claude_month_usd is not None:
            options["claude_month_usd"] = round(min(MAX_MONTH_USD, max(0.0, float(claude_month_usd))), 2)
        if eco is not None:
            options["eco"] = bool(eco)
        self.store.save_model_options(user_id, options)

    # What was used -------------------------------------------------------------------------------------------------------
    def record(self, user_id: str, payload: dict[str, Any]) -> None:
        """One model step, as its runtime reported it (the model_usage event)."""
        provider = str(payload.get("provider") or "gemini")
        cost = payload.get("cost_usd")
        self.store.add_model_usage(user_id, local_day().isoformat(), provider, int(payload.get("input") or 0),
                                   int(payload.get("cached") or 0), int(payload.get("output") or 0),
                                   float(cost) if isinstance(cost, int | float) else 0.0)
        if isinstance(payload.get("limits"), dict) and payload["limits"]:
            self._limits.setdefault(user_id, {})[provider] = {**payload["limits"], "at": int(time.time())}

    def _totals(self, user_id: str, since: date) -> dict[str, dict[str, Any]]:
        totals: dict[str, dict[str, Any]] = {}
        for row in self.store.model_usage(user_id, since.isoformat()):
            kept = totals.setdefault(row["provider"], {"input": 0, "cached": 0, "output": 0, "cost_usd": 0.0, "steps": 0})
            for key in ("input", "cached", "output", "steps"):
                kept[key] += int(row[key])
            kept["cost_usd"] = round(kept["cost_usd"] + float(row["cost_usd"]), 6)
        for kept in totals.values():
            kept["units"] = units(kept["input"], kept["cached"], kept["output"])
        return totals

    def today(self, user_id: str) -> dict[str, dict[str, Any]]:
        return self._totals(user_id, local_day())

    def month(self, user_id: str) -> dict[str, dict[str, Any]]:
        return self._totals(user_id, local_day().replace(day=1))

    def claude_left(self, user_id: str) -> float | None:
        """What is left of the person's monthly Claude Code budget, in dollars; None when they set none."""
        cap = self.month_cap(user_id)
        if cap is None:
            return None
        return round(max(0.0, cap - float(self.month(user_id).get("claude-code", {}).get("cost_usd") or 0.0)), 2)

    # The limits ----------------------------------------------------------------------------------------------------------
    def answer_budget(self, user_id: str, provider: str) -> int | None:
        """The units one answer may use of this provider before it must be written; None: no limit."""
        return self.level(user_id).answer if provider in PAID else None

    def refusal(self, user_id: str, provider: str) -> str | None:
        """Why a run on this provider may not start now, as the person reads it; None when it may."""
        if provider not in PAID:
            return None
        level, name = self.level(user_id), NAMES[provider]
        used = int(self.today(user_id).get(provider, {}).get("units") or 0)
        if level.day is not None and used >= level.day:
            return (f"Your answers have used today's {name} budget (usage guard: {level.name}, about {short(level.day)} "
                    f"weighted tokens a day; {short(used)} used). It starts again tomorrow. To go on now, choose another "
                    "model, switch on Eco, or change the guard in the model menu beside the question box.")
        if provider == "claude-code":
            left = self.claude_left(user_id)
            if left is not None and left <= 0:
                return (f"This month's Claude budget you set (${self.month_cap(user_id):,.2f}) is used up, by Claude "
                        "Code's own count. Raise it in the model menu beside the question box, choose another model, or "
                        "switch on Eco.")
        return None

    def summary(self, user_id: str) -> dict[str, Any]:
        """What the model menu and Your account show."""
        level = self.level(user_id)
        today, month = self.today(user_id), self.month(user_id)
        cap = self.month_cap(user_id)
        return {
            "guard": level.id, "default": self.default,
            "levels": [{"id": lv.id, "name": lv.name, "answer": lv.answer, "day": lv.day, "about": lv.about} for lv in LEVELS],
            "today": {provider: {**used, "of_day": round(used["units"] / level.day, 3) if level.day and provider in PAID
                                 else None} for provider, used in today.items()},
            "month": {provider: {"cost_usd": used["cost_usd"], "units": used["units"]} for provider, used in month.items()},
            "claude_month_usd": cap,
            "limits": dict(self._limits.get(user_id, {})),
        }
