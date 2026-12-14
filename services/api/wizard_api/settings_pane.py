"""The settings pane: the settings a person may change on their own PC (Gemini, the run limits, the knowledge base, the
read-only database, the dashboards folder, Metronome, the portals, the source order, attached files, the proxy,
diagnostics), where each value comes from, saving, and connection tests. Every setting Wizard reads that is not about
the install itself (its folders, port and sign-in mode, set by the installer) or a developer's test is here (owner, 13 Nov
2026: "Wizard should have all its configuration settings in the settings pane").

Values are saved to this PC's store (provisioning.update_local; secrets through the SecretBox). A key that the PC's .env
also sets is removed from .env on save, so the new value applies and no password stays there in plain text. A key set
in the environment is shown but cannot be changed here. A secret is never sent back: the pane only learns whether it is
set. Every save is validated by loading the settings again; an invalid change is rolled back."""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from wizard_agent import outbound
from wizard_connectors import dashboards, portals
from wizard_connectors.metronome import MetronomeConfigError
from wizard_connectors.metronome import settings_from as metronome_settings
from wizard_connectors.paths import ROOT
from wizard_connectors.pg import PgError, PgSettings
from wizard_connectors.pg import settings_from as pg_settings

from . import knowledge_sync, provisioning, source_order
from .config import MAX_RUN_TIMEOUT_S, MAX_TOOL_CALLS, PICKER_KEYS, ConfigError, Settings, load_settings, read_env_file
from .metronome_client import MetronomeClient


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    section: str
    help: str = ""
    placeholder: str = ""
    choices: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()  # what the person sees for each choice, when not the stored word itself
    # A number between low and high, in `unit`. The pane shows it in that unit and stores it times `scale` (a time limit
    # in minutes, stored in seconds as Wizard reads it).
    low: int | None = None
    high: int | None = None
    scale: int = 1
    unit: str = ""

    @property
    def secret(self) -> bool:
        return provisioning.is_secret(self.key)

    def shown(self, stored: str | None) -> str | None:
        """A stored number in the unit the pane shows (1800 seconds: "30" minutes)."""
        if not stored or self.scale == 1:
            return stored
        try:
            return f"{round(float(stored) / self.scale, 2):g}"
        except ValueError:
            return stored

    def stored(self, text: str) -> str:
        """A number typed in the pane, checked against its bounds, as Wizard stores it."""
        try:
            number = float(text.replace(" ", ""))
        except ValueError:
            raise PaneError(f"{self.label} must be a number") from None
        if self.scale == 1 and not number.is_integer():
            raise PaneError(f"{self.label} must be a whole number")
        if not (self.low or 0) <= number <= (self.high or 0):
            raise PaneError(f"{self.label} must be between {self.low:,} and {self.high:,} {self.unit}".rstrip())
        return str(round(number * self.scale))


