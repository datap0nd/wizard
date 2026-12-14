# 2026-12-14 — Wizard keeps the portals signed in and signs in by itself; it asks only for a portal a read needed

**Owner:** project owner. **Status:** decided (14 December 2026). Supersedes the check before each answer of
[2026-11-13](2026-11-13-portal-sign-in-check.md) and changes one AGENTS.md rule (below).

**Context.** The owner, in three messages: "wizard keeps asking to re-sign in"; "see how we can better achieve this
(perhaps direct the user to set up env variables on PC that it can call, for the current user and password, that it
can leverage to login, something like that? so it signs in itself, and only if it fails it gets notified)"; and "a
general sign in request is not what I want. I want to sign in only on portals that the current operation found useful
to explore and cant because it got a 'not signed in' error. I dont want that to popup when im only not signed in to
asap if asap was never involved in the operation".

What made Wizard ask so often, found in `portal_browser.py`:

1. **The browser closed after ten idle minutes**, and with it every session cookie a portal had not made persistent.
   The cookies were restored from the secret store, but nothing touched the portal between two questions, so a portal
   that ends a session after 30 to 60 idle minutes had ended it by the next question.
2. **One look decided.** A session that ended is usually renewed by single sign-on without anyone: the portal sends
   the browser to the identity provider, which still knows the person, and back. Wizard looked at the page once,
   half-way through those redirects, saw the identity provider's host and called it signed out.
3. **Every question checked every portal** the person may use and turned yellow for any of them, read or not.

**Options.** (a) Only tune the timings. (b) Keep the session alive and let single sign-on finish, still never holding
a password. (c) As (b), plus an account Wizard types in when the form really shows (chosen). For where that account
lives: environment variables only (the owner's first idea), or the secret store with the environment variables as a
second source (chosen, below).

**Decision.**

- **Keep the session alive.** While a portal was read within the last *Keep portals signed in* hours (Settings →
  Portals, `WIZARD_PORTAL_KEEP_SIGNED_IN_H`, default 8, 0 to 16; 0 switches it off), Wizard's background browser stays
  open and sends a plain GET of the portal's start page every four minutes, following no redirect. It reads only and
  decides nothing. Cookies are still kept through the secret store, and a cookie the store cannot restore no longer
  loses the others.
- **Let single sign-on finish.** A page that looks like a sign-in is given up to ten seconds to redirect back; only a
  sign-in field seen twice, or the time running out, counts as "asks for a sign-in".
- **Renew, then read again.** When a read meets a sign-in, Wizard opens the portal's start page so single sign-on can
  renew it, and when it does, **runs the read's steps once more** and says so (`recovered`). Gemini sees the rows, not
  the sign-in. A read that had already run for more than a minute is not run twice: it ends with `session_renewed`
  (kind: incomplete execution), which tells Gemini the sign-in is back and the same call is worth sending once.
- **An account Wizard signs in with, the person's own choice.** When the sign-in form really shows and the person
  saved an account, Wizard's code types the user name and the password and presses Enter, **once**. A form that asks
  for the name first and the password on the next page is followed. Rules, all inside `portal_browser.py`:
  - **Where it lives.** Settings → Portals → *Let Wizard sign in by itself* saves it in the secret store on that PC (Windows DPAPI:
    readable only by that Windows user on that PC). Or the two environment variables `WIZARD_PORTAL_SIGN_IN_USER` and
    `WIZARD_PORTAL_SIGN_IN_PASSWORD` of the person's Windows account; the saved one wins. The secret store is the
    recommended place: an environment variable is plain text every program the person runs can read. The variables
    are read from the process environment only, are refused in a provisioning file (`LOCAL_ONLY`), and are not a
    Settings field.
  - **Never shown.** No endpoint returns the password (`GET /api/v1/portals` returns whether an account is set, its
    user name and its source). It is never logged, never in evidence, a map, a case or a diagnostic, and never in
    anything Gemini reads. Gemini still never types credentials: this step is code Gemini cannot call or see.
  - **Where it is typed.** Only into a page over HTTPS on a host the portal browser already allows (a portal's host,
    the company domain, a host the person's own sign-in went through before). Never on any other host.
  - **One attempt.** If the portal still asks afterwards (a wrong password, a code, an approval on a phone), the
    account is **paused**: it is not typed again until the person saves it again, so Wizard cannot lock an account by
    repeating a wrong password. An environment account is paused by a fingerprint of it kept in the secret store, and
    is tried again when the variables change.
  - **It cannot do MFA.** A portal that wants a code or an approval still needs the person. Keeping the session alive
    is what spares them that, not the account.
- **Ask only for what a read needed.** The check before each answer is gone: a question opens no portal it does not
  read. A portal is marked *needs sign-in* only when a read (or a mapping round) met its sign-in and Wizard could
  renew it neither by single sign-on nor with the account. The yellow bar, the stage's **Sign in** and WizardBar's
  yellow button name **only those portals**, with why Wizard could not renew ("no account is saved", "the portal did
  not let the saved account in…"). **Sign in** opens the window with tabs for those portals only
  (`POST /api/v1/portals/sign-in` takes `{"portals": [...]}`; Settings → Portals still opens all). A portal the person
  is signed out of but no read needed stays quiet until one does. Settings → Portals → **Check sign-in** is still
  there for the person who wants to look.
- **What happened is listed.** Settings → Portals shows the last sign-in events (renewed by single sign-on, signed in
  with the saved account, why it could not), so "it keeps asking" can be answered from what Wizard recorded.

**AGENTS.md rule changed.** "Gemini never types credentials, and Wizard stores no password" becomes: Gemini never
types credentials or sees a sign-in form; Wizard keeps a portal password only when the person saved one themselves on
their own PC (secret store, or their two environment variables), types it by code into the portal's own sign-in page
once, pauses it after a refusal, and never returns, logs or ships it. Unchanged: never in a provisioning file, an
installer or a release; no TLS check is disabled; the browser's host rules decide where anything is sent.

**Consequences.** A background browser runs for up to the chosen hours after the last portal read (it used to close
after ten minutes). A saved password is a secret on the PC: the README says so and how to remove it (**Remove it**). A
person without a saved account is asked as before, but only by a read, only for that portal, and only after single
sign-on had its time. The first sign-in on a PC is still the person's, in the visible window.

**Evidence.** `tests/integration/test_portal_browser.py` (a real Chromium against simulated portals): a single
sign-on redirect is not a sign-out; a read whose session ended is renewed and its steps run again; the saved account
is typed once, signs in, and the read returns its rows; a refused account is paused and not typed again; the
environment variables are a source and the saved account wins; the keep-alive touches only portals in use and a lost
browser context is started again; only the portal a read needed is marked. `tests/integration/test_portal_sign_in_api.py`:
no portal is checked before a question; only the portal a read needed emits `portal_sign_in`; a signed-out portal that
was never read asks nothing; the window opens only the portals asked for; the account is saved and never returned.
`apps/web/src/components/SignInBar.test.tsx`, `PortalSignIn.test.tsx`: the bar, the stage and the account form.
**Not verified:** the real portals' single sign-on, their idle timeouts and DPAPI on a work PC; those need the work PC.
