import Foundation
import Darwin

struct CLIOutput { let stdout: Data; let stderr: Data; let status: Int32?; let timedOut: Bool }

enum SystemManagerCLI {
    static func run(root: String, args: [String], timeout: TimeInterval, environment: [String: String] = [:], completion: @escaping (Result<CLIOutput, Error>) -> Void) {
        DispatchQueue.global(qos: .utility).async {
            let process = Process()
            process.executableURL = URL(fileURLWithPath: root + "/.venv/bin/python")
            process.arguments = [root + "/scripts/system_manager.py", "--json"] + args
            process.currentDirectoryURL = URL(fileURLWithPath: root)
            process.environment = ProcessInfo.processInfo.environment.merging(environment) { _, new in new }
            let out = Pipe(), err = Pipe(); process.standardOutput = out; process.standardError = err
            let lock = NSLock(); var stdout = Data(); var stderr = Data()
            let eof = DispatchGroup(); eof.enter(); eof.enter()
            func drain(_ handle: FileHandle, isError: Bool) {
                let eofLock = NSLock(); var ended = false
                handle.readabilityHandler = { h in
                    let chunk = h.availableData
                    guard !chunk.isEmpty else {
                        h.readabilityHandler = nil
                        eofLock.lock(); if !ended { ended = true; eof.leave() }; eofLock.unlock()
                        return
                    }
                    lock.lock(); defer { lock.unlock() }
                    if isError { if stderr.count < 32768 { stderr.append(chunk.prefix(32768 - stderr.count)) } }
                    else if stdout.count < 1_048_576 { stdout.append(chunk.prefix(1_048_576 - stdout.count)) }
                }
            }
            drain(out.fileHandleForReading, isError: false); drain(err.fileHandleForReading, isError: true)
            let exited = DispatchSemaphore(value: 0)
            process.terminationHandler = { _ in exited.signal() }
            do {
                try process.run(); out.fileHandleForWriting.closeFile(); err.fileHandleForWriting.closeFile()
                var didExit = exited.wait(timeout: .now() + timeout) == .success
                let timedOut = !didExit
                if timedOut {
                    process.terminate()
                    didExit = exited.wait(timeout: .now() + 2) == .success
                    if !didExit && process.isRunning {
                        _ = kill(process.processIdentifier, SIGKILL)
                        didExit = exited.wait(timeout: .now() + 1) == .success
                    }
                }
                // EOF is collected separately because descendants may inherit a pipe.
                _ = eof.wait(timeout: .now() + 1)
                lock.lock(); let capturedOut = stdout, capturedErr = stderr; lock.unlock()
                guard didExit else {
                    DispatchQueue.main.async { completion(.failure(NSError(domain: "FXManager", code: 2, userInfo: [NSLocalizedDescriptionKey: "管理程序在強制結束後仍未退出；無法確認服務狀態。"]))) }
                    return
                }
                let output = CLIOutput(stdout: capturedOut, stderr: capturedErr, status: process.terminationStatus, timedOut: timedOut)
                DispatchQueue.main.async { completion(.success(output)) }
            } catch { DispatchQueue.main.async { completion(.failure(error)) } }
        }
    }
}
