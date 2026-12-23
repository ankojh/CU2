// Test host for mac/DeskAgent/SpeechEvents.swift, PanelVoice.swift and SpeechInput.swift,
// driven by tests/desktop/test_speech_input.py. One JSON command per stdin line, one JSON
// line back. Uses only FakeSpeechSource: no microphone, no speech recognition, no windows.
import AppKit
import Combine
import Foundation

private func number(_ value: Any?) -> Double {
    (value as? NSNumber)?.doubleValue ?? 0
}

private func parseEvent(_ object: [String: Any]) -> SpeechEvent {
    switch object["type"] as? String {
    case "started":
        return .started
    case "partial":
        return .partial(text: object["text"] as? String ?? "",
                        start: number(object["start"]), end: number(object["end"]))
    case "final":
        return .final(text: object["text"] as? String ?? "",
                      start: number(object["start"]), end: number(object["end"]))
    case "level":
        return .level(Float(number(object["value"])))
    case "ended":
        let raw = object["reason"] as? String ?? SpeechEndReason.stopped.rawValue
        return .ended(reason: SpeechEndReason(rawValue: raw)!)
    default:
        fatalError("unknown event type")
    }
}

private func encodeEvent(_ event: SpeechEvent) -> [String: Any] {
    switch event {
    case .started:
        return ["type": "started"]
    case let .partial(text, start, end):
        return ["type": "partial", "text": text, "start": start, "end": end]
    case let .final(text, start, end):
        return ["type": "final", "text": text, "start": start, "end": end]
    case let .level(level):
        return ["type": "level", "value": Double(level)]
    case let .ended(reason):
        return ["type": "ended", "reason": reason.rawValue]
    }
}

private func encodeTranscript(_ transcript: SpeechTranscript) -> [String: Any] {
    [
        "settled": transcript.settled,
        "guess": transcript.guess,
        "text": transcript.text,
        "isEmpty": transcript.isEmpty,
    ]
}

/// Silent stand-in for the real speech source. Its stop() always reports ended(.stopped),
/// which is how the real source behaves; PanelVoice must remap an explicit stop reason once.
private final class FakeSpeechSource: SpeechSource {
    var isListening = false
    var onEvent: ((SpeechEvent) -> Void)?
    private(set) var startCalls = 0
    private(set) var stopCalls = 0

    func start() {
        startCalls += 1
        isListening = true
        onEvent?(.started)
    }

    func stop() {
        stopCalls += 1
        isListening = false
        onEvent?(.ended(reason: .stopped))
    }

    func emit(_ event: SpeechEvent) {
        if case .ended = event { isListening = false }
        onEvent?(event)
    }
}

private final class Harness {
    private var now: Double = 0
    private var source = FakeSpeechSource()
    private var voice: PanelVoice!
    private var onEventLog: [SpeechEvent] = []
    private var listenerIDs: [String: UUID] = [:]
    private var listenerLogs: [String: [SpeechEvent]] = [:]

    init() {
        makeVoice()
    }

    private func makeVoice() {
        now = 0
        source = FakeSpeechSource()
        onEventLog = []
        listenerIDs = [:]
        listenerLogs = [:]
        let source = self.source
        voice = PanelVoice(speechSource: source, observeSystem: false,
                           clock: { [weak self] in self?.now ?? 0 })
        voice.onEvent = { [weak self] event in self?.onEventLog.append(event) }
    }

    private func state() -> [String: Any] {
        var logs: [String: Any] = [:]
        for (name, events) in listenerLogs {
            logs[name] = events.map(encodeEvent)
        }
        var ids: [String: String] = [:]
        for (name, id) in listenerIDs {
            ids[name] = id.uuidString
        }
        return [
            "isListening": voice.isListening,
            "transcript": encodeTranscript(voice.transcript),
            "status": voice.status ?? NSNull(),
            "permissionDenied": voice.permissionDenied,
            "isAvailable": voice.isAvailable,
            "sourceListening": source.isListening,
            "startCalls": source.startCalls,
            "stopCalls": source.stopCalls,
            "onEvents": onEventLog.map(encodeEvent),
            "listeners": logs,
            "listenerIDs": ids,
        ]
    }

    private func perform(_ command: [String: Any]) -> [String: Any] {
        switch command["cmd"] as? String {
        case "assemble":
            var assembler = SpeechTranscriptAssembler()
            let initial = encodeTranscript(assembler.transcript)
            let events = command["events"] as? [[String: Any]] ?? []
            var snapshots: [[String: Any]] = []
            for object in events {
                assembler.consume(parseEvent(object))
                snapshots.append(encodeTranscript(assembler.transcript))
            }
            return [
                "ok": true,
                "initial": initial,
                "snapshots": snapshots,
                "transcript": encodeTranscript(assembler.transcript),
            ]
        case "create":
            makeVoice()
            return ["ok": true, "state": state()]
        case "state":
            return ["ok": true, "state": state()]
        case "start":
            voice.startListening()
            return ["ok": true, "state": state()]
        case "stop":
            let raw = command["reason"] as? String ?? SpeechEndReason.stopped.rawValue
            voice.stopListening(reason: SpeechEndReason(rawValue: raw)!)
            return ["ok": true, "state": state()]
        case "checkSilence":
            voice.checkSilence()
            return ["ok": true, "state": state()]
        case "advance":
            now += number(command["seconds"])
            return ["ok": true, "state": state()]
        case "setClock":
            now = number(command["at"])
            return ["ok": true, "state": state()]
        case "sourceEmit":
            source.emit(parseEvent(command["event"] as! [String: Any]))
            return ["ok": true, "state": state()]
        case "beginNextTranscript":
            voice.beginNextTranscript(after: number(command["after"]))
            return ["ok": true, "state": state()]
        case "addListener":
            let name = command["name"] as! String
            let id = voice.addEventListener { [weak self] event in
                self?.listenerLogs[name, default: []].append(event)
            }
            listenerIDs[name] = id
            listenerLogs[name] = []
            return ["ok": true, "uuid": id.uuidString, "state": state()]
        case "removeListener":
            let name = command["name"] as! String
            if let id = listenerIDs.removeValue(forKey: name) {
                voice.removeEventListener(id)
            }
            return ["ok": true, "state": state()]
        case "removeRandomListener":
            voice.removeEventListener(UUID())
            return ["ok": true, "state": state()]
        default:
            fatalError("unknown command")
        }
    }

    func run() {
        DispatchQueue.global().async {
            while let line = readLine() {
                let command = try! JSONSerialization.jsonObject(with: Data(line.utf8)) as! [String: Any]
                DispatchQueue.main.sync {
                    let data = try! JSONSerialization.data(withJSONObject: self.perform(command))
                    print(String(decoding: data, as: UTF8.self))
                    fflush(stdout)
                }
            }
            exit(0)
        }
        RunLoop.main.run()
    }
}

@main
struct SpeechHarness {
    static func main() {
        Harness().run()
    }
}
