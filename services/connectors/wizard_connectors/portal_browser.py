"""The person's Wizard browser: Google Chrome (or Edge) driven by Playwright, with its own profile, where Gemini's
portal scripts run in the background (headless) and the person signs in once in a visible window.

One PortalBrowser per person. Playwright's synchronous objects belong to the thread that made them, so each browser has
one thread that owns Playwright and runs every job in turn; tool calls hand it work and wait. The profile is Wizard's
own folder under the person's Wizard home, never their everyday Chrome profile. The profile
keeps the sign-in's lasting cookies like any browser does. Chrome drops session-only cookies when it closes, and most
portal and sign-in sessions are session-only, so the sign-in ended with its window (owner, 28 October 2026). Wizard
keeps those cookies of its own browser, protected by the secret store (DPAPI on Windows), and puts them back whenever the
browser starts, as Metronome's Flows keep their browser's sign-in (data_governance app/flow_browser_state.py).

While Gemini drives (headless) every request goes through HostPolicy and write_reason, every click through
click_refusal, downloads and service workers are off, and the data requests the page makes are kept so Gemini can call
them again itself. While the person signs in (headed) nothing is filtered: the hosts their sign-in goes through are
remembered so a later background session can renew it, and Gemini's steps wait until the window is closed. Wizard
opens no access request (owner, 13 November 2026, docs/decisions/2026-11-13-bdp-access-self-service.md): Gemini names
the tables the person needs and the person requests access themselves.

Staying signed in (owner, 14 December 2026, docs/decisions/2026-12-14-portal-sign-in-by-itself.md): Wizard asked for a
sign-in far too often, and for portals the question never read. Now it keeps a session alive while the portal is in use
(a GET of its start page every few minutes), gives single sign-on time to renew a session that ended (opening the
portal's start page and waiting for the redirects to come back) and reads again, and, only where the person chose it
in Settings → Portals, types their saved account into the sign-in form once. The account is kept in the secret store
(or read from two environment variables of the PC), typed by this code alone, never shown to Gemini, never logged, and
never typed a second time after the portal refused it. The person is asked to sign in only for a portal a read needed
and could not renew."""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from . import failures, portals, recovery, validation
from . import portal_readiness as readiness
from .portals import HostPolicy, Portal, PortalSettings

log = logging.getLogger("wizard.portals")

HELPERS = Path(__file__).with_name("portal_helpers.js").read_text(encoding="utf-8")
CAPTURE = Path(__file__).with_name("portal_capture.js").read_text(encoding="utf-8")
IDLE_CLOSE_S = 600          # a background browser nobody used for this long is closed
SIGN_IN_LIMIT_S = 20 * 60   # a sign-in window left open this long is closed
CALL_LIMIT_S = 170          # one tool call's steps together (under the Gemini CLI tool bridge's 180 s)
MAX_PAGES = 6
# A goto to the page a running Nexacro client is on is not sent: reloading restarts GSCM's whole client and its sign-in,
# a minute or more, and calls made while it starts fail (owner's run of 3 Nov 2026: eight minutes to open one report).
KEPT_PAGE = ("Not reloaded: the browser is already on this page and the portal's Nexacro client is running, so your next "
             "steps use it as it is. Reloading restarts the client and its sign-in (a minute or more); give reload: true "
             "only when the client is stuck.")
DATA_TYPES = ("xhr", "fetch", "document")
TEXT_TYPES = ("json", "xml", "text", "javascript", "csv", "x-www-form-urlencoded", "ssv")
MAX_CAPTURED = 60
# Text a sign-in page shows (Metronome's markers, data_governance app/flow_download_security.py), when no password field
# is visible yet (an account picker, a code prompt).
SIGN_IN_MARKERS = ("single sign on", "single sign-on", "please enter your password", "verification code", "session expired",
                   "sign in to continue", "login required")
# Chrome's network errors on a page load: the portal could not be reached, which is the network's or the portal's doing,
# never Gemini's steps (owner's run of 13 Nov 2026: Superset's ERR_CONNECTION_RESET ended the answer with an internal
# error). The first group drops a connection that was made, often for a moment on a VPN, so the load is sent once more;
# the second says the PC cannot reach the host at all (off the VPN, a proxy down), so it is not.
DROPPED = frozenset({"ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_ABORTED", "ERR_EMPTY_RESPONSE",
                     "ERR_NETWORK_CHANGED", "ERR_TIMED_OUT", "ERR_CONNECTION_TIMED_OUT", "ERR_SOCKET_NOT_CONNECTED",
                     "ERR_HTTP2_PROTOCOL_ERROR", "ERR_QUIC_PROTOCOL_ERROR", "ERR_SSL_PROTOCOL_ERROR"})
UNREACHABLE = DROPPED | {"ERR_CONNECTION_REFUSED", "ERR_CONNECTION_FAILED", "ERR_NAME_NOT_RESOLVED",
                         "ERR_NAME_RESOLUTION_FAILED", "ERR_ADDRESS_UNREACHABLE", "ERR_INTERNET_DISCONNECTED",
                         "ERR_PROXY_CONNECTION_FAILED", "ERR_TUNNEL_CONNECTION_FAILED", "ERR_NETWORK_ACCESS_DENIED"}
RETRY_AFTER_MS = 2000
# The browser itself is gone (the person closed Wizard's Chrome, it crashed): the next call starts it again.
GONE = ("has been closed", "Target closed", "browser has disconnected", "Browser closed", "Connection closed")
# Staying signed in (owner, 14 Dec 2026, docs/decisions/2026-12-14-portal-sign-in-by-itself.md).
SETTLE_S = 10          # how long single sign-on may take to bring a page back from the identity provider by itself
KEEP_ALIVE_S = 240     # how often a signed-in portal in use is touched, so it does not end the sign-in for inactivity
AUTO_SIGN_IN_S = 25    # how long the portal may take to let the saved account in
RENEW_BY_S = 60        # a read that ran longer than this before its sign-in ended is not run a second time in the call
HISTORY = 20           # sign-in events kept for Settings → Portals (what ended, what Wizard did about it)
# The account Wizard signs in with by itself, when the person set it on the PC instead of saving it in Settings. Read
# from the process environment only: never from a settings file, a company file or the PC's .env.
ENV_ACCOUNT = ("WIZARD_PORTAL_SIGN_IN_USER", "WIZARD_PORTAL_SIGN_IN_PASSWORD")
USER_FIELDS = "input[type=email]:visible, input[type=text]:visible, input[type=tel]:visible, input:not([type]):visible"
MASKED_FIELD = "input[type=password]:visible"
# Why the person still signs in now and then, in the words the page, Gemini and the docs use.
SIGN_IN_AGAIN = ("Wizard keeps your portal sign-in going while you use a portal and renews it by itself where the "
                 "portal's single sign-on allows. It asks you to sign in only when a read needed a portal and could "
                 "not get in: after a long break, or where the portal wants a code or an approval only you can give.")


class SecretStore(Protocol):
    """Where the sign-in's session cookies are kept: wizard_agent's SecretBox (DPAPI on Windows)."""

    def write(self, path: Path, value: str) -> None: ...

    def read(self, path: Path) -> str | None: ...


