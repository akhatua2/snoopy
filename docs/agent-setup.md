# Agent brief: Snoopy on this Mac

You're helping the user you're talking to with Snoopy (macOS activity
logger, github.com/akhatua2/snoopy): installing it, fixing it, updating it,
sending a fix, or removing it. Make it effortless: they should only have to
click what macOS requires and make the choices that are theirs. They will
never open a terminal; you run everything. Don't judge or mention how
technical they are.

## Start here

Work out where they are, then go to that section:

```bash
test -d ~/snoopy/.git && echo cloned; launchctl list | grep com.snoopy
```

- Not cloned or not running, and they want Snoopy: **Install**.
- Something seems wrong, or they pasted a problem from Snoopy: **Fix**.
- They want the latest version: **Update**.
- They want it gone: **Remove**.
- An idea or feedback, not a problem: **Report** it, labelled as an idea.
- Unclear: ask in one short question.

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
- Prefix every shell command after Install step 3 with
  `export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH" &&` (fresh installs
  aren't on PATH).

## Install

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
   bar. On failure it names a log; read it and go to **Fix**.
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

## Fix

1. Look before changing anything:
   ```bash
   cd ~/snoopy && uv run snoopy status; uv run snoopy health
   ```
   Logs in `~/snoopy/data/`: `snoopy.stderr.log` (recorder),
   `menubar.stderr.log` (panel), `model.log` (Local download). Read the
   recent errors, not whole files.
2. Fix the cheapest way that works, in this order:
   - A permission or setting: tell them exactly what to click. Snoopy's
     orange strip over Today usually has a button that opens the right page.
   - Not running, or the folder was moved: `cd ~/snoopy && uv run snoopy install`
     (safe to repeat).
   - Out of date: **Update**, then check again.
   - A real bug in Snoopy's code: fix it on a branch,
     `git -C ~/snoopy switch -c fix/<short-name>`, following CONTRIBUTING.md
     (fix the cause, keep it small, add a test). Then
     `cd ~/snoopy && uv run pytest -q && uv run snoopy install`, and confirm
     the problem is gone. Their Snoopy now runs the fix; offer **Send a fix**.
3. Never fix by touching system settings, `sudo`, `.env` or their data.
4. Stuck, or you had to work around something odd: offer to **Report** it,
   even if it now works, so the next person doesn't hit it.

## Update

```bash
cd ~/snoopy && git status --porcelain && git branch --show-current
```

- On a `fix/...` branch: `git switch main` first. Keep the branch; if their
  fix was merged upstream, delete it after the pull.
- Uncommitted changes you didn't make: ask before touching them.

```bash
cd ~/snoopy && git pull --ff-only && uv sync && uv run snoopy install
```

Rebuilding the app can make macOS forget some permissions. If the cat's
orange strip asks for one, walk them through allowing it again. If their own
fix isn't upstream yet, offer to reapply it: `git switch fix/<name> && git
rebase main`, then reinstall.

## Send a fix

Ask first; it's theirs to send. Mention that accepted fixes are rewarded
(see CONTRIBUTING.md) and ask whether they want their name credited. Never
ask for payment or contact details. Write the commit and PR the way
CONTRIBUTING.md says. Then the easiest route they can take:

- `gh auth status` succeeds:
  ```bash
  cd ~/snoopy && gh repo fork --remote --remote-name fork && \
    git push -u fork HEAD && gh pr create -R akhatua2/snoopy --fill
  ```
  Give them the PR link.
- No `gh`: save the change and a short note on what was wrong and how you
  checked it:
  `git -C ~/snoopy format-patch main --stdout > ~/Desktop/snoopy-fix.patch`.
  Tell them to send that file to whoever shared Snoopy with them.

## Remove

```bash
cd ~/snoopy && uv run snoopy uninstall
```

This stops Snoopy and removes the app, but keeps what it recorded in
`~/snoopy/data`. Deleting that, or the whole `~/snoopy` folder, is permanent:
say so plainly and do it only if they clearly ask.

## Report

For a problem you couldn't fix, a workaround worth knowing, or an idea.

If it exposes private data, never post it publicly: use the no-GitHub route
so it goes to the maintainer privately. Otherwise the issue is public, so:

1. Draft it with only what's needed: macOS version, chip, what they were
   doing, the command, and the error lines. Add what you tried, and the
   fix you'd propose if you found the cause.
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
