<p align="center">
  <img src="assets/readme/cat.png" width="120" alt="Snoopy, a small cat" />
</p>

<h1 align="center">Snoopy</h1>

<p align="center"><b>A memory for your Mac.</b><br/>It keeps track of your day, so you don't have to.</p>

<p align="center">
  <img src="assets/readme/panel.png" width="480" alt="The Snoopy panel in the menu bar, showing today's timeline" />
</p>

<p align="center">A small cat lives in your menu bar. Click it to see your day so far.</p>

<br/>

## Ask it anything about your days

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/readme/promise.png" alt="Asking what you promised someone last week" /><br/>
      <b>Remember what you promised</b><br/>
      Get the answer, and the exact message it came from.
    </td>
    <td width="50%" valign="top">
      <img src="assets/readme/update.png" alt="Asking what you got done this week" /><br/>
      <b>Write your weekly update in seconds</b><br/>
      From what actually happened, not what you remember.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/readme/link.png" alt="Finding an article you half remember" /><br/>
      <b>Find the thing you half remember</b><br/>
      That article, video or link from days ago.
    </td>
    <td width="50%" valign="top">
      <img src="assets/readme/leftoff.png" alt="Asking where you left off on a project" /><br/>
      <b>Pick up right where you left off</b><br/>
      Even after a week away.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/readme/time.png" alt="Yesterday as a timeline with time spent per hour" /><br/>
      <b>See where your time really went</b><br/>
      Every dash is an hour of your day.
    </td>
    <td width="50%" valign="top">
      <img src="assets/readme/record.png" alt="The record pill in the menu bar: ready, recording, saved" /><br/>
      <b>Record any call with one click</b><br/>
      No bot joins. Your voice and theirs are saved separately.
    </td>
  </tr>
</table>

<br/>

## It sees more than you'd think

<p align="center">
  <img src="assets/readme/low.png" alt="Snoopy's most detailed view: every five minutes, with screenshots, messages, searches and pages" />
</p>

Zoom all the way in and every five minutes of your day is there. The screenshots, the messages, what you searched, the page you read, what you copied, what you asked Claude, and when you stepped away.

Works with Chrome, Arc, Safari, Firefox, Messages, WhatsApp, Slack, Discord, Mail, Calendar, Claude Code, your terminal and more.

<br/>

## Private by design

<p align="center">
  <img src="assets/readme/folder.png" width="560" alt="Snoopy's data folder on your Mac" />
</p>

**It all lives in one folder on your Mac.** No account, no Snoopy server. Delete the folder and it's gone.

**Private windows stay private.** Incognito windows are blacked out of every screenshot, like the one above. If Snoopy isn't sure, it blacks it out anyway.

**Recordings never leave your Mac.**

**You choose who reads your day.** Run a model on your own Mac and nothing leaves it. Or bring your own OpenAI key, and the notes and screenshots for each write-up go to OpenAI.

**Passwords are left out.** Nothing copied from a password manager is saved.

<br/>

## Try it

macOS only, and still early.

```bash
git clone https://github.com/akhatua2/snoopy.git && cd snoopy && uv sync && uv run snoopy install
```

macOS will ask for a few permissions. Skip any you like. Snoopy records what it can and tells you what's missing.

<br/>

<p align="center"><sub>MIT License</sub></p>
