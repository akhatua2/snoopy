<p align="center">
  <img src="assets/readme/cat.png" width="120" alt="Snoopy, a small cat" />
</p>

<h1 align="center">Snoopy</h1>

<p align="center"><b>A memory for your Mac.</b><br/>It keeps track of your day, so you don't have to.</p>

<p align="center">
  <img src="assets/readme/panel.png" width="420" alt="The Snoopy panel in the menu bar, showing today's timeline" />
</p>

<p align="center">A small cat lives in your menu bar. Click it to see your day so far.</p>

<br/>

<p align="center">
  <img src="assets/readme/ask-anything.png" alt="Ask it anything. What you promised someone, the article you half remember, where you left off on a bug, yesterday at a glance, and one-click call recording." />
</p>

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

<p align="center">
  <img src="assets/readme/build-on-it.png" alt="Build on top of it. Your whole day sits in one SQLite file and a folder of screenshots. Ideas: replies drafted in your own texting style, a heads-up before meetings with what you owe the other person, and a memory every AI you use can draw on." />
</p>

<br/>

## Try it

macOS only, and still early.

```bash
git clone https://github.com/akhatua2/snoopy.git && cd snoopy && uv sync && uv run snoopy install
```

macOS will ask for a few permissions. Skip any you like. Snoopy records what it can and tells you what's missing.

<br/>

<p align="center"><sub>MIT License</sub></p>
