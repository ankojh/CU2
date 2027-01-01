// Standalone test harness for BrowserTargetBoundsStore in mac/DeskAgent/Bridge.swift.
// Compiled and run on macOS by tests/integration/test_browser_pair.py.
import Darwin
import Foundation

// Minimal stub so Bridge.swift compiles without Approval.swift in this standalone harness.
enum ApprovalController {
    static func canonicalVectorSelfTest() -> Bool { true }
}

private final class RecordingObserver: BrowserTargetBoundsObserver {
    var events: [String] = []
    var lastBounds: BrowserTargetBounds?

    func browserWorkerDidStart(_ worker: String) { events.append("start:\(worker)") }
    func browserWorkerDidUpdateBounds(_ bounds: BrowserTargetBounds) {
        lastBounds = bounds
        events.append("bounds:\(bounds.worker):\(bounds.seq)")
    }
    func browserWorkerDidEnd(_ worker: String) { events.append("end:\(worker)") }
    func browserWorkersDidStop() { events.append("stop") }
    func browserWorkersDidReset() { events.append("reset") }
}

private func check(_ condition: Bool, _ message: String) {
    if !condition {
        fputs("FAIL: \(message)\n", stderr)
        exit(1)
    }
}

private func jsonObject(_ text: String) -> [String: Any] {
    let data = Data(text.utf8)
    guard let obj = try? JSONSerialization.jsonObject(with: data, options: []) as? [String: Any] else {
        fputs("FAIL: invalid JSON fixture: \(text)\n", stderr)
        exit(1)
    }
    return obj
}

