"""HTTP surface. Public API under /api/v1 (browser), loopback-only tool API under /internal/v1 (MCP shims)."""
from __future__ import annotations

import asyncio
import dataclasses
import hmac
import ipaddress
import json
import logging
import time
from collections import deque
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, unquote, urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from wizard_agent import google_oauth, openai_oauth, outbound
from wizard_agent.code_assist import CodeAssistRuntime, summarize_quota
from wizard_agent.gemini_cli import GeminiCliConfig, GeminiCliRuntime, inherited_project, resolve_cli_js
from wizard_agent.prompting import correction_question, recurring_question
from wizard_agent.replay import ReplayRuntime
from wizard_agent.runtime import AgentFailure, AgentRuntime
from wizard_agent.secret_box import SecretBox
from wizard_connectors import metronome
from wizard_connectors.content import errors, validate_content
from wizard_connectors.entitlements import Identity, IdentityDirectory, SystemRights
from wizard_connectors.mapping_health import MappingLedger
from wizard_connectors.paths import ROOT
from wizard_connectors.portal_browser import PortalBrowser, PortalBrowsers, PortalError
from wizard_connectors.portal_map import PortalMaps, Published
from wizard_connectors.task_files import TaskFiles
from wizard_connectors.tools import build_registry, build_services, connect_nerp, retire_portal_catalogs
from wizard_connectors.tools.health_tools import health_view
from wizard_connectors.tools.systems import SystemChoice

from . import __version__, brain, developer_mode, knowledge_sync, provisioning, settings_pane, systems, team_dashboards
from .attachments import AttachmentError, public
from .config import Settings, kb_source, load_settings
from .exports import Exports
from .metronome_client import MetronomeClient, MetronomeError
from .outlook import DraftError, open_outlook_draft
from .prompt_queue import PromptQueues
from .prompt_queue import QueueError as PromptQueueError
from .providers import NAMES as PROVIDER_NAMES
from .providers import Providers, UnknownChoice
from .runs import Busy, RunManager, decode_systems, entitled_to, evidence_summary, public_schedule, step_about
from .security import REQUEST_HEADER, SECURITY_HEADERS, SESSION_COOKIE, session_token, verify
from .site import Site, SiteError, brain_snapshot, build_case, case_id
from .site import turns as case_turns
from .store import Store
from .task_queue import QueueError, TaskQueues, checked_path
from .tasks import Documents, TaskBoard

OWNER_ID = "local-owner"
DOWNLOAD_TYPES = {".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                  ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12", ".xls": "application/vnd.ms-excel",
                  ".xlsb": "application/vnd.ms-excel.sheet.binary.macroEnabled.12"}
KB_IDLE_RESTART_S = 600  # restart for a new knowledge base only after 10 minutes without a request from the user
# Requests a page or a probe makes on its own (the quota ring polls every 5 minutes): not a sign someone is using Wizard.
BACKGROUND_PATHS = {"/api/v1/health", "/api/v1/ready", "/api/v1/account/gemini/quota"}
# A session in use is signed again once it is this old, so a Wizard left open (WizardBar keeps the page for days) is
# never signed out between two questions. It still lapses session_hours after the page last reached Wizard.
SESSION_RENEW_S = 3600
# The question box, and a note typed in it while an answer runs (owner, 30 Oct 2026: "nearly unlimited"): room to paste
# a long list or email thread. Each earlier question goes back to Gemini in full with every follow-up (six at most), so
# this keeps a conversation well inside its context window; longer text goes in as an attached file.
MAX_QUESTION_CHARS = 100_000
log = logging.getLogger("wizard.api")


class LogBuffer(logging.Handler):
    """The most recent server log records, shown in the UI's Log view in dev mode (WIZARD_DIAGNOSTICS)."""

    def __init__(self, size: int = 400):
        super().__init__(logging.INFO)
        self.lines: deque[str] = deque(maxlen=size)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
        except Exception:  # noqa: BLE001 - logging must never break a request
            self.handleError(record)


LOG_BUFFER = LogBuffer()


def capture_logs() -> None:
    """Attach the buffer to the root logger (Wizard and libraries) and to uvicorn's own logger (it does not propagate;
    request tracebacks land there). Called at start-up because uvicorn replaces handlers when it configures logging."""
    for name in ("", "uvicorn"):
        logger = logging.getLogger(name)
        if LOG_BUFFER not in logger.handlers:
            logger.addHandler(LOG_BUFFER)
PUBLIC_PATHS = {"/api/v1/health", "/api/v1/ready", "/api/v1/bootstrap", "/api/v1/session/login",
                "/api/v1/session/logout", "/api/v1/session/identities"}
TIMELINE_EVENTS = {"run_started", "status", "agent_session", "note", "tool_started", "tool_finished", "visual_added",
                   "check_result", "schedule_proposed", "file_made", "warning", "run_failed",
                   "run_finished", "steer", "steer_read", "systems_changed", "system_requested", "person_asked",
                   "storylines_proposed", "deck_added", "portal_sign_in"}
TERMINAL = {"run_finished", "run_failed"}
SUGGESTIONS = [
    {"story": "Executive", "question": "Which market gave us the best return on marketing investment last quarter — tie NERP "
                                       "spend to sell-through, share gain, and competitive switching, and rank them."},
    {"story": "Planner", "question": "Flag any model where sell-in is outpacing sell-out and installed-base growth is stalling — "
                                     "then check Smart Switch and app usage to tell me if it's a demand problem or a "
                                     "channel-stuffing problem."},
    {"story": "Conquest", "question": "Where are we winning switchers from Apple and Xiaomi according to Smart Switch, and does "
                                      "our investment and sell-out data support doubling down there?"},
]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginBody(Body):
    user_id: str = Field(min_length=1, max_length=64)


class SignInBody(Body):
    # The portals the sign-in window opens (the ones a read needed); absent or empty: every portal configured.
    portals: list[str] | None = Field(default=None, max_length=10)


class PortalAccountBody(Body):
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=500)


class RunBody(Body):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    conversation_id: str | None = Field(default=None, max_length=64)
    attachment_ids: list[str] = Field(default_factory=list, max_length=5)
    # The systems picker: the ids of the systems this question may use; None (or absent) is Auto.
    systems: list[str] | None = Field(default=None, max_length=30)
    # The composer's Output: an analysis (the answer) or a presentation (Gemini asks the storyline, then makes the deck).
    output: Literal["analysis", "presentation"] = "analysis"


class TaskRunBody(Body):
    path: str | None = Field(default=None, max_length=1000)  # the folder or file a task asks for, as the person typed it
    fresh: bool = False  # start a task that goes through every file over: forget which files are done


class QueueFillBody(Body):
    ids: list[Annotated[str, Field(max_length=100)]] | None = Field(default=None, max_length=200)  # None: Run all
    # The path box of each task that asks for a path, as the person typed it.
    paths: dict[Annotated[str, Field(max_length=100)], Annotated[str, Field(max_length=1000)]] = Field(
        default_factory=dict, max_length=200)


class QueueAddBody(Body):
    path: str | None = Field(default=None, max_length=1000)


class QueueMoveBody(Body):
    by: Literal[-1, 1]


class PromptQueueBody(Body):
    # What the person pasted, cut into prompts at the separator they chose (prompt_queue.split).
    text: str = Field(min_length=1, max_length=2_000_000)
    separator: Literal["semicolon", "newline", "blank_line", "pipe", "dashes", "custom"] = "semicolon"
    custom: str | None = Field(default=None, max_length=40)


class TaskSelectionBody(Body):
    ids: list[Annotated[str, Field(max_length=100)]] = Field(default_factory=list, max_length=200)


class SteerBody(Body):
    text: str = Field(default="", max_length=MAX_QUESTION_CHARS)
    call_id: str | None = Field(default=None, max_length=20, pattern=r"^c\d{1,4}$")  # a step of the run (Not this)
    reason: Literal["table", "filter", "period", "other"] | None = None


class SystemsBody(Body):
    systems: list[str] | None = Field(default=None, max_length=30)


class MemoryBody(Body):
    text: str = Field(min_length=1, max_length=500)
    run_id: str | None = Field(default=None, max_length=64)


class LocalFileBody(Body):
    path: str = Field(min_length=3, max_length=1000)


class DropBody(Body):
    paths: list[str] = Field(min_length=1, max_length=5)


class TitleBody(Body):
    title: str = Field(min_length=1, max_length=120)


class CaseBody(Body):
    title: str = Field(default="", max_length=200)
    takeaway: str = Field(default="", max_length=600)
    run_ids: list[str] = Field(default_factory=list, max_length=60)


class FeedbackBody(Body):
    category: Literal["wrong_source", "mismatched_period", "wrong_arithmetic", "omitted_contrary_signal",
                      "unsupported_certainty", "poor_chart", "access_problem", "helpful", "other"]
    note: str = Field(default="", max_length=2000)


class EmailDraftBody(Body):
    subject: str = Field(min_length=1, max_length=300)
    html: str = Field(min_length=1, max_length=3_000_000)


class RecurringBody(Body):
    # The Make recurring menu's choice; None: Gemini asks how often.
    cadence: Literal["daily", "weekly", "monthly"] | None = None


class SettingsBody(Body):
    # KEY -> new value; "" returns to the company value or the default; null keeps a secret unchanged.
    values: dict[str, str | None] = Field(max_length=40)


class SettingsImportBody(Body):
    # The company settings file (wizard.provision) the person chose in Quick setup, as text. Checked before it is stored.
    text: str = Field(min_length=2, max_length=provisioning.MAX_BYTES)


class DeveloperModeBody(Body):
    # The developer PIN the person typed (developer_mode.py); checked against its digest, never stored.
    pin: str = Field(min_length=1, max_length=developer_mode.MAX_PIN)


class SettingsTestBody(Body):
    section: Literal["postgres", "knowledge", "metronome", "dashboards", "nerp", "site"]
    values: dict[str, str | None] = Field(default_factory=dict, max_length=40)


class LinkCompleteBody(Body):
    state: str = Field(pattern=r"^[0-9a-f]{64}$")
    code: str = Field(min_length=4, max_length=1024)


class PastedCodeBody(Body):
    """What the person pasted to finish a ChatGPT or Claude sign-in: a code, `code#state`, or the address the browser
    ended on."""
    state: str = Field(pattern=r"^[0-9a-f]{64}$")
    code: str = Field(min_length=4, max_length=4096)


class ApiKeyBody(Body):
    key: str = Field(min_length=20, max_length=400, pattern=r"^\S+$")


class ModelChoiceBody(Body):
    """What answers a person's questions. Each part is optional, so the model menu changes one thing at a time: the
    provider and its model; Eco (their ChatGPT or Claude plans and writes, Gemini gathers); how careful the usage guard
    is; and a monthly budget in dollars for Claude Code (0 clears it)."""
    provider: Literal["gemini", "chatgpt", "claude-code", "claude"] | None = None
    model: str | None = Field(default=None, min_length=1, max_length=100)
    eco: bool | None = None
    guard: Literal["careful", "standard", "generous", "off"] | None = None
    claude_month_usd: float | None = Field(default=None, ge=0, le=100_000)


class LinkRefused(Exception):
    """A sign-in Wizard does not keep, and why, as the person reads it."""

    def __init__(self, status: int, message: str, outcome: str):
        super().__init__(message)
        self.status, self.message, self.outcome = status, message, outcome


class InternalCall(Body):
    arguments: dict[str, Any] = Field(default_factory=dict)
    scope: str | None = Field(default=None, max_length=32)


def gemini_project(settings: Settings) -> str | None:
    """Wizard's GOOGLE_CLOUD_PROJECT, else the one the person's own Gemini CLI uses (~/.gemini/.env, ~/.env)."""
    return settings.google_cloud_project or inherited_project()[0]


def build_runtime(settings: Settings, secret_box: SecretBox, scopes: list[str]) -> AgentRuntime:
    if settings.runtime == "gemini-cli":
        cli_js = resolve_cli_js(settings.gemini_cli_js, ROOT)
        return GeminiCliRuntime(GeminiCliConfig(
            model=settings.model, internal_url=settings.internal_url, cli_js=cli_js, node=settings.node, scopes=scopes,
            google_cloud_project=gemini_project(settings), timeout_s=settings.run_timeout_s,
            fake_responses=Path(settings.gemini_fake_responses).resolve() if settings.gemini_fake_responses else None,
            shim_command=[str(ROOT / "wizard_mcp_shim.py")], proxy=settings.proxy, diagnostics=settings.diagnostics))
    if settings.runtime == "code-assist":
        return CodeAssistRuntime(settings.model, secret_box, gemini_project(settings), settings.thinking,
                                 proxy=settings.proxy, fallback_model=settings.fallback_model,
                                 max_steps=settings.max_tool_calls + 50)
    return ReplayRuntime(settings.transcripts_dir, settings.replay_delay_s)


def _is_loopback(host: str | None) -> bool:
    try:
        return bool(host) and ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return host == "testclient"


