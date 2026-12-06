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

**3. Connect the microphones** (DJI / Warm Box receiver into the laptop; Bluetooth headphones: pair and connect), then:
```bash
python start.py
```
Every start first asks **which microphones are used today** (Enter = the same as last time):
```
  1)  Laptop microphone + Sony headphones (old setup)        [ready]
  2)  DJI Mic Mini 2 (one receiver, two transmitters)         [ready, last used]
  3)  Warm Box wireless lavalier mics                         [not set up yet]
```
The first time a setup is chosen:
1. the speech model (~128 MB) and the NRC lexicon are downloaded — internet needed this one time;
2. it lists the microphones — type the number of the DJI receiver, or of the device for person A and for person B
   (see "Microphone setups" below);
3. **calibrates**: each person talks for 6 seconds while the other is quiet. This lets the program tell the two
   people apart even though both microphones are in the same room (see below). Takes 20 seconds.
   If A and B turn out to be swapped (e.g. transmitter 2 clipped on person A), it offers to swap them.

Each setup keeps its own devices and calibration in `config.json`, so switching between them costs nothing;
later starts of the same setup go straight to step 4.

4. Two display windows and the live transcript page open. **Drag "Word Bubbles – A" to the monitor behind person A
   and "Word Bubbles – B" behind person B, press F11 in each.** Each screen shows only the words of its person.
   Keep the console and `http://localhost:8766` (live transcript) on the experimenter's screen.
   **Once per TV:** press **D** in its window and set the yellow **no-word zone** (default: bottom centre, where the
   head covers the screen) and the **size of all bubbles** (default × 0.75). Each screen remembers its own setting;
   press D again to hide the panel. Details: `display/README.md` → "Debug panel".

Stop everything with **Ctrl+C**.

| Command | |
|---|---|
| `python start.py` | normal start (asks which microphone setup) |
| `python start.py --mics dji` | start without asking: `legacy`, `dji` or `warmbox` |
| `python start.py --setup` | choose the devices of a setup and calibrate again (other room, other seating, re-plugged) |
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

## Microphone setups

| Setup | Devices | Who is who |
|---|---|---|
| `legacy` | laptop's built-in mic + Sony Bluetooth headphones | the device chosen for A / for B |
| `dji` | **DJI Mic Mini 2**: one USB-C receiver, two clip-on transmitters | transmitter 1 = left channel = **A**, transmitter 2 = right channel = **B** |
| `warmbox` | **Warm Box** wireless lavalier mics: one receiver for both, or one receiver per mic | one receiver: left = A, right = B; two receivers: the one chosen for A / for B |

**Why the clip-on mics are better:** each mic sits ~20 cm from its own person's mouth and much further from the
other person, so the "which mic was louder" decision becomes much clearer than with a laptop mic. They also avoid
the low-quality Bluetooth headset mode. Calibrate anyway — it also catches swapped transmitters.

**One receiver for two people** works only if it sends the two transmitters on **separate channels** (stereo):

- **DJI Mic Mini 2:** set the recording mode to **S (Stereo)**. In **M** (mono) both people are mixed into one
  signal; in **Ms** (mono + safety track) both channels contain both people. Neither can be separated.
  The setup checks that the receiver delivers 2 channels; the calibration checks that the channels really differ.
  Mark the transmitters "A" and "B" with tape. Noise cancellation on or off — but the same in every session.
- **Warm Box:** the setup asks whether one or two receivers are plugged in. Whether a single receiver sends the
  two mics in stereo or mixes them depends on the model — the calibration shows it ("both channels are identical").
  If it mixes them, use one receiver per mic (two USB devices, like the legacy setup) or the DJI.
  **Switch the reverb effect off** — it smears speech and makes recognition worse.

The receiver is opened once and split into its left and right channel inside the listener (`--mic A=5:L --mic B=5:R`),
so both people share one clock. If the receiver drops out, both channels reconnect by themselves.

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
  "setup": "dji",
  "setups": {
    "legacy": {"mics": {"A": {"name": "MacBook Pro Microphone", "hostapi": "Core Audio"},
                        "B": {"name": "WH-1000XM4", "hostapi": "Core Audio"}},
               "calibration": {"offsets": {"A": 0.0, "B": 22.6}, "crosstalk_margin": 6.0, "quality": "good"}},
    "dji":    {"mics": {"A": {"name": "DJI MIC MINI", "hostapi": "MME", "nth": 0, "channel": 0},
                        "B": {"name": "DJI MIC MINI", "hostapi": "MME", "nth": 0, "channel": 1}},
               "calibration": {"offsets": {"A": 0.0, "B": 1.5}, "crosstalk_margin": 6.0, "quality": "good"}}
  },
  "screens": 2,
  "listener_args": ["--record"],
  "bridge_args": ["--mode", "final", "--size-scale", "1.3"],
  "display_port": 8765,
  "listener_port": 8766
}
```
`listener_args` / `bridge_args` take any option from the modules' READMEs.
`setup` = the setup used last time; `channel` 0/1 = left/right channel of a stereo receiver (missing = whole device);
`nth` tells two identical devices apart. A `config.json` from before December 2026 (with `mics` at the top) is
taken over automatically as the `legacy` setup, calibration included.
