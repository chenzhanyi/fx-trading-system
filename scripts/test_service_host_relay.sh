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
            "identity_file": "/tmp/id_ed25519", "known_hosts_file": "/tmp/known_hosts",
            "connect_timeout_s": 9, "bridge_port": 8791, "wait_host": "127.0.0.1",
            "host_key_alias": "office-node",
        ]
        let data = try! JSONSerialization.data(withJSONObject: config)
        let expected = [
            "/usr/bin/ssh", "-F", "/dev/null", "-T", "-p", "2222",
            "-o", "StrictHostKeyChecking=yes", "-o", "UserKnownHostsFile=/tmp/known_hosts",
            "-o", "GlobalKnownHostsFile=none", "-o", "HostKeyAlias=office-node",
            "-o", "IdentitiesOnly=yes", "-o", "PasswordAuthentication=no",
            "-o", "KbdInteractiveAuthentication=no", "-o", "ForwardAgent=no",
            "-o", "RequestTTY=no", "-o", "ConnectTimeout=9", "-o", "ServerAliveInterval=5",
            "-o", "ConnectionAttempts=1", "-i", "/tmp/id_ed25519", "-o", "BatchMode=yes",
            "-N", "-R", "127.0.0.1:80:127.0.0.1:8791", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveCountMax=2", "office-user@100.64.1.2",
        ]
        precondition(ServiceHost.validateOfficeRelay(expected, configData: data))
        precondition(!ServiceHost.validateOfficeRelay(["/tmp/ssh"] + expected.dropFirst(), configData: data))
        precondition(!ServiceHost.validateOfficeRelay(expected + ["-v"], configData: data))
        var reordered = expected
        reordered.swapAt(7, 8)
        precondition(!ServiceHost.validateOfficeRelay(reordered, configData: data))
        print("Office relay argv whitelist: passed")
    }
}
SWIFT
swiftc -module-cache-path "$TMP/module-cache" "$ROOT/apps/SystemManager/ServiceHost.swift" "$TMP/relay_test.swift" -o "$TMP/relay_test"
"$TMP/relay_test"
