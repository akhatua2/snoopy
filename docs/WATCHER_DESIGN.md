# Event-driven watcher: design

Draft for review, 2026-12-09. No code yet.

The recorder learns what you are doing by asking on a clock. Seven collectors
ask every 2 seconds, and several start a new program each time they ask. This
design has macOS tell the recorder when something changes instead. Nothing it
stores changes shape.

## Where the recorder's time goes today

Measured 2026-12-09, 13:50 to 14:20, on this Mac, with the recorder freshly
restarted on main (26c017c) and the Claude app in front.

The recorder itself uses **5.1% of a core**. The programs it starts use
another **1.8 to 2.8%**. It wakes **7 to 8 times a second**.

A 30-second `sample` of the recorder, split by thread, divides the 5.1% like
this:

| Work | Share of a core | Who does it |
|---|---|---|
| Starting programs and reading their answers | about 1.4% | applifecycle (`ps` every 10 s), dock (every 5 s), others in the next table |
| Screenshots: capture, signature thumbnail, HEIC | about 1.0% | screen, only while it keeps a frame |
| Reading every on-screen window into Python, plus Accessibility reads of the front app | about 1.0% | screen and window, every 2 s each |
| Walking `~/.claude/projects` (233 folders, 2,106 files) and checking every transcript's date | about 0.9% | claude, every 15 s |
| Database reads and writes | about 0.3% | buffer flush, Messages, others |
| Everything else | about 0.5% | |

Programs the recorder starts, counted over 4 minutes and scaled to an hour
(1,560 an hour in all; an earlier 3-minute count gave 1,720):

| Program | Per hour | Who starts it | With the watcher |
|---|---|---|---|
| `dock_helper` | 675 | dock, every 5 s | gone |
| `chrome_helper` | 375 | pagecontent, every 10 s while Chrome is in front | gone |
| `ps` | 345 | applifecycle, every 10 s | gone |
| `lsof` | 120 | network | gone, through libproc |
| `open` | 30 | camera and location, which must start as apps of their own | stays |
| `pmset` | 15 | battery | could read IOKit's power source info directly; left for later |

`whatsapp_helper`, `slack_helper`, `discord_helper` and `osascript` join the
list while those apps are in front or something plays. The earlier count
caught `whatsapp_helper` at 100 an hour and `osascript` at 20.

Only the screenshots are real work. Almost all the rest is asking whether
something changed, and usually nothing did.

## Goal

- The recorder and everything it runs use about 2% of a core while you work,
  down from 7 to 8%, and close to nothing while you read or step away.
- It wakes about once a second, not 7 to 8 times.
- It starts no programs, except AppleScript for a playing tab's address while
  something plays.
- Same data or better, and the same tables and rows.

## The watcher

One small Swift program, `helpers/watcher`, that the recorder starts and keeps
running. It sits in a run loop, listens to macOS, and writes one line of JSON
per event. Python reads the lines and hands each one to the collector that owns
that table.

- **A child program, not an app.** macOS counts a child program's access
  against Snoopy.app (see `snoopy_launcher.swift`), so the watcher uses the
  Accessibility and Automation access Snoopy already has. Setup gets no new
  prompt. Today's Slack, WhatsApp, Dock and Chrome helpers already work this
  way.
- **Swift.** The five Accessibility helpers it takes over are already Swift
  (about 1,300 lines), and their reading code moves over mostly as it is.
  Accessibility observers and workspace notifications are native in Swift.
  Rust would need a binding for every call. From Python, the same calls go
  through PyObjC, and that bridge is a large part of today's cost.
- **Its own process.** An app that hangs can hang Accessibility calls into it.
  In its own process, that never stalls or crashes the recorder.

### What it listens to

