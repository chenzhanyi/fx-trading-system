using System;
using System.Collections.Generic;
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
                using (var form = new PanelForm(url))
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

        internal PanelForm(string statusUrl)
        {
            this.statusUrl = statusUrl;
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
            timer.Tick += delegate { Poll(); };
            Load += delegate { Poll(); timer.Start(); };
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
            flow.Controls.Add(MakeCard("行情", marketHost, 0));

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
            menu.Items.Add("結束面板", null, delegate { reallyExit = true; Close(); });
            tray.ContextMenuStrip = menu;
            tray.DoubleClick += delegate { ShowPanel(); };
            tray.Visible = true;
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
            SetCardBody(cards[1], marketHeight + 30);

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