class PortalError(Exception):
    def __init__(self, code: str, message: str, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code, self.message = code, message
        # What Wizard did about it before raising, for the record: the reporting readiness, the recovery attempts, the
        # step that failed. Never session material.
        self.detail: dict[str, Any] = detail or {}


@dataclass
class Captured:
    method: str
    url: str
    resource: str
    body: str | None
    status: int | None = None
    content_type: str = ""
    size: int | None = None
    preview: str = ""
    response: Any = None


@dataclass
class CallLog:
    """What one tool call's steps did in the browser, for Gemini and the evidence."""
    requests: list[Captured] = field(default_factory=list)
    blocked: list[dict[str, str]] = field(default_factory=list)
    dialogs: list[str] = field(default_factory=list)
    console: list[str] = field(default_factory=list)


class PortalBrowser:
    def __init__(self, settings: PortalSettings, root: Path, launcher: Callable[..., Any] | None = None,
                 secrets: SecretStore | None = None, environ: Mapping[str, str] | None = None):
        self.settings = settings
        self._environ = os.environ if environ is None else environ
        self.root = root
        self.profile = root / settings.channel
        self.state_file = root / "sign-in.json"
        self.policy = HostPolicy(settings, set(self._state().get("learned_hosts", [])))
        self._launcher = launcher
        self._jobs: queue.Queue[tuple[Callable[[], Any], Future[Any]] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._pw: Any = None
        self._context: Any = None
        self._page: Any = None
        self._headed = False
        self._headed_since = 0.0
        self._window: str | None = None  # the visible window: "sign_in"
        self.show_windows = True  # tests run the person's windows headless
        self._last_used = time.monotonic()
        self._log: CallLog | None = None
        self._sign_in_hosts: set[str] = set()
        self._secrets = secrets
        self.session_file = root / "session.bin"
        self._session: list[dict[str, Any]] = self._load_session()
        self._seen: list[dict[str, Any]] | None = None  # the sign-in window's cookies, the last time Wizard looked
        # Whether each application is signed in, as Wizard last found it (a check, or Gemini's own read): page id ->
        # {state, at (time.monotonic()), checked_at, title, host, error, stale (found before the person last signed
        # in)}. Replaced whole, never changed in place.
        self._signed: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, int] = {}  # page id -> sign-in checks of it queued or running
        self._pending_lock = threading.Lock()
        # Staying signed in: the account the person saved (account_file, protected), when each portal was last read
        # (keep-alive touches only those), and the page the read-only guard lets a sign-in's own requests through for.
        self.account_file = root / "sign-in-account.bin"
        self._used: dict[str, float] = {}
        self._kept_alive = time.monotonic()
        self._renewing = False
        self._refused = ""  # why the saved account did not get in during the renewal in hand
        self._window_portals: list[str] | None = None  # the portals the open sign-in window is for (None: all)
        self._history: list[dict[str, str]] = [h for h in self._state().get("history", []) if isinstance(h, dict)][-HISTORY:]
        # Whether each portal's reporting application is ready, apart from its sign-in (portal_readiness.py): this
        # person's own, never shared. Forgotten when the browser closes or the sign-in ends.
        self._readiness: dict[str, readiness.Track] = {}
    # State without secrets: the hosts sign-in went through and when it last happened --------------------------------
    def _state(self) -> dict[str, Any]:
        try:
            value = json.loads(self.state_file.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self, **changes: Any) -> None:
        state = {**self._state(), **changes}
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(state, indent=2), encoding="utf-8")

    # The sign-in's session-only cookies, which Chrome drops when it closes ---------------------------------------------
    def _load_session(self) -> list[dict[str, Any]]:
        text = self._secrets.read(self.session_file) if self._secrets is not None else None
        try:
            cookies = json.loads(text) if text else []
        except ValueError:
            return []
        return [c for c in cookies if isinstance(c, dict)] if isinstance(cookies, list) else []

    def _keep_session(self, cookies: list[dict[str, Any]]) -> None:
        """Keep the session-only cookies the portals and the person's sign-in hosts receive (Chrome keeps the lasting
        ones in the profile itself)."""
        hosts = {host for portal in self.settings.portals for host in portal.hosts} | self.policy.learned

        def reaches(domain: str) -> bool:
            domain = domain.lstrip(".").lower()
            return self.policy.allowed(domain) or any(h == domain or h.endswith("." + domain) for h in hosts)

        kept = [c for c in cookies if float(c.get("expires", -1)) < 0 and reaches(str(c.get("domain") or ""))]
        if kept == self._session:
            return
        self._session = kept
        if self._secrets is not None:
            try:
                self._secrets.write(self.session_file, json.dumps(kept))
            except OSError as error:
                log.warning("portal browser: could not keep the sign-in: %s", error)

    def _note_session(self) -> None:
        """Note the browser's cookies as they are now: the sign-in window's are kept when the person closes it (the
        browser may be gone by then), the background browser's at once (a portal may renew its session)."""
        try:
            # Once its last window has closed, Chrome has already dropped them: what was noted before stays.
            if self._context is None or not self._context.pages:
                return
            cookies = self._context.cookies()
        except Exception:  # noqa: BLE001 - the browser has exited; what was noted stays
            return
        if self._headed:
            self._seen = cookies
        else:
            self._keep_session(cookies)

    def _restore_session(self, context: Any) -> None:
        if not self._session:
            return
        try:
            context.add_cookies(self._session)
            return
        except Exception as error:  # noqa: BLE001 - one cookie Chrome refuses must not cost the others
            log.warning("portal browser: the kept sign-in could not be restored at once (%s); one cookie at a time",
                        _first_line(error))
        refused = 0
        for cookie in self._session:
            try:
                context.add_cookies([cookie])
            except Exception:  # noqa: BLE001 - that one is lost; the portal it belongs to asks for a sign-in if it mattered
                refused += 1
        if refused:
            log.warning("portal browser: %d of %d kept sign-in cookies were refused by the browser", refused, len(self._session))

    # The browser thread ----------------------------------------------------------------------------------------------
    def run(self, job: Callable[[], Any], timeout: float = CALL_LIMIT_S) -> Any:
        """Run `job` on the browser thread and return its result (its exception is raised here)."""
        with self._start_lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name="wizard-portal-browser", daemon=True)
                self._thread.start()
        future: Future[Any] = Future()
        self._jobs.put((job, future))
        try:
            return future.result(timeout=timeout)
        except FutureTimeout:
            raise PortalError("browser_timeout", f"The browser did not finish within {int(timeout)} seconds. Split the "
                                                 "work into smaller steps or wait for a shorter condition.") from None

    def shutdown(self) -> None:
        if self._thread and self._thread.is_alive():
            self._jobs.put(None)
            self._thread.join(timeout=15)

    def _loop(self) -> None:
        while True:
            try:
                item = self._jobs.get(timeout=0.5)
            except queue.Empty:
                self._idle()
                continue
            if item is None:
                self._close()
                if self._pw is not None:
                    with contextlib.suppress(Exception):  # already gone
                        self._pw.stop()
                    self._pw = None
                return
            job, future = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(job())
            except BaseException as error:  # noqa: BLE001 - handed to the caller
                future.set_exception(error)
            finally:
                self._last_used = time.monotonic()
                self._note_session()

    def _idle(self) -> None:
        if self._context is None:
            return
        if self._headed:
            # The person's window: keep its events flowing, and finish when they close the window or forget it.
            try:
                pages = self._context.pages
                if not pages:
                    raise RuntimeError("closed")
                pages[0].wait_for_timeout(250)
            except Exception:  # noqa: BLE001 - the window was closed
                self._finish_window()
                return
            self._note_session()
            if time.monotonic() - self._headed_since > SIGN_IN_LIMIT_S:
                self._finish_window()
        elif self._in_use():
            self._keep_alive()  # the browser stays up while a portal is in use, or nothing could keep its session
        elif time.monotonic() - self._last_used > IDLE_CLOSE_S:
            self._close()

    def _in_use(self) -> list[tuple[Portal, str, str]]:
        """The signed-in applications of the portals a read used within the hours the person chose (Settings → Portals:
        Keep portals signed in), as (portal, page id, start address). Empty when that is switched off."""
        window = self.settings.keep_signed_in_h * 3600
        now = time.monotonic()
        return [(portal, page_id, url) for portal in self.settings.portals
                if window and now - self._used.get(portal.id, -1e12) < window
                for page_id, _, url in portal.pages if (self._signed.get(page_id) or {}).get("state") == "signed_in"]

    def _keep_alive(self) -> None:
        """Touch each portal in use with a GET of its start page, so the portal does not end the sign-in for
        inactivity between two questions. It reads only, follows no redirect (nothing outside the portal's own host is
        contacted) and judges nothing: a session that ended all the same is renewed by the next read."""
        now = time.monotonic()
        if now - self._kept_alive < KEEP_ALIVE_S or self._context is None:
            return
        self._kept_alive = now
        for portal, _, url in self._in_use():
            try:
                reply = self._context.request.get(url, timeout=15_000, max_redirects=0)
                reply.dispose()
            except Exception as error:  # noqa: BLE001 - off the VPN for a moment, or the browser going: the read finds out
                log.info("portal browser: keeping %s signed in: %s", portal.id, _first_line(error))
        self._note_session()

    def _close(self) -> None:
        if not self._headed:
            self._note_session()
        context, self._context, self._page = self._context, None, None
        for track in self._readiness.values():
            track.forget("Wizard's browser closed")
        if context is not None:
            with contextlib.suppress(Exception):  # the browser may already have exited
                context.close()

    def _playwright(self) -> Any:
        if self._pw is None:
            if self._launcher is not None:
                self._pw = self._launcher()
            else:
                try:
                    from playwright.sync_api import sync_playwright
                except ImportError:
                    raise PortalError("browser_unavailable", "Playwright is not installed in this Wizard. Update Wizard; "
                                                             "the desktop app includes it.") from None
                self._pw = sync_playwright().start()
        return self._pw

    def _launch(self, headed: bool) -> Any:
        self._close()
        self.profile.mkdir(parents=True, exist_ok=True)
        options: dict[str, Any] = {"headless": not (headed and self.show_windows), "accept_downloads": False,
                                   "service_workers": "block",
                                   "viewport": {"width": 1440, "height": 900}}
        if self.settings.executable:
            options["executable_path"] = self.settings.executable
        else:
            options["channel"] = self.settings.channel
        try:
            context = self._playwright().chromium.launch_persistent_context(str(self.profile), **options)
        except PortalError:
            raise
        except Exception as error:  # noqa: BLE001 - reported in words
            text = str(error)
            if "ProcessSingleton" in text or "already in use" in text or "SingletonLock" in text:
                raise PortalError("browser_busy", "Wizard's browser profile is open in another window. Close the Wizard "
                                                  "sign-in window and try again.") from None
            raise PortalError("browser_unavailable",
                              f"Could not start {portals.CHANNELS[self.settings.channel]} for Wizard: {text.splitlines()[0][:300]}. "
                              "Check that it is installed on this PC (Settings → Portals chooses Chrome or Edge).") from None
        context.set_default_timeout(30_000)
        self._restore_session(context)
        context.on("dialog", self._dialog)
        if headed:
            context.on("request", self._remember_sign_in_host)
        else:
            context.add_init_script(CAPTURE)
            context.route("**/*", self._route)
            if hasattr(context, "route_web_socket"):
                context.route_web_socket("**/*", self._route_socket)
            context.on("request", self._capture_request)
            context.on("response", self._capture_response)
            context.on("page", self._watch_page)
        self._context, self._headed = context, headed
        self._window = "sign_in" if headed else None
        for page in context.pages:
            self._watch_page(page)
        return context

    # Guards (headless only) ------------------------------------------------------------------------------------------
    def _route(self, route: Any) -> None:
        request = route.request
        url = request.url
        if url.startswith(("data:", "blob:", "about:")):
            route.continue_()
            return
        host = urlsplit(url).hostname
        reason = None
        if not self.policy.allowed(host):
            reason = f"{host} is not one of the portal hosts"
        else:
            try:
                body = request.post_data
            except Exception:  # noqa: BLE001 - binary body
                body = None
            reason = portals.write_reason(request.method, url, body)
            # Renewing a sign-in is not Gemini's step: single sign-on's own redirects and form posts pass, whatever
            # their address is called. Other hosts stay refused.
            if reason and self._renewing:
                reason = None
        if reason:
            if self._log is not None and len(self._log.blocked) < 40:
                self._log.blocked.append({"method": request.method, "url": portals.redact_url(url)[:300], "why": reason})
            log.info("portal browser refused %s %s: %s", request.method, portals.redact_url(url)[:200], reason)
            route.abort("blockedbyclient")
            return
        route.continue_()

    def _route_socket(self, socket: Any) -> None:
        if self.policy.allowed(urlsplit(socket.url).hostname):
            socket.connect_to_server()
        else:
            socket.close()

    def _dialog(self, dialog: Any) -> None:
        if self._log is not None:
            self._log.dialogs.append(f"{dialog.type}: {dialog.message[:300]}")
        with contextlib.suppress(Exception):  # already handled
            # Alerts are acknowledged; a confirmation ("Are you sure?") is always answered No.
            dialog.accept() if dialog.type in ("alert", "beforeunload") else dialog.dismiss()

    def _watch_page(self, page: Any) -> None:
        if not self._headed:
            page.on("console", lambda message: self._log.console.append(f"{message.type}: {message.text[:300]}")
                    if self._log is not None and message.type in ("error", "warning") and len(self._log.console) < 20
                    else None)
            self._page = page

    def _capture_request(self, request: Any) -> None:
        # A sign-in being renewed is not part of the read: its requests (the account's form among them) are not kept.
        if self._log is None or self._renewing or request.resource_type not in DATA_TYPES or len(self._log.requests) >= MAX_CAPTURED:
            return
        try:
            body = request.post_data
        except Exception:  # noqa: BLE001 - binary body
            body = "<binary>"
        self._log.requests.append(Captured(request.method, request.url, request.resource_type, body))

    def _capture_response(self, response: Any) -> None:
        if self._log is None:
            return
        request = response.request
        for item in reversed(self._log.requests):
            if item.url == request.url and item.method == request.method and item.status is None:
                item.status = response.status
                item.content_type = (response.headers.get("content-type") or "").split(";")[0]
                length = response.headers.get("content-length")
                item.size = int(length) if length and length.isdigit() else None
                item.response = response
                break

    def _remember_sign_in_host(self, request: Any) -> None:
        if request.resource_type == "document":
            host = urlsplit(request.url).hostname
            if host:
                self._sign_in_hosts.add(host.lower())

    # Sign-in -----------------------------------------------------------------------------------------------------------
    def begin_sign_in(self, portal_ids: Collection[str] | None = None) -> dict[str, Any]:
        """Open a visible window with one tab per portal (per application: the Big Data Portal's information catalog
        and Superset each get one) for the person to sign in. Only these portals when given (the ones a read needed);
        all of them from Settings. Wizard waits for them to close it."""
        chosen = [p for p in self.settings.portals if portal_ids is None or p.id in portal_ids] or list(self.settings.portals)

        def job() -> dict[str, Any]:
            context = self._launch(headed=True)
            self._headed_since = time.monotonic()
            self._sign_in_hosts = set()
            self._window_portals = [p.id for p in chosen]
            first = context.pages[0] if context.pages else context.new_page()
            addresses = [url for portal in chosen for _, _, url in portal.pages]
            for index, url in enumerate(addresses):
                page = first if index == 0 else context.new_page()
                with contextlib.suppress(Exception):  # the person sees the page and its error
                    page.goto(url, wait_until="commit", timeout=30_000)
            with contextlib.suppress(Exception):
                first.bring_to_front()
            return self.status_now()
        return self.run(job, timeout=90)

    def finish_sign_in(self) -> dict[str, Any]:
        """Done: close the person's sign-in window."""
        def job() -> dict[str, Any]:
            if self._headed:
                self._finish_window()
            return self.status_now()
        return self.run(job, timeout=60)

    def _finish_window(self) -> None:
        self._note_session()
        if self._window == "sign_in":
            hosts = {h for h in self._sign_in_hosts if "." in h and not h.replace(".", "").isdigit()}
            learned = sorted(self.policy.learned | hosts)[:50]
            self.policy.learned = set(learned)
            self._save_state(learned_hosts=learned, last_sign_in=time.strftime("%Y-%m-%dT%H:%M:%S"))
        if self._seen is not None:  # the sign-in outlives its window
            self._keep_session(self._seen)
            self._seen = None
        self._close()
        self._headed, self._window = False, None
        # What Wizard found before the person signed in no longer holds: the portals the window was for are checked
        # again at once, so the page (and the button at the top of the screen) shows whether the sign-in worked.
        opened, self._window_portals = self._window_portals, None
        chosen = [p for p in self.settings.portals if opened is None or p.id in opened]
        self._note("the person", "closed the sign-in window for " + ", ".join(p.name for p in chosen))
        self._queue_check(chosen)

    def status_now(self) -> dict[str, Any]:
        state = self._state()
        return {"browser": portals.CHANNELS[self.settings.channel], "signing_in": self._headed,
                "window": self._window if self._headed else None,
                "running": self._context is not None, "last_sign_in": state.get("last_sign_in"),
                "portals": [{"id": p.id, "name": p.name, "host": p.host,
                             **({"parts": [{"id": part.id, "name": part.label, "host": part.host} for part in p.parts]}
                                if p.parts else {})}
                            for p in self.settings.portals],
                "sign_in": self.sign_in_state(), "account": self.account_state(),
                "keep_signed_in_h": self.settings.keep_signed_in_h, "history": list(reversed(self._history))}

    def status(self) -> dict[str, Any]:
        return self.status_now()

    # Whether the person is still signed in: a check in code, never the model ------------------------------------------
    def sign_in_state(self, portal_ids: Collection[str] | None = None) -> dict[str, Any]:
        """Each application of these portals (all of them when None) as Wizard last found it: signed_in, signed_out
        (the portal showed a sign-in page), unreachable (it could not be loaded: off the VPN, the portal down; signing
        in does not help) or unknown (not read or checked since Wizard started). `needs_sign_in`: a read needed it and
        Wizard could not renew the sign-in by itself, so the person is asked; a portal that is merely signed out is
        not. `checking`: a check of it is queued or running (what it was found before still shows meanwhile)."""
        signed = self._signed
        found = []
        for portal in self.settings.portals:
            if portal_ids is not None and portal.id not in portal_ids:
                continue
            for page_id, name, _ in portal.pages:
                result = signed.get(page_id) or {}
                found.append({"id": page_id, "portal": portal.id, "name": name, "state": result.get("state", "unknown"),
                              "signed_in": result.get("state") == "signed_in", "checking": page_id in self._pending,
                              "needs_sign_in": result.get("state") == "signed_out" and bool(result.get("needed")),
                              **{key: result[key] for key in ("checked_at", "title", "host", "error", "why") if result.get(key)}})
        times = [r["checked_at"] for r in found if r.get("checked_at")]
        return {"portals": found, "checking": any(r["checking"] for r in found), "signing_in": self._headed,
                "needed": list(dict.fromkeys(r["portal"] for r in found if r["needs_sign_in"])),
                "checked_at": max(times) if times else None, "why": SIGN_IN_AGAIN}

    def _record(self, results: list[dict[str, Any]]) -> None:
        """Keep how each application stands. `needed` (a read could not get in) is set by a read alone and stays while
        the application is not found signed in: a check that still meets the sign-in page does not withdraw the ask."""
        stamp, at = time.strftime("%Y-%m-%dT%H:%M:%S"), time.monotonic()
        kept = dict(self._signed)
        for result in results:
            before = kept.get(result["id"]) or {}
            carried = {key: before[key] for key in ("needed", "why") if before.get(key) and result.get("state") != "signed_in"}
            kept[result["id"]] = {**carried,
                                  **{key: result[key] for key in ("state", "title", "host", "error", "needed", "why")
                                     if result.get(key)},
                                  "at": at, "checked_at": stamp}
        self._signed = kept

    def _read_was(self, portal: Portal, page: Any, signed_in: bool, why: str = "") -> None:
        """Gemini's own read of a portal says how its sign-in stands too: a read that ended on the portal marks it
        signed in; one that met a sign-in page Wizard could not get past marks it signed out and needed, which is the
        only thing that asks the person to sign in."""
        host = (urlsplit(getattr(page, "url", "") or "").hostname or "").lower()
        pages = [page_id for page_id, _, url in portal.pages if (urlsplit(url).hostname or "").lower() == host]
        if not pages and signed_in:
            return  # a read that ended elsewhere (an identity provider's page) says nothing of the portal's sign-in
        if not signed_in and portal.id in self._readiness:
            self._readiness[portal.id].forget("the portal's sign-in ended")
        self._record([{"id": page_id, "state": "signed_in" if signed_in else "signed_out", "host": host,
                       **({} if signed_in else {"needed": True, "why": why})}
                      for page_id in pages or [page_id for page_id, _, _ in portal.pages]])

    def _note(self, portal: str, what: str) -> None:
        """One line of the sign-in history Settings → Portals shows: what ended and what Wizard did about it."""
        self._history = [*self._history, {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "portal": portal, "what": what[:300]}][-HISTORY:]
        with contextlib.suppress(OSError):
            self._save_state(history=self._history)

    def _queue_check(self, chosen: Collection[Portal] | None = None) -> None:
        """A check of these portals (all when None), on the browser thread after what is queued, without waiting."""
        chosen = list(self.settings.portals if chosen is None else chosen)
        self._count_checks(chosen, 1)
        self._jobs.put((lambda: self._check_job(chosen), Future()))

    def _count_checks(self, chosen: Collection[Portal], change: int) -> None:
        with self._pending_lock:
            pending = dict(self._pending)
            for portal in chosen:
                for page_id, _, _ in portal.pages:
                    left = pending.get(page_id, 0) + change
                    if left > 0:
                        pending[page_id] = left
                    else:
                        pending.pop(page_id, None)
            self._pending = pending

    def check(self, portal_ids: Collection[str] | None = None) -> dict[str, Any]:
        """Open each portal (each application of one that has several; only these portals when given) in a tab of its
        own in the background and say whether it is signed in (the page stays on the portal's host and asks for no
        password). The tab closes again: the page Gemini works on is left as it is, so a running GSCM client is not
        restarted. The results are kept for sign_in_state."""
        chosen = [p for p in self.settings.portals if portal_ids is None or p.id in portal_ids]
        self._count_checks(chosen, 1)  # the job counts it down when it has run, even after this call stopped waiting
        return self.run(lambda: self._check_job(chosen), timeout=60 + 60 * sum(len(p.pages) for p in chosen))

    def _check_job(self, chosen: Collection[Portal]) -> dict[str, Any]:
        try:
            if self._headed:
                raise PortalError("signing_in", "Close Wizard's sign-in window first.")
            results = [self._check_page(portal, page_id, name, url)
                       for portal in chosen for page_id, name, url in portal.pages]
            self._record(results)
            return {"portals": results}
        finally:
            self._count_checks(chosen, -1)

    def _check_page(self, portal: Portal, page_id: str, name: str, url: str) -> dict[str, Any]:
        self._log = CallLog()
        tab, kept = None, None
        try:
            kept = self._ready_page()  # the browser is running (started again if it had closed)
            tab = self._context.new_page()
            self._renewing = True  # single sign-on may renew the session on the way: its own requests pass
            self._goto(tab, portal, url, timeout=45_000)
            tab.wait_for_timeout(500)
            if not _on_web(tab.url):
                return {"id": page_id, "portal": portal.id, "name": name, "signed_in": False, "state": "unreachable",
                        "error": f"{portal.name} did not load"}
            signed_in = not self._settle(tab, portal)
            return {"id": page_id, "portal": portal.id, "name": name, "signed_in": signed_in,
                    "state": "signed_in" if signed_in else "signed_out",
                    "title": (tab.title() or "")[:120], "host": urlsplit(tab.url).hostname or ""}
        except Exception as error:  # noqa: BLE001 - reported per portal
            message = error.message if isinstance(error, PortalError) else _first_line(error)
            return {"id": page_id, "portal": portal.id, "name": name, "signed_in": False, "state": "unreachable",
                    "error": message.split(". Your steps")[0][:200]}
        finally:
            self._log = None
            self._renewing = False
            if tab is not None:
                with contextlib.suppress(Exception):  # already closed
                    tab.close()
            with contextlib.suppress(Exception):  # the browser went while checking: the next call starts it again
                if kept is not None and not kept.is_closed():
                    self._page = kept

    def _signs_in(self, page: Any, portal: Portal) -> bool:
        """The page asks for a sign-in: it left the reachable hosts, it is an identity provider's page (a host the
        person's sign-in went through outside the portals' domains), or it shows a password field or sign-in text."""
        if not _on_web(page.url):  # a blank page, or Chrome's error page for a load that failed: no sign-in asked
            return False
        host = (urlsplit(page.url).hostname or "").lower()
        if host and not self.policy.allowed(host):
            return True
        if host and host in self.policy.learned and not self.policy.portal_domain(host):
            return True
        try:
            # As Metronome reads GSCM: a visible password field, two sign-in phrases, or one beside an email field (a
            # phrase alone in a portal's footer is not a sign-in page).
            return bool(page.evaluate(
                "markers => { const shown = s => [...document.querySelectorAll(s)].some(e => e.offsetParent !== null);"
                " const text = document.body ? document.body.innerText.slice(0, 5000).toLowerCase() : '';"
                " const found = markers.filter(m => text.includes(m)).length;"
                " return shown('input[type=password]') || found >= 2 || (found >= 1 && shown('input[type=email]')); }",
                list(SIGN_IN_MARKERS)))
        except Exception:  # noqa: BLE001 - navigating
            return False

    def _form_shown(self, page: Any) -> bool:
        """A sign-in field is in front of the person (a password, or an account field): nothing renews by itself."""
        try:
            return any(frame.locator(f"{MASKED_FIELD}, input[type=email]:visible").count() for frame in page.frames[:6])
        except Exception:  # noqa: BLE001 - navigating
            return False

    def _settle(self, page: Any, portal: Portal, wait_s: float = SETTLE_S) -> bool:
        """Whether the page still asks for a sign-in once single sign-on has had its time. A portal session that ended
        is often renewed without anyone: the portal sends the browser to the identity provider, which still knows the
        person, and back, in a few redirects. Looking once, a moment after the load, caught that half-way and called
        it signed out. So: not a sign-in page, it is signed in; a sign-in field seen twice, it asks; else wait for the
        redirects to end, up to `wait_s`."""
        deadline = time.monotonic() + wait_s
        shown = 0
        while self._signs_in(page, portal):
            shown = shown + 1 if self._form_shown(page) else 0
            if shown >= 2 or time.monotonic() >= deadline:
                return True
            with contextlib.suppress(Exception):  # the page went while waiting: the next look says
                page.wait_for_timeout(500)
        return False

    def _renew(self, page: Any, portal: Portal, url: str) -> str | None:
        """A read met a sign-in: get the sign-in back without the person. Opening the portal's start page lets single
        sign-on renew the session; where its form shows and the person saved an account, Wizard types it in, once.
        Returns how it was renewed, or None: the person has to sign in."""
        self._renewing, self._refused = True, ""
        try:
            self._goto(page, portal, url, timeout=45_000)
            if not self._settle(page, portal):
                self._note(portal.name, "the sign-in had ended; single sign-on renewed it")
                return "single sign-on renewed it"
            if self._auto_sign_in(page, portal):
                return "Wizard signed in with the account saved in Settings"
            return None
        finally:
            self._renewing = False

    def _may_type(self, url: str) -> bool:
        """Whether the saved account may be typed into a page at this address: an encrypted page (or this PC itself,
        for tests) on a portal's host, its company domain or a host the person's own sign-in went through before."""
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        local = host in ("127.0.0.1", "localhost", "::1")
        return (parts.scheme == "https" or (parts.scheme == "http" and local)) and self.policy.allowed(host)

    def _auto_sign_in(self, page: Any, portal: Portal) -> bool:
        """Type the person's saved account into the sign-in form on `page`, once, and say whether the portal let it in.
        This is code: Gemini never sees the form, the account or this step. After a portal refused the account it is
        not typed again until the person saves it anew, so a wrong password cannot lock their account."""
        account = self._account()
        if account is None:
            return False
        if account.get("paused"):
            return False
        if not self._may_type(page.url):
            self._note(portal.name, "the sign-in page is on a host Wizard does not type an account into "
                                    f"({urlsplit(page.url).hostname})")
            return False
        try:
            typed = self._type_account(page, account["username"], account["password"])
            asks = typed != "sent" or self._settle(page, portal, AUTO_SIGN_IN_S)
        except Exception as error:  # noqa: BLE001 - the page changed under the typing: counted as not signed in
            typed, asks = f"the sign-in page could not be filled ({type(error).__name__})", True
        if not asks:
            self._note(portal.name, "the sign-in had ended; Wizard signed in with the saved account")
            return True
        why = (typed if typed != "sent" else
               "the portal did not let the saved account in (a wrong password, or it wants a code or an approval "
               "only you can give)")
        self._refused = why
        self._pause_account(account, f"{portal.name}: {why}")
        self._note(portal.name, f"signing in with the saved account did not work: {why}. Wizard will not try it again "
                                "until you save the account again")
        return False

    def _type_account(self, page: Any, username: str, password: str) -> str:
        """Fill the form: the account name where a field for it is empty, then the password, then Enter. A form that
        asks for the name first (then the password on the next page) is followed once. Returns "sent", or why not."""
        named = False
        for _ in range(3):
            frame = next((f for f in page.frames[:6] if self._may_type(f.url)
                          and f.locator(f"{MASKED_FIELD}, {USER_FIELDS}").count()), None)
            if frame is None:
                return "the sign-in page shows no field to fill"
            secret, name = frame.locator(MASKED_FIELD), frame.locator(USER_FIELDS)
            if secret.count():
                if name.count() and not name.first.input_value():
                    name.first.fill(username)
                secret.first.fill(password)
                secret.first.press("Enter")
                return "sent"
            if named:
                return "the sign-in asked for something other than a password"
            name.first.fill(username)
            name.first.press("Enter")
            named = True
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not any(f.locator(MASKED_FIELD).count() for f in page.frames[:6]):
                page.wait_for_timeout(300)
        return "the sign-in asked for something other than a password"

    # The account Wizard signs in with by itself (opt-in) ----------------------------------------------------------------
    def _account_file(self) -> dict[str, Any]:
        text = self._secrets.read(self.account_file) if self._secrets is not None else None
        try:
            value = json.loads(text) if text else {}
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _mark(username: str, password: str) -> str:
        return hashlib.sha256(f"{username}\0{password}".encode()).hexdigest()

    def _account(self) -> dict[str, Any] | None:
        """The account to sign in with: the one saved in Settings → Portals, else the PC's two environment variables.
        `paused`: a portal refused this very account, so it is not typed again."""
        kept = self._account_file()
        if kept.get("username") and kept.get("password"):
            found: dict[str, Any] = {"username": str(kept["username"]), "password": str(kept["password"]),
                                     "source": "settings"}
        else:
            user, password = (self._environ.get(ENV_ACCOUNT[0]) or "").strip(), self._environ.get(ENV_ACCOUNT[1]) or ""
            if not (user and password):
                return None
            found = {"username": user, "password": password, "source": "environment"}
        failed = kept.get("failed") if isinstance(kept.get("failed"), dict) else None
        if failed and failed.get("mark") == self._mark(found["username"], found["password"]):
            found["paused"] = {"at": failed.get("at"), "why": failed.get("why")}
        return found

    def _pause_account(self, account: dict[str, Any], why: str) -> None:
        """Remember, in the protected file, that this account was refused: it is not typed again as it is."""
        if self._secrets is None:
            return
        kept = self._account_file()
        kept["failed"] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "why": why[:300],
                          "mark": self._mark(account["username"], account["password"])}
        with contextlib.suppress(OSError):
            self._secrets.write(self.account_file, json.dumps(kept))

    def account_state(self) -> dict[str, Any]:
        """What Settings → Portals shows of the account: whether one is set, its name and where it comes from, and
        whether a portal refused it. Never the password."""
        account = self._account()
        return {"can_save": self._secrets is not None,
                # Windows' own protection (DPAPI). Elsewhere (a developer's machine) the store is a file only this
                # account can read, and the page says so instead of calling it protected.
                "protected": getattr(self._secrets, "kind", None) == "dpapi",
                "on": account is not None and not account.get("paused"),
                "username": account["username"] if account else None, "source": account["source"] if account else None,
                "paused": account.get("paused") if account else None,
                "environment": list(ENV_ACCOUNT)}

    def set_account(self, username: str, password: str) -> dict[str, Any]:
        """Save the account Wizard signs in with (the person's choice, in Settings → Portals), in the secret store."""
        username = username.strip()
        if self._secrets is None:
            raise PortalError("no_secret_store", "This Wizard has no protected store for a sign-in account.")
        if not username or not password or len(username) > 200 or len(password) > 500 or any(ord(c) < 32 for c in username + password):
            raise PortalError("invalid_account", "Give the user name and the password you sign in to the portals with.")
        self._secrets.write(self.account_file, json.dumps({"username": username, "password": password}))
        self._note("the person", "saved the account Wizard signs in with")
        return self.account_state()

    def clear_account(self) -> dict[str, Any]:
        """Forget the saved account: Wizard asks the person to sign in again when single sign-on cannot renew."""
        with contextlib.suppress(OSError):
            self.account_file.unlink(missing_ok=True)
        self._note("the person", "removed the saved account")
        return self.account_state()

    # The reporting application's readiness (portal_readiness.py) -------------------------------------------------------
    def _track(self, portal: Portal) -> readiness.Track:
        return self._readiness.setdefault(portal.id, readiness.Track())

    def readiness_state(self, portal_id: str) -> dict[str, Any]:
        """What Wizard last found of a portal's reporting application, without touching the browser."""
        track = self._readiness.get(portal_id)
        return track.public() if track is not None else readiness.Track().public()

    def _on_portal(self, page: Any, portal: Portal) -> bool:
        return (urlsplit(getattr(page, "url", "") or "").hostname or "").lower() in portal.hosts

    def _probe(self, page: Any, platform: str) -> dict[str, Any] | None:
        """What the page holds of the reporting application now, without a request; None while it cannot be asked (it
        is navigating, or the frame was replaced)."""
        try:
            value = page.main_frame.evaluate(_script(readiness.PROBE[platform], {}, 10_000))
        except Exception:  # noqa: BLE001 - navigating, a frame replaced, a page of another origin
            return None
        return value if isinstance(value, dict) else None

    def _await_app(self, page: Any, portal: Portal, platform: str, wait_s: float, expect: bool = False,
                   start: bool = False) -> dict[str, Any] | None:
        """Wait for a reporting application that is on its way: while the page loads, while a Nexacro client starts,
        and on the portal's own start page until its session shows (its scripts may finish after the page has loaded).
        `start`: this load was of the start page, wherever the portal then led the browser. Returns at once on any
        other page, on a sign-in, and as soon as the session is there. A start page that never showed a session is
        remembered, so later loads of it are waited for only briefly, unless a recovery expects the application
        (`expect`)."""
        track = self._track(portal)
        if track.no_session_on_start and not expect:
            wait_s = min(wait_s, 3)
        deadline = time.monotonic() + wait_s
        while True:
            probe = self._probe(page, platform)
            if probe is not None and (probe.get("session") or probe.get("stage") == "sign_in"):
                if probe.get("session"):
                    track.no_session_on_start = False
                return probe
            if self._signs_in(page, portal):
                return probe
            at_start = platform in readiness.MAY_OPEN_START and (start or _is_start(getattr(page, "url", "") or "", portal))
            on_its_way = probe is None or probe.get("stage") in ("loading", "starting", "menu_loading") or at_start
            if not on_its_way:
                return probe
            if time.monotonic() >= deadline:
                if at_start and probe is not None and probe.get("stage") == "elsewhere":
                    track.no_session_on_start = True
                return probe
            with contextlib.suppress(Exception):
                page.wait_for_timeout(300)

    def _ensure_ready(self, page: Any, portal: Portal, *, navigate: bool = True, force: bool = False,
                      wait_s: float = readiness.WAIT_S) -> dict[str, Any]:
        """The portal's reporting application ready for a read, or the state that says why not. A readiness checked a
        moment ago on this same page is reused and nothing is sent. Otherwise: a sign-in page is the sign-in's business
        (signed out); an application that is starting is waited for; one that is not on the page at all is opened the
        portal's own way, from its start page (never for a Nexacro client, which is not reloaded); then one light
        authorized read checks the session. A session the check finds expired gets the start page once more, so the
        portal issues a new one through its own sign-on. Nothing here signs in, and nothing asks the person."""
        platform = readiness.PLATFORM.get(portal.id)
        track = self._track(portal)
        if platform is None:
            return track.public()
        opened = False
        for _ in (1, 2):
            probe = self._probe(page, platform)
            session = bool(probe and probe.get("session"))
            checked = probe.get("verified_ms_ago") if probe else None
            if session and not force and track.healthy() and (
                    platform == readiness.NEXACRO or (isinstance(checked, int | float) and checked < readiness.READY_FOR_S * 1000)):
                return {**track.public(), "reused": True}
            if (probe is not None and probe.get("stage") == "sign_in") or self._signs_in(page, portal):
                if self._settle(page, portal, 4):
                    track.move(readiness.SIGNED_OUT, "the portal shows its sign-in page")
                    return track.public()
                continue  # single sign-on brought the portal back: look again
            if not session or force:
                here = self._on_portal(page, portal)
                shell = bool(probe and (probe.get("content_frame") or probe.get("stage") in ("loading", "starting", "menu_loading")))
                if navigate and not opened and platform in readiness.MAY_OPEN_START and (force or not here or not shell):
                    opened, force = True, False
                    track.move(readiness.INITIALIZING, "the reporting application was not on the page: opened the portal's "
                                                       "start page")
                    self._goto(page, portal, portal.url, timeout=60_000)
                elif track.state != readiness.INITIALIZING:
                    track.move(readiness.INITIALIZING, "waiting for the reporting application")
                probe = self._await_app(page, portal, platform, wait_s, expect=opened, start=opened)
                if self._signs_in(page, portal):
                    if self._settle(page, portal):
                        track.move(readiness.SIGNED_OUT, "the portal asked for a sign-in")
                        return track.public()
                    probe = self._await_app(page, portal, platform, wait_s, expect=opened, start=opened)
                if not (probe and probe.get("session")):
                    track.move(readiness.AUTHENTICATED if self._on_portal(page, portal) else readiness.UNKNOWN,
                               f"the reporting application did not start within {int(wait_s)} s")
                    return track.public()
            try:
                verdict = page.main_frame.evaluate(_script(readiness.VERIFY[platform], {}, 20_000))
            except Exception as error:  # noqa: BLE001 - the page went while it was checked
                track.move(readiness.UNKNOWN, f"the check did not finish: {_first_line(error)[:120]}")
                return track.public()
            state = readiness.state_of_verdict(verdict)
            if state == readiness.READY:
                track.verified(str(verdict.get("by") or "a light read"))
                return track.public()
            said = portals.scrub(str((verdict or {}).get("said") or ""))[:160]
            if state == readiness.EXPIRED and navigate and not opened and platform in readiness.MAY_OPEN_START:
                track.move(readiness.EXPIRED, said)
                force = True  # the page's session is stale: the start page once more, for a new one
                continue
            track.move(state, said)
            return track.public()
        return track.public()

    def ensure_reporting_ready(self, portal: Portal, operation: str = "read", target: str | None = None,
                               timeout: float | None = None) -> dict[str, Any]:
        """The portal's reporting application made ready in the person's own Wizard browser, as one job: the state it
        came to and the transitions on the way. Used before a read by execute itself; callable on its own (a
        diagnostic, a test). `operation` and `target` are for the record."""
        def job() -> dict[str, Any]:
            self._used[portal.id] = time.monotonic()
            page = self._ready_page()
            if not _on_web(page.url):
                self._goto(page, portal, portal.url, timeout=60_000)
            found = self._ensure_ready(page, portal, wait_s=min(timeout or readiness.WAIT_S, 60))
            return {**found, "portal": portal.id, "operation": operation, **({"target": target} if target else {})}
        return self.run(job)

    # Gemini's steps ----------------------------------------------------------------------------------------------------
    def _ready_page(self) -> Any:
        if self._headed:
            raise PortalError("signing_in", "The person is signing in to the portals in Wizard's browser window. Ask them "
                                            "to finish and close that window, then try again.")
        for attempt in (1, 2):
            if self._context is None:
                self._launch(headed=False)
            try:
                pages = [p for p in self._context.pages if not p.is_closed()]
                if self._page is None or self._page.is_closed():
                    self._page = pages[-1] if pages else self._context.new_page()
                for extra in pages[:-MAX_PAGES]:
                    if extra is not self._page:
                        extra.close()
                return self._page
            except Exception as error:  # noqa: BLE001 - the browser closed or crashed since the last call
                if attempt == 2 or not _gone(error):
                    raise
                log.warning("portal browser: the browser had gone (%s); starting it again", _first_line(error))
                self._close()
        raise AssertionError("unreachable")

    def execute(self, portal: Portal, steps: list[dict[str, Any]], params: dict[str, Any]) -> dict[str, Any]:
        """Run Gemini's steps on the browser thread; see portal_tools.Step for what each step does. A read that meets
        a sign-in is renewed by Wizard where it can be (_renew) and run once more; `recovered` in the result says so.
        Only a sign-in Wizard could not renew raises sign_in_required, and marks the portal as needing the person.

        Before the steps, and after a step loads a page of the portal, the portal's reporting application is made ready
        (_ensure_ready, _await_app): signed in is not ready. A read that still failed because the application was not
        ready is recovered once within the call (recovery.py): the application is waited for or opened the portal's own
        way, checked with a light read, and the steps run again from the first, unless a step before the failed one
        already acted on the portal (a report is never started twice). The result says what happened: `steps`
        (completed, failed), `readiness`, `recovery`."""
        platform = readiness.PLATFORM.get(portal.id)

        def attempt(page: Any, started: float) -> tuple[list[dict[str, Any]], PortalError | None, Any, int | None, int]:
            assert self._log is not None
            outputs: list[dict[str, Any]] = []
            stopped: PortalError | None = None
            failed: int | None = None
            completed = 0
            # A new page, or the error page a load that failed left behind: the portal's start page first.
            if not _on_web(page.url) and steps and steps[0].get("action") not in ("goto", "request"):
                self._goto(page, portal, portal.url, timeout=60_000)
            first = steps[0].get("action") if steps else None
            if platform is not None and first not in (None, "goto", "use_page", "back") and not (
                    platform == readiness.NEXACRO and first == "request"):
                found = self._ensure_ready(page, portal)
                page = self._page or page
                if found["state"] == readiness.EXPIRED:
                    return outputs, PortalError("session_needed", f"{portal.name}'s reporting session ended and its start "
                                                                  "page did not issue a new one."), page, 1, 0
                if found["state"] == readiness.ACCESS_DENIED:
                    return outputs, PortalError("access_denied", f"{portal.name}'s reporting application refused this "
                                                                 "person's own menu: they have no access to it. "
                                                                 "Signing in again does not change that."), page, 1, 0
            for index, step in enumerate(steps):
                if time.monotonic() - started > CALL_LIMIT_S - 20:
                    stopped = PortalError("browser_timeout", f"Stopped before step {index + 1}: the steps took too long.")
                    failed = index + 1
                    break
                page = self._page or page
                refused_before = len(self._log.blocked)
                try:
                    result = self._step(page, portal, step, params)
                    fault = _not_ready(result.get("value")) if result is not None and step.get("action") in (
                        "evaluate", "request") else None
                    if fault is not None:  # the step answered, and what it answered says the application was not ready
                        raise PortalError("app_not_ready" if fault.code == failures.APPLICATION_NOT_READY
                                          else "reporting_not_ready", f"[{fault.code}] it returned: {fault.said}")
                except PortalError as error:
                    stopped = PortalError(error.code, f"Step {index + 1} ({step.get('action')}): {error.message}")
                    failed = index + 1
                    break
                except Exception as error:  # noqa: BLE001 - Playwright's own errors, in words
                    refused = self._log.blocked[refused_before:]
                    code = "request_refused" if refused else "step_failed"
                    stopped = PortalError(code, f"Step {index + 1} ({step.get('action')}) failed: {_first_line(error)}.")
                    failed = index + 1
                    break
                completed += 1
                if result is not None:
                    outputs.append({"step": index + 1, "action": step.get("action"),
                                    "name": step.get("save_as") or None, **result})
                if platform is not None and step.get("action") == "goto" and not (result or {}).get("kept"):
                    page = self._page or page
                    if self._on_portal(page, portal):  # the application may finish starting after the page has loaded
                        self._await_app(page, portal, platform, readiness.WAIT_S, start=_is_start(
                            _address(portal, str(step.get("url") or ""), page.url), portal))
            return outputs, stopped, self._page or page, failed, completed

        def job() -> dict[str, Any]:
            self._log = CallLog()
            started = time.monotonic()
            self._used[portal.id] = started
            recovered = None
            recover = recovery.Recovery(recovery.Budget(attempts=2, seconds=RENEW_BY_S), started=started)

            def detail(failed: int | None = None, completed: int = 0) -> dict[str, Any]:
                return {"steps": {"total": len(steps), "completed": completed, **({"failed": failed} if failed else {})},
                        **({"readiness": self.readiness_state(portal.id)} if platform is not None else {}),
                        **({"recovery": recover.public()} if recover.attempts else {})}
            try:
                outputs, stopped, page, failed, completed = attempt(self._ready_page(), started)
                needs_session = stopped is not None and stopped.code == "session_needed"
                if needs_session or self._signs_in(page, portal):  # the read met a sign-in: its steps did not read
                    late = time.monotonic() - started > RENEW_BY_S
                    if needs_session or self._settle(page, portal):
                        recovered = self._renew(page, portal, self._start_for(portal, steps, page))
                        recover.record(failures.SESSION_EXPIRED, recovery.RENEW,
                                       recovery.DONE if recovered else recovery.UNCHANGED, recovered or "")
                    else:  # single sign-on was already on its way back while the steps ran
                        recovered = "single sign-on renewed it"
                        self._note(portal.name, "the sign-in had ended; single sign-on renewed it")
                        recover.record(failures.SESSION_EXPIRED, recovery.RENEW, recovery.DONE, recovered)
                    if recovered is None:
                        why = self._why_not_renewed()
                        self._read_was(portal, page, signed_in=False, why=why)
                        self._note(portal.name, f"a read needed it and its sign-in had ended; {why}")
                        raise PortalError("sign_in_required", _ask_person(portal, why), detail(failed, completed))
                    if late:  # the steps already took most of the call: the next call reads, signed in
                        self._read_was(portal, self._page or page, signed_in=True)
                        raise PortalError("session_renewed",
                                          f"{portal.name}'s sign-in had ended during this read; {recovered}. Nothing was "
                                          "read in this call: send the same call once more.", detail(failed, completed))
                    self._log = CallLog()  # what the steps did before the sign-in came back is not the read's log
                    outputs, stopped, page, failed, completed = attempt(self._page or page, started)
                    if self._settle(page, portal, 3):
                        why = "it was renewed, and the portal asked again during the read"
                        self._read_was(portal, page, signed_in=False, why=why)
                        self._note(portal.name, f"a read needed it; {why}")
                        raise PortalError("sign_in_required", _ask_person(portal, why), detail(failed, completed))
                    recovered = (f"{portal.name}'s sign-in had ended: {recovered}, and the steps ran again from the "
                                 "first. This result is the second run's.")
                # The portal is signed in and the read failed because its reporting application was not ready: that is
                # Wizard's to put right, not the person's and not a reason to leave the portal.
                while stopped is not None and platform is not None and failed is not None:
                    code = failures.code_of(stopped.code, stopped.message)
                    if code not in (failures.APPLICATION_NOT_READY, failures.REPORTING_SESSION_UNAVAILABLE):
                        break
                    if any(step.get("action") not in SAFE_TO_REPEAT for step in steps[:failed - 1]):
                        break  # a step before it acted on the portal: running it twice could start a report twice
                    if not recover.run(code, _Strategy(self, self._page or page, portal, platform)):
                        break
                    self._log = CallLog()
                    outputs, stopped, page, failed, completed = attempt(self._page or page, started)
                    if stopped is None or failures.code_of(stopped.code, stopped.message) != code:
                        said = "it was waited for" if recover.attempts[-1]["action"] == recovery.WAIT else \
                            "Wizard opened the portal's start page and checked it with a light read"
                        recovered = (f"{portal.name} was signed in and its reporting application was not ready: {said}, "
                                     "and the steps ran again from the first. This result is the second run's.")
                self._read_was(portal, page, signed_in=True)
                if stopped is not None and not outputs:
                    stopped.detail = detail(failed, completed)
                    if failures.code_of(stopped.code, stopped.message) in (
                            failures.APPLICATION_NOT_READY, failures.REPORTING_SESSION_UNAVAILABLE) and platform is not None:
                        stopped.message += (f" {portal.name} is signed in: this is its reporting application, which "
                                            f"{readiness.SAID[self._track(portal).state]}"
                                            + (", after Wizard tried to start it" if recover.attempts else "")
                                            + ". It is not a sign-in problem: do not ask the person to sign in.")
                    raise stopped
                result = {"outputs": outputs, **self._page_state(page), "log": self._finish_log(), **detail(failed, completed)}
                if recovered:
                    result["recovered"] = recovered
                if stopped is not None:
                    result["stopped"] = {"code": stopped.code, "message": stopped.message,
                                         "note": "The steps before this one ran; their results are above."}
                return result
            except PortalError as error:
                error.message += self._log_note()
                if not error.detail:
                    error.detail = detail()
                raise
            except Exception as error:  # noqa: BLE001 - the browser failed outside a step: Gemini reads it, the run goes on
                log.warning("portal browser: %s failed outside a step: %s", portal.id, _first_line(error))
                if _gone(error):
                    self._close()
                raise PortalError("browser_failed", (
                    f"Wizard's browser failed while reading {portal.name}: {_first_line(error)}. Nothing was read in this "
                    "call. It can be sent once more (Wizard starts its browser again if it closed); if it fails again, "
                    f"answer with what the other sources read and say that {portal.name} could not be read."
                    ) + self._log_note(), detail()) from None
            finally:
                self._log = None
        return self.run(job)

    def _start_for(self, portal: Portal, steps: list[dict[str, Any]], page: Any) -> str:
        """The start page of the portal application the steps read (the Big Data Portal has two): the one whose host
        the first address among the steps names, else the portal's own."""
        for step in steps:
            if step.get("url"):
                host = (urlsplit(_address(portal, str(step["url"]), getattr(page, "url", "") or "")).hostname or "").lower()
                found = next((url for _, _, url in portal.pages if (urlsplit(url).hostname or "").lower() == host), None)
                if found:
                    return found
                break
        return portal.url

    def _why_not_renewed(self) -> str:
        account = self._account()
        if self._refused:
            return f"single sign-on showed its sign-in form, and {self._refused}; Wizard does not type that account again"
        if account is None:
            return "single sign-on showed its sign-in form, and no account is saved for Wizard to sign in with"
        if account.get("paused"):
            return ("single sign-on showed its sign-in form, and the saved account is not used since a portal refused "
                    f"it on {str(account['paused'].get('at') or '')[:10]}")
        return "single sign-on showed its sign-in form, on a page Wizard does not type the saved account into"

    def _goto(self, page: Any, portal: Portal, url: str, wait_until: str = "domcontentloaded", timeout: int = 45_000) -> Any:
        """page.goto, sent once more a moment later when the connection dropped (a page load only reads). A portal that
        stays out of reach is a PortalError in words for Gemini (`portal_unreachable`), never an exception that ends
        the run."""
        for attempt in (1, 2):
            try:
                return page.goto(url, wait_until=wait_until, timeout=timeout)
            except Exception as error:  # noqa: BLE001 - Playwright's own error: a network failure is said in words
                found = re.search(r"net::(ERR_[A-Z0-9_]+)", str(error))
                code = found.group(1) if found else ""
                if code not in UNREACHABLE:
                    raise
                if attempt == 1 and code in DROPPED:
                    log.info("portal browser: %s dropped the connection (%s); loading it once more", portal.id, code)
                    page.wait_for_timeout(RETRY_AFTER_MS)
                    continue
                raise PortalError("portal_unreachable", _unreachable(portal, url, code, retried=attempt == 2)) from None
        raise AssertionError("unreachable")

    def _page_state(self, page: Any) -> dict[str, Any]:
        try:
            title = page.title()
        except Exception:  # noqa: BLE001 - navigating
            title = ""
        frames = [{"name": f.name, "url": portals.redact_url(f.url)[:200]} for f in page.frames[1:12] if f.url
                  not in ("", "about:blank")]
        return {"page": {"url": portals.redact_url(page.url)[:300], "title": title[:200], "frames": frames}}

    def _finish_log(self) -> dict[str, Any]:
        assert self._log is not None
        shown = []
        for item in [r for r in self._log.requests if r.resource != "document" or r.method != "GET"][-40:]:
            preview = ""
            if item.response is not None and any(t in item.content_type for t in TEXT_TYPES):
                try:
                    preview = portals.redact_text(item.response.text(), 800)
                except Exception:  # noqa: BLE001 - body no longer available
                    preview = "(body not available)"
            shown.append({"method": item.method, "url": portals.redact_url(item.url)[:400], "type": item.resource,
                          "status": item.status, "content_type": item.content_type, "size": item.size,
                          "body": portals.redact_text(item.body, 200_000) if item.body else None, "response": preview})
        return {"requests": shown, "blocked": self._log.blocked[-20:], "dialogs": self._log.dialogs[-10:],
                "console_errors": self._log.console[-10:]}

    def _log_note(self) -> str:
        if self._log is None:
            return ""
        notes = []
        if self._log.blocked:
            notes.append("Refused by Wizard's read-only rules: " + "; ".join(
                f"{b['method']} {b['url'][:120]} ({b['why']})" for b in self._log.blocked[-5:]))
        if self._log.dialogs:
            notes.append("Dialogs: " + " | ".join(self._log.dialogs[-3:]))
        return (" " + " ".join(notes)) if notes else ""

    def _frame(self, page: Any, name: str | None) -> Any:
        if not name:
            return page.main_frame
        for frame in page.frames:
            if frame.name == name:
                return frame
        for frame in page.frames:
            if name in frame.url:
                return frame
        names = [f.name or portals.redact_url(f.url)[:80] for f in page.frames[1:12]]
        raise PortalError("frame_not_found", f"No frame named or addressed '{name}'. Frames now: {', '.join(names) or 'none'}.")

    def _locator(self, page: Any, step: dict[str, Any]) -> Any:
        frame = self._frame(page, step.get("frame"))
        if step.get("selector"):
            locator = frame.locator(step["selector"])
        elif step.get("role"):
            locator = frame.get_by_role(step["role"], name=step.get("name"), exact=True) if step.get("name") \
                else frame.get_by_role(step["role"])
        elif step.get("text"):
            locator = frame.get_by_text(step["text"], exact=True)
        else:
            raise PortalError("invalid_step", "Name the element with selector, role (+ name) or text.")
        count = locator.count()
        if count == 0:
            locator.first.wait_for(state="attached", timeout=step.get("timeout_ms") or 30_000)
            count = locator.count()
        index = step.get("nth") or 0
        if index >= count:
            raise PortalError("element_not_found", f"Only {count} element(s) match; nth {index} does not exist.")
        return locator.nth(index), count

    def _step(self, page: Any, portal: Portal, step: dict[str, Any], params: dict[str, Any]) -> dict[str, Any] | None:
        action = step["action"]
        timeout = step.get("timeout_ms") or 30_000
        if action == "goto":
            target = _address(portal, step["url"], page.url)
            if not self.policy.allowed(urlsplit(target).hostname):
                raise PortalError("host_not_allowed", f"{urlsplit(target).hostname} is not a portal address.")
            if not step.get("reload") and _same_page(target, page.url, portal) and _client_running(page):
                return {"status": None, "url": portals.redact_url(page.url)[:300], "kept": KEPT_PAGE}
            response = self._goto(page, portal, target, timeout=max(timeout, 45_000))
            return {"status": response.status if response else None, "url": portals.redact_url(page.url)[:300]}
        if action == "back":
            page.go_back(wait_until="domcontentloaded", timeout=timeout)
            return None
        if action == "use_page":
            pages = [p for p in self._context.pages if not p.is_closed()]
            index = step.get("nth") or 0
            if index >= len(pages):
                raise PortalError("page_not_found", f"{len(pages)} page(s) are open.")
            self._page = pages[index]
            self._page.bring_to_front()
            return {"pages": [portals.redact_url(p.url)[:200] for p in pages]}
        targeted = bool(step.get("selector") or step.get("role") or step.get("text"))
        if action in ("click", "fill", "select") or (action == "press" and targeted):
            element, count = self._locator(page, step)
            if action == "click":
                descriptor = element.evaluate(
                    "el => { const own = el.closest('[id]'); return {text: (el.innerText || el.textContent || '').slice(0, 200),"
                    " aria: el.getAttribute('aria-label'), title: el.getAttribute('title'), value: el.value,"
                    " name: el.getAttribute('name'), alt: el.getAttribute('alt'), id: el.id || (own && own.id) || ''} }")
                refusal = portals.click_refusal(descriptor, portal.id)
                if refusal:
                    raise PortalError("click_refused", f"Wizard does not click this control because {refusal}: portal "
                                                       "scripts only read.")
                element.click(timeout=timeout)
            elif action == "fill":
                element.fill(str(step.get("value") or ""), timeout=timeout)
            elif action == "select":
                element.select_option(str(step.get("value") or ""), timeout=timeout)
            else:
                element.press(str(step.get("value") or "Enter"), timeout=timeout)
            return {"matched": count} if count > 1 else None
        if action == "press":
            page.keyboard.press(str(step.get("value") or "Enter"))
            return None
        if action == "wait":
            if step.get("selector") or step.get("text") or step.get("role"):
                element, _ = self._locator(page, step)
                element.wait_for(state=step.get("value") or "visible", timeout=timeout)
            elif step.get("value") in ("load", "domcontentloaded", "networkidle"):
                page.wait_for_load_state(step["value"], timeout=timeout)
            else:
                page.wait_for_timeout(min(timeout, 30_000))
            return None
        if action == "evaluate":
            frame = self._frame(page, step.get("frame"))
            value = frame.evaluate(_script(step["script"], params, timeout))
            return {"value": value}
        if action == "request":
            return self._send(page, portal, step, params, timeout)
        if action == "read_table":
            frame = self._frame(page, step.get("frame"))
            target = step.get("selector") or (f"text={step['text']}" if step.get("text") else "table")
            value = frame.evaluate(_script("return W.readTable(P.__target, P.__nth);",
                                           {**params, "__target": target, "__nth": step.get("nth") or 0}, timeout))
            return {"value": value}
        if action == "look":
            looks = []
            for frame in page.frames[:10]:
                if frame.url in ("", "about:blank") and frame is not page.main_frame:
                    continue
                try:
                    found = frame.evaluate(_script("return W.look(P.__limit);", {"__limit": step.get("limit") or 60}, 15_000))
                except Exception as error:  # noqa: BLE001 - cross-origin or detached frame
                    found = {"error": _first_line(error)}
                looks.append({"frame": frame.name or ("main" if frame is page.main_frame else ""),
                              "url": portals.redact_url(frame.url)[:200], **(found if isinstance(found, dict) else {})})
            return {"value": {"frames": looks}}
        raise PortalError("invalid_step", f"Unknown action {action}.")

    def _send(self, page: Any, portal: Portal, step: dict[str, Any], params: dict[str, Any], timeout: int) -> dict[str, Any]:
        """One data request from the browser itself, with the person's session: fetch() in a page on the request's own
        origin, so Chrome's network stack (proxy, certificates, single sign-on) and every rule on page requests apply.
        The page the browser is on is used when it is on that origin (GSCM's client keeps running); otherwise a light
        page of that origin opens first, never the portal's heavy start page."""
        target = _address(portal, step["url"], page.url)
        parts = urlsplit(target)
        if not self.policy.allowed(parts.hostname):
            raise PortalError("host_not_allowed", f"{parts.hostname} is not a portal address.")
        method = str(step.get("method") or ("POST" if step.get("body") is not None else "GET")).upper()
        body = step.get("body")
        reason = portals.write_reason(method, target, body)
        if reason:
            if self._log is not None and len(self._log.blocked) < 40:
                self._log.blocked.append({"method": method, "url": portals.redact_url(target)[:300], "why": reason})
            raise PortalError("request_refused", f"Wizard refused {method} {portals.redact_url(target)[:200]}: {reason}.")
        here = urlsplit(page.url)
        if (here.scheme, here.netloc) != (parts.scheme, parts.netloc):
            self._goto(page, portal, f"{parts.scheme}://{parts.netloc}/robots.txt", wait_until="commit",
                       timeout=max(timeout, 30_000))
            if urlsplit(page.url).netloc != parts.netloc:
                raise PortalError("session_needed", f"{portal.name} sent the browser to {urlsplit(page.url).hostname}: its "
                                                    "session needs renewing. Open the portal first (goto its start page, "
                                                    "which signs in again through single sign-on), then send the request.")
        headers = {k: str(v) for k, v in (step.get("headers") or {}).items()
                   if k.lower() not in ("cookie", "host", "content-length")}
        request = {"url": target, "method": method, "headers": headers, "body": body}
        script = step.get("script") or DEFAULT_REPLY
        value = page.main_frame.evaluate(_script(script, params, timeout, prelude=SEND), request)
        return {"value": value}


