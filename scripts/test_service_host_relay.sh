#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/module-cache"
FIXTURE="$TMP/isolated-checkout"
mkdir -p "$FIXTURE/src" "$FIXTURE/scripts" "$FIXTURE/config" "$FIXTURE/.venv/bin"
cp -R "$ROOT/src/fx" "$FIXTURE/src/"
cp "$ROOT/scripts/service_runner.py" "$FIXTURE/scripts/"
PYTHON="${H4_TEST_PYTHON:-}"
if [[ -z "$PYTHON" ]]; then
    if [[ -x "$ROOT/.venv/bin/python" ]]; then
        PYTHON="$ROOT/.venv/bin/python"
    else
        PYTHON="$(command -v python3)"
    fi
fi
printf '#!/bin/bash\nexec %q "$@"\n' "$PYTHON" > "$FIXTURE/.venv/bin/python"
chmod +x "$FIXTURE/.venv/bin/python"
cat > "$FIXTURE/config/settings.yaml" <<'YAML'
bridge:
  bind: 127.0.0.1
  port: 8791
backtest: {}
shadow:
  workers:
    windows-office:
      host: 100.64.1.2
      user: office-user
      port: 2222
      identity_file: ${H4_FIXTURE_DIR}/identity
      known_hosts_file: ${H4_FIXTURE_DIR}/known_hosts
      connect_timeout_s: 9
      host_key_alias: office-node
      enabled: true
YAML
H4_FIXTURE_DIR="/nonexistent/Office Keys" PATH=/usr/bin:/bin "$PYTHON" -B -I - "$FIXTURE" > "$TMP/baseline-argv.json" <<'PY'
import json, sys
sys.path.insert(0, sys.argv[1] + "/src")
from fx.data.config import settings
from fx.shadow.hosts import load_hosts
settings = settings()
host = load_hosts(settings)["windows-office"]
base = host._base_command(batch=True)
clean = []
index = 0
while index < len(base):
    if base[index:index + 2] == ["-o", "ClearAllForwardings=yes"]:
        index += 2
        continue
    clean.append(base[index])
    index += 1
port = int((settings.get("bridge") or {}).get("port", 8790))
argv = clean[:-1] + ["-N", "-R", f"127.0.0.1:80:127.0.0.1:{port}",
                     "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveCountMax=2", host.destination]
print(json.dumps(argv))
PY
H4_FIXTURE_DIR="/nonexistent/Office Keys" PATH=/usr/bin:/bin "$PYTHON" -B -I - "$FIXTURE" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1] + "/src")
from fx.data.config import settings
from fx.operations.office_relay import office_relay_config, write_office_relay_record
cfg = office_relay_config(settings())
assert cfg.unresolved_paths == ()
path = Path(sys.argv[1]) / ".cache/service-manager/office-relay-paths.json"
write_office_relay_record(path, cfg)
PY
cat > "$TMP/relay_test.swift" <<'SWIFT'
import Foundation

