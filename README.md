# EasyTODO — voice todos with a global hotkey (Windows)

Hold a hotkey, say a todo, let go — it's transcribed **locally** (faster-whisper, GPU if
available) and saved. Another hotkey pops your list out of the top-right corner.

| Hotkey | Action |
|---|---|
| **hold Ctrl+Shift+R** | Push-to-talk: records while held, saves when you let go |
| **Ctrl+Shift+T** | Show / hide the todo panel |

Both can be changed from the ⚙ button in the panel (click a box, press the new combo —
it takes effect immediately).

## The recording pill
A small pill pops out of the top-right corner while recording. It shows *Starting mic…*
for a moment, then *Listening…* with a circle that pulses with your voice — start talking
once it says Listening (an idle mic can take ~1s to wake up).

## The todo panel
- tick to mark done (shows when it was done), untick to reopen
- double-click a todo to edit (Enter saves, Esc cancels), ✕ deletes
- type in the box at the top + Enter to add one by hand
- **●** records with the mouse: click to start, it turns into **■**, click again to save
- **⚙** settings: change hotkeys, turn *Start with Windows* on/off
- **⇅ Newest first / Oldest first** flips the list order
- *Show done* / *Clear done*
- Esc, ✕, or clicking anywhere else tucks the panel away

Tray icon (blue ✓, red while recording): click to show todos, right-click to quit.

> The default hotkeys take over Ctrl+Shift+R (hard reload) and Ctrl+Shift+T (reopen closed
> tab) in browsers while the app runs — pick others in ⚙ if you use those.

## Install & run

```
pip install -r requirements.txt
start.bat
```
(or `pythonw voice_todo.pyw`). To launch it when you log in, tick **Start with Windows**
in ⚙ settings (adds an `EasyTODO` entry under
`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`; untick to remove it).

The Whisper model runs in a background worker process so hotkeys and UI stay responsive.
It takes ~20s to warm up after launch; anything recorded before then is queued, not lost.
The first run downloads the model (~500 MB for `small`).

## Files (created next to the script, not committed)
- `todos.json` — your todos
- `config.json` — hotkeys, whisper model (`tiny`/`base`/`small`/`medium`/`large-v3`),
  language (`null` = auto-detect), device (`auto`/`cuda`/`cpu`), max recording length,
  list order. Edit and restart, or use ⚙ for hotkeys.
- `voice_todo.log` — log