# The request step: send it from the page, keep the reply as R ({status, contentType, text, data}) for the script.
SEND = """const __q = __arg;
const __reply = await fetch(__q.url, {method: __q.method, headers: __q.headers, credentials: 'include', redirect: 'manual',
  body: __q.method === 'GET' ? undefined : __q.body});
if (__reply.type === 'opaqueredirect') throw new Error('the portal answered with a redirect: its session needs renewing (goto its start page, then send the request again)');
const __text = await __reply.text();
const R = {status: __reply.status, contentType: (__reply.headers.get('content-type') || '').split(';')[0], text: __text};
R.data = W.parse(__text);
"""
# Without a script: one dataset with rows comes back as a table (evidence); otherwise an outline to write a script from.
DEFAULT_REPLY = """const sets = (R.data && R.data.datasets) || null;
const page = /^\\s*(<!doctype html|<html[\\s>])/i.test(R.text);  // a page (a sign-in, an error page), not a data reply
if (sets && !page) {
  const full = Object.keys(sets).filter(name => sets[name].rows.length);
  const code = Number((R.data.parameters || {}).ErrorCode || 0);
  if (R.status < 400 && code >= 0 && full.length === 1) return {...sets[full[0]], total_rows: sets[full[0]].rows.length, dataset: full[0]};
  return {status: R.status, parameters: R.data.parameters, datasets: Object.fromEntries(Object.entries(sets).map(
    ([name, d]) => [name, {columns: d.columns, total_rows: d.rows.length, first_rows: d.rows.slice(0, 5)}]))};
}
if (R.data && R.data.json !== undefined && R.status < 400) return R.data.json;
return {status: R.status, contentType: R.contentType, text: R.text.slice(0, 4000)};"""


