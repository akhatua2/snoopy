// ax_reader.swift — universal screen-context reader via the macOS Accessibility API.
//
// Reads what is on screen in any app's focused window and prints one JSON
// object: window title, document path / URL, the focused element (and any
// selected text), and the visible text content. UI chrome (menus, toolbars,
// buttons, scroll bars) is skipped during the walk so the output is content,
// not controls. Password fields are never read.
//
// Electron apps only build their accessibility tree when asked; we set
// AXManualAccessibility (the flag Electron documents for assistive tech),
// falling back to AXEnhancedUserInterface for Chromium-based apps.
//
// Usage:
//   ax_reader                 → frontmost app
//   ax_reader <pid>           → a specific app (without focusing it)
//   ax_reader <bundle-id>     → first running app with that bundle id
//
// Build:
//   swiftc -O ax_reader.swift -o ax_reader
//
// Requires: Accessibility permission for the calling process.

import Cocoa

// ── limits ────────────────────────────────────────────────────────────
let maxNodes = 6000           // hard cap on elements visited
let maxSeconds = 1.5          // wall-clock budget for the walk
let maxChars = 12000          // total text returned
let maxFieldChars = 4000      // per editable field / focused value
let minTextLen = 2

// Subtrees that are controls, not content.
let skipRoles: Set<String> = [
    "AXMenuBar", "AXMenu", "AXMenuItem", "AXMenuButton", "AXToolbar",
    "AXScrollBar", "AXButton", "AXPopUpButton", "AXCheckBox", "AXRadioButton",
    "AXSlider", "AXIncrementor", "AXDisclosureTriangle", "AXColorWell",
    "AXBusyIndicator", "AXProgressIndicator", "AXValueIndicator", "AXSplitter",
    "AXGrowArea", "AXImage", "AXSecureTextField",
]
// Roles whose own text we keep.
let textRoles: Set<String> = [
    "AXStaticText", "AXTextArea", "AXTextField", "AXHeading", "AXCell",
    "AXLink", "AXRow",
]
let editableRoles: Set<String> = ["AXTextArea", "AXTextField", "AXComboBox"]
// A huge text field is a scrollback or a long document (terminals expose their
// whole history as one text area); keep only the end, which is what is on screen.
let longFieldTailChars = 2000

// ── AX helpers ────────────────────────────────────────────────────────
func attr(_ e: AXUIElement, _ name: String) -> CFTypeRef? {
    var ref: CFTypeRef?
    return AXUIElementCopyAttributeValue(e, name as CFString, &ref) == .success ? ref : nil
}
func str(_ e: AXUIElement, _ name: String) -> String {
    if let s = attr(e, name) as? String { return s }
    if let u = attr(e, name) as? URL { return u.absoluteString }
    return ""
}
func children(_ e: AXUIElement) -> [AXUIElement] {
    (attr(e, "AXChildren") as? [AXUIElement]) ?? []
}
func clean(_ s: String) -> String {
    s.replacingOccurrences(of: "\u{0}", with: " ")
     .replacingOccurrences(of: "[\\u200b-\\u200f\\u00ad\\ufeff]", with: "", options: .regularExpression)
     .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
     .trimmingCharacters(in: .whitespacesAndNewlines)
}