SECTIONS = [
    ("gemini", "Gemini", "The model answers under your own sign-in: Google's for Gemini, and the others people may "
                         "choose in Account (ChatGPT, Claude)."),
    ("runs", "Runs", "How long one answer may take and how many tool calls it may make: backstops for a run that goes "
                     "astray, not budgets. Before the time limit Gemini is told to stop gathering data and answer, so a "
                     "long run still ends with an answer. Each question, queued prompt and round of a task or a portal "
                     "map has its own."),
    ("knowledge", "Knowledge base", "The private GitHub repository Wizard reads its company notes from."),
    ("site", "Pages site", "Brain and Cases, two pages of their own on the company GitHub's Pages, published from this PC "
                           "with the knowledge base's write token. With a feedback token, people rate the answers of the "
                           "Cases and answer its quiz, anonymously."),
    ("postgres", "Company database", "A read-only PostgreSQL account for Gemini's SQL questions."),
    ("nerp", "NERP", "NERP's views on their own PostgreSQL server: one database, one schema, views only, read with a "
                     "read-only account. Gemini queries only those views; each view's dataset note in the knowledge base "
                     "says what a row is, so questions go straight to the right columns."),
    ("dashboards", "Dashboards", "The team's HTML dashboards, kept in repositories on the company GitHub: the database's "
                                 "data with the team's business logic, which Gemini reads first when one covers the "
                                 "question. Find dashboards lists what the token finds; the task Map the dashboards "
                                 "(Settings → Tasks) writes each one's note in the knowledge base."),
    ("metronome", "Metronome", "Recurring extractions: Metronome emails a table on a schedule, as Flows owned by its "
                               "Wizard user."),
    ("portals", "Portals", "ASAP, GSCM and the Big Data Portal (its information catalog and Superset), read by Gemini in "
                           "Wizard's own browser on this PC, signed in as you. Sign in once in the window Wizard opens; "
                           "it then works in the background."),
    ("sources", "Source order", "Where Wizard starts: the data sources in the company's order, what each is for, and "
                                "which it uses only when asked. Gemini starts with the first source that holds what is "
                                "asked and goes further only for what it lacks. One order for the whole company: Export "
                                "settings… carries it."),
    ("attachments", "Attached files", "PowerPoint, Excel, Word, email and CSV files attached to a question, read on this "
                                      "PC (through Office when it is installed)."),
    ("network", "Network", "Only if Wizard cannot reach Google or GitHub on its own."),
    ("diagnostics", "Diagnostics", "For finding out why an answer failed."),
]
FIELDS = [
    Field("GOOGLE_CLOUD_PROJECT", "Google Cloud project", "gemini", "Your organisation's Gemini project, if it has one."),
    Field("WIZARD_GOOGLE_DOMAINS", "Company Google domains", "gemini", "Only these accounts may link, e.g. company.com.",
          "company.com"),
    Field("WIZARD_GEMINI_THINKING", "Thinking", "gemini", "How much Gemini thinks before each step: high gives the best "
          "answers, low is faster. Model default sends no setting.", "high", ("high", "low", "none"),
          ("High", "Low", "Model default")),
    Field("WIZARD_MODEL_PROVIDERS", "Sign-ins people may use", "gemini", "Whose model may answer, each under the "
          "person's own sign-in: gemini, chatgpt, claude-code (their own Claude Code, on their own PC), claude (their own "
          "Anthropic API key). List only the ones your company allows; gemini is always one.",
          "gemini, chatgpt, claude-code, claude"),
    Field("WIZARD_CHATGPT_MODELS", "ChatGPT models", "gemini", "The models Account offers when the ChatGPT account's own "
          "list cannot be read, separated by commas; the first is the default.",
          "gpt-6.2-sol, gpt-6.2-astra, gpt-6-astra, gpt-5.5"),
    Field("WIZARD_CODEX_CLIENT_VERSION", "Codex version for the ChatGPT model list", "gemini", "OpenAI lists an "
          "account's models by the version of its Codex program. Wizard names a recent one; raise it when a new model "
          "is missing from the list.", "0.166.0"),
    Field("WIZARD_CLAUDE_CODE", "Claude Code program", "gemini", "The full path of the claude program on this PC, when "
          "Wizard does not find it where its installers put it.", r"C:\Users\you\.local\bin\claude.exe"),
    Field("WIZARD_CLAUDE_CODE_MODELS", "Claude Code models", "gemini", "The models Account offers for Claude Code, "
          "separated by commas: Claude Code's own names (fable, opus, sonnet, haiku) or full model ids; default leaves "
          "the choice to the person's plan. The first is the default.", "default, fable, opus, sonnet, haiku"),
    Field("WIZARD_CLAUDE_MODELS", "Claude API models", "gemini", "The models Account offers with an Anthropic API key, "
          "separated by commas; the first is the default.",
          "claude-opus-5-5, claude-sonnet-5-5, claude-haiku-5-5, claude-fable-5-2"),
    Field("WIZARD_USAGE_GUARD", "Usage guard", "gemini", "How much of a ChatGPT or Claude plan one answer, and one "
          "day's answers, may use before Wizard stops the gathering and has the answer written, for people who have not "
          "chosen themselves (the model menu beside the question box). Careful: about 400k weighted tokens an answer and "
          "3M a day; Standard: 1M and 8M; Generous: 3M and 30M. Gemini is not counted.", "standard",
          ("careful", "standard", "generous", "off"), ("Careful", "Standard", "Generous", "Off")),
    Field("WIZARD_RUN_TIMEOUT_S", "Time limit per run", "runs", f"Up to {MAX_RUN_TIMEOUT_S // 60} minutes "
          f"({MAX_RUN_TIMEOUT_S // 3600} hours). In its last minutes Gemini stops gathering data and writes its answer "
          "with what it has.", "30", low=1, high=MAX_RUN_TIMEOUT_S // 60, scale=60, unit="minutes"),
    Field("WIZARD_MAX_TOOL_CALLS", "Tool calls per run", "runs", f"Up to {MAX_TOOL_CALLS:,}. A run ends at whichever "
          "limit comes first, so a longer time limit may need more tool calls too. A round of a task that goes through "
          "every file makes at most 100, a round of a portal map 80.", "150", low=1, high=MAX_TOOL_CALLS, unit="calls"),
    Field("WIZARD_MAX_CONCURRENT_RUNS", "Runs at the same time", "runs", "A question, the prompt queue, a task and a "
          "portal map can run side by side (one of each); beyond this number the others wait for a free place.", "8",
          low=1, high=64, unit="runs"),
    Field("WIZARD_REPORT_RETENTION_DAYS", "Keep answer reports for", "runs", "The dated report behind an answer's link; "
          "after this its link says the report expired.", "30", low=1, high=3650, unit="days"),
    Field("WIZARD_KB_REPO", "Repository", "knowledge", "owner/name of the private repository.", "acme/wizard-content"),
    Field("WIZARD_KB_TOKEN", "Read-only token", "knowledge", "Fine-grained token: that repository only, Contents read.",
          "github_pat_…"),
    Field("WIZARD_KB_WRITE_TOKEN", "Write token (PAT)", "knowledge",
          "Lets Wizard save what it learns to this repository: the notes tasks write and the portal maps; Test "
          "connection gives an empty repository its first commit. Fine-grained token: resource "
          "owner the organisation, that repository only, Contents read and write (GitHub preselects \"Read-only\": choose "
          "\"Read and write\"; organisations may refuse classic tokens). Kept on this PC only.", "github_pat_…"),
    Field("WIZARD_KB_REF", "Branch", "knowledge", "", "main"),
    Field("WIZARD_KB_PATH", "Folder in the repository", "knowledge", "Leave empty when the notes are at the root.", ""),
    Field("WIZARD_KB_SYNC_MINUTES", "Check for changes every (minutes)", "knowledge", "0 checks only at start-up.", "30"),
    Field("WIZARD_SITE_REPO", "Repository", "site", "Empty: the knowledge base's repository. Another one needs the write "
          "token to cover it too.", "acme/wizard-content"),
    Field("WIZARD_SITE_BRANCH", "Branch", "site", "Never the notes' branch. On GitHub, Settings → Pages: Deploy from a "
          "branch, this branch, / (root).", "gh-pages"),
    Field("WIZARD_SITE_URL", "Site address", "site", "The address GitHub shows under Settings → Pages, so Wizard can link "
          "the pages.", "https://pages.github.example.com/acme/wizard-content/"),
    Field("WIZARD_FEEDBACK_REPO", "Feedback repository", "site", "Where the Cases site keeps the ratings, comments and quiz "
          "answers people send, one issue each: a private repository of its own, never the knowledge base's. Empty: "
          "wizard-feedback beside the site's repository.", "acme/wizard-feedback"),
    Field("WIZARD_FEEDBACK_TOKEN", "Feedback token", "site", "The site's pages send with it, so everyone who can open the "
          "site can read it: make it a fine-grained token, resource owner the organisation, only the feedback "
          "repository, Issues \"Read and write\" and nothing else. Wizard refuses a classic token or one that can change "
          "files. Turn feedback on checks it and puts it on the Cases site.", "github_pat_…"),
    Field("WIZARD_FEEDBACK_PIN", "Admin PIN", "site", "Opens the admin pane on the Cases site (top right): everyone's "
          "comments and quiz answers, and edits to the cases. It only hides the pane: it is not a password.", "2323"),
    Field("WIZARD_PG_NAME", "Name people see", "postgres", "Shown in the app and in answers' sources.", "AI Team Database"),
    Field("WIZARD_PG_HOST", "Server", "postgres", "", "db.company.example"),
    Field("WIZARD_PG_PORT", "Port", "postgres", "", "5432"),
    Field("WIZARD_PG_DATABASE", "Database", "postgres", "", "postgres"),
    Field("WIZARD_PG_USER", "User (read-only)", "postgres", "", "wizard_ro"),
    Field("WIZARD_PG_PASSWORD", "Password", "postgres"),
    Field("WIZARD_PG_SSLMODE", "SSL", "postgres", "", "prefer",
          ("disable", "prefer", "require", "verify-ca", "verify-full")),
    Field("WIZARD_PG_SCHEMAS", "Schemas Wizard may query", "postgres",
          "Separated by commas. Gemini's queries may read only these schemas (and pg_catalog and information_schema for "
          "metadata); a query that reads any other, also through a view, is refused. Empty: every schema the account can "
          "read.", "reporting"),
    Field("WIZARD_NEWS_TABLE", "News table (Brain page)", "postgres", "schema.name of the table an automation fills with "
          "news, when it is not the readable table or view called news.", "public.news"),
    Field("WIZARD_NEWS_DATABASE", "News database", "postgres", "Empty: the database above.", ""),
    Field("WIZARD_NERP_NAME", "Name people see", "nerp", "Shown in the app and in answers' sources.", "NERP"),
    Field("WIZARD_NERP_HOST", "Server", "nerp", "Its host name, host:port, or a postgresql:// address (a database in it "
          "fills Database; never a password).", "nerp-db.company.example"),
    Field("WIZARD_NERP_PORT", "Port", "nerp", "", "5432"),
    Field("WIZARD_NERP_DATABASE", "Database", "nerp", "The only database Wizard reads on that server.", "nerp"),
    Field("WIZARD_NERP_SCHEMA", "Schema", "nerp", "The only schema: Gemini's queries may name only its views (and "
          "materialized views); a table, another schema or the catalog is refused.", "reporting"),
    Field("WIZARD_NERP_VIEWS", "Views Wizard may query", "nerp",
          "Separated by commas. Gemini (and every NERP task) may list, read and query only these views of the schema; "
          "any other is refused. Empty: every view of the schema the account can read.", "sellout_daily_v, spend_v"),
    Field("WIZARD_NERP_USER", "User (read-only)", "nerp", "An account that can read those views only.", "wizard_nerp_ro"),
    Field("WIZARD_NERP_PASSWORD", "Password", "nerp"),
    Field("WIZARD_NERP_SSLMODE", "SSL", "nerp", "", "prefer", ("disable", "prefer", "require", "verify-ca", "verify-full")),
    Field("WIZARD_DASHBOARDS_TOKEN", "Read-only token", "dashboards", "A token that can read the dashboards' "
          "repositories on the company GitHub. Wizard reads every repository its account owns or is a collaborator on, "
          "unless Repositories names them. A settings file carries it to every PC, so make it read-only: a fine-grained "
          "token, resource owner the organisation that owns the repositories, Contents \"Read-only\" (and Pages "
          "\"Read-only\" for the pages' addresses). A classic token (scope repo) reads repositories of several owners, "
          "but it can also write to them.", "github_pat_…"),
    Field("WIZARD_DASHBOARDS_REPOS", "Repositories", "dashboards", "Empty: every repository the token's account owns or "
          "is a collaborator on. Or only these, separated by commas: owner/name, or owner/* for all of an "
          "organisation's (an address on the company GitHub is fine).", "sales-bi/weekly-kpi, finance-bi/*"),
    Field("WIZARD_DASHBOARDS_NAME", "Name people see", "dashboards", "Shown in the systems list and in answers' sources.",
          "Dashboards"),
    Field("WIZARD_METRONOME_URL", "Address", "metronome", "Metronome on the office network.", "http://10.0.0.5:8000"),
    Field("WIZARD_METRONOME_CLIENT_KEY", "Wizard's key", "metronome",
          "Signed in to Metronome as the Wizard user; scripts/metronome_link.py makes one on the Metronome host PC."),
    Field("WIZARD_METRONOME_USER", "Metronome user", "metronome", "Every Flow Wizard creates belongs to this user.",
          "Wizard"),
    Field("WIZARD_PORTAL_ASAP_URL", "ASAP address", "portals", "The page you open ASAP with.", "https://asap.company.example/"),
    Field("WIZARD_PORTAL_GSCM_URL", "GSCM address", "portals", "The page you open GSCM with.", "https://gscm.company.example/"),
    Field("WIZARD_PORTAL_BDP_CATALOG_URL", "Big Data Portal: information catalog", "portals",
          "Where you search for tables and request access to them.", "https://catalog.company.example/"),
    Field("WIZARD_PORTAL_BDP_URL", "Big Data Portal: Superset", "portals", "Where you query the tables (SQL Lab).",
          "https://superset.company.example/"),
    Field("WIZARD_BROWSER", "Browser", "portals", "Wizard uses its own profile of this browser, never your everyday one.",
          "chrome", ("chrome", "msedge")),
    Field("WIZARD_PORTAL_HOSTS", "Other hosts the portals need", "portals",
          "Only when sign-in or a portal uses a host outside the company domain, e.g. login.microsoftonline.com.", ""),
    Field("WIZARD_PORTAL_KEEP_SIGNED_IN_H", "Keep portals signed in", "portals",
          "For this long after Wizard last read a portal, it touches the portal every few minutes so the portal does "
          "not end your sign-in for inactivity, and leaves its background browser running meanwhile. 0 switches it "
          "off: the browser closes after ten minutes and you sign in again more often.", "8", low=0,
          high=portals.MAX_KEEP_SIGNED_IN_H, unit="hours"),
    Field(source_order.KEY, "Order", "sources", "Move a source up or down, put it on the same level as the one above, "
          "say in a line what it is for, or keep it for when someone asks. A source not listed (a portal set up later) "
          "comes last."),
    Field("WIZARD_ATTACHMENT_FOLDERS", "Folders under From this PC", "attachments", "Separated by ;. Wizard lists their "
          "recent files and reads each where it is, which protected files need. Empty: your Downloads, Desktop and "
          "Documents; none turns From this PC off. This PC's own: a settings file never carries it.",
          "C:\\Users\\you\\Downloads;C:\\Users\\you\\Documents"),
    Field("WIZARD_MAX_ATTACHMENT_MB", "Largest file", "attachments", "Up to 500 MB.", "50", low=1, high=500, unit="MB"),
    Field("WIZARD_ATTACHMENT_TIMEOUT_S", "Time limit per file", "attachments", "How long reading one file may take, so a "
          "password prompt left open in Office does not hold up the question.", "180", low=10, high=3600,
          unit="seconds"),
    Field("WIZARD_ATTACHMENT_OFFICE", "Read Office files", "attachments", "Without Office, Wizard reads only plain .docx, "
          ".pptx and .xlsx files.", "auto", ("auto", "never"), ("With Office when it is installed", "Without Office")),
    Field("WIZARD_PROXY", "Proxy", "network", "For Google (Gemini) and the app's updates: http://host:port, or direct. "
          "Empty: the proxy in your Gemini CLI settings, else the Windows proxy settings.", ""),
    Field("WIZARD_GITHUB_PROXY", "Company GitHub proxy", "network", "For the company GitHub (the knowledge base, the "
          "portal maps and the dashboards): http://host:port, or direct. Empty: the route Windows and Edge take to it.", ""),
    Field("WIZARD_DIAGNOSTICS", "Diagnostics in the app", "diagnostics", "Every run's full diagnostics and the server log "
          "(Log), for whoever looks after Wizard on this PC.", "true", ("true", "false"), ("Shown", "Hidden")),
]
BY_KEY = {f.key: f for f in FIELDS}
DASHBOARD_REPOS = "WIZARD_DASHBOARDS_REPOS"
MAX_CHARS = 2000
# Values longer than one ordinary line: the source order holds a "use it for" line per source.
LONG = {source_order.KEY: source_order.MAX_CHARS}


class PaneError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def editable(settings: Settings) -> bool:
    """Only a single-person install edits its own settings: never a shared server behind SSO."""
    return settings.home is not None and settings.auth_mode == "fixture" and (settings.install_mode or settings.desktop)


def _environ() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k.startswith(("WIZARD_", "GOOGLE_CLOUD_PROJECT")) and v}


