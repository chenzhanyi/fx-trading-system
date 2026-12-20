using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;

namespace FxWorker
{
    internal static class Program
    {
        internal static readonly int ActivateMessage = RegisterWindowMessage("FxWorker.Activate.1");

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        private static extern int RegisterWindowMessage(string name);

        [DllImport("user32.dll")]
        private static extern bool PostMessage(IntPtr window, int message, IntPtr wParam, IntPtr lParam);

        [STAThread]
        private static int Main(string[] args)
        {
            bool smoke = Array.IndexOf(args, "--smoke-test") >= 0;
#if !WITH_RESEARCH
            // 已裝整合面板時，舊桌面捷徑和登入啟動項都交給同一個單實例入口。
            // 獨立研究站、舊版執行器、指定其他根目錄及冒煙測試維持原有行為。
            if (args.Length == 0 && OpenWorkstation()) return 0;
#endif
            string screenshot = Argument(args, "--screenshot");
            string report = Argument(args, "--report");
            string root = Argument(args, "--root") ?? AppDomain.CurrentDomain.BaseDirectory;
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            bool firstInstance;
            using (var instance = new Mutex(true, @"Local\FxWorker.Client.1", out firstInstance))
            {
                if (!smoke && !firstInstance)
                {
                    PostMessage(new IntPtr(0xffff), ActivateMessage, IntPtr.Zero, IntPtr.Zero);
                    return 0;
                }

                using (var form = new WorkerForm(Path.GetFullPath(root)))
                {
                    if (smoke)
                    {
                        form.Shown += async delegate { await form.RunSmokeTestAsync(report, screenshot); };
                    }
                    Application.Run(form);
                    return form.SmokeExitCode;
                }
            }
        }

#if !WITH_RESEARCH
        private static bool OpenWorkstation()
        {
            string root = AppDomain.CurrentDomain.BaseDirectory;
            string panel = Path.Combine(root, "FxExec.exe");
            if (!File.Exists(panel) || !File.Exists(Path.Combine(root, "config", "edge.local.yaml")))
                return false;
            try
            {
                if (FileVersionInfo.GetVersionInfo(panel).ProductName != "FX Integrated Workstation")
                    return false;
                using (var process = Process.Start(new ProcessStartInfo(panel)
                       { WorkingDirectory = root, UseShellExecute = false }))
                    return process != null;
            }
            catch (System.ComponentModel.Win32Exception) { return false; }
            catch (IOException) { return false; }
            catch (UnauthorizedAccessException) { return false; }
        }
#endif

        private static string Argument(string[] args, string name)
        {
            int index = Array.IndexOf(args, name);
            return index >= 0 && index + 1 < args.Length ? args[index + 1] : null;
        }
    }

    internal sealed class WorkerCli
    {
        private readonly string root;

        internal WorkerCli(string root)
        {
            this.root = root;
        }

        internal Dictionary<string, object> Execute(params string[] args)
        {
            var executable = Path.Combine(root, "runtime", "python.exe");
            if (!File.Exists(executable))
                throw new IOException("找不到工作站執行環境：" + executable);

            var command = new StringBuilder("-m fx.workstation --root ");
            command.Append(Quote(root));
            foreach (string arg in args)
                command.Append(' ').Append(Quote(arg));

            var start = new ProcessStartInfo(executable, command.ToString())
            {
                WorkingDirectory = root,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8
            };
            start.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            using (var process = Process.Start(start))
            {
                var output = process.StandardOutput.ReadToEndAsync();
                var error = process.StandardError.ReadToEndAsync();
                if (args[0] == "status")
                {
                    if (!process.WaitForExit(15000))
                    {
                        try { process.Kill(); }
                        catch (InvalidOperationException) { }
                        throw new TimeoutException("工作站狀態等待逾時。");
                    }
                }
                else
                {
                    // Let filesystem and configuration writes finish even when the form closes.
                    process.WaitForExit();
                }

                string body = output.GetAwaiter().GetResult().Trim();
                string detail = error.GetAwaiter().GetResult().Trim();
                Dictionary<string, object> response = null;
                try
                {
                    var serializer = new JavaScriptSerializer();
                    response = serializer.Deserialize<Dictionary<string, object>>(body);
                }
                catch (ArgumentException) { }
                catch (InvalidOperationException) { }

                if (response != null && Value(response, "ok") is bool && (bool)Value(response, "ok") && process.ExitCode == 0)
                    return response;

                string message = StringValue(response, "error");
                if (String.IsNullOrEmpty(message))
                    message = String.IsNullOrEmpty(detail) ? "執行環境回傳無法辨識的狀態。" : detail;
                throw new IOException(message);
            }
        }

        // Quote for Windows CRT argv parsing, including backslashes immediately before quotes.
        internal static string Quote(string value)
        {
            var encoded = new StringBuilder("\"");
            int slashes = 0;
            foreach (char character in value)
            {
                if (character == '\\')
                {
                    slashes++;
                    continue;
                }

                if (character == '"')
                    encoded.Append('\\', slashes * 2 + 1);
                else
                    encoded.Append('\\', slashes);
                encoded.Append(character);
                slashes = 0;
            }
            return encoded.Append('\\', slashes * 2).Append('"').ToString();
        }

        internal static object Value(Dictionary<string, object> data, string key)
        {
            object value;
            return data != null && data.TryGetValue(key, out value) ? value : null;
        }

        internal static string StringValue(Dictionary<string, object> data, string key)
        {
            return Convert.ToString(Value(data, key), CultureInfo.InvariantCulture);
        }

        internal static long Number(Dictionary<string, object> data, string key)
        {
            long number;
            return Int64.TryParse(StringValue(data, key), NumberStyles.Integer, CultureInfo.InvariantCulture, out number) ? number : 0;
        }

        internal static bool Flag(Dictionary<string, object> data, string key)
        {
            object value = Value(data, key);
            return value is bool && (bool)value;
        }
    }

