using System;
using System.Collections;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Net.Http;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Win32;

namespace WizardBar
{
    /// <summary>Wires the button, the panel, the tray icon, the hotkey, the local service and updates together.</summary>
    internal sealed class WizardContext : ApplicationContext
    {
        private const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
        private readonly Paths paths;
        private readonly BarSettings settings;
        private readonly Backend backend;
        private readonly TopButton button;
        private readonly PanelForm panel;
        private readonly NotifyIcon tray;
        private readonly Hotkey hotkey;
        private readonly ContextMenuStrip menu = new ContextMenuStrip();
        private readonly ToolStripMenuItem showButton = new ToolStripMenuItem("Show the button at the top of the screen");
        private readonly ToolStripMenuItem startWithWindows = new ToolStripMenuItem("Start Wizard when I sign in");
        private readonly ToolStripMenuItem update = new ToolStripMenuItem("Check for updates…");
        // Developer items (owner, 19 Nov 2026): shown only while Settings → Developer mode is on for this PC.
        private readonly ToolStripMenuItem syncNow = new ToolStripMenuItem("Sync the knowledge base now");
        private readonly ToolStripMenuItem exportSettings = new ToolStripMenuItem("Export settings…");
        private bool developerMode;
        private readonly System.Windows.Forms.Timer updateTimer = new System.Windows.Forms.Timer { Interval = 6 * 60 * 60 * 1000 };
        private readonly SynchronizationContext ui;
        private Release pendingUpdate;
        private bool busy, answered, quitting, balloonForUpdate;
        private string signIn;  // the portals whose sign-in has ended, as words; null when none

        public WizardContext(Paths paths)
        {
            this.paths = paths;
            ui = SynchronizationContext.Current ?? new WindowsFormsSynchronizationContext();
            settings = BarSettings.Load(paths);
            backend = new Backend(paths);
            BuildMenu();
            button = new TopButton(settings) { RightClickMenu = menu };
            panel = new PanelForm(paths, settings);
            tray = new NotifyIcon { Icon = Icons.Tray(), Text = "Wizard", ContextMenuStrip = menu, Visible = true };
            hotkey = new Hotkey();
            button.Clicked += Toggle;
            button.FilesDropped += DroppedOnButton;
            panel.FilesDropped += files => _ = Attach(files);
            panel.ActivityChanged += animation => button.Activity = animation;
            panel.SignInChanged += SignInChanged;
            hotkey.Pressed += Toggle;
            tray.MouseClick += (s, e) => { if (e.Button == MouseButtons.Left) Toggle(); };
            tray.BalloonTipClicked += (s, e) => { if (balloonForUpdate) InstallUpdate(); else ShowPanel(); };
            panel.BusyChanged += value => { busy = value; Refresh(); };
            panel.Finished += Finished;
            panel.UpdateRequested += async () => await UpdateNow();
            panel.VisibleChanged += (s, e) => { if (panel.Visible) { answered = false; Refresh(); } };
            panel.RetryRequested += () => backend.Restart();
            backend.StateChanged += () => ui.Post(_ => OnServiceState(), null);
            SystemEvents.SessionEnding += (s, e) => backend.Stop();
            updateTimer.Tick += async (s, e) => await CheckForUpdate(false);

            _ = panel.Handle;  // create the WebView2 early, so the first click opens a loaded panel
            button.Show();
            button.ApplyVisibility();
            backend.Start();
            updateTimer.Start();
            _ = DelayedUpdateCheck();
            Log.Write("WizardBar " + Paths.Version + " (" + Paths.Commit + ") started; install " + paths.Install + ", home " + paths.Home);
        }