def map_writer(settings: Settings, what: str = "this map") -> Any:
    """Commits files (a portal map, a task's notes) to the knowledge-base repository with this PC's write token
    (Settings → Knowledge base). A file given as None is removed in the same commit (a task moved, renamed or removed a
    note); every such file must still be on the branch, else nothing is committed: another Wizard changed it since this
    PC's last sync, and removing nothing while writing the new file would leave the note twice."""
    from wizard_documents import kb

    def removing(files: Mapping[str, bytes | None]) -> kb.Make:
        def make(existing: set[str], read: Any) -> dict[str, bytes | None]:
            missing = sorted(path for path, data in files.items() if data is None and path not in existing)
            if missing:
                raise kb.PublishError(f"{', '.join(missing)} is no longer in {settings.kb_repo} ({settings.kb_ref}): "
                                      "another Wizard moved or removed it. Nothing was saved; the next knowledge-base "
                                      "sync shows the notes as they are now.")
            return dict(files)
        return make

    def write(files: Mapping[str, bytes | None], message: str) -> Published:
        assert settings.kb_repo and settings.kb_write_token
        try:
            if any(data is None for data in files.values()):
                commit = kb.update_branch(settings.kb_repo, settings.kb_write_token, settings.kb_ref, removing(files),
                                          message=message, proxy=settings.github_proxy)
            else:
                commit = kb.write_files(settings.kb_repo, settings.kb_write_token,
                                        {path: data for path, data in files.items() if data is not None},
                                        branch=settings.kb_ref, message=message, proxy=settings.github_proxy)
        except kb.PublishError as error:
            return Published("failed", str(error))
        except httpx.HTTPError as error:
            return Published("failed", outbound.explain(error, kb.API, settings.github_proxy, windows=True))
        if commit is None:
            return Published("unchanged", f"{settings.kb_repo} already has {what}.")
        return Published("published", f"Committed to {settings.kb_repo} ({settings.kb_ref}).", commit)
    return write


