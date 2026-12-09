# Agent brief: install Snoopy on this Mac

You're installing Snoopy (macOS activity logger, github.com/akhatua2/snoopy)
for the user you're talking to. Make it effortless: they should only have
to click what macOS requires and make one choice. Don't judge or mention how
technical they are.

## Rules

- Run all commands yourself. Stop only for clicks a human must make, and say
  exactly what to click and where.
- Before each command, one short sentence on what it does (they may have to
  approve it). Clear words over jargon. Keep messages brief.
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
   Require `arm64`; on Intel, stop (unsupported). Need ~3 GB free.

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
   3. **Summaries.** Recommend Online: it writes the best summaries and
      leaves their Mac alone. Offer two choices:
      - Online (recommended): best quality, ~$10/month, nothing heavy runs
        on their Mac. They paste an OpenAI or Claude API key into the panel
        and press Check. No key yet? See "Getting a key"; offer to walk them
        through it.
      - Just log: free, no summaries, only what was open and when. They can
        switch to Online later from the cat.
      The panel also shows Local (a model running on the Mac). Don't suggest
      it. If they ask, or want nothing to leave their Mac, explain the cost:
      a 3 GB download, simpler summaries, and memory and battery use.
   4. Press **Done**.

## Getting a key

If they pick Online and have no key, walk them through it. Open each page for
them with `open <url>`; they sign in and click. An API key is separate from a
ChatGPT or Claude subscription, and needs its own prepaid credit ($5–10 is
plenty to start).

- **OpenAI**
  1. `open https://platform.openai.com/settings/organization/billing` →
     sign in or sign up → Add payment details → add credit.
  2. `open https://platform.openai.com/api-keys` → Create new secret key →
     any name → Create → Copy.
- **Claude**
  1. `open https://console.anthropic.com/settings/billing` → sign in or
     sign up → Buy credits.
  2. `open https://console.anthropic.com/settings/keys` → Create Key → any
     name → Add → Copy.

The key is shown only once. Tell them to paste it straight into Snoopy's
panel and press Check, and not to paste it into this chat. "No credit left"
in the panel means the credit hasn't landed yet; wait a minute and Check
again. Page layouts change: if a button isn't where you said, ask what they
see and adapt.

## Troubleshooting

- Logs in `~/snoopy/data/`: `snoopy.stderr.log` (recorder),
  `menubar.stderr.log` (panel), `model.log` (Local download).
- Reset: `cd ~/snoopy && uv run snoopy uninstall`, then step 6.
- If a fix would touch system settings, don't; explain the problem to them.

## Reporting a problem

If a step still fails after a reasonable attempt to fix it, offer to report it
so it gets fixed. If you found the cause, include the fix you'd propose, following
CONTRIBUTING.md:
accepted fixes are rewarded, so tell them, and ask if
they want their name credited. Never ask for payment details.

If the problem exposes private data, don't post it anywhere public; use the
no-GitHub route below so it goes to the maintainer privately.

The issue is public, so:

1. Draft it with only what's needed: macOS version, chip, the step number,
   the command, and the error lines. Add what you tried.
2. Strip anything personal: replace `/Users/<name>` with `~`, and leave out
   emails, names, keys, hostnames, window titles, app or site names, and
   anything else from `~/snoopy/data/` that isn't the error itself. Never
   attach logs whole, screenshots or the database.
3. Show them the exact title and body. Post only after they say yes.
4. Send it the easiest way they can:
   - `gh auth status` succeeds: `gh issue create -R akhatua2/snoopy --title "..." --body "..."`.
   - They have a GitHub account: open a prefilled page and let them press
     Submit: `open "https://github.com/akhatua2/snoopy/issues/new?title=<urlencoded>&body=<urlencoded>"`.
   - No GitHub: save it to `~/Desktop/snoopy-problem.txt`, copy it with
     `pbcopy < ~/Desktop/snoopy-problem.txt`, and tell them to paste it in a
     message to whoever shared Snoopy with them.
5. If an issue was opened, give them its link.
