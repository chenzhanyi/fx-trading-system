import AppKit
import Foundation

struct Service: Decodable, Equatable {
    var id: String; var name: String; var state: String; var detail: String?; var pid: Int?
    var last_success_utc: String? = nil; var error_summary: String? = nil
    var success_meaning: String? = nil; var unmanaged_process: String? = nil
}
struct Dependency: Decodable, Equatable { var id: String; var name: String; var state: String; var detail: String? }
struct Busy: Decodable, Equatable { var state: String?; var action: String? }
indirect enum JSONValue: Decodable, Equatable {
    case object([String: JSONValue]), array([JSONValue]), string(String), number(Double), bool(Bool), null
    init(from decoder: Decoder) throws {
        let c = try decoder.singleValueContainer()
        if c.decodeNil() { self = .null }
        else if let value = try? c.decode(Bool.self) { self = .bool(value) }
        else if let value = try? c.decode(Double.self) { self = .number(value) }
        else if let value = try? c.decode(String.self) { self = .string(value) }
        else if let value = try? c.decode([String: JSONValue].self) { self = .object(value) }
        else { self = .array(try c.decode([JSONValue].self)) }
    }
    var object: [String: JSONValue]? { if case .object(let value) = self { return value }; return nil }
    var array: [JSONValue]? { if case .array(let value) = self { return value }; return nil }
    var text: String? {
        switch self { case .string(let x): return x; case .number(let x): return String(x); case .bool(let x): return String(x); default: return nil }
    }
}
struct Batch: Decodable, Equatable {
    var id: String; var state: String; var completed: Int?; var total: Int?; var updated_at: String?
    var error_summary: String?; var control: [String: JSONValue]?; var active: [String: JSONValue]?
    var second_round: JSONValue? = nil
}
struct BatchListing: Decodable, Equatable { var batches: [Batch] = [] }
struct Snapshot: Decodable, Equatable {
    var ok: Bool; var message: String?; var overall: String?; var services: [Service] = []; var busy: Busy?; var dependencies: [Dependency] = []
    var cot_report: JSONValue? = nil; var pull: JSONValue? = nil; var batches: BatchListing? = nil; var recovery: JSONValue? = nil
}
private final class FlippedView: NSView { override var isFlipped: Bool { true } }