def _layers(settings: Settings) -> list[tuple[str, dict[str, str]]]:
    """(source, values) from the strongest to the weakest."""
    env_file = read_env_file(settings.env_file) if settings.env_file else {}
    local = provisioning.load(settings.data_dir, layer="local")
    company = provisioning.load(settings.data_dir)
    return [("environment", _environ()), ("env_file", {k: v for k, v in env_file.items() if v}),
            ("this_pc", local.values() if local else {}), ("company", company.values() if company else {})]


def describe(settings: Settings) -> dict[str, Any]:
    layers = _layers(settings)
    fields = []
    for f in FIELDS:
        source, value = next(((name, values[f.key]) for name, values in layers if f.key in values), ("default", ""))
        from_company = next((values.get(f.key) for name, values in layers if name == "company"), None)
        fields.append({"key": f.key, "label": f.label, "section": f.section, "help": f.help, "placeholder": f.placeholder,
                       "choices": list(f.choices), "choice_labels": list(f.labels), "secret": f.secret, "source": source,
                       "value": None if f.secret else f.shown(value), "set": bool(value),
                       "company_value": bool(from_company) if f.secret else f.shown(from_company),
                       "editable": source != "environment",
                       **({"number": {"low": f.low, "high": f.high, "unit": f.unit, "whole": f.scale == 1}}
                          if f.low is not None else {})})
    company_file = provisioning.status(settings.data_dir)
    return {"sections": [{"id": i, "title": t, "about": a} for i, t, a in SECTIONS], "fields": fields,
            "company_file": {"name": company_file.get("name"), "imported_at": company_file.get("imported_at")}
            if company_file.get("imported") else None,
            "restart": "automatic" if settings.desktop else "manual",
            "source_order": {"default": source_order.view(None), "max_use": source_order.MAX_USE}}


