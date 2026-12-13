using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;

namespace FxExec
{
    internal static class Program
    {
        internal const string DefaultStatusUrl = "http://127.0.0.1:8795/edge/v1/status";
        internal static readonly int ActivateMessage = RegisterWindowMessage("FxExec.Activate.1");

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        private static extern int RegisterWindowMessage(string name);

        [DllImport("user32.dll")]
        private static extern bool PostMessage(IntPtr window, int message, IntPtr wParam, IntPtr lParam);

        [STAThread]
        private static int Main(string[] args)
        {
            string url = Argument(args, "--status-url") ?? DefaultStatusUrl;
            string root = Argument(args, "--root");
            if (String.IsNullOrEmpty(root))
                root = Path.GetDirectoryName(Application.ExecutablePath);
            root = Path.GetFullPath(root);
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            bool firstInstance;
            using (var instance = new Mutex(true, @"Local\FxExec.Panel.1", out firstInstance))
            {
                if (!firstInstance)
                {
                    PostMessage(new IntPtr(0xffff), ActivateMessage, IntPtr.Zero, IntPtr.Zero);
                    return 0;
                }
                using (var form = new PanelForm(url, root))
                {
                    Application.Run(form);
                }
                return 0;
            }
        }

        private static string Argument(string[] args, string name)
        {
            int index = Array.IndexOf(args, name);
            return index >= 0 && index + 1 < args.Length ? args[index + 1] : null;
        }
    }

    // Small helpers for reading the loosely typed JSON tree.
    internal static class J
    {
        internal static Dictionary<string, object> Obj(object source, string key)
        {
            var d = source as Dictionary<string, object>;
            if (d == null || !d.ContainsKey(key)) return null;
            return d[key] as Dictionary<string, object>;
        }

        internal static object[] List(object source, string key)
        {
            var d = source as Dictionary<string, object>;
            if (d == null || !d.ContainsKey(key)) return new object[0];
            var arr = d[key] as object[];
            if (arr != null) return arr;
            var list = d[key] as System.Collections.ArrayList;
            return list != null ? list.ToArray() : new object[0];
        }

        internal static string Str(object source, string key)
        {
            var d = source as Dictionary<string, object>;
            if (d == null || !d.ContainsKey(key) || d[key] == null) return null;
            return Convert.ToString(d[key], CultureInfo.InvariantCulture);
        }

        internal static long Num(object source, string key)
        {
            var d = source as Dictionary<string, object>;
            if (d == null || !d.ContainsKey(key) || d[key] == null) return 0;
            try { return Convert.ToInt64(Convert.ToDouble(d[key], CultureInfo.InvariantCulture)); }
            catch (FormatException) { return 0; }
            catch (InvalidCastException) { return 0; }
            catch (OverflowException) { return 0; }
        }

        internal static DateTimeOffset? Time(object source, string key)
        {
            string text = Str(source, key);
            if (String.IsNullOrEmpty(text)) return null;
            DateTimeOffset value;
            if (DateTimeOffset.TryParse(text, CultureInfo.InvariantCulture,
                DateTimeStyles.AssumeUniversal | DateTimeStyles.AdjustToUniversal, out value))
                return value;
            return null;
        }
    }

    internal enum WatchState { Starting, Running, Backoff, Held, PortBusy, OtherRunning, Adopted, MissingRuntime, Stopped }

    internal sealed class WatchSnapshot
    {
        internal WatchState State;
        internal string Text;
        internal string LastExit;
        internal int RestartsToday;
    }

    // Keeps the Python executor running: starts it, restarts it after a crash,
    // honours the hold file and the stop-request file.
    internal sealed class Supervisor
    {
        // Exit codes of "fx edge run": 0 normal stop, 3 another instance holds the lock,
        // 4 paused by the hold file, 5 the market-data port is still taken by the old relay.
        private const int ExitNormal = 0;
        private const int ExitOtherInstance = 3;
        private const int ExitHeld = 4;
        private const int ExitPortBusy = 5;
        private const int MaxBackoffSeconds = 60;
        private const int HealthyRunMinutes = 10;
        private const int LogKeepDays = 14;

        private readonly string root;
        private readonly string statusUrl;
        private readonly string runDir;
        private readonly string holdPath;
        private readonly string stopPath;
        private readonly string logDir;
        private readonly object gate = new object();
        private Thread thread;
        private volatile bool quit;
        private volatile bool stopped;
        private Process child;
        private WatchState state = WatchState.Starting;
        private string text = "正在啟動…";
        private string lastExit = "";
        private int restarts;
        private DateTime restartDay = DateTime.Today;