| Today | With the watcher | Still checked on a timer |
|---|---|---|
| **window**: front app, its window title, and the whole window list, every 2 s | App switches from NSWorkspace. An Accessibility observer on the front app reports when its focused window changes, its title changes, or a window moves, resizes, opens or closes | Title re-read at the 2-minute checkpoint the window log already writes; whether you're active, every 15 s (below) |
| **applifecycle**: `ps` every 10 s | NSWorkspace app launched and app quit. The stale list `applifecycle.py` works around came from asking without a run loop, and the watcher has one | Full list once after each wake |
| **system**: lock state and clock gaps, every 5 s | NSWorkspace sleep, wake, screens off, screens on; macOS's screen-locked and unlocked notices | None |
| **slack, whatsapp, discord, pagecontent**: front-app check every 2 s, then a new helper process every 2 to 10 s while that app is in front | Switching to the app starts reading. The reading code runs inside the watcher, so no new process each time. Reads follow the app's own change notices where it sends them reliably, checked per app | Today's pace (2 s while you type, 10 s otherwise), until an app's notices are verified |
| **dock**: `dock_helper` every 5 s | An observer on the Dock's items for badge changes, if the Dock sends them | Otherwise an in-process read at today's 5 s, with no new process |
| **zoom**: window list every 15 s, participants through AppleScript and System Events | The meeting window opening and closing. Participants read with Accessibility directly, which may drop the need for System Events access | Participants every 5 min in a meeting, as today |
| **playing**: tab strip every 5 s while the speakers play | Core Audio reports output starting, which starts it. Tab strip read in-process | AppleScript for the tab's address, only while something plays |
| **screen**: whole window list every 2 s, to notice switches | Switches and title changes arrive as events. The window list is read only when deciding on a capture | The 15 s change check, backing off when idle, as today |
| **clipboard**: change count every 2 s | macOS has no clipboard notice, so this stays a check, but on a watcher timer with tolerance so its wakeups share slots with others | Every 2 s |

**Active time.** The window log counts a moment as active if there was input
in the last 60 s. Today the recorder samples input every 2 s. The watcher
can't see keystrokes without Input Monitoring, which is another permission, so
it samples the input idle time every 15 s instead, a quarter of the 60 s rule.
That gives the same answer to within 15 s per stretch of activity.

## Same idea, no new native code

- **claude**: watch `~/.claude/projects` with FSEvents, which the filesystem
  collector already uses, and read only the transcripts that changed. That
  removes about 0.9% of a core on its own.
- **shell**: watch `~/.zsh_history` instead of reading it every 10 s.
- **filesystem**: already uses FSEvents, but its thread wakes twice a second to
  check whether it should stop. Moving it onto the watcher that claude uses,
  which sleeps until macOS reports a change, removes those wakeups.
- **network**: replace `lsof` every 60 s with direct calls to the system's
  process-info library (libproc) in the Rust extension, which already parses
  `lsof`'s output today.
- **messages, notes, mail, browser**: these read databases every 15 s to
  5 min. They could follow the database's write-ahead log instead. After #46
  they're cheap, so they're left for later.

## How the recorder talks to the watcher

- The recorder starts `helpers/watcher` with pipes. One thread blocks on its
  output, so it costs nothing while nothing happens.
- One JSON object per line, with a time and a kind, for example:
  `{"t": 1765317600.12, "kind": "focus", "app": "Slack", "bundle": "com.tinyspeck.slackmacgap", "pid": 812, "title": "…", "bounds": [0, 25, 1512, 957]}`.
  The kinds are: focus, title, launch, quit, sleep, wake, lock, unlock, chat,
  page, dock, playing, clipboard, permission, error.
- Collectors keep their tables, de-duplication, checkpoints and private-window
  masking. Only what wakes them changes: `BaseCollector` gains `on_event()`.
  Timers stay where a collector really needs one, such as the window log's
  2-minute checkpoint.

## When something goes wrong

Nothing fails silently:

- **The recorder stops.** The watcher sees its input close and exits, with no
  timer needed.
- **The watcher exits or stops answering.** The recorder restarts it after 1 s,
  then 5 s, then 30 s, and records each failure in the run status.
  `snoopy health` shows it, and so does the panel's orange strip, for example
  "Snoopy stopped watching apps. Restarting."
- **A permission is missing.** The watcher checks Accessibility at start and
  on every app switch, and reports through `permissions.note`, as today.
- **An app hangs.** Reads run on a separate queue for each app, so a hung app
  holds up only its own reads, never app-switch events or other apps. macOS's
  own Accessibility timeout (6 s) ends the stuck call.
