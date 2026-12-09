# Contributing

Found something broken? Fixes are welcome. Snoopy has a strong point of view,
so read this first; a fix that ignores it won't be merged, however clever.
Most of it applies just as much if a coding agent writes the change.

## What Snoopy is

A quiet record of your day that runs on any Mac without fuss. Three things
come before everything else:

1. **Light.** Nobody should notice it running. No busy loops, no warm-ups,
   nothing working while idle. Start things lazily and stop them when done.
   If your change touches a collector, helper or model, measure CPU and memory
   before and after, and put the numbers in the PR.
2. **Private.** Data stays on the Mac unless the person chose a summary
   service, and then only what that service needs. Never add analytics,
   tracking or a network call nobody asked for.
3. **Works on any Mac.** No hand-tuning, no "works on my machine". If
   something needs a permission, a tool or a key, and it's missing, Snoopy
   says so in the panel with a way to fix it. Never fail silently or leave an
   empty column.

## Words people see

Everything in the panel, the app, notifications and installer output.

- Write like a person, in short plain sentences.
- No colons in sentences ("Summaries paused, no internet", not "Summaries
  paused: no internet").
- No stat strips like "9h 40m · 6 threads · 5 people". Show it through the
  design instead.
- No stock phrases ("Nothing is lost", "Seamlessly", "From a pile of X to
  Y") and no internal words ("threads", "slices", ".env", queue counts).
- Never end a paragraph with one word alone on a line, and keep lines even.
  Short status and error messages fit on one line; shorten them, don't wrap.
- Errors say what happened and what to do, calmly. No apologies, no alarm.

## Changing what people see

- **Mock it first.** Any change to the panel, layout, controls, copy or
  onboarding starts as a 1:1 mockup: a render of the real panel or a
  pixel-matched HTML page. Open an issue or draft PR with it and wait for a
  yes before writing the code.
- **Before and after.** A PR that changes anything visible includes renders
  of the real panel before and after. Use made-up data in them, never your
  own day.
- Match what's there: the same fonts, sizes, spacing and colors. Don't
  introduce a new style for one screen.

## Code

- Run with uv: `uv sync`, then `uv run pytest` and `uv run ruff check snoopy tests`.
  Lines up to 100 characters, imports sorted.
- **Fix the cause.** Don't patch around a bug in one place or clean up bad
  data by hand; fix what produced it.
- **No made-up limits.** No `max_tokens=1500`, `[:50]` or retry counts picked
  out of the air. Use the real limit (an API maximum, a context window) or
  none, and say where it comes from in a comment.
- Keep it small. Change what the fix needs, no drive-by rewrites, no new
  dependency when the standard library or what's already here will do.
- Comments explain why, not what.
- Add a test for the bug you fixed. All tests pass before you open the PR.
- Real data never goes in the repo: no screenshots, logs, databases or
  `.env` from your Mac. Tests use small made-up fixtures.

## Commits and pull requests

- Commit messages are one plain sentence about what changes for the person
  using Snoopy, in the imperative: "Say when Slack can't be read instead of
  dropping it silently", not "fix: slack collector error handling".
- No AI attribution lines ("Co-Authored-By: Claude", "Generated with...") in
  commits or PR descriptions. Credit for people goes in Thanks.
- One change per PR. The description says what was wrong, what changed and
  how you checked it, in plain words.
- Never force-push a branch someone else is reviewing.

## Rewards

While Snoopy is early and plenty is still broken, fixes are rewarded:

- **Any accepted fix** puts your name in Thanks.
- **Fix a few real bugs** (something that broke or misbehaved, setup
  failing, lost data, private data where it shouldn't be) and we'll cover a
  month of your Online summaries.

Rewards are for fixes that get merged, at the maintainer's discretion, and
the first accepted fix for a problem gets it. After merging, the maintainer
reaches out to you; nobody will ask for payment details in an issue or pull
request. Accepted fixes credit you as a co-author unless you'd rather not.

## Privacy problems

If Snoopy shows, stores or sends private data where it shouldn't, don't open
a public issue. Message the maintainer directly instead. A fix for it counts
as a real bug fix.

## Using a coding agent

You don't need to know the code. Tell Claude Code, Codex or Cursor what went
wrong and to follow this file; it can find the cause and propose a fix. Check
what it wrote against the rules above before you send it.