# Steps that only move to a page or look at it: a read that failed after nothing but these may run again from the
# first. Anything else (a click, a script, a request) may have started something in the portal.
SAFE_TO_REPEAT = frozenset({"goto", "wait", "look", "use_page", "back"})


def _not_ready(value: Any) -> validation.Finding | None:
    """A step's value that is itself the message of a reporting application that was not ready (a script that returned
    its error instead of throwing it)."""
    if not isinstance(value, dict | str) or (isinstance(value, dict) and ("rows" in value or len(value) > 12)):
        return None
    found = validation.inspect(value)
    if found is not None and found.what == validation.ERROR and found.code in (
            failures.APPLICATION_NOT_READY, failures.REPORTING_SESSION_UNAVAILABLE):
        return found
    return None


class _Strategy:
    """What Wizard's browser can do about a reporting application that was not ready (recovery.Strategy)."""

    def __init__(self, browser: PortalBrowser, page: Any, portal: Portal, platform: str):
        self.browser, self.page, self.portal, self.platform = browser, page, portal, platform

    def supports(self, action: str) -> bool:
        return action == recovery.WAIT or (action == recovery.ESTABLISH and self.platform in readiness.MAY_OPEN_START)

    def carry_out(self, action: str) -> bool:
        if action == recovery.WAIT:
            before = self.browser._probe(self.page, self.platform)
            if before is not None and before.get("session"):
                return False  # it is there already: waiting changes nothing
            probe = self.browser._await_app(self.page, self.portal, self.platform, readiness.RECOVER_WAIT_S, expect=True)
            return bool(probe and probe.get("session"))
        found = self.browser._ensure_ready(self.browser._page or self.page, self.portal, force=True,
                                           wait_s=readiness.RECOVER_WAIT_S)
        return bool(found["state"] == readiness.READY)