        private void BuildMenu()
        {
            var ask = new ToolStripMenuItem("Ask Wizard", null, (s, e) => ShowPanel()) { ShortcutKeyDisplayString = "Ctrl+Alt+W", Font = new Font(menu.Font, FontStyle.Bold) };
            showButton.Checked = settings.ShowButton;
            showButton.Click += (s, e) =>
            {
                settings.ShowButton = !settings.ShowButton;
                showButton.Checked = settings.ShowButton;
                settings.Save();
                button.ApplyVisibility();
            };
            startWithWindows.Checked = StartsWithWindows();
            startWithWindows.Click += (s, e) => { SetStartWithWindows(!StartsWithWindows()); startWithWindows.Checked = StartsWithWindows(); };
            update.Click += async (s, e) => { if (pendingUpdate != null) InstallUpdate(); else await CheckForUpdate(true); };
            syncNow.Click += async (s, e) => await SyncNow();
            exportSettings.Click += async (s, e) => await ExportProvision();
            ShowDeveloperItems();
            menu.Opening += (s, e) => { ShowDeveloperItems(); _ = ReadDeveloperMode(); };
            menu.Items.AddRange(new ToolStripItem[]
            {
                ask,
                new ToolStripMenuItem("Open Wizard in the browser", null, (s, e) => OpenInBrowser()),
                new ToolStripSeparator(),
                syncNow,
                showButton,
                startWithWindows,
                new ToolStripSeparator(),
                new ToolStripMenuItem("Quick setup…", null, (s, e) => { ShowPanel(); panel.OpenSettings(setup: true); }),
                new ToolStripMenuItem("Settings…", null, (s, e) => { ShowPanel(); panel.OpenSettings(); }),
                new ToolStripMenuItem("Import a settings file…", null, (s, e) => ImportProvision()),
                exportSettings,
                update,
                new ToolStripMenuItem("Open the log folder", null, (s, e) => PanelForm.OpenFolder(paths.Logs)),
                new ToolStripMenuItem("Restart Wizard", null, (s, e) => backend.Restart()),
                new ToolStripSeparator(),
                new ToolStripMenuItem("About Wizard", null, async (s, e) => await About()),
                new ToolStripMenuItem("Quit Wizard", null, (s, e) => Quit()),
            });
        }

        /// <summary>Called on a thread-pool thread when Wizard is started again while it runs.</summary>
        public void OpenFromAnotherLaunch() => ui.Post(_ => ShowPanel(), null);

        private void Toggle()
        {
            if (panel.IsInFront) panel.HidePanel(); else ShowPanel();
        }

        private void ShowPanel()
        {
            panel.ShowUnder(button.Bounds, button.Visible);
            answered = false;
            Refresh();
        }

        /// <summary>Files dragged onto the button: open the panel and attach them to the question being written.</summary>
        private void DroppedOnButton(IDataObject data)
        {
            List<string> files;
            try { files = Dropped.Paths(data, paths.Dropped); }
            catch (Exception error)
            {
                Log.Error("drop", error);
                files = new List<string>();
            }
            if (files.Count == 0)
            {
                Balloon("Nothing to attach", "Drop a file on the button: PowerPoint, Excel, Word, an email, CSV or text.");
                return;
            }
            _ = Attach(files);
        }

        /// <summary>Lets Wizard read these files where they are (once each, for a few minutes), then hands them to the page.</summary>
        private async Task Attach(List<string> files)
        {
            if (!panel.Visible) ShowPanel();
            if (backend.State != ServiceState.Ready)
            {
                Balloon("Wizard is starting", "Drop the file again when the button says Ask Wizard.");
                return;
            }
            try
            {
                var result = await backend.Control("drop", HttpMethod.Post, new Dictionary<string, object> { { "paths", files } });
                if (result.TryGetValue("files", out var granted) && granted is IEnumerable list) panel.Attach(list);
                else Balloon("Not attached", Backend.Text(result, "error") ?? "Wizard did not take the files.");
            }
            catch (Exception error)
            {
                Log.Error("attach", error);
                Balloon("Not attached", "Wizard could not take the files: " + error.Message);
            }
        }

        private void Finished(string question, bool ok)
        {
            if (panel.IsInFront) return;
            answered = true;
            Refresh();
            var text = question.Length > 120 ? question.Substring(0, 117) + "…" : question;
            balloonForUpdate = false;
            tray.ShowBalloonTip(8000, ok ? "Wizard answered" : "Wizard could not answer", text.Length > 0 ? text : "Open Wizard to read it.",
                ok ? ToolTipIcon.Info : ToolTipIcon.Warning);
        }

        /// <summary>A read needed portals that had ended the person's sign-in and Wizard could not renew it by itself
        /// (or, with none, they are signed in again): the button turns yellow until they sign in, and a note says so
        /// once if the panel is not in front. A portal no read needed is never named here.</summary>
        private void SignInChanged(List<string> portals)
        {
            var words = Join(portals);
            if (words == signIn) return;
            var appeared = words != null && signIn == null;
            signIn = words;
            button.SignIn = words;
            Refresh();
            if (!appeared || panel.IsInFront) return;
            balloonForUpdate = false;
            tray.ShowBalloonTip(10000, "Sign in again to " + words,
                "A read needed it and Wizard could not sign in by itself. Open Wizard and press Sign in.",
                ToolTipIcon.Warning);
        }

