import Darwin
import Foundation

private struct OfficeRelayConfiguration: Decodable {
    let endpoint: String
    let ssh_port: Int
    var identity_file: String
    var known_hosts_file: String
    let connect_timeout_s: Int
    let bridge_port: Int
    let wait_host: String
    let host_key_alias: String?
    let unresolved_paths: [String]?

    func argv() -> [String]? {
        guard (1...65535).contains(ssh_port), (1...65535).contains(bridge_port),
              (1...60).contains(connect_timeout_s), identity_file.hasPrefix("/"),
              known_hosts_file.hasPrefix("/"), endpoint.filter({ $0 == "@" }).count == 1,
              !identity_file.utf8.contains(0), !identity_file.utf8.contains(10), !identity_file.utf8.contains(13),
              !known_hosts_file.utf8.contains(0), !known_hosts_file.utf8.contains(10), !known_hosts_file.utf8.contains(13),
              !endpoint.contains(where: { $0.isWhitespace || $0.isNewline }),
              host_key_alias.map({ !$0.isEmpty && !$0.contains(where: { $0.isWhitespace || $0.isNewline }) }) ?? true
        else { return nil }
        var args = ["/usr/bin/ssh", "-F", "/dev/null", "-T", "-p", String(ssh_port),
                    "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=" + known_hosts_file,
                    "-o", "GlobalKnownHostsFile=none"]
        if let host_key_alias { args += ["-o", "HostKeyAlias=" + host_key_alias] }
        args += ["-o", "IdentitiesOnly=yes", "-o", "PasswordAuthentication=no",
                 "-o", "KbdInteractiveAuthentication=no", "-o", "ForwardAgent=no",
                 "-o", "RequestTTY=no", "-o", "ConnectTimeout=" + String(connect_timeout_s),
                 "-o", "ServerAliveInterval=5", "-o", "ConnectionAttempts=1",
                 "-i", identity_file, "-o", "BatchMode=yes", "-N", "-R",
                 "127.0.0.1:80:127.0.0.1:" + String(bridge_port), "-o", "ExitOnForwardFailure=yes",
                 "-o", "ServerAliveCountMax=2", endpoint]
        return args
    }

    func baselineArgv() -> [String]? {
        guard let canonical = argv() else { return nil }
        // The original launchd plist used hosts.py's _base_command: identical
        // policy and settings, with only the later-added -F /dev/null absent.
        return Array(canonical.prefix(1)) + Array(canonical.dropFirst(3))
    }

    func canonicalArgv(matching candidate: [String]) -> [String]? {
        guard let unresolved_paths, !unresolved_paths.isEmpty else {
            guard let canonical = argv(), let baseline = baselineArgv() else { return nil }
            return candidate.elementsEqual(canonical, by: { $0.utf8.elementsEqual($1.utf8) })
                || candidate.elementsEqual(baseline, by: { $0.utf8.elementsEqual($1.utf8) }) ? canonical : nil
        }
        guard Set(unresolved_paths).count == unresolved_paths.count,
              unresolved_paths.allSatisfy({ $0 == "identity_file" || $0 == "known_hosts_file" }),
              let canonicalTemplate = argv(), let baselineTemplate = baselineArgv() else { return nil }
        for template in [canonicalTemplate, baselineTemplate] {
            guard template.count == candidate.count else { continue }
            var recovered = self
            if unresolved_paths.contains("identity_file") {
                guard let flag = template.firstIndex(of: "-i"), flag + 1 < candidate.count else { continue }
                guard Self.isSafeAbsolutePath(candidate[flag + 1]) else { continue }
                recovered.identity_file = candidate[flag + 1]
            }
            if unresolved_paths.contains("known_hosts_file") {
                guard let index = template.firstIndex(where: { $0.hasPrefix("UserKnownHostsFile=") }) else { continue }
                let prefix = "UserKnownHostsFile="
                guard candidate[index].hasPrefix(prefix) else { continue }
                let path = String(candidate[index].dropFirst(prefix.count))
                guard Self.isSafeAbsolutePath(path) else { continue }
                recovered.known_hosts_file = path
            }
            guard let canonical = recovered.argv(), let baseline = recovered.baselineArgv() else { continue }
            if candidate.elementsEqual(canonical, by: { $0.utf8.elementsEqual($1.utf8) })
                || candidate.elementsEqual(baseline, by: { $0.utf8.elementsEqual($1.utf8) }) { return canonical }
        }
        return nil
    }

    private static func isSafeAbsolutePath(_ path: String) -> Bool {
        path.hasPrefix("/") && !path.utf8.contains(0) && !path.utf8.contains(10) && !path.utf8.contains(13)
    }
}