    internal sealed class WorkerForm : Form
    {
        private static readonly Color Ink = Color.FromArgb(25, 43, 56);
        private static readonly Color Subtle = Color.FromArgb(73, 91, 102);
        private static readonly Color Surface = Color.FromArgb(239, 244, 246);
        private static readonly Color Accent = Color.FromArgb(22, 104, 92);
        private static readonly Color Warning = Color.FromArgb(144, 64, 28);
        private static readonly Color Neutral = Color.FromArgb(235, 242, 243);
        private static readonly Color NeutralBorder = Color.FromArgb(214, 224, 228);
        private static readonly Color DisabledFill = Color.FromArgb(226, 231, 233);
        private const int WmDpiChanged = 0x02E0;
        // Consecutive refresh failures tolerated before the last good status is replaced by an error.
        private const int FailuresBeforeError = 3;
        private const int SnapshotFreshSeconds = 30;
        private readonly WorkerCli cli;
        private readonly System.Windows.Forms.Timer timer;
        private readonly bool embedded;
        private TableLayoutPanel shell;
        private Control[] shellRows;
        private readonly Label identity;
        private readonly Label connection;
        private readonly Label acceptingLabel;
        private readonly Label cache;
        private readonly Label feedback;
        private readonly Label settingsHint;
        private readonly Label taskEmpty;
        private readonly TextBox dataDir;
        private readonly NumericUpDown cpu;
        private readonly NumericUpDown memory;
        private readonly CheckBox limits;
        private readonly Button pause;
        private readonly Button browse;
        private readonly Button save;
        private readonly Button refresh;
        private readonly ListView tasks;
        private readonly List<Metric> metrics = new List<Metric>();
        private readonly List<Font> metricFonts = new List<Font>();
        private readonly string family;
        private readonly float systemDpi;
        private ResearchColumn researchPage;
        private ResearchColumn researchSettings;
        private Label researchState;
        private Label researchNote;
        private Label researchTaskDetails;
        private Label researchDiagnosticError;
        private Label researchSettingsFeedback;
        private float dpi;
        private bool arranging;
        private bool monitoring;
        private bool loaded;
        private bool accepting;
        private bool controllerSeen;
        private bool controllerConnected;
        private bool taskNeedsReview;
        private bool busy;
        private bool writing;
        private bool dirty;
        private bool populating;
        private int taskCount;
        private int failures;
        private DateTime lastSuccess = DateTime.MinValue;
        private string cliError;
        internal int SmokeExitCode { get; private set; }
        internal bool Writing { get { return writing; } }

        private bool SnapshotExpired
        {
            get { return loaded && (DateTime.UtcNow - lastSuccess).TotalSeconds > SnapshotFreshSeconds; }
        }

        internal bool ResearchWarning
        {
            get { return failures > 0 || SnapshotExpired || (controllerSeen && !controllerConnected); }
        }

        internal string ResearchSummary
        {
            get
            {
                if (SnapshotExpired) return "工作站狀態已過期，待確認";
                if (failures > 0) return "無法讀取工作站狀態，待確認";
                if (!loaded) return "工作站狀態待確認";
                if (!controllerSeen) return "尚未收到控制端聯繫，待確認";
                if (!controllerConnected) return "控制端聯繫已逾時，待確認";
                if (taskNeedsReview) return "有研究任務需要確認";
                return accepting ? "已開放接收研究任務" : "已暫停接收新任務";
            }
        }

        // Logical (96 DPI) sizes of one control, re-applied whenever the window's DPI changes.
        private sealed class Metric
        {
            internal Control Control;
            internal Padding Margin;
            internal Padding Padding;
            internal float FontSize;
            internal FontStyle FontStyle;
            internal int Width;
            internal int MinimumWidth;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct Rect
        {
            internal int Left;
            internal int Top;
            internal int Right;
            internal int Bottom;
        }

        [DllImport("user32.dll")]
        private static extern uint GetDpiForWindow(IntPtr window);

        internal WorkerForm(string root) : this(root, false) { }

        internal WorkerForm(string root, bool embedded)
        {
            this.embedded = embedded;
            cli = new WorkerCli(root);
            Text = embedded ? "研究任務" : "外匯研究工作站";
            Name = "FxWorker";
            // Layout dimensions are logical pixels. ApplyMetrics supplies the monitor scale once.
            AutoScaleMode = AutoScaleMode.None;
            using (Graphics screen = Graphics.FromHwnd(IntPtr.Zero))
                systemDpi = screen.DpiX > 0 ? screen.DpiX : 96F;
            dpi = systemDpi;
            family = PickFontFamily();
            if (embedded)
            {
                TopLevel = false;
                FormBorderStyle = FormBorderStyle.None;
                Dock = DockStyle.Fill;
            }
            else
                StartPosition = FormStartPosition.CenterScreen;
            AutoScroll = true;
            BackColor = Surface;
            ForeColor = Ink;
            SuspendLayout();

            identity = Spaced(Caption("正在讀取…", Ink, true));
            identity.Name = "Identity";
            connection = Spaced(Caption("正在讀取…", Subtle, true));
            connection.Name = "Connection";
            acceptingLabel = Spaced(Caption("正在讀取…", Subtle, true));
            acceptingLabel.Name = "Accepting";
            cache = Caption("正在讀取快取…", Subtle, embedded);
            cache.Name = "Cache";
            Track(cache, new Padding(0, 6, 0, 2), Padding.Empty);
            feedback = Caption("", Subtle, true);
            feedback.Name = "Feedback";
            Track(feedback, new Padding(0, 2, 0, 4), Padding.Empty);

            dataDir = new TextBox { Name = "DataDirectory", AccessibleName = "歷史資料位置", Anchor = AnchorStyles.Left | AnchorStyles.Right };
            Track(dataDir, new Padding(0, 4, 8, 4), Padding.Empty);
            cpu = NumberInput("CpuPercent", "CPU 上限 (%)", 1, 100);
            memory = NumberInput("MemoryMib", "記憶體 (MiB)", 256, 65536);
            memory.ThousandsSeparator = true;
            limits = new CheckBox { Name = "LimitsEnabled", Text = "啟用資源上限", AutoSize = true, Anchor = AnchorStyles.Left };
            Track(limits, new Padding(0, 4, 8, 4), Padding.Empty);
            settingsHint = Caption("工作站沒有執行中的任務時，即可儲存設定。", Subtle, true);
            settingsHint.Name = "ResourceLimits";
            Track(settingsHint, new Padding(0, 6, 0, 0), Padding.Empty);

            refresh = ActionButton("重新整理", false);
            refresh.Name = "Refresh";
            browse = ActionButton("選擇資料夾", false);
            browse.Name = "Browse";
            save = ActionButton("儲存設定", true);
            save.Name = "Save";
            pause = ActionButton("暫停接收研究任務", embedded);
            pause.Name = "Pause";

            if (embedded)
            {
                taskEmpty = Caption("正在讀取任務…", Subtle, true);
                taskEmpty.Name = "TaskEmpty";
                BuildResearchPage();
            }
            else
            {
                tasks = new ListView
                {
                    Name = "Tasks", AccessibleName = "執行中的研究任務", Dock = DockStyle.Fill,
                    View = View.Details, FullRowSelect = true, HideSelection = false, MultiSelect = false,
                    HeaderStyle = ColumnHeaderStyle.Nonclickable, GridLines = false, BorderStyle = BorderStyle.FixedSingle
                };
                tasks.Columns.Add("任務", 220);
                tasks.Columns.Add("類型", 120);
                tasks.Columns.Add("狀態", 100);
                tasks.Columns.Add("開始時間", 160);
                tasks.SizeChanged += delegate { SizeTaskColumns(); };
                taskEmpty = new Label
                {
                    Name = "TaskEmpty", Text = "正在讀取任務…", ForeColor = Subtle, Dock = DockStyle.Fill,
                    AutoEllipsis = true, TextAlign = ContentAlignment.MiddleCenter, BackColor = Color.White,
                    BorderStyle = BorderStyle.FixedSingle, Margin = Padding.Empty
                };
                BuildStandalonePage();
            }

            ApplyMetrics();
            ResumeLayout(true);
            if (!embedded)
                FitToScreen(true);

            dataDir.TextChanged += MarkDirty;
            cpu.ValueChanged += MarkDirty;
            memory.ValueChanged += MarkDirty;
            limits.CheckedChanged += MarkDirty;
            browse.Click += BrowseFolder;
            refresh.Click += async delegate { await RefreshAsync(true); };
            save.Click += async delegate
            {
                string path = dataDir.Text;
                if (String.IsNullOrWhiteSpace(path))
                {
                    ShowFeedback("請選擇或輸入歷史資料位置。", true, true);
                    dataDir.Focus();
                    return;
                }
                await UpdateAsync("已儲存本機設定。", true, "configure",
                    "--data-dir", path, "--cpu-percent", cpu.Value.ToString(CultureInfo.InvariantCulture),
                    "--memory-mib", memory.Value.ToString(CultureInfo.InvariantCulture),
                    "--limits-enabled", limits.Checked ? "true" : "false");
            };
            pause.Click += async delegate
            {
                bool next = !accepting;
                await UpdateAsync(next ? "已恢復接收任務。" : "已暫停接收新任務。", false,
                    "set-accepting", next ? "true" : "false");
            };

            timer = new System.Windows.Forms.Timer { Interval = 6000 };
            timer.Tick += async delegate
            {
                UpdateResearchState();
                await RefreshAsync(false);
            };
            if (!embedded)
                Shown += delegate { StartMonitoring(); };
            UpdateButtons();
        }