- **Event floods**, from a terminal or video player that retitles itself many
  times a second. Events are merged per window within 1 s, and the latest title
  wins. That's still twice as fine as today's 2 s polls.

The orange-strip wording gets a 1:1 mockup to approve before any code, like
every UI change.

## Private, and any Mac

- **Private windows are never read.** Before reading anything, the watcher
  checks the window the way `chrome_helper` does today, and skips it if it's
  incognito. Python's `PrivateWindows` check stays as a second guard.
- **Nothing leaves the Mac.** Events go over a pipe between two local
  processes. No port is opened.
- **Intel and Apple Silicon.** The watcher is built for both and joined into
  one binary with `lipo`. Today's helpers are Apple Silicon only, so on an
  Intel Mac they fail. That's a gap in the current setup, and this fixes it for
  the helpers the watcher replaces.

## What changes for the journal

The journal reads the database, so the window, slicing and Low, Mid and High
need no changes. The data improves:

- App switches and window titles carry their real times, not times rounded to
  the next 2 s poll. Mid's starts and ends get exact.
- Chats are read when they change, so fewer messages scroll past between reads.
- App launches and quits land on time, not up to 10 s late.
- Visits under 2 s, which polling never saw, now arrive. The first step's
  side-by-side day checks that slicing treats them like today's shortest
  visits.

## Steps

One change per PR. Each PR reports CPU, wakeups, memory and programs started,
before and after. Each has tests: the collectors get events from a fake
watcher that replays recorded JSON lines, so tests need no permissions and run
in CI.

0. **Measure each collector.** Every collector records its own CPU time, like
   screen already does, and `snoopy health` shows it. This gives the baseline
   for every later step.
1. **claude on FSEvents.** The smallest change: about 0.9% of a core, no native
   code.
2. **The watcher, first part**: app switches, titles, launches and quits, sleep
   and wake, lock and unlock. It runs beside the current collectors for a day,
   writing to a scratch table. Compare that day with the polled rows, then
   switch window, applifecycle and system over.
3. **Chat apps.** Move Slack, WhatsApp, Discord and Chrome page reading into
   the watcher at today's pace, which removes their programs. Then move each app
   onto its own change notices once they're verified for that app.
4. **Dock, Zoom, playing.**
5. **Screen**: notice switches from events.
6. **shell and filesystem on the shared file watcher, network through libproc.**
7. **Delete** the one-shot helpers and the old polling code.

## Expected result

These are estimates. Each step measures the real number.

| | Now | After |
|---|---|---|
| Recorder CPU | 5.1%, plus 1.8 to 2.8% in programs it starts, about 7 to 8% in all | about 2% in all, watcher included, while you work; under 0.5% while you read |
| Wakeups | 7 to 8 a second | about 1 to 2 a second |
| Programs started | about 1,720 an hour | near 0 |
| Memory | recorder 85 MB | recorder about the same; watcher about 10 to 25 MB |

Where the saving comes from:

- **About 3.2 to 4.2% of a core**: no programs started. That's 1.8 to 2.8% in
  the programs themselves, plus 1.4% in the recorder threads that start them
  and read their answers.
- **About 1%**: no window-list or front-app polling.
- **About 0.9%**: claude stops walking its folder.

What remains, about 2%, is screenshots (about 1%), database writes, the
watcher itself, and Python in between.

## Not doing

- **Free-threaded Python (3.14t).** The recorder's threads spend almost all
  their time waiting, so removing the global lock saves nothing. Code running
  on a single thread gets a little slower. PyObjC and pyo3 builds without the
  lock are still experimental.
- **Rewriting the recorder in Rust.** The cost comes from asking on a clock and
  starting programs. A faster language would do the same asking. Python stays
  for storage, scheduling and summaries, where it costs almost nothing.

## Open questions

1. Should each step run beside the current code for a day before switching?
   It's slower but catches data differences. I recommend yes.
2. After a switch, keep the old polling as a fallback, or delete it in step 7?
   I recommend deleting it. A fallback that never runs goes stale and fails
   when it's finally needed.