        internal Supervisor(string root, string statusUrl)
        {
            this.root = root;
            this.statusUrl = statusUrl;
            string edge = Path.Combine(root, ".edge");
            runDir = Path.Combine(edge, "run");
            holdPath = Path.Combine(runDir, "hold");
            stopPath = Path.Combine(runDir, "stop-request");
            logDir = Path.Combine(edge, "logs");
        }

        internal void Start()
        {
            thread = new Thread(Loop);
            thread.IsBackground = true;
            thread.Name = "FxExec.Supervisor";
            thread.Start();
        }

        internal WatchSnapshot Snapshot()
        {
            lock (gate)
            {
                if (restartDay != DateTime.Today) { restartDay = DateTime.Today; restarts = 0; }
                var snap = new WatchSnapshot();
                snap.State = state;
                snap.Text = text;
                snap.LastExit = lastExit;
                snap.RestartsToday = restarts;
                return snap;
            }
        }

        internal bool IsHeld()
        {
            return File.Exists(holdPath);
        }

        internal void WriteHold()
        {
            Directory.CreateDirectory(runDir);
            File.WriteAllText(holdPath, DateTime.UtcNow.ToString("o", CultureInfo.InvariantCulture) + " panel\r\n");
        }

        internal void ClearHold()
        {
            if (File.Exists(holdPath)) File.Delete(holdPath);
        }

        // alsoStopExecutor: true = ask the executor to stop and wait (max 15 s, then kill);
        // false = only stop watching, the executor keeps running.
        internal void Stop(bool alsoStopExecutor)
        {
            if (stopped) return;
            stopped = true;
            quit = true;
            Process p = child;
            if (alsoStopExecutor)
            {
                try
                {
                    Directory.CreateDirectory(runDir);
                    File.WriteAllText(stopPath, DateTime.UtcNow.ToString("o", CultureInfo.InvariantCulture) + " panel\r\n");
                }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
                bool gone = false;
                if (p != null)
                {
                    try { gone = p.WaitForExit(15000); }
                    catch (InvalidOperationException) { gone = true; }
                    catch (Win32Exception) { gone = true; }
                    if (!gone) KillTree(p);
                }
                else
                {
                    DateTime deadline = DateTime.UtcNow.AddSeconds(15);
                    while (Probe() && DateTime.UtcNow < deadline) Thread.Sleep(500);
                }
                try { if (File.Exists(stopPath)) File.Delete(stopPath); }
                catch (IOException) { }
                catch (UnauthorizedAccessException) { }
            }
            Thread t = thread;
            if (t != null && t != Thread.CurrentThread) t.Join(3000);
        }

        private static void KillTree(Process p)
        {
            try
            {
                var psi = new ProcessStartInfo("taskkill", "/PID " + p.Id + " /T /F");
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                using (var k = Process.Start(psi)) { k.WaitForExit(5000); }
            }
            catch (Win32Exception) { }
            catch (InvalidOperationException) { }
            try { if (!p.HasExited) p.Kill(); }
            catch (InvalidOperationException) { }
            catch (Win32Exception) { }
        }

        private void Set(WatchState newState, string newText)
        {
            lock (gate) { state = newState; text = newText; }
        }

        private void Pause(int milliseconds)
        {
            int waited = 0;
            while (!quit && waited < milliseconds)
            {
                Thread.Sleep(250);
                waited += 250;
            }
        }

        private bool Probe()
        {
            try
            {
                var request = (HttpWebRequest)WebRequest.Create(statusUrl);
                request.Timeout = 1500;
                request.ReadWriteTimeout = 1500;
                request.Proxy = null;
                using (var response = (HttpWebResponse)request.GetResponse())
                {
                    return true;
                }
            }
            catch (WebException ex) { return ex.Response != null; }
            catch (IOException) { return false; }
            catch (InvalidOperationException) { return false; }
        }

        private string LogPath()
        {
            return Path.Combine(logDir, "executor-" + DateTime.Now.ToString("yyyyMMdd", CultureInfo.InvariantCulture) + ".log");
        }

        private void Note(string message)
        {
            try
            {
                Directory.CreateDirectory(logDir);
                string line = "[看門狗 " + DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture) + "] " + message + "\r\n";
                byte[] bytes = new UTF8Encoding(false).GetBytes(line);
                using (var fs = new FileStream(LogPath(), FileMode.Append, FileAccess.Write, FileShare.ReadWrite))
                    fs.Write(bytes, 0, bytes.Length);
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }

