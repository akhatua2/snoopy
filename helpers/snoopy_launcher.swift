// Snoopy.app launcher.
//
// launchd starts this executable (inside Snoopy.app) with the Python module
// to run, e.g. `Snoopy -m snoopy.daemon`. It runs the project's Python as a
// child process and stays alive as its parent. macOS attributes a child's
// privacy access to its "responsible" app, so Full Disk Access, Accessibility
// and the other grants show up as "Snoopy" with its icon instead of as
// anonymous `python3` entries tied to whichever interpreter happens to be
// installed.
//
// Started with no arguments (opened from the Dock, Finder or Spotlight), it
// makes sure the menu bar agent is running, asks it to open the journal
// window and exits, so it never starts a duplicate.

import Foundation

let info = Bundle.main.infoDictionary ?? [:]
guard let root = info["SnoopyRoot"] as? String else {
    FileHandle.standardError.write("Snoopy: SnoopyRoot missing from Info.plist\n".data(using: .utf8)!)
    exit(78)  // EX_CONFIG
}

var args = Array(CommandLine.arguments.dropFirst())
if args.isEmpty {
    // A marker for an agent that is only now starting, a notification for
    // one already running; whichever sees it first opens the window.
    let marker = root + "/data/.open-journal"
    FileManager.default.createFile(atPath: marker, contents: nil)
    DistributedNotificationCenter.default().postNotificationName(
        NSNotification.Name("com.snoopy.openJournal"), object: nil, userInfo: nil,
        deliverImmediately: true)
    let kick = Process()
    kick.executableURL = URL(fileURLWithPath: "/bin/launchctl")
    kick.arguments = ["kickstart", "gui/\(getuid())/com.snoopy.menubar"]
    try? kick.run()
    kick.waitUntilExit()
    exit(0)
}

let child = Process()
child.executableURL = URL(fileURLWithPath: root + "/.venv/bin/python3")
child.arguments = args
// The menu bar runs on the interpreter copied into the bundle, so its
// window counts as Snoopy.app: one Dock icon, the one the user pinned.
if args.count >= 2, args[0] == "-m", args[1] == "snoopy.menubar",
   let home = info["SnoopyPythonHome"] as? String, let site = info["SnoopySite"] as? String,
   let exe = Bundle.main.executableURL?.deletingLastPathComponent()
       .appendingPathComponent("SnoopyPython"),
   FileManager.default.isExecutableFile(atPath: exe.path) {
    var env = ProcessInfo.processInfo.environment
    env["PYTHONHOME"] = home
    child.environment = env
    child.executableURL = exe
    child.arguments = ["-c", "import runpy, site, sys; site.addsitedir(\(site.debugDescription));"
        + " sys.argv = ['snoopy.menubar'] + sys.argv[1:];"
        + " runpy.run_module('snoopy.menubar', run_name='__main__', alter_sys=True)"]
        + Array(args.dropFirst(2))
}
child.currentDirectoryURL = URL(fileURLWithPath: root)

// Pass launchd's stop signals on to Python so it shuts down cleanly.
var sources: [DispatchSourceSignal] = []
for sig in [SIGTERM, SIGINT, SIGHUP] {
    signal(sig, SIG_IGN)
    let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    src.setEventHandler { if child.isRunning { kill(child.processIdentifier, sig) } }
    src.resume()
    sources.append(src)
}

child.terminationHandler = { p in
    exit(p.terminationReason == .uncaughtSignal ? 128 + p.terminationStatus : p.terminationStatus)
}

do {
    try child.run()
} catch {
    FileHandle.standardError.write("Snoopy: cannot start \(root)/.venv/bin/python3: \(error)\n".data(using: .utf8)!)
    exit(69)  // EX_UNAVAILABLE
}
dispatchMain()