        /// <summary>"GSCM", "GSCM and ASAP", "GSCM, ASAP and Big Data Portal: Superset"; null for none.</summary>
        internal static string Join(List<string> names)
        {
            if (names == null || names.Count == 0) return null;
            if (names.Count == 1) return names[0];
            return string.Join(", ", names.GetRange(0, names.Count - 1)) + " and " + names[names.Count - 1];
        }

        private void OnServiceState()
        {
            switch (backend.State)
            {
                case ServiceState.Ready:
                    panel.ServiceReady(backend.BaseUrl);
                    break;
                case ServiceState.Failed:
                    panel.ServiceProblem(backend.Problem ?? "Wizard stopped.", true);
                    break;
                case ServiceState.Starting:
                    panel.ServiceProblem("Starting Wizard…", false);
                    break;
            }
            Refresh();
        }

        private void Refresh()
        {
            var look = backend.State == ServiceState.Failed ? ButtonLook.Failed
                : backend.State != ServiceState.Ready ? ButtonLook.Starting
                : busy ? ButtonLook.Working
                : answered ? ButtonLook.Answered
                : ButtonLook.Ready;
            button.Look = look;
            var text = look switch
            {
                ButtonLook.Failed => "Wizard stopped: open the menu for the log",
                ButtonLook.Starting => "Wizard is starting",
                ButtonLook.Working => "Wizard is working on your question",
                ButtonLook.Answered => "Wizard answered your question",
                _ when signIn != null => "Wizard: sign in again to " + signIn,
                _ => "Wizard (Ctrl+Alt+W)",
            };
            tray.Text = text.Length <= 63 ? text : text.Substring(0, 62) + "…";  // NotifyIcon refuses a longer text
        }

        private void OpenInBrowser()
        {
            try { System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(backend.BaseUrl + "/") { UseShellExecute = true }); }
            catch (Exception error) { Log.Error("open browser", error); }
        }

        private void ShowDeveloperItems()
        {
            syncNow.Visible = developerMode;
            exportSettings.Visible = developerMode;
        }

        /// <summary>Whether developer mode is on, as the service's status says (the person turns it on in Settings with the
        /// developer PIN). Read each time the menu opens; the items follow as soon as the answer arrives.</summary>
        private async Task ReadDeveloperMode()
        {
            if (backend.State != ServiceState.Ready) return;
            try
            {
                var status = await backend.Control("status", HttpMethod.Get);
                var on = Backend.Text(status, "developer_mode") == "True";
                if (on == developerMode) return;
                developerMode = on;
                ShowDeveloperItems();
            }
            catch (Exception error) { Log.Error("developer mode", error); }
        }

        private async Task SyncNow()
        {
            if (backend.State != ServiceState.Ready) { Balloon("Wizard is not running yet", "Try again when the button says Ask Wizard."); return; }
            try
            {
                var result = await backend.Control("sync", HttpMethod.Post);
                var message = Backend.Text(result, "message") ?? Backend.Text(result, "error") ?? "Done.";
                var restarting = Backend.Text(result, "restarting") == "True";
                Balloon("Knowledge base", message + (restarting ? " Wizard restarts to load it." : ""));
            }
            catch (Exception error)
            {
                Log.Error("sync", error);
                Balloon("Knowledge base", "The sync did not finish: " + error.Message);
            }
        }