        private void CleanLogs()
        {
            try
            {
                if (!Directory.Exists(logDir)) return;
                DateTime limit = DateTime.Now.AddDays(-LogKeepDays);
                foreach (string file in Directory.GetFiles(logDir, "executor-*.log"))
                {
                    try { if (File.GetLastWriteTime(file) < limit) File.Delete(file); }
                    catch (IOException) { }
                    catch (UnauthorizedAccessException) { }
                }
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
        }

        internal static string ExitReason(int code)
        {
            if (code == ExitNormal) return "正常停止";
            if (code == ExitOtherInstance) return "已有另一個執行器在運行";
            if (code == ExitHeld) return "暫停中";
            if (code == ExitPortBusy) return "行情埠被佔用（舊轉接仍在運行）";
            return "異常結束（代碼 " + code + "）";
        }

        private void Loop()
        {
            int backoff = 0;
            DateTime lastClean = DateTime.MinValue;
            while (!quit)
            {
                if ((DateTime.UtcNow - lastClean).TotalHours > 6)
                {
                    CleanLogs();
                    lastClean = DateTime.UtcNow;
                }
                if (File.Exists(holdPath))
                {
                    Set(WatchState.Held, "已暫停（主系統要求）");
                    Pause(5000);
                    continue;
                }
                if (Probe())
                {
                    Set(WatchState.Adopted, "執行器已在運行，面板只負責監看");
                    Pause(5000);
                    continue;
                }
                string python = Path.Combine(Path.Combine(root, "runtime"), "python.exe");
                if (!File.Exists(python))
                {
                    Set(WatchState.MissingRuntime, "找不到執行環境：" + python);
                    Pause(30000);
                    continue;
                }

                DateTime began = DateTime.UtcNow;
                int code;
                if (!RunOnce(python, out code))
                {
                    backoff = NextBackoff(backoff);
                    Set(WatchState.Backoff, "執行器無法啟動，" + backoff + " 秒後重試");
                    Pause(backoff * 1000);
                    continue;
                }
                if (quit) break;

                string reason = ExitReason(code);
                lock (gate)
                {
                    lastExit = reason + "　" + DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture);
                }
                Note("執行器退出：" + reason);
                int wait;
                if (code == ExitNormal)
                {
                    wait = 10;
                    Set(WatchState.Stopped, "執行器已正常停止，" + wait + " 秒後重新啟動");
                }
                else if (code == ExitOtherInstance)
                {
                    wait = 60;
                    Set(WatchState.OtherRunning, "已有另一個執行器在運行，" + wait + " 秒後再看");
                }
                else if (code == ExitHeld)
                {
                    wait = 2;
                    Set(WatchState.Held, "已暫停（主系統要求）");
                }
                else if (code == ExitPortBusy)
                {
                    wait = 10;
                    Set(WatchState.PortBusy, "等待行情埠釋放（舊轉接仍在運行）");
                }
                else
                {
                    if ((DateTime.UtcNow - began).TotalMinutes >= HealthyRunMinutes) backoff = 0;
                    backoff = NextBackoff(backoff);
                    wait = backoff;
                    lock (gate)
                    {
                        if (restartDay != DateTime.Today) { restartDay = DateTime.Today; restarts = 0; }
                        restarts++;
                    }
                    Set(WatchState.Backoff, "執行器異常結束，" + wait + " 秒後重新啟動");
                }
                Pause(wait * 1000);
            }
        }

        private static int NextBackoff(int current)
        {
            if (current <= 0) return 2;
            int next = current * 2;
            return next > MaxBackoffSeconds ? MaxBackoffSeconds : next;
        }

        // Runs the executor once; output is appended to the daily log by the shell,
        // so the executor keeps running (and logging) even if this panel is closed.
        private bool RunOnce(string python, out int code)
        {
            code = -1;
            try
            {
                Directory.CreateDirectory(runDir);
                Directory.CreateDirectory(logDir);
                if (File.Exists(stopPath)) File.Delete(stopPath);
                string log = LogPath();
                Note("啟動執行器");
                string inner = "\"" + python + "\" -u -m fx edge run >> \"" + log + "\" 2>&1";
                var psi = new ProcessStartInfo("cmd.exe", "/d /s /c \"" + inner + "\"");
                psi.WorkingDirectory = root;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
                psi.EnvironmentVariables["FX_EDGE_CONFIG"] = Path.Combine(Path.Combine(root, "config"), "edge.local.yaml");
                Process p = Process.Start(psi);
                child = p;
                Set(WatchState.Running, "執行器運行中（由面板看守）");
                while (!p.WaitForExit(500))
                {
                    if (quit) return true;
                }
                if (quit) return true;
                code = p.ExitCode;
                child = null;
                p.Dispose();
                return true;
            }
            catch (Win32Exception ex) { Note("無法啟動執行器：" + ex.Message); }
            catch (IOException ex) { Note("無法啟動執行器：" + ex.Message); }
            catch (UnauthorizedAccessException ex) { Note("無法啟動執行器：" + ex.Message); }
            catch (InvalidOperationException ex) { Note("無法啟動執行器：" + ex.Message); }
            return false;
        }
    }

