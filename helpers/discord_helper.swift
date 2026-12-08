// discord_helper.swift — reads the open Discord chat via the Accessibility API.
//
// Discord (Electron) builds its accessibility tree once AXManualAccessibility
// (or AXEnhancedUserInterface) is set. The open chat is a list described
// "Messages in <chat>"; each message is an AXDocumentArticle titled
// "<sender> , <text> , <time>", with its full date ("Wednesday, December 2,
// 2026 at 8:11 PM") in a text inside it, even on a follow-on message.
//
// Prints one JSON object:
//   {"window": "@ZeldaMafia - Discord", "chat": "ZeldaMafia", "owner": "Kugel",
//    "messages": [{"title": "...", "when": "Wednesday, ... at 8:11 PM"}, ...]}
//
// Usage:  discord_helper            Exit 77 without Accessibility permission.
// Build:  swiftc -O discord_helper.swift -o discord_helper

import Cocoa

func axAttr(_ e: AXUIElement, _ attr: String) -> CFTypeRef? {
    var ref: CFTypeRef?
    AXUIElementCopyAttributeValue(e, attr as CFString, &ref)
    return ref
}
func axStr(_ e: AXUIElement, _ attr: String) -> String { (axAttr(e, attr) as? String) ?? "" }
func axChildren(_ e: AXUIElement) -> [AXUIElement] {
    (axAttr(e, "AXChildren") as? [AXUIElement]) ?? []
}

let longDate = try! NSRegularExpression(
    pattern: "^[A-Z][a-z]+day, [A-Z][a-z]+ \\d{1,2}, \\d{4} at \\d{1,2}:\\d{2}\\s?[AP]M$")

func isLongDate(_ s: String) -> Bool {
    longDate.firstMatch(in: s, range: NSRange(s.startIndex..., in: s)) != nil
}

/// The first text under `e` that is a full date, a few levels down.
func whenOf(_ e: AXUIElement, depth: Int = 0) -> String {
    if depth > 6 { return "" }
    for c in axChildren(e) {
        let v = axStr(c, "AXValue")
        if axStr(c, "AXRole") == "AXStaticText" && isLongDate(v) { return v }
        let found = whenOf(c, depth: depth + 1)
        if !found.isEmpty { return found }
    }
    return ""
}

var messages: [[String: String]] = []
var chat = ""
var owner = ""

func walk(_ e: AXUIElement, depth: Int) {
    if depth > 60 { return }
    let role = axStr(e, "AXRole"), sub = axStr(e, "AXSubrole")
    let desc = axStr(e, "AXDescription")
    if role == "AXList" && desc.hasPrefix("Messages in ") {
        chat = String(desc.dropFirst("Messages in ".count))
    }
    if sub == "AXDocumentArticle" {
        messages.append(["title": axStr(e, "AXTitle"), "when": whenOf(e)])
        return
    }
    if role == "AXGroup" && desc == "User status and settings" && owner.isEmpty {
        // the first text in the status panel is the owner's display name
        func firstText(_ x: AXUIElement, _ d: Int) -> String {
            if d > 8 { return "" }
            for c in axChildren(x) {
                if axStr(c, "AXRole") == "AXStaticText" {
                    let v = axStr(c, "AXValue").trimmingCharacters(in: .whitespaces)
                    if !v.isEmpty { return v }
                }
                let t = firstText(c, d + 1)
                if !t.isEmpty { return t }
            }
            return ""
        }
        owner = firstText(e, 0)
    }
    for c in axChildren(e) { walk(c, depth: depth + 1) }
}

if !AXIsProcessTrusted() {
    FileHandle.standardError.write("Needs Accessibility\n".data(using: .utf8)!)
    exit(77)
}
guard let app = NSWorkspace.shared.runningApplications.first(where: {
    $0.bundleIdentifier == "com.hnc.Discord" }) else {
    print("{\"error\": \"not running\"}")
    exit(0)
}
let ax = AXUIElementCreateApplication(app.processIdentifier)
AXUIElementSetAttributeValue(ax, "AXManualAccessibility" as CFString, true as CFBoolean)
AXUIElementSetAttributeValue(ax, "AXEnhancedUserInterface" as CFString, true as CFBoolean)

var window = ""
for attempt in 0..<3 {
    messages = []; chat = ""; owner = ""
    let win = axAttr(ax, "AXFocusedWindow") ?? axAttr(ax, "AXMainWindow")
    if let w = win {
        let we = w as! AXUIElement
        window = axStr(we, "AXTitle")
        walk(we, depth: 0)
    }
    if !messages.isEmpty || attempt == 2 { break }
    usleep(500_000)   // the tree is built just after the flag is set
}
let out: [String: Any] = ["window": window, "chat": chat, "owner": owner, "messages": messages]
let data = try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys])
print(String(data: data, encoding: .utf8)!)
