"""Whether a portal's reporting application is ready, apart from whether the portal is signed in.

Owner request (14 December 2026, docs/decisions/2026-12-14-reporting-sessions-and-execution-results.md). ASAP showed as
signed in and a read of it still failed with "the MicroStrategy reporting session is unavailable": the browser was on a
page of the portal that does not carry the reporting application's session (a light page a data request had opened, a
start page whose scripts had not finished, a page left by another portal's read). Being signed in to the portal is one
state; its reporting application being ready on the page is another, and nothing in Wizard looked at the second.

The states below are the ones Wizard tells apart. A platform's probe is one evaluate in the page, without a request:
what the page holds now. `verify` is one light authorized read (ASAP: the first level of the person's own menu). What
the readiness came to is kept per person (each person's PortalBrowser holds its own tracks) and never shared.

Session material never leaves the page: a probe reports that a session is there, never the token."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

BROWSER_UNAVAILABLE = "browser_unavailable"
SIGNED_OUT = "portal_signed_out"
AUTHENTICATING = "portal_authentication_in_progress"
AUTHENTICATED = "portal_authenticated"            # signed in; the reporting application not looked at or not on this page
INITIALIZING = "reporting_session_initializing"
READY = "reporting_session_ready"
EXPIRED = "reporting_session_expired"
ACCESS_DENIED = "report_access_denied"
SERVICE_UNAVAILABLE = "reporting_service_unavailable"
UNKNOWN = "unknown"
STATES = (BROWSER_UNAVAILABLE, SIGNED_OUT, AUTHENTICATING, AUTHENTICATED, INITIALIZING, READY, EXPIRED, ACCESS_DENIED,
          SERVICE_UNAVAILABLE, UNKNOWN)
SAID = {
    BROWSER_UNAVAILABLE: "Wizard's browser is not running", SIGNED_OUT: "the portal is signed out",
    AUTHENTICATING: "the portal is signing in", AUTHENTICATED: "the portal is signed in; its reporting application is "
    "not on this page", INITIALIZING: "the reporting application is starting", READY: "the reporting application is ready",
    EXPIRED: "the reporting session ended", ACCESS_DENIED: "the reporting application refused this person",
    SERVICE_UNAVAILABLE: "the reporting service does not answer", UNKNOWN: "not known",
}

# The reporting technology behind each portal: which probe and which light read apply.
MICROSTRATEGY, NEXACRO = "microstrategy", "nexacro"
PLATFORM = {"asap": MICROSTRATEGY, "gscm": NEXACRO}
PROBE = {MICROSTRATEGY: "return W.mstr.state();", NEXACRO: "return W.nexacro.state();"}
VERIFY = {MICROSTRATEGY: "return await W.mstr.verify();", NEXACRO: "return {ok: W.nexacro.state().session, by: 'client'};"}
# A platform whose application may be opened again from its start page when it is not on the page. GSCM's Nexacro
# client is never reloaded by Wizard (a reload takes minutes and loses the open reports): it is waited for.
MAY_OPEN_START = frozenset({MICROSTRATEGY})

READY_FOR_S = 240      # a verified readiness is trusted this long on the same page, so reads reuse it without a request
WAIT_S = 15            # how long an application that is starting is waited for before the steps run
RECOVER_WAIT_S = 25    # and after a read failed because it was not ready
MAX_TRANSITIONS = 12


@dataclass
class Track:
    """One portal's readiness for one person, with the last transitions for the record."""
    state: str = UNKNOWN
    at: float = 0.0
    verified_at: float = 0.0
    verified_by: str | None = None
    transitions: list[dict[str, Any]] = field(default_factory=list)
    # The portal's start page loaded, signed in, and never showed a session: later loads are not waited for in vain.
    no_session_on_start: bool = False

    def move(self, state: str, why: str = "") -> None:
        if state != self.state or why:
            self.transitions.append({"state": state, **({"why": why} if why else {}), "at": time.strftime("%H:%M:%S")})
            del self.transitions[:-MAX_TRANSITIONS]
        self.state, self.at = state, time.monotonic()

    def verified(self, by: str) -> None:
        self.verified_at, self.verified_by = time.monotonic(), by
        self.move(READY, f"checked with a light read ({by})")

    def healthy(self) -> bool:
        return self.state == READY and time.monotonic() - self.verified_at < READY_FOR_S

    def forget(self, why: str) -> None:
        """The readiness no longer holds: the browser closed, the sign-in ended, the page moved on."""
        self.verified_at = 0.0
        if self.state != UNKNOWN:
            self.move(UNKNOWN, why)

    def public(self) -> dict[str, Any]:
        return {"state": self.state, "said": SAID[self.state], "transitions": list(self.transitions[-6:]),
                **({"verified_by": self.verified_by} if self.verified_by and self.state == READY else {})}


def state_of_verdict(verdict: dict[str, Any] | None) -> str:
    """The readiness a light read's answer stands for."""
    if not isinstance(verdict, dict):
        return UNKNOWN
    if verdict.get("ok"):
        return READY
    code = str(verdict.get("code") or "")
    return {"SESSION_EXPIRED": EXPIRED, "AUTHENTICATION_REQUIRED": SIGNED_OUT, "ACCESS_DENIED": ACCESS_DENIED,
            "TRANSIENT_NETWORK_FAILURE": SERVICE_UNAVAILABLE, "TIMEOUT": SERVICE_UNAVAILABLE,
            "REPORTING_SESSION_UNAVAILABLE": INITIALIZING, "APPLICATION_NOT_READY": INITIALIZING}.get(code, UNKNOWN)
