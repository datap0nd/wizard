"""The reporting session on the real portals, on an authorized work PC. Never runs in ordinary CI.

Opt-in (docs/live-validation.md): close Wizard (its browser profile can be open in one process only), then

    WIZARD_LIVE_REPORTING=asap uv run python -m pytest tests/parity/test_live_reporting.py -m live -rs -s

`WIZARD_LIVE_REPORTING` lists the portals to check (asap, gscm). The test uses this PC's own Wizard settings and the
person's own Wizard browser profile, signed in as them: no credential is given to it and none is read. It only reads
metadata (the state of the reporting application, the size of the person's own menu) and prints states and counts,
never a row, a name from the portal or session material. Until it is configured it is reported as BLOCKED, not passed."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from typing import Any

import pytest

ASKED = [p.strip().lower() for p in os.environ.get("WIZARD_LIVE_REPORTING", "").split(",") if p.strip()]
pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not ASKED, reason="BLOCKED: live reporting check not configured (WIZARD_LIVE_REPORTING)")]

OPAQUE = re.compile(r"[A-Za-z0-9+/_\-=]{40,}")  # a token or a cookie would look like this; a state name never does


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    from wizard_agent.secret_box import SecretBox
    from wizard_api.app import OWNER_ID
    from wizard_api.config import load_settings
    from wizard_connectors.portal_browser import PortalBrowsers
    settings = load_settings()
    if not settings.portals:
        pytest.skip("BLOCKED: no portal is configured on this PC (Settings → Portals)")
    browsers = PortalBrowsers(settings.portals, settings.user_home, secrets=SecretBox())
    try:
        yield browsers.for_user(os.environ.get("WIZARD_LIVE_USER") or OWNER_ID)
    finally:
        browsers.shutdown()


def portal_of(browser: Any, portal_id: str) -> Any:
    found = next((p for p in browser.settings.portals if p.id == portal_id), None)
    if found is None:
        pytest.skip(f"BLOCKED: {portal_id} is not configured on this PC")
    return found


@pytest.mark.parametrize("portal_id", ASKED or ["asap"])
def test_the_reporting_application_becomes_ready_and_is_reused(browser: Any, portal_id: str) -> None:
    portal = portal_of(browser, portal_id)
    first = browser.ensure_reporting_ready(portal, operation="live check")
    print(f"\n{portal_id}: {first['state']} · " + " → ".join(f"{t['state']} ({t.get('why', '')})" for t in first.get("transitions", [])))
    assert first["state"] in ("reporting_session_ready", "portal_authenticated"), \
        f"{portal_id} came to {first['state']}: {first.get('said')}. A sign-in the person must give shows as portal_signed_out."
    assert not OPAQUE.search(json.dumps(first)), "the readiness record must hold no session material"
    again = browser.ensure_reporting_ready(portal, operation="live check, again")
    assert again["state"] == first["state"]
    assert len(again.get("transitions", [])) == len(first.get("transitions", [])), "a healthy session is reused, not started again"


@pytest.mark.skipif("asap" not in ASKED, reason="BLOCKED: ASAP was not asked for (WIZARD_LIVE_REPORTING=asap)")
def test_a_read_from_a_page_without_the_application_starts_it_first(browser: Any) -> None:
    """The failure of 14 December 2026: signed in, the browser on a page of ASAP that does not carry MicroStrategy's
    session, and a read of the menu. The request step leaves the browser on such a page."""
    portal = portal_of(browser, "asap")
    browser.execute(portal, [{"action": "request", "url": "/robots.txt",
                              "script": "return {status: R.status, length: R.text.length};"}], {})
    result = browser.execute(portal, [{"action": "evaluate", "script": "return {reports: (await W.mstr.reports()).length};"}], {})
    assert not result.get("stopped"), result.get("stopped")
    count = result["outputs"][-1]["value"]["reports"]
    print(f"\nasap: {count} report(s) in the person's menu · readiness {result.get('readiness', {}).get('state')} · "
          f"recovery {[(a['action'], a['outcome']) for a in result.get('recovery', [])]}")
    assert count > 0
    assert browser.readiness_state("asap")["state"] == "reporting_session_ready"


@pytest.mark.skipif("asap" not in ASKED, reason="BLOCKED: ASAP was not asked for (WIZARD_LIVE_REPORTING=asap)")
def test_whether_the_portal_serves_the_rest_layer_is_said_with_a_code(browser: Any) -> None:
    """Either the REST layer answers (its base path and how many projects the person sees) or it says, with a code, that
    this portal does not serve it. Both are an answer; which one it is decides what wizard-content's scripts may use."""
    portal = portal_of(browser, "asap")
    script = ("try { const base = await W.mstr.rest.base(); return {rest: true, path: new URL(base).pathname, "
              "projects: (await W.mstr.rest.projects()).length}; } catch (e) { return {rest: false, code: e.code || null}; }")
    result = browser.execute(portal, [{"action": "evaluate", "script": script}], {})
    value = result["outputs"][-1]["value"]
    print(f"\nasap REST layer: {value}")
    assert value["rest"] or value["code"], "a failure of the REST layer must carry a code"