final class Manager: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let root = Bundle.main.object(forInfoDictionaryKey: "FXProjectRoot") as? String ?? ""
    private let ids = ["console", "bridge", "shadow", "relay-demo", "relay-office", "cot-poll", "cot-sync"]
    private var statusItem: NSStatusItem!
    private var snapshot: Snapshot?
    private var operation: String?
    private var pollInFlight = false
    private var consoleProbeInFlight = false
    private var lastMenuKey = ""
    private var timer: Timer?
    private var menu = NSMenu()
    private var menuIsOpen = false
    private var statusError: String?
    private var managerWindow: NSWindow?
    private var managerStack: NSStackView?
    private var managerScroll: NSScrollView?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.font = NSFont.systemFont(ofSize: 12, weight: .medium)
        statusItem.button?.target = self; statusItem.button?.action = #selector(showMenu)
        menu.delegate = self
        updateStatusItem(title: "FX · 檢查中", overall: "checking")
        NSLog("FXManager: building management window")
        createManagerWindow()
        NSLog("FXManager: management window built; presenting")
        showManagerWindow()
        NSLog("FXManager: management window presented")
        runCLI(["login-recovery"], timeout: 5) { [weak self] _ in self?.refresh() }
        timer = Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in self?.refresh() }
    }
    @objc private func showMenu() { rebuildMenu(force: true); statusItem.menu = menu; statusItem.button?.performClick(nil); statusItem.menu = nil }
    func menuWillOpen(_ menu: NSMenu) { menuIsOpen = true; rebuildMenu(force: true) }
    func menuDidClose(_ menu: NSMenu) { menuIsOpen = false; rebuildMenu(force: true) }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool { showManagerWindow(); return true }
    private func refresh(force: Bool = false) {
        guard !pollInFlight, !root.isEmpty else { return }; pollInFlight = true
        if !force, allServicesStopped {
            pollInFlight = false
            probeForConsoleRestart()
            return
        }
        runCLI(["overview"], timeout: 12) { [weak self] result in
            guard let self else { return }; self.pollInFlight = false
            switch result {
            case .success(let output):
                if let decoded = try? JSONDecoder().decode(Snapshot.self, from: output.stdout) { self.snapshot = decoded; self.statusError = decoded.ok ? nil : (decoded.message ?? "管理器回報異常"); self.rebuildMenu(force: false) }
                else { self.statusError = "狀態回應無法辨識"; self.rebuildMenu(force: false) }
            case .failure(let error): self.statusError = error.localizedDescription; self.rebuildMenu(force: false)
            }
        }
    }
    private var allServicesStopped: Bool {
        guard let snapshot else { return false }
        let states = Dictionary(snapshot.services.map { ($0.id, $0.state) }, uniquingKeysWith: { _, latest in latest })
        return ids.allSatisfy { states[$0] == "stopped" }
    }
    private func probeForConsoleRestart() {
        guard !consoleProbeInFlight,
              let url = URL(string: "http://127.0.0.1:8801/api/status") else { return }
        consoleProbeInFlight = true
        var request = URLRequest(url: url); request.httpMethod = "GET"; request.timeoutInterval = 1.5
        URLSession.shared.dataTask(with: request) { [weak self] data, response, _ in
            DispatchQueue.main.async {
                guard let self else { return }
                self.consoleProbeInFlight = false
                guard let response = response as? HTTPURLResponse, response.statusCode == 200,
                      let data, let object = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                      object["gen"] is [String: Any], object["bridge"] is [String: Any] else { return }
                self.refresh(force: true)
            }
        }.resume()
    }
    private func runCLI(_ args: [String], timeout: TimeInterval, completion: @escaping (Result<CLIOutput, Error>) -> Void) {
        SystemManagerCLI.run(root: root, args: args, timeout: timeout) { result in
            switch result {
            case .success(let output) where output.timedOut:
                completion(.failure(NSError(domain: "FXManager", code: 1, userInfo: [NSLocalizedDescriptionKey: "操作逾時；無法確認服務是否已停止。請刷新狀態。"])))
            default: completion(result)
            }
        }
    }
    private func act(_ action: String, service: String? = nil) {
        guard operation == nil else { return }
        if action == "pull", pullIsRunning { return }
        operation = service.map { "\(localizedAction(action))：\($0)" } ?? localizedAction(action); rebuildMenu(force: true)
        var args = [action]; if let service { args.append(service) } else if ["start", "stop", "restart"].contains(action) { args.append("all") }
        let timeout: TimeInterval = action == "pull" ? 20 : (service == nil && (action == "restart" || action == "stop") ? 500 : (service != nil && (action == "restart" || action == "stop") ? 120 : 150))
        runCLI(args, timeout: timeout) { [weak self] result in
            guard let self else { return }; self.operation = nil
            switch result {
            case .success(let output):
                if action == "pull" {
                    guard let decoded = try? JSONDecoder().decode(JSONValue.self, from: output.stdout),
                          let object = decoded.object else {
                        let stderr = String(data: output.stderr, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines)
                        self.alert("資料拉取未開始", stderr?.nonEmpty ?? "管理器回傳無法辨識的結果。")
                        self.refresh(force: true); return
                    }
                    let parsed = parsePullResponse(decoded)
                    if parsed.accepted, let pull = parsed.status {
                        if var current = self.snapshot { current.pull = pull; self.snapshot = current }
                        else { self.snapshot = Snapshot(ok: true, message: nil, overall: "unknown",
                            services: [], busy: nil, dependencies: [], pull: pull) }
                        self.statusError = nil
                        self.rebuildMenu(force: true)
                        self.refresh(force: true)
                        return
                    }
                    let message = parsed.message ?? object["message"]?.text ?? object["error"]?.text ?? "管理器未接受資料拉取。"
                    self.alert("資料拉取未開始", message)
                    self.refresh(force: true); return
                }
                if let res = try? JSONDecoder().decode(Snapshot.self, from: output.stdout) { self.snapshot = res; self.statusError = res.ok ? nil : (res.message ?? "管理器回報失敗"); if !res.ok { self.alert("操作未完成", res.message ?? "管理器回報失敗") } else if let message = res.message { self.alert("操作完成", message) } }
                else { let stderr = String(data: output.stderr, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines); self.alert("操作未完成", stderr?.nonEmpty ?? "管理器回傳無法辨識的結果。") }
            case .failure(let error): self.alert("操作失敗", error.localizedDescription)
            }
            self.rebuildMenu(force: true); self.refresh(force: true)
        }
    }
    private func batchAction(_ action: String, id: String) {
        guard operation == nil else { return }
        if action == "cancel" && !confirm("取消批次？") { return }
        operation = "批次\(localizedAction(action))：\(id)"; rebuildMenu(force: true)
        runCLI(["batch", action, id], timeout: 20) { [weak self] result in
            guard let self else { return }; self.operation = nil
            switch result {
            case .success(let output):
                if let value = try? JSONDecoder().decode(JSONValue.self, from: output.stdout),
                   let message = value.object?["message"]?.text, value.object?["ok"]?.text == "false" {
                    self.alert("批次操作未完成", message)
                }
            case .failure(let error): self.alert("批次操作失敗", error.localizedDescription)
            }
            self.refresh(); self.rebuildMenu(force: true)
        }
    }
    private var pullIsRunning: Bool { snapshot?.pull?.object?["state"]?.text == "running" }
    private func parsePullResponse(_ value: JSONValue) -> (accepted: Bool, status: JSONValue?, message: String?) {
        let object = value.object ?? [:]
        if object["accepted"]?.text == "true" {
            return (true, object["status"] ?? value, nil)
        }
        return (false, nil, object["message"]?.text ?? object["error"]?.text)
    }
    @objc private func requestPull() { act("pull") }
    private func alert(_ title: String, _ text: String) {
        let a = NSAlert(); a.messageText = title; a.informativeText = text; a.alertStyle = .warning; a.addButton(withTitle: "好"); a.runModal()
    }
    private func confirm(_ title: String) -> Bool {
        let a = NSAlert(); a.messageText = title
        a.informativeText = "系統會先停止新的工作，等待目前安全寫入完成後才執行。"
        a.alertStyle = .warning; a.addButton(withTitle: "繼續"); a.addButton(withTitle: "取消"); return a.runModal() == .alertFirstButtonReturn
    }
    private func rebuildMenu(force: Bool) {
        let s = snapshot
        let serviceKey = (s?.services ?? []).map { [$0.id, $0.state, $0.detail ?? "", $0.last_success_utc ?? "", $0.error_summary ?? "", $0.unmanaged_process ?? ""].joined(separator: ":") }.joined(separator: "|")
        let dependencyKey = (s?.dependencies ?? []).map { [$0.id, $0.state, $0.detail ?? ""].joined(separator: ":") }.joined(separator: "|")
        let batchKey = (s?.batches?.batches ?? []).map { [$0.id, $0.state, String($0.completed ?? 0), $0.error_summary ?? "", batchSecondRoundSummary($0.second_round) ?? ""].joined(separator: ":") }.joined(separator: "|")
        let keyParts = [s?.overall ?? "未知", s?.message ?? "", statusError ?? "", serviceKey,
                        dependencyKey, cotSummary(s?.cot_report ?? .null), pullSummary(s?.pull ?? .null),
                        batchKey, recoverySummary(s?.recovery ?? .null), operation ?? ""]
        let key = keyParts.joined(separator: "¦")
        if !force && key == lastMenuKey { return }; lastMenuKey = key
        let overall = s?.overall ?? "unknown"
        updateStatusItem(title: statusError.map { _ in "FX · 異常" } ?? "FX · \(short(overall))", overall: statusError == nil ? overall : "error")
        updateManagerWindow()
        guard !menuIsOpen else { return }
        menu.removeAllItems()
        let summary = NSMenuItem(title: operation.map { "執行中：\($0)" } ?? (statusError.map { "狀態錯誤：\($0)" } ?? "總狀態：\(label(overall))"), action: nil, keyEquivalent: ""); menu.addItem(summary)
        for service in (s?.services ?? []) {
            let sub = NSMenu(); let parent = NSMenuItem(title: "\(service.name)　\(label(service.state))", action: nil, keyEquivalent: "")
            let info = NSMenuItem(title: [service.pid.map { "PID \($0)" }, service.detail,
                                          service.last_success_utc.map { "最近成功 \($0)" }, service.success_meaning,
                                          service.unmanaged_process.map { "注意：\($0)" },
                                          service.error_summary.map { "錯誤 \($0)" }].compactMap { $0 }.joined(separator: " · "), action: nil, keyEquivalent: ""); info.isEnabled = false; sub.addItem(info); sub.addItem(.separator())
            for (title, action) in [("啟動", "start"), ("重啟", "restart"), ("停止", "stop")] { let item = NSMenuItem(title: title, action: #selector(serviceAction(_:)), keyEquivalent: ""); item.target = self; item.representedObject = ["action": action, "id": service.id]; item.isEnabled = operation == nil; sub.addItem(item) }
            parent.submenu = sub; menu.addItem(parent)
        }
        if let busy = s?.busy, busy.state == "running" { menu.addItem(.separator()); menu.addItem(NSMenuItem(title: "忙碌提示：正在執行 \(busy.action ?? "操作")", action: nil, keyEquivalent: "")) }
        menu.addItem(.separator())
        let pullItem = NSMenuItem(title: pullIsRunning ? "資料拉取進行中" : "更新行情與 COT…", action: #selector(requestPull), keyEquivalent: "")
        pullItem.target = self; pullItem.isEnabled = operation == nil && !pullIsRunning; menu.addItem(pullItem)
        if let cot = s?.cot_report { menu.addItem(NSMenuItem(title: "COT：\(cotSummary(cot))", action: nil, keyEquivalent: "")) }
        if let recovery = s?.recovery, (recovery.object?["notice_needed"]?.text == "true") {
            menu.addItem(NSMenuItem(title: "恢復提醒：\(recoverySummary(recovery))", action: nil, keyEquivalent: ""))
        }
        for batch in s?.batches?.batches ?? [] {
            let r2 = batchSecondRoundSummary(batch.second_round).map { "　\($0)" } ?? ""
            let parent = NSMenuItem(title: "批次 \(batch.id)　\(label(batch.state))　\(batch.completed ?? 0)/\(batch.total ?? 0)\(r2)", action: nil, keyEquivalent: "")
            let sub = NSMenu(); sub.addItem(NSMenuItem(title: batch.error_summary ?? batch.updated_at ?? "進度", action: nil, keyEquivalent: ""))
            for (title, action) in [("暫停", "pause"), ("續跑", "resume"), ("取消…", "cancel")] {
                let item = NSMenuItem(title: title, action: #selector(batchMenuAction(_:)), keyEquivalent: "")
                item.target = self; item.representedObject = ["action": action, "id": batch.id]
                item.isEnabled = operation == nil; sub.addItem(item)
            }
            parent.submenu = sub; menu.addItem(parent)
        }
        if let pull = s?.pull { menu.addItem(NSMenuItem(title: "拉取：\(pullSummary(pull))", action: nil, keyEquivalent: "")) }
        if let dependencies = s?.dependencies, !dependencies.isEmpty {
            let depMenu = NSMenu(); let depParent = NSMenuItem(title: "依賴狀態", action: nil, keyEquivalent: "")
            for dep in dependencies {
                let detailMenu = NSMenu(); let detail = NSMenuItem(title: dep.detail ?? "無補充資訊", action: nil, keyEquivalent: ""); detail.isEnabled = false; detailMenu.addItem(detail)
                let item = NSMenuItem(title: "\(dep.name)：\(label(dep.state))", action: nil, keyEquivalent: ""); item.submenu = detailMenu; depMenu.addItem(item)
            }
            depParent.submenu = depMenu; menu.addItem(depParent)
        }
        menu.addItem(.separator())
        add("啟動整套", #selector(startAll)); add("重啟整套…", #selector(restartAll)); add("停止整套…", #selector(stopAll))
        menu.addItem(.separator()); add("管理視窗…", #selector(showManagerWindow)); add("打開管理面板", #selector(openPanel)); add("開啟日誌資料夾", #selector(openLogs)); add("打開 UU 遠程", #selector(openUU)); add("刷新狀態", #selector(refreshNow)); menu.addItem(.separator())
        add("退出管理工具（不停止後台服務）", #selector(quit))
    }
    private func add(_ title: String, _ action: Selector) { let item = NSMenuItem(title: title, action: action, keyEquivalent: ""); item.target = self; item.isEnabled = operation == nil; menu.addItem(item) }
    @objc private func batchMenuAction(_ sender: NSMenuItem) {
        guard let data = sender.representedObject as? [String: String], let action = data["action"], let id = data["id"] else { return }
        batchAction(action, id: id)
    }
    private func cotSummary(_ value: JSONValue) -> String {
        let root = value.object ?? [:]; let poll = root["poll"]?.object ?? [:]
        let release = root["latest_verified_release"]?.object ?? [:]; let schedule = root["schedule"]?.object ?? [:]
        let alert = schedule["alert"]?.object ?? [:]
        let exactPublication = release["official_publication_time_utc"]?.text
            ?? release["publication_time_utc"]?.text ?? release["published_at_utc"]?.text
        let publication: String
        if let exactPublication, ["exact", "instant", "verified"].contains(where: { (release["release_precision"]?.text ?? "").lowercased().contains($0) }) {
            publication = "官方發布時刻 UTC \(exactPublication)"
        } else if let updated = release["updated_local_date"]?.text {
            publication = "CFTC 頁面更新日 \(updated)；發布時分未獨立證實"
        } else {
            publication = "官方發布日期／時刻待核"
        }
        let dateFormatter = DateFormatter(); dateFormatter.locale = Locale(identifier: "en_US_POSIX")
        dateFormatter.timeZone = TimeZone(identifier: "America/New_York"); dateFormatter.dateFormat = "yyyy-MM-dd"
        let todayNY = dateFormatter.string(from: Date())
        let nextEvent = (schedule["events"]?.array ?? []).compactMap { $0.object }
            .filter { ($0["scheduled_release_date"]?.text ?? "") >= todayNY }
            .sorted { ($0["scheduled_release_date"]?.text ?? "") < ($1["scheduled_release_date"]?.text ?? "") }.first
        let nextDate = nextEvent?["scheduled_release_date"]?.text
        let nextTime = nextEvent?["scheduled_time_local"]?.text ?? "15:30 America/New_York"
        let nextSchedule = nextDate.map { "官方下次排期 \($0) \(nextTime)" } ?? "官方下次排期未知"
        let alertState = alert["state"]?.text ?? (schedule["state"]?.text == "stale" ? "stale" : "unknown")
        let alertLabels = ["not_due":"尚未超過 48 小時", "not_overdue":"已核驗，未逾期",
                           "overdue":"已超過 48 小時且報告缺失", "unknown":"狀態待核", "stale":"排期證據陳舊"]
        let alertLabel = alertLabels[schedule["state"]?.text == "stale" ? "stale" : alertState] ?? alertState
        let sync = root["sync"]?.object ?? [:]
        let parts = [poll["state"]?.text.map { "CFTC 同步 \(localizedState($0))" },
                     poll["last_success_utc"]?.text.map { "最近成功 \($0)" },
                     poll["error_summary"]?.text.map { "同步原因：\($0)" },
                     sync["state"]?.text.map { "家裡同步 \(localizedState($0))" },
                     sync["last_success_utc"]?.text.map { "家裡最近成功 \($0)" },
                     sync["error_summary"]?.text.map { "家裡同步原因：\($0)" },
                     release["report_date"]?.text.map { "持倉日期 \($0)" },
                     publication,
                     release["release_time_status"]?.text.map { "發布時刻證據：\($0)" },
                     release["receipt_time_utc"]?.text.map { "本機收件 UTC \($0)" },
                     release["effective_availability_lower_bound_utc"]?.text.map { "保守可用下界 UTC \($0)" },
                     release["estimated_session_open_utc"]?.text.map { "估計交易時段開盤 UTC \($0)" },
                     nextSchedule,
                     "48 小時排期警示：\(alertLabel)",
                     alert["expected_report_date"]?.text.map { "預期持倉日 \($0)" },
                     alert["action"]?.text].compactMap { $0 }
        return parts.joined(separator: " · ")
    }
    private func pullSummary(_ value: JSONValue) -> String {
        let root = value.object ?? [:]
        let state = localizedState(root["state"]?.text ?? "unknown")
        let cycle = root["cycle_id"]?.text.map { " · 作業 \($0.prefix(8))" } ?? ""
        let steps = (root["steps"]?.array ?? []).compactMap { item -> String? in
            guard let row = item.object else { return nil }
            let names = ["fxcm_demo02":"FXCM Demo02 行情", "fxcm_real03":"FXCM Real03 行情",
                         "cot_poll":"CFTC 報告", "home_sync":"家裡同步"]
            let id = row["id"]?.text ?? "unknown"
            let result = row["result"]?.object ?? [:]
            let reason = row["error_summary"]?.text ?? result["error_summary"]?.text
                ?? result["reason"]?.text ?? result["detail"]?.text
            let message = reason.map { "；原因：\($0)" } ?? ""
            return "\(names[id] ?? id)：\(localizedState(row["state"]?.text ?? "unknown"))\(message)"
        }
        let summary = root["error_summary"]?.text.map { "；摘要：\($0)" } ?? ""
        return (["拉取\(state)\(cycle)"] + steps + [summary.isEmpty ? nil : summary].compactMap { $0 }).joined(separator: " · ")
    }
    private func localizedState(_ state: String) -> String {
        ["idle":"待啟動", "queued":"等待", "running":"進行中", "success":"完成",
         "completed":"完成", "completed_with_errors":"有步驟失敗", "error":"失敗",
         "partial":"部分完成", "offline":"離線", "unknown":"待核", "ambiguous":"來源不明",
         "busy":"等待共用作業鎖", "awaiting_receiver":"等待接收端", "awaiting_ea_bars":"等待 EA 行情",
         "requested":"已送出，待驗證", "interrupted":"中斷待重試", "quiesced":"服務正在停止",
         "not_due":"未逾 48 小時", "not_overdue":"已核驗未逾期", "overdue":"已逾 48 小時",
         "stale":"證據陳舊", "complete":"完成", "tracking":"追蹤中",
         "not_applicable":"未進第二輪", "cancelled":"已取消", "cancelled_by_operator":"已由操作員取消",
         "second_round_tracking":"第二輪追蹤中", "waiting_shadow_minimum_months":"等待影子期滿",
         "waiting_shadow_as_of_maturity":"等待影子資料成熟", "shadow_mature_for_full_qualification":"影子期已滿",
         "not_yet_qualified":"尚未取得資格", "eligible_waiting_native_entry":"等待原生入口",
         "native_entry_started":"原生入口已啟動", "native_attempt_uncertain":"原生結果待核",
         "reserved_no_terminal_audit":"已保留、等待結案收據", "paused_by_operator":"操作員已暫停",
         "paused_manual":"手動暫停", "deferred_batch_coordinator_active":"批次協調器忙碌",
         "deferred_generation_plan_active":"生成計劃進行中", "deferred_development_work":"開發工作進行中"][state] ?? state
    }
    private func integer(_ value: JSONValue?) -> Int? {
        guard let value else { return nil }
        if case .number(let number) = value { return Int(number) }
        return value.text.flatMap(Int.init)
    }
    private func batchSecondRoundSummary(_ value: JSONValue?) -> String? {
        guard let row = value?.object,
              let eligible = integer(row["eligible"]), eligible > 0 else { return nil }
        let tracked = integer(row["tracked"]) ?? 0
        let state = localizedState(row["state"]?.text ?? "unknown")
        let counts = row["state_counts"]?.object ?? [:]
        let detail = counts.keys.sorted().compactMap { key -> String? in
            guard let count = integer(counts[key]) else { return nil }
            return "\(localizedState(key)) \(count)"
        }.joined(separator: "、")
        return "第二輪追蹤 \(tracked)/\(eligible) · \(state)" + (detail.isEmpty ? "" : "（\(detail)）")
    }
    private func recoverySummary(_ value: JSONValue) -> String {
        let object = value.object ?? [:]
        return [object["message"]?.text, object["recovered_at_utc"]?.text,
                object["log_path"]?.text].compactMap { $0 }.joined(separator: " · ")
    }
    @objc private func serviceAction(_ sender: NSMenuItem) { guard let o = sender.representedObject as? [String:String], let action = o["action"], let id = o["id"] else { return }; if action == "stop" || action == "restart" { guard confirm(action == "stop" ? "停止服務？" : "重啟服務？") else { return } }; act(action, service: id) }
    @objc private func windowServiceAction(_ sender: NSButton) {
        let parts = (sender.identifier?.rawValue ?? "").split(separator: "|", maxSplits: 1).map(String.init)
        guard parts.count == 2 else { return }; let action = parts[0], id = parts[1]
        if action == "stop" || action == "restart" { guard confirm(action == "stop" ? "停止服務？" : "重啟服務？") else { return } }
        act(action, service: id)
    }
    @objc private func startAll() { act("start") }
    @objc private func stopAll() { if confirm("停止整套服務？") { act("stop") } }
    @objc private func restartAll() { if confirm("重啟整套服務？") { act("restart") } }
    @objc private func refreshNow() { refresh(force: true) }
    @objc private func openPanel() { NSWorkspace.shared.open(URL(string: "http://127.0.0.1:8801")!) }
    @objc private func showManagerWindow() {
        guard let window = managerWindow else { return }
        NSApp.activate(ignoringOtherApps: true); window.makeKeyAndOrderFront(nil)
        if let scroll = managerScroll, scroll.contentView.bounds.origin.y != 0 {
            scroll.contentView.scroll(to: NSPoint(x: 0, y: 0)); scroll.reflectScrolledClipView(scroll.contentView)
        }
    }
    @objc private func openLogs() { NSWorkspace.shared.open(URL(fileURLWithPath: root + "/.cache/service-manager/logs", isDirectory: true)) }
    @objc private func openUU() { NSWorkspace.shared.open(URL(fileURLWithPath: "/Applications/UURemote.app")); alert("UU 遠程入口", "UU 僅作遠程操作入口。Windows MT4 的映射或連線請依 UU 端設定管理。") }
    @objc private func quit() { NSApp.terminate(nil) }
    private func createManagerWindow() {
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 650, height: 600), styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        // This window is retained by Manager and reopened from the status menu.
        // Keep AppKit from releasing it when the user closes it.
        window.isReleasedWhenClosed = false
        window.title = "外匯系統管理"; window.minSize = NSSize(width: 560, height: 500); window.center()
        let scroll = NSScrollView(frame: window.contentView?.bounds ?? NSRect(x: 0, y: 0, width: 650, height: 500))
        scroll.hasVerticalScroller = true; scroll.drawsBackground = false; scroll.autoresizingMask = [.width, .height]
        let document = FlippedView(); document.translatesAutoresizingMaskIntoConstraints = false
        let stack = NSStackView(); stack.orientation = .vertical; stack.alignment = .leading; stack.distribution = .fill; stack.spacing = 12; stack.translatesAutoresizingMaskIntoConstraints = false
        document.addSubview(stack)
        // Attach the document to the scroll view before constraining their width anchors.
        scroll.documentView = document
        window.contentView = scroll
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: document.leadingAnchor, constant: 20), stack.trailingAnchor.constraint(equalTo: document.trailingAnchor, constant: -20),
            stack.topAnchor.constraint(equalTo: document.topAnchor, constant: 18), stack.bottomAnchor.constraint(equalTo: document.bottomAnchor, constant: -18),
            document.widthAnchor.constraint(equalTo: scroll.contentView.widthAnchor)
        ])
        managerWindow = window; managerStack = stack; managerScroll = scroll
        updateManagerWindow()
    }
    private func updateManagerWindow() {
        guard let stack = managerStack else { return }
        let oldY = managerScroll?.contentView.bounds.origin.y ?? 0
        stack.arrangedSubviews.forEach { stack.removeArrangedSubview($0); $0.removeFromSuperview() }
        let headline = NSTextField(labelWithString: statusError.map { "狀態異常：\($0)" } ?? "整體狀態：\(label(snapshot?.overall ?? "unknown"))")
        headline.font = .systemFont(ofSize: 18, weight: .bold); headline.textColor = tint(statusError == nil ? (snapshot?.overall ?? "unknown") : "error"); headline.alignment = .left; stack.addArrangedSubview(headline)
        if let operation { let progress = NSTextField(labelWithString: "正在執行：\(operation)"); progress.textColor = .systemBlue; stack.addArrangedSubview(progress) }
        if let recovery = snapshot?.recovery, recovery.object?["notice_needed"]?.text == "true" {
            let notice = NSTextField(wrappingLabelWithString: "恢復提醒：\(recoverySummary(recovery))")
            notice.textColor = .systemRed; notice.font = .systemFont(ofSize: 13, weight: .semibold)
            stack.addArrangedSubview(notice); notice.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
        }
        if let busy = snapshot?.busy, busy.state == "running" {
            let busyLabel = NSTextField(labelWithString: "忙碌提示：\(busy.action.map(localizedAction) ?? "操作中")")
            busyLabel.textColor = .secondaryLabelColor; stack.addArrangedSubview(busyLabel)
        }
        for service in snapshot?.services ?? [] {
            let row = NSStackView(); row.orientation = .horizontal; row.alignment = .centerY; row.distribution = .fill; row.spacing = 10
            let title = NSTextField(labelWithString: service.name)
            title.font = .systemFont(ofSize: 13, weight: .medium); title.lineBreakMode = .byTruncatingTail; title.alignment = .left
            row.addArrangedSubview(title); title.setContentHuggingPriority(.defaultLow, for: .horizontal); title.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
            let stateLabel = NSTextField(labelWithString: label(service.state)); stateLabel.font = .systemFont(ofSize: 12, weight: .semibold); stateLabel.textColor = tint(service.state); stateLabel.alignment = .left; row.addArrangedSubview(stateLabel)
            let spacer = NSView(); spacer.setContentHuggingPriority(.defaultLow, for: .horizontal); row.addArrangedSubview(spacer)
            for (caption, action) in [("啟動", "start"), ("重啟", "restart"), ("停止", "stop")] {
                let button = NSButton(title: caption, target: self, action: #selector(windowServiceAction(_:)))
                button.bezelStyle = .rounded; button.isEnabled = operation == nil; button.identifier = NSUserInterfaceItemIdentifier("\(action)|\(service.id)")
                row.addArrangedSubview(button)
            }
            row.heightAnchor.constraint(equalToConstant: 36).isActive = true
            stack.addArrangedSubview(row)
            row.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            let detail = [service.pid.map { "PID \($0)" }, service.detail,
                          service.last_success_utc.map { "最近成功 \($0)" },
                          service.success_meaning,
                          service.unmanaged_process.map { "注意：\($0)" },
                          service.error_summary.map { "錯誤 \($0)" }].compactMap { $0 }.joined(separator: " · ")
            if !detail.isEmpty {
                let detailLabel = NSTextField(labelWithString: detail); detailLabel.font = .systemFont(ofSize: 11); detailLabel.textColor = .secondaryLabelColor; detailLabel.alignment = .left
                stack.addArrangedSubview(detailLabel); detailLabel.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
        }
        if let cot = snapshot?.cot_report {
            let title = NSTextField(labelWithString: "COT 持倉報告"); title.font = .systemFont(ofSize: 14, weight: .semibold); stack.addArrangedSubview(title)
            let line = NSTextField(labelWithString: cotSummary(cot)); line.font = .systemFont(ofSize: 12); line.textColor = .secondaryLabelColor; line.lineBreakMode = .byWordWrapping
            stack.addArrangedSubview(line); line.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
        }
        if let pull = snapshot?.pull {
            let title = NSTextField(labelWithString: "資料拉取"); title.font = .systemFont(ofSize: 14, weight: .semibold); stack.addArrangedSubview(title)
            let line = NSTextField(labelWithString: pullSummary(pull)); line.font = .systemFont(ofSize: 12); line.textColor = .secondaryLabelColor; line.lineBreakMode = .byWordWrapping
            stack.addArrangedSubview(line); line.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
        }
        for batch in snapshot?.batches?.batches ?? [] {
            let r2 = batchSecondRoundSummary(batch.second_round).map { " · \($0)" } ?? ""
            let line = NSTextField(labelWithString: "批次 \(batch.id)：\(label(batch.state)) · \(batch.completed ?? 0)/\(batch.total ?? 0)\(r2) · \(batch.error_summary ?? batch.updated_at ?? "")")
            line.font = .systemFont(ofSize: 12); line.lineBreakMode = .byWordWrapping; stack.addArrangedSubview(line); line.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            let actions = NSStackView(); actions.orientation = .horizontal; actions.alignment = .centerY; actions.spacing = 8
            for (caption, action) in [("暫停", "pause"), ("續跑", "resume"), ("取消…", "cancel")] {
                let button = NSButton(title: caption, target: self, action: #selector(batchWindowAction(_:)))
                button.bezelStyle = .rounded; button.isEnabled = operation == nil
                button.identifier = NSUserInterfaceItemIdentifier("\(action)|\(batch.id)"); actions.addArrangedSubview(button)
            }
            stack.addArrangedSubview(actions)
        }
        if let deps = snapshot?.dependencies, !deps.isEmpty {
            let depHeader = NSTextField(labelWithString: "依賴狀態"); depHeader.font = .systemFont(ofSize: 14, weight: .semibold); stack.addArrangedSubview(depHeader)
            for dep in deps {
                let line = NSTextField(labelWithString: "\(dep.name)：\(label(dep.state)) · \(dep.detail ?? "")")
                line.font = .systemFont(ofSize: 12); line.textColor = tint(dep.state); line.lineBreakMode = .byTruncatingTail; line.alignment = .left
                stack.addArrangedSubview(line); line.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
        }
        let divider = NSBox(); divider.boxType = .separator; stack.addArrangedSubview(divider)
        let all = NSStackView(); all.orientation = .horizontal; all.alignment = .centerY; all.spacing = 8
        for (caption, selector) in [("啟動整套", #selector(startAll)), ("重啟整套…", #selector(restartAll)), ("停止整套…", #selector(stopAll))] {
            let b = NSButton(title: caption, target: self, action: selector); b.bezelStyle = .rounded; b.isEnabled = operation == nil; all.addArrangedSubview(b)
        }
        stack.addArrangedSubview(all)
        let links = NSStackView(); links.orientation = .horizontal; links.alignment = .centerY; links.spacing = 8
        for (caption, selector) in [(pullIsRunning ? "資料拉取進行中" : "開始資料拉取", #selector(requestPull)), ("打開管理面板", #selector(openPanel)), ("開啟日誌資料夾", #selector(openLogs)), ("刷新狀態", #selector(refreshNow))] {
            let b = NSButton(title: caption, target: self, action: selector); b.bezelStyle = .rounded
            b.isEnabled = operation == nil && (selector != #selector(requestPull) || !pullIsRunning)
            links.addArrangedSubview(b)
        }
        stack.addArrangedSubview(links)
        if let scroll = managerScroll {
            stack.layoutSubtreeIfNeeded(); scroll.layoutSubtreeIfNeeded()
            let maxY = max(0, documentHeight(scroll) - scroll.contentView.bounds.height)
            let y = min(max(0, oldY), maxY)
            scroll.contentView.scroll(to: NSPoint(x: 0, y: y)); scroll.reflectScrolledClipView(scroll.contentView)
        }
    }
    @objc private func batchWindowAction(_ sender: NSButton) {
        let parts = (sender.identifier?.rawValue ?? "").split(separator: "|", maxSplits: 1).map(String.init)
        guard parts.count == 2 else { return }
        batchAction(parts[0], id: parts[1])
    }
    private func documentHeight(_ scroll: NSScrollView) -> CGFloat { scroll.documentView?.frame.height ?? 0 }
#if UI_LAYOUT_TEST
    func runLayoutHarness() {
        let cotFixture = JSONValue.object([
            "poll": .object(["state": .string("success"), "last_success_utc": .string("2026-11-20T10:00:00Z")]),
            "sync": .object(["state": .string("error"), "last_success_utc": .string("2026-11-20T09:00:00Z"),
                             "error_summary": .string("worker unavailable")]),
            "latest_verified_release": .object([
                "report_date": .string("2026-11-10"), "updated_local_date": .string("2026-11-16"),
                "release_precision": .string("official_cftc_receipt_time"),
                "release_time_status": .string("發布時刻保守估計"),
                "receipt_time_utc": .string("2026-11-16T21:30:00Z"),
                "effective_availability_lower_bound_utc": .string("2026-11-16T21:30:00Z")]),
            "schedule": .object([
                "state": .string("current"),
                "events": .array([.object(["scheduled_release_date": .string("2026-11-23"),
                    "scheduled_time_local": .string("15:30 America/New_York")])]),
                "alert": .object(["state": .string("overdue"), "expected_report_date": .string("2026-11-17"),
                                  "action": .string("該期報表仍缺；檢查 COT poller")])])])
        let cotText = cotSummary(cotFixture)
        for expected in ["持倉日期 2026-11-10", "CFTC 頁面更新日 2026-11-16",
                         "本機收件 UTC 2026-11-16T21:30:00Z", "保守可用下界 UTC 2026-11-16T21:30:00Z",
                         "已超過 48 小時且報告缺失", "該期報表仍缺"] {
            guard cotText.contains(expected) else { fatalError("COT summary omitted fixture field: \(expected)") }
        }
        let pullFixture = JSONValue.object([
            "state": .string("completed_with_errors"), "error_summary": .string("fxcm_demo02: ambiguous"),
            "steps": .array([
                .object(["id": .string("fxcm_demo02"), "state": .string("ambiguous"),
                         "error_summary": .string("來源 ID 對應不明")]),
                .object(["id": .string("fxcm_real03"), "state": .string("success")]),
                .object(["id": .string("cot_poll"), "state": .string("partial"),
                         "result": .object(["error_summary": .string("有未核驗報告")])]),
                .object(["id": .string("home_sync"), "state": .string("success")])])])
        let pullText = pullSummary(pullFixture)
        for expected in ["FXCM Demo02 行情", "來源不明", "來源 ID 對應不明", "FXCM Real03 行情",
                         "CFTC 報告", "家裡同步", "有步驟失敗"] {
            guard pullText.contains(expected) else { fatalError("pull summary omitted fixture field: \(expected)") }
        }
        let actualPullStatus = JSONValue.object(["state": .string("running"), "cycle_id": .string("cycle-123"),
                                                  "steps": .array([])])
        let actualPullResponse = JSONValue.object(["accepted": .bool(true), "state": .string("running"),
            "cycle_id": .string("cycle-123"), "status": actualPullStatus])
        let accepted = parsePullResponse(actualPullResponse)
        guard accepted.accepted, accepted.status?.object?["cycle_id"]?.text == "cycle-123" else {
            fatalError("native pull acceptance response was not parsed")
        }
        let rejected = parsePullResponse(.object(["ok": .bool(false), "message": .string("server busy")]))
        guard !rejected.accepted, rejected.message == "server busy" else {
            fatalError("native pull server message was not preserved")
        }
        let r2 = JSONValue.object(["eligible": .number(5), "tracked": .number(3), "state": .string("tracking"),
                                   "state_counts": .object(["not_yet_qualified": .number(2), "complete": .number(1)])])
        guard let r2Text = batchSecondRoundSummary(r2),
              r2Text.contains("第二輪追蹤 3/5") && r2Text.contains("尚未取得資格 2") else {
            fatalError("second-round batch summary was not rendered")
        }
        createManagerWindow()
        let firstServices = [
            Service(id: "console", name: "分析控制台", state: "ready", detail: "HTTP 就緒", pid: 101),
            Service(id: "bridge", name: "MT4 橋接接收端", state: "running", detail: "端口就緒", pid: 102),
            Service(id: "shadow", name: "影子賬本", state: "stopped", detail: "未運行", pid: nil),
            Service(id: "relay-demo", name: "Demo SSH 行情轉接", state: "ready", detail: "連線正常", pid: 104),
            Service(id: "relay-office", name: "Office SSH 轉接", state: "uncertain", detail: "遠端待確認", pid: nil)
        ]
        snapshot = Snapshot(ok: true, message: "layout fixture", overall: "degraded", services: firstServices, busy: nil,
                            dependencies: [Dependency(id: "remote-cancel-uncertain", name: "遠端取消確認", state: "uncertain", detail: "測試說明")])
        updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded()
        showManagerWindow()
        rebuildMenu(force: true)
        // Exercise the same close/reopen lifecycle as the status menu action.
        // Repeat to catch any accidental release after a subsequent close.
        for _ in 0..<2 {
            guard let window = managerWindow, window.isVisible else {
                fatalError("management window was not visible before close")
            }
            guard !window.isReleasedWhenClosed else {
                fatalError("management window is configured to release when closed")
            }
            window.performClose(nil)
            guard managerWindow === window, !window.isVisible else {
                fatalError("management window was released or remained visible after close")
            }
            guard let item = menu.item(withTitle: "管理視窗…"), let action = item.action,
                  NSApp.sendAction(action, to: item.target, from: item) else {
                fatalError("management window menu action could not be dispatched")
            }
            guard managerWindow === window, window.isVisible else {
                fatalError("management window did not reopen")
            }
        }
        print("management window close/reopen: 2 runs passed")
        snapshot = Snapshot(ok: true, message: "layout refresh fixture", overall: "ready",
            services: firstServices.map { Service(id: $0.id, name: $0.name, state: "ready", detail: "refresh detail", pid: $0.pid) },
            busy: Busy(state: "running", action: "restart"), dependencies: [], cot_report: cotFixture,
            pull: pullFixture, batches: BatchListing(batches: [Batch(id: "main:001", state: "second_round_tracking",
                completed: 12, total: 20, updated_at: nil, error_summary: nil, control: nil, active: nil, second_round: r2)]))
        updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded()
    }
#endif
    private func localizedAction(_ s: String) -> String { ["start":"啟動", "stop":"停止", "restart":"重啟"].first { $0.key == s }?.value ?? s }
    private func label(_ s: String) -> String { ["ready":"正常", "degraded":"部分異常", "running":"運行中（遠端待確認）", "uncertain":"待確認", "stopped":"已停止", "healthy":"正常", "unmanaged":"未託管", "error":"異常", "starting":"啟動中", "stopping":"停止中", "busy":"忙碌", "unknown":"未知", "available":"可用", "unavailable":"不可用", "idle":"閒置"].first { $0.key == s.lowercased() }?.value ?? s }
    private func short(_ s: String) -> String { ["ready":"正常", "degraded":"異常", "running":"運行", "healthy":"正常", "stopped":"停止", "error":"異常", "unknown":"未知", "checking":"檢查中"].first { $0.key == s.lowercased() }?.value ?? "未知" }
    private func icon(_ s: String) -> String { ["ready":"checkmark.circle.fill", "degraded":"exclamationmark.circle.fill", "error":"exclamationmark.circle.fill", "stopped":"circle.dashed", "running":"arrow.triangle.2.circlepath.circle.fill", "unknown":"questionmark.circle", "checking":"arrow.triangle.2.circlepath"].first { $0.key == s.lowercased() }?.value ?? "questionmark.circle" }
    private func tint(_ s: String) -> NSColor { ["ready":NSColor.systemGreen, "degraded":NSColor.systemRed, "error":NSColor.systemRed, "stopped":NSColor.secondaryLabelColor, "running":NSColor.systemBlue, "unknown":NSColor.systemOrange, "checking":NSColor.secondaryLabelColor].first { $0.key == s.lowercased() }?.value ?? .systemOrange }
    private func updateStatusItem(title: String, overall: String) { guard let button = statusItem?.button else { return }; button.title = title; button.image = NSImage(systemSymbolName: icon(overall), accessibilityDescription: "外匯系統狀態"); button.imagePosition = .imageLeading; button.contentTintColor = tint(overall) }
}
extension String { var nonEmpty: String? { isEmpty ? nil : self } }
#if !UI_LAYOUT_TEST
@main
struct SystemManagerApp {
    private static var retainedDelegate: Manager?
    static func main() {
        if ServiceHost.runServiceIfRequested() { return }
        let app = NSApplication.shared
        retainedDelegate = Manager()
        app.delegate = retainedDelegate
        app.run()
    }
}
#endif
