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
        private readonly WorkerCli cli;
        private readonly System.Windows.Forms.Timer timer;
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
        private bool loaded;
        private bool accepting;
        private bool busy;
        private bool writing;
        private bool dirty;
        private bool populating;
        private int taskCount;
        private string cliError;
        internal int SmokeExitCode { get; private set; }

        internal WorkerForm(string root)
        {
            cli = new WorkerCli(root);
            Text = "外匯研究工作站";
            Name = "FxWorker";
            AutoScaleDimensions = new SizeF(96F, 96F);
            AutoScaleMode = AutoScaleMode.Dpi;
            StartPosition = FormStartPosition.CenterScreen;
            ClientSize = new Size(840, 675);
            MinimumSize = new Size(700, 570);
            Font = new Font("Microsoft JhengHei UI", 10F);
            BackColor = Surface;
            ForeColor = Ink;

            var shell = Table(1, 6);
            shell.Padding = new Padding(18, 14, 18, 12);
            shell.RowStyles.Add(new RowStyle(SizeType.Absolute, 64));
            shell.RowStyles.Add(new RowStyle(SizeType.Absolute, 88));
            shell.RowStyles.Add(new RowStyle(SizeType.Absolute, 208));
            shell.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            shell.RowStyles.Add(new RowStyle(SizeType.Absolute, 31));
            shell.RowStyles.Add(new RowStyle(SizeType.Absolute, 37));
            Controls.Add(shell);

            var heading = Table(2, 2);
            heading.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            heading.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 112));
            heading.RowStyles.Add(new RowStyle(SizeType.Absolute, 35));
            heading.RowStyles.Add(new RowStyle(SizeType.Absolute, 24));
            var title = Caption("外匯研究工作站", Ink);
            title.Font = new Font(Font.FontFamily, 20F, FontStyle.Bold);
            heading.Controls.Add(title, 0, 0);
            heading.Controls.Add(Caption("管理本機運算資源與控制端派來的任務", Subtle), 0, 1);
            refresh = ActionButton("重新整理", false);
            refresh.Name = "Refresh";
            heading.Controls.Add(refresh, 1, 0);
            heading.SetRowSpan(refresh, 2);
            refresh.Anchor = AnchorStyles.Right;
            refresh.Width = 102;
            shell.Controls.Add(heading, 0, 0);

            var overview = Card(3, 2);
            overview.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 34));
            overview.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 38));
            overview.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 28));
            overview.RowStyles.Add(new RowStyle(SizeType.Absolute, 24));
            overview.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            overview.Controls.Add(Caption("工作站", Subtle), 0, 0);
            overview.Controls.Add(Caption("控制端連線", Subtle), 1, 0);
            overview.Controls.Add(Caption("接收任務", Subtle), 2, 0);
            identity = Caption("正在讀取…", Ink);
            identity.Name = "Identity";
            connection = Caption("正在讀取…", Subtle);
            connection.Name = "Connection";
            acceptingLabel = Caption("正在讀取…", Subtle);
            acceptingLabel.Name = "Accepting";
            overview.Controls.Add(identity, 0, 1);
            overview.Controls.Add(connection, 1, 1);
            overview.Controls.Add(acceptingLabel, 2, 1);
            shell.Controls.Add(overview, 0, 1);

            var settings = Card(4, 5);
            settings.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 127));
            settings.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            settings.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 104));
            settings.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 112));
            settings.RowStyles.Add(new RowStyle(SizeType.Absolute, 27));
            settings.RowStyles.Add(new RowStyle(SizeType.Absolute, 35));
            settings.RowStyles.Add(new RowStyle(SizeType.Absolute, 35));
            settings.RowStyles.Add(new RowStyle(SizeType.Absolute, 35));
            settings.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            var settingsTitle = SectionTitle("本機設定");
            settings.Controls.Add(settingsTitle, 0, 0);
            settings.SetColumnSpan(settingsTitle, 4);

            var pathLabel = Caption("歷史資料位置", Ink);
            settings.Controls.Add(pathLabel, 0, 1);
            dataDir = new TextBox { Name = "DataDirectory", AccessibleName = pathLabel.Text, Dock = DockStyle.Fill, Margin = new Padding(0, 4, 8, 3) };
            settings.Controls.Add(dataDir, 1, 1);
            settings.SetColumnSpan(dataDir, 2);
            browse = ActionButton("選擇資料夾", false);
            browse.Name = "Browse";
            settings.Controls.Add(browse, 3, 1);

            var cpuLabel = Caption("CPU 上限 (%)", Ink);
            settings.Controls.Add(cpuLabel, 0, 2);
            cpu = NumberInput("CpuPercent", cpuLabel.Text, 1, 100);
            settings.Controls.Add(cpu, 1, 2);
            var memoryLabel = Caption("記憶體 (MiB)", Ink);
            settings.Controls.Add(memoryLabel, 0, 3);
            memory = NumberInput("MemoryMib", memoryLabel.Text, 256, 65536);
            memory.ThousandsSeparator = true;
            settings.Controls.Add(memory, 1, 3);

            limits = new CheckBox
            {
                Name = "LimitsEnabled", Text = "啟用資源上限", Dock = DockStyle.Fill,
                Margin = Padding.Empty, AutoEllipsis = true
            };
            settings.Controls.Add(limits, 2, 2);
            settings.SetColumnSpan(limits, 2);

            save = ActionButton("儲存設定", true);
            save.Name = "Save";
            settings.Controls.Add(save, 3, 3);
            settingsHint = Caption("工作站沒有執行中的任務時，即可儲存設定。", Subtle);
            settingsHint.Name = "ResourceLimits";
            settings.Controls.Add(settingsHint, 0, 4);
            settings.SetColumnSpan(settingsHint, 4);
            shell.Controls.Add(settings, 0, 2);

            var queue = Card(2, 2);
            queue.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            queue.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 184));
            queue.RowStyles.Add(new RowStyle(SizeType.Absolute, 35));
            queue.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            var queueHeading = SectionTitle("研究任務");
            cache = Caption("正在讀取快取…", Subtle);
            cache.Name = "Cache";
            cache.TextAlign = ContentAlignment.MiddleCenter;
            var queueHeader = Table(2, 1);
            queueHeader.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 44));
            queueHeader.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 56));
            queueHeader.Controls.Add(queueHeading, 0, 0);
            queueHeader.Controls.Add(cache, 1, 0);
            queue.Controls.Add(queueHeader, 0, 0);

            pause = ActionButton("暫停接收研究任務", false);
            pause.Name = "Pause";
            queue.Controls.Add(pause, 1, 0);
            var taskPanel = new Panel { Dock = DockStyle.Fill };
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
            tasks.SizeChanged += delegate
            {
                int space = Math.Max(420, tasks.ClientSize.Width - SystemInformation.VerticalScrollBarWidth - 2);
                tasks.Columns[0].Width = space * 36 / 100;
                tasks.Columns[1].Width = space * 18 / 100;
                tasks.Columns[2].Width = space * 17 / 100;
                tasks.Columns[3].Width = space - tasks.Columns[0].Width - tasks.Columns[1].Width - tasks.Columns[2].Width;
            };
            taskEmpty = Caption("正在讀取任務…", Subtle);
            taskEmpty.Name = "TaskEmpty";
            taskEmpty.TextAlign = ContentAlignment.MiddleCenter;
            taskEmpty.BackColor = Color.White;
            taskEmpty.BorderStyle = BorderStyle.FixedSingle;
            taskPanel.Controls.Add(tasks);
            taskPanel.Controls.Add(taskEmpty);
            queue.Controls.Add(taskPanel, 0, 1);
            queue.SetColumnSpan(taskPanel, 2);
            shell.Controls.Add(queue, 0, 3);

            feedback = Caption("", Subtle);
            feedback.Name = "Feedback";
            shell.Controls.Add(feedback, 0, 4);
            shell.Controls.Add(Caption("暫停接收或關閉視窗後，執行中的策略研究與影子交易仍會繼續。", Subtle), 0, 5);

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
                    ShowFeedback("請選擇或輸入歷史資料位置。", true);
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
            timer.Tick += async delegate { await RefreshAsync(false); };
            Shown += async delegate
            {
                await RefreshAsync(false);
                if (!IsDisposed)
                    timer.Start();
            };
            FormClosed += delegate { timer.Dispose(); };
            UpdateButtons();
        }

        protected override void WndProc(ref Message message)
        {
            if (message.Msg == Program.ActivateMessage && Program.ActivateMessage != 0)
            {
                if (WindowState == FormWindowState.Minimized)
                    WindowState = FormWindowState.Normal;
                Activate();
                return;
            }
            base.WndProc(ref message);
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
                if (manual)
                    ShowFeedback("已更新工作站狀態。", false);
                else if (cliError != null)
                    ShowFeedback("", false);
                cliError = null;
            }
            catch (Exception error)
            {
                if (!IsDisposed)
                {
                    cliError = error.Message;
                    connection.Text = "無法讀取本機狀態";
                    connection.ForeColor = Warning;
                    ShowFeedback("狀態讀取失敗：" + cliError, true);
                }
            }
            finally
            {
                busy = false;
                if (!IsDisposed)
                    UpdateButtons();
            }
        }

        private async Task UpdateAsync(string success, bool replaceEdits, params string[] args)
        {
            if (busy)
                return;

            busy = true;
            writing = true;
            ShowFeedback(replaceEdits ? "正在儲存設定。若變更歷史資料位置，搬移檔案可能需要一些時間。" : "正在更新任務接收狀態…", false);
            UpdateButtons();
            try
            {
                var status = await Task.Run(() => cli.Execute(args));
                if (!IsDisposed)
                {
                    ApplyStatus(status, replaceEdits);
                    cliError = null;
                    ShowFeedback(success, false);
                }
            }
            catch (Exception error)
            {
                if (!IsDisposed)
                    ShowFeedback("操作失敗：" + error.Message, true);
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
            identity.Text = hostname + (String.IsNullOrEmpty(version) ? "" : "  ·  v" + version);

            string lastSeen = WorkerCli.StringValue(status, "controller_last_seen");
            bool connected = WorkerCli.Flag(status, "connected");
            if (String.IsNullOrEmpty(lastSeen))
                connection.Text = "尚未收到控制端聯繫";
            else
                connection.Text = (connected ? "近期有聯繫" : "聯繫已逾時") + "  ·  " + FormatTime(lastSeen, "MM/dd HH:mm");
            connection.ForeColor = connected ? Accent : Subtle;
            accepting = WorkerCli.Flag(status, "accepting");
            acceptingLabel.Text = accepting ? "開放接收" : "已暫停接收";
            acceptingLabel.ForeColor = accepting ? Accent : Warning;
            pause.Text = accepting ? "暫停接收研究任務" : "恢復接收研究任務";

            long bytes = WorkerCli.Number(status, "cache_bytes");
            long files = WorkerCli.Number(status, "cache_files");
            cache.Text = String.Format("快取 {0:N0} 個檔案  ·  {1}", files, FormatSize(bytes));
            UpdateTasks(WorkerCli.Value(status, "active_tasks") as IEnumerable);
            loaded = true;
        }

        private void UpdateTasks(IEnumerable activeTasks)
        {
            string selected = tasks.SelectedItems.Count > 0 ? tasks.SelectedItems[0].Text : null;
            tasks.BeginUpdate();
            try
            {
                tasks.Items.Clear();
                if (activeTasks != null)
                {
                    foreach (object item in activeTasks)
                    {
                        var info = item as Dictionary<string, object>;
                        if (info == null)
                            continue;

                        string id = WorkerCli.StringValue(info, "id");
                        var entry = new ListViewItem(String.IsNullOrEmpty(id) ? "—" : id);
                        entry.SubItems.Add(TaskKind(WorkerCli.StringValue(info, "kind")));
                        entry.SubItems.Add(TaskState(WorkerCli.StringValue(info, "state")));
                        entry.SubItems.Add(FormatTime(WorkerCli.StringValue(info, "started_at"), "MM/dd HH:mm:ss"));
                        tasks.Items.Add(entry);
                        entry.Selected = id == selected;
                    }
                }
            }
            finally
            {
                tasks.EndUpdate();
            }

            taskCount = tasks.Items.Count;
            taskEmpty.Text = "目前沒有執行中的研究任務";
            taskEmpty.Visible = taskCount == 0;
            tasks.Visible = taskCount > 0;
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
                settingsHint.ForeColor = limits.Checked ? Warning : Subtle;
            }
            pause.Enabled = editable && !busy && cliError == null;
            refresh.Enabled = !busy;
            save.Enabled = editable && !busy && cliError == null && dirty && taskCount == 0;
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

        private void ShowFeedback(string message, bool error)
        {
            feedback.Text = message;
            feedback.ForeColor = error ? Warning : Subtle;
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
                default: return String.IsNullOrEmpty(state) ? "—" : state;
            }
        }

        private static TableLayoutPanel Table(int columns, int rows)
        {
            return new TableLayoutPanel
            {
                ColumnCount = columns, RowCount = rows, GrowStyle = TableLayoutPanelGrowStyle.FixedSize,
                Dock = DockStyle.Fill, Margin = Padding.Empty, Padding = Padding.Empty
            };
        }

        private static TableLayoutPanel Card(int columns, int rows)
        {
            var panel = Table(columns, rows);
            panel.BackColor = Color.White;
            panel.Padding = new Padding(15, 9, 15, 10);
            panel.Margin = new Padding(0, 0, 0, 9);
            return panel;
        }

        private static Label Caption(string text, Color color)
        {
            return new Label
            {
                Text = text, ForeColor = color, Dock = DockStyle.Fill, AutoEllipsis = true,
                TextAlign = ContentAlignment.MiddleLeft, Margin = Padding.Empty
            };
        }

        private Label SectionTitle(string text)
        {
            var label = Caption(text, Ink);
            label.Font = new Font(Font.FontFamily, 12F, FontStyle.Bold);
            return label;
        }

        private static Button ActionButton(string text, bool primary)
        {
            var button = new Button
            {
                Text = text, Dock = DockStyle.Fill, Margin = new Padding(2, 2, 0, 3),
                Height = 30, FlatStyle = FlatStyle.Flat, UseVisualStyleBackColor = false,
                BackColor = primary ? Accent : Color.FromArgb(235, 242, 243),
                ForeColor = primary ? Color.White : Ink
            };
            button.FlatAppearance.BorderColor = primary ? Accent : Color.FromArgb(214, 224, 228);
            return button;
        }

        private static NumericUpDown NumberInput(string name, string label, int min, int max)
        {
            return new NumericUpDown
            {
                Name = name, AccessibleName = label, Anchor = AnchorStyles.Left,
                Minimum = min, Maximum = max, Width = 126, Margin = Padding.Empty
            };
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