def _clean(changes: dict[str, Any]) -> dict[str, str | None]:
    cleaned: dict[str, str | None] = {}
    for key, value in changes.items():
        if key not in BY_KEY:
            raise PaneError(f"{key} is not a setting the pane can change")
        if value is not None and not isinstance(value, str | int):
            raise PaneError(f"{key} must be text")
        text = None if value is None else str(value).strip()
        if text and ("\n" in text or "\r" in text or len(text) > LONG.get(key, MAX_CHARS)):
            raise PaneError(f"{key} must be one line")
        field = BY_KEY[key]
        if text and field.choices and text not in field.choices:
            raise PaneError(f"{field.label} must be one of {', '.join(field.choices)}")
        if text and field.low is not None:
            text = field.stored(text)
        if text and key == source_order.KEY:
            try:  # stored as Wizard writes it: compact, validated
                text = source_order.render(source_order.parse(text) or ())
            except source_order.OrderError as error:
                raise PaneError(f"Source order: {error}") from None
        cleaned[key] = text
    return cleaned


def _remove_from_env_file(path: Path, keys: set[str]) -> bool:
    if not keys or not path.is_file():
        return False
    lines = path.read_text(encoding="utf-8-sig").splitlines(keepends=True)
    kept = [line for line in lines if not (("=" in line) and line.split("=", 1)[0].strip() in keys
                                           and not line.lstrip().startswith("#"))]
    if len(kept) == len(lines):
        return False
    path.write_text("".join(kept), encoding="utf-8")
    return True


