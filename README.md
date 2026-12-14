<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="brand/logo/wizard-logo-white.svg">
    <img src="brand/logo/wizard-logo.svg" alt="Wizard" width="316">
  </picture>
</p>

<p align="center"><strong>Ask a business question in plain words. Wizard finds the answer in the company's data<br>
and shows you where every number comes from.</strong></p>

<p align="center"><img src="docs/images/readme/wizard-at-work.gif" alt="Wizard at work: ASAP, GSCM, NERP and the knowledge base light up as the wizard reads them, then the answer is ready" width="640"></p>

<p align="center"><sub>Wizard at work: each source lights up as he reads it. The pictures on this page use Wizard's built-in sample
data, so they are marked SYNTHETIC and REPLAY. On your PC, answers come from your company's own sources.</sub></p>

## What Wizard does

- **You ask, in your own words.** "Which market gave us the best return on marketing last quarter?" There are no
  reports to find and no formulas to write.
- **It looks in the places your team already trusts:** the company knowledge base, the team's dashboards, the company
  database and the portals you already use.
- **You watch it work.** Each source lights up as Wizard opens it, with what it read.
- **Every number shows its source.** Open the sources to see the report or table, and the exact rows behind a figure.
- **Answers you can use straight away:** charts and tables you can copy into PowerPoint or Excel, or a full
  PowerPoint deck.
- **It only reads.** Wizard never changes anything in the company's systems.
- **It works as you.** Gemini runs under your own company Google account, and the portals under your own sign-in.

## Get started

It takes about ten minutes, once.

### What you need

- A Windows 10 or 11 PC. You do **not** need administrator rights.
- Your company Google account, the one you use for Gemini.
- The company settings file, `wizard.provision`. The person who runs Wizard for your team gives it to you.
- Google Chrome or Microsoft Edge. Wizard reads the company portals in a browser window of its own.

### 1. Download

<!-- A GitHub page, not a file: relative, so a company copy of this repository links to its own Releases. -->
Download **`WizardSetup.exe`** from the <a href="../../releases"><strong>Releases</strong></a> page of this repository.

Put it in the same folder as `wizard.provision` if you have the file already: setup then picks it up for you.

### 2. Install

Double-click `WizardSetup.exe` and follow the steps. It installs for your Windows account only.

> If Windows says **"Windows protected your PC"**, click **More info**, then **Run anyway**. Wizard is not signed by
> a publisher yet, so Windows does not recognise it.

When setup finishes, Wizard starts and the **Ask Wizard** tab appears at the top of your screen.

### 3. Quick setup

The first time Wizard opens, **Quick setup** walks you through the rest. You can skip any step and come back to it:
Quick setup is always at the top of Settings, and in the menu of Wizard's icon next to the clock.

