import AppKit

@main
struct LayoutHarness {
    static func main() {
        _ = NSApplication.shared
        let manager = Manager()
        manager.runLayoutHarness()
        print("management window layout: two snapshots passed")
    }
}