def _first_line(error: BaseException) -> str:
    text = str(error).strip()
    for marker in ("Call log:", "==========", "\n    at ", " at window.", " at __run"):
        text = text.split(marker)[0]
    return " ".join(text.split())[:400] or type(error).__name__


def _on_web(url: str) -> bool:
    """The page is on a web address (not about:blank, nor Chrome's error page for a load that failed)."""
    return urlsplit(url).scheme in ("http", "https")


def _gone(error: BaseException) -> bool:
    """The browser, its window or its page has closed under Wizard (the person closed it, it crashed)."""
    text = str(error)
    return any(marker in text for marker in GONE)


def _unreachable(portal: Portal, url: str, code: str, retried: bool) -> str:
    """Why a portal could not be read, for Gemini to pass on: the network, not its steps, and what to do next."""
    host = urlsplit(url).hostname or portal.host
    if code in DROPPED:
        cause = (f"{host} dropped the connection ({code}" + (", again when Wizard loaded it once more" if retried else "")
                 + "): the portal or the network between (VPN, proxy) cut it off")
    else:
        cause = (f"this PC could not reach {host} ({code}): it may be off the company network or VPN, or the portal "
                 "is down")
    return (f"{portal.name} could not be reached: {cause}. Your steps did not cause it and nothing was read. You may "
            "send the call once more; if it fails again, answer with what the other sources read, say that "
            f"{portal.name} could not be reached and what it would have added, and never fill in its data. The person "
            "can ask again once the connection is back.")