@main struct RelayBoundaryTest {
    static func main() {
        guard let fixtureRoot = ProcessInfo.processInfo.environment["H4_FIXTURE_ROOT"],
              let baselinePath = ProcessInfo.processInfo.environment["H4_BASELINE_ARGV"],
              let configData = ServiceHost.officeRelayConfigData(root: fixtureRoot),
              let baselineData = try? Data(contentsOf: URL(fileURLWithPath: baselinePath)),
              let fixtureBaseline = try? JSONDecoder().decode([String].self, from: baselineData) else {
            fatalError("isolated Office relay settings query / baseline fixture required")
        }
        if let expandedDir = ProcessInfo.processInfo.environment["H4_FIXTURE_DIR"] {
            var expandedArgv = fixtureBaseline
            expandedArgv[expandedArgv.firstIndex(of: "/nonexistent/Office Keys/identity")!] = expandedDir + "/identity"
            expandedArgv[expandedArgv.firstIndex(of: "UserKnownHostsFile=/nonexistent/Office Keys/known_hosts")!] = "UserKnownHostsFile=" + expandedDir + "/known_hosts"
            precondition(ServiceHost.validateOfficeRelay(expandedArgv, configData: configData))
            precondition(!ServiceHost.validateOfficeRelay(fixtureBaseline, configData: configData))
            print("Office relay current environment overrides stale path receipt: passed")
            return
        }
        precondition(fixtureBaseline[0] == "/usr/bin/ssh")
        precondition(fixtureBaseline[fixtureBaseline.firstIndex(of: "-i")! + 1] == "/nonexistent/Office Keys/identity")
        precondition(fixtureBaseline.first(where: { $0.hasPrefix("UserKnownHostsFile=") }) == "UserKnownHostsFile=/nonexistent/Office Keys/known_hosts")
        let receiptURL = URL(fileURLWithPath: fixtureRoot + "/.cache/service-manager/office-relay-paths.json")
        let receiptData = try! Data(contentsOf: receiptURL)
        let settingsURL = URL(fileURLWithPath: fixtureRoot + "/config/settings.yaml")
        let settingsData = try! Data(contentsOf: settingsURL)
        func restoreReceipt(_ data: Data) {
            try! data.write(to: receiptURL)
            try! FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: receiptURL.path)
        }
        try! FileManager.default.removeItem(at: receiptURL)
        precondition(ServiceHost.officeRelayConfigData(root: fixtureRoot) == nil)
        restoreReceipt(receiptData)
        try! Data("not-json".utf8).write(to: receiptURL)
        try! FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: receiptURL.path)
        precondition(ServiceHost.officeRelayConfigData(root: fixtureRoot) == nil)
        restoreReceipt(receiptData)
        var tamperedReceipt = try! JSONSerialization.jsonObject(with: receiptData) as! [String: Any]
        tamperedReceipt["identity_file"] = "/tmp/attacker-identity"
        try! JSONSerialization.data(withJSONObject: tamperedReceipt).write(to: receiptURL)
        try! FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: receiptURL.path)
        precondition(ServiceHost.officeRelayConfigData(root: fixtureRoot) == nil)
        restoreReceipt(receiptData)
        let changedSettings = String(data: settingsData, encoding: .utf8)!.replacingOccurrences(of: "office-node", with: "changed-node")
        try! Data(changedSettings.utf8).write(to: settingsURL)
        precondition(ServiceHost.officeRelayConfigData(root: fixtureRoot) == nil)
        try! settingsData.write(to: settingsURL)
        precondition(ServiceHost.officeRelayConfigData(root: fixtureRoot) != nil)
        let wrappedPrefix = [fixtureRoot + "/.venv/bin/python", fixtureRoot + "/scripts/service_runner.py",
                             "--managed", "--service", "relay-office", "--lock-file",
                             fixtureRoot + "/.cache/service-manager/services/relay-office.lock", "--state-file",
                             fixtureRoot + "/.cache/service-manager/services/relay-office.json", "--wait-host",
                             "127.0.0.1", "--wait-port", "8791", "--"]
        let wrappedFixtureBaseline = wrappedPrefix + fixtureBaseline
        precondition(ServiceHost.validateOfficeRelay(fixtureBaseline, configData: configData))
        precondition(ServiceHost.validateOfficeManagedRelay(wrappedFixtureBaseline, root: fixtureRoot, configData: configData))
        var altered = wrappedFixtureBaseline
        altered.insert("-v", at: altered.count - 1)
        precondition(!ServiceHost.validateOfficeManagedRelay(altered, root: fixtureRoot, configData: configData))
        altered = wrappedFixtureBaseline
        altered.swapAt(16, 17)
        precondition(!ServiceHost.validateOfficeManagedRelay(altered, root: fixtureRoot, configData: configData))
        altered = wrappedFixtureBaseline
        altered[14] = "/tmp/ssh"
        precondition(!ServiceHost.validateOfficeManagedRelay(altered, root: fixtureRoot, configData: configData))
        altered = wrappedFixtureBaseline
        altered[altered.firstIndex(of: "-i")! + 1] = "-o"
        precondition(!ServiceHost.validateOfficeManagedRelay(altered, root: fixtureRoot, configData: configData))
        let config: [String: Any] = [
            "endpoint": "office-user@100.64.1.2", "ssh_port": 2222,
            "identity_file": "/private/tmp/id_ed25519", "known_hosts_file": "/private/tmp/known_hosts",
            "connect_timeout_s": 9, "bridge_port": 8791, "wait_host": "127.0.0.1",
            "host_key_alias": "office-node",
        ]
        let data = try! JSONSerialization.data(withJSONObject: config)
        let expected = [
            "/usr/bin/ssh", "-F", "/dev/null", "-T", "-p", "2222",
            "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=/private/tmp/known_hosts",
            "-o", "GlobalKnownHostsFile=none", "-o", "HostKeyAlias=office-node",
            "-o", "IdentitiesOnly=yes", "-o", "PasswordAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no", "-o", "ForwardAgent=no",
            "-o", "RequestTTY=no", "-o", "ConnectTimeout=9", "-o", "ServerAliveInterval=5",
            "-o", "ConnectionAttempts=1", "-i", "/private/tmp/id_ed25519", "-o", "BatchMode=yes",
            "-N", "-R", "127.0.0.1:80:127.0.0.1:8791", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveCountMax=2", "office-user@100.64.1.2",
        ]
        precondition(ServiceHost.validateOfficeRelay(expected, configData: data))
        let baseline = [
            "/usr/bin/ssh", "-T", "-p", "2222", "-o", "StrictHostKeyChecking=yes",
            "-o", "UserKnownHostsFile=/private/tmp/known_hosts", "-o", "GlobalKnownHostsFile=none",
            "-o", "HostKeyAlias=office-node", "-o", "IdentitiesOnly=yes", "-o",
            "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no", "-o",
            "ForwardAgent=no", "-o", "RequestTTY=no", "-o", "ConnectTimeout=9", "-o",
            "ServerAliveInterval=5", "-o", "ConnectionAttempts=1", "-i", "/private/tmp/id_ed25519",
            "-o", "BatchMode=yes", "-N", "-R", "127.0.0.1:80:127.0.0.1:8791", "-o",
            "ExitOnForwardFailure=yes", "-o", "ServerAliveCountMax=2", "office-user@100.64.1.2",
        ]
        precondition(ServiceHost.validateOfficeRelay(baseline, configData: data))
        precondition(!ServiceHost.validateOfficeRelay(["/tmp/ssh"] + expected.dropFirst(), configData: data))
        precondition(!ServiceHost.validateOfficeRelay(expected + ["-v"], configData: data))
        var reordered = expected
        reordered.swapAt(7, 8)
        precondition(!ServiceHost.validateOfficeRelay(reordered, configData: data))
        var badBaseline = baseline
        badBaseline.insert("-v", at: 1)
        precondition(!ServiceHost.validateOfficeRelay(badBaseline, configData: data))
        var badBaselineOrder = baseline
        badBaselineOrder.swapAt(7, 8)
        precondition(!ServiceHost.validateOfficeRelay(badBaselineOrder, configData: data))
        var spacedConfig = config
        spacedConfig["identity_file"] = "/nonexistent/Office Keys/fixture"
        spacedConfig["known_hosts_file"] = "/nonexistent/Office Keys/known hosts"
        let spacedData = try! JSONSerialization.data(withJSONObject: spacedConfig)
        var spacedArgv = expected
        spacedArgv[spacedArgv.firstIndex(of: "/private/tmp/id_ed25519")!] = "/nonexistent/Office Keys/fixture"
        spacedArgv[spacedArgv.firstIndex(of: "UserKnownHostsFile=/private/tmp/known_hosts")!] = "UserKnownHostsFile=/nonexistent/Office Keys/known hosts"
        precondition(ServiceHost.validateOfficeRelay(spacedArgv, configData: spacedData))
        let spacedBaseline = Array(spacedArgv.prefix(1)) + Array(spacedArgv.dropFirst(3))
        precondition(ServiceHost.validateOfficeRelay(spacedBaseline, configData: spacedData))
        precondition(spacedArgv[spacedArgv.firstIndex(of: "-i")! + 1] == "/nonexistent/Office Keys/fixture")
        for unsafePath in ["relative/key", "-option", "/tmp/key\r\nextra", "/tmp/key\0extra"] {
            var unsafeConfig = config
            unsafeConfig["identity_file"] = unsafePath
            var candidate = expected
            candidate[candidate.firstIndex(of: "/private/tmp/id_ed25519")!] = unsafePath
            let unsafeData = try! JSONSerialization.data(withJSONObject: unsafeConfig)
            precondition(!ServiceHost.validateOfficeRelay(candidate, configData: unsafeData))
        }
        var unresolved = config
        unresolved["unresolved_paths"] = ["identity_file"]
        precondition(!ServiceHost.validateOfficeRelay(expected, configData: try! JSONSerialization.data(withJSONObject: unresolved)))
        let root = "/tmp/fx-relay-fixture"
        let prefix = [root + "/.venv/bin/python", root + "/scripts/service_runner.py",
                      "--managed", "--service", "relay-office", "--lock-file",
                      root + "/.cache/service-manager/services/relay-office.lock", "--state-file",
                      root + "/.cache/service-manager/services/relay-office.json", "--wait-host",
                      "127.0.0.1", "--wait-port", "8791", "--"]
        let wrappedBaseline = prefix + baseline
        precondition(ServiceHost.validateOfficeManagedRelay(wrappedBaseline, root: root, configData: data))
        precondition(ServiceHost.validateOfficeManagedRelay(prefix + expected, root: root, configData: data))
        precondition(ServiceHost.validateOfficeManagedRelay(prefix + spacedBaseline, root: root, configData: spacedData))
        var substituted = wrappedFixtureBaseline
        substituted[substituted.firstIndex(of: "/nonexistent/Office Keys/identity")!] = "/tmp/attacker-identity"
        precondition(!ServiceHost.validateOfficeManagedRelay(substituted, root: fixtureRoot, configData: configData))
        substituted = wrappedFixtureBaseline
        substituted[substituted.firstIndex(of: "UserKnownHostsFile=/nonexistent/Office Keys/known_hosts")!] = "UserKnownHostsFile=/tmp/attacker-known-hosts"
        precondition(!ServiceHost.validateOfficeManagedRelay(substituted, root: fixtureRoot, configData: configData))
        var tamperedWrapper = wrappedBaseline
        tamperedWrapper[10] = "0.0.0.0"
        precondition(!ServiceHost.validateOfficeManagedRelay(tamperedWrapper, root: root, configData: data))
        tamperedWrapper = wrappedBaseline
        tamperedWrapper.append("--extra")
        precondition(!ServiceHost.validateOfficeManagedRelay(tamperedWrapper, root: root, configData: data))
        print("Office relay argv whitelist: passed")
    }
}
SWIFT
swiftc -module-cache-path "$TMP/module-cache" "$ROOT/apps/SystemManager/ServiceHost.swift" "$TMP/relay_test.swift" -o "$TMP/relay_test"
H4_FIXTURE_ROOT="$FIXTURE" H4_BASELINE_ARGV="$TMP/baseline-argv.json" env -u H4_FIXTURE_DIR "$TMP/relay_test"
H4_FIXTURE_ROOT="$FIXTURE" H4_BASELINE_ARGV="$TMP/baseline-argv.json" H4_FIXTURE_DIR="/different/Office Keys" "$TMP/relay_test"
RECEIPT="$FIXTURE/.cache/service-manager/office-relay-paths.json"
mv "$RECEIPT" "$RECEIPT.saved"
set +e
env -u H4_FIXTURE_DIR "$FIXTURE/.venv/bin/python" -I "$FIXTURE/scripts/service_runner.py" --managed --print-office-relay-config > "$TMP/helper.out" 2> "$TMP/helper.err"
HELPER_STATUS=$?
set -e
[[ "$HELPER_STATUS" -eq 78 ]]
rg -q '請使用系統管理工具重新安裝 Office relay' "$TMP/helper.err"
mv "$RECEIPT.saved" "$RECEIPT"
echo "Office relay unresolved receipt fails closed with status 78: passed"
