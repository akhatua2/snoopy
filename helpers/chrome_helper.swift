// chrome_helper.swift — reads visible page content from Chrome via macOS Accessibility API.
//
// Chrome (Chromium/Electron) requires AXEnhancedUserInterface to expose its DOM
// through the accessibility tree. This helper sets that attribute and walks the
// AX tree to extract all visible text content from the current page.
//
// Captures: headings, paragraphs, links, input fields, button labels, image alt text.
//
// Usage:
//   chrome_helper content [output_file]               → scrape visible page content
//   chrome_helper content --deep=d1,d2 [output_file]  → deep scrape for matching domains
//   chrome_helper check                               → check if Chrome is running
//
// Build:
//   swiftc chrome_helper.swift -o chrome_helper

import Cocoa

// ── AX Helpers ───────────────────────────────────────────────────────

func axAttr(_ e: AXUIElement, _ attr: String) -> CFTypeRef? {
    var ref: CFTypeRef?
    AXUIElementCopyAttributeValue(e, attr as CFString, &ref)
    return ref
}

func axStr(_ e: AXUIElement, _ attr: String) -> String {
    (axAttr(e, attr) as? String) ?? ""
}

func axChildren(_ e: AXUIElement) -> [AXUIElement] {
    (axAttr(e, "AXChildren") as? [AXUIElement]) ?? []
}

func findByRole(_ e: AXUIElement, _ role: String, maxDepth: Int = 12, depth: Int = 0) -> AXUIElement? {
    if depth > maxDepth { return nil }
    if axStr(e, "AXRole") == role { return e }
    for child in axChildren(e) {
        if let found = findByRole(child, role, maxDepth: maxDepth, depth: depth + 1) {
            return found
        }
    }
    return nil
}

// ── Chrome Process ──────────────────────────────────────────────────

let chromeBundleID = "com.google.Chrome"

func findChromePid() -> pid_t? {
    for app in NSWorkspace.shared.runningApplications {
        if app.bundleIdentifier == chromeBundleID {
            return app.processIdentifier
        }
    }
    return nil
}

// ── Content Extraction ──────────────────────────────────────────────

struct ContentItem {
    let type: String
    let text: String
}

func extractPageContent(_ webArea: AXUIElement) -> [ContentItem] {
    var items: [ContentItem] = []
    walkContent(webArea, &items, depth: 0)
    return items
}

func walkContent(_ e: AXUIElement, _ items: inout [ContentItem], depth: Int) {
    if depth > 50 { return }

    let role = axStr(e, "AXRole")
    let value = axStr(e, "AXValue")
    let title = axStr(e, "AXTitle")
    let desc = axStr(e, "AXDescription")

    switch role {
    case "AXHeading":
        // Headings: use title or collect child text
        let headingText = !title.isEmpty ? title : collectText(e)
        let trimmed = headingText.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            items.append(ContentItem(type: "heading", text: trimmed))
        }
        return  // Don't recurse — already collected child text

    case "AXStaticText":
        let text = value.trimmingCharacters(in: .whitespacesAndNewlines)
        if !text.isEmpty {
            items.append(ContentItem(type: "text", text: text))
        }
        return

    case "AXLink":
        let linkText = !title.isEmpty ? title : collectText(e)
        let trimmed = linkText.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            items.append(ContentItem(type: "link", text: trimmed))
        }
        return  // Don't recurse — already collected child text

    case "AXTextField", "AXTextArea", "AXSearchField", "AXComboBox":
        let text = value.trimmingCharacters(in: .whitespacesAndNewlines)
        if !text.isEmpty {
            items.append(ContentItem(type: "input", text: text))
        } else {
            // Check placeholder
            let placeholder = axStr(e, "AXPlaceholderValue").trimmingCharacters(in: .whitespacesAndNewlines)
            if !placeholder.isEmpty {
                items.append(ContentItem(type: "input", text: "[placeholder: \(placeholder)]"))
            }
        }
        return

    case "AXButton":
        let btnText = !title.isEmpty ? title : desc
        let trimmed = btnText.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            items.append(ContentItem(type: "button", text: trimmed))
        }
        return

    case "AXImage":
        let altText = !desc.isEmpty ? desc : title
        let trimmed = altText.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty {
            items.append(ContentItem(type: "image", text: trimmed))
        }
        return

    case "AXWebArea":
        // Nested web area (iframe) — recurse into it
        break

    default:
        break
    }

    // Recurse into children
    for child in axChildren(e) {
        walkContent(child, &items, depth: depth + 1)
    }
}