@main
enum BrowserTargetBoundsHarness {
    static func main() {
        let store = BrowserTargetBoundsStore()
        let observer = RecordingObserver()
        store.setObserver(observer)
        let ownPID = getpid()
        let otherPID: pid_t = ownPID == 12345 ? 12346 : 12345

        // 1. Unknown worker rejected.
        let validA1 = jsonObject("""
        {"type":"browser_target_bounds","worker":"browser-a","tab_id":"tab-a-1","seq":1,"viewport_rect":{"x":10,"y":20,"width":100,"height":30}}
        """)
        check(!store.ingest(validA1), "unknown worker must be rejected")
        check(store.bounds(for: "browser-a") == nil, "unknown worker must not store bounds")
        check(observer.events.isEmpty, "rejected ingest must not notify observer")

        // 2. Register at most two active workers; third refused.
        func started(_ worker: String) -> [String: Any] {
            jsonObject("{\"type\":\"browser_worker_started\",\"worker\":\"\(worker)\"}")
        }
        check(!store.handleStartedEvent(jsonObject("""
        {"type":"browser_worker_started","worker":"browser-a","url":"http://127.0.0.1"}
        """)), "started event with an extra key must be rejected")
        check(!store.handleStartedEvent(jsonObject("""
        {"type":"browser_worker_ended","worker":"browser-a"}
        """)), "ended event must not register a worker")
        check(!store.isWorkerActive("browser-a"), "rejected events register nobody")
        check(store.handleStartedEvent(started("browser-a")), "started event registers browser-a")
        check(store.handleStartedEvent(started("browser-b")), "started event registers browser-b")
        check(!store.handleStartedEvent(started("browser-c")), "third worker must be refused")
        check(observer.events == ["start:browser-a", "start:browser-b"], "observer saw both starts")

        // 3. Invalid worker label rejected.
        check(!store.registerWorker("BAD LABEL"), "uppercase/space label must be rejected")
        check(!store.registerWorker("-leading-dash"), "leading dash label must be rejected")
        check(!store.registerWorker(""), "empty label must be rejected")

        // 4. Valid event without headed keys (headless mode).
        check(store.ingest(validA1), "valid headless event for browser-a")
        let storedA1 = store.bounds(for: "browser-a")
        check(storedA1?.tabID == "tab-a-1", "tabID stored")
        check(storedA1?.seq == 1, "seq stored")
        check(storedA1?.viewportRect == BrowserRect(x: 10, y: 20, width: 100, height: 30), "viewportRect stored")
        check(storedA1?.windowRect == nil, "headless windowRect must be nil")
        check(storedA1?.browserPID == nil, "headless browserPID must be nil")
        check(storedA1?.viewportSize == nil, "headless viewportSize must be nil")

        // 5. Valid event with all three headed keys, newer seq replaces older.
        let validA2 = jsonObject("""
        {"type":"browser_target_bounds","worker":"browser-a","tab_id":"tab-a-1","seq":2,"viewport_rect":{"x":-4.5,"y":12.25,"width":80,"height":24},"window_rect":{"x":100,"y":200,"width":1280,"height":900},"browser_pid":\(otherPID),"viewport_size":{"width":1280,"height":820}}
        """)
        check(store.ingest(validA2), "valid headed event seq=2 for browser-a")
        let storedA2 = store.bounds(for: "browser-a")
        check(storedA2?.seq == 2, "seq updated to 2")
        check(storedA2?.windowRect == BrowserRect(x: 100, y: 200, width: 1280, height: 900), "windowRect stored")
        check(storedA2?.browserPID == otherPID, "browserPID stored")
        check(storedA2?.viewportSize == BrowserSize(width: 1280, height: 820), "viewportSize stored")

        // 6. Old and duplicate sequence numbers rejected.
        let staleA1 = jsonObject("""
        {"type":"browser_target_bounds","worker":"browser-a","tab_id":"tab-a-1","seq":1,"viewport_rect":{"x":1,"y":1,"width":10,"height":10}}
        """)
        let dupA2 = jsonObject("""
        {"type":"browser_target_bounds","worker":"browser-a","tab_id":"tab-a-1","seq":2,"viewport_rect":{"x":1,"y":1,"width":10,"height":10}}
        """)
        check(!store.ingest(staleA1), "old seq must be rejected")
        check(!store.ingest(dupA2), "duplicate seq must be rejected")
        check(store.bounds(for: "browser-a")?.seq == 2, "stale/dup must not overwrite seq=2")

        // 7. Strict validation of invalid payloads including the three headed keys (CU-25).
        let invalidPayloads: [(String, String)] = [
            ("wrong type", #"{"type":"other","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10}}"#),
            ("extra private url", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"url":"http://127.0.0.1"}"#),
            ("extra private query", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"query":"secret"}"#),
            ("missing viewport_rect", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1}"#),
            ("bool seq true", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":true,"viewport_rect":{"x":0,"y":0,"width":10,"height":10}}"#),
            ("bool seq false", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":false,"viewport_rect":{"x":0,"y":0,"width":10,"height":10}}"#),
            ("zero seq", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":0,"viewport_rect":{"x":0,"y":0,"width":10,"height":10}}"#),
            ("negative seq", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":-3,"viewport_rect":{"x":0,"y":0,"width":10,"height":10}}"#),
            ("float seq", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1.5,"viewport_rect":{"x":0,"y":0,"width":10,"height":10}}"#),
            ("huge seq", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1e20,"viewport_rect":{"x":0,"y":0,"width":10,"height":10}}"#),
            ("bool coord", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":true,"y":0,"width":10,"height":10}}"#),
            ("zero width", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":0,"height":10}}"#),
            ("negative height", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":-5}}"#),
            ("huge coord", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":999999,"y":0,"width":10,"height":10}}"#),
            ("null window_rect", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":null}"#),
            ("extra rect key", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10,"label":"btn"}}"#),
            ("bad tab_id", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"tab with spaces","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10}}"#),
            ("empty tab_id", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10}}"#),
            // Headed keys must appear all three together or not at all.
            ("only window_rect", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600}}"#),
            ("only browser_pid", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"browser_pid":\#(otherPID)}"#),
            ("only viewport_size", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"viewport_size":{"width":800,"height":500}}"#),
            ("missing viewport_size", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":\#(otherPID)}"#),
            ("missing browser_pid", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"viewport_size":{"width":800,"height":500}}"#),
            ("missing window_rect", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"browser_pid":\#(otherPID),"viewport_size":{"width":800,"height":500}}"#),
            // Strict browser_pid checks.
            ("pid string", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":"123","viewport_size":{"width":800,"height":500}}"#),
            ("pid bool true", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":true,"viewport_size":{"width":800,"height":500}}"#),
            ("pid bool false", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":false,"viewport_size":{"width":800,"height":500}}"#),
            ("pid zero", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":0,"viewport_size":{"width":800,"height":500}}"#),
            ("pid negative", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":-7,"viewport_size":{"width":800,"height":500}}"#),
            ("pid float", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":123.5,"viewport_size":{"width":800,"height":500}}"#),
            ("pid over int32", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":2147483648,"viewport_size":{"width":800,"height":500}}"#),
            ("pid huge", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":1e20,"viewport_size":{"width":800,"height":500}}"#),
            ("pid own", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":\#(ownPID),"viewport_size":{"width":800,"height":500}}"#),
            ("pid null", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":null,"viewport_size":{"width":800,"height":500}}"#),
            // Strict viewport_size checks.
            ("vp_size wrong type", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":\#(otherPID),"viewport_size":"800x500"}"#),
            ("vp_size bool width", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":\#(otherPID),"viewport_size":{"width":true,"height":500}}"#),
            ("vp_size bool height", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":\#(otherPID),"viewport_size":{"width":800,"height":false}}"#),
            ("vp_size zero width", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":\#(otherPID),"viewport_size":{"width":0,"height":500}}"#),
            ("vp_size zero height", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":\#(otherPID),"viewport_size":{"width":800,"height":0}}"#),
            ("vp_size negative", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":\#(otherPID),"viewport_size":{"width":800,"height":-1}}"#),
            ("vp_size huge", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":\#(otherPID),"viewport_size":{"width":999999,"height":500}}"#),
            ("vp_size extra key", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":\#(otherPID),"viewport_size":{"width":800,"height":500,"scale":2}}"#),
            ("vp_size missing height", #"{"type":"browser_target_bounds","worker":"browser-b","tab_id":"t","seq":1,"viewport_rect":{"x":0,"y":0,"width":10,"height":10},"window_rect":{"x":0,"y":0,"width":800,"height":600},"browser_pid":\#(otherPID),"viewport_size":{"width":800}}"#),
        ]
        for (name, raw) in invalidPayloads {
            check(!store.ingest(jsonObject(raw)), "invalid payload must be rejected: \(name)")
        }
        check(store.bounds(for: "browser-b") == nil, "no invalid payload stored for browser-b")

        // Non-finite Swift Doubles rejected directly.
        let nanPayload: [String: Any] = [
            "type": "browser_target_bounds",
            "worker": "browser-b",
            "tab_id": "t",
            "seq": 1,
            "viewport_rect": ["x": Double.nan, "y": 0.0, "width": 10.0, "height": 10.0],
        ]
        let infPayload: [String: Any] = [
            "type": "browser_target_bounds",
            "worker": "browser-b",
            "tab_id": "t",
            "seq": 1,
            "viewport_rect": ["x": 0.0, "y": Double.infinity, "width": 10.0, "height": 10.0],
        ]
        let nanSizePayload: [String: Any] = [
            "type": "browser_target_bounds",
            "worker": "browser-b",
            "tab_id": "t",
            "seq": 1,
            "viewport_rect": ["x": 0.0, "y": 0.0, "width": 10.0, "height": 10.0],
            "window_rect": ["x": 0.0, "y": 0.0, "width": 800.0, "height": 600.0],
            "browser_pid": Int(otherPID),
            "viewport_size": ["width": Double.nan, "height": 500.0],
        ]
        check(!store.ingest(nanPayload), "NaN coord must be rejected")
        check(!store.ingest(infPayload), "Inf coord must be rejected")
        check(!store.ingest(nanSizePayload), "NaN viewport_size must be rejected")

        // Valid event for browser-b still succeeds and stays separate from browser-a.
        let validB1 = jsonObject("""
        {"type":"browser_target_bounds","worker":"browser-b","tab_id":"tab-b-1","seq":1,"viewport_rect":{"x":5,"y":15,"width":50,"height":20}}
        """)
        check(store.ingest(validB1), "valid event for browser-b")
        check(store.bounds(for: "browser-a")?.tabID == "tab-a-1", "browser-a unaffected")
        check(store.bounds(for: "browser-b")?.tabID == "tab-b-1", "browser-b stored")

        // 8. Ending browser-a clears only browser-a and ignores late events from it.
        check(store.handleEndedEvent(jsonObject("""
        {"type":"browser_worker_ended","worker":"browser-a"}
        """)), "valid ended event for browser-a")
        check(!store.isWorkerActive("browser-a"), "browser-a inactive after end")
        check(store.bounds(for: "browser-a") == nil, "browser-a bounds cleared on end")
        check(store.isWorkerActive("browser-b"), "browser-b still active")
        check(store.bounds(for: "browser-b")?.tabID == "tab-b-1", "browser-b bounds preserved")

        let lateA3 = jsonObject("""
        {"type":"browser_target_bounds","worker":"browser-a","tab_id":"tab-a-1","seq":3,"viewport_rect":{"x":1,"y":2,"width":30,"height":40}}
        """)
        check(!store.ingest(lateA3), "late event from ended worker must be rejected")
        check(store.bounds(for: "browser-a") == nil, "ended worker remains empty")

        // A new run of browser-a takes the free place and starts its sequence again.
        check(store.handleStartedEvent(started("browser-a")), "browser-a starts again")
        check(store.ingest(validA1), "new run accepts seq=1")

        // 9. Stop clears bounds and notifies observer.
        observer.events.removeAll()
        store.stop()
        check(store.allBounds().isEmpty, "stop clears all bounds")
        check(!store.isWorkerActive("browser-b"), "stop ends active workers")
        check(observer.events == ["stop"], "observer saw stop")

        // 10. Reset clears everything.
        observer.events.removeAll()
        store.reset()
        check(store.allBounds().isEmpty, "reset clears all bounds")
        check(!store.isWorkerActive("browser-b"), "reset clears active workers")
        check(observer.events == ["reset"], "observer saw reset")

        print("OK")
    }
}