        private void ImportProvision()
        {
            using (var dialog = new OpenFileDialog { Title = "Import Wizard settings", Filter = "Wizard settings (*.provision)|*.provision|All files (*.*)|*.*" })
            {
                if (dialog.ShowDialog() != DialogResult.OK) return;
                try
                {
                    File.Copy(dialog.FileName, paths.Provision, true);
                    Log.Write("settings file offered for import: " + dialog.FileName);
                    backend.Restart();
                    Balloon("Wizard settings", "Wizard restarts and imports the settings. If it stops, the log folder says why.");
                }
                catch (Exception error)
                {
                    Log.Error("import", error);
                    MessageBox.Show("The settings file could not be copied: " + error.Message, "Wizard", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                }
            }
        }

        /// <summary>This PC's settings as a settings file for another PC (owner, 30 Oct 2026): the service builds it from
        /// the company file and Settings, WizardBar saves it where the person chooses. It holds the passwords in plain
        /// text, so the person is told first; the knowledge base's write token and the Gemini sign-in stay here.</summary>
        private async Task ExportProvision()
        {
            if (MessageBox.Show("Wizard writes this PC's settings to a file you can import on another PC (tray menu: Import a " +
                    "settings file…, or put it next to WizardSetup.exe).\r\n\r\nIt holds the passwords and tokens in plain " +
                    "text: anyone with the file can use them. Keep it only until it is imported, then delete it.",
                    "Export Wizard settings", MessageBoxButtons.OKCancel, MessageBoxIcon.Information) != DialogResult.OK) return;
            using (var dialog = new SaveFileDialog { Title = "Export Wizard settings", FileName = "wizard.provision",
                       Filter = "Wizard settings (*.provision)|*.provision", OverwritePrompt = true })
            {
                if (dialog.ShowDialog() != DialogResult.OK) return;
                try
                {
                    var result = await backend.Control("export", HttpMethod.Post);
                    var error = Backend.Text(result, "error");
                    var text = Backend.Text(result, "text");
                    if (error != null || string.IsNullOrEmpty(text))
                    {
                        MessageBox.Show("The settings could not be exported: " + (error ?? "Wizard is not running yet."), "Wizard",
                            MessageBoxButtons.OK, MessageBoxIcon.Warning);
                        return;
                    }
                    File.WriteAllText(dialog.FileName, text, new System.Text.UTF8Encoding(false));
                    var settings = result.TryGetValue("settings", out var s) && s is ArrayList plain ? plain.Count : 0;
                    var secrets = result.TryGetValue("secrets", out var k) && k is ArrayList hidden ? hidden.Count : 0;
                    var leftOut = result.TryGetValue("left_out", out var l) && l is ArrayList left && left.Count > 0;
                    Log.Write("settings exported to " + dialog.FileName + ": " + settings + " setting(s), " + secrets + " secret(s)");
                    MessageBox.Show("Saved " + dialog.FileName + ": " + settings + " setting(s) and " + secrets + " password(s) or token(s).\r\n\r\n" +
                        "On the other PC: Import a settings file… in Wizard's tray menu (or put the file next to WizardSetup.exe and " +
                        "run it). Then link your Gemini account and sign in to the portals there" +
                        (leftOut ? ", and enter the knowledge base's write token again in Settings (a settings file never carries it)." : ".") +
                        "\r\n\r\nDelete this file once it is imported.", "Wizard settings exported", MessageBoxButtons.OK, MessageBoxIcon.Information);
                }
                catch (Exception error)
                {
                    Log.Error("export", error);
                    MessageBox.Show("The settings could not be exported: " + error.Message, "Wizard", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                }
            }
        }

        private async Task About()
        {
            var lines = "Wizard " + Paths.Version + " (" + (Paths.Commit.Length > 12 ? Paths.Commit.Substring(0, 12) : Paths.Commit) + ")\r\n"
                        + "Home: " + paths.Home + "\r\n";
            if (backend.State == ServiceState.Ready)
            {
                try
                {
                    var status = await backend.Control("status", HttpMethod.Get);
                    var commit = Backend.Text(status, "knowledge_base", "commit");
                    var repo = Backend.Text(status, "knowledge_base", "repo");
                    lines += repo != null
                        ? "Knowledge base: " + repo + " at " + (commit != null && commit.Length >= 12 ? commit.Substring(0, 12) : "not synced yet")
                          + " (checked " + (Backend.Text(status, "knowledge_base", "checked_at") ?? "never") + ")\r\n"
                        : "Knowledge base: not configured (import the settings file from your administrator)\r\n";
                    var error = Backend.Text(status, "knowledge_base", "last_error");
                    if (!string.IsNullOrEmpty(error)) lines += "Last sync problem: " + error + "\r\n";
                    lines += "Company data (PostgreSQL): " + (Backend.Text(status, "postgres") == "True" ? "configured" : "not configured") + "\r\n";
                }
                catch (Exception error) { lines += "Status unavailable: " + error.Message + "\r\n"; }
            }
            else lines += "Service: " + backend.State + (backend.Problem != null ? " - " + backend.Problem : "") + "\r\n";
            MessageBox.Show(lines, "About Wizard", MessageBoxButtons.OK, MessageBoxIcon.Information);
        }

        private async Task DelayedUpdateCheck()
        {
            await Task.Delay(TimeSpan.FromMinutes(2));
            await CheckForUpdate(false);
        }

        /// <summary>The page's Update button: check now and, when a newer release exists, install it (after asking).</summary>
        private async Task UpdateNow()
        {
            if (pendingUpdate == null) await CheckForUpdate(true, announce: false);
            if (pendingUpdate != null) InstallUpdate();
        }

        private async Task CheckForUpdate(bool asked, bool announce = true)
        {
            try
            {
                // Up to Updater.Attempts attempts (two addresses of at most half a minute each), as Metronome's setup.ps1 retries.
                using (var cancel = new CancellationTokenSource(TimeSpan.FromMinutes(45)))
                    pendingUpdate = await Updater.Newer(cancel.Token, asked ? Retrying("Wizard update") : null);
                settings.LastUpdateCheck = DateTime.UtcNow.ToString("o");
                settings.Save();
                if (pendingUpdate != null)
                {
                    update.Text = "Install update " + pendingUpdate.Version + "…";
                    if (announce) Balloon("Wizard update available", "Version " + pendingUpdate.Version + ". Click here, or choose Install update in the menu.", true);
                }
                else if (asked) MessageBox.Show("Wizard " + Paths.Version + " is up to date.", "Wizard", MessageBoxButtons.OK, MessageBoxIcon.Information);
            }
            catch (Exception error)
            {
                Log.Error("update check", error);
                if (asked) MessageBox.Show("Wizard could not check for updates: " + error.Message, "Wizard", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }
        }

        private async void InstallUpdate()
        {
            var release = pendingUpdate;
            if (release == null) return;
            var running = busy ? " A question is still running; it will be stopped." : "";
            if (MessageBox.Show("Install Wizard " + release.Version + " now? Wizard closes for a moment and starts again." + running,
                    "Wizard update", MessageBoxButtons.OKCancel, MessageBoxIcon.Question) != DialogResult.OK) return;
            try
            {
                Balloon("Wizard update", "Downloading version " + release.Version + "…");
                string installer;
                using (var cancel = new CancellationTokenSource(TimeSpan.FromMinutes(60)))
                    installer = await Updater.Download(release, cancel.Token, Retrying("Wizard update"));
                Log.Write("installing update " + release.Version + " from " + installer);
                await Task.Run(() => backend.Stop());
                Updater.Install(installer, paths);
                Quit(stopService: false);
            }
            catch (Exception error)
            {
                Log.Error("update", error);
                MessageBox.Show("The update was not installed: " + error.Message, "Wizard update", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            }
        }

        /// <summary>Says once, on the first failed attempt, that Wizard keeps trying (the attempts run off the UI thread).</summary>
        private Action<int, string> Retrying(string title)
        {
            return (attempt, error) =>
            {
                if (attempt == 1) ui.Post(_ => Balloon(title, "GitHub did not answer (" + error + "). Wizard keeps trying, up to "
                    + Updater.Attempts + " times."), null);
            };
        }

        private void Balloon(string title, string text, bool forUpdate = false)
        {
            balloonForUpdate = forUpdate;
            tray.ShowBalloonTip(6000, title, text, ToolTipIcon.Info);
        }

        private string Command => "\"" + Application.ExecutablePath + "\"";

        private bool StartsWithWindows()
        {
            using (var key = Registry.CurrentUser.OpenSubKey(RunKey)) return key?.GetValue("Wizard") is string value && value.Length > 0;
        }

        private void SetStartWithWindows(bool on)
        {
            using (var key = Registry.CurrentUser.CreateSubKey(RunKey))
            {
                if (on) key.SetValue("Wizard", Command); else key.DeleteValue("Wizard", false);
            }
        }

        public void Quit(bool stopService = true)
        {
            if (quitting) return;
            quitting = true;
            Log.Write("quitting");
            if (stopService) backend.Stop();
            tray.Visible = false;
            panel.PrepareExit();
            ExitThread();
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing)
            {
                hotkey.Dispose();
                tray.Dispose();
                updateTimer.Dispose();
                button.Dispose();
                panel.Dispose();
                backend.Dispose();
                menu.Dispose();
            }
            base.Dispose(disposing);
        }
    }
}