func collectText(_ e: AXUIElement) -> String {
    var parts: [String] = []
    gatherText(e, &parts, depth: 0)
    return parts.joined(separator: " ")
}

func gatherText(_ e: AXUIElement, _ parts: inout [String], depth: Int) {
    if depth > 10 { return }
    let role = axStr(e, "AXRole")
    if role == "AXStaticText" {
        let val = axStr(e, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
        if !val.isEmpty { parts.append(val) }
    }
    for child in axChildren(e) {
        gatherText(child, &parts, depth: depth + 1)
    }
}

// ── Deep Content Extraction ─────────────────────────────────────────

func extractPageContentDeep(_ webArea: AXUIElement) -> [ContentItem] {
    var items: [ContentItem] = []
    var seen = Set<String>()
    walkContentDeep(webArea, &items, &seen, depth: 0)
    return items
}

func walkContentDeep(_ e: AXUIElement, _ items: inout [ContentItem], _ seen: inout Set<String>, depth: Int) {
    if depth > 100 { return }

    let role = axStr(e, "AXRole")
    let value = axStr(e, "AXValue")
    let title = axStr(e, "AXTitle")
    let desc = axStr(e, "AXDescription")

    // Capture text from any node that has it
    for raw in [value, title, desc] {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty && !seen.contains(trimmed) {
            seen.insert(trimmed)
            let type: String
            switch role {
            case "AXHeading": type = "heading"
            case "AXStaticText": type = "text"
            case "AXLink": type = "link"
            case "AXTextField", "AXTextArea", "AXSearchField", "AXComboBox": type = "input"
            case "AXButton": type = "button"
            case "AXImage": type = "image"
            default: type = "text"
            }
            items.append(ContentItem(type: type, text: trimmed))
        }
    }

    // Also check for deep static text in heading/link nodes
    if role == "AXHeading" || role == "AXLink" {
        let collected = collectTextDeep(e)
        let trimmed = collected.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty && !seen.contains(trimmed) {
            seen.insert(trimmed)
            let type = role == "AXHeading" ? "heading" : "link"
            items.append(ContentItem(type: type, text: trimmed))
        }
    }

    // Always recurse — never return early
    for child in axChildren(e) {
        walkContentDeep(child, &items, &seen, depth: depth + 1)
    }
}

func collectTextDeep(_ e: AXUIElement) -> String {
    var parts: [String] = []
    gatherTextDeep(e, &parts, depth: 0)
    return parts.joined(separator: " ")
}

func gatherTextDeep(_ e: AXUIElement, _ parts: inout [String], depth: Int) {
    if depth > 50 { return }
    let val = axStr(e, "AXValue").trimmingCharacters(in: .whitespacesAndNewlines)
    if !val.isEmpty { parts.append(val) }
    let title = axStr(e, "AXTitle").trimmingCharacters(in: .whitespacesAndNewlines)
    if !title.isEmpty { parts.append(title) }
    for child in axChildren(e) {
        gatherTextDeep(child, &parts, depth: depth + 1)
    }
}

// ── Output ───────────────────────────────────────────────────────────

func writeOutput(_ str: String, toFile path: String?) {
    if let path = path {
        try? str.write(toFile: path, atomically: true, encoding: .utf8)
        fputs("wrote \(str.count) bytes to \(path)\n", stderr)
    } else {
        print(str)
    }
}

func toJSON(_ obj: Any) -> String {
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys]),
       let str = String(data: data, encoding: .utf8) {
        return str
    }
    return "{}"
}