// ── resolve target app ────────────────────────────────────────────────
var target: NSRunningApplication?
let args = CommandLine.arguments
if args.count >= 2 {
    if let pid = pid_t(args[1]) {
        target = NSRunningApplication(processIdentifier: pid)
    } else {
        target = NSWorkspace.shared.runningApplications.first { $0.bundleIdentifier == args[1] }
    }
} else {
    target = NSWorkspace.shared.frontmostApplication
}
guard let app = target else {
    print(#"{"error":"app_not_found"}"#); exit(0)
}
if !AXIsProcessTrusted() {
    print(#"{"error":"no_accessibility_permission"}"#); exit(0)
}

let axApp = AXUIElementCreateApplication(app.processIdentifier)
let bundle = app.bundleIdentifier ?? ""
let isChromium = Bundle(url: app.bundleURL ?? URL(fileURLWithPath: "/"))?
    .url(forResource: "Electron Framework", withExtension: "framework") != nil
    || FileManager.default.fileExists(atPath: (app.bundleURL?.path ?? "") + "/Contents/Frameworks/Electron Framework.framework")
    || bundle.contains("chrome") || bundle.contains("Chrome")

// Wake up Electron/Chromium accessibility (no-op for native apps).
AXUIElementSetAttributeValue(axApp, "AXManualAccessibility" as CFString, kCFBooleanTrue)
if isChromium {
    AXUIElementSetAttributeValue(axApp, "AXEnhancedUserInterface" as CFString, kCFBooleanTrue)
}

// Tokens and passwords that show up in terminals, editors and web pages.
let secretPatterns: [NSRegularExpression] = [
    "sk-[A-Za-z0-9_-]{20,}", "sk-ant-[A-Za-z0-9_-]{20,}", "gh[pousr]_[A-Za-z0-9]{30,}",
    "github_pat_[A-Za-z0-9_]{30,}", "AKIA[0-9A-Z]{16}", "xox[abprs]-[A-Za-z0-9-]{10,}",
    "hf_[A-Za-z0-9]{30,}", "eyJ[A-Za-z0-9_-]{10,}\\.[A-Za-z0-9_-]{10,}\\.[A-Za-z0-9_-]{10,}",
    "(?i)(password|passwd|secret|token|api[_-]?key)\\s*[:=]\\s*\\S+",
].map { try! NSRegularExpression(pattern: $0) }

func redact(_ t: String) -> String {
    var out = t
    for re in secretPatterns {
        out = re.stringByReplacingMatches(
            in: out, range: NSRange(out.startIndex..., in: out), withTemplate: "[REDACTED]")
    }
    return out
}

var seen = Set<String>()

/// Text of an editable field; long ones keep only their tail.
func fieldText(_ raw: String) -> String {
    let t = clean(raw)
    return t.count > longFieldTailChars ? String(t.suffix(longFieldTailChars)) : t
}

// ── window + focus ────────────────────────────────────────────────────
var window: AXUIElement? = nil
if let w = attr(axApp, "AXFocusedWindow") { window = (w as! AXUIElement) }
if window == nil, let ws = attr(axApp, "AXWindows") as? [AXUIElement], let w = ws.first { window = w }

// Never read private browsing windows or password managers.
let privateTitle = try! NSRegularExpression(
    pattern: "\\((Incognito|Private Browsing)\\)|Private Browsing$")
// Deny-list from the caller (comma-separated bundle ids), e.g. password managers.
let blockedBundles = Set((ProcessInfo.processInfo.environment["AX_BLOCKED_BUNDLES"] ?? "")
    .split(separator: ",").map { String($0).trimmingCharacters(in: .whitespaces) })
if blockedBundles.contains(bundle) {
    print(#"{"skipped":"blocked_app"}"#); exit(0)
}
if let w = window {
    let t = str(w, "AXTitle")
    if privateTitle.firstMatch(in: t, range: NSRange(t.startIndex..., in: t)) != nil {
        print(#"{"skipped":"private_window"}"#); exit(0)
    }
}

var focused: [String: Any] = [:]
if let f = attr(axApp, "AXFocusedUIElement") {
    let fe = f as! AXUIElement
    let role = str(fe, "AXRole")
    focused["role"] = role
    let desc = clean(str(fe, "AXDescription"))
    if !desc.isEmpty { focused["label"] = String(desc.prefix(200)) }
    if role != "AXSecureTextField" && str(fe, "AXSubrole") != "AXSecureTextField" {
        let sel = clean(str(fe, "AXSelectedText"))
        if !sel.isEmpty { focused["selected_text"] = redact(String(sel.prefix(maxFieldChars))) }
        if editableRoles.contains(role) {
            let v = fieldText(str(fe, "AXValue"))
            if !v.isEmpty { focused["value"] = redact(v); seen.insert(redact(clean(v))) }
        }
    }
}

// ── content walk ──────────────────────────────────────────────────────
var texts: [String] = []
var tabs: [String] = []
var activeTab = ""
var selection: [String] = []
var chars = 0
var visited = 0
var urls: [String] = []
let deadline = Date().addingTimeInterval(maxSeconds)
var truncated = false

// Any label ending in a keyboard-shortcut hint, e.g. "Search (⇧⌘F)", is a
// control, in every Mac app.
let shortcutHint = try! NSRegularExpression(pattern: "\\([^()]*[⌘⌥⌃⇧][^()]*\\)\\s*$")
// A bare shortcut such as "⌥⌘1".
let bareShortcut = try! NSRegularExpression(pattern: "^[⌘⌥⌃⇧]+\\S{0,3}$")
func isControlLabel(_ t: String) -> Bool {
    let r = NSRange(t.startIndex..., in: t)
    return shortcutHint.firstMatch(in: t, range: r) != nil
        || bareShortcut.firstMatch(in: t, range: r) != nil
}

func add(_ raw: String, limit: Int = 1000) {
    let t = redact(clean(raw))
    guard t.count >= minTextLen, !seen.contains(t), chars < maxChars, !isControlLabel(t) else { return }
    seen.insert(t)
    let piece = String(t.prefix(limit))
    texts.append(piece)
    chars += piece.count
}

/// Navigation sidebars (Finder, Mail, Notes…) list places, not content.
func isSidebar(_ e: AXUIElement, _ role: String) -> Bool {
    guard role == "AXOutline" || role == "AXList" || role == "AXGroup" else { return false }
    let label = (str(e, "AXDescription") + " " + str(e, "AXIdentifier")).lowercased()
    return label.contains("sidebar") || str(e, "AXSubrole") == "AXSourceList"
}

/// First few text fragments under an element (for tab labels and selected rows).
func summaryText(_ e: AXUIElement, budget: Int = 40) -> String {
    var parts: [String] = []
    var n = 0
    func go(_ x: AXUIElement) {
        if n >= budget || parts.count >= 4 { return }
        n += 1
        if n > 1 && skipRoles.contains(str(x, "AXRole")) { return }
        for a in ["AXValue", "AXTitle", "AXDescription"] {
            let v = clean(str(x, a))
            if v.count >= 2 && !parts.contains(v) && !isControlLabel(v) { parts.append(v); break }
        }
        for c in children(x) { go(c) }
    }
    go(e)
    return redact(parts.joined(separator: " · "))
}

var walkedWebAreas: [AXUIElement] = []

func walk(_ e: AXUIElement, depth: Int) {
    if visited >= maxNodes || chars >= maxChars || Date() > deadline { truncated = true; return }
    visited += 1
    let role = str(e, "AXRole")
    let subrole = str(e, "AXSubrole")

    // Editor/browser tabs: record which documents are open, not the buttons.
    if subrole == "AXTabButton" {
        let label = summaryText(e, budget: 12)
        if !label.isEmpty && !tabs.contains(label) && !isControlLabel(str(e, "AXTitle") + str(e, "AXDescription")) {
            tabs.append(label)
            if (attr(e, "AXValue") as? Int) == 1 { activeTab = label }
        }
        return
    }
    // App-level popups ("Screen reader detected…", toasts) are UI, not content.
    if subrole == "AXApplicationAlert" || subrole == "AXApplicationDialog" { return }
    if skipRoles.contains(role) || subrole == "AXSecureTextField" || isSidebar(e, role) { return }
    if role == "AXWebArea" {
        if walkedWebAreas.contains(where: { CFEqual($0, e) }) { return }
        let u = str(e, "AXURL")
        if !u.isEmpty && !urls.contains(u) { urls.append(u) }
    }
    // Highlighted rows in lists/tables (the email or file you picked).
    if role == "AXTable" || role == "AXOutline" || role == "AXList" {
        let rows = (attr(e, "AXSelectedRows") as? [AXUIElement])
            ?? (attr(e, "AXSelectedChildren") as? [AXUIElement]) ?? []
        for r in rows.prefix(5) {
            let t = summaryText(r)
            if !t.isEmpty && !selection.contains(t) { selection.append(t) }
        }
    }
    if textRoles.contains(role) {
        if editableRoles.contains(role) {
            add(fieldText(str(e, "AXValue")), limit: maxFieldChars)
        } else {
            let v = str(e, "AXValue")
            add(v.isEmpty ? str(e, "AXTitle") : v)
        }
        if role == "AXStaticText" || role == "AXHeading" { return }
    }
    for c in children(e) { walk(c, depth: depth + 1) }
}

/// Web content (mail reading pane, Electron app body, embedded pages) is
/// where the substance is, so read it before spending budget on chrome.
func findWebAreas(_ e: AXUIElement, depth: Int = 0, budget: inout Int) -> [AXUIElement] {
    if depth > 25 || budget <= 0 { return [] }
    budget -= 1
    let role = str(e, "AXRole")
    if role == "AXWebArea" { return [e] }
    if skipRoles.contains(role) { return [] }
    return children(e).flatMap { findWebAreas($0, depth: depth + 1, budget: &budget) }
}

if ProcessInfo.processInfo.environment["AX_DUMP"] != nil, let w = window {
    // Debug: print the raw tree of the window we would read.
    func dump(_ e: AXUIElement, _ d: Int) {
        if d > 40 { return }
        let r = str(e, "AXRole"), sr = str(e, "AXSubrole")
        let label = clean(str(e, "AXTitle") + " " + str(e, "AXDescription") + " " + String(str(e, "AXValue").prefix(80)))
        print(String(repeating: " ", count: d) + r + (sr.isEmpty ? "" : "/" + sr) + (label.isEmpty ? "" : "  " + label.prefix(100)))
        for c in children(e) { dump(c, d + 1) }
    }
    dump(w, 0); exit(0)
}

func readWindow(_ w: AXUIElement) {
    var budget = 1500
    for wa in findWebAreas(w, budget: &budget) {
        walk(wa, depth: 0)
        walkedWebAreas.append(wa)
    }
    walk(w, depth: 0)
}

if let w = window {
    readWindow(w)
    // Electron builds its tree lazily after AXManualAccessibility is set;
    // the first walk of a cold app sees only the window shell.
    if isChromium && visited < 40 {
        Thread.sleep(forTimeInterval: 0.6)
        texts = []; tabs = []; selection = []; walkedWebAreas = []
        chars = 0; visited = 0; truncated = false
        readWindow(w)
    }
}

// ── output ────────────────────────────────────────────────────────────
var out: [String: Any] = [
    "app": app.localizedName ?? "",
    "bundle_id": bundle,
    "pid": app.processIdentifier,
    "electron": isChromium,
    "nodes": visited,
    "truncated": truncated,
    "text": texts,
]
if let w = window {
    out["window_title"] = clean(str(w, "AXTitle"))
    let doc = str(w, "AXDocument")
    if !doc.isEmpty { out["document"] = doc }
}
if !urls.isEmpty { out["urls"] = urls }
if !tabs.isEmpty { out["tabs"] = tabs }
if !activeTab.isEmpty { out["active_tab"] = activeTab }
if !selection.isEmpty { out["selection"] = selection }
if !focused.isEmpty { out["focused"] = focused }

let data = try! JSONSerialization.data(withJSONObject: out, options: [.sortedKeys])
print(String(data: data, encoding: .utf8)!)
