#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd -P)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/module-cache"
cat > "$TMP/relay_test.swift" <<'SWIFT'
import Foundation

@main struct RelayBoundaryTest {
    static func main() {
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
"$TMP/relay_test"