// ── Commands ─────────────────────────────────────────────────────────

func scrapeContent(outFile: String?, deepDomains: Set<String> = []) {
    guard let pid = findChromePid() else {
        writeOutput(toJSON(["error": "chrome_not_running"]), toFile: outFile)
        return
    }

    let ax = AXUIElementCreateApplication(pid)
    AXUIElementSetAttributeValue(ax, "AXEnhancedUserInterface" as CFString, true as CFBoolean)

    guard let windows = axAttr(ax, "AXWindows") as? [AXUIElement], !windows.isEmpty else {
        writeOutput(toJSON(["error": "no_windows"]), toFile: outFile)
        return
    }

    let mainWindow = windows[0]

    // Never read incognito windows.
    if axStr(mainWindow, "AXTitle").contains("(Incognito)") {
        writeOutput(toJSON(["error": "private_window"]), toFile: outFile)
        return
    }

    // Find WebArea — retry with sleep if AXEnhancedUserInterface just took effect
    var webArea = findByRole(mainWindow, "AXWebArea")
    if webArea == nil {
        Thread.sleep(forTimeInterval: 1.5)
        webArea = findByRole(mainWindow, "AXWebArea")
    }

    guard let wa = webArea else {
        writeOutput(toJSON(["error": "no_web_area"]), toFile: outFile)
        return
    }

    // AXURL returns a CFURL, not a CFString — need special handling
    var url = ""
    if let ref = axAttr(wa, "AXURL") {
        if let cfURL = (ref as? URL) {
            url = cfURL.absoluteString
        } else if let s = ref as? String {
            url = s
        }
    }
    let pageTitle = axStr(wa, "AXTitle")

    // Check if URL domain matches a deep scrape domain
    var useDeep = false
    if !deepDomains.isEmpty, let urlObj = URL(string: url), let host = urlObj.host {
        useDeep = deepDomains.contains(host)
    }

    let contentItems = useDeep ? extractPageContentDeep(wa) : extractPageContent(wa)

    let contentArray = contentItems.map { item -> [String: String] in
        ["type": item.type, "text": item.text]
    }

    var result: [String: Any] = [
        "url": url,
        "title": pageTitle,
        "content": contentArray,
    ]
    if useDeep {
        result["deep"] = true
    }

    writeOutput(toJSON(result), toFile: outFile)
}

func checkChrome(outFile: String?) {
    let result: [String: Any] = ["running": findChromePid() != nil]
    writeOutput(toJSON(result), toFile: outFile)
}

// ── CLI ──────────────────────────────────────────────────────────────

// macOS hasn't granted Accessibility: say so (exit 77, EX_NOPERM) rather
// than print an empty result that looks like nothing on screen.
if !AXIsProcessTrusted() {
    FileHandle.standardError.write("no accessibility permission\n".data(using: .utf8)!)
    exit(77)
}

let args = CommandLine.arguments
let command = args.count > 1 ? args[1] : "content"

// Parse remaining args: --deep=domain1,domain2 and optional output file
var deepDomains = Set<String>()
var outFile: String? = nil
for i in 2..<args.count {
    if args[i].hasPrefix("--deep=") {
        let raw = String(args[i].dropFirst("--deep=".count))
        for d in raw.split(separator: ",") {
            let trimmed = d.trimmingCharacters(in: .whitespaces)
            if !trimmed.isEmpty { deepDomains.insert(trimmed) }
        }
    } else {
        outFile = args[i]
    }
}

switch command {
case "content":
    scrapeContent(outFile: outFile, deepDomains: deepDomains)
case "check":
    checkChrome(outFile: outFile)
default:
    fputs("usage: chrome_helper [content|check] [--deep=d1,d2] [output_file]\n", stderr)
    exit(1)
}
