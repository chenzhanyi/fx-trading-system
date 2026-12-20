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

#if WITH_RESEARCH
[assembly: System.Reflection.AssemblyProduct("FX Integrated Workstation")]
#endif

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
        private const int ExitConfig = 6;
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
            if (code == ExitConfig) return "設定有誤，無法啟動（詳見日誌）";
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
                string inner = "\"" + python + "\" -u -m fx.edge run >> \"" + log + "\" 2>&1";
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
        private static readonly Color Subtle = Color.FromArgb(72, 93, 102);
        private static readonly Color Surface = Color.FromArgb(242, 246, 246);
        private static readonly Color Accent = Color.FromArgb(12, 99, 85);
        private static readonly Color Warning = Color.FromArgb(145, 74, 10);
        private static readonly Color Danger = Color.FromArgb(166, 35, 40);
        private static readonly Color Border = Color.FromArgb(216, 226, 227);
        private const int StaleSeconds = 180;
        private const int OfflineSeconds = 6;
        private const int ControllerQuietSeconds = 600;
        private const int WmDpiChanged = 0x02E0;

        [DllImport("user32.dll")]
        private static extern bool DestroyIcon(IntPtr handle);
        [DllImport("user32.dll")]
        private static extern uint GetDpiForWindow(IntPtr window);

        private readonly string statusUrl;
        private readonly Supervisor supervisor;
        private readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
        private readonly NotifyIcon tray = new NotifyIcon();
        private readonly Panel navigation = new Panel();
        private readonly Label brand = new Label();
        private readonly Button overview = new Button();
        private readonly Panel viewport = new Panel();
        private readonly Panel page = new Panel();
        private readonly Button diagnostics = new Button();
        private readonly List<Label> lines = new List<Label>();
        private readonly List<Font> fonts = new List<Font>();
        private readonly bool preview;
#if WITH_RESEARCH
        private readonly Button researchTab = new Button();
        private readonly FxWorker.WorkerForm research;
