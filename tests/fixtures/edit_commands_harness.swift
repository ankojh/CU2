// Standalone test host for mac/DeskAgent/EditCommands.swift. Opens no window and
// never touches the clipboard: the text field records the action it is sent.
import AppKit

private final class Field: NSTextView {
    var got: [String] = []
    override func paste(_ sender: Any?) { got.append("paste") }
    override func copy(_ sender: Any?) { got.append("copy") }
    override func cut(_ sender: Any?) { got.append("cut") }
    override func selectAll(_ sender: Any?) { got.append("selectAll") }
}

@main
private struct EditCommandsHarness {
    static func main() {
        func press(_ key: String, plain: String? = nil, _ flags: NSEvent.ModifierFlags, on responder: NSResponder?) -> Bool {
            let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: 0,
                                         windowNumber: 0, context: nil, characters: key,
                                         charactersIgnoringModifiers: plain ?? key, isARepeat: false, keyCode: 9)!
            return EditCommands.perform(event, on: responder)
        }
        let field = Field(frame: .zero)
        for key in ["v", "c", "x", "a"] { precondition(press(key, .command, on: field), key) }
        precondition(press("v", plain: "м", .command, on: field), "non-Latin layout")
        precondition(press("v", [.command, .capsLock], on: field), "caps lock")
        precondition(field.got == ["paste", "copy", "cut", "selectAll", "paste", "paste"], "\(field.got)")
        precondition(!press("v", [], on: field), "plain v is typed")
        precondition(!press("v", [.command, .option], on: field))
        precondition(!press("q", .command, on: field))
        precondition(!press("v", .command, on: NSView()))
        precondition(!press("v", .command, on: nil))
        precondition(field.got.count == 6)

        let edit = EditCommands.mainMenu().items[1].submenu!
        precondition(edit.items.map(\.title) == ["Undo", "Redo", "Cut", "Copy", "Paste", "Select All"])
        let paste = edit.items[4]
        precondition(paste.keyEquivalent == "v" && paste.keyEquivalentModifierMask == .command)
        precondition(paste.action == #selector(NSText.paste(_:)) && paste.target == nil)
        print("ok")
    }
}
