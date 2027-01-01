// Standalone test harness for BrowserTargetBoundsStore in mac/DeskAgent/Bridge.swift.
// Compiled and run on macOS by tests/integration/test_browser_pair.py.
import Foundation

// Minimal stub so Bridge.swift compiles without Approval.swift in this standalone harness.
enum ApprovalController {
    static func canonicalVectorSelfTest() -> Bool { true }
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

        // 1. Unknown worker rejected.
        let validA1 = jsonObject("""
        {"type":"browser_target_bounds","worker":"browser-a","tab_id":"tab-a-1","seq":1,"viewport_rect":{"x":10,"y":20,"width":100,"height":30}}
        """)
        check(!store.ingest(validA1), "unknown worker must be rejected")
        check(store.bounds(for: "browser-a") == nil, "unknown worker must not store bounds")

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

        // 3. Invalid worker label rejected.
        check(!store.registerWorker("BAD LABEL"), "uppercase/space label must be rejected")
        check(!store.registerWorker("-leading-dash"), "leading dash label must be rejected")
        check(!store.registerWorker(""), "empty label must be rejected")

        // 4. Valid event without window_rect (headless mode).
        check(store.ingest(validA1), "valid headless event for browser-a")
        let storedA1 = store.bounds(for: "browser-a")
        check(storedA1?.tabID == "tab-a-1", "tabID stored")
        check(storedA1?.seq == 1, "seq stored")
        check(storedA1?.viewportRect == BrowserRect(x: 10, y: 20, width: 100, height: 30), "viewportRect stored")
        check(storedA1?.windowRect == nil, "headless windowRect must be nil")

        // 5. Valid event with window_rect (headed mode), newer seq replaces older.
        let validA2 = jsonObject("""
        {"type":"browser_target_bounds","worker":"browser-a","tab_id":"tab-a-1","seq":2,"viewport_rect":{"x":-4.5,"y":12.25,"width":80,"height":24},"window_rect":{"x":100,"y":200,"width":1280,"height":900}}
        """)
        check(store.ingest(validA2), "valid headed event seq=2 for browser-a")
        let storedA2 = store.bounds(for: "browser-a")
        check(storedA2?.seq == 2, "seq updated to 2")
        check(storedA2?.windowRect == BrowserRect(x: 100, y: 200, width: 1280, height: 900), "windowRect stored")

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

        // 7. Strict validation of invalid payloads.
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
        check(!store.ingest(nanPayload), "NaN coord must be rejected")
        check(!store.ingest(infPayload), "Inf coord must be rejected")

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

        // 9. Reset clears everything.
        store.reset()
        check(store.allBounds().isEmpty, "reset clears all bounds")
        check(!store.isWorkerActive("browser-b"), "reset clears active workers")

        print("OK")
    }
}