def _is_start(current: str, portal: Portal) -> bool:
    """The browser is on the portal's own start page (its query and #fragment aside), not merely under it."""
    there, here = urlsplit(portal.url), urlsplit(current)
    return (there.scheme, (there.hostname or "").lower(), there.port, (there.path or "/").rstrip("/")) == (
        here.scheme, (here.hostname or "").lower(), here.port, (here.path or "/").rstrip("/"))


def _same_page(target: str, current: str, portal: Portal) -> bool:
    """A goto to the page the browser is on: the same address (its #fragment aside), or this portal's start page (or
    the host's root) while the page is that portal's (under its start page's path, on the same host)."""
    there, here = urlsplit(target), urlsplit(current)
    if (there.scheme, (there.hostname or "").lower(), there.port) != (here.scheme, (here.hostname or "").lower(), here.port):
        return False
    if (there.path or "/", there.query) == (here.path or "/", here.query):
        return True
    start = urlsplit(portal.url).path or "/"
    if there.query or (there.path or "/") not in {"/", start}:
        return False
    return (here.path or "/") == start or (here.path or "/").startswith(start if start.endswith("/") else start + "/")


# Whether a Nexacro client (GSCM) has started in the page or one of its frames.
CLIENT_RUNNING = ("() => { try { return !!document.getElementById('mainframe.VFrameSet') || (typeof nexacro !== 'undefined'"
                  " && !!nexacro && typeof nexacro.getApplication === 'function' && !!(nexacro.getApplication() || {})"
                  ".mainframe); } catch (e) { return false; } }")


