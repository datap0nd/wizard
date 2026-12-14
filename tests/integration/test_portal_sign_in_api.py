"""Asking for a portal sign-in only when a read needed it (owner, 14 Dec 2026,
docs/decisions/2026-12-14-portal-sign-in-by-itself.md), through the API with Gemini scripted and the browser's read
stood in for: no portal is checked before a question, a read Wizard could not renew asks for that portal alone, the
sign-in window opens only the portals asked for, and the account Wizard signs in with is saved without ever being
returned."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from tests.helpers import HEADERS, ask, login, make_settings

from wizard_api.app import create_app
from wizard_connectors.portal_browser import ENV_ACCOUNT, SIGN_IN_AGAIN, PortalBrowser, PortalError


class Reader:
    """Gemini, scripted: a question reads the portals named in `reads`, then answers."""
    kind = "code-assist"
    model = "gemini-3.8-flash"

    def __init__(self, reads: list[str]):
        self.reads = reads
        self.replies: list[tuple[bool, str]] = []

    def label(self) -> str:
        return "Sign-in test runtime"

    async def readiness(self, home: Path, email: str) -> dict[str, Any]:
        return {"ready": True, "reason": None}

    async def run(self, request: Any, emit: Any, tools: Any, cancelled: Any) -> None:
        for system in self.reads:
            self.replies.append(await tools.call("portal_run", {"system": system, "steps": [{"action": "goto", "url": "/"}]}))
        await emit("text_delta", {"text": "Answered."})


def portal_app(tmp_path: Path, runtime: Reader) -> TestClient:
    settings = make_settings(tmp_path, WIZARD_PORTAL_GSCM_URL="https://gscm.corp.example.com/",
                             WIZARD_PORTAL_ASAP_URL="https://asap.corp.example.com/",
                             WIZARD_LOCAL_USER_EMAIL="owner@example.com")
    settings.install_mode = True
    return TestClient(create_app(settings, runtime=runtime))


def sign_in_events(client: Any, run: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in client.get(f"/api/v1/runs/{run['id']}").json()["events"] if e["type"] == "portal_sign_in"]


def signed_out(only: str) -> Any:
    """PortalBrowser.execute, stood in for: `only` asks for a sign-in Wizard could not renew; the others read."""
    def execute(self: PortalBrowser, portal: Any, steps: Any, params: Any) -> Any:
        if portal.id == only:
            self._read_was(portal, type("Page", (), {"url": portal.url})(), signed_in=False, why="no account is saved")
            raise PortalError("sign_in_required", f"{portal.name} asks for a sign-in in Wizard's browser.")
        self._read_was(portal, type("Page", (), {"url": portal.url})(), signed_in=True)
        return {"outputs": [{"step": 1, "action": "evaluate", "value": [{"MKT": "AE", "QTY": 5}]}],
                "page": {"url": portal.url, "title": portal.name},
                "log": {"requests": [], "blocked": [], "dialogs": [], "console_errors": []}}
    return execute


def test_a_question_checks_no_portal_before_it_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opened: list[str] = []
    monkeypatch.setattr(PortalBrowser, "check", lambda self, ids=None: opened.append("check") or {"portals": []})
    monkeypatch.setattr(PortalBrowser, "execute", lambda self, *a: opened.append("execute") or {})
    with portal_app(tmp_path, Reader([])) as client:
        login(client, "local-owner")
        run = ask(client, "What did we sell last week?")
        assert run["status"] == "succeeded" and opened == [], "nothing opened a portal the question did not read"
        assert sign_in_events(client, run) == []
        state = client.get("/api/v1/portals", headers=HEADERS).json()["sign_in"]
        assert state["needed"] == [] and {p["state"] for p in state["portals"]} == {"unknown"}
        assert state["why"] == SIGN_IN_AGAIN and "only when a read needed a portal" in SIGN_IN_AGAIN


def test_only_the_portal_a_read_needed_asks_for_a_sign_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(PortalBrowser, "execute", signed_out("gscm"))
    runtime = Reader(["asap", "gscm"])
    with portal_app(tmp_path, runtime) as client:
        login(client, "local-owner")
        run = ask(client, "Sell-out by market?")
        assert run["status"] == "succeeded"
        ok, text = runtime.replies[1]
        assert not ok and '"kind": "authentication"' in text and "sign_in_required" in text
        events = sign_in_events(client, run)
        assert len(events) == 1, "one ask, when the read failed"
        asked = events[0]["payload"]
        assert asked["needed"] == ["gscm"], "ASAP was read, GSCM could not be: only GSCM asks"
        assert {p["id"]: (p["state"], p["needs_sign_in"]) for p in asked["portals"]} == {
            "asap": ("signed_in", False), "gscm": ("signed_out", True)}
        finished = next(e for e in client.get(f"/api/v1/runs/{run['id']}").json()["events"] if e["type"] == "run_finished")
        outcome = finished["payload"]["outcome"]
        assert outcome["state"] == "partial" and outcome["why"] == ["GSCM: the sign-in ended"], outcome
        assert [(s["system"], s["last"]) for s in outcome["sources"]] == [("asap", "completed"), ("gscm", "failed")]


def test_a_portal_that_is_signed_out_but_was_never_read_asks_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(PortalBrowser, "execute", signed_out("gscm"))
    runtime = Reader(["asap"])  # the owner's case: not signed in to the other portal, which this question never used
    with portal_app(tmp_path, runtime) as client:
        login(client, "local-owner")
        run = ask(client, "ASAP revenue?")
        assert run["status"] == "succeeded" and sign_in_events(client, run) == []
        state = client.get("/api/v1/portals", headers=HEADERS).json()["sign_in"]
        assert state["needed"] == []
        finished = next(e for e in client.get(f"/api/v1/runs/{run['id']}").json()["events"] if e["type"] == "run_finished")
        assert finished["payload"]["outcome"]["state"] == "completed"


def test_the_sign_in_window_opens_only_the_portals_asked_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opened: list[Any] = []
    monkeypatch.setattr(PortalBrowser, "begin_sign_in", lambda self, ids=None: opened.append(ids) or {"signing_in": True})
    with portal_app(tmp_path, Reader([])) as client:
        login(client, "local-owner")
        assert client.post("/api/v1/portals/sign-in", json={"portals": ["gscm"]}, headers=HEADERS).status_code == 200
        assert client.post("/api/v1/portals/sign-in", headers=HEADERS).status_code == 200, "Settings: every portal"
        assert client.post("/api/v1/portals/sign-in", json={"portals": ["nope"]}, headers=HEADERS).status_code == 200
        assert opened == [["gscm"], None, None]


def test_the_account_wizard_signs_in_with_is_saved_protected_and_never_returned(tmp_path: Path):
    with portal_app(tmp_path, Reader([])) as client:
        login(client, "local-owner")
        before = client.get("/api/v1/portals", headers=HEADERS).json()
        assert before["account"] == {"can_save": True, "protected": sys.platform == "win32", "on": False, "username": None,
                                     "source": None, "paused": None, "environment": list(ENV_ACCOUNT)}
        assert before["keep_signed_in_h"] == 8
        word = "Sesame-" + "x" * 9
        saved = client.put("/api/v1/portals/account", json={"username": "owner.name", "password": word}, headers=HEADERS)
        assert saved.status_code == 200 and saved.json()["account"]["on"] and saved.json()["account"]["username"] == "owner.name"
        assert word not in saved.text
        status = client.get("/api/v1/portals", headers=HEADERS)
        assert status.json()["account"]["source"] == "settings" and word not in status.text
        assert word not in client.get("/api/v1/settings", headers=HEADERS).text, "not a setting: no export carries it"
        browser = client.app.state.manager.services.portals.for_user("local-owner")
        assert browser._account()["password"] == word and browser.account_file.is_file()
        assert client.put("/api/v1/portals/account", json={"username": " ", "password": word}, headers=HEADERS).status_code == 409
        gone = client.delete("/api/v1/portals/account", headers=HEADERS)
        assert gone.status_code == 200 and not gone.json()["account"]["on"] and not browser.account_file.exists()
        audit = [row["action"] for row in client.app.state.store._q("SELECT action FROM audit_log")]
        assert "portals:set_account" in audit and "portals:clear_account" in audit
