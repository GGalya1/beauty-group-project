# Word Bubbles

Two people talk; the emotionally important words of their conversation appear live as bubbles on two monitors.
Built for a Hands-on HCI lab study. Runs on one laptop. Words are chosen either **offline by word lists**
(free) or **by Claude** (online, understands context; a few cents per conversation) — see "Claude" below.

> **All code in this project was written 100% with AI** (Claude, Anthropic):
> the display with Claude Opus 4.8, the listener, bridge and `start.py` with Claude Opus 5.5.

```
 mic A ─┐                              ┌─> display window on monitor 1
        ├─> listener ──> bridge ───────┤
 mic B ─┘   speech→text   text→words   └─> display window on monitor 2
            (Vosk)        (VADER + NRC)
```

| Folder | Module | What it does |
|---|---|---|
| `display/` | 1. Display | Only shows word bubbles — see `display/README.md` |
| `listener/` | 2. Listener | Microphones → text, offline (Vosk) — see `listener/README.md` |
| `bridge/` | 3. Bridge | Text → which words, style, size → display — see `bridge/README.md` |
| `start.py` | Launcher | Sets up the microphones and starts everything with one command |

The modules only talk through JSON over WebSocket, so each can also be run and tested on its own.

---

## Quick start

**1. Install** (Python 3.10+ 64-bit, once):
```bash
pip install -r requirements.txt
```
On Linux also: `sudo apt install libportaudio2`.

**2. Try it without microphones:**
```bash
python start.py --test
```
Two browser windows open. Type sentences into the console, e.g. `a: you are so stupid` or `b: thank you, great idea`.

**3. Connect both microphones** (for Bluetooth headphones: pair and connect them first), then:
```bash
python start.py
```
The first start:
1. downloads the speech model (~128 MB) and the NRC lexicon — internet needed this one time;
2. lists the microphones — type the number for person A (e.g. the laptop's mic) and person B (e.g. the Sony headphones);
3. **calibrates**: each person talks for 6 seconds while the other is quiet. This lets the program tell the two
   people apart even though both microphones are in the same room (see below). Takes 20 seconds.

The choice is saved in `config.json`; later starts go straight to step 4.

4. Two display windows and the live transcript page open. **Drag one display window to each monitor and press F11.**
   Keep the console and `http://localhost:8766` (live transcript) on the experimenter's screen.

Stop everything with **Ctrl+C**.

| Command | |
|---|---|
| `python start.py` | normal start |
| `python start.py --setup` | choose microphones and calibrate again (other headphones, other room, other seating) |
| `python start.py --calibrate` | only calibrate again |
| `python start.py --test` | without microphones, type sentences |
| `python start.py --no-browser` | don't open browser windows |

While running, type into the console: `/clear` (empty the screens), `/pause`, `/resume`, `/lifetime 10`.

---

## Claude chooses the words

`config.json` contains `"bridge_args": ["--analyzer", "claude"]`: Claude decides which words appear, in which style and
size, using the last sentences as context. Needs internet and an API key:

1. Create a key at https://console.anthropic.com (paid separately from a Claude.ai plan; a few dollars of credit are
   enough for the whole study).
2. Save it as `bridge/claude_api_key.txt` (one line). This file is in `.gitignore` — never commit or share it.
3. `python start.py --test` and type sentences to check it.

If Claude does not answer, the bridge uses the word lists for that sentence. To work fully offline, remove
`"--analyzer", "claude"` from `bridge_args`. Details, settings and what to write in the method section:
`bridge/README.md` → "Claude mode". Claude's instructions are in `bridge/claude_prompt.md`.

Only the text of what was said is sent to Anthropic (no audio) — mention it in the consent form.

## Laptop microphone + Bluetooth headphones: what to know

- **Why calibration matters:** both microphones hear both people. The listener decides who spoke by which mic was louder.
  But a laptop's built-in mic and Bluetooth headphones record at very different volumes — the laptop mic can even be
  *louder* for the person wearing the headphones. Calibration measures this and corrects it.
  Redo it (`--setup` or `--calibrate`) whenever the seating, room or devices change.
- **Quality shown after calibration:** GOOD is fine; OK works; POOR means the program cannot reliably tell the people
  apart — put the laptop closer to person A, seat the two people further apart, or use a second headset.
- **Bluetooth headphones as microphone** switch to a "headset / hands-free" mode with lower audio quality
  (often 16 kHz or even 8 kHz). Recognition still works, but a wired headset or USB mic is more accurate.
  Make sure the headphones are not in use as a microphone by another app (Zoom, Teams).
- The laptop's own screen can be one of the two monitors.

## Where the data goes

| What | Where |
|---|---|
| Everything that was said (who, what, when, confidence) | `listener/transcripts/<session>.jsonl` |
| Every word decision (shown or not, style, size, why; Claude's answers) | `bridge/logs/session-<time>.jsonl` |
| Check a session: lost audio, delays, same mic twice | `python listener/report.py` |
| Audio (only with `"listener_args": ["--record"]` in `config.json`) | `listener/recordings/<session>/` |

Transcripts, logs and recordings stay on the laptop. In Claude mode the text of each sentence is also sent to
Anthropic's API. Mention all of this in the participants' consent form.

## Settings (`config.json`)

Created by the setup; can be edited:

```json
{
  "mics": {"A": {"name": "MacBook Pro Microphone", "hostapi": "Core Audio"},
           "B": {"name": "WH-1000XM4", "hostapi": "Core Audio"}},
  "calibration": {"offsets": {"A": 0.0, "B": 22.6}, "crosstalk_margin": 6.0, "quality": "good", "...": "..."},
  "screens": 2,
  "listener_args": ["--record"],
  "bridge_args": ["--mode", "final", "--size-scale", "1.3"],
  "display_port": 8765,
  "listener_port": 8766
}
```
`listener_args` / `bridge_args` take any option from the modules' READMEs.