    internal enum Light { Green, Yellow, Red, Gray }

    internal sealed class PanelForm : Form
    {
        private static readonly Color Ink = Color.FromArgb(25, 43, 56);
        private static readonly Color Subtle = Color.FromArgb(73, 91, 102);
        private static readonly Color Surface = Color.FromArgb(239, 244, 246);
        private static readonly Color Accent = Color.FromArgb(22, 104, 92);
        private static readonly Color Warning = Color.FromArgb(144, 64, 28);
        private static readonly Color Amber = Color.FromArgb(176, 112, 0);
        private static readonly Color Danger = Color.FromArgb(168, 38, 38);
        private static readonly Color NeutralBorder = Color.FromArgb(214, 224, 228);

        private const int StaleSeconds = 180;
        private const int OfflineSeconds = 6;
        private const int ControllerQuietSeconds = 600;

        [DllImport("user32.dll")]
        private static extern bool DestroyIcon(IntPtr handle);

        private readonly string statusUrl;
        private readonly Supervisor supervisor;
        private readonly Label watchBody = new Label();
        private Panel marketCard;
        private readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
        private readonly NotifyIcon tray = new NotifyIcon();
        private readonly Panel banner = new Panel();
        private readonly Label bannerText = new Label();
        private readonly Label bannerSub = new Label();
        private readonly FlowLayoutPanel flow = new FlowLayoutPanel();
        private readonly Label execBody = new Label();
        private readonly ListView market = new ListView();
        private readonly Label marketNote = new Label();
        private readonly Label backBody = new Label();
        private readonly Label backNote = new Label();
        private readonly Label diskBody = new Label();
        private readonly ListBox warnings = new ListBox();
        private readonly List<Panel> cards = new List<Panel>();

        private bool fetching;
        private bool reallyExit;
        private DateTime lastOk;
        private DateTime lastAttempt = DateTime.MinValue;
        private Light currentLight = Light.Gray;
        private Icon currentIcon;

        internal PanelForm(string statusUrl, string root)
        {
            this.statusUrl = statusUrl;
            supervisor = new Supervisor(root, statusUrl);
            lastOk = DateTime.UtcNow;
            Text = "自治執行器狀態";
            ClientSize = new Size(780, 700);
            MinimumSize = new Size(620, 460);
            StartPosition = FormStartPosition.CenterScreen;
            BackColor = Surface;
            ForeColor = Ink;
            Font = PickFont(10F, FontStyle.Regular);
            BuildLayout();
            BuildTray();
            SetLight(Light.Gray, "正在連線…", "");
            timer.Interval = 2000;
            timer.Tick += delegate { UpdateWatch(); Poll(); };
            Load += delegate { supervisor.Start(); UpdateWatch(); Poll(); timer.Start(); };
            Resize += delegate { LayoutCards(); };
        }

        private static Font PickFont(float size, FontStyle style)
        {
            string[] names = new string[] { "Microsoft JhengHei UI", "Microsoft JhengHei", "Segoe UI" };
            foreach (string name in names)
            {
                try
                {
                    var f = new Font(name, size, style);
                    if (String.Equals(f.Name, name, StringComparison.OrdinalIgnoreCase)) return f;
                    f.Dispose();
                }
                catch (ArgumentException) { }
            }
            return new Font(FontFamily.GenericSansSerif, size, style);
        }