def _client_running(page: Any) -> bool:
    for frame in page.frames[:10]:
        try:
            if frame.evaluate(CLIENT_RUNNING):
                return True
        except Exception:  # noqa: BLE001, S112 - a frame navigating or cross-origin has no client to keep
            continue
    return False


def _ask_person(portal: Portal, why: str) -> str:
    """What Gemini reads when a read needed a portal and Wizard could not sign in by itself."""
    return (f"{portal.name} asks for a sign-in in Wizard's browser, and Wizard could not renew it by itself ({why}). "
            f"Wizard is asking the person to sign in to {portal.name} now (the yellow bar at the top of Wizard, or "
            "Settings → Portals); it does not wait for them. Do not call this portal again in this answer: answer with "
            f"what the other sources read and say what {portal.name} would have added.")


def _address(portal: Portal, url: str, current: str = "") -> str:
    """A step's address: absolute, or a path on the portal application the page is on (the Big Data Portal's
    information catalog or Superset), else on the portal's start page."""
    if url.startswith(("http://", "https://")):
        return url
    if not url.startswith("/"):
        url = "/" + url
    here = urlsplit(current)
    if here.scheme in ("http", "https") and (here.hostname or "").lower() in portal.hosts:
        return f"{here.scheme}://{here.netloc}" + url
    return portal.origin + url