#endif
        private bool fetching, reallyExit, expanded, layingOut, ready;
        private int dpi = 96, lineIndex, inset;
        private DateTime lastOk;
        private Light currentLight = Light.Gray;
        private Icon currentIcon;
        private string headline = "正在連線", reason = "正在讀取工作站狀態。";
        private string delivery = "", watch = "", technical = "", quotesDetail = "";
        private readonly List<Quote> quotes = new List<Quote>();
        private readonly List<string> alerts = new List<string>();
        private bool validReport, deliveryWarning;

        private string marketLabel = "行情";
        private sealed class Quote
        {
            internal string Source, Symbol, Status, Gaps;
            internal Color StatusColor, GapColor;
        }

        internal PanelForm(string statusUrl, string root, bool previewOnly = false)
        {
            this.statusUrl = statusUrl;
            preview = previewOnly;
            supervisor = new Supervisor(root, statusUrl);
            lastOk = DateTime.UtcNow;
            Text = "外匯工作站";
            AutoScaleMode = AutoScaleMode.None;
            StartPosition = FormStartPosition.CenterScreen;
            BackColor = Surface;
            ForeColor = Ink;
            DoubleBuffered = true;
            using (var g = Graphics.FromHwnd(IntPtr.Zero)) dpi = (int)Math.Max(96F, g.DpiX);

            navigation.BackColor = Color.White;
            brand.Text = "外匯工作站";
            brand.TextAlign = ContentAlignment.MiddleLeft;
            brand.ForeColor = Ink;
            navigation.Controls.Add(brand);
            SetupButton(overview, "工作站總覽");
            overview.Click += delegate { SelectResearch(false); };
            navigation.Controls.Add(overview);
#if WITH_RESEARCH
            SetupButton(researchTab, "研究任務");
            researchTab.Click += delegate { SelectResearch(true); };
            navigation.Controls.Add(researchTab);
            research = new FxWorker.WorkerForm(root, true);
            research.TopLevel = false;
            research.FormBorderStyle = FormBorderStyle.None;
            research.Dock = DockStyle.None;
            Controls.Add(research);
#endif
            viewport.AutoScroll = true;
            viewport.BackColor = Color.White;
            page.BackColor = Color.White;
            viewport.Controls.Add(page);
            SetupButton(diagnostics, "展開進階診斷");
            diagnostics.Name = "Diagnostics";
            diagnostics.Click += delegate
            {
                expanded = !expanded;
                LayoutPage();
                if (expanded) viewport.ScrollControlIntoView(diagnostics);
            };
            page.Controls.Add(diagnostics);
            Controls.Add(viewport);
            Controls.Add(navigation);
            if (!preview) BuildTray();
            ready = true;
            ScaleForDisplay(dpi, true);
            SelectResearch(false);
            timer.Interval = 2000;
            timer.Tick += delegate { UpdateWatch(); Poll(); };
            Load += delegate
            {
                if (preview) return;
                supervisor.Start();
                UpdateWatch();
                Poll();
                timer.Start();
#if WITH_RESEARCH
                research.StartEmbedded();
#endif
            };
        }

        private static void SetupButton(Button button, string text)
        {
            button.Text = text;
            button.FlatStyle = FlatStyle.Flat;
            button.FlatAppearance.BorderSize = 0;
            button.BackColor = Surface;
            button.ForeColor = Accent;
            button.Cursor = Cursors.Hand;
            button.UseMnemonic = false;
        }

        private static void MarkTab(Button button, bool selected)
        {
            button.BackColor = selected ? Accent : Color.White;
            button.ForeColor = selected ? Color.White : Subtle;
            button.FlatAppearance.MouseOverBackColor = selected ? Accent : Surface;
            button.FlatAppearance.MouseDownBackColor = selected ? Accent : Border;
        }

        internal void SelectResearch(bool showResearch)
        {
#if WITH_RESEARCH
            if (showResearch) research.Show();
            else research.Hide();
            MarkTab(researchTab, showResearch);
#else
            showResearch = false;
#endif
            viewport.Visible = !showResearch;
            MarkTab(overview, !showResearch);
            LayoutPage();
        }

        private int Px(int unit)
        {
            return (int)Math.Round(unit * dpi / 96.0);
        }

        private Font UiFont(int size, FontStyle style)
        {
            foreach (string name in new[] { "Microsoft JhengHei UI", "Microsoft YaHei UI", "Microsoft JhengHei", "Segoe UI" })
            {
                try
                {
                    Font f = new Font(name, Px(size), style, GraphicsUnit.Pixel);
                    if (String.Equals(f.Name, name, StringComparison.OrdinalIgnoreCase)) return f;
                    f.Dispose();
                }
                catch (ArgumentException) { }
            }
            return new Font(FontFamily.GenericSansSerif, Px(size), style, GraphicsUnit.Pixel);
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            if (!ready) return;
            try
            {
                int actual = (int)GetDpiForWindow(Handle);
                if (actual > 0 && actual != dpi) ScaleForDisplay(actual, true);
            }
            catch (EntryPointNotFoundException) { }
        }

        internal void ScaleForDisplay(int value, bool initial)
        {
            // WinForms keeps its current Font instance when assigned an equal font.
            if (fonts.Count > 0 && dpi == value) return;
            dpi = value;
            var old = fonts.ToArray();
            fonts.Clear();
            fonts.Add(UiFont(14, FontStyle.Regular));
            fonts.Add(UiFont(14, FontStyle.Bold));
            fonts.Add(UiFont(17, FontStyle.Bold));
            fonts.Add(UiFont(24, FontStyle.Bold));
            foreach (Label line in lines) line.Font = fonts[0];
            Font = fonts[0];
            brand.Font = fonts[2];
            overview.Font = diagnostics.Font = fonts[1];
#if WITH_RESEARCH
            researchTab.Font = fonts[1];
            research.SetEmbeddedDpi(dpi);
#endif
            Rectangle area = Screen.FromControl(this).WorkingArea;
            Size min = SizeFromClientSize(new Size(Px(360), Px(330)));
            MinimumSize = new Size(Math.Min(area.Width, min.Width), Math.Min(area.Height, min.Height));
            if (initial)
            {
                Size wanted = SizeFromClientSize(new Size(Px(806), Px(630)));
                Size = new Size(Math.Min(area.Width, wanted.Width), Math.Min(area.Height, wanted.Height));
            }
            LayoutPage();
            foreach (Font font in old) font.Dispose();
        }

        protected override void OnClientSizeChanged(EventArgs e)
        {
            base.OnClientSizeChanged(e);
            if (ready) LayoutPage();
        }

        // Measure actual wrapped text. Neither the number of feed rows nor a pixel height
        // is a reliable indication of how much space a translated status line needs.
        private int Line(string text, int x, int y, int width, int style, Color color,
                         Color background, int padding, ContentAlignment align)
        {
            if (lineIndex == lines.Count)
            {
                var label = new Label { UseMnemonic = false, AutoSize = false, TabStop = false };
                lines.Add(label);
                page.Controls.Add(label);
            }
            Label item = lines[lineIndex++];
            item.Font = fonts[style];
            item.TextAlign = align;
            item.ForeColor = color;
            item.BackColor = background;
            item.Padding = new Padding(0, padding, 0, padding);
            width = Math.Max(1, width);
            item.Text = text;
            int height = Math.Max(item.Font.Height + item.Padding.Vertical, item.GetPreferredSize(new Size(width, 0)).Height) + Px(2);
            item.SetBounds(x, y, width, height);
            item.Visible = true;
            return height;
        }

        private int TextLine(string text, int y, int style, Color color, int margin)
        {
            return Line(text, inset, y, page.Width - 2 * inset, style, color, page.BackColor,
                        Px(margin), ContentAlignment.MiddleLeft);
        }

        private int Rule(int y)
        {
            int h = Math.Max(1, Px(1));
            Line("", inset, y, page.Width - 2 * inset, 0, Border, Border, 0, ContentAlignment.MiddleLeft);
            lines[lineIndex - 1].Height = h;
            return h;
        }

        private int QuoteLine(int y, Quote row)
        {
            int w = page.Width - 2 * inset;
            int left = Math.Min(Px(172), w * 32 / 100);
            int right = Math.Min(Px(150), w * 31 / 100);
            int a = Line(row.Symbol, inset, y, left, 1, Ink, Color.White, Px(7), ContentAlignment.MiddleLeft);
            int b = Line(row.Status, inset + left, y, w - left - right, 0, row.StatusColor, Color.White, Px(7), ContentAlignment.MiddleLeft);
            int c = Line(row.Gaps, inset + w - right, y, right, 0, row.GapColor, Color.White, Px(7), ContentAlignment.MiddleRight);
            return Math.Max(a, Math.Max(b, c));
        }

        private void LayoutPage()
        {
            if (!ready || layingOut || IsDisposed || ClientSize.Width < 1 || WindowState == FormWindowState.Minimized) return;
            layingOut = true;
            SuspendLayout();
            page.SuspendLayout();
            viewport.SuspendLayout();
            try
            {
                int w = ClientSize.Width;
                bool narrow = w < Px(540);
                inset = Px(narrow ? 14 : 26);
                int top = Px(60), button = Px(narrow ? 92 : 116);
                navigation.SetBounds(0, 0, w, top);
                int next = w - inset;
#if WITH_RESEARCH
                next -= button;
                researchTab.SetBounds(next, Px(11), button, top - Px(22));
                next -= Px(4);
                research.SetBounds(0, top, w, Math.Max(1, ClientSize.Height - top));
#endif
                next -= button;
                overview.SetBounds(next, Px(11), button, top - Px(22));
                brand.SetBounds(inset, 0, Math.Max(1, next - inset - Px(5)), top);
                viewport.SetBounds(0, top, w, Math.Max(1, ClientSize.Height - top));
                // Reserve the scrollbar gutter so toggling details never moves the columns.
                page.Width = Math.Max(1, w - Math.Max(Px(18), SystemInformation.VerticalScrollBarWidth));
                lineIndex = 0;
                int y = Px(14);
                y += TextLine("●  " + headline, y, 3, LightColor(currentLight), 1);
                if (reason.Length > 0) y += TextLine(reason, y, 0, Subtle, 4);
                foreach (string alert in alerts) y += TextLine(alert, y, 1, Warning, 4);
                y += Px(11);
                y += Rule(y) + Px(12);
                y += TextLine(marketLabel, y, 2, Ink, 2);
                if (!validReport || quotes.Count == 0)
                    y += TextLine(validReport ? "等待 MT4 傳來行情。" : "行情狀態待確認", y, 0, Subtle, 7);
                else
                {
                    string lastSource = null;
                    int terminal = 0;
                    bool many = quotes[0].Source != quotes[quotes.Count - 1].Source;
                    foreach (Quote quote in quotes)
                    {
                        if (many && lastSource != quote.Source)
                            y += TextLine("行情連線 " + (++terminal), y, 1, Subtle, 4);
                        lastSource = quote.Source;
                        y += QuoteLine(y, quote);
                    }
                }
                y += Px(10);
                y += Rule(y) + Px(10);
                y += TextLine("回傳主系統", y, 1, Ink, 2);
                y += TextLine(validReport ? delivery : "回傳狀態待確認", y, 0, deliveryWarning ? Warning : Subtle, 3);
#if WITH_RESEARCH
                y += Px(8);
                y += TextLine("研究任務", y, 1, Ink, 2);
                y += TextLine(research.ResearchSummary, y, 0, research.ResearchWarning ? Warning : Subtle, 3);
#endif
                y += Px(14);
                diagnostics.Text = expanded ? "收合進階診斷  −" : "展開進階診斷  ＋";
                diagnostics.SetBounds(inset, y, page.Width - 2 * inset, Px(38));
                y += diagnostics.Height;
                if (expanded)
                {
                    y += Px(12);
                    if (validReport)
                    {
                        y += TextLine(technical, y, 0, Subtle, 6);
                        if (quotesDetail.Length > 0)
                            y += TextLine(quotesDetail, y, 0, Subtle, 6);
                    }
                    else y += TextLine("尚無可核實的即時狀態。", y, 0, Subtle, 4);
                    y += TextLine(watch, y, 0, Subtle, 6);
                }
                for (int n = lineIndex; n < lines.Count; ++n) lines[n].Visible = false;
                page.Height = y + Px(18);
            }
            finally
            {
                page.ResumeLayout(false);
                viewport.ResumeLayout(true);
                ResumeLayout(false);
                layingOut = false;
            }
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
#if WITH_RESEARCH
            if (research.Writing)
            {
                MessageBox.Show(this, "研究設定正在寫入，請稍後再結束。", "外匯工作站");
                return;
            }
#endif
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
            });
        }

        private void UpdateWatch()
        {
            WatchSnapshot snap = supervisor.Snapshot();
            var sb = new StringBuilder();
            sb.Append(snap.Text);
            sb.Append("\n最近一次退出：").Append(String.IsNullOrEmpty(snap.LastExit) ? "尚無" : snap.LastExit);
            sb.Append("\n今天重啟 ").Append(snap.RestartsToday).Append(" 次");
            watch = sb.ToString();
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
            if (message.Msg == WmDpiChanged && ready)
            {
                int value = (int)((long)message.WParam & 0xffff);
                if (value > 0) ScaleForDisplay(value, false);
                if (message.LParam != IntPtr.Zero)
                {
                    IntPtr r = message.LParam;
                    Bounds = Rectangle.FromLTRB(Marshal.ReadInt32(r), Marshal.ReadInt32(r, 4),
                                                Marshal.ReadInt32(r, 8), Marshal.ReadInt32(r, 12));
                }
                message.Result = IntPtr.Zero;
                return;
            }
            base.WndProc(ref message);
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            if (!preview && !reallyExit && e.CloseReason == CloseReason.UserClosing)
            {
                e.Cancel = true;
                Hide();
                return;
            }
            timer.Stop();
            if (!preview) supervisor.Stop(false);
            tray.Visible = false;
            tray.Dispose();
            base.OnFormClosing(e);
        }

        // ---- polling -------------------------------------------------------

        private void Poll()
        {
            if (fetching) return;
            fetching = true;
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
            });
        }

        internal void Apply(Dictionary<string, object> data)
        {
            fetching = false;
            if (data == null)
            {
                WatchSnapshot snap = supervisor.Snapshot();
                if (snap.State == WatchState.Held)
                    Unavailable(Light.Yellow, "執行器已暫停", "確定要繼續時，請從系統匣選擇「恢復執行器」。");
                else if (snap.State == WatchState.PortBusy)
                    Unavailable(Light.Yellow, "等待接收行情", "舊的行情轉接仍在運行，稍後會自動重試。");
                else if ((DateTime.UtcNow - lastOk).TotalSeconds > OfflineSeconds)
                    Unavailable(Light.Red, "執行器沒有回應", "請檢查本機執行器。連線恢復後會自動更新。");
                else
                    Unavailable(Light.Gray, "正在重新連線", "暫時讀不到行情和回傳狀態。");
                return;
            }
            if (J.Num(data, "schema") != 1)
            {
                Unavailable(Light.Yellow, "需要更新面板", "無法辨識執行器版本，請更新外匯工作站。");
                return;
            }
            DateTimeOffset? clock = J.Time(data, "now");
            if (!clock.HasValue || Math.Abs((DateTimeOffset.UtcNow - clock.Value).TotalSeconds) > OfflineSeconds)
            {
                Unavailable(Light.Gray, "狀態待確認", "還沒有收到最新的執行器狀態。");
                return;
            }
            lastOk = DateTime.UtcNow;
            validReport = true;
            Render(data, clock.Value);
        }

        private void Unavailable(Light light, string title, string message)
        {
            validReport = deliveryWarning = false;
            marketLabel = "行情";
            quotes.Clear();
            alerts.Clear();
            SetLight(light, title, message);
        }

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

        // Match the New York session times used for FX and gold in config/symbols.yaml.
        // An absent bar is never evidence that a feed is healthy.
        private static bool MarketClosed(DateTimeOffset utc, string symbol)
        {
            DateTimeOffset t;
            try { t = TimeZoneInfo.ConvertTimeBySystemTimeZoneId(utc, "Eastern Standard Time"); }
            catch (TimeZoneNotFoundException) { return false; }
            catch (InvalidTimeZoneException) { return false; }
            bool gold = symbol == "XAUUSD";
            return t.DayOfWeek == DayOfWeek.Saturday
                || (t.DayOfWeek == DayOfWeek.Friday && t.Hour >= 17)
                || (t.DayOfWeek == DayOfWeek.Sunday && t.Hour < (gold ? 18 : 17))
                || (gold && t.Hour == 17);
        }

        internal void Render(Dictionary<string, object> data, DateTimeOffset now)
        {
            validReport = true;
            quotes.Clear();
            alerts.Clear();
            int waiting = 0, gaps = 0, closed = 0;
            var marketTimes = new StringBuilder();
            string device = J.Str(data, "workstation") ?? J.Str(J.Obj(data, "packages"), "workstation");
            marketLabel = device == "windows-office" ? "行情 · 辦公室工作站" : device == "windows-mt4" ? "行情 · 家用工作站"
                : String.IsNullOrEmpty(device) ? "行情 · 本機" : "行情 · " + device;
            var selected = new SortedSet<string>(StringComparer.Ordinal);
            foreach (object item in J.List(data, "collection_symbols"))
                if (item is string && !String.IsNullOrWhiteSpace((string)item)) selected.Add((string)item);
            var missing = new SortedSet<string>(selected, StringComparer.Ordinal);
            bool reporting = false;
            foreach (object source in J.List(data, "sources"))
            {
                string name = J.Str(source, "source") ?? "未命名來源";
                bool fresh = J.Str(source, "report_fresh") == "True";
                bool connected = J.Str(source, "connected") == "True";
                reporting |= fresh && connected;
                object[] symbols = J.List(source, "symbols");
                if (symbols.Length == 0 && selected.Count == 0)
                {
                    waiting++;
                    quotes.Add(new Quote { Source = name, Symbol = "尚無品種", Status = "待確認",
                        Gaps = "未檢查", StatusColor = Warning, GapColor = Subtle });
                }
                foreach (object symbol in symbols)
                {
                    var row = new Quote { Source = name, Symbol = J.Str(symbol, "symbol") ?? "未知品種" };
                    if (selected.Count > 0 && !selected.Contains(row.Symbol)) continue;
                    missing.Remove(row.Symbol);
                    DateTimeOffset? bar = J.Time(symbol, "last_bar");
                    bool hasBar = bar.HasValue && bar.Value <= now;
                    bool resting = MarketClosed(now, row.Symbol);
                    bool late = hasBar && (now - bar.Value).TotalSeconds > StaleSeconds;
                    bool uncertain = selected.Count > 0 && (!fresh || !connected);
                    if (uncertain || !hasBar || (late && !resting))
                    {
                        waiting++;
                        row.Status = uncertain ? (fresh && J.Str(source, "connected") == "False" ? "券商斷線" : "待確認")
                            : !hasBar ? "等待報價" : Ago(now - bar.Value) + "更新";
                        row.StatusColor = Warning;
                    }
                    else
                    {
                        if (resting) closed++;
                        row.Status = resting ? "休市中" : "更新正常";
                        row.StatusColor = resting ? Subtle : Accent;
                    }
                    long count;
                    bool known = Int64.TryParse(J.Str(symbol, "gaps_open"), out count) && count >= 0;
                    if (known && count > 0) gaps++;
                    else if (!known && hasBar) waiting++;
                    row.Gaps = count > 0 ? count + " 處缺口" : hasBar && known && !uncertain ? "無缺口" : "待確認";
                    row.GapColor = count > 0 || !known ? Warning : Subtle;
                    quotes.Add(row);
                    marketTimes.Append(name).Append("  ·  ").Append(row.Symbol).Append("\n")
                        .Append(bar.HasValue ? Local(bar.Value) : "未收到收盤行情").Append("\n");
                }
            }
            foreach (string symbol in missing)
            {
                quotes.Add(new Quote { Source = quotes.Count > 0 ? quotes[quotes.Count - 1].Source : device,
                    Symbol = symbol, Status = reporting ? "待同步" : "待確認", StatusColor = Warning,
                    Gaps = "未檢查", GapColor = Subtle });
            }
            quotesDetail = marketTimes.ToString().TrimEnd();
            var outbox = J.Obj(data, "outbox");
            var controller = J.Obj(data, "controller");
            long recorded = J.Num(outbox, "last_seq");
            long received = J.Num(controller, "acked_seq");
            long pending = J.Num(outbox, "unacked");
            DateTimeOffset? contact = J.Time(controller, "last_contact");
            DateTimeOffset? recordedAt = J.Time(outbox, "last_at");
            bool quiet = contact.HasValue && (now - contact.Value).TotalSeconds > ControllerQuietSeconds;
            bool consistent = outbox != null && controller != null && J.Str(outbox, "unacked") != null
                && J.Str(outbox, "last_seq") != null && J.Str(controller, "acked_seq") != null
                && received >= 0 && recorded >= received && recorded - received == pending;
            deliveryWarning = !consistent || !contact.HasValue || quiet || contact.Value > now;
            if (!consistent || (contact.HasValue && contact.Value > now)) delivery = "回傳狀態待確認";
            else if (!contact.HasValue) delivery = "尚未收到主系統確認，請檢查主系統連線。";
            else if (quiet) delivery = "超過 10 分鐘未聯繫，恢復連線後會自動補傳。";
            else delivery = pending > 0 ? "已連線，正在回傳資料。" : "已同步，沒有待回傳資料。";

            var details = new StringBuilder();
            var started = J.Time(data, "started_at");
            details.Append("版本 ").Append(J.Str(data, "version") ?? "未知").Append("  ·  程序號 ").Append(J.Num(data, "pid"));
            if (started.HasValue) details.Append("  ·  已運行 ").Append(Span(now - started.Value));
            details.Append("\n已記錄 ").Append(recorded).Append(" 筆  ·  已確認 ").Append(received)
                .Append(" 筆  ·  待回傳 ").Append(pending).Append(" 筆");
            if (recordedAt.HasValue) details.Append("\n最後記錄  ").Append(Local(recordedAt.Value));
            if (contact.HasValue) details.Append("\n最後聯繫  ").Append(Local(contact.Value));
            long free = J.Num(data, "disk_free_mib");
            details.Append("\n磁碟剩餘 ").Append(free >= 1024 ? (free / 1024.0).ToString("0.0", CultureInfo.InvariantCulture) + " GB" : free + " MB");
            technical = details.ToString();
            foreach (object item in J.List(data, "warnings"))
            {
                string text = Convert.ToString(item);
                if (!String.IsNullOrWhiteSpace(text) && !alerts.Contains(text)) alerts.Add(text);
            }

            bool restingAll = quotes.Count > 0 && closed == quotes.Count;
            var reasons = new List<string>();
            if (quotes.Count == 0 && alerts.Count == 0) reasons.Add("等待 MT4 傳來第一筆行情");
            if (missing.Count > 0) reasons.Add(reporting ? "本機尚未同步全部採集品種" : "等待本機確認採集品種");
            if (waiting > 0) reasons.Add("部分行情未更新或資料不足，請查看下方品種");
            if (gaps > 0) reasons.Add("有 " + gaps + " 個品種仍有缺口");
            if (deliveryWarning) reasons.Add("請查看主系統回傳狀態");
#if WITH_RESEARCH
            if (research.ResearchWarning) reasons.Add("請查看研究任務連線");
#endif
            if (reasons.Count > 0 || alerts.Count > 0)
                SetLight(Light.Yellow, "需要留意", String.Join("。", reasons.ToArray()));
            else
                SetLight(Light.Green, restingAll ? "目前休市" : "行情正常",
                    restingAll ? "休市期間不會產生新行情，開市後會自動接收。" : "行情接收正常，主系統已連線。");
        }

        private static Color LightColor(Light light)
        {
            return light == Light.Green ? Accent : light == Light.Yellow ? Warning
                : light == Light.Red ? Danger : Subtle;
        }

        private void SetLight(Light light, string title, string detail)
        {
            headline = title;
            reason = detail;
            if (!preview && (light != currentLight || currentIcon == null)) UpdateTrayIcon(LightColor(light));
            currentLight = light;
            if (!preview) tray.Text = "外匯工作站  ·  " + title;
            LayoutPage();
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing)
            {
                ready = false;
                timer.Dispose();
                tray.Dispose();
                if (currentIcon != null) { currentIcon.Dispose(); currentIcon = null; }
            }
            base.Dispose(disposing);
            if (disposing)
            {
                foreach (Font font in fonts) font.Dispose();
                fonts.Clear();
            }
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