        private void BuildLayout()
        {
            banner.Dock = DockStyle.Top;
            banner.Height = 92;
            banner.Padding = new Padding(24, 12, 24, 10);
            bannerText.Dock = DockStyle.Top;
            bannerText.Height = 42;
            bannerText.Font = PickFont(20F, FontStyle.Bold);
            bannerText.ForeColor = Color.White;
            bannerText.AutoEllipsis = true;
            bannerSub.Dock = DockStyle.Fill;
            bannerSub.ForeColor = Color.White;
            bannerSub.Font = PickFont(10F, FontStyle.Regular);
            banner.Controls.Add(bannerSub);
            banner.Controls.Add(bannerText);

            flow.Dock = DockStyle.Fill;
            flow.FlowDirection = FlowDirection.TopDown;
            flow.WrapContents = false;
            flow.AutoScroll = true;
            flow.Padding = new Padding(16, 12, 16, 12);

            execBody.AutoSize = false;
            execBody.Height = 24;
            flow.Controls.Add(MakeCard("執行器", execBody, 28));

            watchBody.AutoSize = false;
            watchBody.Height = 72;
            flow.Controls.Add(MakeCard("看守狀態", watchBody, 72));

            market.View = View.Details;
            market.FullRowSelect = true;
            market.GridLines = false;
            market.HeaderStyle = ColumnHeaderStyle.Nonclustered;
            market.BorderStyle = BorderStyle.None;
            market.Columns.Add("來源", 170);
            market.Columns.Add("品種", 80);
            market.Columns.Add("最後一根 K 線", 210);
            market.Columns.Add("多久之前", 110);
            market.Columns.Add("缺口", 60);
            marketNote.AutoSize = false;
            marketNote.ForeColor = Subtle;
            var marketHost = new Panel();
            marketHost.Height = 60;
            marketNote.Dock = DockStyle.Bottom;
            marketNote.Height = 24;
            market.Dock = DockStyle.Fill;
            marketHost.Controls.Add(market);
            marketHost.Controls.Add(marketNote);
            marketCard = MakeCard("行情", marketHost, 0);
            flow.Controls.Add(marketCard);

            var backHost = new Panel();
            backBody.Dock = DockStyle.Top;
            backBody.Height = 72;
            backNote.Dock = DockStyle.Fill;
            backNote.ForeColor = Warning;
            backHost.Controls.Add(backNote);
            backHost.Controls.Add(backBody);
            backHost.Height = 110;
            flow.Controls.Add(MakeCard("回傳主系統", backHost, 0));

            diskBody.AutoSize = false;
            diskBody.Height = 24;
            flow.Controls.Add(MakeCard("磁碟", diskBody, 28));

            warnings.BorderStyle = BorderStyle.None;
            warnings.Height = 80;
            warnings.IntegralHeight = false;
            warnings.DrawMode = DrawMode.OwnerDrawFixed;
            warnings.ItemHeight = 22;
            warnings.DrawItem += DrawWarning;
            flow.Controls.Add(MakeCard("告警", warnings, 0));

            Controls.Add(flow);
            Controls.Add(banner);
        }

        private Panel MakeCard(string title, Control body, int bodyHeight)
        {
            var card = new Panel();
            card.BackColor = Color.White;
            card.Padding = new Padding(16, 10, 16, 12);
            card.Margin = new Padding(0, 0, 0, 12);
            var head = new Label();
            head.Text = title;
            head.Dock = DockStyle.Top;
            head.Height = 28;
            head.Font = PickFont(11F, FontStyle.Bold);
            head.ForeColor = Accent;
            body.Dock = DockStyle.Fill;
            card.Controls.Add(body);
            card.Controls.Add(head);
            card.Tag = bodyHeight > 0 ? bodyHeight : body.Height;
            card.Paint += delegate(object sender, PaintEventArgs e)
            {
                var c = (Control)sender;
                using (var pen = new Pen(NeutralBorder))
                    e.Graphics.DrawRectangle(pen, 0, 0, c.Width - 1, c.Height - 1);
            };
            cards.Add(card);
            return card;
        }

        private void LayoutCards()
        {
            int width = flow.ClientSize.Width - flow.Padding.Horizontal - SystemInformation.VerticalScrollBarWidth;
            if (width < 300) width = 300;
            foreach (Panel card in cards)
            {
                int body = (int)card.Tag;
                card.Width = width;
                card.Height = body + 28 + card.Padding.Vertical;
            }
        }

        private void SetCardBody(Panel card, int body)
        {
            card.Tag = body;
        }

        private void DrawWarning(object sender, DrawItemEventArgs e)
        {
            if (e.Index < 0) return;
            e.DrawBackground();
            using (var brush = new SolidBrush(Warning))
                e.Graphics.DrawString(Convert.ToString(warnings.Items[e.Index]), Font, brush, e.Bounds.X + 2, e.Bounds.Y + 2);
        }

        private void BuildTray()
        {
            var menu = new ContextMenuStrip();
            menu.Items.Add("開啟面板", null, delegate { ShowPanel(); });
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("暫停執行器", null, delegate { PauseExecutor(); });
            menu.Items.Add("恢復執行器", null, delegate { ResumeExecutor(); });
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("結束面板", null, delegate { AskExit(); });
            tray.ContextMenuStrip = menu;
            tray.DoubleClick += delegate { ShowPanel(); };
            tray.Visible = true;
        }

        private void PauseExecutor()
        {
            ShowPanel();
            DialogResult answer = MessageBox.Show(this,
                "要暫停執行器嗎？\n\n暫停期間執行器不會運行，直到按「恢復執行器」為止。",
                "暫停執行器", MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2);
            if (answer != DialogResult.Yes) return;
            try { supervisor.WriteHold(); }
            catch (IOException ex) { MessageBox.Show(this, "暫停失敗：" + ex.Message, "暫停執行器"); }
            catch (UnauthorizedAccessException ex) { MessageBox.Show(this, "暫停失敗：" + ex.Message, "暫停執行器"); }
            UpdateWatch();
        }