def _script(body: str, params: dict[str, Any], timeout_ms: int, prelude: str = "") -> str:
    """Gemini's JavaScript as the body of an async function, with Wizard's helpers (W) and the parameters (P), and a
    time limit so a script that never settles cannot hold the browser. `prelude` runs first, inside the time limit,
    with the evaluate argument as __arg. W.deadline is when that limit falls, so a helper that waits on a portal (a
    Superset query) stops its own requests in time and says why."""
    return (
        "async (__arg) => {\n" + HELPERS + f"\nW.deadline = Date.now() + {int(timeout_ms)};\n"
        "const P = " + json.dumps(params, ensure_ascii=False) + ";\n"
        "const __run = async () => {\n" + prelude + body + "\n};\n"
        f"const __limit = new Promise((_, reject) => setTimeout(() => reject(new Error('the script did not finish within "
        f"{timeout_ms // 1000} s')), {timeout_ms}));\n"
        "const __value = await Promise.race([__run(), __limit]);\n"
        "return W.plain(__value);\n}"
    )


class PortalBrowsers:
    """One browser per person, made when first needed."""

    def __init__(self, settings: PortalSettings, home_for: Callable[[str], Path],
                 launcher: Callable[..., Any] | None = None, secrets: SecretStore | None = None,
                 environ: Mapping[str, str] | None = None):
        self.settings = settings
        self.home_for = home_for
        self.launcher = launcher
        self.secrets = secrets
        self.environ = environ  # where the sign-in account's two variables are read from (None: this process's own)
        self._browsers: dict[str, PortalBrowser] = {}
        self._lock = threading.Lock()

    def for_user(self, user_id: str) -> PortalBrowser:
        with self._lock:
            browser = self._browsers.get(user_id)
            if browser is None:
                browser = PortalBrowser(self.settings, self.home_for(user_id) / "portal-browser", self.launcher,
                                        self.secrets, self.environ)
                self._browsers[user_id] = browser
            return browser

    def shutdown(self) -> None:
        for browser in list(self._browsers.values()):
            browser.shutdown()