def save(settings: Settings, changes: dict[str, Any]) -> dict[str, Any]:
    """Save changes (None = keep a secret as it is; "" = back to the company value or the default). Returns the keys
    that were written. Raises PaneError when the result would not load."""
    cleaned = _clean(changes)
    environ = _environ()
    locked = [k for k in cleaned if k in environ]
    if locked:
        raise PaneError(f"{', '.join(locked)} is set by an environment variable on this PC; change it there", 409)
    updates = {k: v for k, v in cleaned.items() if not (BY_KEY[k].secret and v is None)}
    if updates.get(DASHBOARD_REPOS):  # owner/name, one way of writing it: addresses and spaces become a plain list
        try:
            updates[DASHBOARD_REPOS] = ", ".join(dashboards.repo_list(str(updates[DASHBOARD_REPOS])))
        except ValueError as error:
            raise PaneError(f"Dashboards → Repositories: {error}") from None
    if not updates:
        return {"changed": []}
    local_folder = provisioning.folder(settings.data_dir, "local")
    backup = local_folder.with_name(local_folder.name + ".previous")
    shutil.rmtree(backup, ignore_errors=True)
    if local_folder.is_dir():
        shutil.copytree(local_folder, backup)
    env_text = settings.env_file.read_text(encoding="utf-8-sig") if settings.env_file and settings.env_file.is_file() else None
    try:
        provisioning.update_local(settings.data_dir, updates)
        if settings.env_file:
            _remove_from_env_file(settings.env_file, set(updates))
        load_settings(home=settings.home)
    except (ConfigError, provisioning.ProvisionError) as error:
        shutil.rmtree(local_folder, ignore_errors=True)
        if backup.is_dir():
            backup.rename(local_folder)
        if env_text is not None and settings.env_file:
            settings.env_file.write_text(env_text, encoding="utf-8")
        raise PaneError(f"Not saved: {error}") from None
    finally:
        shutil.rmtree(backup, ignore_errors=True)
    return {"changed": sorted(updates)}