        private void ResumeExecutor()
        {
            ShowPanel();
            DialogResult answer = MessageBox.Show(this,
                "要恢復執行器嗎？\n\n幾秒內會重新啟動執行器。",
                "恢復執行器", MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2);
            if (answer != DialogResult.Yes) return;
            try { supervisor.ClearHold(); }
            catch (IOException ex) { MessageBox.Show(this, "恢復失敗：" + ex.Message, "恢復執行器"); }
            catch (UnauthorizedAccessException ex) { MessageBox.Show(this, "恢復失敗：" + ex.Message, "恢復執行器"); }
            UpdateWatch();
        }

        private void AskExit()
        {
            ShowPanel();
            DialogResult answer = MessageBox.Show(this,
                "同時停止執行器？\n\n是：連執行器一起停止（最多等 15 秒）\n否：只關面板，執行器繼續運行\n取消：不結束",
                "結束面板", MessageBoxButtons.YesNoCancel, MessageBoxIcon.Question, MessageBoxDefaultButton.Button3);
            if (answer == DialogResult.Cancel) return;
            if (answer == DialogResult.No)
            {
                supervisor.Stop(false);
                reallyExit = true;
                Close();
                return;
            }
            Cursor = Cursors.WaitCursor;
            Enabled = false;
            Task.Run(delegate
            {
                supervisor.Stop(true);
                try
                {
                    BeginInvoke(new MethodInvoker(delegate { reallyExit = true; Close(); }));
                }
                catch (InvalidOperationException) { }
                catch (ObjectDisposedException) { }
            });
        }

        private void UpdateWatch()
        {
            WatchSnapshot snap = supervisor.Snapshot();
            var sb = new StringBuilder();
            sb.Append(snap.Text);
            sb.Append("\n最近一次退出：").Append(String.IsNullOrEmpty(snap.LastExit) ? "尚無" : snap.LastExit);
            sb.Append("\n今天重啟 ").Append(snap.RestartsToday).Append(" 次");
            watchBody.Text = sb.ToString();
        }

        private void ShowPanel()
        {
            Show();
            ShowInTaskbar = true;
            if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
            Activate();
        }

        protected override void WndProc(ref Message message)
        {
            if (message.Msg == Program.ActivateMessage && Program.ActivateMessage != 0)
            {
                ShowPanel();
                return;
            }
            base.WndProc(ref message);
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (!reallyExit && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true;
                Hide();
                return;
            }
            timer.Stop();
            supervisor.Stop(false);
            tray.Visible = false;
            tray.Dispose();
            base.OnFormClosing(e);
        }

        // ---- polling -------------------------------------------------------

        private void Poll()
        {
            if (fetching) return;
            fetching = true;
            lastAttempt = DateTime.UtcNow;
            string url = statusUrl;
            Task.Run(delegate
            {
                Dictionary<string, object> data = null;
                try
                {
                    var request = (HttpWebRequest)WebRequest.Create(url);
                    request.Timeout = 3000;
                    request.ReadWriteTimeout = 3000;
                    request.Proxy = null;
                    using (var response = (HttpWebResponse)request.GetResponse())
                    using (var reader = new StreamReader(response.GetResponseStream(), Encoding.UTF8))
                    {
                        string body = reader.ReadToEnd();
                        data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(body);
                    }
                }
                catch (WebException) { }
                catch (IOException) { }
                catch (ArgumentException) { }
                catch (InvalidOperationException) { }
                try
                {
                    BeginInvoke(new MethodInvoker(delegate { Apply(data); }));
                }
                catch (InvalidOperationException) { }
                catch (ObjectDisposedException) { }
            });
        }

        private void Apply(Dictionary<string, object> data)
        {
            fetching = false;
            if (data == null)
            {
                WatchSnapshot snap = supervisor.Snapshot();
                if (snap.State == WatchState.Held)
                {
                    SetLight(Light.Yellow, "已暫停（主系統要求）", "執行器暫停中，不會處理行情與指令；恢復後會自動啟動。");
                    return;
                }
                if (snap.State == WatchState.PortBusy)
                {
                    SetLight(Light.Yellow, "等待行情埠釋放（舊轉接仍在運行）", "舊的行情轉接還沒停止，每 10 秒會再試一次。");
                    return;
                }
                if ((DateTime.UtcNow - lastOk).TotalSeconds > OfflineSeconds)
                    SetLight(Light.Red, "執行器沒有回應", "已超過 " + OfflineSeconds + " 秒連不上執行器。交易下單由執行器負責，請到工作站檢查它是否還在運行。");
                return;
            }
            lastOk = DateTime.UtcNow;
            if (J.Num(data, "schema") != 1)
            {
                SetLight(Light.Yellow, "面板版本過舊，請更新", "執行器回傳的內容這個面板看不懂，為免誤讀不予顯示。");
                return;
            }
            Render(data);
        }

