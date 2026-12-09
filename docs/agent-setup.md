# Setting up Snoopy with a coding agent

These steps are for a coding agent (Claude Code, Codex, Cursor or similar)
setting up Snoopy on the Mac it runs on. Someone pasted the prompt from the
README, and they may never have used a terminal.

## How to talk to them

- Plain words, short messages, one thing at a time. No jargon: say "the
  tools Apple uses to build apps", not "Xcode CLT".
- Before each command, say in one sentence what it does and why. They may be
  asked to approve it, so this is what they'll read when deciding.
- Run every command yourself. Only stop for things a person has to click,
  and then say exactly what to click and where it is on screen.
- Some steps take minutes. Say roughly how long, and check back on your own
  instead of asking them to tell you when it's done.

## What you must not do

- Don't ask for an API key, and never put one in a command, file or message.
  Keys go into Snoopy's own panel, never through you.
- Don't click or approve macOS permission dialogs, and don't change System
  Settings yourself. Tell them what to click instead.
- Don't use `sudo`, and don't edit `.env` or settings this guide doesn't
  mention.

## 1. Check the Mac

```bash
sw_vers -productVersion && uname -m && df -h ~ | tail -1
```

Snoopy needs Apple silicon (`arm64`). On `x86_64`, stop and say kindly that
Snoopy doesn't run on Intel Macs yet. It needs about 3 GB free to build, and
3 GB more if they later choose Local summaries.

## 2. Apple's build tools

```bash
xcode-select -p
```

If that fails, run `xcode-select --install`. Tell them a window will pop up
asking to install "command line developer tools", and to click **Install**,
then **Agree**. If they can't see it, it may be behind other windows. Check
`xcode-select -p` every 30 seconds until it works; this takes 5 to 15
minutes. Nothing else can start until it's done.

## 3. uv (installs Snoopy's Python parts)

```bash
command -v uv || curl -LsSf https://astral.sh/uv/install.sh | sh
```

## 4. Rust (builds Snoopy's fast parts)

```bash
command -v cargo || curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
```

New installs aren't on the PATH of an open terminal. Start every command
from here on with
`export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH" &&`.

## 5. Get Snoopy

Put it in `~/snoopy` unless they asked for somewhere else.

```bash
if [ -d ~/snoopy/.git ]; then git -C ~/snoopy pull --ff-only
else git clone https://github.com/akhatua2/snoopy.git ~/snoopy; fi
```

## 6. Build it

```bash
cd ~/snoopy && uv sync
```

The first build takes a few minutes. Use a long timeout or run it in the
background. If it fails while linking, step 2 isn't finished; wait for it and
try again.

## 7. Install

```bash
cd ~/snoopy && uv run snoopy install
```

This builds the Snoopy app, starts recording and puts a cat icon in the menu
bar. If it fails, it names a log file. Read it and fix the cause.

To make sure it's running:

```bash
launchctl list | grep com.snoopy; pgrep -f snoopy.menubar >/dev/null && echo "menu bar running"
```

Both `com.snoopy.daemon` and `com.snoopy.menubar` should be listed.

## 8. Walk them through the cat

Go one step at a time and wait for them between steps.

1. **Find the cat.** It's a small cat face in the menu bar, at the top right
   of the screen near the clock. On MacBooks with a notch, extra icons can
   hide behind it. If they can't find it, run `open ~/Applications/Snoopy.app`
   and the panel opens by itself.
2. **Allow each row.** The panel lists what Snoopy needs to see, each with an
   **Allow** button. Some show a macOS pop-up (click **Allow** or **OK**).
   Others open System Settings, where they turn on the switch next to
   Snoopy. A row that says to reopen Snoopy has its own button for that. It's
   fine to skip any row; Snoopy just won't see that part.
3. **Pick how summaries are written.** Explain the three choices simply:
   - **Online**: the clearest summaries. Paste an OpenAI or Claude API key
     into the panel, then press Check. It costs about $10 a month. Keys come
     from platform.openai.com or console.anthropic.com, under API keys, and
     need a little credit added.
   - **Local**: free and private, written on this Mac. It downloads 3 GB
     after they press Done, and summaries are simpler.
   - **Just log**: no summaries, only what was open and when. They can change
     this later from the cat.

   If they aren't sure, suggest Local, or Just log on a Mac with little
   space.
4. **Press Done.** The cat starts its timeline. With Local, a bar shows the
   download.

`snoopy install` may have mentioned two lines for `~/.zshrc`. These only let
Snoopy see commands typed into Terminal, which most people never use. Skip it
unless they ask.

## If something goes wrong

- Logs are in `~/snoopy/data/`: `snoopy.stderr.log` (recording),
  `menubar.stderr.log` (the cat) and `model.log` (the Local download).
- To start over: `cd ~/snoopy && uv run snoopy uninstall`, then step 7.
- Tell them what broke in plain words. Don't try a fix that touches system
  settings.
