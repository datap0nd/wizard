"""The usage guard: what a person's answers use of ChatGPT and Claude, and the limits that keep a run from using it all.

The owner (14 Dec 2026): "there should be a sort of a safeguard against using a lot of tokens ... How can we prevent
blowing up usage?" """
from __future__ import annotations

from datetime import timedelta

import pytest
from tests.helpers import make_settings

from wizard_api import usage
from wizard_api.config import ConfigError
from wizard_api.store import Store
from wizard_api.usage import UsageGuard, units


@pytest.fixture
def guard(tmp_path):
    return UsageGuard(Store(tmp_path / "w.sqlite3"))


def step(provider: str, input_tokens: int, cached: int = 0, output: int = 0, **extra) -> dict:
    return {"provider": provider, "model": "m", "input": input_tokens, "cached": cached, "output": output, **extra}


def test_tokens_are_counted_as_providers_price_them():
    assert units(1000, 0, 0) == 1000
    assert units(1000, 1000, 0) == 100, "input read from the provider's cache counts a tenth"
    assert units(0, 0, 1000) == 5000, "output counts five times"
    assert units(30_000, 20_000, 400) == 10_000 + 2_000 + 2_000
    assert units(10, 50, 0) == 5, "a provider that reports more cached than read is not counted below zero"


def test_the_levels_grow_and_off_has_no_limit():
    careful, standard, generous, off = usage.LEVELS
    assert careful.answer < standard.answer < generous.answer and careful.day < standard.day < generous.day
    assert off.answer is None and off.day is None
    assert all(level.day >= 5 * level.answer for level in usage.LEVELS[:3]), "a day holds several long answers"
    assert usage.short(950) == "950" and usage.short(12_400) == "12k" and usage.short(1_000_000) == "1M"
    assert usage.short(1_400_000) == "1.4M"


def test_only_the_plans_a_person_can_run_dry_are_limited(guard):
    assert guard.answer_budget("u", "chatgpt") == 1_000_000 and guard.answer_budget("u", "claude-code") == 1_000_000
    assert guard.answer_budget("u", "claude") == 1_000_000
    assert guard.answer_budget("u", "gemini") is None, "Gemini's quota is Google's to reset"
    guard.record("u", step("gemini", 50_000_000))
    assert guard.refusal("u", "gemini") is None
    assert usage.provider_of("code-assist") == "gemini" and usage.provider_of("chatgpt") == "chatgpt"


def test_a_persons_level_is_their_own_and_the_company_sets_the_default(tmp_path):
    store = Store(tmp_path / "w.sqlite3")
    guard = UsageGuard(store, "careful")
    assert guard.level("u").id == "careful" and guard.answer_budget("u", "chatgpt") == 400_000
    guard.choose("u", guard="generous")
    assert guard.level("u").id == "generous" and guard.level("someone-else").id == "careful"
    guard.choose("u", guard="off")
    assert guard.answer_budget("u", "chatgpt") is None and guard.refusal("u", "chatgpt") is None
    with pytest.raises(ValueError, match="usage guard"):
        guard.choose("u", guard="reckless")
    assert UsageGuard(store, "nonsense").default == "standard"


def test_the_days_budget_stops_the_next_run_on_that_provider_only(guard):
    guard.choose("u", guard="careful")
    guard.record("u", step("chatgpt", 2_000_000, cached=1_000_000, output=100_000))  # 1M + 0.1M + 0.5M
    assert guard.today("u")["chatgpt"]["units"] == 1_600_000 and guard.refusal("u", "chatgpt") is None
    guard.record("u", step("chatgpt", 1_400_000))
    said = guard.refusal("u", "chatgpt")
    assert said and "ChatGPT" in said and "Careful" in said and "tomorrow" in said and "Eco" in said
    assert guard.refusal("u", "claude-code") is None, "another provider has its own day"
    assert guard.refusal("someone-else", "chatgpt") is None, "and another person their own"
    guard.choose("u", guard="generous")
    assert guard.refusal("u", "chatgpt") is None, "the person may raise their own guard"


