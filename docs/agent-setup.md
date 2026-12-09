# Agent brief: install Snoopy on this Mac

You're installing Snoopy (macOS activity logger, github.com/akhatua2/snoopy)
for the user you're talking to. Assume they're non-technical.

## Rules

- Run all commands yourself. Stop only for clicks a human must make, and say
  exactly what to click and where.
- Before each command, one plain sentence on what it does (they may have to
  approve it). No jargon.
- Long steps: state the expected wait, then poll; don't ask them to report back.
- Never request, handle, echo or write an API key. Keys are entered only in
  Snoopy's menu-bar panel.
- Never click/approve macOS permission dialogs or change System Settings. No
  `sudo`. Don't edit `.env`.
- Prefix every shell command after step 3 with
  `export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH" &&` (fresh installs
  aren't on PATH).

## Steps

1. **Preflight.** `sw_vers -productVersion && uname -m && df -h ~ | tail -1`.
   Require `arm64`; on Intel, stop (unsupported). Need ~3 GB free (+3 GB if
   they later pick Local).

2. **Command line tools** (git, linker, swiftc). `xcode-select -p`; if it
   fails, `xcode-select --install`. They must click Install → Agree in the
   dialog (may be behind other windows). Download is roughly 1 GB; poll
   `xcode-select -p` every 30 s, 5–15 min. Blocks everything after it.

3. **uv + Rust.**
   ```bash
   command -v uv || curl -LsSf https://astral.sh/uv/install.sh | sh
   command -v cargo || curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
   ```

4. **Clone** to `~/snoopy` (unless they want elsewhere).
   ```bash
   if [ -d ~/snoopy/.git ]; then git -C ~/snoopy pull --ff-only
   else git clone https://github.com/akhatua2/snoopy.git ~/snoopy; fi
   ```

5. **Build.** `cd ~/snoopy && uv sync`. First run compiles Rust, several
   minutes: long timeout or background. A link error means step 2 isn't done.

6. **Install.** `cd ~/snoopy && uv run snoopy install`. It builds
   `~/Applications/Snoopy.app`, loads LaunchAgents and shows a cat in the menu
   bar. On failure it names a log; read it and fix.
   Verify: `launchctl list | grep com.snoopy` lists `com.snoopy.daemon` and
   `com.snoopy.menubar`.
   Ignore its `~/.zshrc` hint unless they ask (only matters for Terminal users).

7. **Hand-off.** Walk them through it one step at a time, waiting between:
   1. Click the cat icon, top-right of the screen near the clock. If hidden
      (MacBook notch), run `open ~/Applications/Snoopy.app`; the panel opens.
   2. Press **Allow** on each row. Some show a macOS pop-up (Allow/OK);
      others open System Settings, where they switch Snoopy on. A row may ask
      to reopen Snoopy; it has its own button. Skipping a row is fine.
   3. **Summaries**, three choices:
      - Online: best quality, ~$10/month. They paste an OpenAI or Claude API
        key (platform.openai.com or console.anthropic.com → API keys, needs
        credit) into the panel and press Check.
      - Local: free, private, simpler summaries; 3 GB download after Done.
      - Just log: no summaries. Changeable later.
      If unsure, suggest Local (Just log if low on disk).
   4. Press **Done**. With Local, a progress bar shows the download.

## Troubleshooting

- Logs in `~/snoopy/data/`: `snoopy.stderr.log` (recorder),
  `menubar.stderr.log` (panel), `model.log` (Local download).
- Reset: `cd ~/snoopy && uv run snoopy uninstall`, then step 6.
- If a fix would touch system settings, don't; explain the problem to them.