        private void BuildStandalonePage()
        {
            shell = Table(1, 6);
            shell.AutoSize = false;
            shell.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            Track(shell, Padding.Empty, new Padding(18, 14, 18, 12));
            shell.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            shell.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            shell.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            shell.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            shell.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            shell.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            Controls.Add(shell);

            var heading = Table(2, 2);
            heading.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            heading.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            heading.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            heading.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            Track(heading, new Padding(0, 0, 0, 10), Padding.Empty);
            var title = Caption("外匯研究工作站", Ink, false);
            TrackFont(title, 20F, FontStyle.Bold);
            heading.Controls.Add(title, 0, 0);
            var subtitle = Caption("管理本機運算資源與控制端派來的任務", Subtle, true);
            heading.Controls.Add(subtitle, 0, 1);
            refresh.Anchor = AnchorStyles.Right;
            heading.Controls.Add(refresh, 1, 0);
            heading.SetRowSpan(refresh, 2);
            shell.Controls.Add(heading, 0, 0);

            var overview = Card(3, 2);
            overview.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 34));
            overview.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 38));
            overview.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 28));
            overview.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            overview.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            overview.Controls.Add(Spaced(Caption("工作站", Subtle, true)), 0, 0);
            overview.Controls.Add(Spaced(Caption("控制端連線", Subtle, true)), 1, 0);
            overview.Controls.Add(Spaced(Caption("接收任務", Subtle, true)), 2, 0);
            overview.Controls.Add(identity, 0, 1);
            overview.Controls.Add(connection, 1, 1);
            overview.Controls.Add(acceptingLabel, 2, 1);
            shell.Controls.Add(overview, 0, 1);

            var settings = Card(4, 5);
            settings.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            settings.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            settings.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            settings.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            for (int row = 0; row < 5; row++)
                settings.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            var settingsTitle = SectionTitle("本機設定");
            settings.Controls.Add(settingsTitle, 0, 0);
            settings.SetColumnSpan(settingsTitle, 4);

            var pathLabel = FieldLabel("歷史資料位置");
            settings.Controls.Add(pathLabel, 0, 1);
            settings.Controls.Add(dataDir, 1, 1);
            settings.SetColumnSpan(dataDir, 2);
            settings.Controls.Add(browse, 3, 1);

            var cpuLabel = FieldLabel("CPU 上限 (%)");
            settings.Controls.Add(cpuLabel, 0, 2);
            settings.Controls.Add(cpu, 1, 2);
            var memoryLabel = FieldLabel("記憶體 (MiB)");
            settings.Controls.Add(memoryLabel, 0, 3);
            settings.Controls.Add(memory, 1, 3);

            settings.Controls.Add(limits, 2, 2);
            settings.SetColumnSpan(limits, 2);

            settings.Controls.Add(save, 3, 3);
            settings.Controls.Add(settingsHint, 0, 4);
            settings.SetColumnSpan(settingsHint, 4);
            shell.Controls.Add(settings, 0, 2);

            var queue = Card(2, 2);
            queue.AutoSize = false;
            queue.Dock = DockStyle.Fill;
            queue.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            queue.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            queue.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            queue.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            var queueHeader = new FlowLayoutPanel
            {
                AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink, WrapContents = true,
                FlowDirection = FlowDirection.LeftToRight, Anchor = AnchorStyles.Left | AnchorStyles.Right
            };
            Track(queueHeader, new Padding(0, 0, 8, 6), Padding.Empty);
            var queueHeading = SectionTitle("研究任務");
            queueHeading.Anchor = AnchorStyles.Left;
            Track(queueHeading, new Padding(0, 2, 16, 2), Padding.Empty, 12F, FontStyle.Bold);
            queueHeader.Controls.Add(queueHeading);
            queueHeader.Controls.Add(cache);
            queue.Controls.Add(queueHeader, 0, 0);

            pause.Anchor = AnchorStyles.Right | AnchorStyles.Top;
            queue.Controls.Add(pause, 1, 0);
            var taskPanel = new Panel { Dock = DockStyle.Fill, Margin = Padding.Empty };
            taskPanel.Controls.Add(tasks);
            taskPanel.Controls.Add(taskEmpty);
            queue.Controls.Add(taskPanel, 0, 1);
            queue.SetColumnSpan(taskPanel, 2);
            shell.Controls.Add(queue, 0, 3);

            shell.Controls.Add(feedback, 0, 4);
            var footer = Caption("暫停接收或關閉視窗後，執行中的策略研究與影子交易仍會繼續。", Subtle, true);
            shell.Controls.Add(footer, 0, 5);
            shellRows = new Control[] { heading, overview, settings, feedback, footer };

            shell.SizeChanged += delegate { ConstrainStandaloneWidth(); };
        }

        // The embedded page always takes its width from the tab. Measure wrapped rows at that
        // width, including when the tab is hidden and WinForms reports inherited Visible=false.
        private sealed class ResearchColumn : Panel
        {
            internal bool Collapsed;

            internal ResearchColumn(params Control[] rows)
            {
                Margin = Padding.Empty;
                foreach (Control row in rows)
                {
                    row.Dock = DockStyle.None;
                    row.Anchor = AnchorStyles.Top | AnchorStyles.Left;
                    var label = row as Label;
                    if (label != null)
                    {
                        label.AutoSize = false;
                        label.UseCompatibleTextRendering = true;
                        label.UseMnemonic = false;
                    }
                    Controls.Add(row);
                }
            }

            internal int Arrange(int width)
            {
                int top = Padding.Top;
                foreach (Control row in Controls)
                {
                    var column = row as ResearchColumn;
                    bool show = column != null ? !column.Collapsed : !(row is Label) || row.Text.Length != 0;
                    row.Visible = show;
                    if (!show) continue;
                    int room = Math.Max(1, width - Padding.Horizontal - row.Margin.Horizontal);
                    Size size = column == null
                        ? row.GetPreferredSize(new Size(room, 0))
                        : new Size(room, column.Arrange(room));
                    int rowWidth = row is Button || row is CheckBox ? Math.Min(room, size.Width) : room;
                    top += row.Margin.Top;
                    row.SetBounds(Padding.Left + row.Margin.Left, top, rowWidth, Math.Max(1, size.Height));
                    top += row.Height + row.Margin.Bottom;
                }
                return top + Padding.Bottom;
            }
        }

        private ResearchColumn ResearchCard(params Control[] rows)
        {
            var card = new ResearchColumn(rows) { BackColor = Color.White };
            Track(card, new Padding(0, 0, 0, 8), new Padding(14, 10, 14, 10));
            return card;
        }

        private Button ResearchToggle(string name, string text, ResearchColumn section)
        {
            var toggle = ActionButton("展開" + text, false);
            toggle.Name = name;
            toggle.BackColor = Color.White;
            toggle.FlatAppearance.BorderSize = 0;
            toggle.TextAlign = ContentAlignment.MiddleLeft;
            Track(toggle, Padding.Empty, new Padding(0, 3, 9, 3), 11F, FontStyle.Bold);
            section.Collapsed = true;
            toggle.Click += delegate
            {
                section.Collapsed = !section.Collapsed;
                toggle.Text = (section.Collapsed ? "展開" : "收合") + text;
                ArrangeResearch();
            };
            return toggle;
        }

        private void BuildResearchPage()
        {
            var title = Caption("研究任務", Ink, true);
            Track(title, new Padding(0, 0, 0, 8), Padding.Empty, 19F, FontStyle.Bold);
            researchState = Caption("", Subtle, true);
            researchState.Name = "ResearchState";
            Track(researchState, Padding.Empty, Padding.Empty, 13F, FontStyle.Bold);
            researchNote = Caption("", Subtle, true);
            Track(researchNote, new Padding(0, 4, 0, 6), Padding.Empty);
            var actions = new FlowLayoutPanel { WrapContents = true, Margin = Padding.Empty };
            Track(pause, new Padding(0, 2, 8, 2), new Padding(12, 4, 12, 4));
            Track(refresh, new Padding(0, 2, 0, 2), new Padding(12, 4, 12, 4));
            actions.Controls.Add(pause);
            actions.Controls.Add(refresh);
            var status = ResearchCard(researchState, researchNote, actions, feedback);
            var queue = ResearchCard(SectionTitle("目前任務"), taskEmpty);

            var path = Table(2, 1);
            path.AutoSize = false;
            path.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            path.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            path.Controls.Add(dataDir, 0, 0);
            path.Controls.Add(browse, 1, 0);
            var numbers = Table(2, 2);
            numbers.AutoSize = false;
            numbers.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            numbers.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            numbers.Controls.Add(FieldLabel(cpu.AccessibleName), 0, 0);
            numbers.Controls.Add(cpu, 1, 0);
            numbers.Controls.Add(FieldLabel(memory.AccessibleName), 0, 1);
            numbers.Controls.Add(memory, 1, 1);
            researchSettingsFeedback = Caption("", Subtle, true);
            researchSettingsFeedback.Name = "SettingsFeedback";
            researchSettings = new ResearchColumn(FieldLabel(dataDir.AccessibleName), path, limits, numbers,
                settingsHint, save, researchSettingsFeedback);
            var settingsToggle = ResearchToggle("SettingsToggle", "本機設定", researchSettings);
            var settings = ResearchCard(settingsToggle, researchSettings);

            researchTaskDetails = Caption("", Subtle, true);
            researchTaskDetails.Name = "TaskDetails";
            researchDiagnosticError = Caption("", Warning, true);
            researchDiagnosticError.Name = "DiagnosticError";
            var researchDetails = new ResearchColumn(identity, connection, acceptingLabel, cache, researchTaskDetails, researchDiagnosticError);
            var detailsToggle = ResearchToggle("DetailsToggle", "進階診斷", researchDetails);
            var details = ResearchCard(detailsToggle, researchDetails);

            researchPage = new ResearchColumn(title, status, queue, settings, details);
            Track(researchPage, Padding.Empty, new Padding(16, 12, 16, 6));
            Controls.Add(researchPage);
            ClientSizeChanged += delegate { ArrangeResearch(); };
            VisibleChanged += delegate { ArrangeResearch(); };
        }

        private void ArrangeResearch()
        {
            if (researchPage == null || arranging || IsDisposed || Disposing) return;
            arranging = true;
            try
            {
                // Leave room for the vertical scrollbar before it appears. A growing paragraph
                // or disclosure must never create a horizontal scrollbar.
                int gutter = VerticalScroll.Visible ? 0 : Math.Max(Px(18), SystemInformation.VerticalScrollBarWidth);
                int width = Math.Max(1, ClientSize.Width - gutter);
                int height = Math.Max(1, researchPage.Arrange(width));
                researchPage.Size = new Size(width, height);
                AutoScrollMinSize = new Size(0, height);
            }
            finally { arranging = false; }
        }

        internal void StartEmbedded()
        {
            if (embedded) StartMonitoring();
        }

        private async void StartMonitoring()
        {
            if (monitoring || IsDisposed || Disposing) return;
            monitoring = true;
            timer.Start();
            await RefreshAsync(false);
        }

        internal void SetEmbeddedDpi(int value)
        {
            if (!embedded || value <= 0 || Math.Abs(value - dpi) < 0.5F || IsDisposed || Disposing) return;
            dpi = value;
            ApplyMetrics();
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing && timer != null)
            {
                timer.Stop();
                timer.Dispose();
            }
            base.Dispose(disposing);
            if (disposing && metricFonts != null)
            {
                foreach (Font owned in metricFonts) owned.Dispose();
                metricFonts.Clear();
            }
        }

        protected override void OnHandleCreated(EventArgs e)
        {
            base.OnHandleCreated(e);
            if (embedded || shellRows == null) return;
            // The window may open on a monitor whose DPI differs from the system DPI.
            float windowDpi = WindowDpi();
            if (Math.Abs(windowDpi - dpi) > 0.5F)
            {
                dpi = windowDpi;
                ApplyMetrics();
                FitToScreen(true);
            }
        }

        protected override void WndProc(ref Message message)
        {
            if (!embedded && message.Msg == Program.ActivateMessage && Program.ActivateMessage != 0)
            {
                if (WindowState == FormWindowState.Minimized)
                    WindowState = FormWindowState.Normal;
                Activate();
                return;
            }
            if (message.Msg == WmDpiChanged)
            {
                int next = (int)((long)message.WParam & 0xFFFF);
                if (embedded)
                {
                    SetEmbeddedDpi(next);
                    message.Result = IntPtr.Zero;
                    return;
                }
                if (next > 0 && Math.Abs(next - dpi) > 0.5F)
                {
                    dpi = next;
                    ApplyMetrics();
                }
                var suggested = (Rect)Marshal.PtrToStructure(message.LParam, typeof(Rect));
                FitToScreen(false);
                Bounds = Rectangle.FromLTRB(suggested.Left, suggested.Top, suggested.Right, suggested.Bottom);
                message.Result = IntPtr.Zero;
                return;
            }
            base.WndProc(ref message);
        }

        private float WindowDpi()
        {
            try
            {
                uint value = GetDpiForWindow(Handle);
                if (value > 0)
                    return value;
            }
            catch (EntryPointNotFoundException) { }
            return systemDpi;
        }

        private int Px(int value)
        {
            return (int)Math.Round(value * dpi / 96F);
        }

        private Padding Px(Padding value)
        {
            return new Padding(Px(value.Left), Px(value.Top), Px(value.Right), Px(value.Bottom));
        }

        private void ApplyMetrics()
        {
            SuspendLayout();
            Font = MetricFont(10F, FontStyle.Regular);
            foreach (Metric metric in metrics)
            {
                metric.Control.Margin = Px(metric.Margin);
                metric.Control.Padding = Px(metric.Padding);
                if (metric.FontSize > 0)
                    metric.Control.Font = MetricFont(metric.FontSize, metric.FontStyle);
                if (metric.Width > 0)
                    metric.Control.Width = Px(metric.Width);
                if (metric.MinimumWidth > 0)
                    metric.Control.MinimumSize = new Size(Px(metric.MinimumWidth), 0);
            }
            ResumeLayout(true);
            if (embedded)
                ArrangeResearch();
            else
            {
                ConstrainStandaloneWidth();
                SizeTaskColumns();
            }
        }

        private Font MetricFont(float size, FontStyle style)
        {
            // Point sizes already follow the system DPI; only a different monitor needs a factor.
            float points = size * dpi / systemDpi;
            foreach (Font cached in metricFonts)
                if (cached.Style == style && Math.Abs(cached.SizeInPoints - points) < 0.01F)
                    return cached;
            var font = new Font(family, points, style);
            metricFonts.Add(font);
            return font;
        }

        private void ConstrainStandaloneWidth()
        {
            if (shell == null || shellRows == null || arranging) return;
            arranging = true;
            try
            {
                int width = Math.Max(Px(660), shell.ClientSize.Width) - shell.Padding.Horizontal;
                foreach (Control row in shell.Controls)
                    row.MaximumSize = new Size(Math.Max(1, width - row.Margin.Horizontal), 0);
                // Long hostnames and version stamps otherwise set the preferred width of all three
                // percentage tracks while the outer table is measuring its auto-height row.
                var overview = (TableLayoutPanel)identity.Parent;
                int inside = width - overview.Margin.Horizontal - overview.Padding.Horizontal;
                foreach (Control value in overview.Controls)
                {
                    float percent = overview.ColumnStyles[overview.GetColumn(value)].Width;
                    value.MaximumSize = new Size(Math.Max(1, (int)(inside * percent / 100) - value.Margin.Horizontal), 0);
                }
                var settings = settingsHint.Parent;
                settingsHint.MaximumSize = new Size(Math.Max(1, width - settings.Margin.Horizontal - settings.Padding.Horizontal), 0);
            }
            finally { arranging = false; }
        }

        // Minimum size from the real content height; never larger than the screen (scroll instead).
        private void FitToScreen(bool initial)
        {
            Rectangle area = Screen.FromControl(this).WorkingArea;
            int width = Px(660);
            int inner = width - shell.Padding.Horizontal;
            int height = shell.Padding.Vertical + Px(150);
            foreach (Control row in shellRows)
                height += row.GetPreferredSize(new Size(inner, 0)).Height + row.Margin.Vertical;
            shell.MinimumSize = new Size(width, height);
            Size frame = SizeFromClientSize(new Size(width, height));
            MinimumSize = new Size(Math.Min(frame.Width, area.Width), Math.Min(frame.Height, area.Height));
            if (initial)
            {
                Size wanted = SizeFromClientSize(new Size(Px(860), Math.Max(height, Px(680))));
                Size = new Size(Math.Min(wanted.Width, area.Width), Math.Min(wanted.Height, area.Height));
            }
        }

        private void SizeTaskColumns()
        {
            if (tasks == null || tasks.Columns.Count < 4)
                return;
            int space = Math.Max(Px(320), tasks.ClientSize.Width - SystemInformation.VerticalScrollBarWidth - 2);
            tasks.Columns[0].Width = space * 36 / 100;
            tasks.Columns[1].Width = space * 18 / 100;
            tasks.Columns[2].Width = space * 17 / 100;
            tasks.Columns[3].Width = space - tasks.Columns[0].Width - tasks.Columns[1].Width - tasks.Columns[2].Width;
        }

        private static string PickFontFamily()
        {
            foreach (string name in new[] { "Microsoft JhengHei UI", "Microsoft YaHei UI", "Microsoft JhengHei", "Microsoft YaHei" })
            {
                using (var probe = new Font(name, 10F))
                {
                    if (String.Equals(probe.Name, name, StringComparison.OrdinalIgnoreCase))
                        return name;
                }
            }
            return SystemFonts.MessageBoxFont.Name;
        }

        private async Task RefreshAsync(bool manual)
        {
            if (busy)
                return;

            busy = true;
            UpdateButtons();
            try
            {
                var status = await Task.Run(() => cli.Execute("status"));
                if (IsDisposed)
                    return;

                ApplyStatus(status, false);
                lastSuccess = DateTime.UtcNow;
                if (manual)
                    ShowFeedback("已更新工作站狀態。", false);
                else if (cliError != null || failures > 0)
                    ShowFeedback("", false);
                failures = 0;
                cliError = null;
                if (embedded) researchDiagnosticError.Text = "";
            }
            catch (Exception error)
            {
                if (!IsDisposed)
                    RefreshFailed(error.Message);
            }
            finally
            {
                busy = false;
                if (!IsDisposed)
                    UpdateButtons();
            }
        }

        // A single slow or busy read keeps the last good status on screen; only repeated failures
        // (or no status at all yet) are reported as an error.
        private void RefreshFailed(string message)
        {
            failures++;
            string age = loaded ? "上次更新 " + Ago(DateTime.UtcNow - lastSuccess) + "前" : null;
            if (embedded)
            {
                researchDiagnosticError.Text = message;
                if (!loaded || failures >= FailuresBeforeError)
                    cliError = message;
                ShowFeedback("可重新整理，或展開進階診斷查看原因。", true);
                return;
            }
            if (loaded && failures < FailuresBeforeError)
            {
                ShowFeedback("狀態暫時無法更新，畫面為" + age + "的資料，稍後自動重試。", false);
                return;
            }
            cliError = message;
            connection.Text = "無法讀取本機狀態";
            connection.ForeColor = Warning;
            ShowFeedback("狀態讀取失敗：" + message + (age == null ? "" : "（" + age + "）"), true);
        }

        private static string Ago(TimeSpan span)
        {
            if (span.TotalSeconds < 60)
                return Math.Max(0, (int)span.TotalSeconds) + " 秒";
            if (span.TotalMinutes < 60)
                return (int)span.TotalMinutes + " 分鐘";
            if (span.TotalHours < 48)
                return (int)span.TotalHours + " 小時";
            return (int)span.TotalDays + " 天";
        }

        private async Task UpdateAsync(string success, bool replaceEdits, params string[] args)
        {
            if (busy)
                return;

            busy = true;
            writing = true;
            ShowFeedback(replaceEdits ? "正在儲存設定。若變更歷史資料位置，搬移檔案可能需要一些時間。" : "正在更新任務接收狀態…", false, replaceEdits);
            UpdateButtons();
            try
            {
                var status = await Task.Run(() => cli.Execute(args));
                if (!IsDisposed)
                {
                    ApplyStatus(status, replaceEdits);
                    lastSuccess = DateTime.UtcNow;
                    failures = 0;
                    cliError = null;
                    if (embedded) researchDiagnosticError.Text = "";
                    ShowFeedback(success, false, replaceEdits);
                }
            }
            catch (Exception error)
            {
                if (!IsDisposed)
                    ShowFeedback("操作失敗：" + error.Message, true, replaceEdits);
            }
            finally
            {
                busy = false;
                writing = false;
                if (!IsDisposed)
                    UpdateButtons();
            }
        }

        private void ApplyStatus(Dictionary<string, object> status, bool replaceEdits)
        {
            object active = WorkerCli.Value(status, "active_tasks");
            if (embedded && (!(WorkerCli.Value(status, "accepting") is bool) ||
                !(WorkerCli.Value(status, "connected") is bool) || !(active is IList)))
                throw new InvalidDataException("工作站回傳的狀態不完整。");
            if (!dirty || replaceEdits)
            {
                populating = true;
                try
                {
                    dataDir.Text = WorkerCli.StringValue(status, "data_dir");
                    if (replaceEdits || !cpu.ContainsFocus)
                        SetNumber(cpu, WorkerCli.Number(status, "cpu_percent"));
                    if (replaceEdits || !memory.ContainsFocus)
                        SetNumber(memory, WorkerCli.Number(status, "memory_mib"));
                    limits.Checked = WorkerCli.Flag(status, "resource_limits_enabled");
                    dirty = false;
                }
                finally
                {
                    populating = false;
                }
            }

            string hostname = WorkerCli.StringValue(status, "hostname");
            string version = WorkerCli.StringValue(status, "version");
            identity.Text = (embedded ? "工作站　" : "") + hostname + (String.IsNullOrEmpty(version) ? "" : "  ·  v" + version);

            string lastSeen = WorkerCli.StringValue(status, "controller_last_seen");
            controllerSeen = !String.IsNullOrEmpty(lastSeen);
            controllerConnected = WorkerCli.Flag(status, "connected");
            if (!controllerSeen)
                connection.Text = "尚未收到控制端聯繫";
            else
                connection.Text = (embedded ? "控制端　" : "") + (controllerConnected ? "近期有聯繫" : "聯繫已逾時")
                    + "  ·  " + FormatTime(lastSeen, "MM/dd HH:mm");
            connection.ForeColor = controllerConnected ? Accent : Subtle;
            accepting = WorkerCli.Flag(status, "accepting");
            acceptingLabel.Text = (embedded ? "本機設定　" : "") + (accepting ? "開放接收" : "已暫停接收");
            acceptingLabel.ForeColor = accepting ? Accent : Warning;
            pause.Text = accepting ? "暫停接收研究任務" : "恢復接收研究任務";

            if (WorkerCli.Value(status, "cache_files") == null)
            {
                cache.Text = "快取統計中…";
            }
            else
            {
                long bytes = WorkerCli.Number(status, "cache_bytes");
                long files = WorkerCli.Number(status, "cache_files");
                long age = WorkerCli.Number(status, "cache_usage_age_seconds");
                cache.Text = String.Format("快取 {0:N0} 個檔案  ·  {1}", files, FormatSize(bytes))
                    + (age >= 900 ? "  ·  " + Ago(TimeSpan.FromSeconds(age)) + "前統計" : "");
            }
            UpdateTasks(active as IEnumerable);
            loaded = true;
        }

        private void UpdateTasks(IEnumerable activeTasks)
        {
            var entries = new List<ListViewItem>();
            taskNeedsReview = false;
            if (activeTasks != null)
            {
                foreach (object item in activeTasks)
                {
                    var info = item as Dictionary<string, object>;
                    if (info == null) continue;
                    string id = WorkerCli.StringValue(info, "id");
                    string state = WorkerCli.StringValue(info, "state");
                    var entry = new ListViewItem(String.IsNullOrEmpty(id) ? "—" : id);
                    entry.SubItems.Add(TaskKind(WorkerCli.StringValue(info, "kind")));
                    entry.SubItems.Add(TaskState(state));
                    entry.SubItems.Add(FormatTime(WorkerCli.StringValue(info, "started_at"), "MM/dd HH:mm:ss"));
                    if (state == "lost" || state == "unverified")
                    {
                        entry.ForeColor = Warning;
                        taskNeedsReview = true;
                    }
                    entries.Add(entry);
                }
            }

            taskCount = entries.Count;
            taskEmpty.Text = "目前沒有執行中的研究任務";
            if (embedded)
            {
                var summary = new List<string>();
                var details = new List<string>();
                foreach (ListViewItem entry in entries)
                {
                    string description = entry.SubItems[1].Text + "　·　" + entry.SubItems[2].Text;
                    summary.Add(description);
                    details.Add(description + "　" + entry.Text + Environment.NewLine + "開始時間　" + entry.SubItems[3].Text);
                }
                if (taskCount > 0) taskEmpty.Text = String.Join(Environment.NewLine, summary);
                taskEmpty.ForeColor = taskNeedsReview ? Warning : Ink;
                researchTaskDetails.Text = String.Join(Environment.NewLine + Environment.NewLine, details);
                return;
            }

            string selected = tasks.SelectedItems.Count > 0 ? tasks.SelectedItems[0].Text : null;
            tasks.BeginUpdate();
            try
            {
                tasks.Items.Clear();
                foreach (ListViewItem entry in entries)
                {
                    tasks.Items.Add(entry);
                    entry.Selected = entry.Text == selected;
                }
            }
            finally { tasks.EndUpdate(); }
            taskEmpty.Visible = taskCount == 0;
            tasks.Visible = taskCount > 0;
        }

        private void UpdateResearchState()
        {
            if (!embedded) return;
            researchState.Text = "●　" + ResearchSummary;
            if (ResearchWarning || taskNeedsReview) researchState.ForeColor = Warning;
            else if (!loaded || !controllerSeen || !accepting) researchState.ForeColor = Subtle;
            else researchState.ForeColor = Accent;

            if (failures > 0 || SnapshotExpired)
            {
                researchNote.Text = loaded ? "上次更新在 " + Ago(DateTime.UtcNow - lastSuccess) + "前。" : "";
                taskEmpty.Text = "任務狀態待確認。";
                taskEmpty.ForeColor = Subtle;
            }
            else if (!loaded)
                researchNote.Text = "正在讀取本機狀態…";
            else if (!controllerConnected || !controllerSeen || taskNeedsReview)
                researchNote.Text = accepting ? "本機已設為接收新任務。" : "本機已暫停接收新任務。";
            else
                researchNote.Text = "暫停接收後，已指派的任務會繼續。";
            ArrangeResearch();
        }

        private void UpdateButtons()
        {
            bool editable = loaded && !writing;
            dataDir.Enabled = editable;
            limits.Enabled = editable;
            cpu.Enabled = editable && limits.Checked;
            memory.Enabled = editable && limits.Checked;
            browse.Enabled = editable;
            if (loaded)
            {
                settingsHint.Text = limits.Checked
                    ? "啟用後，研究任務須有 8 GiB 可用實體記憶體及 4 GiB 可用認可記憶體（Commit）才會啟動。"
                    : "資源上限已關閉。工作站閒置時可儲存設定，變更會套用至後續任務。";
                if (embedded && taskCount > 0)
                    settingsHint.Text = "工作站有已指派的任務，結束後即可儲存設定。";
                settingsHint.ForeColor = limits.Checked ? Warning : Subtle;
            }
            pause.Enabled = editable && !busy && cliError == null;
            refresh.Enabled = !busy;
            save.Enabled = editable && !busy && cliError == null && dirty && taskCount == 0;
            // Windows draws disabled flat-button text in grey; keep it readable on a light fill.
            save.BackColor = save.Enabled ? Accent : DisabledFill;
            save.ForeColor = save.Enabled ? Color.White : Subtle;
            save.FlatAppearance.BorderColor = save.Enabled ? Accent : NeutralBorder;
            if (embedded)
            {
                pause.BackColor = pause.Enabled ? Accent : DisabledFill;
                pause.ForeColor = pause.Enabled ? Color.White : Subtle;
                pause.FlatAppearance.BorderColor = pause.Enabled ? Accent : NeutralBorder;
                UpdateResearchState();
            }
        }

        private void MarkDirty(object sender, EventArgs e)
        {
            if (!populating)
            {
                dirty = true;
                UpdateButtons();
            }
        }

        private void BrowseFolder(object sender, EventArgs e)
        {
            using (var dialog = new FolderBrowserDialog { Description = "選擇此工作站的歷史資料資料夾" })
            {
                if (Directory.Exists(dataDir.Text))
                    dialog.SelectedPath = dataDir.Text;
                if (dialog.ShowDialog(this) == DialogResult.OK)
                    dataDir.Text = dialog.SelectedPath;
            }
        }

        private void ShowFeedback(string message, bool error, bool forSettings = false)
        {
            Label target = embedded && forSettings && !researchSettings.Collapsed ? researchSettingsFeedback : feedback;
            target.Text = message;
            target.ForeColor = error ? Warning : Subtle;
            if (embedded) ArrangeResearch();
        }

        private static string FormatTime(string raw, string format)
        {
            DateTimeOffset value;
            if (DateTimeOffset.TryParse(raw, CultureInfo.InvariantCulture, DateTimeStyles.AssumeUniversal, out value))
                return value.ToLocalTime().ToString(format);
            return String.IsNullOrWhiteSpace(raw) ? "—" : raw;
        }

        private static string FormatSize(long size)
        {
            string[] units = { "B", "KiB", "MiB", "GiB", "TiB" };
            double amount = size;
            int unit = 0;
            while (amount >= 1024 && unit < units.Length - 1)
            {
                amount /= 1024;
                unit++;
            }
            return amount.ToString(unit == 0 ? "N0" : "N1") + " " + units[unit];
        }

        private static string TaskKind(string kind)
        {
            switch (kind)
            {
                case "screen": return "策略篩選";
                case "optimize": return "參數優化";
                case "prewarm":
                case "market_cache": return "行情快取";
                default: return String.IsNullOrEmpty(kind) ? "—" : kind;
            }
        }

        private static string TaskState(string state)
        {
            switch (state)
            {
                case "running": return "執行中";
                case "starting": return "啟動中";
                case "queued": return "等待中";
                case "assigned": return "已指派";
                case "lost": return "已失聯";
                case "unverified": return "無法確認";
                default: return String.IsNullOrEmpty(state) ? "—" : state;
            }
        }

        private Metric Track(Control control, Padding margin, Padding padding)
        {
            Metric metric = null;
            foreach (Metric existing in metrics)
            {
                if (existing.Control == control)
                    metric = existing;
            }
            if (metric == null)
            {
                metric = new Metric { Control = control };
                metrics.Add(metric);
            }
            metric.Margin = margin;
            metric.Padding = padding;
            return metric;
        }

        private void Track(Control control, Padding margin, Padding padding, float fontSize, FontStyle style)
        {
            Metric metric = Track(control, margin, padding);
            metric.FontSize = fontSize;
            metric.FontStyle = style;
        }

        private void TrackFont(Control control, float fontSize, FontStyle style)
        {
            foreach (Metric metric in metrics)
            {
                if (metric.Control == control)
                {
                    metric.FontSize = fontSize;
                    metric.FontStyle = style;
                    return;
                }
            }
            Track(control, Padding.Empty, Padding.Empty, fontSize, style);
        }

        private static TableLayoutPanel Table(int columns, int rows)
        {
            return new TableLayoutPanel
            {
                ColumnCount = columns, RowCount = rows, GrowStyle = TableLayoutPanelGrowStyle.FixedSize,
                Dock = DockStyle.Fill, AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink,
                Margin = Padding.Empty, Padding = Padding.Empty
            };
        }

        private TableLayoutPanel Card(int columns, int rows)
        {
            var panel = Table(columns, rows);
            panel.BackColor = Color.White;
            Track(panel, new Padding(0, 0, 0, 9), new Padding(15, 9, 15, 10));
            return panel;
        }

        // AutoSize labels: wrap=true fills the cell width and wraps; otherwise sized to the text.
        private Label Caption(string text, Color color, bool wrap)
        {
            var label = new Label
            {
                Text = text, ForeColor = color, AutoSize = true, TextAlign = ContentAlignment.MiddleLeft,
                Anchor = wrap ? AnchorStyles.Left | AnchorStyles.Right : AnchorStyles.Left
            };
            Track(label, Padding.Empty, Padding.Empty);
            return label;
        }

        private Label Spaced(Label label)
        {
            Track(label, new Padding(0, 2, 10, 2), Padding.Empty);
            return label;
        }

        private Label FieldLabel(string text)
        {
            var label = Caption(text, Ink, false);
            Track(label, new Padding(0, 4, 14, 4), Padding.Empty);
            return label;
        }

        private Label SectionTitle(string text)
        {
            var label = Caption(text, Ink, false);
            Track(label, new Padding(0, 0, 0, 6), Padding.Empty, 12F, FontStyle.Bold);
            return label;
        }

        private Button ActionButton(string text, bool primary)
        {
            var button = new Button
            {
                Text = text, AutoSize = true, AutoSizeMode = AutoSizeMode.GrowAndShrink,
                Anchor = AnchorStyles.Left | AnchorStyles.Right, FlatStyle = FlatStyle.Flat,
                UseVisualStyleBackColor = false, BackColor = primary ? Accent : Neutral,
                ForeColor = primary ? Color.White : Ink
            };
            button.FlatAppearance.BorderColor = primary ? Accent : NeutralBorder;
            Metric metric = Track(button, new Padding(4, 3, 0, 3), new Padding(12, 4, 12, 4));
            metric.MinimumWidth = 96;
            return button;
        }

        private NumericUpDown NumberInput(string name, string label, int min, int max)
        {
            var input = new NumericUpDown
            {
                Name = name, AccessibleName = label, Anchor = AnchorStyles.Left,
                Minimum = min, Maximum = max
            };
            Metric metric = Track(input, new Padding(0, 4, 8, 4), Padding.Empty);
            metric.Width = 126;
            return input;
        }

        private static void SetNumber(NumericUpDown input, long value)
        {
            input.Value = Math.Min(input.Maximum, Math.Max(input.Minimum, value));
        }

        internal async Task RunSmokeTestAsync(string report, string screenshot)
        {
            var result = new Dictionary<string, object>();
            try
            {
                while (busy)
                    await Task.Delay(100);
                timer.Stop();

                if (!loaded)
                    throw new InvalidOperationException(cliError ?? "工作站未回傳狀態。");

                Version osVersion = Environment.OSVersion.Version;
                result["hostname"] = identity.Text;
                result["connection"] = connection.Text;
                result["accepting"] = accepting;
                result["resource_limits_enabled"] = limits.Checked;
                result["data_dir"] = dataDir.Text;
                result["cpu_percent"] = cpu.Value;
                result["memory_mib"] = memory.Value;
                result["tasks"] = taskCount;
                result["cache"] = cache.Text;
                result["os_version"] = osVersion.ToString();
                var controls = new Control[] { identity, connection, acceptingLabel, dataDir, browse, cpu, memory, save, pause, refresh, cache, limits, settingsHint, taskCount == 0 ? (Control)taskEmpty : tasks };
                var geometry = new Dictionary<string, object>();
                foreach (Control control in controls)
                {
                    Rectangle location = RectangleToClient(control.RectangleToScreen(control.ClientRectangle));
                    if (!control.Visible || location.Width < 20 || location.Height < 16 || !ClientRectangle.Contains(location))
                        throw new InvalidOperationException("控制項位置無效：" + control.Name + " " + location);
                    geometry[control.Name] = location.ToString();
                }
                result["controls"] = geometry;

                if (!String.IsNullOrEmpty(screenshot))
                {
                    using (var image = new Bitmap(Width, Height))
                    {
                        DrawToBitmap(image, new Rectangle(Point.Empty, Size));
                        image.Save(screenshot, System.Drawing.Imaging.ImageFormat.Png);
                    }
                }
                result["ok"] = true;
            }
            catch (Exception error)
            {
                result["ok"] = false;
                result["error"] = error.Message;
                SmokeExitCode = 1;
            }
            finally
            {
                string json = new JavaScriptSerializer().Serialize(result);
                Console.WriteLine(json);
                try
                {
                    if (!String.IsNullOrEmpty(report))
                        File.WriteAllText(report, json, new UTF8Encoding(false));
                }
                catch (IOException)
                {
                    SmokeExitCode = 1;
                }
                Close();
            }
        }
    }
}