/// Launchd entry point for managed services. Keeping the executable inside the
/// signed app bundle gives macOS Local Network privacy a stable responsible app.
enum ServiceHost {
    private static var projectRoot: String {
        Bundle.main.object(forInfoDictionaryKey: "FXProjectRoot") as? String ?? ""
    }
    private static var child: Process?
    private static var signalSources: [DispatchSourceSignal] = []
    private static let lock = NSLock()
    private static var stopping = false

    /// Returns false for ordinary menu-app startup. For `--run-service`, this
    /// method owns the service lifetime and exits with the child's status.
    @discardableResult
    static func runServiceIfRequested() -> Bool {
        let args = Array(CommandLine.arguments.dropFirst())
        guard args.first == "--run-service" else { return false }
        guard args.count >= 3 else { fail("服務參數不足") }
        let service = args[1]
        let command = Array(args.dropFirst(2))
        guard !projectRoot.isEmpty, let trustedCommand = validatedCommand(service: service, command: command) else {
            fail("不允許的服務命令；請使用已安裝的管理 App 與固定專案目錄")
        }

        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)
        installSignalHandler(SIGTERM)
        installSignalHandler(SIGINT)

        let process = Process()
        process.executableURL = URL(fileURLWithPath: trustedCommand[0])
        process.arguments = Array(trustedCommand.dropFirst())
        process.currentDirectoryURL = URL(fileURLWithPath: projectRoot, isDirectory: true)
        var environment = ProcessInfo.processInfo.environment
        let instanceID = UUID().uuidString
        environment["PATH"] = NSHomeDirectory() + "/.npm-global/bin:/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        environment["HOME"] = NSHomeDirectory()
        environment["USER"] = NSUserName()
        environment["FX_SERVICEHOST_PID"] = String(getpid())
        environment["FX_SERVICEHOST_INSTANCE_ID"] = instanceID
        process.environment = environment
        do {
            try process.run()
        } catch {
            fail("無法啟動服務：\(error.localizedDescription)")
        }
        lock.lock()
        child = process
        let terminateImmediately = stopping
        lock.unlock()
        if terminateImmediately { process.terminate() }
        process.waitUntilExit()
        terminateServiceProcessGroup(command: trustedCommand, supervisorPID: process.processIdentifier, instanceID: instanceID)
        lock.lock(); child = nil; lock.unlock()
        exit(process.terminationReason == .exit ? process.terminationStatus : 128 + Int32(SIGTERM))
    }

    private static func fail(_ message: String) -> Never {
        fputs("SystemManager: \(message)\n", stderr)
        exit(78)
    }

    private static func installSignalHandler(_ number: Int32) {
        let source = DispatchSource.makeSignalSource(signal: number, queue: .global(qos: .userInitiated))
        source.setEventHandler {
            lock.lock()
            if !stopping {
                stopping = true
                let ownedChild = child
                lock.unlock()
                ownedChild?.terminate()
            } else {
                lock.unlock()
            }
        }
        signalSources.append(source)
        source.resume()
    }

    /// service_runner owns one isolated session for its actual worker tree.
    /// If runner itself exits unexpectedly, reap any surviving SSH/worker
    /// descendants from that recorded process group before returning to launchd.
    private static func terminateServiceProcessGroup(command: [String], supervisorPID: pid_t, instanceID: String) {
        guard command.count > 8 else { return }
        let stateURL = URL(fileURLWithPath: command[8])
        guard let data = try? Data(contentsOf: stateURL),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              (object["supervisor_pid"] as? NSNumber)?.int32Value == supervisorPID,
              (object["servicehost_pid"] as? String) == String(getpid()),
              (object["servicehost_instance_id"] as? String) == instanceID,
              let raw = object["child_pid"] as? NSNumber else { return }
        let pgid = pid_t(raw.intValue)
        guard pgid > 1, getpgid(pgid) == pgid else { return }
        _ = kill(-pgid, SIGTERM)
        for _ in 0..<30 {
            if kill(-pgid, 0) != 0 { return }
            usleep(100_000)
        }
        _ = kill(-pgid, SIGKILL)
    }

    private static func validatedCommand(service: String, command: [String]) -> [String]? {
        let python = projectRoot + "/.venv/bin/python"
        guard command.count >= 14, command.first == python,
              command[1] == projectRoot + "/scripts/service_runner.py",
              command[2] == "--managed", command[3] == "--service", command[4] == service,
              command[5] == "--lock-file", command[7] == "--state-file",
              command[9] == "--wait-host", command[11] == "--wait-port",
              command[13] == "--" else { return nil }
        let expectedServices = projectRoot + "/.cache/service-manager/services/"
        guard command[6] == expectedServices + service + ".lock",
              command[8] == expectedServices + service + ".json",
              let waitPort = Int(command[12]), (0...65535).contains(waitPort),
              service == "relay-office" || waitPort == 0 || isLocalBridgeAddress(command[10]) else { return nil }
        let inner = Array(command.dropFirst(14))
        switch service {
        case "console": return inner == [python, "-u", "-m", "fx", "serve"] ? command : nil
        case "bridge": return inner == [python, "-u", "-m", "fx", "bridge"] ? command : nil
        case "shadow": return inner == [python, "-u", "-m", "fx", "shadow", "run"] ? command : nil
        case "relay-demo":
            return inner == [python, projectRoot + "/scripts/bridge_ssh_relay.py", "windows-mt4"] ? command : nil
        case "relay-office":
            guard let configData = officeRelayConfigData(root: projectRoot),
                  let officeConfig = try? JSONDecoder().decode(OfficeRelayConfiguration.self, from: configData),
                  waitPort == officeConfig.bridge_port, command[10] == officeConfig.wait_host else { return nil }
            return trustedOfficeManagedCommand(root: projectRoot, config: officeConfig, command: command)
        case "cot-poll":
            return inner == [python, "-u", "-m", "fx.operations.cot_service", "poll-daemon", "--interval-seconds", "900"] ? command : nil
        case "cot-sync":
            return inner == [python, "-u", "-m", "fx.operations.cot_service", "sync-daemon", "--host", "windows-mt4", "--interval-seconds", "900"] ? command : nil
        default: return nil
        }
    }

    /// Fetch typed, validated settings through a fixed isolated interpreter
    /// invocation. The caller's SSH argv is never used to form this request.
    static func officeRelayConfigData(root: String) -> Data? {
        let python = root + "/.venv/bin/python"
        let script = root + "/scripts/service_runner.py"
        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-I", script, "--managed", "--print-office-relay-config"]
        process.currentDirectoryURL = URL(fileURLWithPath: root, isDirectory: true)
        var env = ["HOME": NSHomeDirectory(), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"]
        env["USER"] = NSUserName()
        process.environment = env
        let output = Pipe()
        process.standardOutput = output
        process.standardError = FileHandle.nullDevice
        do { try process.run() } catch { return nil }
        try? output.fileHandleForWriting.close()
        let data = try? output.fileHandleForReading.readToEnd()
        process.waitUntilExit()
        guard process.terminationStatus == 0, let data else { return nil }
        return data
    }

    static func validateOfficeRelay(_ argv: [String], configData: Data) -> Bool {
        guard let config = try? JSONDecoder().decode(OfficeRelayConfiguration.self, from: configData) else { return false }
        return config.canonicalArgv(matching: argv) != nil
    }

    static func validateOfficeManagedRelay(_ command: [String], root: String, configData: Data) -> Bool {
        guard let config = try? JSONDecoder().decode(OfficeRelayConfiguration.self, from: configData) else { return false }
        return trustedOfficeManagedCommand(root: root, config: config, command: command) != nil
    }

    private static func trustedOfficeManagedCommand(root: String, config: OfficeRelayConfiguration,
                                                     command: [String]) -> [String]? {
        guard command.count >= 14,
              let canonicalInner = config.canonicalArgv(matching: Array(command.dropFirst(14))),
              let canonical = officeManagedCommand(root: root, config: config, inner: canonicalInner),
              (command.count == canonical.count || command.count == canonical.count - 2),
              command.prefix(14).elementsEqual(canonical.prefix(14), by: { $0.utf8.elementsEqual($1.utf8) }) else { return nil }
        return canonical
    }

    private static func officeManagedCommand(root: String, config: OfficeRelayConfiguration, inner: [String]) -> [String]? {
        guard (1...65535).contains(config.bridge_port),
              !config.wait_host.contains(where: { $0.isWhitespace || $0.isNewline }) else { return nil }
        let python = root + "/.venv/bin/python"
        let state = root + "/.cache/service-manager/services/"
        return [python, root + "/scripts/service_runner.py", "--managed", "--service", "relay-office",
                "--lock-file", state + "relay-office.lock", "--state-file", state + "relay-office.json",
                "--wait-host", config.wait_host, "--wait-port", String(config.bridge_port), "--"] + inner
    }

    private static func isLocalBridgeAddress(_ value: String) -> Bool {
        if value == "localhost" || value == "127.0.0.1" { return true }
        let components = value.split(separator: ".", omittingEmptySubsequences: false)
        guard components.count == 4,
              components.allSatisfy({ !$0.isEmpty && $0.allSatisfy(\.isNumber) }) else { return false }
        let parts = components.compactMap { Int($0) }
        guard parts.count == 4, parts.allSatisfy({ (0...255).contains($0) }) else { return false }
        return parts[0] == 10 || (parts[0] == 192 && parts[1] == 168)
            || (parts[0] == 172 && (16...31).contains(parts[1]))
            || (parts[0] == 169 && parts[1] == 254)
    }

}
