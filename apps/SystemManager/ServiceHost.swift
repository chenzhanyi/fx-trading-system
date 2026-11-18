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
        environment["PATH"] = NSHomeDirectory() + "/.npm-global/bin:/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        environment["HOME"] = NSHomeDirectory()
        environment["USER"] = NSUserName()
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

    private static func validate(service: String, command: [String]) -> Bool {
        let python = projectRoot + "/.venv/bin/python"
        guard command.first == python else { return false }
        switch service {
        case "console": return Array(command.dropFirst()) == ["-u", "-m", "fx", "serve"]
        case "bridge": return Array(command.dropFirst()) == ["-u", "-m", "fx", "bridge"]
        case "shadow": return Array(command.dropFirst()) == ["-u", "-m", "fx", "shadow", "run"]
        case "relay-demo":
            return command == [python, projectRoot + "/scripts/service_runner.py", "--",
                              python, projectRoot + "/scripts/bridge_ssh_relay.py", "windows-mt4"]
        case "relay-office":
            guard command.count > 6,
                  command[1] == projectRoot + "/scripts/service_runner.py",
                  command[2] == "--" else { return false }
            let ssh = Array(command.dropFirst(3))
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
        default: return false
        }
    }

}
