// Compile with /main:FxExec.PanelSmoke. The fixture never starts the supervisor or writes settings.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Reflection;
using System.Threading;
using System.Windows.Forms;
using System.Web.Script.Serialization;

namespace FxExec
{
    internal static class PanelSmoke
    {
#if WITH_RESEARCH
        // In a disposable directory, act as the already-open panel. Each legacy shortcut
        // must activate it, then exit without starting another executor.
        private sealed class ActivationTarget : Form
        {
            private int count;
            protected override void WndProc(ref Message message)
            {
                if (Program.ActivateMessage != 0 && message.Msg == Program.ActivateMessage) count++;
                base.WndProc(ref message);
            }

            internal void CheckShortcuts(string directory)
            {
                bool owner;
                using (var gate = new Mutex(true, @"Local\FxExec.Panel.1", out owner))
                {
                    Check(owner, "run the activation check in a separate test session");
                    string cfg = Path.Combine(directory, "config", "edge.local.yaml");
                    Check(!File.Exists(cfg) && !Directory.Exists(Path.Combine(directory, "runtime")), "test directory only");
                    Directory.CreateDirectory(Path.GetDirectoryName(cfg));
                    File.WriteAllText(cfg, "edge: {}");
                    try
                    {
                        Show();
                        Application.DoEvents();
                        foreach (string file in new[] {"FxExec.exe", "FxWorker.exe"})
                        {
                            int previous = count;
                            var info = new ProcessStartInfo(Path.Combine(directory, file));
                            info.UseShellExecute = false;
                            info.WorkingDirectory = directory;
                            using (Process p = Process.Start(info))
                            {
                                DateTime stop = DateTime.UtcNow.AddSeconds(10);
                                while ((!p.HasExited || count == previous) && DateTime.UtcNow < stop)
                                {
                                    Application.DoEvents();
                                    Thread.Sleep(20);
                                }
                                Check(p.HasExited && p.ExitCode == 0 && count == previous + 1, file + " did not activate shared window");
                            }
                        }
                    }
                    finally { File.Delete(cfg); }
                }
            }
        }
#endif

        private static int checks;
        private static T Part<T>(PanelForm form, string name)
        {
            return (T)typeof(PanelForm).GetField(name, BindingFlags.Instance | BindingFlags.NonPublic).GetValue(form);
        }

        private static void Check(bool value, string issue)
        {
            checks++;
            if (!value) throw new Exception(issue);
        }

        private static string Labels(Control panel)
        {
            var visible = new List<string>();
            foreach (Control c in panel.Controls) if (c.Visible) visible.Add(c.Text);
            return String.Join("\n", visible.ToArray());
        }

        private static void Verify(PanelForm form, string name, string output)
        {
            Application.DoEvents();
            Panel page = Part<Panel>(form, "page");
            Panel viewport = Part<Panel>(form, "viewport");
            if (name != null)
            {
                using (var image = new Bitmap(form.Width, form.Height))
                {
                    form.DrawToBitmap(image, new Rectangle(Point.Empty, form.Size));
                    image.Save(Path.Combine(output, name + ".png"), System.Drawing.Imaging.ImageFormat.Png);
                }
            }
            if (!viewport.Visible)
            {
#if WITH_RESEARCH
                var worker = Part<FxWorker.WorkerForm>(form, "research");
                Check(worker.Visible && !worker.TopLevel, "research not embedded");
                Check(!worker.HorizontalScroll.Visible, "research horizontal overflow " + form.ClientSize);
                foreach (string key in new[] {"Pause", "Refresh", "SettingsToggle", "DetailsToggle"})
                {
                    Control c = worker.Controls.Find(key, true)[0];
                    Rectangle box = worker.RectangleToClient(c.RectangleToScreen(c.ClientRectangle));
                    Check(c.Visible && box.Left >= 0 && box.Right <= worker.ClientSize.Width && box.Height >= 16,
                        key + " outside research area " + box + " " + worker.ClientSize);
                }
#endif
                return;
            }
            Check(!viewport.HorizontalScroll.Visible, "horizontal overflow " + form.ClientSize);
            foreach (Control parent in new Control[] { page, Part<Panel>(form, "navigation") })
            {
                var boxes = new List<Rectangle>();
                foreach (Control c in parent.Controls)
                {
                    if (!c.Visible || c.Height <= 2) continue;
                    Check(parent.ClientRectangle.Contains(c.Bounds), "outside " + c.Bounds + " " + c.Name);
                    if (c is Label)
                    {
                        var pref = c.GetPreferredSize(new Size(c.Width, 0));
                        Check(c.Height >= pref.Height && c.Width >= pref.Width - 1,
                            "clip " + c.Bounds + " need " + pref + " " + c.Text.Substring(0, Math.Min(c.Text.Length, 32)));
                    }
                    foreach (Rectangle other in boxes)
                        Check(!other.IntersectsWith(c.Bounds), "overlap " + c.Bounds + " " + other);
                    boxes.Add(c.Bounds);
                }
            }
        }

