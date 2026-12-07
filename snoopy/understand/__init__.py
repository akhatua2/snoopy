"""Understanding what you did, as you go.

  provider.py  the model interface (OpenAI first; nothing is sent without a key)
  notes.py     runs of screen frames + their logs -> short notes
  worker.py    the daemon worker: notes, then session labels, every ~90 s

Sessions, briefs and labels live in snoopy/journal.py, which reads the notes.
"""