def export(settings: Settings) -> dict[str, Any]:
    """This PC's settings as a provisioning file for another PC (owner, 30 Oct 2026: "I want to export my settings file
    basically. and import it there"): the company file's keys and every Settings field, each with the value this PC uses
    (environment > .env > this PC > company file), passwords and tokens included in plain text: the person saves it and
    imports it on the other PC. Per-PC values and the knowledge base's write token are left out, as from any
    provisioning file (provisioning.LOCAL_ONLY, PC_CHOSEN); so is the Gemini sign-in, which is never a setting."""
    layers = _layers(settings)
    company = layers[-1][1]
    wanted = set(company) | set(BY_KEY)
    values: dict[str, str] = {}
    for source, layer in reversed(layers):  # weakest first
        values.update({k: v for k, v in layer.items() if not (source == "this_pc" and k in PICKER_KEYS)})
    kept = {k: v for k, v in values.items() if k in wanted and v and provisioning.KEY.match(k)
            and k not in provisioning.LOCAL_ONLY and k not in provisioning.PC_CHOSEN}
    if not kept:
        raise PaneError("This PC has no settings to export yet.")
    name = provisioning.status(settings.data_dir).get("name") or "Wizard"
    text = provisioning.render(kept, f"{name} (exported)")
    return {"text": text, "settings": sorted(k for k in kept if not provisioning.is_secret(k)),
            "secrets": sorted(k for k in kept if provisioning.is_secret(k)),
            "left_out": sorted(k for k in provisioning.PC_CHOSEN if values.get(k) and provisioning.is_secret(k))}


def _candidate(settings: Settings, proposed: dict[str, Any]) -> dict[str, str]:
    """Effective values if the proposed changes were saved (a secret left empty keeps the stored one)."""
    cleaned = _clean(proposed)
    values: dict[str, str] = {}
    for _, layer in reversed(_layers(settings)):
        values.update(layer)
    for key, value in cleaned.items():
        if value is None and BY_KEY[key].secret:
            continue
        if value:
            values[key] = value
        else:
            values.pop(key, None)
    return values


def test_postgres(settings: Settings, proposed: dict[str, Any]) -> dict[str, Any]:
    from wizard_connectors.pg import Pg8000Session
    values = _candidate(settings, proposed)
    try:
        target: PgSettings | None = pg_settings({k: v for k, v in values.items() if k.startswith("WIZARD_PG_")}, {})
    except PgError as error:
        return {"ok": False, "message": str(error)}
    if target is None:
        return {"ok": False, "message": "Fill in at least the server and the user."}
    try:
        session = Pg8000Session(target, application_name="wizard-settings-test")
        row = session.rows("SELECT current_user AS who, current_setting('transaction_read_only') AS ro, version() AS v")[0]
        session.close()
    except PgError as error:
        return {"ok": False, "message": f"Could not connect: {error}"}
    return {"ok": True, "message": f"Connected as {row['who']} to {target.database} on {target.host}; this session is "
                                   f"read-only: {row['ro']}. {str(row['v']).split(',')[0]}."}


def test_nerp(settings: Settings, proposed: dict[str, Any]) -> dict[str, Any]:
    """Connect with the NERP settings typed, read-only, and say what Wizard would see: the views of the schema, and
    whether the account can also read tables there (it should read views only)."""
    from wizard_connectors.nerp import VIEWS
    from wizard_connectors.nerp import settings_from as nerp_settings
    from wizard_connectors.pg import Pg8000Session
    values = _candidate(settings, proposed)
    try:
        target = nerp_settings({k: v for k, v in values.items() if k.startswith("WIZARD_NERP_")})
    except PgError as error:
        return {"ok": False, "message": str(error)[:1].upper() + str(error)[1:] + "."}
    if target is None:
        return {"ok": False, "message": "Fill in at least the server, the database, the schema and the user."}
    try:
        session = Pg8000Session(target.pg, application_name="wizard-settings-test")
        try:
            session.rows("START TRANSACTION READ ONLY")
            who = session.rows("SELECT current_user AS who")[0]["who"]
            every = session.rows(VIEWS, schema=target.schema)
            views = [v for v in every if target.allows(str(v["name"]))]
            missing = [v for v in target.views if v not in {str(r["name"]) for r in every}]
            tables = session.rows(
                "SELECT count(*) AS n FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = :schema AND c.relkind IN ('r', 'p', 'f') "
                "AND pg_catalog.has_table_privilege(c.oid, 'SELECT')", schema=target.schema)[0]["n"]
            session.rows("ROLLBACK")
        finally:
            session.close()
    except PgError as error:
        return {"ok": False, "message": f"Could not connect: {error}"}
    except Exception as error:  # noqa: BLE001 - a database error, in words
        return {"ok": False, "message": f"Connected, but could not read the schema {target.schema}: {error}"}
    if missing:
        return {"ok": False, "message": f"Connected as {who} to {target.pg.database}, but schema {target.schema} has no view "
                                        f"named {', '.join(missing)} that this account can read: check the names (a name "
                                        "with capitals needs double quotes) and the account's grants."}
    if not views:
        return {"ok": False, "message": f"Connected as {who} to {target.pg.database}, but this account can read no view "
                                        f"in schema {target.schema}: check the schema's name and the account's grants."}
    names = ", ".join(str(v["name"]) for v in views[:6]) + (f" and {len(views) - 6} more" if len(views) > 6 else "")
    extra = (f" This account can also read {tables} table(s) in that schema; Wizard still queries only the views, but "
             "ask for an account limited to them." if tables else "")
    limit = (f" Wizard may query these {len(views)} of the schema's {len(every)} view(s)." if target.views else
             " No views are listed, so Wizard may query every one.")
    return {"ok": True, "message": f"Connected as {who} to {target.pg.database} on {target.pg.host}: {len(views)} "
                                   f"view(s) in {target.schema} ({names}).{limit}{extra}"}


