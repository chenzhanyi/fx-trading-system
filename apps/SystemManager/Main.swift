import AppKit
import Foundation
import WebKit

struct Service: Decodable, Equatable {
    var id: String; var name: String; var state: String; var detail: String?; var pid: Int?
    var last_success_utc: String? = nil; var error_summary: String? = nil
    var success_meaning: String? = nil; var unmanaged_process: String? = nil
}
struct Dependency: Decodable, Equatable { var id: String; var name: String; var state: String; var detail: String? }
struct Busy: Decodable, Equatable { var state: String?; var action: String?; var services: [String]?; var description: String?; var message: String? }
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
    var version: String? = nil; var stale: Bool? = nil; var available_actions: [String]? = nil
    var control_reason: String? = nil; var control_receipt: JSONValue? = nil
    var second_round: JSONValue? = nil
    var manifest_sha256: String? = nil; var batch_number: Int? = nil; var session_generation: Int? = nil
    var row_id: String? = nil; var round: String? = nil
}
struct BatchListing: Decodable, Equatable { var batches: [Batch] = []; var error_summary: String? = nil }
struct DigestService: Decodable, Equatable {
    var id: String; var name: String?; var state: String?; var status_level: String?; var status_label: String?; var status_color: String?; var status_detail: String?; var detail: String?; var recent_at_local: String?
}
struct DigestPullStep: Decodable, Equatable { var id: String?; var name: String?; var state: String?; var level: String?; var label: String?; var color: String?; var outcome: String?; var detail: String?; var started_at_utc: String?; var finished_at_utc: String? }
struct DigestPull: Decodable, Equatable { var state: String?; var level: String?; var label: String?; var color: String?; var detail: String?; var finished_at_utc: String?; var completion_label: String?; var last_success_utc: String?; var steps: [DigestPullStep]? }
struct DigestCOT: Decodable, Equatable { var level: String?; var label: String?; var color: String?; var detail: String?; var latest_report_date: String?; var expected_report_date: String?; var next_release_date: String?; var expected_release_at_sg: String?; var alert_state: String? }
struct DigestBatch: Decodable, Equatable { var id: String; var kind: String?; var state: String?; var status_level: String?; var status_label: String?; var status_color: String?; var status_detail: String?; var short_name: String?; var phase_label: String?; var pause_reason_label: String?; var batch_number: Int?; var batch_count: Int?; var completed: Int?; var total: Int?; var phase: String?; var round: String?; var error_summary: String? }
struct ManagerDigest: Decodable, Equatable { var level: String?; var label: String?; var color: String?; var detail: String?; var services: [DigestService]?; var pull: DigestPull?; var cot: DigestCOT?; var batches: [DigestBatch]? }
struct Snapshot: Decodable, Equatable {
    var ok: Bool; var message: String?; var overall: String?; var services: [Service] = []; var busy: Busy?; var dependencies: [Dependency] = []
    var cot_report: JSONValue? = nil; var pull: JSONValue? = nil; var batches: BatchListing? = nil; var recovery: JSONValue? = nil
    var overall_level: String? = nil; var overall_label: String? = nil; var overall_color: String? = nil; var manager_digest: ManagerDigest? = nil
    var panel_url: String? = nil
}
private final class FlippedView: NSView { override var isFlipped: Bool { true } }
private final class BatchActionButton: NSButton { var batchName: String? }