        private static Dictionary<string, object> Report(DateTimeOffset now, bool closed, bool bad)
        {
            var serializer = new JavaScriptSerializer();
            var bar = now.AddMinutes(closed ? -1800 : -1).ToString("o");
            var data = new {
                schema = 1, now = now.ToString("o"), version = "e1.0", pid = 42, started_at = now.AddHours(-4).ToString("o"),
                sources = new[] { new { source = "windows-mt4", symbols = new object[] {
                    new {symbol="AUDUSD",last_bar=bar,gaps_open=0},
                    new {symbol="EURUSD",last_bar=bar,gaps_open=bad ? 2 : 0},
                    new {symbol="XAUUSD",last_bar=bad ? null : bar,gaps_open=0}
                }}},
                controller = new { last_contact = now.AddSeconds(bad ? -610 : -1).ToString("o"), acked_seq = bad ? 27000 : 27529 },
                outbox = new { last_seq = 27529, last_at = now.ToString("o"), unacked = bad ? 529 : 0 },
                disk_free_mib = 17600,
                warnings = bad ? new[] {"磁碟空間不足，請清理工作站上的暫存檔案，確認行情回傳正常後再繼續。", new string('A', 92)} : new string[0]
            };
            return serializer.Deserialize<Dictionary<string,object>>(serializer.Serialize(data));
        }

        private static void CheckCollection(PanelForm form, DateTimeOffset now)
        {
            var page = Part<Panel>(form, "page");
            var data = Report(now, true, false);
            data["workstation"] = "windows-office";
            data["collection_symbols"] = new object[] { "EURUSD", "NZDUSD", "NZDUSD" };
            var source = (Dictionary<string, object>)J.List(data, "sources")[0];
            source["source"] = "windows-office";
            source["connected"] = source["report_fresh"] = true;
            form.Render(data, now);
            string text = Labels(page);
            Check(text.Contains("辦公室工作站") && text.Contains("EURUSD") && text.Contains("NZDUSD")
                && text.IndexOf("NZDUSD") == text.LastIndexOf("NZDUSD")
                && !text.Contains("AUDUSD") && !text.Contains("XAUUSD"), "selection did not replace old instruments");
            Check(text.Contains("待同步") && text.Contains("未檢查") && text.Contains("需要留意"), "weekend hid missing subscription");
            source["report_fresh"] = false;
            form.Render(data, now);
            Check(Labels(page).Contains("待確認") && !Labels(page).Contains("無缺口"), "stale report hidden");
            source["report_fresh"] = true;
            source["connected"] = false;
            form.Render(data, now);
            Check(Labels(page).Contains("券商斷線"), "no broker");
            source["connected"] = true;
            data["collection_symbols"] = new object[] { "EURUSD", "AUDUSD", "XAUUSD" };
            form.Render(data, now);
            Check(Labels(page).Contains("AUDUSD") && !Labels(page).Contains("待同步")
                && !Labels(page).Contains("NZDUSD"), "fresh report did not clear pending");
            data["sources"] = new object[0];
            form.Render(data, now);
            Check(Labels(page).Contains("AUDUSD") && Labels(page).Contains("待確認") && !Labels(page).Contains("無缺口"),
                "no device report");
        }