        // ---- rendering -----------------------------------------------------

        private static string Local(DateTimeOffset t)
        {
            DateTimeOffset local = t.ToLocalTime();
            return local.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture)
                + "（UTC " + t.UtcDateTime.ToString("HH:mm", CultureInfo.InvariantCulture) + "）";
        }

        private static string Ago(TimeSpan span)
        {
            double s = span.TotalSeconds;
            if (s < 0) s = 0;
            if (s < 90) return ((int)s) + " 秒前";
            if (s < 5400) return ((int)(s / 60)) + " 分鐘前";
            if (s < 172800) return ((int)(s / 3600)) + " 小時前";
            return ((int)(s / 86400)) + " 天前";
        }

        private static string Span(TimeSpan span)
        {
            int days = (int)span.TotalDays;
            int hours = span.Hours;
            int minutes = span.Minutes;
            if (days > 0) return days + " 天 " + hours + " 小時 " + minutes + " 分";
            if (hours > 0) return hours + " 小時 " + minutes + " 分";
            return minutes + " 分 " + span.Seconds + " 秒";
        }

        private static bool MarketClosed(DateTimeOffset utc)
        {
            DateTime t = utc.UtcDateTime;
            if (t.DayOfWeek == DayOfWeek.Saturday) return true;
            if (t.DayOfWeek == DayOfWeek.Friday && t.Hour >= 22) return true;
            if (t.DayOfWeek == DayOfWeek.Sunday && t.Hour < 22) return true;
            return false;
        }

