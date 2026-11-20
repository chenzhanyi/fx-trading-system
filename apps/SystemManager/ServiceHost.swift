import Darwin
import Foundation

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
        guard !projectRoot.isEmpty, validate(service: service, command: command) else {
            fail("不允許的服務命令；請使用已安裝的管理 App 與固定專案目錄")
        }

        signal(SIGTERM, SIG_IGN)
        signal(SIGINT, SIG_IGN)
        installSignalHandler(SIGTERM)
        installSignalHandler(SIGINT)

        let process = Process()
        process.executableURL = URL(fileURLWithPath: command[0])
        process.arguments = Array(command.dropFirst())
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
        terminateServiceProcessGroup(command: command, supervisorPID: process.processIdentifier, instanceID: instanceID)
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

    private static func validate(service: String, command: [String]) -> Bool {
        let python = projectRoot + "/.venv/bin/python"
        guard command.count >= 14, command.first == python,
              command[1] == projectRoot + "/scripts/service_runner.py",
              command[2] == "--managed", command[3] == "--service", command[4] == service,
              command[5] == "--lock-file", command[7] == "--state-file",
              command[9] == "--wait-host", command[11] == "--wait-port",
              command[13] == "--" else { return false }
        let expectedServices = projectRoot + "/.cache/service-manager/services/"
        guard command[6] == expectedServices + service + ".lock",
              command[8] == expectedServices + service + ".json",
              let waitPort = Int(command[12]), (0...65535).contains(waitPort),
              waitPort == 0 || isLocalBridgeAddress(command[10]) else { return false }
        let inner = Array(command.dropFirst(14))
        switch service {
        case "console": return inner == [python, "-u", "-m", "fx", "serve"]
        case "bridge": return inner == [python, "-u", "-m", "fx", "bridge"]
        case "shadow": return inner == [python, "-u", "-m", "fx", "shadow", "run"]
        case "relay-demo":
            return inner == [python, projectRoot + "/scripts/bridge_ssh_relay.py", "windows-mt4"]
        case "relay-office":
            guard inner.count > 3 else { return false }
            let ssh = inner
            guard ssh.first.map({ URL(fileURLWithPath: $0).lastPathComponent == "ssh" }) == true,
                  ssh.contains("-T"), ssh.contains("-o"),
                  ssh.contains("StrictHostKeyChecking=yes"),
                  ssh.contains(where: { $0.hasPrefix("UserKnownHostsFile=") }),
                  ssh.contains("IdentitiesOnly=yes"), ssh.contains("PasswordAuthentication=no"),
                  ssh.contains("ForwardAgent=no"), ssh.contains(where: { $0.hasPrefix("-i") || $0 == "-i" }) else { return false }
            guard !ssh.contains(where: { $0.contains("\0") || $0.contains("\n") || $0.contains(";") || $0.contains("|") || $0.contains("$(`") }) else { return false }
            guard ssh.contains("-N"), ssh.contains("-R"), ssh.contains("ExitOnForwardFailure=yes"),
                  ssh.contains("ServerAliveCountMax=2"), let remoteForwardIndex = ssh.firstIndex(of: "-R"),
                  remoteForwardIndex + 1 < ssh.count,
                  let remotePort = Int(ssh[remoteForwardIndex + 1].split(separator: ":").last ?? ""),
                  (1...65535).contains(remotePort), ssh[remoteForwardIndex + 1].hasPrefix("127.0.0.1:80:127.0.0.1:"),
                  let destination = ssh.last, destination.contains("@") else { return false }
            return true
        case "cot-poll":
            return inner == [python, "-u", "-m", "fx.operations.cot_service", "poll-daemon", "--interval-seconds", "900"]
        case "cot-sync":
            return inner == [python, "-u", "-m", "fx.operations.cot_service", "sync-daemon", "--host", "windows-mt4", "--interval-seconds", "900"]
        default: return false
        }
    }

    private static func isLocalBridgeAddress(_ value: String) -> Bool {
        if value == "localhost" || value == "127.0.0.1" { return true }
        let parts = value.split(separator: ".").compactMap { Int($0) }
        guard parts.count == 4, parts.allSatisfy({ (0...255).contains($0) }) else { return false }
        return parts[0] == 10 || (parts[0] == 192 && parts[1] == 168)
            || (parts[0] == 172 && (16...31).contains(parts[1]))
            || (parts[0] == 169 && parts[1] == 254)
    }

}