def test_knowledge(settings: Settings, proposed: dict[str, Any],
                   transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    values = _candidate(settings, proposed)
    repo, token = values.get("WIZARD_KB_REPO"), values.get("WIZARD_KB_TOKEN")
    if not repo or not token:
        return {"ok": False, "message": "Fill in the repository and the token."}
    source = knowledge_sync.Source(repo, values.get("WIZARD_KB_REF") or "main", (values.get("WIZARD_KB_PATH") or "").strip("/\\"),
                                   token)
    proxy = values.get("WIZARD_GITHUB_PROXY") or settings.github_proxy  # the company GitHub's own route
    result = knowledge_sync.check(source, proxy=proxy, transport=transport)
    writer = values.get("WIZARD_KB_WRITE_TOKEN")
    from wizard_documents import kb

    def client() -> httpx.Client | None:
        return httpx.Client(transport=transport, timeout=30) if transport is not None else None

    started = ""
    if writer and result.outcome == "empty":
        # A new, empty repository: its first commit (the README) comes from the write token, the way every note
        # reaches it (decision 2026-11-02), so the users' read-only token reads it and every PC syncs.
        try:
            kb.start(repo, writer, proxy=proxy, client=client())
        except kb.PublishError as error:
            return {"ok": False, "message": f"{result.message} Write token: {error}"}
        except httpx.HTTPError as error:
            return {"ok": False, "message": f"{result.message} Write token: {outbound.explain(error, kb.API, proxy, windows=True)}"}
        started = f"{repo} was empty: Wizard gave it its first commit (README.md) with the write token. "
        result = knowledge_sync.check(source, proxy=proxy, transport=transport)
    if not writer or not result.ok:
        return {"ok": result.ok, "message": started + result.message}
    ok, message = kb.check_write(repo, writer, proxy=proxy, client=client())
    return {"ok": ok, "message": f"{started}{result.message} {message}"}


def test_site(settings: Settings, proposed: dict[str, Any]) -> dict[str, Any]:
    """Settings → Pages site → Test connection: the feedback token checked (fine-grained, issues only, never a file in
    any repository; feedback.py) and, when it passes, feedback turned on on the Cases site: its page's code and the
    file the pages send with, written with the write token. Without a feedback token there is nothing to test here."""
    import dataclasses

    from . import feedback
    from .site import Site, SiteError
    values = _candidate(settings, proposed)
    repo, token, pin = feedback.candidate(settings, values)
    if not token or not repo:
        return {"ok": False, "message": "Add the feedback token (and the feedback repository, unless it is wizard-feedback "
                                        "beside the site's) to let people rate answers and answer the quiz."}
    if repo in (settings.kb_repo, settings.site_repo):
        return {"ok": False, "message": "The feedback repository must be one of its own, never the knowledge base's or the "
                                        "site's: its token is published with the site."}
    if not pin.isdigit() or not 4 <= len(pin) <= 12:
        return {"ok": False, "message": "The admin PIN is 4 to 12 digits."}
    trial = dataclasses.replace(settings, feedback_repo=repo, feedback_token=token, feedback_pin=pin)
    try:
        outcome = Site(trial).turn_on_feedback()
    except SiteError as error:
        return {"ok": False, "message": f"Wizard could not put feedback on the site: {error}"}
    return {"ok": bool(outcome.feedback), "message": outcome.message, "commit": outcome.commit,
            "feedback": outcome.feedback}


def test_metronome(settings: Settings, proposed: dict[str, Any],
                   transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    values = _candidate(settings, proposed)
    try:
        target = metronome_settings(values.get("WIZARD_METRONOME_URL"), values.get("WIZARD_METRONOME_CLIENT_KEY"),
                                    values.get("WIZARD_METRONOME_USER"))
    except MetronomeConfigError as error:
        return {"ok": False, "message": str(error)}
    if target is None:
        return {"ok": False, "message": "Fill in Metronome's address and Wizard's key."}
    return MetronomeClient(target, transport).check()


def test_dashboards(settings: Settings, proposed: dict[str, Any],
                    transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    """Settings → Dashboards → Find dashboards: the repositories the token reads (every one its account owns or is a
    collaborator on, or the ones typed), the HTML pages in each, and what could not be looked at. Nothing is saved."""
    from . import team_dashboards
    values = _candidate(settings, proposed)
    token = values.get("WIZARD_DASHBOARDS_TOKEN")
    if not token:
        return {"ok": False, "message": "Enter a read-only token that can read the dashboards' repositories on the "
                                        "company GitHub."}
    try:
        repos = dashboards.repo_list(values.get(DASHBOARD_REPOS))
    except ValueError as error:
        return {"ok": False, "message": f"Repositories: {error}."}
    team = team_dashboards.build(settings, None, token=token, repos=repos,
                                 proxy=values.get("WIZARD_GITHUB_PROXY") or settings.github_proxy, transport=transport)
    assert team is not None
    try:
        listing = team.inventory(fresh=True)
    except dashboards.DashboardError as error:
        return {"ok": False, "count": 0, "message": error.message.split(" Until then")[0]}
    finally:
        team.close()
    counts: dict[str, int] = {}
    for item in listing.dashboards:
        counts[item.repo] = counts.get(item.repo, 0) + 1
    where = ", ".join(repos) if repos else "the repositories your account owns or is a collaborator on"
    skipped = (" Not looked at: " + "; ".join(listing.skipped[:5]) + ("…" if len(listing.skipped) > 5 else "") + "."
               if listing.skipped else "")
    classic = (f" The token is {team.github.classic}: it can also write to these repositories, and a settings file "
               "carries it to every PC. A fine-grained read-only token is safer." if team.github.classic else "")
    found = [{"repository": name, "dashboards": count} for name, count in sorted(counts.items(), key=lambda p: p[0].casefold())]
    if not listing.dashboards:
        return {"ok": False, "count": 0, "repos": found,
                "message": f"The token reads {len(listing.repos):,} repositor{'y' if len(listing.repos) == 1 else 'ies'} "
                           f"({where}), but none holds an HTML page (.html, .htm) on its default branch or its Pages "
                           f"branch.{skipped} Name the dashboards' repositories in Repositories, or use a token that can "
                           f"read them.{classic}"}
    shown = ", ".join(f"{r['repository']} ({r['dashboards']})" for r in found[:12]) + (
        f" and {len(found) - 12} more" if len(found) > 12 else "")
    total = len(listing.dashboards)
    return {"ok": True, "count": total, "repos": found,
            "message": f"Found {total:,} dashboard{'' if total == 1 else 's'} in {len(found):,} "
                       f"repositor{'y' if len(found) == 1 else 'ies'} ({where}): {shown}.{skipped} Save to keep it, "
                       f"then run the task Map the dashboards (Settings → Tasks) so Wizard knows what each one shows."
                       f"{classic}"}


RELEASE = "https://github.com/datap0nd/wizard/releases/download/desktop-continuous/"
# The mirror branch CI force-pushes with every release (desktop.yml), read from api.github.com as setup.ps1 reads.
MIRROR_MANIFEST = "https://api.github.com/repos/datap0nd/wizard/contents/wizard-desktop.json?ref=desktop-download"


def installed_build() -> dict[str, Any]:
    try:
        record = json.loads((ROOT / "BUILD.json").read_text(encoding="utf-8"))
        return record if isinstance(record, dict) else {}
    except (OSError, ValueError):
        return {}


def _version(text: object) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in str(text).split("."))
    except ValueError:
        return ()


def _read_release(url: str, proxy: str | None, transport: httpx.BaseTransport | None, accept: str = "") -> Any:
    """GitHub answers a release link with a redirect to its download host (release-assets.githubusercontent.com). Each
    hop gets its own route: the Windows proxy settings (a PAC script) can route that host differently from github.com.
    An answer that is not a release manifest (a proxy's page) is refused."""
    for _ in range(5):
        if transport is not None:
            client = httpx.Client(transport=transport, timeout=30)
        else:
            route, _ = outbound.proxy_for(url, proxy)
            client = httpx.Client(timeout=httpx.Timeout(30, connect=10), verify=outbound.ssl_context(), proxy=route,
                                  trust_env=False)
        with client:
            response = client.get(url, headers={"User-Agent": "Wizard", **({"Accept": accept} if accept else {})})
        if not response.has_redirect_location:
            response.raise_for_status()
            manifest = response.json()
            if not isinstance(manifest, dict) or not _version(manifest.get("version")):
                raise ValueError("The answer is not a release manifest.")
            return manifest
        url = str(response.url.join(response.headers["location"]))
    raise httpx.TooManyRedirects("Too many redirects.", request=response.request)


def check_update(settings: Settings, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
    """The newest desktop release against this build. Only reads the public release manifest, with Wizard's own
    connection, first where Metronome's setup.ps1 reads (owner, 30 Oct 2026: GitHub downloads were tightened on the work
    network): api.github.com for the manifest on the mirror branch CI keeps of every release, then the release itself.
    It never starts PowerShell (owner, 30 Oct 2026: Microsoft Defender reported Wizard's hidden PowerShell downloads as
    malware). When neither answers, the page offers Check with Windows: WizardBar reads in its own process with Windows'
    proxy settings and the person's proxy sign-in, up to 20 attempts."""
    build = installed_build()
    installed = build.get("version")
    url = RELEASE + "wizard-desktop.json"
    result: dict[str, Any] = {"installed": installed, "commit": build.get("commit"), "download": RELEASE + "WizardSetup.exe"}
    manifest: Any = None
    errors: list[str] = []
    for address, accept in ((MIRROR_MANIFEST, "application/vnd.github.raw+json"), (url, "")):
        try:
            manifest = _read_release(address, settings.proxy, transport, accept)
            break
        except (httpx.HTTPError, ValueError) as error:
            errors.append(outbound.explain(error, str(error.request.url), settings.proxy)
                          if isinstance(error, httpx.TransportError) else f"{httpx.URL(address).host}: {error}")
    if manifest is None:
        return {**result, "ok": False, "message": f"Could not read the release: {' '.join(errors)}"}
    latest = manifest.get("version") if isinstance(manifest, dict) else None
    available = bool(_version(latest)) and (not _version(installed) or _version(latest) > _version(installed))
    return {**result, "ok": True, "latest": latest, "latest_commit": manifest.get("commit"), "available": available,
            "message": (f"Version {latest} is available." if available else f"You have the latest version ({installed}).")
            if installed else f"The latest release is {latest}; this copy was not installed from a release."}