def create_app(settings: Settings | None = None, runtime: AgentRuntime | None = None,
               google_transport: httpx.AsyncBaseTransport | None = None,
               metronome_transport: httpx.BaseTransport | None = None,
               chatgpt_transport: httpx.AsyncBaseTransport | None = None,
               claude_transport: Any = None, claude_code_env: dict[str, str] | None = None) -> FastAPI:
    settings = settings or load_settings()
    loaded_content = settings.content_dir
    knowledge_sync.mark_in_use(settings.data_dir, loaded_content)  # a sync never deletes what this service reads
    if settings.content_dir:
        # Company content never stops Wizard: a file with an error is left out (and logged), and catalogs load as
        # navigation only whatever they claim (owner, 23 Oct 2026: Wizard stopped on a catalog marked ROWS_VERIFIED).
        problems = validate_content(settings.content_dir)
        for problem in problems:
            (log.error if problem.level == "error" else log.warning)("content: %s", problem)
        left_out = frozenset(p.where.split(" › ")[0] for p in errors(problems))
        if left_out:
            log.error("content: %d file(s) left out for errors: %s", len(left_out), ", ".join(sorted(left_out))[:500])
        services = build_services(contracts=settings.content_dir / "contracts" / "sources",
                                  knowledge=settings.content_dir / "knowledge", postgres=settings.postgres,
                                  postgres_name=settings.pg_name, real_content=True, skip=left_out)
    elif settings.kb_repo:
        # A knowledge base is configured but has never synced: load nothing rather than the synthetic examples.
        empty = settings.data_dir / "knowledge" / "none"
        services = build_services(contracts=empty / "contracts" / "sources", knowledge=empty / "knowledge",
                                  postgres=settings.postgres, postgres_name=settings.pg_name)
    else:
        services = build_services(postgres=settings.postgres, postgres_name=settings.pg_name)
    services.metronome, services.mail_domains = settings.metronome, settings.google_domains
    if settings.nerp:  # NERP's views on their own server take over its report catalog (decision 2026-11-03)
        connect_nerp(services, settings.nerp)
    elif settings.nerp_problem:
        log.warning("NERP is off: %s (Settings → NERP)", settings.nerp_problem)
    secret_box = SecretBox()
    # What each read of a report, script or relation came to on this PC (mapping maturity and health, 14 Dec 2026).
    services.ledger = MappingLedger(settings.data_dir / "mapping-health.json")
    if settings.portals:
        services.portals = PortalBrowsers(settings.portals, settings.user_home, secrets=secret_box)
        writer = map_writer(settings) if settings.kb_repo and settings.kb_write_token else None
        services.portal_maps = PortalMaps(settings.data_dir / "portal-maps",
                                          settings.content_dir / "portal-maps" if settings.content_dir else None, writer,
                                          {p.id: p.name for p in settings.portals.portals}, repo_prefix=settings.kb_path,
                                          ledger=services.ledger)
        # A portal whose map has mapped reports is read through its map: its report catalog is retired (2 Nov 2026).
        retired = retire_portal_catalogs(services)
        if retired:
            log.info("report catalogs retired, read through their portal maps: %s", ", ".join(sorted(retired)))
    if settings.kb_repo and settings.kb_write_token:  # what a task produces is committed there (kb_tools.py)
        services.kb_writer, services.kb_prefix = map_writer(settings, "these notes"), settings.kb_path
    task_board = TaskBoard(settings.data_dir, ROOT / "tasks")  # the tasks come with the installed version
    services.task_files = TaskFiles(settings.data_dir, Documents(settings))  # what a task that asks for a folder reads
    # The Dashboards system, on the company GitHub; a GitHub this PC cannot reach is said by its tools, not here.
    services.dashboards = team_dashboards.build(settings, settings.data_dir / "dashboards")
    portal_ids = [p.id for p in settings.portals.portals] if settings.portals else []
    registry = build_registry(services)
    identities = IdentityDirectory.load(settings.identities_file)
    store = Store(settings.data_dir / "wizard.sqlite3")
    if settings.install_mode or settings.local_user_email:
        # The person at this PC, with every platform right. Their email is the Google account they link (so `whoami
        # /upn` returning nothing, or a different domain, never blocks them); until then the configured one, if any.
        linked = store.link(OWNER_ID)
        email = (linked["google_email"] if linked else settings.local_user_email) or ""
        owner = Identity(id=OWNER_ID, email=email.lower(), name=settings.local_user_name or "You", role="Owner (local test)",
                         entitlements={system: SystemRights(reports=["*"], markets=["*"]) for system in
                                       [*(s.id for s in services.catalog.systems), *(["postgresql"] if services.postgres else []),
                                        *portal_ids, *(["dashboards"] if services.dashboards else []),
                                        *(["nerp"] if services.nerp else [])]})
        others = [] if settings.desktop else [i for i in identities.all() if not owner.email or i.email != owner.email]
        identities = IdentityDirectory([owner, *others])
    interrupted = store.mark_interrupted()
    def gemini_for(model: str) -> AgentRuntime:
        """The configured Gemini runtime on another of its two models (the other one becomes its fallback)."""
        other = next((m for m in (settings.model, settings.fallback_model) if m and m != model), None)
        return build_runtime(dataclasses.replace(settings, model=model, fallback_model=other), secret_box, registry.scopes())

    def cli_signed_in(user_id: str) -> bool:
        home = GeminiCliRuntime.gemini_home(settings.user_home(user_id))
        return any((home / ".gemini" / name).is_file() for name in ("gemini-credentials.json", "oauth_creds.json"))

    configured = runtime is None
    runtime = runtime or build_runtime(settings, secret_box, registry.scopes())
    # Whose model answers each person: Gemini (the runtime above), ChatGPT, their own Claude Code or an Anthropic API
    # key. Claude Code is the sign-in of whoever runs this Wizard, so only the person at this PC is offered it.
    has_owner = settings.install_mode or bool(settings.local_user_email)
    providers = Providers(settings, store, secret_box, runtime, gemini_for if configured else None,
                          lambda user_id: bool(store.link(user_id)) or cli_signed_in(user_id),
                          at_own_pc=lambda user_id: has_owner and user_id == OWNER_ID,
                          shim=[str(ROOT / "wizard_mcp_shim.py")], chatgpt_transport=chatgpt_transport,
                          claude_transport=claude_transport, claude_code_env=claude_code_env)
    manager = RunManager(settings, store, registry, services, runtime)
    manager.pick = lambda identity: providers.runtime_for(identity.id)
    manager.usage = providers.guard  # what answers use of ChatGPT and Claude, and each person's limits
    manager.task_board = task_board
    task_queues = TaskQueues(task_board, manager, store, services.task_files)  # a queue the last process left running is interrupted
    prompt_queues = PromptQueues(settings.data_dir, manager, store,  # so is a prompt queue
                                 lambda identity: systems.choice(settings, services, identity, None))
    kb = kb_source(settings)
    activity = {"last": time.monotonic()}

    def knowledge_status() -> dict[str, Any]:
        return knowledge_sync.status(settings.data_dir, kb, loaded_content)

    def restart_if_idle(quiet_s: float) -> bool:
        """Desktop app only: exit so WizardBar restarts the service on the newer knowledge base, when nobody is using it."""
        request_restart = getattr(app.state, "request_restart", None)
        if (request_restart is None or manager.busy() or time.monotonic() - activity["last"] < quiet_s
                or not knowledge_status().get("restart_pending")):
            return False
        log.info("restarting to load the new knowledge-base version")
        request_restart()
        return True

    async def sync_knowledge_forever() -> None:
        while True:
            await asyncio.sleep(settings.kb_sync_minutes * 60)
            result = await asyncio.to_thread(knowledge_sync.sync, kb, settings.data_dir, proxy=settings.github_proxy)
            if not result.ok:
                log.warning("knowledge base: %s", result.message)
            restart_if_idle(KB_IDLE_RESTART_S)

    async def restart_when_idle() -> None:
        while not restart_if_idle(KB_IDLE_RESTART_S):
            await asyncio.sleep(60)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if settings.diagnostics:
            capture_logs()
            build = settings_pane.installed_build()
            log.info("Wizard %s (build %s, commit %s, code in %s) started: runtime %s (%s), model %s, data %s, proxy %s",
                     __version__, build.get("version") or "development", str(build.get("commit") or "")[:12] or "-", ROOT,
                     runtime.kind, runtime.label(), settings.model, settings.data_dir, settings.proxy or "resolved per request")
        if interrupted:
            log.warning("%d run(s) were interrupted by a restart and marked failed", interrupted)
        background = []
        if kb and settings.desktop and settings.kb_sync_minutes:
            background.append(asyncio.create_task(sync_knowledge_forever()))
        if kb and settings.desktop:
            background.append(asyncio.create_task(restart_when_idle()))
        yield
        for task in background:
            task.cancel()
        await chatgpt_callback.stop()
        await manager.shutdown()
        if services.portals is not None:
            await asyncio.to_thread(services.portals.shutdown)

    app = FastAPI(title="Wizard", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url="/api/v1/openapi.json")
    app.state.settings, app.state.store, app.state.manager, app.state.registry = settings, store, manager, registry
    app.state.task_board, app.state.task_queues = task_board, task_queues
    app.state.prompt_queues = prompt_queues
    app.state.providers = providers
    exports = app.state.exports = Exports()
    app.state.restart_if_idle = restart_if_idle

    def identity_of(request: Request) -> Identity | None:
        if settings.auth_mode == "trusted-header":
            client = request.client.host if request.client else None
            email = request.headers.get(settings.identity_header, "").strip()
            if client not in settings.trusted_proxies or not email:
                return None
            return identities.by_login(email) or Identity(id=f"sso:{email.lower()}", email=email.lower(), name=email,
                                                           role="Unassigned", entitlements={})
        claims = verify(settings.session_secret, "session", request.cookies.get(SESSION_COOKIE))
        request.state.session_issued = float(claims.get("iat", 0)) if claims else None
        return identities.get(str(claims["u"])) if claims else None

    def start_session(response: Response, user_id: str) -> None:
        response.set_cookie(SESSION_COOKIE, session_token(settings.session_secret, user_id, settings.session_hours),
                            httponly=True, samesite="strict", secure=settings.secure_cookies, max_age=settings.session_hours * 3600)

    def me(request: Request) -> Identity:
        identity: Identity | None = request.state.identity
        if identity is None:
            raise HTTPException(401, "Sign in to use Wizard.")
        return identity

    def on_this_pc(request: Request) -> bool:
        """The browser and Wizard share a PC (a local install, signed in as its person): Wizard may open Outlook, save to
        Downloads and open files there. Behind a proxy that would happen on the server."""
        return settings.auth_mode == "fixture" and _is_loopback(request.client.host if request.client else None)

    def same_origin(origin: str, request: Request) -> bool:
        allowed = {settings.public_origin.rstrip("/")} if settings.public_origin else set()
        host = request.headers.get("host", "")
        allowed |= {f"http://{host}", f"https://{host}"}
        parts = urlsplit(origin)
        return f"{parts.scheme}://{parts.netloc}" in allowed

    @app.middleware("http")
    async def boundary(request: Request, call_next: Any) -> Response:
        path = request.url.path
        if path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if request.headers.get(REQUEST_HEADER) != "1" or (origin and not same_origin(origin, request)):
                return _secure(JSONResponse({"error": "Request blocked: missing Wizard request header or foreign origin."},
                                            status_code=403))
        if path.startswith("/api/") and path not in BACKGROUND_PATHS:
            activity["last"] = time.monotonic()
        request.state.identity = identity_of(request) if path.startswith("/api/") else None
        if path.startswith("/api/") and path not in PUBLIC_PATHS and request.state.identity is None:
            return _secure(JSONResponse({"error": "Sign in to use Wizard.", "login_required": True}, status_code=401))
        response = await call_next(request)
        if path.startswith(("/api/", "/internal/")):
            response.headers["Cache-Control"] = "no-store"
        issued = getattr(request.state, "session_issued", None)
        if (issued is not None and request.state.identity is not None and not path.startswith("/api/v1/session/")
                and time.time() - issued > SESSION_RENEW_S):
            start_session(response, request.state.identity.id)
        return _secure(response)

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, error: HTTPException) -> JSONResponse:
        body = error.detail if isinstance(error.detail, dict) else {"error": error.detail}
        return JSONResponse(body, status_code=error.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse({"error": "Invalid request.", "details": [e.get("msg") for e in error.errors()[:5]]}, status_code=400)

    @app.exception_handler(Exception)
    async def unexpected(_: Request, error: Exception) -> JSONResponse:
        log.exception("unhandled error", exc_info=error)
        return JSONResponse({"error": "Wizard hit an internal error. It was logged."}, status_code=500)

    # Health and bootstrap ----------------------------------------------------------------------------------------------
    @app.get("/api/v1/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": __version__}

    @app.get("/api/v1/ready")
    async def ready() -> dict[str, Any]:
        # Real content may hold knowledge notes only; the synthetic examples must always have platforms.
        checks = {"store": True, "catalog": bool(services.catalog.systems) or bool(settings.content_dir or kb),
                  "runtime": runtime.kind,
                  "content": str(settings.content_dir) if settings.content_dir else
                  ("knowledge base not synced yet" if kb else "synthetic (built-in)"),
                  "knowledge_base": knowledge_status(), "provision": settings.provision,
                  "runtime_label": runtime.label(), "secret_store": secret_box.kind, "auth_mode": settings.auth_mode,
                  "frontend_built": (settings.web_dist / "index.html").is_file()}
        return {"ready": all(v for k, v in checks.items() if isinstance(v, bool) and k != "frontend_built"), "checks": checks}

    async def account_status(identity: Identity) -> dict[str, Any]:
        link = store.link(identity.id)
        cli_present = cli_signed_in(identity.id)
        owner = identities.get(OWNER_ID)
        note = None
        if owner and identity.id != OWNER_ID and settings.require_google_email_match:
            note = (f"{identity.name} is a synthetic test identity, so no real Google account can be linked to it. Sign "
                    f"out and choose {owner.name} (Owner) to ask questions with your own Gemini account.")
        return {"linked": bool(link) or cli_present, "google_email": link["google_email"] if link else None,
                "link_note": note, "adopts_google_email": identity.id == OWNER_ID,
                "linked_at": link["linked_at"] if link else None, "method": link["method"] if link else
                ("gemini-cli (host sign-in)" if cli_present else None), "cli_credentials_present": cli_present,
                "secret_store": secret_box.kind, "needs_link": runtime.kind != "replay"}

    def systems_for(identity: Identity) -> list[dict[str, Any]]:
        """The systems this person's Wizard can draw on, for the systems stage and the systems picker."""
        return systems.available(settings, services, identity)

    def can_schedule(identity: Identity) -> bool:
        return systems.can_schedule(settings, services, identity)

    def chosen(identity: Identity, ids: list[str] | None) -> SystemChoice | None:
        """The person's systems for a question (None: Auto); a system they cannot choose is a clear refusal."""
        try:
            return systems.choice(settings, services, identity, ids)
        except systems.UnknownSystem as error:
            raise HTTPException(400, str(error)) from None

    def inherited(identity: Identity, parent: dict[str, Any]) -> SystemChoice | None:
        """A Check my data or Make recurring run uses the systems of the answer it follows (those still available)."""
        ids = decode_systems(parent.get("systems"))
        if ids is None:  # Auto, less the sources the company uses only when asked
            return systems.choice(settings, services, identity, None)
        usable = systems.choosable(settings, services, identity)
        kept = [s for s in ids if s in usable]
        return systems.choice(settings, services, identity, kept or None)

    @app.get("/api/v1/bootstrap")
    async def bootstrap(request: Request) -> dict[str, Any]:
        identity: Identity | None = request.state.identity
        base: dict[str, Any] = {"version": __version__, "auth": {"mode": settings.auth_mode, "login_required": identity is None},
                                "suggestions": [] if settings.content_dir or kb else SUGGESTIONS}
        if identity is None:
            return base
        store.touch_user(identity.id, identity.email, identity.name, identity.role)
        answers = providers.runtime_for(identity.id)  # the sign-in and model this person chose (Account)
        readiness = {"code": None, **await answers.readiness(settings.user_home(identity.id), identity.email)}
        await providers.refresh(identity.id, models=False)
        modes = sorted({s.connector.data_mode for s in services.catalog.systems if identity.can_use_system(s.id)
                        and s.connector.status in ("SYNTHETIC_FIXTURE", "ROWS_VERIFIED")}
                       | ({"LIVE"} if services.postgres and identity.can_use_system("postgresql") else set())
                       | ({"LIVE"} if services.dashboards and identity.can_use_system("dashboards") else set()))
        editable = identity.id == OWNER_ID and settings_pane.editable(settings)
        return {**base, "diagnostics": settings.diagnostics, "desktop": settings.desktop,
                "settings_editable": editable,
                "developer_mode": editable and developer_mode.is_on(settings.data_dir),
                "identity": {"id": identity.id, "name": identity.name, "email": identity.email, "role": identity.role},
                "runtime": {"kind": answers.kind, "label": answers.label(), "model": answers.model,
                            "name": getattr(answers, "name", "Gemini"), "steering": answers.steering, **readiness},
                "gemini_account": await account_status(identity), "models": providers.status(identity.id),
                "data_modes": modes,
                "attachments": {"from_this_pc": manager.attachments.local_enabled(), "max_mb": settings.max_attachment_mb},
                "systems": systems_for(identity),
                "metronome": {"enabled": can_schedule(identity),
                              "user": settings.metronome.user if settings.metronome else None},
                "site": {"enabled": may_publish(identity) and site.problem() is None, "cases": site.known_address("cases")}}

    # Session (fixture identities only) ---------------------------------------------------------------------------------
    @app.get("/api/v1/session/identities")
    def fixture_identities() -> dict[str, Any]:
        if settings.auth_mode != "fixture":
            raise HTTPException(404, "Not available.")
        return {"identities": [{"id": i.id, "name": i.name, "role": i.role, "email": i.email} for i in identities.all()],
                "notice": "Test identities for development. Real users sign in through corporate SSO."}

    @app.post("/api/v1/session/login")
    def login(body: LoginBody) -> Response:
        if settings.auth_mode != "fixture":
            raise HTTPException(404, "Sign-in is handled by corporate SSO.")
        identity = identities.get(body.user_id)
        if identity is None:
            raise HTTPException(400, "Unknown test identity.")
        response = JSONResponse({"ok": True, "identity": {"id": identity.id, "name": identity.name}})
        start_session(response, identity.id)
        store.audit(identity.id, "session:login")
        return response

    @app.post("/api/v1/session/logout")
    def logout() -> Response:
        response = JSONResponse({"ok": True})
        response.delete_cookie(SESSION_COOKIE)
        return response

    # Conversations -----------------------------------------------------------------------------------------------------
    @app.get("/api/v1/conversations")
    def conversations(request: Request, q: str | None = None) -> dict[str, Any]:
        return {"conversations": store.conversations(me(request).id, (q or "")[:100] or None)}

    @app.post("/api/v1/conversations")
    def new_conversation(request: Request) -> dict[str, Any]:
        return {"conversation_id": store.create_conversation(me(request).id)}

    def run_detail(identity: Identity, run: dict[str, Any]) -> dict[str, Any]:
        shown = TIMELINE_EVENTS | {"diagnostic"} if settings.diagnostics else TIMELINE_EVENTS
        events = [e for e in store.events(run["id"]) if e["type"] in shown]
        visuals = store.visuals(run["conversation_id"], run["id"])
        evidence = [evidence_summary(e) for e in store.evidence(run["conversation_id"]) if e.get("run_id") == run["id"]]
        shown_run = {k: v for k, v in run.items() if k not in ("user_id", "stats")}
        shown_run["stats"] = json.loads(run["stats"]) if run.get("stats") else {}
        shown_run["systems"] = decode_systems(run.get("systems"))
        files = [public(a) for a in store.conversation_attachments(run["conversation_id"]) if a["run_id"] == run["id"]]
        schedules = [public_schedule(s) for s in store.schedules(run["conversation_id"], run["id"])]
        shown_run["output"] = run.get("output") or "analysis"
        return {**shown_run, "events": events, "visuals": visuals, "evidence": evidence, "attachments": files,
                "schedules": schedules, "decks": store.decks(run["conversation_id"], run["id"]),
                "active": run["id"] in manager.active}

    @app.get("/api/v1/conversations/{conversation_id}")
    def conversation(request: Request, conversation_id: str) -> dict[str, Any]:
        identity = me(request)
        found = store.conversation(identity.id, conversation_id)
        if not found:
            raise HTTPException(404, "Conversation not found.")
        return {"conversation": found, "runs": [run_detail(identity, r) for r in store.runs(conversation_id)]}

    @app.patch("/api/v1/conversations/{conversation_id}")
    def rename(request: Request, conversation_id: str, body: TitleBody) -> dict[str, Any]:
        if not store.rename_conversation(me(request).id, conversation_id, body.title.strip()):
            raise HTTPException(404, "Conversation not found.")
        return {"ok": True}

    @app.delete("/api/v1/conversations/{conversation_id}")
    def delete_conversation(request: Request, conversation_id: str) -> dict[str, Any]:
        identity = me(request)
        if not store.delete_conversation(identity.id, conversation_id):
            raise HTTPException(404, "Conversation not found.")
        store.audit(identity.id, "conversation:delete", detail={"conversation_id": conversation_id})
        return {"ok": True}

    @app.get("/api/v1/conversations/{conversation_id}/evidence/{evidence_id}")
    def evidence_detail(request: Request, conversation_id: str, evidence_id: str) -> dict[str, Any]:
        identity = me(request)
        if not store.conversation(identity.id, conversation_id):
            raise HTTPException(404, "Evidence not found.")
        found = store.evidence(conversation_id, evidence_id)
        if not found:
            raise HTTPException(404, "Evidence not found.")
        if not entitled_to(identity, found[0]):
            raise HTTPException(403, {"error": "Your access to this source has changed.", "code": "access_changed"})
        return {"evidence": found[0]}

    # Runs --------------------------------------------------------------------------------------------------------------
    @app.post("/api/v1/runs")
    async def start_run(request: Request, body: RunBody) -> dict[str, Any]:
        identity = me(request)
        conversation_id = body.conversation_id
        if conversation_id and not store.conversation(identity.id, conversation_id):
            raise HTTPException(404, "Conversation not found.")
        files = []
        for attachment_id in dict.fromkeys(body.attachment_ids):
            found = store.attachment(identity.id, attachment_id)
            if not found or found["conversation_id"]:
                raise HTTPException(404, "An attached file is no longer available. Attach it again.")
            if found["status"] != "ok":
                raise HTTPException(400, f"{found['filename']} could not be read; remove it before sending.")
            files.append(attachment_id)
        choice = chosen(identity, body.systems)
        if choice is not None and files and "attachment" not in choice.on:  # attaching a file switches Attached files on
            choice = systems.choice(settings, services, identity, [*(body.systems or []), "attachment"])
        conversation_id = conversation_id or store.create_conversation(identity.id)
        try:
            run = manager.start(identity, conversation_id, body.question.strip(), choice=choice, output=body.output)
        except Busy as busy:
            raise HTTPException(429, str(busy)) from None
        # Bound before the run's task first runs (no await in between), so its prompt lists these files.
        bound = store.bind_attachments(identity.id, files, conversation_id, run["id"]) if files else []
        return {"run_id": run["id"], "conversation_id": conversation_id, "attachments": [public(a) for a in bound]}

    # Attached files ----------------------------------------------------------------------------------------------------
    @app.post("/api/v1/attachments")
    async def upload_attachment(request: Request) -> dict[str, Any]:
        identity = me(request)
        limit = settings.max_attachment_mb * 1024 * 1024
        if int(request.headers.get("content-length") or 0) > limit:
            raise HTTPException(413, f"The file is larger than {settings.max_attachment_mb} MB.")
        data = await request.body()
        try:
            return {"attachment": await manager.attachments.upload(identity, unquote(request.headers.get("X-File-Name", "")), data)}
        except AttachmentError as error:
            raise HTTPException(error.status, error.message) from None

    @app.get("/api/v1/attachments/local")
    def local_files(request: Request, q: str | None = None) -> dict[str, Any]:
        me(request)
        enabled = manager.attachments.local_enabled()
        return {"enabled": enabled, "folders": [str(f) for f in settings.attachment_folders] if enabled else [],
                "files": manager.attachments.local_files((q or "")[:100]) if enabled else []}

    @app.post("/api/v1/attachments/local")
    async def attach_local(request: Request, body: LocalFileBody) -> dict[str, Any]:
        identity = me(request)
        try:
            return {"attachment": await manager.attachments.attach_local(identity, body.path)}
        except AttachmentError as error:
            raise HTTPException(error.status, error.message) from None

    @app.get("/api/v1/attachments/{attachment_id}/file")
    def attachment_file(request: Request, attachment_id: str) -> Response:
        """Download a file Wizard keeps: an edited copy (or an uploaded original). Only its owner can. The whole file is
        read before the answer starts, so a file that cannot be read is an error, never a download cut short."""
        identity = me(request)
        row = store.attachment(identity.id, attachment_id)
        path = manager.attachments.original(row) if row and row.get("origin") != "local" else None
        if row is None or path is None or not path.is_file():
            raise HTTPException(404, "That file is not available.")
        try:
            data = path.read_bytes()
        except OSError as error:
            raise HTTPException(409, f"{row['filename']} could not be read: {error.strerror or error}.") from None
        store.audit(identity.id, "attachment:download", detail={"attachment_id": attachment_id})
        return Response(data, media_type=DOWNLOAD_TYPES.get(path.suffix.lower(), "application/octet-stream"),
                        headers={"Content-Disposition": f"attachment; filename*=utf-8''{quote(row['filename'])}"})

    @app.post("/api/v1/attachments/{attachment_id}/save")
    def save_attachment(request: Request, attachment_id: str) -> dict[str, Any]:
        """Download where Wizard runs on the person's own PC: Wizard saves the file in their Downloads folder itself
        (Excel writes it when Office runs here). Elsewhere the page downloads it through the browser."""
        identity = me(request)
        if not on_this_pc(request):
            raise HTTPException(409, {"error": "Wizard saves files only on your own PC.", "code": "not_on_this_pc"})
        try:
            return {"saved": manager.attachments.save_to_downloads(identity, attachment_id)}
        except AttachmentError as error:
            raise HTTPException(error.status, error.message) from None

    @app.post("/api/v1/attachments/{attachment_id}/open")
    def open_attachment(request: Request, attachment_id: str) -> dict[str, Any]:
        """Open the copy Wizard saved in Downloads (Excel), on the person's click."""
        identity = me(request)
        if not on_this_pc(request):
            raise HTTPException(409, {"error": "Wizard opens files only on your own PC.", "code": "not_on_this_pc"})
        try:
            manager.attachments.open_saved(identity, attachment_id)
        except AttachmentError as error:
            raise HTTPException(error.status, error.message) from None
        return {"ok": True}

    # Exported visuals --------------------------------------------------------------------------------------------------
    @app.post("/api/v1/exports")
    async def save_export(request: Request) -> dict[str, Any]:
        """A visual's PowerPoint slide, Excel workbook or picture, built by the page from what it shows, saved in the
        person's Downloads folder (never over a file) where Wizard runs on their own PC. Elsewhere the browser downloads it."""
        identity = me(request)
        if not on_this_pc(request):
            raise HTTPException(409, {"error": "Wizard saves files only on your own PC.", "code": "not_on_this_pc"})
        if int(request.headers.get("content-length") or 0) > 25 * 1024 * 1024:
            raise HTTPException(413, "The file is larger than 25 MB.")
        filename = unquote(request.headers.get("X-File-Name", ""))
        try:
            saved = exports.save(identity.id, filename, await request.body())
        except AttachmentError as error:
            raise HTTPException(error.status, error.message) from None
        store.audit(identity.id, "export:save", detail={"filename": saved["filename"]})
        return {"saved": saved}

    @app.post("/api/v1/exports/{export_id}/open")
    def open_export(request: Request, export_id: str) -> dict[str, Any]:
        """Open an export Wizard saved in Downloads (PowerPoint, Excel), on the person's click."""
        identity = me(request)
        if not on_this_pc(request):
            raise HTTPException(409, {"error": "Wizard opens files only on your own PC.", "code": "not_on_this_pc"})
        try:
            path = exports.open(identity.id, export_id)
        except AttachmentError as error:
            raise HTTPException(error.status, error.message) from None
        store.audit(identity.id, "export:open", detail={"filename": path.name})
        return {"ok": True}

    @app.delete("/api/v1/attachments/{attachment_id}")
    def remove_attachment(request: Request, attachment_id: str) -> dict[str, Any]:
        if not manager.attachments.remove(me(request), attachment_id):
            raise HTTPException(404, "File not found, or already sent with a question.")
        return {"ok": True}

    @app.post("/api/v1/runs/{run_id}/check")
    async def check_run(request: Request, run_id: str) -> dict[str, Any]:
        identity = me(request)
        parent = store.run(identity.id, run_id)
        if not parent or parent["status"] != "succeeded":
            raise HTTPException(404, "Only a finished answer can be checked.")
        try:
            run = manager.start(identity, parent["conversation_id"], "Check my data", kind="check", parent_run_id=run_id,
                                choice=inherited(identity, parent))
        except Busy as busy:
            raise HTTPException(429, str(busy)) from None
        return {"run_id": run["id"], "conversation_id": parent["conversation_id"]}

    @app.post("/api/v1/runs/{run_id}/recurring")
    async def make_recurring(request: Request, run_id: str, body: RecurringBody) -> dict[str, Any]:
        """Make recurring under an answer: a follow-up in which Gemini proposes the schedule, asking how often only when
        the person did not pick it from the menu."""
        identity = me(request)
        parent = store.run(identity.id, run_id)
        if not parent or parent["status"] != "succeeded":
            raise HTTPException(404, "Only a finished answer can be made recurring.")
        if not can_schedule(identity):
            raise HTTPException(409, "Recurring extractions are not available: Wizard is not connected to Metronome, or "
                                     "you cannot query the company database.")
        try:
            run = manager.start(identity, parent["conversation_id"], recurring_question(body.cadence), kind="recurring",
                                parent_run_id=run_id, choice=inherited(identity, parent))
        except Busy as busy:
            raise HTTPException(429, str(busy)) from None
        return {"run_id": run["id"], "conversation_id": parent["conversation_id"], "question": run["question"]}

    @app.post("/api/v1/schedules/{schedule_id}/create")
    async def create_schedule(request: Request, schedule_id: str) -> dict[str, Any]:
        """The person's confirmation: the only path from Wizard to Metronome. The Flow belongs to Metronome's Wizard
        user. A proposal moves to `creating` before anything is sent, so a second click never creates a second Flow."""
        identity = me(request)
        schedule = store.schedule(identity.id, schedule_id)
        if not schedule:
            raise HTTPException(404, "Recurring extraction not found.")
        if schedule["status"] == "created":
            return {"schedule": public_schedule(schedule)}
        if not settings.metronome or not can_schedule(identity):
            raise HTTPException(409, "Wizard is not connected to Metronome, or you can no longer query the company database.")
        if not store.move_schedule(schedule_id, "creating", ("proposed", "failed")):
            raise HTTPException(409, "This recurring extraction is already being created, or its outcome is uncertain: "
                                     "look for it in Metronome's Flows.")
        client = MetronomeClient(settings.metronome, metronome_transport)
        try:
            flow = await asyncio.to_thread(client.create, schedule)
        except Exception as error:  # noqa: BLE001 - a proposal never stays `creating`; an unknown failure may have created it
            if isinstance(error, MetronomeError):
                status, message = ("uncertain" if error.uncertain else "failed"), error.message
            else:
                log.exception("creating recurring extraction %s in Metronome failed", schedule_id)
                status, message = "uncertain", (f"Wizard hit an unexpected error while creating the Flow "
                                                f"({type(error).__name__}). It may have been created: look for it in "
                                                "Metronome's Flows before asking again.")
            store.move_schedule(schedule_id, status, ("creating",), error=message)
            store.audit(identity.id, "metronome:create_flow", run_id=schedule["run_id"], system="metronome", outcome=status,
                        detail={"schedule": schedule["label"]})
        else:
            store.move_schedule(schedule_id, "created", ("creating",), flow=flow)
            store.audit(identity.id, "metronome:create_flow", run_id=schedule["run_id"], system="metronome",
                        detail={"schedule": schedule["label"], "flow_id": flow.get("id"),
                                "recipients": len(schedule["recipients"]), "frequency": schedule["frequency"]})
        return {"schedule": public_schedule(store.schedule(identity.id, schedule_id) or schedule)}

    @app.post("/api/v1/schedules/{schedule_id}/dismiss")
    def dismiss_schedule(request: Request, schedule_id: str) -> dict[str, Any]:
        identity = me(request)
        if not store.schedule(identity.id, schedule_id):
            raise HTTPException(404, "Recurring extraction not found.")
        if not store.move_schedule(schedule_id, "dismissed", ("proposed", "failed")):
            raise HTTPException(409, "Only a recurring extraction that was not created can be dismissed.")
        return {"schedule": public_schedule(store.schedule(identity.id, schedule_id) or {})}

    @app.get("/api/v1/schedules/{schedule_id}/preview")
    def schedule_preview(request: Request, schedule_id: str) -> dict[str, Any]:
        """The email as it looked on the brief's test run, for the card and the Recurring tab."""
        identity = me(request)
        schedule = store.owned_schedule(identity.id, schedule_id)
        if not schedule:
            raise HTTPException(404, "Recurring brief not found.")
        return {"html": metronome.preview_html(schedule)}

    @app.get("/api/v1/recurring")
    async def recurring(request: Request) -> dict[str, Any]:
        """The Recurring tab: the person's briefs in Metronome, each with Metronome's own state (on or off, next and
        last runs). When Metronome cannot be reached the list still shows, with what Wizard last knew."""
        identity = me(request)
        found = store.recurring(identity.id)
        ids = [int(s["flow"]["id"]) for s in found if s.get("flow") and s["flow"].get("id") is not None]
        live: dict[int, dict[str, Any]] = {}
        sync: dict[str, Any] = {"ok": True, "message": None}
        if not settings.metronome:
            sync = {"ok": False, "message": "This Wizard is not connected to Metronome."}
        elif ids:
            try:
                live = await asyncio.to_thread(MetronomeClient(settings.metronome, metronome_transport).status, ids)
            except MetronomeError as error:
                sync = {"ok": False, "message": error.message}
        items = []
        for schedule in found:
            flow_id = (schedule.get("flow") or {}).get("id")
            items.append({**public_schedule(schedule), "metronome": live.get(int(flow_id)) if flow_id is not None else None})
        return {"items": items, "sync": sync}

    @app.post("/api/v1/recurring/{schedule_id}/delete")
    async def delete_recurring(request: Request, schedule_id: str) -> dict[str, Any]:
        """Delete a brief: Metronome turns its Flow off and keeps it with its run history (owner, 23 October 2026). Only
        the Wizard user that owns the Flow, or Metronome's host PC, can delete a Flow there."""
        identity = me(request)
        schedule = store.owned_schedule(identity.id, schedule_id)
        if not schedule or schedule["status"] not in ("created", "deleting"):
            raise HTTPException(404, "Recurring brief not found.")
        if not settings.metronome:
            raise HTTPException(409, "Wizard is not connected to Metronome, so it cannot turn the Flow off.")
        if not store.move_schedule(schedule_id, "deleting", ("created",)):
            raise HTTPException(409, "This brief is already being deleted.")
        flow_id = (schedule.get("flow") or {}).get("id")
        try:
            if flow_id is None:
                raise MetronomeError("Wizard does not know this brief's Flow in Metronome; turn it off in Metronome's "
                                     "Flows.")
            outcome = await asyncio.to_thread(MetronomeClient(settings.metronome, metronome_transport).deactivate,
                                              int(flow_id))
        except MetronomeError as error:
            store.move_schedule(schedule_id, "created", ("deleting",), error=error.message)
            store.audit(identity.id, "metronome:deactivate_flow", run_id=schedule["run_id"], system="metronome",
                        outcome="failed", detail={"schedule": schedule["label"], "flow_id": flow_id})
            raise HTTPException(502, error.message) from None
        flow = {**(schedule.get("flow") or {}), "enabled": False}
        store.move_schedule(schedule_id, "deleted", ("deleting",), flow=flow)
        store.audit(identity.id, "metronome:deactivate_flow", run_id=schedule["run_id"], system="metronome",
                    detail={"schedule": schedule["label"], "flow_id": flow_id, "missing": outcome.get("missing")})
        return {"deleted": True, "flow_id": flow_id, "missing": bool(outcome.get("missing"))}

    @app.get("/api/v1/runs/{run_id}")
    def get_run(request: Request, run_id: str) -> dict[str, Any]:
        identity = me(request)
        run = store.run(identity.id, run_id)
        if not run:
            raise HTTPException(404, "Run not found.")
        return run_detail(identity, run)

    @app.post("/api/v1/runs/{run_id}/cancel")
    def cancel(request: Request, run_id: str) -> dict[str, Any]:
        return {"cancelled": manager.cancel(me(request).id, run_id)}

    @app.post("/api/v1/runs/{run_id}/steer")
    async def steer(request: Request, run_id: str, body: SteerBody) -> dict[str, Any]:
        """A note to Wizard about a run: free words, or Not this on one of its steps. While the run works on a connection
        that takes notes, Gemini reads it before its next step. Otherwise (a connection that cannot, or an answer already
        finished) it becomes the next question, with the run's steps in its context; a running one is stopped first."""
        identity = me(request)
        run = store.run(identity.id, run_id)
        if not run:
            raise HTTPException(404, "Run not found.")
        text = body.text.strip()
        if not text and not body.call_id:
            raise HTTPException(400, "Write a note for Wizard.")
        about = step_about(store.events(run_id), body.call_id) if body.call_id else None
        if body.call_id and about is None:
            raise HTTPException(404, "That step is not part of this answer.")
        active = run_id in manager.active
        if active and manager.agent(manager.active[run_id]).steering:
            steer = manager.steer(identity.id, run_id, text, body.call_id, body.reason)
            if steer is not None:
                return {"steer": steer}
        if active:
            manager.cancel(identity.id, run_id)
            await manager.finished(run_id)
        question = correction_question(text, about, body.reason)[:MAX_QUESTION_CHARS]
        try:  # the systems as they are now: the picker may have changed while the run worked
            follow = manager.start(identity, run["conversation_id"], question,
                                   choice=inherited(identity, store.run(identity.id, run_id) or run),
                                   output=str(run.get("output") or "analysis"))
        except Busy as busy:
            raise HTTPException(429, str(busy)) from None
        return {"follow_up": {"run_id": follow["id"], "conversation_id": run["conversation_id"], "question": question,
                              "systems": decode_systems(follow.get("systems")), "output": follow.get("output")}}

    @app.post("/api/v1/runs/{run_id}/systems")
    def change_systems(request: Request, run_id: str, body: SystemsBody) -> dict[str, Any]:
        """The systems picker changed while this run works."""
        identity = me(request)
        if not manager.change_systems(identity.id, run_id, chosen(identity, body.systems)):
            raise HTTPException(409, "This answer is no longer running.")
        return {"systems": body.systems}

    # Notes the person asked Wizard to remember ---------------------------------------------------------------------------
    @app.get("/api/v1/memories")
    def memories(request: Request) -> dict[str, Any]:
        return {"memories": [public_memory(m) for m in store.memories(me(request).id)]}

    @app.post("/api/v1/memories")
    def remember(request: Request, body: MemoryBody) -> dict[str, Any]:
        identity = me(request)
        if body.run_id and not store.run(identity.id, body.run_id):
            raise HTTPException(404, "Run not found.")
        try:
            memory = store.add_memory(identity.id, " ".join(body.text.split()), body.run_id)
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        store.audit(identity.id, "memory:add", run_id=body.run_id)
        return {"memory": public_memory(memory)}

    @app.patch("/api/v1/memories/{memory_id}")
    def edit_memory(request: Request, memory_id: str, body: MemoryBody) -> dict[str, Any]:
        if not store.update_memory(me(request).id, memory_id, " ".join(body.text.split())):
            raise HTTPException(404, "Note not found.")
        return {"ok": True}

    @app.delete("/api/v1/memories/{memory_id}")
    def forget(request: Request, memory_id: str) -> dict[str, Any]:
        identity = me(request)
        if not store.delete_memory(identity.id, memory_id):
            raise HTTPException(404, "Note not found.")
        store.audit(identity.id, "memory:delete")
        return {"ok": True}

    @app.post("/api/v1/runs/{run_id}/feedback")
    def feedback(request: Request, run_id: str, body: FeedbackBody) -> dict[str, Any]:
        identity = me(request)
        if not store.run(identity.id, run_id):
            raise HTTPException(404, "Run not found.")
        store.add_feedback(run_id, identity.id, body.category, body.note)
        return {"ok": True}

    @app.post("/api/v1/runs/{run_id}/email")
    async def email_draft(request: Request, run_id: str, body: EmailDraftBody) -> dict[str, Any]:
        """Open the answer as an unsent Outlook message. Only where the browser and Wizard share a PC: behind a proxy,
        Outlook would open on the server, so the page downloads the message as a file instead."""
        identity = me(request)
        run = store.run(identity.id, run_id)
        if not run or run["status"] != "succeeded":
            raise HTTPException(404, "Only a finished answer can be emailed.")
        if not on_this_pc(request):
            raise HTTPException(409, {"error": "Outlook opens only when Wizard runs on your own PC.", "code": "outlook_not_local"})
        try:
            await open_outlook_draft(settings.data_dir / "drafts", body.subject, body.html)
        except DraftError as error:
            raise HTTPException(503, {"error": str(error), "code": "outlook_unavailable"}) from None
        store.audit(identity.id, "email:draft", run_id=run_id)
        return {"ok": True}

    @app.get("/api/v1/runs/{run_id}/events")
    async def run_events(request: Request, run_id: str, after: int = 0) -> StreamingResponse:
        identity = me(request)
        run = store.run(identity.id, run_id)
        if not run:
            raise HTTPException(404, "Run not found.")
        last_event_id = request.headers.get("last-event-id", "")
        start = max(after, int(last_event_id)) if last_event_id.isdigit() else after

        async def stream() -> AsyncIterator[str]:
            queue = manager.subscribe(run_id)
            last = start
            try:
                for event in store.events(run_id, start):
                    last = event["seq"]
                    yield _sse(event)
                    if event["type"] in TERMINAL:
                        return
                if queue is None:
                    current = store.run(identity.id, run_id) or {}
                    if current.get("status") in ("failed", "cancelled"):
                        yield _sse({"seq": last + 1, "type": "run_failed", "ts": current.get("finished_at"),
                                    "payload": {"code": current.get("error_code"), "message": current.get("error_message")}})
                    return
                while True:
                    if await request.is_disconnected():
                        return
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15)
                    except TimeoutError:
                        yield ": keep-alive\n\n"
                        continue
                    if event["seq"] <= last:
                        continue
                    last = event["seq"]
                    yield _sse(event)
                    if event["type"] in TERMINAL:
                        return
            finally:
                if queue is not None:
                    manager.unsubscribe(run_id, queue)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    # Reports -----------------------------------------------------------------------------------------------------------
    @app.get("/api/v1/reports")
    def reports(request: Request) -> dict[str, Any]:
        return {"reports": store.reports(me(request).id)}

    @app.get("/api/v1/reports/{report_id}")
    def report(request: Request, report_id: str) -> dict[str, Any]:
        identity = me(request)
        found = store.report(report_id)
        if found and found.get("expired"):
            raise HTTPException(410, "This report has passed its retention period and was removed.")
        if not found or found.get("user_id") != identity.id:
            store.audit(identity.id, "report:open", report_id=report_id, outcome="not_found")
            raise HTTPException(404, "Report not found.")
        if not all(entitled_to(identity, e) for e in found.get("evidence", [])):
            store.audit(identity.id, "report:open", report_id=report_id, outcome="access_changed")
            raise HTTPException(403, {"error": "Your access to one or more sources in this report has changed, so it "
                                               "cannot be reopened.", "code": "access_changed"})
        store.audit(identity.id, "report:open", report_id=report_id)
        return {"report": {k: v for k, v in found.items() if k != "user_id"}}

    # Sources -----------------------------------------------------------------------------------------------------------
    @app.get("/api/v1/sources")
    def sources(request: Request) -> dict[str, Any]:
        identity = me(request)
        out = []
        for system in services.catalog.systems:
            if not identity.can_use_system(system.id):
                continue
            visible = [r for _, r in services.catalog.reports(system.id) if identity.can_see_report(system.id, r.id)]
            markets = identity.allowed_markets(system.id)
            out.append({"id": system.id, "name": system.name, "description": system.description, "families": system.families,
                        "connector_status": system.connector.status, "data_mode": system.connector.data_mode,
                        "live_interface": system.connector.live_interface, "owner": system.owner,
                        "reports": len(visible), "reports_with_rows": sum(1 for r in visible if r.row_access == "ROWS"),
                        "markets": "all" if markets is None else sorted(markets)})
        return {"sources": out}

    @app.get("/api/v1/sources/{system_id}/catalog")
    def source_catalog(request: Request, system_id: str) -> dict[str, Any]:
        identity = me(request)
        contract = services.catalog.contracts.get(system_id)
        if not contract or not identity.can_use_system(system_id):
            raise HTTPException(404, "Source not found.")
        visible = [r for r in contract.reports if identity.can_see_report(system_id, r.id)]
        needed = set()
        for report in visible:
            folder = report.folder
            while folder:
                needed.add(folder)
                folder = next((f.parent for f in contract.folders if f.id == folder), None)  # type: ignore[assignment]
        return {"system": {"id": system_id, "name": contract.system.name, "connector_status": contract.system.connector.status,
                           "data_mode": contract.system.connector.data_mode, "open_url_template": contract.system.open_url_template},
                "folders": [f.model_dump() for f in contract.folders if f.id in needed],
                "reports": [{"id": r.id, "name": r.name, "folder": r.folder, "type": r.type, "row_access": r.row_access,
                             "description": r.description, "as_of": r.as_of, "refresh": r.refresh,
                             "prompts": [p.model_dump() for p in r.prompts], "measures": [m.label for m in r.measures],
                             "sensitivity": r.sensitivity,
                             "status": "NAVIGATION_ONLY" if r.row_access == "NAVIGATION_ONLY" else
                             ("ROWS_VERIFIED" if contract.system.connector.status == "ROWS_VERIFIED" else contract.system.connector.status)}
                            for r in visible]}

    # Brain page (/brain) ---------------------------------------------------------------------------------------------------
    # What Wizard can draw on, for showing it to people: read from the knowledge base, the catalogs and the database,
    # within this person's rights. Read-only, and never a Gemini tool (brain.py).
    live_cache = brain.LiveCache()
    site = Site(settings)

    def publish_quiz(section: dict[str, Any]) -> Published:
        """A quiz task's section of questions, published to the Cases site (quiz_tools.py; tasks run only for the person
        at this PC, the write token's owner)."""
        try:
            result = site.publish_quiz(section)
        except SiteError as error:
            store.audit(OWNER_ID, "site:quiz_publish", outcome="failed", detail={"section": section.get("id"),
                                                                                "error": str(error)[:300]})
            return Published("failed", str(error))
        store.audit(OWNER_ID, "site:quiz_publish", detail={"section": section.get("id"), "outcome": result.outcome,
                                                          "commit": result.commit, "questions": len(section["questions"])})
        return Published(result.outcome, result.message + (f" Quiz: {result.url}" if result.url else ""), result.commit)

    if settings.kb_write_token and (settings.install_mode or settings.desktop):
        services.quiz_writer = publish_quiz

    def brain_for(identity: Identity) -> dict[str, Any]:
        reports = {s.id: sum(1 for _, r in services.catalog.reports(s.id) if identity.can_see_report(s.id, r.id))
                   for s in services.catalog.systems if identity.can_use_system(s.id)}
        content = "company" if loaded_content else "none" if kb else "examples"
        synced = knowledge_status().get("synced_at")  # never the repository: people do not see it
        found = systems_for(identity)
        maps = {s["id"]: services.portal_maps.load(s["id"]) for s in found if s["kind"] == "portal"} if services.portal_maps else {}
        return {**brain.knowledge_map(services.knowledge, found, reports, content, maps),
                "knowledge_synced_at": synced, "pg_name": services.postgres_name}

    def live_for(identity: Identity) -> dict[str, Any]:
        allowed = identity.can_use_system("postgresql") and identity.allowed_markets("postgresql") is None
        return brain.live(services.postgres, allowed, live_cache, settings.news_table, settings.news_database,
                          services.postgres_name)

    @app.get("/api/v1/brain")
    def brain_map(request: Request) -> dict[str, Any]:
        return brain_for(me(request))

    @app.get("/api/v1/brain/live")
    def brain_live(request: Request) -> dict[str, Any]:
        return live_for(me(request))

    # The Pages site (site.py): Brain and Cases, published at the person's click with this PC's write token --------------
    def may_publish(identity: Identity) -> bool:
        """Only the person at a single-person install publishes: the write token is theirs, on their own PC."""
        return identity.id == OWNER_ID and (settings.install_mode or settings.desktop)

    def publisher(request: Request) -> Identity:
        identity = me(request)
        if not may_publish(identity):
            raise HTTPException(403, "Only the person at this PC publishes to the Pages site, with their own write token.")
        problem = site.problem()
        if problem:
            raise HTTPException(409, problem)
        return identity

    def author(identity: Identity) -> str | None:
        name = (identity.name or "").strip()
        return None if not name or name == "You" else name

    @app.get("/api/v1/site")
    async def site_status(request: Request) -> dict[str, Any]:
        identity = me(request)
        return {**await asyncio.to_thread(site.status), "allowed": may_publish(identity)}

    @app.post("/api/v1/site/brain")
    async def publish_brain(request: Request) -> dict[str, Any]:
        identity = publisher(request)
        snapshot = brain_snapshot(brain_for(identity), await asyncio.to_thread(live_for, identity))
        try:
            result = await asyncio.to_thread(site.publish_brain, snapshot)
        except SiteError as error:
            store.audit(identity.id, "site:brain_publish", outcome="failed", detail={"error": str(error)[:300]})
            raise HTTPException(409, str(error)) from None
        store.audit(identity.id, "site:brain_publish", detail={"outcome": result.outcome, "commit": result.commit})
        return {"outcome": result.outcome, "message": result.message, "commit": result.commit, "url": result.url}

    def chat(identity: Identity, conversation_id: str) -> dict[str, Any]:
        found = store.conversation(identity.id, conversation_id)
        if not found:
            raise HTTPException(404, "Conversation not found.")
        return found

    @app.get("/api/v1/conversations/{conversation_id}/case")
    async def case_preview(request: Request, conversation_id: str) -> dict[str, Any]:
        """What Share as case would publish: every finished answer of the chat, as the case page shows it."""
        identity = me(request)
        found = chat(identity, conversation_id)
        turns = case_turns(store, conversation_id)
        case = None
        if turns:
            try:
                case = build_case(found, turns, str(found.get("title") or ""), "", author(identity), keep_runs=True)
            except SiteError as error:
                case = {"problem": str(error)}
        published = store.site_case(identity.id, conversation_id)
        return {"case": case, "published": published, "site": {**await asyncio.to_thread(site.status),
                                                               "allowed": may_publish(identity)}}

    @app.post("/api/v1/conversations/{conversation_id}/case")
    async def publish_case(request: Request, conversation_id: str, body: CaseBody) -> dict[str, Any]:
        identity = publisher(request)
        found = chat(identity, conversation_id)
        turns = case_turns(store, conversation_id)
        chosen = [t for t in turns if t["run_id"] in body.run_ids] if body.run_ids else turns
        try:
            case = build_case(found, chosen, body.title.strip(), body.takeaway.strip(), author(identity))
            result = await asyncio.to_thread(site.publish_case, case)
        except SiteError as error:
            store.audit(identity.id, "site:case_publish", outcome="failed",
                        detail={"conversation_id": conversation_id, "error": str(error)[:300]})
            raise HTTPException(409, str(error)) from None
        store.save_site_case(case["id"], conversation_id, identity.id, case["title"], case["takeaway"],
                             [t["run_id"] for t in chosen], result.commit, result.url)
        store.audit(identity.id, "site:case_publish", detail={"conversation_id": conversation_id, "case": case["id"],
                                                              "outcome": result.outcome, "commit": result.commit})
        return {"outcome": result.outcome, "message": result.message, "commit": result.commit, "url": result.url,
                "published": store.site_case(identity.id, conversation_id)}

    @app.delete("/api/v1/conversations/{conversation_id}/case")
    async def remove_case(request: Request, conversation_id: str) -> dict[str, Any]:
        identity = publisher(request)
        chat(identity, conversation_id)
        try:
            result = await asyncio.to_thread(site.remove_case, case_id(conversation_id))
        except SiteError as error:
            raise HTTPException(409, str(error)) from None
        store.delete_site_case(identity.id, conversation_id)
        store.audit(identity.id, "site:case_remove", detail={"conversation_id": conversation_id, "commit": result.commit})
        return {"outcome": result.outcome, "message": result.message, "commit": result.commit}

    # Dev diagnostics -----------------------------------------------------------------------------------------------------
    @app.get("/api/v1/dev/log")
    async def dev_log(request: Request) -> dict[str, Any]:
        me(request)
        if not settings.diagnostics:
            raise HTTPException(404, "Diagnostics are off (WIZARD_DIAGNOSTICS=false).")
        return {"lines": list(LOG_BUFFER.lines)}

    # Gemini account ----------------------------------------------------------------------------------------------------
    @app.get("/api/v1/account/gemini")
    async def gemini_account(request: Request) -> dict[str, Any]:
        return await account_status(me(request))

    @app.post("/api/v1/account/gemini/link")
    def gemini_link(request: Request) -> dict[str, Any]:
        identity = me(request)
        url, state, verifier = google_oauth.start_link()
        store.put_pending(state, identity.id, verifier, time.time())
        return {"authorize_url": url, "state": state, "redirect_uri": google_oauth.USER_CODE_REDIRECT,
                "instructions": "Sign in with your own enterprise Google account. Google then shows an authorization "
                                "code; paste it here. Wizard never sees your password."}

    @app.post("/api/v1/account/gemini/link/complete")
    async def gemini_link_complete(request: Request, body: LinkCompleteBody) -> dict[str, Any]:
        identity = me(request)
        verifier = store.take_pending(body.state, identity.id, time.time() - 600)
        if not verifier:
            raise HTTPException(400, "This sign-in attempt expired. Start the link again.")
        # The first proxy lookup may evaluate a Windows PAC script (a PowerShell call): keep it off the event loop.
        http = (httpx.AsyncClient(timeout=30, transport=google_transport) if google_transport
                else await asyncio.to_thread(outbound.client, google_oauth.TOKEN_ENDPOINT, override=settings.proxy))
        async with http:
            try:
                tokens = await google_oauth.exchange_code(http, body.code, verifier)
                info = await google_oauth.userinfo(http, tokens.access_token)
            except google_oauth.OAuthError as error:
                store.audit(identity.id, "gemini:link", outcome=error.code)
                raise HTTPException(400, error.message) from None
            except httpx.HTTPError as error:
                message = outbound.explain(error, google_oauth.TOKEN_ENDPOINT, settings.proxy)
                log.warning("gemini link: %s", message)
                store.audit(identity.id, "gemini:link", outcome="network_error")
                raise HTTPException(502, message) from None
        if not info["email"]:
            store.audit(identity.id, "gemini:link", outcome="no_email")
            raise HTTPException(400, "Google did not say which account signed in. Start the link again.")
        domain = info["email"].rsplit("@", 1)[-1].lower()
        if settings.google_domains and domain not in settings.google_domains:
            store.audit(identity.id, "gemini:link", outcome="domain_not_allowed")
            raise HTTPException(403, f"{info['email']} is not a company account. Sign in with your work Google account "
                                     f"({', '.join('@' + d for d in settings.google_domains)}).")
        if identity.id == OWNER_ID:
            if info["email"].lower() != identity.email.lower():
                identity = identity.model_copy(update={"email": info["email"].lower()})
                identities.replace(identity)
        elif settings.require_google_email_match and info["email"].lower() != identity.email.lower():
            store.audit(identity.id, "gemini:link", outcome="email_mismatch")
            owner = identities.get(OWNER_ID)
            hint = (f" {identity.name} is a synthetic test identity: sign out and choose {owner.name} (Owner) instead."
                    if owner else "")
            raise HTTPException(403, f"This Google account ({info['email']}) is not {identity.name}'s ({identity.email}). "
                                     "Wizard does not run questions under another person's Gemini entitlement." + hint)
        home = settings.user_home(identity.id)
        secret_box.write(CodeAssistRuntime.token_path(home), tokens.refresh_token)
        google_oauth.write_cli_credentials(GeminiCliRuntime.gemini_home(home), tokens)
        store.save_link(identity.id, info["email"], settings.google_cloud_project, "user-code")
        store.audit(identity.id, "gemini:link")
        return await account_status(identity)

    # The person's own Gemini quota (Gemini CLI's retrieveUserQuota), under their own sign-in and project.
    quota_client = runtime if isinstance(runtime, CodeAssistRuntime) else CodeAssistRuntime(
        settings.model, secret_box, gemini_project(settings), settings.thinking, proxy=settings.proxy,
        transport=google_transport)
    quota_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    @app.get("/api/v1/account/gemini/quota")
    async def gemini_quota(request: Request, refresh: bool = False) -> dict[str, Any]:
        identity = me(request)
        if runtime.kind == "replay":
            return {"available": False, "reason": "Replay mode does not use Gemini."}
        provider, model = providers.choice(identity.id)
        if provider != "gemini":
            return {"available": False, "reason": f"{PROVIDER_NAMES[provider]} answers your questions; it has no quota "
                                                  "Wizard can read."}
        cache_key = f"{identity.id}\n{model}"
        cached = quota_cache.get(cache_key)
        if cached and not refresh and time.time() - cached[0] < 60:
            return cached[1]
        try:
            raw = await quota_client.quota(settings.user_home(identity.id), identity.id)
            result: dict[str, Any] = {"available": True, **summarize_quota(raw, model),
                                      "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        except AgentFailure as failure:
            result = {"available": False, "code": failure.code, "reason": failure.message}
            log.warning("gemini quota for %s: %s %s", identity.id, failure.code, failure.message)
        quota_cache[cache_key] = (time.time(), result)
        return result

    @app.delete("/api/v1/account/gemini")
    async def gemini_unlink(request: Request) -> dict[str, Any]:
        identity = me(request)
        home = settings.user_home(identity.id)
        secret_box.delete(CodeAssistRuntime.token_path(home))
        google_oauth.clear_cli_credentials(GeminiCliRuntime.gemini_home(home))
        store.delete_link(identity.id)
        store.audit(identity.id, "gemini:unlink")
        return await account_status(identity)

    # Whose model answers: ChatGPT and Claude sign-ins, and the model the person chose ------------------------------------
    def offered(provider: str, identity: Identity) -> None:
        if not providers.enabled or provider not in providers.offered_to(identity.id):
            raise HTTPException(404, f"This Wizard does not offer {PROVIDER_NAMES[provider]}.")

    def own_account(identity: Identity, email: str, what: str) -> None:
        """A sign-in is kept only for the person it belongs to (the person at this PC may use any account of theirs)."""
        if (identity.id != OWNER_ID and settings.require_google_email_match and email
                and email.lower() != identity.email.lower()):
            raise LinkRefused(403, f"This {what} account ({email}) is not {identity.name}'s ({identity.email}). Wizard "
                                   "does not run questions under another person's account.", "email_mismatch")

    @app.get("/api/v1/account/models")
    async def model_accounts(request: Request, fresh: bool = False) -> dict[str, Any]:
        """What Your account shows. Opening it brings it up to date: the ChatGPT account's own model list, and whether
        Claude Code is installed and signed in on this PC (`fresh` asks again now instead of within the usual minutes)."""
        identity = me(request)
        await providers.refresh(identity.id, fresh)
        return providers.status(identity.id)

    @app.put("/api/v1/account/models")
    def choose_model(request: Request, body: ModelChoiceBody) -> dict[str, Any]:
        identity = me(request)
        if body.model is not None and body.provider is None:
            raise HTTPException(400, "Say which provider the model is for.")
        try:
            if body.provider is not None:
                providers.choose(identity.id, body.provider, body.model)
            if body.eco is not None or body.guard is not None or body.claude_month_usd is not None:
                providers.options(identity.id, eco=body.eco, guard=body.guard, claude_month_usd=body.claude_month_usd)
        except UnknownChoice as error:
            raise HTTPException(400, str(error)) from None
        provider, model = providers.choice(identity.id)
        store.audit(identity.id, "model:choose", detail={"provider": provider, "model": model,
                                                         "eco": providers.eco(identity.id)["on"],
                                                         "guard": providers.guard.level(identity.id).id})
        return providers.status(identity.id)

    chatgpt_waiting: dict[str, str] = {}  # sign-ins the listener may finish: state -> who started it

    async def chatgpt_finish(identity: Identity, state: str, code: str) -> None:
        """Exchanges the code for the person's own ChatGPT tokens and keeps them in their secret store."""
        chatgpt_waiting.pop(state, None)
        verifier = store.take_pending(state, identity.id, time.time() - 600)
        if not verifier:
            raise LinkRefused(400, "This sign-in attempt expired. Start it again.", "expired")
        http = (httpx.AsyncClient(timeout=30, transport=chatgpt_transport) if chatgpt_transport
                else await asyncio.to_thread(outbound.client, openai_oauth.TOKEN_ENDPOINT, override=settings.proxy))
        try:
            async with http:
                tokens = await openai_oauth.exchange_code(http, code, verifier)
        except openai_oauth.OAuthError as error:
            raise LinkRefused(400, error.message, error.code) from None
        except httpx.HTTPError as error:
            message = outbound.explain(error, openai_oauth.TOKEN_ENDPOINT, settings.proxy)
            log.warning("chatgpt sign-in: %s", message)
            raise LinkRefused(502, message, "network_error") from None
        own_account(identity, tokens.email, "ChatGPT")
        secret_box.write(providers.chatgpt().token_path(settings.user_home(identity.id)), tokens.dumps())
        store.save_provider_link(identity.id, "chatgpt", tokens.email, tokens.plan, "browser sign-in")
        providers.choose(identity.id, "chatgpt")  # the sign-in just made is the one that answers, until they choose
        await providers.chatgpt().catalog(settings.user_home(identity.id), fresh=True)  # this account's own models
        store.audit(identity.id, "chatgpt:link")

    async def chatgpt_returned(code: str, state: str) -> tuple[bool, str]:
        """The browser came back to this PC's listener (openai_oauth.Callback) after the person signed in."""
        identity = identities.get(chatgpt_waiting.get(state, ""))
        if identity is None:
            return False, "This sign-in was not started from Wizard, or it expired. Start it again in Wizard."
        try:
            await chatgpt_finish(identity, state, code)
        except LinkRefused as refused:
            store.audit(identity.id, "chatgpt:link", outcome=refused.outcome)
            return False, refused.message
        return True, "Close this tab and go back to Wizard."

    chatgpt_callback = openai_oauth.Callback(chatgpt_returned)
    # Only on the person's own PC does the browser come back to Wizard; anywhere else the address is pasted.
    listens = settings.desktop or settings.install_mode or bool(settings.local_user_email)

    @app.post("/api/v1/account/chatgpt/link")
    async def chatgpt_link(request: Request) -> dict[str, Any]:
        identity = me(request)
        offered("chatgpt", identity)
        url, state, verifier = openai_oauth.start_link()
        store.put_pending(state, identity.id, verifier, time.time())
        listening = listens and await chatgpt_callback.start()
        if listening:
            if len(chatgpt_waiting) > 20:
                chatgpt_waiting.clear()
            chatgpt_waiting[state] = identity.id
        return {"authorize_url": url, "state": state, "listening": listening,
                "instructions": "Sign in with your own ChatGPT account. " + (
                    "Wizard notices when you are done. If the browser ends on a page it cannot open, paste that page's "
                    "address here." if listening else
                    "The browser then ends on a page it cannot open (localhost:1455): copy that page's address and "
                    "paste it here.") + " Wizard never sees your password."}

    @app.post("/api/v1/account/chatgpt/link/complete")
    async def chatgpt_link_complete(request: Request, body: PastedCodeBody) -> dict[str, Any]:
        identity = me(request)
        offered("chatgpt", identity)
        code, state = openai_oauth.pasted_code(body.code)
        try:
            if not code or (state is not None and not hmac.compare_digest(state, body.state)):
                raise LinkRefused(400, "That is not this sign-in's address. Start the sign-in again and paste the address "
                                       "of the page the browser ends on.", "wrong_state")
            await chatgpt_finish(identity, body.state, code)
        except LinkRefused as refused:
            store.audit(identity.id, "chatgpt:link", outcome=refused.outcome)
            raise HTTPException(refused.status, refused.message) from None
        return providers.status(identity.id)

    @app.delete("/api/v1/account/chatgpt")
    def chatgpt_unlink(request: Request) -> dict[str, Any]:
        identity = me(request)
        secret_box.delete(providers.chatgpt().token_path(settings.user_home(identity.id)))
        providers.chatgpt().catalog_path(settings.user_home(identity.id)).unlink(missing_ok=True)
        store.delete_provider_link(identity.id, "chatgpt")
        providers.forget(identity.id, "chatgpt")
        store.audit(identity.id, "chatgpt:unlink")
        return providers.status(identity.id)

    @app.put("/api/v1/account/claude/key")
    async def claude_key(request: Request, body: ApiKeyBody) -> dict[str, Any]:
        """The person's own Anthropic API key, as the other way in. Anthropic is asked whether it accepts the key before
        it is kept; the key is stored in the person's secret store and never shown again."""
        identity = me(request)
        offered("claude", identity)
        home = settings.user_home(identity.id)
        claude = providers.claude()
        before = secret_box.read(claude.key_path(home))
        secret_box.write(claude.key_path(home), body.key)
        try:
            await claude.check(home)
        except AgentFailure as failure:
            # Not kept: what was there before stays as it was.
            if before:
                secret_box.write(claude.key_path(home), before)
            else:
                secret_box.delete(claude.key_path(home))
            store.audit(identity.id, "claude:key", outcome=failure.code)
            if failure.code == "network_error":
                raise HTTPException(502, failure.message) from None
            raise HTTPException(400, "Anthropic did not accept that API key. Copy it again from the Claude Console "
                                     "(Settings → API keys).") from None
        store.save_provider_link(identity.id, "claude", f"API key …{body.key[-4:]}", "", "API key")
        providers.choose(identity.id, "claude")
        store.audit(identity.id, "claude:key")
        return providers.status(identity.id)

    @app.delete("/api/v1/account/claude")
    def claude_unlink(request: Request) -> dict[str, Any]:
        identity = me(request)
        home = settings.user_home(identity.id)
        claude = providers.claude()
        secret_box.delete(claude.key_path(home))
        store.delete_provider_link(identity.id, "claude")
        providers.forget(identity.id, "claude")
        store.audit(identity.id, "claude:unlink")
        return providers.status(identity.id)

    # Company portals in the person's own Wizard browser ----------------------------------------------------------------
    def portal_browser(request: Request) -> tuple[Identity, PortalBrowser]:
        identity = me(request)
        if services.portals is None or not any(identity.can_use_system(p) for p in portal_ids):
            raise HTTPException(404, "No company portals are configured on this Wizard (Settings → Portals).")
        return identity, services.portals.for_user(identity.id)

    async def portal_action(request: Request, action: str, *args: Any) -> dict[str, Any]:
        identity, browser = portal_browser(request)
        try:
            result = await asyncio.to_thread(getattr(browser, action), *args)
        except PortalError as error:
            raise HTTPException(409, error.message) from None
        if action != "status":
            store.audit(identity.id, f"portals:{action}")
        return result

    @app.get("/api/v1/portals")
    async def portals_status(request: Request) -> dict[str, Any]:
        status = await portal_action(request, "status")
        identity = me(request)
        if services.portal_maps is not None:
            status["maps"] = {p["id"]: services.portal_maps.status(p["id"]) for p in status.get("portals", [])}
            exploration = manager.explorations.get(identity.id)
            status["mapping"] = exploration.public() if exploration else None
        return status

    # Portal maps: Gemini explores a portal in rounds and keeps what it learns (owner, 30 Oct 2026) --------------------
    def map_portal(request: Request, system: str) -> tuple[Identity, Any]:
        identity, browser = portal_browser(request)
        portal = browser.settings.portal(system)
        if portal is None or services.portal_maps is None or not identity.can_use_system(system):
            raise HTTPException(404, f"'{system}' is not a portal configured here (Settings → Portals).")
        return identity, portal

    def map_view(identity: Identity, system: str) -> dict[str, Any]:
        assert services.portal_maps is not None
        exploration = manager.explorations.get(identity.id)
        return {"map": services.portal_maps.status(system),
                "mapping": exploration.public() if exploration and exploration.system == system else None}

    @app.get("/api/v1/portals/{system}/map")
    async def portal_map_status(request: Request, system: str) -> dict[str, Any]:
        identity, portal = map_portal(request, system)
        assert services.portal_maps is not None
        return {**map_view(identity, portal.id), "summary": services.portal_maps.summary(portal.id)}

    # Tasks (tasks.py): instructions from the Wizard repository, run by the person at this PC ---------------------------
    TASK_STATES = {"queued": "running", "running": "running", "succeeded": "done", "failed": "failed", "cancelled": "stopped"}

    def task_owner(request: Request) -> Identity:
        """Tasks save with this PC's knowledge-base write token, so only the person at a single-person install runs them."""
        identity = me(request)
        if not may_publish(identity):
            raise HTTPException(403, "Tasks run on the Wizard installed on your own PC.")
        return identity

    def task_progress(task_id: str, path: str | None) -> dict[str, int] | None:
        """How many of the files in the folder last chosen for a task that goes through every file are done, as its last
        run counted them: the list never walks the folder (a OneDrive or network folder can take minutes)."""
        if not path or services.task_files is None:
            return None
        return services.task_files.kept_counts(task_id, Path(path))

    def task_view(identity: Identity) -> dict[str, Any]:
        found = task_board.tasks()
        runs = task_board.runs()
        rounds = manager.task_rounds.get(identity.id)
        listed = []
        for task in found:
            last = runs.get(task.id) or {}
            row = store.run(identity.id, last["run_id"]) if last.get("run_id") else None
            state = TASK_STATES.get(str(row["status"]), "running") if row else "todo"
            message = row.get("error_message") if row and state == "failed" else None
            if rounds is not None and rounds.work["id"] == task.id and rounds.state == "running":
                state, message = "running", rounds.message  # between two rounds the last one has already finished
            elif row and last.get("outcome") and state != "running":
                state, message = str(last["outcome"]), str(last.get("message") or "") or None
            path = str(last.get("path") or "") or None
            listed.append({"id": task.id, "title": task.title, "summary": task.summary, "added": task.added or None,
                           "state": state, "conversation_id": last.get("conversation_id") if row else None,
                           "at": (row.get("finished_at") or last.get("started_at")) if row else None,
                           "message": message, "input": task.input, "input_label": task.input_label or None,
                           "every_file": task.every_file, "path": path if task.input else None,
                           "round": last.get("round") if (task.every_file or task.repeat) and row else None,
                           "max_runs": task.max_runs if task.repeat else None,
                           "progress": task_progress(task.id, path) if task.every_file else None})
        return {"tasks": listed, "source": "app", "version": settings_pane.installed_build().get("version"),
                "can_save": services.kb_writer is not None, "queue": task_queues.view(identity.id)}

    @app.get("/api/v1/tasks")
    def list_tasks(request: Request, refresh: bool = False) -> dict[str, Any]:
        """The tasks that came with this version (refresh is accepted from older pages and changes nothing)."""
        return task_view(task_owner(request))

    @app.post("/api/v1/tasks/{task_id}/run")
    async def run_task(request: Request, task_id: str, body: TaskRunBody | None = None) -> dict[str, Any]:
        identity = task_owner(request)
        task = task_board.task(task_id)
        if task is None:
            raise HTTPException(404, "No such task.")
        if task_queues.queue(identity.id)["state"] == "running":
            raise HTTPException(429, "Your task queue is running. Add this task to the queue, or stop the queue first.")
        body = body or TaskRunBody()
        path: Path | None = None
        if task.input:  # the folder or file it asks for, on this PC; Gemini reads only inside it (task_files.py)
            assert services.task_files is not None
            try:
                chosen = await asyncio.to_thread(checked_path, task, body.path or "", services.task_files)
            except QueueError as error:
                raise HTTPException(error.status, error.message) from None
            path = chosen
            if task.every_file:
                if body.fresh:
                    services.task_files.reset(task.id, chosen)
                # Off the event loop: a OneDrive or network folder can take long to count, and every other request waits.
                if (await asyncio.to_thread(services.task_files.counts, task.id, chosen))["left"] == 0:
                    raise HTTPException(400, "Every file there is already done. Press Run again to start over.")
        conversation_id = store.create_conversation(identity.id, f"Task: {task.title}"[:80])
        try:
            row = manager.start_task(identity, conversation_id, task.work(path))
        except Busy as busy:
            raise HTTPException(429, str(busy)) from None
        store.audit(identity.id, "tasks:run", run_id=row["id"], detail={"task": task.id, "path_chosen": bool(path),
                                                                        "fresh": body.fresh})
        return task_view(identity)

    # The task queue (task_queue.py): tasks one after another, the next when the one before succeeded. The endpoints are
    # async so the queue changes, and the PC's keep-awake request, stay on the event loop's thread with the runs.
    async def queue_call(request: Request, change: Any) -> dict[str, Any]:
        identity = task_owner(request)
        try:
            outcome = change(identity)
            if asyncio.iscoroutine(outcome):
                await outcome
        except QueueError as error:
            raise HTTPException(error.status, error.message) from None
        return task_view(identity)

    @app.post("/api/v1/tasks/queue")
    async def fill_task_queue(request: Request, body: QueueFillBody) -> dict[str, Any]:
        """Run all (no ids) or Run selected: the queue becomes those tasks, oldest added first; Start runs them."""
        return await queue_call(request, lambda who: task_queues.fill(who.id, body.ids, dict(body.paths)))

    @app.delete("/api/v1/tasks/queue")
    async def clear_task_queue(request: Request) -> dict[str, Any]:
        return await queue_call(request, lambda who: task_queues.clear(who.id))

    @app.post("/api/v1/tasks/queue/start")
    async def start_task_queue(request: Request) -> dict[str, Any]:
        """Start the queue, or Continue it from the task where it stopped."""
        return await queue_call(request, lambda who: task_queues.start(who))

    @app.post("/api/v1/tasks/queue/stop")
    async def stop_task_queue(request: Request) -> dict[str, Any]:
        """Stop the queue and the task it is running."""
        return await queue_call(request, lambda who: task_queues.stop(who))

    @app.post("/api/v1/tasks/queue/items/{key}/move")
    async def move_queued_task(request: Request, key: str, body: QueueMoveBody) -> dict[str, Any]:
        return await queue_call(request, lambda who: task_queues.move(who.id, key, body.by))

    @app.delete("/api/v1/tasks/queue/items/{key}")
    async def remove_queued_task(request: Request, key: str) -> dict[str, Any]:
        return await queue_call(request, lambda who: task_queues.remove(who.id, key))

    @app.put("/api/v1/tasks/selection")
    async def select_tasks(request: Request, body: TaskSelectionBody) -> dict[str, Any]:
        """The tasks ticked for Run selected, kept for this person until the queue starts."""
        return await queue_call(request, lambda who: task_queues.select(who.id, body.ids))

    # The prompt queue (prompt_queue.py): the person's questions one after another, each in a chat of its own, tried again
    # up to twice when it fails. Anyone may queue their own questions; the endpoints are async like the task queue's.
    async def prompt_call(request: Request, change: Any) -> dict[str, Any]:
        identity = me(request)
        try:
            outcome = change(identity)
            if asyncio.iscoroutine(outcome):
                outcome = await outcome
        except PromptQueueError as error:
            raise HTTPException(error.status, error.message) from None
        return outcome

    @app.get("/api/v1/prompts/queue")
    async def prompt_queue_view(request: Request) -> dict[str, Any]:
        return await prompt_call(request, lambda who: prompt_queues.view(who.id))

    @app.post("/api/v1/prompts/queue")
    async def add_prompts(request: Request, body: PromptQueueBody) -> dict[str, Any]:
        """The prompts in the pasted text, cut at the separator chosen, at the end of the queue (also while it runs)."""
        return await prompt_call(request, lambda who: prompt_queues.add(who.id, body.text, body.separator, body.custom))

    @app.delete("/api/v1/prompts/queue")
    async def clear_prompts(request: Request) -> dict[str, Any]:
        return await prompt_call(request, lambda who: prompt_queues.clear(who.id))

    @app.post("/api/v1/prompts/queue/start")
    async def start_prompts(request: Request) -> dict[str, Any]:
        """Start the queue, or Continue it from the prompt where it stopped."""
        return await prompt_call(request, lambda who: prompt_queues.start(who))

    @app.post("/api/v1/prompts/queue/stop")
    async def stop_prompts(request: Request) -> dict[str, Any]:
        """Stop the queue and the question it is running."""
        return await prompt_call(request, lambda who: prompt_queues.stop(who))

    @app.post("/api/v1/prompts/queue/retry-failed")
    async def retry_failed_prompts(request: Request) -> dict[str, Any]:
        """The prompts that failed every try go back to the queue with their tries again."""
        return await prompt_call(request, lambda who: prompt_queues.retry_failed(who.id))

    @app.post("/api/v1/prompts/queue/items/{key}/move")
    async def move_prompt(request: Request, key: str, body: QueueMoveBody) -> dict[str, Any]:
        return await prompt_call(request, lambda who: prompt_queues.move(who.id, key, body.by))

    @app.delete("/api/v1/prompts/queue/items/{key}")
    async def remove_prompt(request: Request, key: str) -> dict[str, Any]:
        return await prompt_call(request, lambda who: prompt_queues.remove(who.id, key))

    @app.post("/api/v1/tasks/{task_id}/queue")
    async def queue_task(request: Request, task_id: str, body: QueueAddBody | None = None) -> dict[str, Any]:
        """Add one task at the end of the queue (with the path it asks for), also while the queue runs."""
        return await queue_call(request, lambda who: task_queues.add(who.id, task_id, (body or QueueAddBody()).path))

    @app.post("/api/v1/portals/{system}/map")
    async def start_mapping(request: Request, system: str) -> dict[str, Any]:
        """Gemini explores the portal in rounds, in a conversation of its own, and keeps what it learns in the map."""
        identity, portal = map_portal(request, system)
        try:
            manager.start_exploration(identity, portal.id, portal.name)
        except Busy as busy:
            raise HTTPException(429, str(busy)) from None
        store.audit(identity.id, "portals:map", system=portal.id)
        return map_view(identity, portal.id)

    @app.post("/api/v1/portals/{system}/map/stop")
    async def stop_mapping(request: Request, system: str) -> dict[str, Any]:
        identity, portal = map_portal(request, system)
        manager.stop_exploration(identity.id)
        return map_view(identity, portal.id)

    @app.post("/api/v1/portals/{system}/map/publish")
    async def publish_map(request: Request, system: str) -> dict[str, Any]:
        identity, portal = map_portal(request, system)
        assert services.portal_maps is not None
        result = await asyncio.to_thread(services.portal_maps.publish, portal.id)
        if result.outcome in ("failed", "not_configured"):
            raise HTTPException(409, result.message)
        store.audit(identity.id, "portals:map_publish", system=portal.id)
        return {**map_view(identity, portal.id), "message": result.message}

    @app.delete("/api/v1/portals/{system}/map")
    async def forget_map(request: Request, system: str) -> dict[str, Any]:
        """The person starts the map again: this PC's copy is deleted (a published copy stays in the knowledge base)."""
        identity, portal = map_portal(request, system)
        exploration = manager.explorations.get(identity.id)
        if exploration and exploration.state == "running" and exploration.system == portal.id:
            raise HTTPException(409, "Stop the mapping first.")
        assert services.portal_maps is not None
        services.portal_maps.forget(portal.id)
        store.audit(identity.id, "portals:map_forget", system=portal.id)
        return map_view(identity, portal.id)

    @app.post("/api/v1/portals/sign-in")
    async def portals_sign_in(request: Request, body: SignInBody | None = None) -> dict[str, Any]:
        """Opens a visible window of Wizard's browser on this PC for the person to sign in: one tab per portal named
        (the ones a read needed, from the yellow bar), or per portal configured when none is (Settings → Portals)."""
        identity = me(request)
        chosen = [p for p in (body.portals if body else None) or [] if p in portal_ids and identity.can_use_system(p)]
        return await portal_action(request, "begin_sign_in", chosen or None)

    @app.post("/api/v1/portals/sign-in/done")
    async def portals_signed_in(request: Request) -> dict[str, Any]:
        return await portal_action(request, "finish_sign_in")

    @app.post("/api/v1/portals/check")
    async def portals_check(request: Request) -> dict[str, Any]:
        return await portal_action(request, "check")

    @app.get("/api/v1/mapping/health")
    async def mapping_health(request: Request) -> dict[str, Any]:
        """How well Wizard knows each platform this person has (Settings → Mapping health, developer mode): coverage by
        maturity state, the last verification, how reads went and the failures still open. Metadata only."""
        identity = me(request)
        return await asyncio.to_thread(health_view, services, identity)

    # The account Wizard signs in to the portals with by itself (owner, 14 Dec 2026): the person's own choice, kept in
    # the secret store on this PC, typed by Wizard's code into the sign-in form and never returned by any endpoint.
    @app.put("/api/v1/portals/account")
    async def portals_save_account(request: Request, body: PortalAccountBody) -> dict[str, Any]:
        return {"account": await portal_action(request, "set_account", body.username, body.password)}

    @app.delete("/api/v1/portals/account")
    async def portals_forget_account(request: Request) -> dict[str, Any]:
        return {"account": await portal_action(request, "clear_account")}

    # Settings pane, model picker and updates (a person's own install only) ----------------------------------------------
    def settings_owner(request: Request) -> Identity:
        identity = me(request)
        if identity.id != OWNER_ID or not settings_pane.editable(settings):
            raise HTTPException(404, "Settings are changed on the PC where Wizard is installed, by the person who uses it.")
        return identity

    def settings_view(identity: Identity) -> dict[str, Any]:
        view = settings_pane.describe(settings)
        # Source order: the data sources this PC has, in the systems list's order, for the person to arrange.
        view["source_order"]["sources"] = [{"id": source, "name": name}
                                           for source, name in systems.sources(settings, services, identity).items()]
        return {**view, "model": providers.runtime_for(identity.id).model, "runtime": runtime.kind,
                "desktop": settings.desktop, "build": settings_pane.installed_build(), "version": __version__,
                "developer_mode": developer_mode.is_on(settings.data_dir)}

    def schedule_restart() -> str:
        request_restart = getattr(app.state, "request_restart", None)
        if request_restart is None:
            return "manual"

        async def when_idle() -> None:
            await asyncio.sleep(1.0)  # let the response reach the page first
            while manager.busy():  # a run, or a task queue between two tasks
                await asyncio.sleep(3)
            log.info("restarting to apply new settings")
            request_restart()

        app.state.pending_restart = asyncio.get_running_loop().create_task(when_idle())
        return "after_run" if manager.busy() else "now"

    @app.get("/api/v1/settings")
    def get_settings(request: Request) -> dict[str, Any]:
        return settings_view(settings_owner(request))

    @app.put("/api/v1/settings")
    async def put_settings(request: Request, body: SettingsBody) -> dict[str, Any]:
        identity = settings_owner(request)
        try:
            result = await asyncio.to_thread(settings_pane.save, settings, dict(body.values))
        except settings_pane.PaneError as error:
            store.audit(identity.id, "settings:update", outcome="refused", detail={"keys": sorted(body.values)})
            raise HTTPException(error.status, str(error)) from None
        changed = result["changed"]
        store.audit(identity.id, "settings:update", detail={"keys": changed})
        return {**settings_view(identity), "changed": changed, "apply": schedule_restart() if changed else "none"}

    @app.post("/api/v1/settings/import")
    async def import_settings(request: Request, body: SettingsImportBody) -> dict[str, Any]:
        """Quick setup's settings file: the person chose it on this PC, the page sends its text. Stored as the tray's
        Import a settings file… stores it (secrets through DPAPI), then Wizard restarts to apply it. The person deletes
        the file they chose; Wizard never sees where it is."""
        identity = settings_owner(request)
        try:
            provision = await asyncio.to_thread(provisioning.import_text, body.text, settings.data_dir)
        except provisioning.ProvisionError as error:
            store.audit(identity.id, "settings:import", outcome="refused")
            raise HTTPException(400, f"Wizard cannot import this file: {error}.") from None
        log.info("settings file imported from Quick setup %r: %d setting(s), %d secret(s)", provision.name,
                 len(provision.settings), len(provision.secrets))
        store.audit(identity.id, "settings:import", detail={"name": provision.name, "settings": sorted(provision.settings),
                                                            "secrets": sorted(provision.secrets)})
        return {"name": provision.name, "settings": len(provision.settings), "secrets": len(provision.secrets),
                "apply": schedule_restart()}

    @app.post("/api/v1/settings/test")
    async def test_settings(request: Request, body: SettingsTestBody) -> dict[str, Any]:
        settings_owner(request)
        try:
            if body.section == "postgres":
                return await asyncio.to_thread(settings_pane.test_postgres, settings, dict(body.values))
            if body.section == "nerp":
                return await asyncio.to_thread(settings_pane.test_nerp, settings, dict(body.values))
            if body.section == "metronome":
                return await asyncio.to_thread(settings_pane.test_metronome, settings, dict(body.values),
                                               metronome_transport)
            if body.section == "dashboards":
                return await asyncio.to_thread(settings_pane.test_dashboards, settings, dict(body.values))
            if body.section == "site":
                result = await asyncio.to_thread(settings_pane.test_site, settings, dict(body.values))
                if result.get("commit") or result.get("feedback") is not None:
                    store.audit(OWNER_ID, "site:feedback", outcome="ok" if result.get("feedback") else "refused",
                                detail={"commit": result.get("commit")})
                return result
            return await asyncio.to_thread(settings_pane.test_knowledge, settings, dict(body.values))
        except settings_pane.PaneError as error:
            return {"ok": False, "message": str(error)}

    # Developer mode (developer_mode.py): the person at this PC shows Tasks and the other developer settings with the PIN.
    @app.post("/api/v1/developer-mode")
    async def developer_mode_on(request: Request, body: DeveloperModeBody) -> dict[str, Any]:
        identity = settings_owner(request)
        if not developer_mode.pin_matches(body.pin):
            store.audit(identity.id, "developer_mode:on", outcome="refused")
            await asyncio.sleep(1.0)  # one guess a second
            raise HTTPException(403, "That PIN is not right.")
        await asyncio.to_thread(developer_mode.turn_on, settings.data_dir)
        store.audit(identity.id, "developer_mode:on")
        log.info("developer mode turned on")
        return {"developer_mode": True}

    @app.delete("/api/v1/developer-mode")
    async def developer_mode_off(request: Request) -> dict[str, Any]:
        identity = settings_owner(request)
        await asyncio.to_thread(developer_mode.turn_off, settings.data_dir)
        store.audit(identity.id, "developer_mode:off")
        log.info("developer mode turned off")
        return {"developer_mode": False}

    update_cache: dict[str, tuple[float, dict[str, Any]]] = {}

    @app.get("/api/v1/updates")
    async def updates(request: Request, refresh: bool = False) -> dict[str, Any]:
        settings_owner(request)
        cached = update_cache.get("latest")
        if cached and not refresh and time.time() - cached[0] < 300:
            return cached[1]
        result = await asyncio.to_thread(settings_pane.check_update, settings)
        update_cache["latest"] = (time.time(), result)
        return result

    # Internal tool API for MCP shims -------------------------------------------------------------------------------------
    def internal_run(request: Request) -> Any:
        if not _is_loopback(request.client.host if request.client else None):
            raise HTTPException(403, "Internal API is loopback only.")
        header = request.headers.get("authorization", "")
        claims = verify(settings.session_secret, "run", header[7:] if header.lower().startswith("bearer ") else None)
        if not claims:
            raise HTTPException(401, "Invalid run token.")
        run = manager.active.get(str(claims["r"]))
        if run is None or run.identity.id != claims["u"]:
            raise HTTPException(409, "Run is not active.")
        return run

    @app.get("/internal/v1/tools")
    def internal_tools(request: Request, scope: str | None = None) -> dict[str, Any]:
        return {"tools": manager.describe(internal_run(request), scope)}

    @app.post("/internal/v1/tools/{name}")
    async def internal_call(request: Request, name: str, body: InternalCall) -> dict[str, Any]:
        run = internal_run(request)
        spec = registry.specs.get(name)
        if spec and body.scope and spec.scope != body.scope:
            return {"ok": False, "text": json.dumps({"error": {"code": "wrong_server", "message": f"{name} is not served here."}})}
        outcome = await manager.execute_tool(run.id, name, body.arguments)
        return {"ok": outcome.ok, "text": outcome.as_text()}

    # Desktop control API for WizardBar ----------------------------------------------------------------------------------
    def desktop_control(request: Request) -> None:
        if not settings.control_token:
            raise HTTPException(404, "Not available.")
        if not _is_loopback(request.client.host if request.client else None):
            raise HTTPException(403, "Desktop control is loopback only.")
        if not hmac.compare_digest(request.headers.get("x-wizard-control", ""), settings.control_token):
            raise HTTPException(401, "Invalid control token.")

    @app.get("/internal/v1/desktop/status")
    def desktop_status(request: Request) -> dict[str, Any]:
        desktop_control(request)
        return {"version": __version__, "runtime": runtime.kind, "active_runs": len(manager.active),
                "knowledge_base": knowledge_status(), "provision": settings.provision,
                "postgres": bool(services.postgres), "content": "knowledge base" if kb else
                ("folder" if settings.content_dir else "synthetic"),
                # The tray shows Sync the knowledge base now and Export settings… only in developer mode.
                "developer_mode": developer_mode.is_on(settings.data_dir)}

    @app.post("/internal/v1/desktop/sync")
    async def desktop_sync(request: Request) -> dict[str, Any]:
        desktop_control(request)
        result = await asyncio.to_thread(knowledge_sync.sync, kb, settings.data_dir, proxy=settings.github_proxy)
        # Asked for by the person at this PC: restart now unless a question is running (then when it finishes).
        restarting = result.ok and bool(knowledge_status().get("restart_pending")) and restart_if_idle(0)
        return {"outcome": result.outcome, "message": result.message, "commit": result.commit, "restarting": restarting,
                "knowledge_base": knowledge_status()}

    @app.post("/internal/v1/desktop/drop")
    def desktop_drop(request: Request, body: DropBody) -> dict[str, Any]:
        """Files the person dropped on the button or the panel: the page may attach each once, from where it is."""
        desktop_control(request)
        return {"files": [manager.attachments.grant(path[:1000]) for path in body.paths]}

    @app.post("/internal/v1/desktop/export")
    def desktop_export(request: Request) -> dict[str, Any]:
        """Export settings… in WizardBar's menu: this PC's settings as a provisioning file, which WizardBar saves where the
        person chooses. It holds passwords in plain text, so only WizardBar on this PC may ask (the control token)."""
        desktop_control(request)
        try:
            exported = settings_pane.export(settings)
        except (settings_pane.PaneError, provisioning.ProvisionError) as error:
            return {"error": str(error)}
        log.info("settings exported: %d setting(s), %d secret(s)", len(exported["settings"]), len(exported["secrets"]))
        return exported

    @app.post("/internal/v1/desktop/stop")
    def desktop_stop(request: Request) -> dict[str, Any]:
        desktop_control(request)
        request_stop = getattr(app.state, "request_stop", None)
        if request_stop is None:
            raise HTTPException(409, "This service was not started by the desktop app.")
        request_stop()
        return {"stopping": True}

    # Frontend ----------------------------------------------------------------------------------------------------------
    @app.get("/{path:path}", include_in_schema=False)
    def frontend(path: str) -> Response:
        if path.startswith(("api/", "internal/")):
            raise HTTPException(404, "Not found.")
        dist = settings.web_dist.resolve()
        index = dist / "index.html"
        if path.startswith("assets/"):
            target = (dist / path).resolve()
            if dist in target.parents and target.is_file():
                return FileResponse(target, headers={"Cache-Control": "public, max-age=31536000, immutable"})
            raise HTTPException(404, "Not found.")
        if index.is_file():
            return FileResponse(index, headers={"Cache-Control": "no-cache"})
        return HTMLResponse("<!doctype html><title>Wizard</title><p>The web app is not built yet. Run "
                            "<code>npm --prefix apps/web run build</code>, or use the Vite dev server.</p>")

    return app


def _secure(response: Response) -> Response:
    for key, value in SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    return response


def public_memory(memory: dict[str, Any]) -> dict[str, Any]:
    return {k: memory[k] for k in ("id", "text", "run_id", "created_at")}


def _sse(event: dict[str, Any]) -> str:
    return f"id: {event['seq']}\ndata: {json.dumps(event, default=str)}\n\n"