def test_yesterday_does_not_count_today_but_counts_in_the_month(guard):
    today = usage.local_day()
    earlier = today.replace(day=1) if today.day > 1 else today
    guard.store.add_model_usage("u", earlier.isoformat(), "claude-code", 9_000_000, 0, 0, 12.5)
    guard.store.add_model_usage("u", (today.replace(day=1) - timedelta(days=1)).isoformat(), "claude-code", 5, 0, 0, 99.0)
    if earlier != today:
        assert "claude-code" not in guard.today("u") and guard.refusal("u", "claude-code") is None
    assert guard.month("u")["claude-code"]["cost_usd"] == 12.5, "last month's spend is not this month's"


def test_a_monthly_claude_budget_in_dollars(guard):
    assert guard.month_cap("u") is None and guard.claude_left("u") is None
    guard.choose("u", claude_month_usd=45)
    assert guard.month_cap("u") == 45.0 and guard.claude_left("u") == 45.0
    guard.record("u", step("claude-code", 100_000, output=2_000, cost_usd=30.255))
    assert guard.claude_left("u") == 14.74 or guard.claude_left("u") == 14.75
    assert guard.refusal("u", "claude-code") is None
    guard.record("u", step("claude-code", 100_000, output=2_000, cost_usd=20))
    assert guard.claude_left("u") == 0.0
    said = guard.refusal("u", "claude-code")
    assert said and "$45.00" in said and "Claude Code's own count" in said
    assert guard.refusal("u", "claude") is None, "the budget is Claude Code's: an API key is billed by Anthropic"
    guard.choose("u", clear_month=True)
    assert guard.month_cap("u") is None and guard.refusal("u", "claude-code") is None
    guard.choose("u", claude_month_usd=0)
    assert guard.month_cap("u") is None, "zero is no budget, not a budget of nothing"


def test_choices_are_kept_beside_the_model_choice_and_neither_wipes_the_other(guard):
    store = guard.store
    store.save_model_choice("u", "chatgpt", {"chatgpt": "gpt-6.2-sol"})
    guard.choose("u", guard="careful", eco=True, claude_month_usd=45)
    assert store.model_choice("u") == ("chatgpt", {"chatgpt": "gpt-6.2-sol"})
    store.save_model_choice("u", "claude-code", {"chatgpt": "gpt-6.2-sol", "claude-code": "opus"})
    assert guard.options("u") == {"guard": "careful", "eco": True, "claude_month_usd": 45.0}
    guard.choose("u", eco=False)
    assert guard.options("u")["eco"] is False and guard.options("u")["guard"] == "careful"


def test_what_the_menu_shows(guard):
    guard.record("u", step("chatgpt", 400_000, cached=300_000, output=10_000,
                           limits={"primary": {"used_percent": 42.0, "window_minutes": 300}}))
    guard.record("u", step("gemini", 80_000, output=1_000))
    shown = guard.summary("u")
    assert shown["guard"] == "standard" and shown["default"] == "standard" and shown["claude_month_usd"] is None
    assert [level["id"] for level in shown["levels"]] == ["careful", "standard", "generous", "off"]
    chatgpt = shown["today"]["chatgpt"]
    assert chatgpt["units"] == 100_000 + 30_000 + 50_000 and chatgpt["steps"] == 1
    assert chatgpt["of_day"] == round(180_000 / 8_000_000, 3)
    assert shown["today"]["gemini"]["of_day"] is None, "Gemini is counted, not limited"
    assert shown["limits"]["chatgpt"]["primary"]["used_percent"] == 42.0 and shown["limits"]["chatgpt"]["at"] > 0
    assert guard.summary("someone-else")["today"] == {} and guard.summary("someone-else")["limits"] == {}


def test_the_company_default_is_a_setting(tmp_path):
    assert make_settings(tmp_path).usage_guard == "standard"
    assert make_settings(tmp_path, WIZARD_USAGE_GUARD="Careful").usage_guard == "careful"
    with pytest.raises(ConfigError, match="WIZARD_USAGE_GUARD"):
        make_settings(tmp_path, WIZARD_USAGE_GUARD="plenty")
