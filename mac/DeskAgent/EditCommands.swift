import AppKit

/// Cut, copy, paste and the other standard editing keys. DeskAgent has no menu
/// bar of its own, and without an Edit menu macOS sends Command-V nowhere.
enum EditCommands {
    private static let items: [(title: String, action: Selector, key: String, shift: Bool)] = [
        ("Undo", Selector(("undo:")), "z", false),
        ("Redo", Selector(("redo:")), "z", true),
        ("Cut", #selector(NSText.cut(_:)), "x", false),
        ("Copy", #selector(NSText.copy(_:)), "c", false),
        ("Paste", #selector(NSText.paste(_:)), "v", false),
        ("Select All", #selector(NSText.selectAll(_:)), "a", false),
    ]

    /// Never visible (the app is an accessory), but its keys work in every
    /// DeskAgent window, including the dialogs that ask for a key.
    static func mainMenu() -> NSMenu {
        let edit = NSMenu(title: "Edit")
        for item in items {
            let entry = NSMenuItem(title: item.title, action: item.action, keyEquivalent: item.key)
            entry.keyEquivalentModifierMask = item.shift ? [.command, .shift] : .command
            edit.addItem(entry)
        }
        let menu = NSMenu()
        // macOS treats the first item as the application menu.
        for submenu in [NSMenu(title: "DeskAgent"), edit] {
            let holder = NSMenuItem(title: submenu.title, action: nil, keyEquivalent: "")
            holder.submenu = submenu
            menu.addItem(holder)
        }
        return menu
    }

    /// The side panel takes the keyboard without activating DeskAgent, so it
    /// sends the keys straight to its own text field.
    static func perform(_ event: NSEvent, on responder: NSResponder?) -> Bool {
        guard event.type == .keyDown, let field = responder as? NSTextView else { return false }
        let modifiers = event.modifierFlags.intersection([.command, .shift, .option, .control])
        // With Command held, `characters` is the Latin letter on non-Latin layouts too.
        let keys = [event.characters, event.charactersIgnoringModifiers].compactMap { $0?.lowercased() }
        guard let item = items.first(where: {
            keys.contains($0.key) && modifiers == ($0.shift ? [.command, .shift] : .command)
        }) else { return false }
        return field.tryToPerform(item.action, with: nil)
    }
}