final class Manager: NSObject, NSApplicationDelegate, NSMenuDelegate, WKUIDelegate, WKNavigationDelegate {
    enum ConfirmAction: String { case start, restart, stop, pull, pause, resume, cancel }
    enum ConfirmTarget: Equatable { case service(String), allServices, batch(String, shortName: String?), pull }
    private let root = Bundle.main.object(forInfoDictionaryKey: "FXProjectRoot") as? String ?? ""
    // 服務列表一律照 system_manager 回報的 services 顯示（App 不自帶清單）；這裡只是佈局測試要求「生產快照必須有」的服務。
    // 舊 Mac 網關和下單 MT4 僅於手動回退時出現，不列為必有。
    private let ids = ["console", "bridge", "shadow", "relay-demo", "relay-office", "edge-pull-office", "cot-poll", "cot-sync",
                       "genflow", "research", "portfolio-risk", "fxnext-live"]
    private var statusItem: NSStatusItem!
    private var snapshot: Snapshot?
    private var operation: String?
    private var pollInFlight = false
    private var forceRefreshQueued = false
#if UI_LAYOUT_TEST
    private var harnessOverviewRunner: ((@escaping (Result<CLIOutput, Error>) -> Void) -> Void)?
    var harnessExternalOpener: ((URL, @escaping (Bool, String?) -> Void) -> Void)?
#endif
    private var overviewGeneration = 0
    private var acceptedGeneration = 0
    private var snapshotObservedAt: Date?
    private var batchRefreshAfter: [String: Int] = [:]
    private var lastMenuSnapshot: Snapshot?
    private var lastMenuError: String?
    private var lastMenuOperation: String?
    private var timer: Timer?
    private var menu = NSMenu()
    private var menuIsOpen = false
    private var statusError: String?
    private var managerWindow: NSWindow?
    private var panelWindow: NSWindow?
    private var panelWebView: WKWebView?
    private var panelOrigin: String?
    private var panelURL: URL?
    private var configuredPanelURL: URL?
    private var panelLoadFailed = false
    private var managerStack: NSStackView?
    private var managerScroll: NSScrollView?
    private var expandedServiceDetails = Set<String>()
    private var expandedSectionDetails = Set<String>()
    private var managerCardViews: [String: NSView] = [:]
    private var linkFeedback: String?
    private var linkFallbackURL: URL?
    private var expandedDependencyDetails = Set<String>()
    private var linkAttempt = 0

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.font = NSFont.systemFont(ofSize: 12, weight: .medium)
        statusItem.button?.target = self; statusItem.button?.action = #selector(showMenu)
        menu.delegate = self
        updateStatusItem(title: "FX · 等待中", overall: "waiting")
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
#if UI_LAYOUT_TEST
        guard !root.isEmpty || harnessOverviewRunner != nil else { return }
#else
        guard !root.isEmpty else { return }
#endif
        if pollInFlight { if force { forceRefreshQueued = true }; return }
        pollInFlight = true
        overviewGeneration += 1
        let requestGeneration = overviewGeneration
        runOverviewCLI { [weak self] result in
            guard let self else { return }; self.pollInFlight = false
            switch result {
            case .success(let output):
                if !output.timedOut, let decoded = try? JSONDecoder().decode(Snapshot.self, from: output.stdout),
                   self.acceptOverview(decoded, generation: requestGeneration) {
                    let pendingCount = self.batchRefreshAfter.count
                    if decoded.ok, decoded.batches?.error_summary == nil, decoded.batches != nil {
                        self.batchRefreshAfter = self.batchRefreshAfter.filter { _, generation in generation > requestGeneration }
                    }
                    self.rebuildMenu(force: pendingCount != self.batchRefreshAfter.count || !self.batchRefreshAfter.isEmpty)
                } else if self.shouldAcceptOverview(generation: requestGeneration) {
                    self.statusError = "狀態回應逾時或無法辨識"; self.rebuildMenu(force: false)
                }
            case .failure(let error):
                if self.shouldAcceptOverview(generation: requestGeneration) { self.statusError = error.localizedDescription; self.rebuildMenu(force: false) }
            }
            if self.consumeQueuedForceRefresh() {
                self.refresh(force: true)
            }
        }
    }
    private func runOverviewCLI(completion: @escaping (Result<CLIOutput, Error>) -> Void) {
#if UI_LAYOUT_TEST
        if let harnessOverviewRunner { harnessOverviewRunner(completion); return }
#endif
        runCLI(["overview"], timeout: 20, completion: completion)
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
        guard mutationsAvailable else { return }
        if action == "pull", pullIsRunning { return }
        operation = service.map { "\(localizedAction(action))：\($0)" } ?? localizedAction(action); rebuildMenu(force: true)
        var args = [action]; if let service { args.append(service) } else if ["start", "stop", "restart"].contains(action) { args.append("all") }
        let timeout: TimeInterval = action == "pull" ? 20 : (service == nil && (action == "restart" || action == "stop") ? 500 : (service != nil && (action == "restart" || action == "stop") ? 120 : 150))
        runCLI(args, timeout: timeout) { [weak self] result in
            guard let self else { return }; self.operation = nil; self.invalidateInFlightOverview(); self.refresh(force: true)
            switch result {
            case .success(let output):
                if action == "pull" {
                    guard let decoded = try? JSONDecoder().decode(JSONValue.self, from: output.stdout),
                          let object = decoded.object else {
                        let stderr = String(data: output.stderr, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines)
                        self.alert("資料拉取未開始", stderr?.nonEmpty ?? "管理器回傳無法辨識的結果。")
                        return
                    }
                    let parsed = parsePullResponse(decoded)
                    if parsed.accepted, let pull = parsed.status {
                        if var current = self.snapshot {
                            current.pull = pull
                            if var digest = current.manager_digest { digest.pull = nil; current.manager_digest = digest }
                            self.snapshot = current
                        }
                        else { self.snapshot = Snapshot(ok: true, message: nil, overall: "unknown",
                            services: [], busy: nil, dependencies: [], pull: pull) }
                        self.statusError = nil
                        self.snapshotObservedAt = Date()
                        self.rebuildMenu(force: true)
                        return
                    }
                    let message = parsed.message ?? object["message"]?.text ?? object["error"]?.text ?? "管理器未接受資料拉取。"
                    self.alert("資料拉取未開始", message)
                    return
                }
                if let res = try? JSONDecoder().decode(Snapshot.self, from: output.stdout) {
                    if res.ok || !res.services.isEmpty {
                        if action == "pull" { self.snapshot = res }
                        else if var current = self.snapshot {
                            current.services = res.services
                            current.overall = res.overall; current.overall_level = res.overall_level
                            current.overall_label = res.overall_label; current.overall_color = res.overall_color
                            current.busy = res.busy; current.dependencies = res.dependencies
                            if var digest = current.manager_digest { digest.services = nil; digest.level = res.manager_digest?.level; digest.label = res.manager_digest?.label; digest.color = res.manager_digest?.color; digest.detail = res.manager_digest?.detail; current.manager_digest = digest }
                            self.snapshot = current
                        } else { self.snapshot = res }
                        self.snapshotObservedAt = Date()
                    }
                    self.statusError = res.ok ? nil : (res.message ?? "管理器回報失敗")
                    self.rebuildMenu(force: true)
                    if !res.ok { self.alert("操作未完成", res.message ?? "管理器回報失敗") } else if let message = res.message { self.alert("操作完成", message) }
                }
                else { let stderr = String(data: output.stderr, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines); self.alert("操作未完成", stderr?.nonEmpty ?? "管理器回傳無法辨識的結果。") }
            case .failure(let error): self.alert("操作失敗", error.localizedDescription)
            }
            self.rebuildMenu(force: true)
        }
    }
    private func batchAction(_ action: String, id: String, version: String, requestID: String? = nil, identity: String? = nil, shortName: String? = nil, offlineConfirmed: Bool = false) {
        guard mutationsAvailable else { return }
        guard let typed = ConfirmAction(rawValue: action) else { return }
        guard batchRefreshAfter[id] == nil else { return }
        guard confirm(action: typed, target: .batch(id, shortName: shortName), state: snapshot?.batches?.batches.first(where: { $0.id == id }).map { label($0.state) }, offlineConfirmed: offlineConfirmed) else { return }
        guard mutationsAvailable, batchRefreshAfter[id] == nil else { return }
        operation = "批次\(localizedAction(action))：\(id)"; rebuildMenu(force: true)
        var args = ["batch", action, id, "--version", version]
        if let requestID { args += ["--request-id", requestID] }
        if let identity, !identity.isEmpty { args += ["--identity", identity] }
        if action == "pause" { args.append("--offline-confirm") }
        runCLI(args, timeout: 20) { [weak self] result in
            guard let self else { return }; self.operation = nil; self.invalidateInFlightOverview()
            self.batchRefreshAfter[id] = self.overviewGeneration + 1
            self.refresh(force: true)
            switch result {
            case .success(let output):
                self.applyBatchResponse(output.stdout, id: id)
                self.rebuildMenu(force: true)
                if let value = try? JSONDecoder().decode(JSONValue.self, from: output.stdout),
                   let message = value.object?["message"]?.text, value.object?["ok"]?.text == "false" {
                    let receipt = value.object?["receipt"]?.object ?? [:]
                    let completed = (receipt["completed_steps"]?.array ?? []).compactMap(\.text).map(self.batchStepLabel).joined(separator: "、")
                    let pending = (receipt["pending_steps"]?.array ?? []).compactMap(\.text).map(self.batchStepLabel).joined(separator: "、")
                    let failed = receipt["failed_step"]?.text.map(self.batchStepLabel) ?? "—"
                    self.alert("批次操作未完成", "\(message)\n已完成：\(completed.isEmpty ? "無" : completed)\n失敗步驟：\(failed)\n待處理：\(pending.isEmpty ? "無" : pending)")
                }
            case .failure(let error): self.alert("批次操作失敗", error.localizedDescription)
            }
            self.rebuildMenu(force: true)
        }
    }
    private var pullIsRunning: Bool { snapshot?.pull?.object?["state"]?.text == "running" }
    private var backendBusy: Bool { snapshot?.busy?.state == "running" }
    private var mutationsAvailable: Bool { operation == nil && !backendBusy }
    private func shouldAcceptOverview(generation: Int) -> Bool { generation >= acceptedGeneration }
    private func invalidateInFlightOverview() { acceptedGeneration = max(acceptedGeneration, overviewGeneration + 1) }
    @discardableResult private func acceptOverview(_ value: Snapshot, generation: Int) -> Bool {
        guard shouldAcceptOverview(generation: generation) else { return false }
        acceptedGeneration = generation; snapshot = value; snapshotObservedAt = Date()
        statusError = value.ok ? nil : (value.message ?? "管理器回報異常")
        return true
    }
    private func consumeQueuedForceRefresh() -> Bool {
        guard forceRefreshQueued else { return false }
        forceRefreshQueued = false
        return true
    }
    private func receiptShouldReplace(old: JSONValue?, new: JSONValue) -> Bool {
        guard let oldObject = old?.object, let newObject = new.object else { return true }
        let oldID = oldObject["request_id"]?.text, newID = newObject["request_id"]?.text
        if oldID != newID { return true }
        let rank: (String?) -> Int = { state in
            switch state { case "complete": return 2
            case "partial": return 1
            case "pending", "running": return 0
            default: return 0 }
        }
        let oldRank = rank(oldObject["state"]?.text), newRank = rank(newObject["state"]?.text)
        if newRank != oldRank { return newRank > oldRank }
        let oldTime = oldObject["requested_at"]?.text
        let newTime = newObject["requested_at"]?.text
        if let oldTime, let newTime, oldTime != newTime { return newTime > oldTime }
        let oldGeneration = oldObject["session_generation"]?.text.flatMap(Int.init) ?? oldObject["generation_target"]?.text.flatMap(Int.init) ?? 0
        let newGeneration = newObject["session_generation"]?.text.flatMap(Int.init) ?? newObject["generation_target"]?.text.flatMap(Int.init) ?? 0
        if oldGeneration != newGeneration { return newGeneration >= oldGeneration }
        return newRank >= oldRank
    }
    private func applyBatchResponse(_ data: Data, id: String) {
        guard var current = snapshot,
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        var listing = current.batches ?? BatchListing()
        let rowObject = (object["batch"] as? [String: Any]) ?? (object["result"] as? [String: Any]) ?? ((object["id"] as? String) == id ? object : nil)
        let previousReceipt = listing.batches.first(where: { $0.id == id })?.control_receipt
        if let rowObject, let rowData = try? JSONSerialization.data(withJSONObject: rowObject),
           let row = try? JSONDecoder().decode(Batch.self, from: rowData), row.id == id,
           let index = listing.batches.firstIndex(where: { $0.id == id }) {
            var updatedRow = row
            if let previousReceipt {
                if let incoming = row.control_receipt, !receiptShouldReplace(old: previousReceipt, new: incoming) { updatedRow.control_receipt = previousReceipt }
                else if row.control_receipt == nil { updatedRow.control_receipt = previousReceipt }
            }
            listing.batches[index] = updatedRow
        }
        if let receiptObject = object["receipt"], let receiptData = try? JSONSerialization.data(withJSONObject: receiptObject),
           let receipt = try? JSONDecoder().decode(JSONValue.self, from: receiptData), receipt.object != nil,
           let index = listing.batches.firstIndex(where: { $0.id == id }) {
            let oldReceipt = listing.batches[index].control_receipt
            if receiptShouldReplace(old: oldReceipt, new: receipt) {
                var merged = receipt.object ?? [:]
                if let old = oldReceipt?.object, old["request_id"]?.text == merged["request_id"]?.text {
                    for key in ["requested_at", "session_generation", "generation_target", "requested_version", "action"] where merged[key] == nil {
                        merged[key] = old[key]
                    }
                    if ["pending", "partial"].contains(merged["state"]?.text ?? "") {
                        for key in ["retry_eligible", "pending_steps"] where merged[key] == nil { merged[key] = old[key] }
                    }
                }
                listing.batches[index].control_receipt = .object(merged)
            }
        }
        if let digest = current.manager_digest, let rows = digest.batches {
            var updated = digest; updated.batches = rows.filter { $0.id != id }; current.manager_digest = updated
        }
        current.batches = listing; snapshot = current; snapshotObservedAt = Date()
    }
    private func parsePullResponse(_ value: JSONValue) -> (accepted: Bool, status: JSONValue?, message: String?) {
        let object = value.object ?? [:]
        if object["accepted"]?.text == "true" {
            return (true, object["status"] ?? value, nil)
        }
        return (false, nil, object["message"]?.text ?? object["error"]?.text)
    }
    @objc private func requestPull() { guard mutationsAvailable, confirm(action: .pull, target: .pull), mutationsAvailable else { return }; act("pull") }
    private func alert(_ title: String, _ text: String) {
        let a = NSAlert(); a.messageText = title; a.informativeText = text; a.alertStyle = .warning; a.addButton(withTitle: "好"); a.runModal()
    }
    private func confirmationCopy(action: ConfirmAction, target: ConfirmTarget, state: String? = nil, observedAt: Date? = nil, offlineConfirmed: Bool = false) -> (title: String, detail: String) {
        let targetName: String
        switch target { case .service(let id): targetName = snapshot?.services.first(where: { $0.id == id }).map(shortServiceName) ?? id
        case .allServices: targetName = "全部常駐服務"; case .batch(let id, let shortName): targetName = "批次 \(shortName ?? id)"; case .pull: targetName = "行情與 COT" }
        let current = state ?? (targetServiceState(target) ?? "未知")
        let time = (observedAt ?? snapshotObservedAt).map { "\n畫面狀態時間：\(DateFormatter.localizedString(from: $0, dateStyle: .medium, timeStyle: .short))" } ?? "\n畫面尚無可用狀態時間。"
        let verb: String
        switch action { case .start: verb = "啟動"; case .restart: verb = "重啟"; case .stop: verb = "停止"; case .pull: verb = "開始拉取"; case .pause: verb = "暫停"; case .resume: verb = "續跑"; case .cancel: verb = "取消" }
        var impacts = ""
        func effect(_ serviceName: String) -> String {
            switch action {
            case .start: return "啟動\(serviceName)。"
            case .restart: return "停止並重新啟動\(serviceName)。"
            case .stop: return "停止\(serviceName)。"
            default: return "操作\(serviceName)。"
            }
        }
        switch target {
        case .allServices:
            if action == .start { impacts = "依服務順序啟動設定中已啟用的常駐服務。" }
            else if action == .stop { impacts = "先關閉新工作入場並等待安全排空，再停止並持久停用設定中的服務及已安裝或載入的受管理服務。" }
            else { impacts = "先關閉新工作入場，再等待進行中的工作安全排空，然後依服務順序重啟設定中已啟用的常駐服務。" }
        case .service("console"):
            if action == .start { impacts = "啟動分析控制台並恢復其工作入口。" }
            else if snapshot?.services.contains(where: { $0.id == "research" && $0.state == "ready" }) == true {
                impacts = effect("分析控制台") + "研究派工與策略生成服務會繼續運行。"
            } else { impacts = "研究派工尚未就緒時，先關閉新工作入場，等待安全排空，再\(action == .stop ? "停止" : "重啟")分析控制台。執行中的生成步驟由策略生成與收件服務接續。" }
        case .service("research"):
            impacts = action == .start ? "啟動研究派工，核實並接續已保存的作業。" : "等待執行中的研究工作與遠端取消確認完成，保留排隊作業。"
        case .service("genflow"):
            if action == .start { impacts = "啟動策略生成與收件，讀取已保存的進度。" }
            else if action == .stop { impacts = "停止策略生成與收件。執行中的生成步驟會中斷，收件計畫進度會保留。" }
            else { impacts = "重啟策略生成與收件。執行中的生成步驟會中斷，服務重新啟動後會讀取已保存的進度。" }
        case .service("bridge"):
            impacts = action == .start ? "啟動 MT4 接收端，開始接收行情；不會排空控制台工作。" : action == .stop ? "停止 MT4 接收端，暫停行情接收；不會排空控制台工作。" : "重啟 MT4 接收端，行情接收會短暫中斷；不會排空控制台工作。"
        case .service("shadow"):
            impacts = action == .start ? "啟動影子賬本並依目前閘門狀態恢復服務。" : action == .stop ? "先關閉專屬入場閘門並等待寫入排空；停止成功後釋放該閘門。" : "重啟影子賬本；停止階段會等待寫入排空，重啟成功後釋放專屬入場閘門。"
        case .service("relay-demo"):
            impacts = action == .start ? "啟動 Demo02 行情轉接。" : action == .stop ? "停止 Demo02 行情轉接，Demo 行情會中斷。" : "重啟 Demo02 行情轉接，Demo 行情會短暫中斷。"
        case .service("relay-office"):
            impacts = action == .start ? "啟動 Real03 行情轉接。" : action == .stop ? "停止 Real03 行情轉接，Real 行情會中斷。" : "重啟 Real03 行情轉接，Real 行情會短暫中斷。"
        case .service("edge-pull-office"):
            impacts = action == .start ? "啟動 Real03 工作站回傳；與 Real03 行情轉接互斥，轉接運行中會拒絕啟動。" : action == .stop ? "停止 Real03 工作站回傳；工作站寄件匣照常累積，下次啟動從游標接著補拉，交易不受影響。" : "重啟 Real03 工作站回傳；重啟後從游標接著補拉。"
        case .service("cot-poll"):
            impacts = action == .start ? "啟動 CFTC 持倉報告自動輪詢。" : action == .stop ? "停止 CFTC 持倉報告自動輪詢。" : "重啟 CFTC 持倉報告自動輪詢。"
        case .service("cot-sync"):
            impacts = action == .start ? "啟動家裡 COT 自動同步。" : action == .stop ? "停止家裡 COT 自動同步。" : "重啟家裡 COT 自動同步。"
        case .service("portfolio-risk"):
            impacts = action == .start ? "啟動組合模擬帳戶巡檢。" : action == .stop ? "停止組合模擬帳戶巡檢，暫時無法調整人工護欄。" : "重啟組合模擬風控，從帳本接續巡檢。"
        case .service("fxnext-live"):
            impacts = action == .start ? "啟動 fx-next 目標持倉單（只記不送，不下任何單）。" : action == .stop ? "停止 fx-next 目標持倉單；重啟後從最後一份目標接著補記。" : "重啟 fx-next 目標持倉單；重啟後從最後一份目標接著補記。"
        case .service("order-gateway"):
            impacts = action == .start ? "啟動下單網關（只許 Demo 帳戶；總開關預設關＝只算不送）。" : action == .stop ? "停止下單網關；下單 EA 取不到新指令，已有倉位的止損止盈仍在券商端生效。" : "重啟下單網關；重啟後先對賬再接受目標。"
        case .service("mt4-order-demo"):
            impacts = action == .start ? "經 SSH 在 Demo 工作站拉起無介面下單 MT4（不影響原有 MT4 與只讀行情 EA）。" : action == .stop ? "結束 Demo 工作站上的無介面下單 MT4；已有倉位的止損止盈仍在券商端生效。" : "重啟 Demo 工作站上的無介面下單 MT4。"
        case .service(let id): impacts = effect(id)
        case .batch: impacts = ""
        case .pull: impacts = "啟動行情與 COT 同步；若已有拉取 cycle，管理器會回報已在執行。"
        }
        if action == .cancel { impacts = "取消不可復原；已完成的步驟不會回退。" }
        if action == .pause && offlineConfirmed { impacts += "\n控制台已確認離線；會先比對本機版本、計劃身分與可用動作再暫停。" }
        if action == .pause && !offlineConfirmed { impacts += "\n控制台可用時先在線核對批次版本；若確認離線，會先比對本機版本、計劃身分與可用動作再暫停。" }
        if action == .resume { impacts += "續跑會依批次目前狀態繼續未完成步驟。" }
        return ("確認\(verb)：\(targetName)", "目前狀態：\(current)\n\(impacts)\(time)")
    }
    private func targetServiceState(_ target: ConfirmTarget) -> String? {
        if case .service(let id) = target { return snapshot?.services.first(where: { $0.id == id }).map { label($0.state) } }
        if case .batch(let id, _) = target { return snapshot?.batches?.batches.first(where: { $0.id == id }).map { label($0.state) } }
        if case .pull = target { return snapshot?.manager_digest?.pull?.label ?? snapshot?.pull?.object?["state"]?.text.map(label) ?? "未知" }
        if case .allServices = target { return snapshot?.overall_label ?? snapshot?.overall.map(label) }
        return nil
    }
    private func confirm(action: ConfirmAction, target: ConfirmTarget, state: String? = nil, offlineConfirmed: Bool = false) -> Bool {
        let copy = confirmationCopy(action: action, target: target, state: state, offlineConfirmed: offlineConfirmed)
        let a = NSAlert(); a.messageText = copy.title
        a.informativeText = copy.detail
        a.alertStyle = .warning; a.addButton(withTitle: "繼續"); a.addButton(withTitle: "取消"); return a.runModal() == .alertFirstButtonReturn
    }
    private func rebuildMenu(force: Bool) {
        menu.autoenablesItems = false
        let s = snapshot
        if !force && s == lastMenuSnapshot && statusError == lastMenuError && operation == lastMenuOperation { return }
        lastMenuSnapshot = s; lastMenuError = statusError; lastMenuOperation = operation
        let overall = s?.overall ?? "unknown"
        let level = statusError == nil ? (s?.overall_level ?? s?.manager_digest?.level ?? overall) : "failure"
        updateStatusItem(title: statusError.map { _ in "FX · 故障" } ?? "FX · \(short(s?.overall_label ?? s?.manager_digest?.label ?? overall))", overall: level)
        updateManagerWindow()
        guard !menuIsOpen else { return }
        menu.removeAllItems()
        let digest = s?.manager_digest
        let summaryText = statusError == nil ? "整體：\(menuText(s?.overall_label ?? digest?.label ?? label(overall), limit: 15))" : "整體：故障"
        let summary = NSMenuItem(title: summaryText, action: nil, keyEquivalent: "")
        let summaryColor = statusError == nil ? (digest?.color.map(digestTint) ?? digest?.level.map(digestTint) ?? tint(level)) : tint("error")
        summary.attributedTitle = NSAttributedString(string: summaryText, attributes: [.foregroundColor: summaryColor])
        let statusDetails = NSMenu()
        if let operation { addDisabled("目前操作：\(displayOperation(operation))", to: statusDetails) }
        if let statusError { addDisabled("狀態檢查失敗：\(statusError)", to: statusDetails) }
            if let busy = s?.busy, busy.state == "running" { addDisabled(busy.description ?? busy.message ?? "共用作業：\(localizedAction(busy.action ?? "共用工作"))進行中", to: statusDetails) }
            if !batchRefreshAfter.isEmpty { addDisabled("批次操作後狀態尚未確認，請刷新", to: statusDetails) }
        if !statusDetails.items.isEmpty { summary.submenu = statusDetails }
        menu.addItem(summary)
        for service in (s?.services ?? []) {
            let digestService = digest?.services?.first { $0.id == service.id }
            let serviceStateLabel = digestService?.status_label ?? menuState(service.state)
            let serviceTitle = "\(menuText(shortServiceName(service), limit: 16)) · \(menuText(serviceStateLabel, limit: 9))"
            let sub = NSMenu(); sub.autoenablesItems = false; let parent = NSMenuItem(title: serviceTitle, action: nil, keyEquivalent: "")
            parent.attributedTitle = NSAttributedString(string: serviceTitle, attributes: [.foregroundColor: digestService?.status_color.map(digestTint) ?? tint(digestService?.status_level ?? service.state)])
            let infoText = [digestService?.status_detail ?? digestService?.detail ?? service.detail, service.success_meaning,
                            service.last_success_utc.map { "最近成功：\(localDisplayDate($0))" },
                            service.unmanaged_process.map { "注意：\($0)" },
                            service.error_summary.map { "錯誤：\($0)" }].compactMap { $0 }
            for text in infoText {
                let info = NSMenuItem(title: menuText(text, limit: 55), action: nil, keyEquivalent: "")
                info.isEnabled = false; sub.addItem(info)
            }
            if !infoText.isEmpty { sub.addItem(.separator()) }
            for (title, action) in [("啟動", "start"), ("重啟", "restart"), ("停止", "stop")] { let item = NSMenuItem(title: title, action: #selector(serviceAction(_:)), keyEquivalent: ""); item.target = self; item.representedObject = ["action": action, "id": service.id]; item.isEnabled = mutationsAvailable; sub.addItem(item) }
            if service.id == "order-gateway" {
                sub.addItem(.separator())
                // 加重（全停、全平）與解除分開放，全平再單獨隔開，免得手滑點到相鄰項目
                for (index, (title, selector)) in [("暫停所有新風險…", #selector(gatewayHalt)), ("解除全停／熔斷…", #selector(gatewayRecover)),
                                                   ("全部平倉…", #selector(gatewayCloseAll))].enumerated() {
                    if index == 2 { sub.addItem(.separator()) }
                    let item = NSMenuItem(title: title, action: selector, keyEquivalent: ""); item.target = self; item.isEnabled = mutationsAvailable; sub.addItem(item)
                }
            }
            parent.submenu = sub; menu.addItem(parent)
        }
        menu.addItem(.separator())
        let pullItem = NSMenuItem(title: pullIsRunning ? "資料拉取進行中" : "更新行情與 COT…", action: #selector(requestPull), keyEquivalent: "")
        pullItem.target = self; pullItem.isEnabled = mutationsAvailable && !pullIsRunning; menu.addItem(pullItem)
        if let cot = s?.cot_report { addCOTMenu(cot) }
        if let recovery = s?.recovery, (recovery.object?["notice_needed"]?.text == "true") {
            let recoveryItem = NSMenuItem(title: "恢復提醒", action: nil, keyEquivalent: "")
            let details = NSMenu(); addDisabled(recoverySummary(recovery), to: details); recoveryItem.submenu = details; menu.addItem(recoveryItem)
        }
        let batches = s?.batches?.batches ?? []
        if !batches.isEmpty {
            let batchMenu = NSMenu()
            let runningCount = batches.filter { ["running", "active"].contains($0.state) }.count
            let queuedCount = batches.filter { ["queued", "pending"].contains($0.state) }.count
            let pausedCount = batches.filter { $0.state == "paused" }.count
            let otherCount = max(0, batches.count - runningCount - queuedCount - pausedCount)
            var counts = ["執行中 \(runningCount)", "排隊 \(queuedCount)", "暫停 \(pausedCount)"]
            if otherCount > 0 { counts.append("其他 \(otherCount)") }
            let batchParent = NSMenuItem(title: menuText("批次：" + counts.joined(separator: " · "), limit: 30), action: nil, keyEquivalent: "")
            for (index, batch) in batches.enumerated() {
            let digestBatch = digest?.batches?.first { $0.id == batch.id }
            let number = digestBatch?.batch_number.map(String.init) ?? String(index + 1)
            let batchName = digestBatch?.short_name ?? (digestBatch?.kind == "cot" ? "COT 批次 \(number)" : "主批次 \(number)")
            let batchState = batchDisplayState(batch, digestBatch)
            let batchTitle = menuText("\(batchName) · \(batchState)", limit: 30)
            let parent = NSMenuItem(title: batchTitle, action: nil, keyEquivalent: "")
            parent.attributedTitle = NSAttributedString(string: batchTitle, attributes: [.foregroundColor: digestBatch?.status_color.map(digestTint) ?? tint(digestBatch?.status_level ?? batch.state)])
            let sub = NSMenu(); sub.autoenablesItems = false
            let detail: String
            if let error = batch.error_summary { detail = error }
            else if let reason = digestBatch?.pause_reason_label { detail = "暫停原因：\(reason)" }
            else if let status = digestBatch?.status_detail { detail = batchDetailText(status, id: batch.id) }
            else if let updated = batch.updated_at { detail = "更新：\(localDisplayDate(updated))" }
            else { detail = "批次進度" }
            sub.addItem(NSMenuItem(title: menuText(detail, limit: 55), action: nil, keyEquivalent: "")); sub.items.last?.isEnabled = false
            addDisabled("進度：\(batch.completed ?? 0)/\(batch.total ?? 0)", to: sub)
            if batchRefreshAfter[batch.id] != nil { addDisabled("操作已送出，等待刷新狀態", to: sub) }
            if batch.stale == true || (batch.available_actions ?? []).isEmpty {
                addDisabled(batch.control_reason ?? "批次目前不可操作。", to: sub)
            }
            if let receipt = batch.control_receipt?.object {
                addDisabled(batchControlReceiptSummary(.object(receipt)), to: sub)
                if ["pending", "partial"].contains(receipt["state"]?.text ?? ""), receipt["retry_eligible"]?.text == "true",
                   batch.stale != true, batch.control?["available"]?.text != "false",
                   !(receipt["pending_steps"]?.array ?? []).isEmpty,
                   let requestID = receipt["request_id"]?.text,
                   let action = receipt["action"]?.text,
                   let version = receipt["requested_version"]?.text {
                    let retry = NSMenuItem(title: "續做未完成步驟", action: #selector(batchMenuAction(_:)), keyEquivalent: "")
                    retry.target = self; retry.representedObject = ["action": action, "id": batch.id,
                        "version": version, "request_id": requestID, "short_name": batchName]
                    retry.isEnabled = mutationsAvailable && batchRefreshAfter[batch.id] == nil; sub.addItem(retry)
                }
            }
            if let r2 = batchSecondRoundSummary(batch.second_round) { addDisabled(r2, to: sub) }
            if let phase = digestBatch?.phase_label, !phase.isEmpty { addDisabled("階段：\(phase)", to: sub) }
            for (title, action) in [("暫停", "pause"), ("續跑", "resume"), ("取消…", "cancel")] where (batch.available_actions ?? []).contains(action) && batch.stale != true && batch.control?["available"]?.text != "false" {
                let item = NSMenuItem(title: title, action: #selector(batchMenuAction(_:)), keyEquivalent: "")
                item.target = self; item.representedObject = ["action": action, "id": batch.id, "version": batch.version ?? "", "identity": batchIdentity(batch), "short_name": batchName]
                item.isEnabled = mutationsAvailable && batchRefreshAfter[batch.id] == nil; sub.addItem(item)
            }
            parent.submenu = sub; batchMenu.addItem(parent)
            }
            batchParent.submenu = batchMenu; menu.addItem(batchParent)
        }
        if let pull = s?.pull { addPullMenu(pull) }
        if let dependencies = s?.dependencies, !dependencies.isEmpty {
            let depMenu = NSMenu(); let depParent = NSMenuItem(title: "依賴狀態", action: nil, keyEquivalent: "")
            for dep in dependencies {
                let fullDetail = dep.detail ?? "無補充資訊"
                let detailMenu = NSMenu(); let detail = NSMenuItem(title: menuText(fullDetail, limit: 55), action: nil, keyEquivalent: ""); detail.isEnabled = false; detail.toolTip = fullDetail; detailMenu.addItem(detail)
                let item = NSMenuItem(title: "\(menuText(dep.name, limit: 15)) · \(menuState(dep.state))", action: nil, keyEquivalent: ""); item.submenu = detailMenu; depMenu.addItem(item)
            }
            depParent.submenu = depMenu; menu.addItem(depParent)
        }
        menu.addItem(.separator())
        add("啟動整套", #selector(startAll)); add("重啟整套…", #selector(restartAll)); add("停止整套…", #selector(stopAll))
        menu.addItem(.separator()); add("管理視窗…", #selector(showManagerWindow)); add("打開管理面板", #selector(openPanel)); add("開啟日誌資料夾", #selector(openLogs)); add("打開 UU 遠程", #selector(openUU)); add("刷新狀態", #selector(refreshNow)); menu.addItem(.separator())
        add("退出管理工具（不停止後台服務）", #selector(quit))
    }
    private func add(_ title: String, _ action: Selector) { let item = NSMenuItem(title: title, action: action, keyEquivalent: ""); item.target = self; item.isEnabled = mutationsAvailable || action == #selector(refreshNow) || action == #selector(showManagerWindow) || action == #selector(openPanel) || action == #selector(openLogs) || action == #selector(openUU) || action == #selector(quit); menu.addItem(item) }
    @objc private func batchMenuAction(_ sender: NSMenuItem) {
        guard let data = sender.representedObject as? [String: String], let action = data["action"], let id = data["id"], let version = data["version"], !version.isEmpty else { return }
        batchAction(action, id: id, version: version, requestID: data["request_id"], identity: data["identity"], shortName: data["short_name"])
    }
    private func addCOTMenu(_ value: JSONValue) {
        let root = value.object ?? [:]
        let digestCOT = snapshot?.manager_digest?.cot
        let heading = cotHeading(digestCOT)
        let parent = NSMenuItem(title: heading, action: nil, keyEquivalent: "")
        parent.attributedTitle = NSAttributedString(string: parent.title, attributes: [.foregroundColor: digestCOT?.color.map(digestTint) ?? digestCOT?.level.map(digestTint) ?? tint("normal")])
        let sub = NSMenu()
        addDisabled(heading, to: sub)
        addDisabled(cotSummary(value), to: sub)
        let poll = root["poll"]?.object ?? [:]
        let completionLabel = snapshot?.manager_digest?.pull?.completion_label
        if let completionLabel {
            addDisabled(completionLabel, to: sub)
        } else if let pollSuccess = poll["last_success_utc"]?.text {
            addDisabled("CFTC 同步最近成功：\(localDisplayDate(pollSuccess))", to: sub)
        } else {
            addDisabled("上次拉取：尚無紀錄", to: sub)
        }
        let details = [poll["error_summary"]?.text.map { "CFTC 同步原因：\($0)" },
                       root["sync"]?.object?["last_success_utc"]?.text.map { "家裡同步：\(localDisplayDate($0))" },
                       root["sync"]?.object?["error_summary"]?.text.map { "家裡同步原因：\($0)" },
                       root["latest_verified_release"]?.object?["updated_local_date"]?.text.map { "CFTC 頁面更新日：\($0)" },
                       root["latest_verified_release"]?.object?["release_time_status"]?.text.map { "發布時刻證據：\($0)" },
                       root["schedule"]?.object?["alert"]?.object?["action"]?.text].compactMap { $0 }
        if !details.isEmpty {
            sub.addItem(.separator())
            for detail in details { addDisabled(menuText(detail, limit: 55), to: sub) }
        }
        parent.submenu = sub; menu.addItem(parent)
    }
    private func addPullMenu(_ value: JSONValue) {
        let root = value.object ?? [:]
        let digestPull = snapshot?.manager_digest?.pull
        let rawState = root["state"]?.text ?? "unknown"
        let title: String
        if rawState == "running" || rawState == "already_running" {
            title = "資料拉取進行中"
        } else if let completionLabel = digestPull?.completion_label {
            title = completionLabel
        } else if digestPull?.finished_at_utc != nil {
            title = "上次拉取：\(localDisplayDate(digestPull?.finished_at_utc ?? ""))"
        } else {
            title = "上次拉取：尚無成功紀錄"
        }
        let parent = NSMenuItem(title: menuText(title, limit: 42), action: nil, keyEquivalent: "")
        parent.attributedTitle = NSAttributedString(string: parent.title, attributes: [.foregroundColor: digestPull?.color.map(digestTint) ?? digestPull?.level.map(digestTint) ?? tint(rawState)])
        let sub = NSMenu()
        if let detail = digestPull?.detail, !detail.isEmpty { addDisabled(menuText(detail, limit: 55), to: sub) }
        if let steps = digestPull?.steps {
            for step in steps {
                let names = ["fxcm_demo02":"FXCM Demo02 行情", "fxcm_real03":"FXCM Real03 行情", "cot_poll":"CFTC 報告", "home_sync":"家裡同步"]
                let name = step.id.flatMap { names[$0] } ?? step.name ?? "其他來源"
                let status = step.label ?? step.outcome ?? localizedState(step.state ?? "unknown")
                addDisabled("\(name)：\(status)", to: sub)
                if let detail = step.detail, !detail.isEmpty { addDisabled("  \(detail)", to: sub) }
            }
        } else {
            for item in root["steps"]?.array ?? [] {
                guard let row = item.object else { continue }
                let names = ["fxcm_demo02":"FXCM Demo02 行情", "fxcm_real03":"FXCM Real03 行情", "cot_poll":"CFTC 報告", "home_sync":"家裡同步"]
                let id = row["id"]?.text ?? ""
                let state = localizedState(row["state"]?.text ?? "unknown")
                addDisabled("\(names[id] ?? "其他來源")：\(state)", to: sub)
                let result = row["result"]?.object ?? [:]
                if let reason = row["error_summary"]?.text ?? result["error_summary"]?.text ?? result["reason"]?.text ?? result["detail"]?.text {
                    addDisabled("  \(menuText(reason, limit: 48))", to: sub)
                }
            }
        }
        if digestPull == nil, let error = root["error_summary"]?.text { addDisabled("摘要：\(menuText(error, limit: 48))", to: sub) }
        if sub.items.isEmpty { addDisabled("沒有步驟詳情", to: sub) }
        parent.submenu = sub; menu.addItem(parent)
    }
    private func addDisabled(_ title: String, to menu: NSMenu) {
        let item = NSMenuItem(title: menuText(title, limit: 58), action: nil, keyEquivalent: "")
        item.isEnabled = false; menu.addItem(item)
    }
    private func shortDate(_ value: String?) -> String? {
        guard let value else { return nil }
        let parts = value.split(separator: "-")
        guard parts.count == 3, let month = Int(parts[1]), let day = Int(parts[2]) else { return value }
        return String(format: "%02d/%02d", month, day)
    }
    private func cotHeading(_ digest: DigestCOT?) -> String {
        let latest = shortDate(digest?.latest_report_date) ?? "待確認"
        let expected = digest?.expected_release_at_sg
        let next: String
        if let expected {
            let dateText = shortDate(String(expected.prefix(10))) ?? "待確認"
            let fields = expected.split(separator: " ")
            let timeText = fields.count >= 2 ? String(fields[1].prefix(5)) : "待確認"
            next = "\(dateText) \(timeText)"
        } else { next = "待確認" }
        return "COT：最新持倉 \(latest) · 下一份預計 \(next)"
    }
    private func relativeAge(_ raw: String) -> String {
        guard let date = isoDate(raw) else { return "時間待確認" }
        let formatter = RelativeDateTimeFormatter(); formatter.locale = Locale(identifier: "zh_Hant_SG"); formatter.unitsStyle = .short
        var text = formatter.localizedString(for: date, relativeTo: Date())
        if let end = text.range(of: "^\\d+", options: .regularExpression)?.upperBound, end < text.endIndex, !text[end].isWhitespace { text.insert(" ", at: end) }
        return text
    }
    private func localDisplayDate(_ value: String) -> String {
        let date = isoDate(value)
        guard let date else { return menuText(value, limit: 22) }
        let formatter = DateFormatter(); formatter.locale = Locale(identifier: "en_SG")
        formatter.timeZone = TimeZone(identifier: "Asia/Singapore"); formatter.dateFormat = "MM/dd HH:mm"
        return formatter.string(from: date) + " (SG)"
    }
    private func isoDate(_ value: String?) -> Date? {
        guard let value else { return nil }
        let iso = ISO8601DateFormatter(); iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return iso.date(from: value) ?? ISO8601DateFormatter().date(from: value)
    }
    private func menuText(_ value: String, limit: Int) -> String {
        let compact = value.replacingOccurrences(of: "\n", with: " ").trimmingCharacters(in: .whitespacesAndNewlines)
        let effectiveLimit = max(1, limit)
        let characterLimited = compact.count > effectiveLimit
            ? String(compact.prefix(max(0, effectiveLimit - 1))) + "…" : compact
        let font = NSFont.menuFont(ofSize: 0)
        func width(_ text: String) -> CGFloat {
            (text as NSString).size(withAttributes: [.font: font]).width
        }
        let widthLimit: CGFloat = 440
        guard width(characterLimited) > widthLimit else { return characterLimited }
        var result = characterLimited
        while !result.isEmpty && width(result) > widthLimit {
            result = String(result.dropLast())
        }
        if result != characterLimited, !result.hasSuffix("…") {
            while !result.isEmpty && width(result + "…") > widthLimit { result = String(result.dropLast()) }
            result += "…"
        }
        return result
    }
    private func displayOperation(_ raw: String) -> String {
        if raw.hasPrefix("批次") { return "批次工作處理中" }
        let parts = raw.split(separator: "：", maxSplits: 1).map(String.init)
        guard parts.count == 2 else { return menuText(raw, limit: 24) }
        let serviceName = snapshot?.services.first { $0.id == parts[1] }.map(shortServiceName) ?? "服務"
        return "\(parts[0])：\(serviceName)"
    }
    private func shortServiceName(_ service: Service) -> String {
        ["console":"控制台", "bridge":"MT4 接收端", "shadow":"影子賬本",
         "relay-demo":"Demo02 行情轉接", "relay-office":"Real03 行情轉接", "edge-pull-office":"Real03 工作站回傳",
         "cot-poll":"COT 持倉報告", "cot-sync":"COT 家裡同步", "genflow":"策略生成與收件", "research":"研究派工",
         "portfolio-risk":"組合模擬風控", "fxnext-live":"fx-next 目標單",
         "order-gateway":"Mac 下單網關", "mt4-order-demo":"Demo 下單 MT4"][service.id] ?? menuText(service.name, limit: 16)
    }
    private func batchDisplayState(_ batch: Batch, _ digestBatch: DigestBatch?) -> String {
        if batch.state == "paused" {
            let reason = digestBatch?.pause_reason_label ?? ""
            return reason.isEmpty ? "已暫停" : "已暫停（\(reason)）"
        }
        if ["queued", "pending"].contains(batch.state) { return "排隊中" }
        return digestBatch?.status_label ?? menuState(batch.state)
    }
    private func batchIdentity(_ batch: Batch) -> String {
        var value: [String: Any] = [:]
        if let x = batch.manifest_sha256 { value["manifest_sha256"] = x }
        if let x = batch.batch_number { value["batch_number"] = x }
        if let x = batch.session_generation { value["session_generation"] = x }
        if let x = batch.row_id { value["row_id"] = x }
        if let x = batch.round { value["round"] = x }
        if let x = batch.active?["plan_id"]?.text { value["plan_id"] = x }
        guard !value.isEmpty, let data = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]),
              let text = String(data: data, encoding: .utf8) else { return "" }
        return text
    }
    private func batchDetailText(_ detail: String, id: String) -> String {
        var clean = detail
        if clean.hasPrefix(id + ":") { clean = String(clean.dropFirst(id.count + 1)).trimmingCharacters(in: .whitespaces) }
        return clean
    }
    private func menuState(_ state: String) -> String {
        let value = label(state)
        if ["running", "ready", "healthy", "stopped", "degraded", "error", "starting", "stopping", "uncertain", "unknown", "busy", "idle", "available", "unavailable"].contains(state.lowercased()) {
            return menuText(value, limit: 9)
        }
        return menuText(localizedState(state), limit: 9)
    }
    private func shortBatchID(_ id: String) -> String {
        let last = id.split(separator: ":").last.map(String.init) ?? id
        return menuText(last, limit: 10)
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
    private func batchStepLabel(_ value: String) -> String {
        ["control_marker": "批次旗標", "native_pause": "暫停原生計劃",
         "native_resume": "續跑原生計劃", "native_cancel": "取消原生計劃", "save_generation": "保存控制世代"][value] ?? value
    }
    private func batchControlReceiptSummary(_ value: JSONValue) -> String {
        let receipt = value.object ?? [:]
        let done = (receipt["completed_steps"]?.array ?? []).compactMap(\.text).map(batchStepLabel).joined(separator: "、")
        let pending = (receipt["pending_steps"]?.array ?? []).compactMap(\.text).map(batchStepLabel).joined(separator: "、")
        let failed = receipt["failed_step"]?.text.map(batchStepLabel) ?? "—"
        return "控制收條：已完成 \(done.isEmpty ? "無" : done)；失敗步驟：\(failed)；待處理：\(pending.isEmpty ? "無" : pending)"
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
    // 下單網關：全停新風險與全部平倉（只寫網關控制檔，由運行中的網關記帳本並執行；設計草案第十節）
    private func gatewayCLI(_ args: [String], completion: @escaping ([String: JSONValue]?) -> Void) {
        runCLI(args, timeout: 20) { [weak self] result in
            guard let self else { return }
            switch result {
            case .success(let output): completion((try? JSONDecoder().decode(JSONValue.self, from: output.stdout))?.object)
            case .failure(let error): self.alert("操作失敗", error.localizedDescription); completion(nil)
            }
        }
    }
    @objc private func gatewayHalt() {
        guard mutationsAvailable else { return }
        let a = NSAlert(); a.messageText = "確認：暫停所有新風險"
        a.informativeText = "所有策略（真倉與紙上）停止新增風險：不開新倉、不加倉、不掛新單、不放寬止損。\n減倉照常：平倉、部分平倉、撤單、收緊止損仍會送出。\n記入網關帳本，網關重啟後仍在；恢復用同一選單的「解除全停／熔斷…」。"
        a.alertStyle = .warning; a.addButton(withTitle: "暫停新風險"); a.addButton(withTitle: "取消")
        guard a.runModal() == .alertFirstButtonReturn, mutationsAvailable else { return }
        gatewayCLI(["gateway", "halt"]) { [weak self] obj in
            guard let self, let obj else { return }
            self.alert(obj["ok"]?.text == "true" ? "已送出：暫停所有新風險" : "暫停新風險未完成", obj["message"]?.text ?? "管理器回傳無法辨識的結果。")
            self.refresh(force: true)
        }
    }
    @objc private func gatewayRecover() {
        guard mutationsAvailable else { return }
        gatewayCLI(["gateway", "recovery-options"]) { [weak self] obj in
            guard let self, let obj else { return }
            let options = (obj["options"]?.array ?? []).compactMap(\.object)
            let notes = (obj["notes"]?.array ?? []).compactMap(\.text)
            guard obj["ok"]?.text == "true", !options.isEmpty else {
                self.alert(obj["ok"]?.text == "true" ? "沒有需要解除的項目" : "無法列出可解除的項目",
                           ([obj["message"]?.text ?? "管理器回傳無法辨識的結果。"] + notes).joined(separator: "\n")); return
            }
            let a = NSAlert(); a.messageText = "解除全停／熔斷"
            a.informativeText = "選一項並寫下原因（記入網關帳本）。解除後該範圍恢復新增風險，網關下一輪處理；回撤全停要等收到 EA 淨值。"
                + (notes.isEmpty ? "" : "\n" + notes.joined(separator: "\n"))
            let popup = NSPopUpButton(frame: NSRect(x: 0, y: 30, width: 440, height: 26), pullsDown: false)
            for option in options { popup.addItem(withTitle: self.menuText(option["label"]?.text ?? "未命名項目", limit: 70)) }
            let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 440, height: 24))
            field.placeholderString = "原因（解除全停或熔斷必填；解凍可留空）"
            let box = NSView(frame: NSRect(x: 0, y: 0, width: 440, height: 58)); box.addSubview(popup); box.addSubview(field)
            a.accessoryView = box; a.window.initialFirstResponder = field
            a.alertStyle = .warning; a.addButton(withTitle: "解除"); a.addButton(withTitle: "取消")
            guard a.runModal() == .alertFirstButtonReturn, self.mutationsAvailable else { return }
            let picked = options[max(0, popup.indexOfSelectedItem)]
            let reason = field.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
            let strategy = picked["strategy"]?.text
            let args: [String]
            if picked["kind"]?.text == "unfreeze", let strategy { args = ["gateway", "unfreeze", "--", strategy] }
            else {
                guard !reason.isEmpty else { self.alert("未送出", "解除全停或熔斷必須寫原因。"); return }
                args = ["gateway", "resume", "--", reason] + (strategy.map { [$0] } ?? [])
            }
            self.gatewayCLI(args) { [weak self] obj in
                guard let self, let obj else { return }
                self.alert(obj["ok"]?.text == "true" ? "已送出解除請求" : "解除未送出", obj["message"]?.text ?? "管理器回傳無法辨識的結果。")
                self.refresh(force: true)
            }
        }
    }
    @objc private func gatewayCloseAll() {
        guard mutationsAvailable else { return }
        let first = NSAlert(); first.messageText = "全部平倉（第一步）"
        first.informativeText = "只平掉系統下的單：帶已登記策略 magic 的持倉全平、掛單全撤；紙上策略只平紙上帳。\n人手單（magic 0）與孤兒單（不明 magic）不會動。\n同時全停新風險，之後要用「解除全停／熔斷…」才恢復；總開關關時只記下將平的票據、不送出。\n按「下一步」取得確認碼（60 秒內有效），之後還要再按一次確認。"
        first.alertStyle = .critical; first.addButton(withTitle: "下一步"); first.addButton(withTitle: "取消")
        guard first.runModal() == .alertFirstButtonReturn, mutationsAvailable else { return }
        gatewayCLI(["gateway", "close-all-request"]) { [weak self] obj in
            guard let self else { return }
            guard let obj, obj["ok"]?.text == "true", let code = obj["code"]?.text else {
                self.alert("全部平倉未開始", obj?["message"]?.text ?? "管理器回傳無法辨識的結果。"); return
            }
            let second = NSAlert(); second.messageText = "再次確認：全部平倉"
            second.informativeText = "確認碼 \(code)（\(obj["expires_local"]?.text ?? "60 秒內") 前有效）。\n確認後網關逐張平掉系統票據、撤掉系統掛單；人手單與孤兒單不動。\n同時全停新風險，直到用「解除全停／熔斷…」恢復。"
            second.alertStyle = .critical; second.addButton(withTitle: "確認全部平倉"); second.addButton(withTitle: "取消")
            guard second.runModal() == .alertFirstButtonReturn, self.mutationsAvailable else { return }
            self.gatewayCLI(["gateway", "close-all-confirm", code]) { [weak self] obj in
                guard let self else { return }
                if obj?["ok"]?.text == "true" {
                    self.alert("全部平倉已受理", obj?["message"]?.text ?? "管理器回傳無法辨識的結果。")
                } else {
                    // 命令列只等幾秒；確認碼在有效期內網關仍可能收到並執行，所以這裡不能說「未執行」
                    self.alert("全部平倉尚未確認", (obj?["message"]?.text ?? "管理器回傳無法辨識的結果。")
                        + "\n\n網關若仍在運行，確認碼在有效期（60 秒）內仍可能執行；請看選單列狀態或網關狀態確認是否已進入全部平倉，不要假設沒有執行。")
                }
                self.refresh(force: true)
            }
        }
    }
    @objc private func serviceAction(_ sender: NSMenuItem) { guard mutationsAvailable, let o = sender.representedObject as? [String:String], let action = o["action"], let id = o["id"], let typed = ConfirmAction(rawValue: action), confirm(action: typed, target: .service(id)), mutationsAvailable else { return }; act(action, service: id) }
    @objc private func windowServiceAction(_ sender: NSButton) {
        let parts = (sender.identifier?.rawValue ?? "").split(separator: "|", maxSplits: 1).map(String.init)
        guard mutationsAvailable, parts.count == 2 else { return }; let action = parts[0], id = parts[1]
        guard let typed = ConfirmAction(rawValue: action), confirm(action: typed, target: .service(id)), mutationsAvailable else { return }
        act(action, service: id)
    }
    @objc private func startAll() { if mutationsAvailable, confirm(action: .start, target: .allServices), mutationsAvailable { act("start") } }
    @objc private func stopAll() { if mutationsAvailable, confirm(action: .stop, target: .allServices), mutationsAvailable { act("stop") } }
    @objc private func restartAll() { if mutationsAvailable, confirm(action: .restart, target: .allServices), mutationsAvailable { act("restart") } }
    @objc private func refreshNow() { refresh(force: true) }
    @objc private func openPanel() {
        guard let raw = snapshot?.panel_url, let url = URL(string: raw), ["http", "https"].contains(url.scheme?.lowercased() ?? ""), url.host == "127.0.0.1" else {
            linkFeedback = "管理面板網址尚未取得；請刷新狀態。控制台停止時，面板目前也無法連線。"; showManagerWindow(); updateManagerWindow(); refresh(force: true); return
        }
        let console = snapshot?.services.first(where: { $0.id == "console" })
        let consoleState = console?.state.lowercased()
        if ["stopped", "missing", "disabled"].contains(consoleState ?? "") {
            let stateLabel = snapshot?.manager_digest?.services?.first(where: { $0.id == "console" })?.status_label ?? console.map { label($0.state) } ?? "未知"
            linkFeedback = "控制台目前狀態為「\(stateLabel)」；已配置網址 \(raw)，開啟失敗時請先確認控制台服務。"
        } else if let console, consoleState == "starting", let detail = console.detail, !detail.isEmpty {
            let stateLabel = label(console.state)
            linkFeedback = "控制台目前狀態為「\(stateLabel)」：\(detail)；已配置網址 \(raw)。"
        } else { linkFeedback = nil }
        linkFallbackURL = nil
        updateManagerWindow()
        showPanel(url)
    }
    @objc private func showManagerWindow() {
        guard let window = managerWindow else { return }
        NSApp.activate(ignoringOtherApps: true); window.makeKeyAndOrderFront(nil)
        if let scroll = managerScroll, scroll.contentView.bounds.origin.y != 0 {
            scroll.contentView.scroll(to: NSPoint(x: 0, y: 0)); scroll.reflectScrolledClipView(scroll.contentView)
        }
    }
    @objc private func openLogs() { openLocalURL(URL(fileURLWithPath: root + "/.cache/service-manager/logs", isDirectory: true), label: "日誌資料夾") }
    @objc private func openUU() { openLocalURL(URL(fileURLWithPath: "/Applications/UURemote.app"), label: "UU 遠程") }
    @objc private func copyPanelURL() {
        guard let url = linkFallbackURL else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(url.absoluteString, forType: .string)
        linkFeedback = "管理面板網址已複製：\(url.absoluteString)"
        updateManagerWindow()
    }
    private func showPanel(_ url: URL) {
        guard let scheme = url.scheme?.lowercased(), ["http", "https"].contains(scheme),
              let host = url.host?.lowercased(), ["127.0.0.1", "localhost", "::1"].contains(host) else {
            linkFeedback = "管理面板網址不是受信任的本機服務網址。"; showManagerWindow(); updateManagerWindow(); return
        }
        panelURL = url
        panelOrigin = "\(scheme)://\(url.host ?? ""):\(url.port ?? (scheme == "https" ? 443 : 80))"
        if panelWindow == nil {
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1100, height: 760), styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
            window.title = "分析控制台"; window.minSize = NSSize(width: 700, height: 480); window.isReleasedWhenClosed = false; window.center()
            let root = NSView()
            let browser = NSButton(title: "在預設瀏覽器開啟", target: self, action: #selector(openPanelInBrowser))
            browser.bezelStyle = .rounded; browser.translatesAutoresizingMaskIntoConstraints = false
            let retry = NSButton(title: "重新載入", target: self, action: #selector(reloadPanel))
            retry.bezelStyle = .rounded; retry.translatesAutoresizingMaskIntoConstraints = false
            let webView = WKWebView(frame: .zero); webView.translatesAutoresizingMaskIntoConstraints = false
            webView.uiDelegate = self; webView.navigationDelegate = self
            root.addSubview(browser); root.addSubview(retry); root.addSubview(webView)
            NSLayoutConstraint.activate([
                browser.topAnchor.constraint(equalTo: root.topAnchor, constant: 8), browser.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -10),
                retry.centerYAnchor.constraint(equalTo: browser.centerYAnchor), retry.trailingAnchor.constraint(equalTo: browser.leadingAnchor, constant: -8),
                webView.topAnchor.constraint(equalTo: browser.bottomAnchor, constant: 8), webView.leadingAnchor.constraint(equalTo: root.leadingAnchor), webView.trailingAnchor.constraint(equalTo: root.trailingAnchor), webView.bottomAnchor.constraint(equalTo: root.bottomAnchor)
            ])
            window.contentView = root; panelWindow = window; panelWebView = webView
        }
        panelWindow?.title = "分析控制台 — \(url.host ?? "本機")"
        if configuredPanelURL?.absoluteString != url.absoluteString {
            configuredPanelURL = url; panelLoadFailed = false
            panelWebView?.load(URLRequest(url: url))
        } else if panelLoadFailed {
            panelLoadFailed = false; panelWebView?.load(URLRequest(url: url))
        }
        NSApp.activate(ignoringOtherApps: true); panelWindow?.makeKeyAndOrderFront(nil)
    }
    @objc private func reloadPanel() { guard let url = panelURL else { return }; panelLoadFailed = false; panelWebView?.load(URLRequest(url: url)) }
    @objc private func openPanelInBrowser() { if let url = panelWebView?.url ?? panelURL { openExternal(url, label: "管理面板") } }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { panelLoadFailed = true }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { panelLoadFailed = true }
    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url, let origin = panelOrigin, url.isFileURL == false else { decisionHandler(.cancel); return }
        let candidate = "\(url.scheme?.lowercased() ?? "")://\(url.host?.lowercased() ?? ""):\(url.port ?? ((url.scheme == "https") ? 443 : 80))"
        if candidate == origin { decisionHandler(.allow) } else { decisionHandler(.cancel) }
    }
    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert(); alert.messageText = message; alert.addButton(withTitle: "好")
        alert.beginSheetModal(for: panelWindow!) { _ in completionHandler() }
    }
    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert(); alert.messageText = message; alert.addButton(withTitle: "確定"); alert.addButton(withTitle: "取消")
        alert.beginSheetModal(for: panelWindow!) { response in completionHandler(response == .alertFirstButtonReturn) }
    }
    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String, defaultText: String?, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (String?) -> Void) {
        let alert = NSAlert(); alert.messageText = prompt; alert.addButton(withTitle: "確定"); alert.addButton(withTitle: "取消")
        let input = NSTextField(string: defaultText ?? ""); input.frame = NSRect(x: 0, y: 0, width: 280, height: 24); alert.accessoryView = input
        alert.beginSheetModal(for: panelWindow!) { response in completionHandler(response == .alertFirstButtonReturn ? input.stringValue : nil) }
    }
    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel(); panel.canChooseFiles = !parameters.allowsDirectories; panel.canChooseDirectories = parameters.allowsDirectories
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.beginSheetModal(for: panelWindow!) { response in completionHandler(response == .OK ? panel.urls : nil) }
    }
    private func openLocalURL(_ url: URL, label: String) {
        linkFeedback = label == "UU 遠程" ? "UU 僅作遠程操作入口；Windows MT4 的映射或連線請依 UU 端設定管理。" : nil
        openExternal(url, label: label)
    }
    private func openExternal(_ url: URL, label: String) {
        linkAttempt += 1; let attempt = linkAttempt
        let completion: (Bool, String?) -> Void = { [weak self] success, reason in
            let apply = {
                guard let self, self.linkAttempt == attempt else { return }
                if !success {
                    let location = url.isFileURL ? url.path : url.absoluteString
                    self.linkFeedback = "無法打開\(label)（\(location)）：\(reason ?? "檔案或 App 不存在，或系統拒絕開啟")"
                    self.linkFallbackURL = url.scheme == "http" || url.scheme == "https" ? url : nil
                    self.showManagerWindow()
                }
                self.updateManagerWindow()
            }
            if Thread.isMainThread { apply() } else { DispatchQueue.main.async(execute: apply) }
        }
#if UI_LAYOUT_TEST
        if let harnessExternalOpener { harnessExternalOpener(url, completion); return }
#endif
        NSWorkspace.shared.open(url, configuration: NSWorkspace.OpenConfiguration()) { app, error in
            completion(app != nil, error?.localizedDescription)
        }
    }
    @objc private func toggleDependencyDetails(_ sender: NSButton) {
        guard let id = sender.identifier?.rawValue else { return }
        if expandedDependencyDetails.contains(id) { expandedDependencyDetails.remove(id) } else { expandedDependencyDetails.insert(id) }
        updateManagerWindow()
    }
    @objc private func quit() { NSApp.terminate(nil) }
    private func createManagerWindow() {
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 900, height: 700), styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        // This window is retained by Manager and reopened from the status menu.
        // Keep AppKit from releasing it when the user closes it.
        window.isReleasedWhenClosed = false
        window.title = "外匯系統管理"; window.minSize = NSSize(width: 740, height: 500); window.center()
        let scroll = NSScrollView(frame: window.contentView?.bounds ?? NSRect(x: 0, y: 0, width: 650, height: 500))
        scroll.hasVerticalScroller = true; scroll.drawsBackground = false; scroll.autoresizingMask = [.width, .height]
        let host = NSView(frame: window.contentView?.bounds ?? NSRect(x: 0, y: 0, width: 650, height: 500))
        host.autoresizingMask = [.width, .height]; host.addSubview(scroll)
        let document = FlippedView(); document.translatesAutoresizingMaskIntoConstraints = false
        let stack = NSStackView(); stack.orientation = .vertical; stack.alignment = .leading; stack.distribution = .fill; stack.spacing = 12; stack.translatesAutoresizingMaskIntoConstraints = false
        stack.setContentHuggingPriority(.defaultLow, for: .horizontal); stack.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        document.addSubview(stack)
        // Attach the document to the scroll view before constraining their width anchors.
        scroll.documentView = document
        window.contentView = host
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
        let oldHeight = managerScroll?.contentView.bounds.height ?? 0
        let oldDocumentHeight = managerScroll.map(documentHeight) ?? 0
        let wasAtBottom = oldDocumentHeight > oldHeight && oldY >= oldDocumentHeight - oldHeight - 4
        managerCardViews.removeAll(keepingCapacity: true)
        stack.arrangedSubviews.forEach { stack.removeArrangedSubview($0); $0.removeFromSuperview() }
        let digest = snapshot?.manager_digest
        let headline = NSTextField(labelWithString: statusError.map { "狀態異常：\($0)" } ?? "整體狀態：\(snapshot?.overall_label ?? digest?.label ?? label(snapshot?.overall ?? "unknown"))")
        headline.font = .systemFont(ofSize: 18, weight: .bold); headline.textColor = statusError == nil ? (snapshot?.overall_color.map(digestTint) ?? tint(snapshot?.overall_level ?? digest?.level ?? snapshot?.overall ?? "unknown")) : tint("error"); headline.alignment = .left; stack.addArrangedSubview(headline)
        if let linkFeedback {
            let feedback = NSTextField(wrappingLabelWithString: linkFeedback)
            feedback.font = .systemFont(ofSize: 11); feedback.textColor = .systemOrange
            feedback.lineBreakMode = .byCharWrapping; feedback.maximumNumberOfLines = 0
            stack.addArrangedSubview(feedback); feedback.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            if linkFallbackURL != nil {
                let copy = NSButton(title: "複製管理面板網址", target: self, action: #selector(copyPanelURL))
                copy.bezelStyle = .rounded; stack.addArrangedSubview(copy)
            }
        }
        if !batchRefreshAfter.isEmpty {
            let pending = NSTextField(wrappingLabelWithString: "批次操作後狀態尚未確認，請刷新")
            pending.font = .systemFont(ofSize: 12); pending.textColor = .systemOrange; stack.addArrangedSubview(pending)
        }
        if let operation { let progress = NSTextField(labelWithString: "正在執行：\(operation)"); progress.textColor = .systemBlue; stack.addArrangedSubview(progress) }
        if let recovery = snapshot?.recovery, recovery.object?["notice_needed"]?.text == "true" {
            let notice = NSTextField(wrappingLabelWithString: "恢復提醒：\(recoverySummary(recovery))")
            notice.textColor = .systemRed; notice.font = .systemFont(ofSize: 13, weight: .semibold)
            stack.addArrangedSubview(notice); notice.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
        }
        if let busy = snapshot?.busy, busy.state == "running" {
            let busyLabel = NSTextField(wrappingLabelWithString: busy.description ?? busy.message ?? "忙碌提示：\(busy.action.map(localizedAction) ?? "操作中")")
            busyLabel.textColor = .secondaryLabelColor; stack.addArrangedSubview(busyLabel)
        }
        let services = snapshot?.services ?? []
        if !services.isEmpty {
            let section = NSTextField(labelWithString: "服務 1–\(services.count)／共 \(services.count) 項")
            section.font = .systemFont(ofSize: 14, weight: .semibold); stack.addArrangedSubview(section)
            for service in services {
                let card = serviceCard(service); stack.addArrangedSubview(card)
                card.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
        }
        if let cot = snapshot?.cot_report {
            let digest = snapshot?.manager_digest?.cot
            let title = NSTextField(labelWithString: cotHeading(digest)); title.font = .systemFont(ofSize: 14, weight: .semibold); title.textColor = digest?.color.map(digestTint) ?? .secondaryLabelColor
            title.lineBreakMode = .byTruncatingTail; title.maximumNumberOfLines = 1
            stack.addArrangedSubview(title); title.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            stack.addArrangedSubview(sectionDetailToggle("cot"))
            if expandedSectionDetails.contains("cot") {
                let detailText = [digest?.detail, cotSummary(cot), digest?.latest_report_date.map { "最新持倉日期：\($0)" }, digest?.expected_release_at_sg.map { "新加坡發布時間：\($0)" }].compactMap { $0 }.joined(separator: "\n")
                let detail = NSTextField(wrappingLabelWithString: detailText); detail.font = .systemFont(ofSize: 11); detail.textColor = .secondaryLabelColor; detail.lineBreakMode = .byCharWrapping; detail.maximumNumberOfLines = 0
                stack.addArrangedSubview(detail); detail.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
        }
        if let pull = snapshot?.pull {
            let title = NSTextField(labelWithString: "資料拉取"); title.font = .systemFont(ofSize: 14, weight: .semibold); stack.addArrangedSubview(title)
            let digest = snapshot?.manager_digest?.pull
            let isRunning = ["running", "already_running"].contains(pull.object?["state"]?.text)
            let outcome = isRunning ? "執行中" : digest?.completion_label ?? digest?.label ?? pullSummary(pull)
            let age = isRunning ? nil : digest?.finished_at_utc.map(relativeAge)
            let lineText = [outcome, age].compactMap { $0 }.joined(separator: " · ")
            let line = NSTextField(labelWithString: lineText); line.font = .systemFont(ofSize: 12); line.textColor = digest?.color.map(digestTint) ?? .secondaryLabelColor; line.lineBreakMode = .byTruncatingTail; line.maximumNumberOfLines = 1
            stack.addArrangedSubview(line); line.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            stack.addArrangedSubview(sectionDetailToggle("pull"))
            if expandedSectionDetails.contains("pull") {
                let utc = [digest?.finished_at_utc.map { "完成 UTC：\($0)" }, digest?.last_success_utc.map { "最近成功 UTC：\($0)" }].compactMap { $0 }
                let local = [digest?.finished_at_utc, digest?.last_success_utc].compactMap { $0 }.map { "新加坡時間：\(localizedTimestamp($0))" }
                let stepDetails = (digest?.steps ?? []).map(pullStepWindowSummary)
                let details = stepDetails.isEmpty ? [pullSummary(pull)] : stepDetails
                let detail = NSTextField(wrappingLabelWithString: ([digest?.detail].compactMap { $0 } + details + utc + local).joined(separator: "\n"))
                detail.font = .systemFont(ofSize: 11); detail.textColor = .secondaryLabelColor; detail.lineBreakMode = .byCharWrapping; detail.maximumNumberOfLines = 0
                stack.addArrangedSubview(detail); detail.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
        }
        let batchItems = snapshot?.batches?.batches ?? []
        if !batchItems.isEmpty {
            let header = NSTextField(labelWithString: "批次 1–\(batchItems.count)／共 \(batchItems.count) 項"); header.font = .systemFont(ofSize: 14, weight: .semibold); stack.addArrangedSubview(header)
        }
        for (index, batch) in batchItems.enumerated() {
            let digest = snapshot?.manager_digest?.batches?.first { $0.id == batch.id }
            let stateLabel = digest?.status_label ?? label(batch.state)
            let batchName = digest?.short_name ?? (digest?.kind == "cot" ? "COT 批次 \(digest?.batch_number ?? index + 1)" : "主批次 \(digest?.batch_number ?? index + 1)")
            let phase = digest?.phase_label.map { " · \($0)" } ?? ""
            let pause = digest?.pause_reason_label.map { " · \($0)" } ?? ""
            let line = NSTextField(labelWithString: "\(batchName)：\(stateLabel) · \(digest?.completed ?? batch.completed ?? 0)/\(digest?.total ?? batch.total ?? 0)\(phase)\(pause)")
            line.font = .systemFont(ofSize: 12); line.textColor = digest?.status_color.map(digestTint) ?? tint(batch.state); line.lineBreakMode = .byTruncatingTail; line.maximumNumberOfLines = 1; stack.addArrangedSubview(line); line.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            let infoText = [digest?.status_detail, digest?.error_summary ?? batch.error_summary, batch.updated_at.map { "更新：\(localizedTimestamp($0))" }].compactMap { $0 }.joined(separator: " · ")
            if !infoText.isEmpty {
                let info = NSTextField(wrappingLabelWithString: infoText)
                info.font = .systemFont(ofSize: 11); info.textColor = .secondaryLabelColor; info.lineBreakMode = .byCharWrapping; stack.addArrangedSubview(info); info.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
            if batchRefreshAfter[batch.id] != nil {
                let pending = NSTextField(labelWithString: "操作已送出，等待刷新狀態")
                pending.font = .systemFont(ofSize: 11); pending.textColor = .secondaryLabelColor
                stack.addArrangedSubview(pending)
            }
            if batch.stale == true || batch.control_reason != nil {
                let reason = NSTextField(wrappingLabelWithString: batch.control_reason ?? "")
                reason.font = .systemFont(ofSize: 11); reason.textColor = batch.stale == true ? .systemRed : .secondaryLabelColor
                reason.lineBreakMode = .byCharWrapping; reason.maximumNumberOfLines = 0
                stack.addArrangedSubview(reason); reason.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
            if let receipt = batch.control_receipt {
                let receiptInfo = NSTextField(wrappingLabelWithString: batchControlReceiptSummary(receipt))
                receiptInfo.font = .systemFont(ofSize: 11); receiptInfo.textColor = receipt.object?["state"]?.text == "partial" ? .systemOrange : .secondaryLabelColor
                receiptInfo.lineBreakMode = .byCharWrapping; receiptInfo.maximumNumberOfLines = 0
                stack.addArrangedSubview(receiptInfo); receiptInfo.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
            if let receipt = batch.control_receipt?.object, ["pending", "partial"].contains(receipt["state"]?.text ?? ""),
               receipt["retry_eligible"]?.text == "true", batch.stale != true,
               batch.control?["available"]?.text != "false",
               !(receipt["pending_steps"]?.array ?? []).isEmpty,
               let requestID = receipt["request_id"]?.text,
               let action = receipt["action"]?.text,
               let version = receipt["requested_version"]?.text {
                let retry = BatchActionButton(title: "續做未完成步驟", target: self, action: #selector(batchWindowAction(_:)))
                retry.batchName = batchName
                retry.bezelStyle = .rounded; retry.isEnabled = mutationsAvailable && batchRefreshAfter[batch.id] == nil
                retry.identifier = NSUserInterfaceItemIdentifier("\(action)|\(batch.id)|\(version)|\(requestID)")
                stack.addArrangedSubview(retry)
            }
            let actions = NSStackView(); actions.orientation = .horizontal; actions.alignment = .centerY; actions.spacing = 8
            for (caption, action) in [("暫停", "pause"), ("續跑", "resume"), ("取消…", "cancel")] where (batch.available_actions ?? []).contains(action) && batch.stale != true && batch.control?["available"]?.text != "false" {
                let button = BatchActionButton(title: caption, target: self, action: #selector(batchWindowAction(_:)))
                button.batchName = batchName
                button.bezelStyle = .rounded; button.isEnabled = mutationsAvailable && batchRefreshAfter[batch.id] == nil
                button.identifier = NSUserInterfaceItemIdentifier("\(action)|\(batch.id)|\(batch.version ?? "")"); actions.addArrangedSubview(button)
            }
            stack.addArrangedSubview(actions)
        }
        if let deps = snapshot?.dependencies, !deps.isEmpty {
            let depHeader = NSTextField(labelWithString: "依賴狀態"); depHeader.font = .systemFont(ofSize: 14, weight: .semibold); stack.addArrangedSubview(depHeader)
            for dep in deps {
                let heading = NSTextField(labelWithString: "\(dep.name)：\(label(dep.state))")
                heading.font = .systemFont(ofSize: 12, weight: .medium); heading.textColor = tint(dep.state); heading.alignment = .left
                stack.addArrangedSubview(heading); heading.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
                let detail = NSTextField(wrappingLabelWithString: dep.detail ?? "")
                detail.font = .systemFont(ofSize: 12); detail.textColor = .secondaryLabelColor
                detail.lineBreakMode = .byCharWrapping; detail.maximumNumberOfLines = 0
                detail.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
                let detailStack = NSStackView(); detailStack.orientation = .vertical; detailStack.alignment = .leading; detailStack.spacing = 3
                detailStack.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
                let toggle = NSButton(title: expandedDependencyDetails.contains(dep.id) ? "收起詳情" : "詳情", target: self, action: #selector(toggleDependencyDetails(_:)))
                toggle.identifier = NSUserInterfaceItemIdentifier(dep.id); toggle.bezelStyle = .inline; toggle.isBordered = false; toggle.contentTintColor = .controlAccentColor
                detailStack.addArrangedSubview(toggle)
                if expandedDependencyDetails.contains(dep.id) { detailStack.addArrangedSubview(detail); detail.widthAnchor.constraint(equalTo: detailStack.widthAnchor).isActive = true }
                stack.addArrangedSubview(detailStack); detailStack.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
            }
        }
        let divider = NSBox(); divider.boxType = .separator; stack.addArrangedSubview(divider)
        let all = NSStackView(); all.orientation = .horizontal; all.alignment = .centerY; all.spacing = 8
        for (caption, selector) in [("啟動整套", #selector(startAll)), ("重啟整套…", #selector(restartAll)), ("停止整套…", #selector(stopAll))] {
            let b = NSButton(title: caption, target: self, action: selector); b.bezelStyle = .rounded; b.isEnabled = mutationsAvailable || selector == #selector(refreshNow); all.addArrangedSubview(b)
        }
        stack.addArrangedSubview(all)
        let links = NSStackView(); links.orientation = .horizontal; links.alignment = .centerY; links.spacing = 8
        for (caption, selector) in [(pullIsRunning ? "資料拉取進行中" : "開始資料拉取", #selector(requestPull)), ("打開管理面板", #selector(openPanel)), ("開啟日誌資料夾", #selector(openLogs)), ("刷新狀態", #selector(refreshNow))] {
            let b = NSButton(title: caption, target: self, action: selector); b.bezelStyle = .rounded
            b.isEnabled = selector != #selector(requestPull) || (mutationsAvailable && !pullIsRunning)
            links.addArrangedSubview(b)
        }
        stack.addArrangedSubview(links)
        if let scroll = managerScroll {
            stack.layoutSubtreeIfNeeded(); scroll.layoutSubtreeIfNeeded()
            let maxY = max(0, documentHeight(scroll) - scroll.contentView.bounds.height)
            let y = wasAtBottom ? maxY : min(max(0, oldY), maxY)
            scroll.contentView.scroll(to: NSPoint(x: 0, y: y)); scroll.reflectScrolledClipView(scroll.contentView)
        }
    }
    private func serviceCard(_ service: Service) -> NSView {
        let card = NSView(); card.wantsLayer = true; card.layer?.cornerRadius = 9
        card.layer?.backgroundColor = NSColor.controlBackgroundColor.withAlphaComponent(0.72).cgColor
        card.layer?.borderWidth = 1; card.layer?.borderColor = NSColor.separatorColor.withAlphaComponent(0.65).cgColor
        card.translatesAutoresizingMaskIntoConstraints = false
        let content = NSStackView(); content.orientation = .vertical; content.alignment = .leading; content.spacing = 8
        content.translatesAutoresizingMaskIntoConstraints = false; card.addSubview(content)
        content.setContentHuggingPriority(.defaultLow, for: .horizontal); content.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        NSLayoutConstraint.activate([content.leadingAnchor.constraint(equalTo: card.leadingAnchor, constant: 14), content.trailingAnchor.constraint(equalTo: card.trailingAnchor, constant: -14), content.topAnchor.constraint(equalTo: card.topAnchor, constant: 12), content.bottomAnchor.constraint(equalTo: card.bottomAnchor, constant: -12)])
        let top = NSStackView(); top.orientation = .horizontal; top.alignment = .centerY; top.spacing = 8
        top.setContentHuggingPriority(.defaultLow, for: .horizontal); top.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        let digestService = snapshot?.manager_digest?.services?.first { $0.id == service.id }
        let title = NSTextField(labelWithString: shortServiceName(service)); title.font = .systemFont(ofSize: 14, weight: .semibold)
        title.lineBreakMode = .byTruncatingTail; title.setContentCompressionResistancePriority(.defaultLow, for: .horizontal); top.addArrangedSubview(title)
        let statusColor = digestService?.status_color.map(digestTint) ?? tint(service.state)
        let badge = NSTextField(labelWithString: digestService?.status_label ?? label(service.state)); badge.font = .systemFont(ofSize: 11, weight: .bold)
        badge.textColor = statusColor; badge.wantsLayer = true; badge.layer?.cornerRadius = 8; badge.layer?.backgroundColor = statusColor.withAlphaComponent(0.14).cgColor
        badge.setContentHuggingPriority(.required, for: .horizontal); top.addArrangedSubview(badge)
        let spacer = NSView(); top.addArrangedSubview(spacer); spacer.setContentHuggingPriority(.defaultLow, for: .horizontal)
        for (caption, action) in [("啟動", "start"), ("重啟", "restart"), ("停止", "stop")] {
            let button = NSButton(title: caption, target: self, action: #selector(windowServiceAction(_:)))
            button.bezelStyle = .rounded; button.isEnabled = mutationsAvailable; button.identifier = NSUserInterfaceItemIdentifier("\(action)|\(service.id)"); top.addArrangedSubview(button)
        }
        content.addArrangedSubview(top); top.widthAnchor.constraint(equalTo: content.widthAnchor).isActive = true
        let summaryBase = digestService?.status_detail ?? service.error_summary ?? service.detail ?? service.success_meaning ?? service.unmanaged_process ?? "目前沒有補充狀態"
        let recent = service.last_success_utc.map(localizedTimestamp) ?? digestService?.recent_at_local
        let summaryText = [summaryBase, recent.map { "最近成功：\($0)" }].compactMap { $0 }.joined(separator: " · ")
        let summary = NSTextField(labelWithString: summaryText); summary.font = .systemFont(ofSize: 12); summary.textColor = .secondaryLabelColor
        summary.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        summary.lineBreakMode = .byTruncatingTail; summary.maximumNumberOfLines = 1
        content.addArrangedSubview(summary); summary.widthAnchor.constraint(equalTo: content.widthAnchor).isActive = true
        let toggle = NSButton(title: expandedServiceDetails.contains(service.id) ? "收起詳情" : "詳情", target: self, action: #selector(toggleServiceDetails(_:)))
        toggle.bezelStyle = .inline; toggle.identifier = NSUserInterfaceItemIdentifier(service.id); toggle.isBordered = false
        toggle.contentTintColor = .controlAccentColor; content.addArrangedSubview(toggle)
        if expandedServiceDetails.contains(service.id) {
            let values = ["服務 ID：\(service.id)", "狀態：\(digestService?.status_label ?? label(service.state))", digestService?.detail,
                          service.pid.map { "PID：\($0)" }, service.detail,
                          service.last_success_utc.map { "最近成功（新加坡時間）：\(localizedTimestamp($0))" },
                          service.last_success_utc.map { "最近成功 UTC：\($0)" }, service.success_meaning,
                          service.unmanaged_process.map { "未託管程序：\($0)" }, service.error_summary.map { "錯誤：\($0)" }].compactMap { $0 }
            let details = NSTextField(wrappingLabelWithString: values.joined(separator: "\n"))
            details.font = .systemFont(ofSize: 11); details.textColor = .secondaryLabelColor; details.lineBreakMode = .byCharWrapping
            details.maximumNumberOfLines = 0; details.usesSingleLineMode = false
            content.addArrangedSubview(details); details.widthAnchor.constraint(equalTo: content.widthAnchor).isActive = true
        }
        managerCardViews[service.id] = card
        return card
    }
    @objc private func toggleServiceDetails(_ sender: NSButton) {
        guard let id = sender.identifier?.rawValue else { return }
        if expandedServiceDetails.contains(id) { expandedServiceDetails.remove(id) } else { expandedServiceDetails.insert(id) }
        updateManagerWindow()
    }
    private func sectionDetailToggle(_ section: String) -> NSButton {
        let button = NSButton(title: expandedSectionDetails.contains(section) ? "收起詳情" : "詳情", target: self, action: #selector(toggleSectionDetails(_:)))
        button.identifier = NSUserInterfaceItemIdentifier("section-\(section)"); button.bezelStyle = .inline; button.isBordered = false; button.contentTintColor = .controlAccentColor
        return button
    }
    private func pullStepWindowSummary(_ step: DigestPullStep) -> String {
        let names = ["fxcm_demo02":"FXCM Demo02 行情", "fxcm_real03":"FXCM Real03 行情", "cot_poll":"CFTC 報告", "home_sync":"家裡同步"]
        let name = step.id.flatMap { names[$0] } ?? step.name ?? "其他來源"
        let state = step.label ?? step.outcome ?? label(step.state ?? "unknown")
        let time = step.finished_at_utc.map { " · \(localizedTimestamp($0))" }
        return (["\(name)：\(state)", step.detail, time].compactMap { $0 }).joined(separator: " · ")
    }
    @objc private func toggleSectionDetails(_ sender: NSButton) {
        guard let raw = sender.identifier?.rawValue, raw.hasPrefix("section-") else { return }
        let section = String(raw.dropFirst("section-".count))
        if expandedSectionDetails.contains(section) { expandedSectionDetails.remove(section) } else { expandedSectionDetails.insert(section) }
        updateManagerWindow()
    }
    private func localizedTimestamp(_ raw: String) -> String {
        guard let date = isoDate(raw) else { return "時間待確認" }
        let relative = RelativeDateTimeFormatter(); relative.locale = Locale(identifier: "zh_Hant_SG"); relative.unitsStyle = .short
        let local = DateFormatter(); local.locale = Locale(identifier: "zh_Hant_SG"); local.timeZone = TimeZone(identifier: "Asia/Singapore"); local.dateFormat = "MM/dd HH:mm"
        var relativeText = relative.localizedString(for: date, relativeTo: Date())
        if let numberEnd = relativeText.range(of: "^\\d+", options: .regularExpression)?.upperBound,
           numberEnd < relativeText.endIndex, !relativeText[numberEnd].isWhitespace {
            relativeText.insert(" ", at: numberEnd)
        }
        return "\(local.string(from: date))（\(relativeText)）"
    }
    private func digestTint(_ value: String) -> NSColor {
        switch value.lowercased() {
        case "green", "success", "healthy", "normal": return statusColor("normal")
        case "grayblue", "greyblue", "gray", "grey", "neutral", "stopped", "blue", "info", "working", "running", "waiting": return statusColor("waiting")
        case "red", "error", "critical", "failure": return statusColor("failure")
        default: return statusColor("attention")
        }
    }
    private func statusColor(_ level: String) -> NSColor {
        switch level.lowercased() {
        case "normal", "healthy", "ready": return .systemGreen
        case "waiting", "grayblue", "working", "running", "stopped": return NSColor(srgbRed: 0.46, green: 0.57, blue: 0.69, alpha: 1)
        case "failure", "error", "critical": return .systemRed
        default: return .systemYellow
        }
    }
    @objc private func batchWindowAction(_ sender: NSButton) {
        let parts = (sender.identifier?.rawValue ?? "").split(separator: "|", maxSplits: 3).map(String.init)
        guard parts.count >= 3, !parts[2].isEmpty else { return }
        let requestID = parts.count == 4 ? parts[3] : nil
        let identity = requestID == nil ? snapshot?.batches?.batches.first { $0.id == parts[1] && $0.version == parts[2] }.map(batchIdentity) : nil
        let shortName = (sender as? BatchActionButton)?.batchName
        batchAction(parts[0], id: parts[1], version: parts[2], requestID: requestID, identity: identity, shortName: shortName)
    }
    private func documentHeight(_ scroll: NSScrollView) -> CGFloat { scroll.documentView?.frame.height ?? 0 }
#if UI_LAYOUT_TEST
    func runLayoutHarness() {
        let fixedTime = Date(timeIntervalSince1970: 1_795_000_000)
        snapshotObservedAt = fixedTime
        snapshot = Snapshot(ok: true, message: nil, overall: "ready", services: [
            Service(id: "console", name: "分析控制台", state: "running"),
            Service(id: "bridge", name: "MT4 橋接", state: "stopped")], busy: nil, dependencies: [])
        let serviceCopy = confirmationCopy(action: .stop, target: .service("console"), state: "運行中")
        let genflowCopy = confirmationCopy(action: .stop, target: .service("genflow"), state: "運行中")
        let startAllCopy = confirmationCopy(action: .start, target: .allServices, state: "已停止")
        let restartAllCopy = confirmationCopy(action: .restart, target: .allServices, state: "正常")
        let stopAllCopy = confirmationCopy(action: .stop, target: .allServices, state: "正常")
        let bridgeCopy = confirmationCopy(action: .restart, target: .service("bridge"), state: "已停止")
        let bridgeStopCopy = confirmationCopy(action: .stop, target: .service("bridge"), state: "運行中")
        let relayCopy = confirmationCopy(action: .stop, target: .service("relay-office"), state: "運行中")
        let shadowStopCopy = confirmationCopy(action: .stop, target: .service("shadow"), state: "運行中")
        let cancelCopy = confirmationCopy(action: .cancel, target: .batch("main:001", shortName: "策略研究"), state: "執行中")
        let offlinePauseCopy = confirmationCopy(action: .pause, target: .batch("main:001", shortName: "策略研究"), state: "執行中", offlineConfirmed: true)
        let pullUnknownCopy = confirmationCopy(action: .pull, target: .pull)
        guard serviceCopy.title.contains("控制台"), serviceCopy.detail.contains("運行中"),
              serviceCopy.detail.contains("先關閉新工作入場") && serviceCopy.detail.contains("安全排空") && serviceCopy.detail.contains("畫面狀態時間"),
              serviceCopy.detail.contains("生成步驟由策略生成與收件服務接續"),
              genflowCopy.detail.contains("執行中的生成步驟會中斷") && genflowCopy.detail.contains("收件計畫進度會保留"),
              startAllCopy.detail.contains("啟動設定中已啟用的常駐服務"), restartAllCopy.detail.contains("重啟設定中已啟用的常駐服務"),
              stopAllCopy.detail.contains("持久停用") && stopAllCopy.detail.contains("已安裝或載入的受管理服務"),
              bridgeCopy.title.contains("MT4 接收端") && bridgeCopy.detail.contains("重啟 MT4 接收端") && bridgeCopy.detail.contains("短暫中斷"),
              bridgeStopCopy.detail.contains("停止 MT4 接收端") && bridgeStopCopy.detail.contains("暫停行情接收"),
              relayCopy.detail.contains("停止 Real03 行情轉接"),
              shadowStopCopy.detail.contains("等待寫入排空") && shadowStopCopy.detail.contains("停止成功後釋放"), cancelCopy.detail.contains("不可復原"),
              offlinePauseCopy.detail.contains("控制台已確認離線"), pullUnknownCopy.detail.contains("目前狀態：未知") else {
            fatalError("typed confirmation copy omitted target, current state, time, or action-specific impact")
        }
        snapshot?.batches = BatchListing(batches: [Batch(id: "main:001", state: "running")])
        snapshot?.batches?.batches[0].control_receipt = .object(["state": .string("partial"), "request_id": .string("fake"), "pending_steps": .array([.string("native_pause")]), "failed_step": .string("native_pause"), "retry_eligible": .bool(true), "action": .string("pause"), "requested_version": .string("v1")])
        let batchResponse = Data("{\"ok\":true,\"batch\":null,\"receipt\":{\"state\":\"complete\",\"request_id\":\"fake\"}}".utf8)
        applyBatchResponse(batchResponse, id: "main:001")
        guard snapshot?.batches?.batches.first?.control_receipt?.object?["state"]?.text == "complete",
              cancelCopy.title == "確認取消：批次 策略研究" else {
            fatalError("batch response receipt was not applied to the displayed snapshot")
        }
        acceptedGeneration = 4
        let guardSnapshot = Snapshot(ok: true, message: nil, overall: "ready", services: [], busy: nil, dependencies: [])
        guard !acceptOverview(guardSnapshot, generation: 3), acceptedGeneration == 4,
              acceptOverview(guardSnapshot, generation: 5), acceptedGeneration == 5 else {
            fatalError("a stale overview was accepted over a newer snapshot generation")
        }
        acceptedGeneration = 0
        overviewGeneration = 5
        var pollCallbacks: [(Result<CLIOutput, Error>) -> Void] = []
        var pollCount = 0
        harnessOverviewRunner = { callback in pollCount += 1; pollCallbacks.append(callback) }
        refresh()
        refresh(force: true)
        guard pollCount == 1, pollCallbacks.count == 1 else { fatalError("fake overview poll did not enter in-flight state") }
        let fakeOverview = CLIOutput(stdout: Data("{\"ok\":true,\"overall\":\"ready\",\"services\":[{\"id\":\"harness\",\"name\":\"Harness\",\"state\":\"running\"}],\"dependencies\":[]}".utf8), stderr: Data(), status: 0, timedOut: false)
        pollCallbacks.removeFirst()(.success(fakeOverview))
        guard pollCount == 2, pollCallbacks.count == 1, snapshot?.services.first?.id == "harness" else { fatalError("refresh(force: true) was not replayed after the fake in-flight poll, or its snapshot was not applied") }
        pollCallbacks.removeFirst()(.success(fakeOverview))
        guard !forceRefreshQueued else { fatalError("queued forced refresh was not drained") }
        print("native confirmation, in-flight forced refresh, and batch receipt: passed")
        let colors: [(String, NSColor)] = [("green", statusColor("normal")), ("grayblue", statusColor("waiting")),
            ("yellow", statusColor("attention")), ("red", statusColor("failure"))]
        guard colors[0].1.isEqual(NSColor.systemGreen), colors[1].1.isEqual(NSColor(srgbRed: 0.46, green: 0.57, blue: 0.69, alpha: 1)),
              colors[2].1.isEqual(NSColor.systemYellow), colors[3].1.isEqual(NSColor.systemRed),
              digestTint("grayblue").isEqual(colors[1].1), tint("attention").isEqual(colors[2].1) else {
            fatalError("four canonical service colors are not shared across status levels and digest colors")
        }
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
        for limit in [42, 48, 55, 58] {
            let narrow = menuText(String(repeating: "x", count: limit + 3), limit: limit)
            let wide = menuText(String(repeating: "字", count: limit + 3), limit: limit)
            let menuFont = NSFont.menuFont(ofSize: 0)
            guard narrow.count == limit, wide.count <= limit,
                  (narrow as NSString).size(withAttributes: [.font: menuFont]).width <= 440,
                  (wide as NSString).size(withAttributes: [.font: menuFont]).width <= 440 else {
                fatalError("menu text limit \(limit) was not honored")
            }
        }
        NSApp.setActivationPolicy(.accessory)
        createManagerWindow()
        let requestedWidth = CommandLine.arguments.dropFirst().compactMap { Double($0) }.first ?? 740
        managerWindow?.setFrame(NSRect(x: 0, y: 0, width: requestedWidth, height: 700), display: true)
        let firstServices = [
            Service(id: "console", name: "分析控制台", state: "ready", detail: "HTTP 就緒", pid: 101),
            Service(id: "bridge", name: "MT4 橋接接收端", state: "running", detail: "端口就緒", pid: 102),
            Service(id: "shadow", name: "影子賬本", state: "stopped", detail: "未運行", pid: nil),
            Service(id: "relay-demo", name: "Demo SSH 行情轉接", state: "ready", detail: "連線正常", pid: 104),
            Service(id: "relay-office", name: "Office SSH 轉接", state: "uncertain", detail: "遠端待確認", pid: nil)
            ,Service(id: "edge-pull-office", name: "Real03 工作站回傳", state: "waiting", detail: "工作站暫時連不上，交易不受影響", pid: 107)
            ,Service(id: "cot-poll", name: "COT 輪詢服務", state: "error", detail: "最近一次同步失敗", pid: nil)
            ,Service(id: "cot-sync", name: "COT 同步服務", state: "degraded", detail: "等待下一個排程", pid: nil)
            ,Service(id: "fxnext-live", name: "fx-next 目標持倉單（只記不送）", state: "running", detail: "進程存活", pid: 108)
            ,Service(id: "order-gateway", name: "下單網關（只許 Demo；總開關預設關）", state: "ready", detail: "HTTP 就緒", pid: 109)
            ,Service(id: "mt4-order-demo", name: "Demo 無介面下單 MT4", state: "stopped", detail: "未運行", pid: nil)
            ,Service(id: "portfolio-risk", name: "組合模擬風控", state: "ready", detail: "已完成巡檢", pid: 110)
            ,Service(id: "research", name: "研究派工", state: "ready", detail: "執行中 2 項", pid: 112)
            ,Service(id: "genflow", name: "策略生成與收件", state: "ready", detail: "執行中 1 項，排隊中 2 項", pid: 111)
        ]
        let digestServiceFixtures = firstServices.map { service in
            let metadata: (String, String, String)
            switch service.state {
            case "ready": metadata = ("healthy", "正常", "green")
            case "running": metadata = ("working", "運行中", "blue")
            case "stopped": metadata = ("neutral", "已停止", "gray")
            case "uncertain": metadata = ("warning", "待確認", "orange")
            case "waiting": metadata = ("warning", "等待中", "orange")
            case "error": metadata = ("error", "異常", "red")
            default: metadata = ("warning", "需注意", "orange")
            }
            return DigestService(id: service.id, name: service.name, state: service.state,
                status_level: metadata.0, status_label: metadata.1, status_color: metadata.2,
                status_detail: service.detail, detail: service.detail, recent_at_local: nil)
        }
        let displaySnapshot = Snapshot(ok: true, message: "layout fixture", overall: "degraded", services: firstServices, busy: nil,
            dependencies: [Dependency(id: "remote-cancel-uncertain", name: "Office Tailscale SSH", state: "unavailable", detail: "Office SSH endpoint 暫時不可連線；管理 relay 會重試。此路徑不依賴 UU 9090.")],
            cot_report: cotFixture, pull: pullFixture,
            batches: BatchListing(batches: [Batch(id: "main:001", state: "running", completed: 12, total: 20, updated_at: "2026-11-20T11:00:00Z", error_summary: nil, control: ["available": .bool(true)], active: nil, version: "display-version", stale: false, available_actions: ["pause", "cancel"], control_reason: "可暫停", control_receipt: nil, second_round: nil)]),
            overall_level: "warning", overall_label: "注意", overall_color: "orange",
            manager_digest: ManagerDigest(level: "warning", label: "注意", color: "orange", detail: "有服務待確認",
                services: digestServiceFixtures,
                pull: DigestPull(state: "completed_with_errors", level: "error", label: "有步驟失敗", color: "red", detail: "CFTC 報告仍待核驗", finished_at_utc: "2026-11-20T11:00:00Z", completion_label: "完成但有錯誤", last_success_utc: nil,
                    steps: [DigestPullStep(id: "cot_poll", name: "CFTC 報告", state: "partial", level: "attention", label: "部分完成", color: "yellow", outcome: "待核驗", detail: "報告尚未驗證", started_at_utc: "2026-11-20T10:00:00Z", finished_at_utc: "2026-11-20T11:00:00Z")]),
                cot: DigestCOT(level: "warning", label: "COT 報告缺失", color: "orange", detail: "持倉日期 2026-11-10；已超過 48 小時且報告缺失", latest_report_date: "2026-11-10", expected_report_date: "2026-11-23", next_release_date: nil, expected_release_at_sg: "2026-11-24 04:30 SGT", alert_state: "overdue"),
                batches: [DigestBatch(id: "main:001", kind: "strategy", state: "running", status_level: "working", status_label: "執行中", status_color: "blue", status_detail: "目前正在計算 12／20 項", short_name: "策略研究", phase_label: "計算", pause_reason_label: nil, batch_number: 1, batch_count: 1, completed: 12, total: 20, phase: "compute", round: "1", error_summary: nil)]))
        snapshot = displaySnapshot
        let isolatedCopy = confirmationCopy(action: .restart, target: .service("console"), state: "運行中")
        guard isolatedCopy.detail.contains("研究派工與策略生成服務會繼續運行") else {
            fatalError("console-only restart must explain which services remain running")
        }
        updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded()
        guard let displayedBatchAction = findButton(in: managerStack!, id: "pause|main:001|display-version"), displayedBatchAction.isEnabled else {
            fatalError("batch control did not retain the displayed version")
        }
        batchRefreshAfter["main:001"] = overviewGeneration + 1
        updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded()
        guard let pendingBatchAction = findButton(in: managerStack!, id: "pause|main:001|display-version"), !pendingBatchAction.isEnabled else {
            fatalError("pending batch action remained enabled")
        }
        rebuildMenu(force: true)
        func allItems(_ items: [NSMenuItem]) -> [NSMenuItem] { items + items.compactMap(\.submenu).flatMap { allItems($0.items) } }
        let pendingMenuActions = allItems(menu.items).filter {
            ($0.representedObject as? [String: String])?["id"] == "main:001"
        }
        guard !pendingMenuActions.isEmpty, pendingMenuActions.allSatisfy({ !$0.isEnabled }) else {
            fatalError("pending batch menu action remained enabled")
        }
        batchRefreshAfter.removeValue(forKey: "main:001")
        updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded(); rebuildMenu(force: true)
        var staleDisplay = displaySnapshot
        var staleListing = staleDisplay.batches!
        staleListing.batches[0].stale = true; staleListing.batches[0].available_actions = []
        staleDisplay.batches = staleListing; snapshot = staleDisplay
        updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded()
        guard findButton(in: managerStack!, id: "pause|main:001|display-version") == nil else {
            fatalError("stale batch still exposed an action")
        }
        snapshot = displaySnapshot; updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded()
        guard let initialWindow = managerWindow, let scroll = managerScroll else { fatalError("manager window is missing") }
        let minimumWidth = CGFloat(requestedWidth)
        guard abs(initialWindow.frame.width - minimumWidth) <= 1 else { fatalError("window width \(initialWindow.frame.width) differs from requested \(requestedWidth)") }
        for service in firstServices {
            guard let card = managerCardViews[service.id], card.frame.minX >= -1,
                  card.frame.maxX <= scroll.contentView.bounds.width + 2 else {
                fatalError("service card \(service.id) overflows the \(Int(scroll.contentView.bounds.width)) pt viewport")
            }
        }
        guard let details = managerStack?.subviews.compactMap({ findButton(in: $0, id: firstServices[0].id) }).first else {
            fatalError("service details toggle was not rendered")
        }
        details.performClick(nil)
        guard expandedServiceDetails.contains(firstServices[0].id) else { fatalError("details toggle did not expand") }
        guard let cotToggle = managerStack?.subviews.compactMap({ findButton(in: $0, id: "section-cot") }).first,
              let pullToggle = managerStack?.subviews.compactMap({ findButton(in: $0, id: "section-pull") }).first else {
            fatalError("COT/pull details toggles were not rendered")
        }
        cotToggle.performClick(nil); pullToggle.performClick(nil)
        guard expandedSectionDetails.contains("cot"), expandedSectionDetails.contains("pull") else { fatalError("COT/pull details did not expand") }
        scroll.contentView.scroll(to: NSPoint(x: 0, y: 120)); scroll.reflectScrolledClipView(scroll.contentView)
        operation = "重啟：console"
        snapshot = Snapshot(ok: true, message: "poll update", overall: "degraded", services: firstServices, busy: nil,
                            dependencies: [Dependency(id: "remote-cancel-uncertain", name: "遠端取消確認", state: "uncertain", detail: "測試說明")])
        updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded()
        guard expandedServiceDetails.contains(firstServices[0].id) else { fatalError("poll update discarded expanded state") }
        guard expandedSectionDetails.contains("cot"), expandedSectionDetails.contains("pull") else { fatalError("poll update discarded section details") }
        guard abs(scroll.contentView.bounds.origin.y - 120) <= 2 else { fatalError("poll update moved the viewport") }
        guard let disabledAction = findButton(in: managerStack!, id: "start|console"), !disabledAction.isEnabled else { fatalError("operation polling re-enabled a service control") }
        operation = nil
        updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded()
        guard let enabledAction = findButton(in: managerStack!, id: "start|console"), enabledAction.isEnabled else { fatalError("idle polling left a service control disabled") }
        let extendedServices = firstServices + (1...40).map { index in
            Service(id: "fixture-\(index)", name: "長清單服務 \(index)", state: "ready", detail: String(repeating: "long-token-without-spaces", count: 18), pid: 500 + index)
        }
        snapshot = Snapshot(ok: true, message: nil, overall: "ready", services: extendedServices, busy: nil, dependencies: [])
        updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded()
        guard managerCardViews.count == extendedServices.count else { fatalError("long service list lost cards") }
        guard let listHeading = managerStack?.arrangedSubviews.compactMap({ $0 as? NSTextField }).first(where: { $0.stringValue.contains("共 \(extendedServices.count) 項") }) else {
            fatalError("long list count/range label was not rendered: \(managerStack?.arrangedSubviews.compactMap { ($0 as? NSTextField)?.stringValue } ?? [])")
        }
        guard let longDetailsButton = findButton(in: managerStack!, id: "fixture-1") else { fatalError("long summary service details toggle missing") }
        longDetailsButton.performClick(nil)
        guard expandedServiceDetails.contains("fixture-1"), let longText = managerCardViews["fixture-1"].flatMap({ findTextField(in: $0, containing: "服務 ID：fixture-1") }),
              longText.lineBreakMode == .byCharWrapping, longText.maximumNumberOfLines == 0 else {
            fatalError("expanded long tokens are not configured to wrap by character")
        }
        _ = listHeading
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
        managerWindow?.setFrame(NSRect(x: 20, y: 20, width: requestedWidth, height: 700), display: true)
        managerWindow?.contentView?.layoutSubtreeIfNeeded()
        guard let windowBeforeLinkChecks = managerWindow, abs(windowBeforeLinkChecks.frame.width - minimumWidth) <= 1 else {
            fatalError("link feedback fixture could not establish requested baseline width")
        }
        let baselineLinkWindowWidth = windowBeforeLinkChecks.frame.width
        var startingSnapshot = displaySnapshot
        startingSnapshot.services = [
            Service(id: "console", name: "分析控制台", state: "starting", detail: "健康端點未就緒", pid: 31415)
        ] + displaySnapshot.services.filter { $0.id != "console" }
        startingSnapshot.panel_url = "http://127.0.0.1:18765"
        snapshot = startingSnapshot
        var openedURL: URL?
        harnessExternalOpener = { url, done in openedURL = url; done(true, nil) }
        openPanel()
        managerWindow?.contentView?.layoutSubtreeIfNeeded()
        guard panelURL?.absoluteString == "http://127.0.0.1:18765", panelWindow?.isVisible == true,
              linkFeedback?.contains("健康端點未就緒") == true,
              linkFeedback?.contains("http://127.0.0.1:18765") == true,
              managerWindow?.isVisible == true,
              managerStack?.arrangedSubviews.compactMap({ $0 as? NSTextField }).contains(where: {
                  $0.stringValue.contains("健康端點未就緒") && $0.stringValue.contains("http://127.0.0.1:18765")
              }) == true,
              let windowAfterKnownFailure = managerWindow,
              abs(windowAfterKnownFailure.frame.width - baselineLinkWindowWidth) <= 1 else {
            fatalError("known console health state was not retained while opening the embedded panel")
        }
        var readySnapshot = startingSnapshot
        readySnapshot.services[0].state = "ready"
        readySnapshot.services[0].detail = "HTTP 就緒"
        snapshot = readySnapshot
        managerWindow?.close()
        openedURL = nil
        openPanel()
        guard panelURL?.absoluteString == "http://127.0.0.1:18765", linkFeedback == nil,
              managerWindow?.isVisible == false else {
            fatalError("ready console panel opening showed the management window")
        }
        showManagerWindow()
        print("starting console probe explanation survives successful panel handoff: passed")
        snapshot?.busy = Busy(state: "running", action: "fixture", services: nil, description: "fixture busy")
        operation = "fixture operation"
        updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded()
        for title in ["打開管理面板", "開啟日誌資料夾", "刷新狀態"] {
            guard let button = findButton(in: managerStack!, title: title), button.isEnabled else {
                fatalError("utility link \(title) was disabled while busy")
            }
        }
        operation = nil
        var injectedOpenFailure = false
        harnessExternalOpener = { url, done in openedURL = url; done(false, "fixture unavailable") }
        openPanelInBrowser()
        guard openedURL?.host == "127.0.0.1" && openedURL?.port == 18765,
              linkFeedback?.contains("fixture unavailable") == true,
              managerWindow?.isVisible == true,
              managerStack?.arrangedSubviews.compactMap({ $0 as? NSTextField }).contains(where: { $0.stringValue.contains("無法打開管理面板") }) == true else {
            fatalError("custom management URL or concrete open failure feedback was not presented")
        }
        guard managerStack?.arrangedSubviews.compactMap({ $0 as? NSButton }).contains(where: { $0.title == "複製管理面板網址" }) == true else {
            fatalError("failed panel launch did not offer a copy URL fallback")
        }
        openLogs()
        injectedOpenFailure = linkFeedback?.contains("無法打開日誌資料夾") == true && linkFeedback?.contains("fixture unavailable") == true
        guard injectedOpenFailure else { fatalError("log link failure did not produce local feedback") }
        openUU()
        guard linkFeedback?.contains("無法打開UU 遠程") == true,
              linkFeedback?.contains("fixture unavailable") == true else { fatalError("UU failure feedback was overwritten by its usage hint") }
        harnessExternalOpener = nil; linkFeedback = nil; snapshot?.busy = nil
        updateManagerWindow(); managerWindow?.contentView?.layoutSubtreeIfNeeded()
        guard let windowAfterLinkChecks = managerWindow, abs(windowAfterLinkChecks.frame.width - minimumWidth) <= 1 else {
            fatalError("link feedback changed the visible management window width")
        }
        print("busy utility links, configured panel URL and open failure feedback: passed")
        let longDependencyText = String(repeating: "超長診斷", count: 30) + " Office SSH endpoint 暫時不可連線；管理 relay 會重試。此路徑不依賴 UU 9090。 /srv/foreign-exchange/runtime/diagnostics" + String(repeating: "/very-long-path-component", count: 30)
        let longDependency = Dependency(id: "long-path", name: "Office Tailscale SSH", state: "unavailable", detail: longDependencyText)
        var longDependencySnapshot = displaySnapshot
        longDependencySnapshot.dependencies = [longDependency]
        var finalSnapshot = displaySnapshot
        var fixtureLabel = "built-in overview"
        if let fixture = ProcessInfo.processInfo.environment["FX_MANAGER_FIXTURE"] {
            guard let data = try? Data(contentsOf: URL(fileURLWithPath: fixture)),
                  let liveSnapshot = try? JSONDecoder().decode(Snapshot.self, from: data) else {
                fatalError("FX_MANAGER_FIXTURE could not be read as an overview snapshot: \(fixture)")
            }
            finalSnapshot = liveSnapshot
            fixtureLabel = fixture
        }
        var scenarios: [(name: String, snapshot: Snapshot, isBuiltInLongFixture: Bool)] = [
            ("built-in overview", displaySnapshot, false),
            ("long dependency/path", longDependencySnapshot, true),
        ]
        if ProcessInfo.processInfo.environment["FX_MANAGER_FIXTURE"] != nil {
            scenarios.append((fixtureLabel, finalSnapshot, false))
        }
        let productionFixturePath = ProcessInfo.processInfo.environment["FX_MANAGER_PRODUCTION_FIXTURE"]
        var productionSnapshot: Snapshot?
        if let path = productionFixturePath {
            guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
                  let liveSnapshot = try? JSONDecoder().decode(Snapshot.self, from: data) else {
                fatalError("FX_MANAGER_PRODUCTION_FIXTURE could not be read as an overview snapshot: \(path)")
            }
            let actualIDs = liveSnapshot.services.map(\.id)
            guard ids.allSatisfy(actualIDs.contains) else {
                fatalError("production fixture does not include all managed service rows")
            }
            productionSnapshot = liveSnapshot
            scenarios.append(("production snapshot: \(path)", liveSnapshot, false))
        }
        func allMenus(_ menu: NSMenu) -> [NSMenu] { [menu] + menu.items.compactMap(\.submenu).flatMap(allMenus) }
        func allMenuItems(_ items: [NSMenuItem]) -> [NSMenuItem] { items + items.compactMap(\.submenu).flatMap { allMenuItems($0.items) } }
        guard let window = managerWindow, let scroll = managerScroll, let stack = managerStack else { fatalError("manager window is missing") }
        func assertLayout(_ name: String, expanded: Bool) {
            window.contentView?.layoutSubtreeIfNeeded()
            RunLoop.main.run(until: Date().addingTimeInterval(0.04))
            guard abs(window.frame.width - CGFloat(requestedWidth)) <= 1,
                  abs((scroll.documentView?.frame.width ?? 0) - scroll.contentView.bounds.width) <= 1 else {
                fatalError("\(name): frame/document width mismatch after makeKeyAndOrderFront: \(window.frame)")
            }
            for style in [NSScroller.Style.legacy, .overlay] {
                scroll.scrollerStyle = style
                window.contentView?.layoutSubtreeIfNeeded(); window.displayIfNeeded()
                RunLoop.main.run(until: Date().addingTimeInterval(0.03))
                guard abs(window.frame.width - CGFloat(requestedWidth)) <= 1,
                      abs((scroll.documentView?.frame.width ?? 0) - scroll.contentView.bounds.width) <= 1 else {
                    fatalError("\(name), \(style), expanded=\(expanded): frame \(window.frame), viewport \(scroll.contentView.bounds)")
                }
                print("layout scenario: \(name), \(Int(requestedWidth))pt, \(style) scrollers, expanded=\(expanded), frame \(window.frame)")
            }
        }
        for (name, scenarioSnapshot, isBuiltInLongFixture) in scenarios {
            snapshot = scenarioSnapshot
            expandedServiceDetails.removeAll(); expandedSectionDetails.removeAll()
            updateManagerWindow()
            rebuildMenu(force: true)
            let scenarioMenus = allMenus(menu)
            guard scenarioMenus.allSatisfy({ $0.size.width <= 480 }) else {
                fatalError("\(name): native menu/submenu exceeded 480 pt: \(scenarioMenus.map { $0.size.width })")
            }
            if isBuiltInLongFixture {
                guard let menuDetail = allMenuItems(menu.items).first(where: { $0.toolTip == longDependency.detail }),
                      menuDetail.title.hasPrefix("超長診斷") else {
                    fatalError("\(name): full dependency detail tooltip missing from nested menu")
                }
            }
            window.setFrame(NSRect(x: 20, y: 20, width: requestedWidth, height: 700), display: true)
            window.makeKeyAndOrderFront(nil)
            window.contentView?.layoutSubtreeIfNeeded()
            if isBuiltInLongFixture {
                if let dependencyToggle = findButton(in: stack, id: longDependency.id) { dependencyToggle.performClick(nil) }
                guard let detail = findTextField(in: stack, containing: "Office SSH endpoint"),
                      let heading = stack.arrangedSubviews.compactMap({ $0 as? NSTextField }).first(where: { $0.stringValue == "Office Tailscale SSH：\(label(longDependency.state))" }) else {
                    fatalError("\(name): dependency heading/detail missing")
                }
                guard detail.stringValue == longDependency.detail, detail.lineBreakMode == .byCharWrapping,
                      detail.maximumNumberOfLines == 0, detail.frame.height > heading.frame.height,
                      detail.frame.width <= scroll.contentView.bounds.width + 1 else {
                    fatalError("\(name): dependency detail did not wrap fully within the viewport")
                }
            }
            if let first = scenarioSnapshot.services.first, let button = findButton(in: stack, id: first.id) {
                button.performClick(nil)
                guard expandedServiceDetails.contains(first.id) else { fatalError("\(name): service details did not expand") }
            }
            for section in ["cot", "pull"] {
                if let button = findButton(in: stack, id: "section-\(section)") {
                    button.performClick(nil)
                    guard expandedSectionDetails.contains(section) else { fatalError("\(name): \(section) details did not expand") }
                }
            }
            assertLayout(name, expanded: true)
            if let first = scenarioSnapshot.services.first, let button = findButton(in: stack, id: first.id) {
                button.performClick(nil)
                guard !expandedServiceDetails.contains(first.id) else { fatalError("\(name): service details did not collapse") }
            }
            for section in ["cot", "pull"] {
                if expandedSectionDetails.contains(section), let button = findButton(in: stack, id: "section-\(section)") {
                    button.performClick(nil)
                    guard !expandedSectionDetails.contains(section) else { fatalError("\(name): \(section) details did not collapse") }
                }
            }
            assertLayout(name, expanded: false)
        }
        snapshot = productionSnapshot ?? finalSnapshot
        expandedServiceDetails.removeAll(); expandedSectionDetails.removeAll()
        updateManagerWindow()
        window.setFrame(NSRect(x: 20, y: 20, width: requestedWidth, height: 700), display: true)
        window.makeKeyAndOrderFront(nil)
        window.contentView?.layoutSubtreeIfNeeded()
        RunLoop.main.run(until: Date().addingTimeInterval(0.04))
        var windowScreenshotSucceeded = false
        if let path = ProcessInfo.processInfo.environment["FX_LAYOUT_SCREENSHOT"] {
            window.displayIfNeeded()
            let process = Process(); process.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
            process.arguments = ["-x", "-o", "-l", String(window.windowNumber), path]
            do {
                try process.run(); process.waitUntilExit()
                windowScreenshotSucceeded = process.terminationStatus == 0 && FileManager.default.fileExists(atPath: path)
            } catch { fputs("window screenshot unavailable: \(error)\n", stderr) }
            print(windowScreenshotSucceeded ? "management screenshot capture succeeded" : "management screenshot capture unavailable; layout assertions passed")
        }
        rebuildMenu(force: true)
        let measuredMenus = allMenus(menu)
        guard measuredMenus.allSatisfy({ $0.size.width <= 480 }) else {
            fatalError("native menu or submenu exceeds 480 pt: \(measuredMenus.map { $0.size.width })")
        }
        print("native menu width cap: max \(measuredMenus.map(\.size.width).max() ?? 0)pt / 480pt")
        if let path = ProcessInfo.processInfo.environment["FX_MENU_SCREENSHOT"] {
            if ProcessInfo.processInfo.environment["FX_LAYOUT_SCREENSHOT"] != nil && !windowScreenshotSucceeded {
                print("native menu popup skipped because the window capture failed; menu width assertions passed")
            } else {
                statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
                statusItem.button?.title = "FX · 管理"
                rebuildMenu(force: true)
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self] in
                    guard let self else { return }
                    let infos = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] ?? []
                    let menuWindow = infos.first { info in
                        guard let layer = info[kCGWindowLayer as String] as? Int, layer > 0,
                              let bounds = info[kCGWindowBounds as String] as? [String: Any],
                              let width = bounds["Width"] as? Double, let height = bounds["Height"] as? Double else { return false }
                        return width <= 480 && height >= 200
                    }
                    guard let windowNumber = menuWindow?[kCGWindowNumber as String] as? Int else {
                        fputs("native menu screenshot unavailable (no on-screen menu window): \(infos.filter { (($0[kCGWindowLayer as String] as? Int) ?? 0) > 0 }.prefix(6))\n", stderr)
                        self.menu.cancelTracking(); return
                    }
                    let process = Process(); process.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
                    process.arguments = ["-x", "-l", String(windowNumber), path]
                    do { try process.run(); process.waitUntilExit() } catch { fputs("native menu screenshot unavailable: \(error)\n", stderr) }
                    self.menu.cancelTracking()
                }
                menu.popUp(positioning: nil, at: NSPoint(x: 0, y: statusItem.button?.bounds.maxY ?? 0), in: statusItem.button)
            }
        }
        print("management layout \(Int(requestedWidth)) pt: bounds and details workflow passed")
    }
    private func findButton(in view: NSView, id: String) -> NSButton? {
        if let button = view as? NSButton, button.identifier?.rawValue == id { return button }
        for child in view.subviews { if let found = findButton(in: child, id: id) { return found } }
        return nil
    }
    private func findButton(in view: NSView, title: String) -> NSButton? {
        if let button = view as? NSButton, button.title == title { return button }
        for child in view.subviews { if let found = findButton(in: child, title: title) { return found } }
        return nil
    }
    private func findTextField(in view: NSView, containing text: String) -> NSTextField? {
        if let field = view as? NSTextField, field.stringValue.contains(text) { return field }
        for child in view.subviews { if let found = findTextField(in: child, containing: text) { return found } }
        return nil
    }
#endif
    private func localizedAction(_ s: String) -> String { ["start":"啟動", "stop":"停止", "restart":"重啟"].first { $0.key == s }?.value ?? s }
    private func label(_ s: String) -> String { ["ready":"正常", "degraded":"部分異常", "running":"運行中（遠端待確認）", "uncertain":"待確認", "stopped":"已停止", "healthy":"正常", "unmanaged":"未託管", "error":"異常", "starting":"啟動中", "stopping":"停止中", "busy":"忙碌", "unknown":"未知", "available":"可用", "unavailable":"不可用", "idle":"閒置"].first { $0.key == s.lowercased() }?.value ?? s }
    private func short(_ s: String) -> String { ["ready":"正常", "normal":"正常", "healthy":"正常", "success":"正常", "green":"正常", "degraded":"注意", "warning":"注意", "attention":"注意", "running":"運行中", "waiting":"等待中", "stopped":"停止", "error":"故障", "failure":"故障", "critical":"故障", "unknown":"未知", "checking":"等待中", "info":"資訊"].first { $0.key == s.lowercased() }?.value ?? menuText(s, limit: 10) }
    private func icon(_ s: String) -> String { ["ready":"checkmark.circle.fill", "normal":"checkmark.circle.fill", "healthy":"checkmark.circle.fill", "success":"checkmark.circle.fill", "green":"checkmark.circle.fill", "degraded":"exclamationmark.circle.fill", "warning":"exclamationmark.circle.fill", "attention":"exclamationmark.circle.fill", "yellow":"exclamationmark.circle.fill", "error":"exclamationmark.circle.fill", "failure":"exclamationmark.circle.fill", "critical":"exclamationmark.circle.fill", "red":"exclamationmark.circle.fill", "stopped":"circle.dashed", "gray":"circle.dashed", "waiting":"hourglass.circle", "running":"arrow.triangle.2.circlepath.circle.fill", "info":"info.circle.fill", "blue":"info.circle.fill", "unknown":"questionmark.circle", "checking":"hourglass.circle"].first { $0.key == s.lowercased() }?.value ?? "questionmark.circle" }
    private func tint(_ s: String) -> NSColor {
        switch s.lowercased() {
        case "ready", "healthy", "success", "normal", "green": return statusColor("normal")
        case "stopped", "starting", "stopping", "running", "waiting", "grayblue", "gray", "neutral", "checking": return statusColor("waiting")
        case "error", "critical", "failure", "red": return statusColor("failure")
        default: return statusColor("attention")
        }
    }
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
