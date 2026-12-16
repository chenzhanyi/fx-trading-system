#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/root/.venv/bin" "$TMP/root/scripts"
if [ -x "$ROOT/.venv/bin/python" ]; then
    SOURCE_PYTHON="$ROOT/.venv/bin/python"
else
    SOURCE_PYTHON="$(python3 -c 'import sys; print(sys.executable)')"
fi
ln -s "$SOURCE_PYTHON" "$TMP/root/.venv/bin/python"
cat > "$TMP/root/scripts/system_manager.py" <<'PY'
import json, os, signal, sys, time
mode = os.environ.get("FX_MOCK_MODE")
if mode == "busy":
    print(json.dumps({"ok": True, "overall": "running", "services": [], "busy": {"state":"running", "action":"restart", "services":["console"]}, "dependencies":[{"id":"remote-cancel-uncertain","name":"遠端取消確認","state":"uncertain","detail":"mock"}]}), flush=True)
elif mode == "failure":
    print(json.dumps({"ok": False, "message":"partial failure", "overall":"degraded", "services":[], "busy":{"state":"partial_failure","services":["console"]}, "dependencies":[]}), flush=True)
    sys.exit(1)
else:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print("partial-before-timeout", flush=True)
    time.sleep(30)
PY
cat > "$TMP/runner_test.swift" <<'SWIFT'
import Foundation
struct Dep: Decodable { var id: String }
struct Busy: Decodable { var state: String?; var action: String? }
struct Snapshot: Decodable { var ok: Bool; var message: String?; var busy: Busy?; var dependencies: [Dep] = [] }
@main struct TestRunner {
    static func checkGenflowCommand(root: String) {
        let python = root + "/.venv/bin/python"
        let state = root + "/.cache/service-manager/services/genflow"
        let wrapper = [python, root + "/scripts/service_runner.py", "--managed", "--service", "genflow",
                       "--lock-file", state + ".lock", "--state-file", state + ".json",
                       "--wait-host", "127.0.0.1", "--wait-port", "0", "--"]
        let command = wrapper + [python, "-u", "-m", "fx", "genflow", "serve"]
        precondition(ServiceHost.validatedCommand(service: "genflow", command: command, root: root) == command)
        var wrongPort = command
        wrongPort[12] = "8790"
        for invalid in [command + ["--extra"], wrapper + [python, "-u", "-m", "fx", "serve"], wrongPort] {
            precondition(ServiceHost.validatedCommand(service: "genflow", command: invalid, root: root) == nil)
        }
        precondition(ServiceHost.validatedCommand(service: "console", command: command, root: root) == nil)
        precondition(ServiceHost.validatedCommand(service: "genflow", command: command, root: root + "/other") == nil)
        print("genflow command whitelist: passed")
        let research = command.map { $0.replacingOccurrences(of: "genflow", with: "research") }
        precondition(ServiceHost.validatedCommand(service: "research", command: research, root: root) == research)
        for bad in [command, research + ["--extra"], Array(research.dropLast()) + ["status"]] {
            precondition(ServiceHost.validatedCommand(service: "research", command: bad, root: root) == nil)
        }
        print("research command whitelist: passed")
    }
    static func main() {
        let root = CommandLine.arguments[1]
        checkGenflowCommand(root: root)
        for mode in ["busy", "failure", "timeout"] {
            var finished = false
            SystemManagerCLI.run(root: root, args: ["status"], timeout: mode == "timeout" ? 0.5 : 5, environment: ["FX_MOCK_MODE": mode]) { result in
                defer { finished = true }
                switch result {
                case .failure(let e): fatalError("runner failed for \(mode): \(e)")
                case .success(let output):
                    if mode == "timeout" { precondition(output.timedOut); precondition(String(data: output.stdout, encoding: .utf8)!.contains("partial-before-timeout")) }
                    else {
                        let s = try! JSONDecoder().decode(Snapshot.self, from: output.stdout)
                        if mode == "busy" { precondition(s.busy?.state == "running" && s.dependencies.first?.id == "remote-cancel-uncertain") }
                        else { precondition(output.status == 1 && !s.ok && s.message == "partial failure" && s.busy?.state == "partial_failure") }
                    }
                    print("\(mode): passed")
                }
            }
            while !finished { RunLoop.current.run(until: Date().addingTimeInterval(0.02)) }
        }
    }
}
SWIFT
mkdir -p "$TMP/swift-module-cache"
swiftc -module-cache-path "$TMP/swift-module-cache" "$ROOT/apps/SystemManager/SystemManagerCLI.swift" \
    "$ROOT/apps/SystemManager/ServiceHost.swift" "$TMP/runner_test.swift" -o "$TMP/runner_test"
"$TMP/runner_test" "$TMP/root"
"$ROOT/scripts/test_service_host_relay.sh"