        [STAThread]
        private static int Main(string[] args)
        {
            try
            {
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
#if WITH_RESEARCH
                if (Array.IndexOf(args, "--check-shortcuts") >= 0)
                    using (var target = new ActivationTarget()) target.CheckShortcuts(args[1]);
#endif
                using (var form = new PanelForm(Program.DefaultStatusUrl, args[0], true))
                {
                    form.Show();
                    Application.DoEvents();
                    var page = Part<Panel>(form, "page");
                    var toggle = Part<Button>(form, "diagnostics");
                    var weekend = new DateTimeOffset(2026, 12, 20, 6, 0, 0, TimeSpan.Zero);
                    var open = weekend.AddDays(1);
#if WITH_RESEARCH
                    var research = Part<FxWorker.WorkerForm>(form, "research");
                    if (Array.IndexOf(args, "--live-read") >= 0)
                    {
                        research.StartEmbedded();
                        DateTime deadline = DateTime.UtcNow.AddSeconds(22);
                        while (research.ResearchSummary == "工作站狀態待確認" && DateTime.UtcNow < deadline)
                        {
                            Application.DoEvents();
                            Thread.Sleep(50);
                        }
                        Check(research.ResearchSummary != "工作站狀態待確認", "research was not polled in background");
                        using (var client = new WebClient())
                        {
                            client.Encoding = System.Text.Encoding.UTF8;
                            client.Proxy = null;
                            var data = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(
                                client.DownloadString(Program.DefaultStatusUrl));
                            form.Apply(data);
                            Verify(form, "overview", args[1]);
                        }
                    }
#endif
                    CheckCollection(form, weekend);
                    foreach (int dpi in new[] {96, 120, 144, 192, 96})
                    {
                        form.ScaleForDisplay(dpi, false);
                        foreach (int width in new[] {806, 390, 360})
                        {
                            form.ClientSize = new Size(width * dpi / 96, (width > 500 ? 630 : 480) * dpi / 96);
                            string label = dpi + "-" + width;
                            form.Render(Report(weekend, true, false), weekend);
                            Verify(form, label + "-rest", args[1]);
                            string summary = Labels(page);
                            Check(summary.Contains("休市") && summary.Contains("XAUUSD") && summary.Contains("AUDUSD")
                                && summary.Contains("EURUSD") && !summary.Contains("程序號") && !summary.Contains("27529"), "overview");
                            toggle.PerformClick();
                            Check(Labels(page).Contains("程序號"), "details unavailable");
                            Verify(form, label + "-details", args[1]);
                            toggle.PerformClick();
                            form.Render(Report(open, false, false), open);
                            Check(Labels(page).Contains("更新正常"), "open");
                            form.Render(Report(weekend, true, true), weekend);
                            Check(Labels(page).Contains("2 處缺口") && Labels(page).Contains("磁碟空間不足"), "holiday masked warnings");
                            Verify(form, label + "-warning", args[1]);
                            form.Apply(null);
                            Check(!Labels(page).Contains("已同步") && !Labels(page).Contains("無缺口"), "stale after disconnect");
                            Verify(form, null, args[1]);
                            form.Apply(Report(weekend, true, false));
                            Check(Labels(page).Contains("待確認"), "old report retained");
#if WITH_RESEARCH
                            form.SelectResearch(true);
                            Verify(form, label + "-worker", args[1]);
                            Button settings = (Button)research.Controls.Find("SettingsToggle", true)[0];
                            Button details = (Button)research.Controls.Find("DetailsToggle", true)[0];
                            settings.PerformClick();
                            details.PerformClick();
                            Verify(form, label + "-settings", args[1]);
                            Check(research.Controls.Find("DataDirectory", true)[0].Visible, "settings absent");
                            details.PerformClick();
                            settings.PerformClick();
                            Check(!research.Controls.Find("DataDirectory", true)[0].Visible, "settings should collapse");
                            form.SelectResearch(false);
#endif
                        }
                    }
                    form.Close();
                }
                Console.WriteLine("OK " + checks);
                return 0;
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine(ex.ToString());
                return 1;
            }
        }
    }
}