| Step | What you do |
|---|---|
| **Welcome** and **How it works** | Read what Wizard does and how to read an answer. |
| **Settings file** | Press **Choose the settings file…** and pick `wizard.provision`. Wizard checks it, stores it safely and restarts in a few seconds. Then delete the file: it holds passwords. |
| **Gemini** | Press **Sign in with Google** and sign in with your company account. Google shows a code: copy it, paste it into Wizard and press **Link**. |
| | Prefer ChatGPT or Claude? Skip this step and set them up under **Your account** instead (see [Choose your model](#choose-your-model)). |
| **Portals** | Press **Sign in to the portals**. A browser window opens with one tab per portal. Sign in to each as usual, then close the window. Wizard then keeps you signed in while you use a portal and renews the sign-in by itself where it can. |
| **Check** | Press **Test the connections**. Each one should turn green. |

<p align="center"><img src="docs/images/readme/setup-file.png" alt="Quick setup, step 3: choose the company settings file" width="640"><br>
<sub>Step 3: the company settings file</sub></p>

<p align="center"><img src="docs/images/readme/setup-gemini.png" alt="Quick setup, step 4: sign in with Google and paste the code" width="640"><br>
<sub>Step 4: your Gemini sign-in</sub></p>

That's it. Wizard starts with Windows from now on, so it is there whenever you need it.

## Using Wizard

### Ask a question

Click the **Ask Wizard** tab at the top of your screen, or press **Ctrl+Alt+W** in any app. Type your question and
press **Enter**.

<p align="center"><img src="docs/images/readme/button.png" alt="The Ask Wizard tab: ready, working, and answered" width="680"></p>

<table>
  <tr>
    <td width="50%"><img src="docs/images/readme/panel-empty.png" alt="The Wizard panel, ready for a question"></td>
    <td width="50%"><img src="docs/images/readme/panel.png" alt="An answer in the Wizard panel, with a chart"></td>
  </tr>
  <tr>
    <td align="center"><sub>Ask: type your question</sub></td>
    <td align="center"><sub>The answer, with its chart and table</sub></td>
  </tr>
</table>

- **Press Esc to hide Wizard.** Your question keeps running, and a notification tells you when the answer is ready.
- **Ask about a file.** Drop an Excel, PowerPoint, Word, email or CSV file on the Ask Wizard tab, then ask about it.
- **Want slides?** Choose **PowerPoint** under the question box instead of **Analysis**, or press **Make a
  PowerPoint** under an answer.
- **Change course while it works.** Type a note, for example "use the weekly sell-out view", and Wizard takes it into
  account.
- **Your earlier analyses** are in the list on the left: the button at the top left shows or hides it. The ⤢ button
  opens Wizard in a full window.

### Watch it work

As in the picture at the top of this page, each source lights up while Wizard reads it, with the number of rows it got
and how recent they are. Open **Step by step** to see every step it took.

### Read the answer

The answer starts with the conclusion, then the chart, the table and what to keep in mind.

<p align="center"><img src="docs/images/readme/answer.png" alt="A Wizard answer: the sources it read, a short conclusion, a chart and a table" width="900"></p>

Below it:

- **Show sources** lists every report, table and file the answer used. Open one to see the query and the rows it
  returned.
- **Check my data** has Wizard work the numbers out again, on its own, and marks the answer as checked, or shows
  where the figures disagree.
- **Copy / download** on a chart or table gives you a picture, an editable PowerPoint slide or an Excel file.
- **Email** opens a draft in Outlook. Wizard never sends it: you do.

<p align="center"><img src="docs/images/readme/sources.png" alt="Show sources: the reports and tables an answer read, with how recent each one is" width="600"></p>

Each answer is labelled with where its data came from. **Live** means Wizard read it just now from a company source,
and **Your file** means it came from a file you attached. **SYNTHETIC** and **REPLAY** mark sample data and recorded
answers, like the ones on this page: they are never real figures. After **Check my data**, **Not checked**
becomes **Checked** when the numbers agree, or **Discrepancy found** when they do not.

### Keep it up to date

Wizard checks for a new version by itself. When one is ready, choose **Install update…** in the menu of Wizard's icon
next to the clock, or press **Update** in Settings → Version and updates. It takes about a minute, and your analyses
and settings stay.

## Let Wizard sign in by itself

Portals end your sign-in after a while. Wizard does three things so you are rarely asked:

1. **It keeps the sign-in going.** For eight hours after it last read a portal, Wizard touches the portal every few
   minutes in the background so the portal does not sign you out for inactivity.
2. **It lets single sign-on renew it.** When a portal's session ended but the company sign-in still knows you, Wizard
   waits for it and carries on. You see nothing.
3. **It can sign in with your account** (optional). In **Settings → Portals → Let Wizard sign in by itself**, save the
   user name and password you use for the portals. When a portal shows its sign-in form, Wizard fills it in for you.

About the saved account:

- It is kept in Windows' protected store on your PC, readable only by your Windows account. Nobody else's Wizard gets
  it, it is never shown again on screen, and the AI model never sees it.
- Wizard tries it **once**. If the portal refuses (a changed password, or the portal wants a code or an approval on
  your phone), Wizard stops using it and asks you to sign in. Save the account again after you change your password.
- It cannot answer a code or a phone approval. If your portals ask for one each time, you still sign in yourself.
- **Remove it** deletes it from the PC.
- Your IT team can instead set two Windows environment variables for your account, `WIZARD_PORTAL_SIGN_IN_USER` and
  `WIZARD_PORTAL_SIGN_IN_PASSWORD`. Saving it in Settings is safer: an environment variable can be read by any
  program you run.

When Wizard still cannot get in, the tab turns yellow and names **only the portal your question needed**.

## If something goes wrong

| You see | What to do |
|---|---|
| The tab at the top turns **yellow: "Sign in again"** | Your question needed a portal that had ended your sign-in, and Wizard could not sign in again by itself. Click the tab and sign in to that portal in the window that opens. Wizard asks only for a portal a question needed. To be asked less often, see [Let Wizard sign in by itself](#let-wizard-sign-in-by-itself). |
| **"Link your Gemini account"** | Click the person icon at the top right, then **Sign in with Google**, as in Quick setup. |
| **"Wizard could not finish this answer"** | Press **Error details**, then **Copy details**, and send them to the person who runs Wizard for your team. |
| **"Wizard stopped"** | Right-click Wizard's icon next to the clock and choose **Restart Wizard**. |
| No tab at the top of the screen | It hides during full-screen apps and slide shows. Otherwise, right-click Wizard's icon and choose **Show the button at the top of the screen**. |
| **Ctrl+Alt+W** does nothing | Another app uses that shortcut. Click the tab or Wizard's icon instead. |

## Choose your model

Wizard answers with Gemini unless you choose otherwise. Click the person icon at the top right (**Your account**):

- **Sign in with ChatGPT**: a browser tab opens at OpenAI; sign in with your ChatGPT account. Wizard then answers under
  your ChatGPT plan, with the models your account has. If the browser ends on a page it cannot open, copy that page's
  address and paste it into Wizard.
- **Claude Code** (for a Claude plan: Enterprise, Team, Max or Pro): Wizard answers through Claude Code, Anthropic's
  own program, on your PC. Install Claude Code, open a terminal and run `claude auth login`, sign in with your work
  account, then press **Check again** and **Answer with Claude Code**. Answers count against your Claude plan like
  anything else you do in Claude Code. Wizard has no "Sign in with Claude" of its own: Anthropic allows the plan
  sign-in only in its own programs, and Wizard keeps no Claude sign-in.
- **Claude API**: paste an Anthropic API key, if your company has API usage. It is billed to that API account, not
  to a Claude plan.
- **Model**: pick which of these answers, and which of its models. Your next question uses it. A model that is not in
  the list yet can be typed: choose **Other model…**.

Your company may have switched ChatGPT or Claude off; then they are not shown. Claude Code is shown only on your own
PC.

Once you are signed in, **the model is also beside the question box**: the button with your model's name. It lists
every model of the accounts you are signed in to; pick one and your next question uses it.

### Use ChatGPT and Claude sparingly

A long answer uses a lot of a ChatGPT or Claude plan: at every step the model is sent everything it has read so far.
The same menu beside the question box keeps that in hand:

- **Eco**: your ChatGPT or Claude plans the question and writes the answer; Gemini gathers the data in between, under
  your Google account. An answer then asks your ChatGPT or Claude twice, instead of once for every step. You need both
  sign-ins. The steps show the plan and what Gemini found, each under its model's name. The answer is written from what
  Gemini found and the first rows of each source, so for a question that turns on every row of a large table, switch
  Eco off.
- **Usage guard**: Careful, Standard (the usual one), Generous or Off. When an answer has used its share, Wizard stops
  gathering data and writes the answer from what it has, and says so. When a day's answers have used the day's share,
  the next one waits until tomorrow (or choose another model, switch on Eco, or change the guard). Gemini is not
  limited.
- **What you used**: the menu shows today's use of each plan, and each answer shows the tokens it took.
- **A monthly Claude budget** (Your account → Usage): for a Claude plan with a monthly allowance, type the dollars you
  want Wizard to stay within. Claude Code reports what each answer would cost; Wizard adds them up and stops asking
  Claude when the month's budget is used.

## Your data and privacy

- Wizard only reads. It changes nothing in the company's systems.
- Your questions, and what Wizard reads to answer them, go to Gemini under your own company Google account, just as
  when you use Gemini yourself. If you choose ChatGPT or Claude instead, they go to OpenAI or Anthropic under the
  account you signed in with (for Claude Code, the account Claude Code is signed in to): use only an account your
  company allows for its data.
- Wizard stores no password unless you save one yourself (see [Let Wizard sign in by itself](#let-wizard-sign-in-by-itself)).
  Its own browser keeps your portal sign-ins, as any browser does.
- Your analyses stay on your PC.

To remove Wizard, open Windows **Settings → Apps**, find **Wizard** and choose **Uninstall**. Your analyses and
settings stay on the PC, in case you install it again.

## For administrators and developers

- **Setting Wizard up for a team** (the settings file, the knowledge base, updates): [docs/desktop.md](docs/desktop.md)
- **What Wizard is made of**, what runs today, installing for development and running the tests:
  [docs/developers.md](docs/developers.md)
- **Rules for anyone changing Wizard:** [AGENTS.md](AGENTS.md)
- **Tasks and every other setting** are under **Settings → Developer mode**. It needs the PIN from the person who
  runs Wizard.