        private void Render(Dictionary<string, object> data)
        {
            DateTimeOffset now = J.Time(data, "now") ?? DateTimeOffset.UtcNow;
            bool yellow = false;
            var reasons = new List<string>();

            // Executor
            DateTimeOffset? started = J.Time(data, "started_at");
            string up = started.HasValue ? Span(now - started.Value) : "未知";
            execBody.Text = "版本 " + (J.Str(data, "version") ?? "未知") + "　　已運行 " + up
                + "　　程序號 " + J.Num(data, "pid");

            // Market
            bool anyBar = false;
            bool allStale = true;
            int staleCount = 0;
            var rows = new List<ListViewItem>();
            foreach (object so in J.List(data, "sources"))
            {
                string name = J.Str(so, "source") ?? "（未命名）";
                var symbols = J.List(so, "symbols");
                if (symbols.Length == 0)
                {
                    var item = new ListViewItem(new string[] { name, "—", "尚無資料", "", "" });
                    item.ForeColor = Amber;
                    rows.Add(item);
                    staleCount++;
                    continue;
                }
                foreach (object sy in symbols)
                {
                    var bar = J.Time(sy, "last_bar");
                    string barText = "尚無資料";
                    string agoText = "";
                    bool stale = true;
                    if (bar.HasValue)
                    {
                        anyBar = true;
                        TimeSpan age = now - bar.Value;
                        barText = Local(bar.Value);
                        agoText = Ago(age);
                        stale = age.TotalSeconds > StaleSeconds;
                    }
                    if (!stale) allStale = false;
                    else staleCount++;
                    long gaps = J.Num(sy, "gaps_open");
                    var row = new ListViewItem(new string[] { name, J.Str(sy, "symbol") ?? "", barText, agoText, gaps.ToString(CultureInfo.InvariantCulture) });
                    row.Tag = stale;
                    if (gaps > 0) row.ForeColor = Amber;
                    rows.Add(row);
                }
            }
            bool closed = MarketClosed(now);
            bool restMode = closed && allStale && rows.Count > 0;
            foreach (ListViewItem row in rows)
            {
                if (row.Tag is bool && (bool)row.Tag)
                    row.ForeColor = restMode ? Subtle : Amber;
            }
            market.BeginUpdate();
            market.Items.Clear();
            foreach (ListViewItem row in rows) market.Items.Add(row);
            market.EndUpdate();
            if (rows.Count == 0)
            {
                marketNote.Text = "目前沒有收到任何行情。";
                marketNote.ForeColor = Amber;
                yellow = true;
                reasons.Add("還沒有收到行情");
            }
            else if (restMode)
            {
                marketNote.Text = "休市中（週五 22:00 至週日 22:00 UTC），行情沒有更新是正常的。";
                marketNote.ForeColor = Subtle;
            }
            else if (staleCount > 0)
            {
                marketNote.Text = "有 " + staleCount + " 項行情超過 3 分鐘沒有更新（標黃）。";
                marketNote.ForeColor = Amber;
                yellow = true;
                reasons.Add("部分行情超過 3 分鐘沒有更新");
            }
            else
            {
                marketNote.Text = "行情更新正常。";
                marketNote.ForeColor = Accent;
            }
            marketNote.Text += "　時間為本機時區，括號內為 UTC。";
            int marketHeight = 26 + rows.Count * 20 + 12;
            if (marketHeight < 90) marketHeight = 90;
            if (marketHeight > 320) marketHeight = 320;
            SetCardBody(marketCard, marketHeight + 30);

            // Back to the main system
            var outbox = J.Obj(data, "outbox");
            var controller = J.Obj(data, "controller");
            long lastRecorded = J.Num(outbox, "last_seq");
            long received = J.Num(controller, "acked_seq");
            long pending = J.Num(outbox, "unacked");
            var contact = J.Time(controller, "last_contact");
            var recordedAt = J.Time(outbox, "last_at");
            var sb = new StringBuilder();
            sb.Append("已記錄到第 ").Append(lastRecorded).Append(" 筆");
            if (recordedAt.HasValue) sb.Append("（").Append(Local(recordedAt.Value)).Append("）");
            sb.Append("\n主系統已收到第 ").Append(received).Append(" 筆\n尚未回傳 ").Append(pending).Append(" 筆\n主系統最後聯繫：");
            sb.Append(contact.HasValue ? Local(contact.Value) + "，" + Ago(now - contact.Value) : "尚未聯繫過");
            backBody.Text = sb.ToString();
            bool quiet = !contact.HasValue || (now - contact.Value).TotalSeconds > ControllerQuietSeconds;
            if (quiet)
            {
                backNote.Text = "已超過 10 分鐘沒有主系統的聯繫。交易不受影響，恢復連線後自動補傳。";
                yellow = true;
                reasons.Add("主系統超過 10 分鐘沒有聯繫");
            }
            else backNote.Text = "";

            // Disk and warnings
            long freeMib = J.Num(data, "disk_free_mib");
            diskBody.Text = "剩餘 " + (freeMib >= 1024 ? (freeMib / 1024.0).ToString("0.0", CultureInfo.InvariantCulture) + " GB" : freeMib + " MB");
            warnings.Items.Clear();
            object[] warns = J.List(data, "warnings");
            foreach (object w in warns) warnings.Items.Add("● " + Convert.ToString(w));
            if (warns.Length == 0) warnings.Items.Add("沒有告警");
            if (warns.Length > 0)
            {
                yellow = true;
                reasons.Add("執行器有 " + warns.Length + " 則告警");
            }

            LayoutCards();
            if (yellow)
                SetLight(Light.Yellow, "行情或主系統連線有延遲", String.Join("；", reasons.ToArray()));
            else
                SetLight(Light.Green, "正常運行", restMode ? "目前休市中。" : "所有項目都在正常範圍內。");
        }

        private void SetLight(Light light, string headline, string detail)
        {
            Color color = light == Light.Green ? Accent
                : light == Light.Yellow ? Amber
                : light == Light.Red ? Danger : Color.FromArgb(110, 120, 128);
            banner.BackColor = color;
            bannerText.BackColor = color;
            bannerSub.BackColor = color;
            bannerText.Text = headline;
            bannerSub.Text = detail;
            if (light != currentLight)
            {
                currentLight = light;
                UpdateTrayIcon(color);
            }
            string tip = "自治執行器：" + headline;
            tray.Text = tip.Length > 60 ? tip.Substring(0, 60) : tip;
            LayoutCards();
        }

        private void UpdateTrayIcon(Color color)
        {
            using (var bitmap = new Bitmap(32, 32))
            {
                using (var g = Graphics.FromImage(bitmap))
                {
                    g.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
                    using (var brush = new SolidBrush(color)) g.FillEllipse(brush, 3, 3, 26, 26);
                    using (var pen = new Pen(Color.White, 2F)) g.DrawEllipse(pen, 3, 3, 26, 26);
                }
                IntPtr handle = bitmap.GetHicon();
                Icon fresh = (Icon)Icon.FromHandle(handle).Clone();
                DestroyIcon(handle);
                tray.Icon = fresh;
                Icon = fresh;
                if (currentIcon != null) currentIcon.Dispose();
                currentIcon = fresh;
            }
        }
    }
}
