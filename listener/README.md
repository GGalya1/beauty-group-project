# Module 2 — Listener

> **The code of this module was written 100% with AI** (Claude Opus 5.5, Anthropic).
> Please review it yourself before using it in the study (see "Testing status" at the end).
>
> **Updated in December 2026** after the first test sessions — see "What changed in the December 2026 version" at the end.
> Check every pilot session with `python report.py` (see "Checking a session").

The listener records audio from the microphones, recognises English speech **offline** and emits a stream of JSON events:
*who* said *what*, *when* (timing of every word) and *how confident* the recognition is.
It does nothing else: it knows nothing about the website, bubbles or word styles.

```
 mic A ──┐                                  ┌──> ws://localhost:8766    events for other programs (module 3)
         ├──> Vosk ──> filters ──> events ──┼──> http://localhost:8766  live transcript for the experimenter
 mic B ──┘   (one per      (crosstalk,      ├──> stdout with --json     for piping
              speaker)      noise)          └──> transcripts/*.jsonl    session transcript
```

---

## What it can do

- **Recognise several people at the same time.** Every microphone has its own thread and its own recogniser,
  so interruptions and simultaneous speech are handled. Every utterance is labelled with its microphone's name (`A`, `B`, …).
- **Work fully offline and for free.** Internet is only needed once, to install the libraries and download the model.
  Audio is never sent anywhere.
- **Emit words while someone is still speaking** (`partial` events) and, after a pause, the finished utterance (`final`)
  with timing and confidence for every word.
- **Filter crosstalk.** When mic B picks up person A in the same room, the listener compares the microphone levels
  and drops that copy.
- **Filter junk:** utterances with low confidence and single "the", "um", "uh" that come from noise.
- **Split overly long utterances**, e.g. when someone talks without pausing or the room is noisy.
- **Reconnect by itself** if a microphone is unplugged or stops delivering audio.
- **Adapt to the microphone:** if it does not support 16 kHz, its native sample rate is used.
- **Check microphone levels** before the experiment (`--meter`), without recognition.
- **Calibrate two different microphones** (`--calibrate`), e.g. a laptop mic and Bluetooth headphones,
  so the crosstalk filter works even when their volumes are very different.
- **Show a live transcript** in the browser for the experimenter.
- **Record audio** to WAV (`--record`) and **transcribe recordings** later (`--file`), also faster than real time.
  The recording is taken directly from the sound card, so it has no gaps even when recognition falls behind and skips
  audio. `--record conditions` (what `start.py` uses): only between the bridge's start and stop commands, one file per
  study condition. A `.json` next to each WAV gives the wall-clock time of its first sample (per segment).
- **Save a transcript** of every session as a JSONL file.

## What it cannot do

- **English only.** This is a limit of the model; another language needs another Vosk model.
- **No voice identification.** Who is speaking is determined only by the microphone. If both people speak into
  one microphone, everything gets the same label.
- **No punctuation or capital letters.** Vosk outputs lowercase text without punctuation:
  `you are so stupid`, not `You are so stupid!`.
- **Numbers are written as words:** `twenty five`, not `25`.
- **Rare words are unknown.** Names, slang and words missing from the model's vocabulary are replaced with similar-sounding words.
- **No emotion, intonation or loudness as meaning.** It only turns speech into text.
  Choosing words and styles is the job of module 3.
- **Recognition is not perfect.** In a live conversation some words will be wrong, especially with noise,
  fast or unclear speech, strong accents or a distant microphone.
- **The crosstalk filter depends on microphone placement.** If both microphones are equally far from both people,
  it cannot tell who was speaking.
- **Laughter, coughs and other sounds** sometimes come out as short words. Most are caught by the filters, but not all.
- **No access control:** anyone who can connect to the port can read the transcript. By default only this computer can connect.

---

## Why Vosk

| | **Vosk (chosen)** | PocketSphinx | Whisper | Browser Web Speech API |
|---|---|---|---|---|
| Works offline | yes | yes | yes | no, audio goes to Google |
| Free, no tokens | yes | yes | yes | yes |
| Text appears while speaking | yes | yes | no, only after the utterance | yes |
| Same audio → same text | yes | yes | not always | no |
| Invents text during silence | no | no | **yes, a known problem** | no |
| Accuracy in live conversation | good | poor | very good | good |
| Timing and confidence per word | yes | yes | partly | no |
| Needs a GPU | no | no | preferably | no |

Vosk is built on **Kaldi**, a classic speech recogniser. It contains a small neural network that turns audio into speech sounds;
a pronunciation dictionary and a language model then assemble the most likely words from them.
It is not a generative model like ChatGPT: it does not "make things up", it picks words from its vocabulary.
Open-source licence (Apache 2.0).

---

## What it consists of

| File | What it is |
|---|---|
| `listener.py` | The listener itself, a single file |
| `example_consumer.py` | Example program that reads the listener's events (starting point for module 3) |
| `report.py` | Checks a session afterwards: skipped audio, delays, why utterances were ignored, same mic twice |
| `requirements.txt` | Dependencies |
| `transcripts/` | Created at runtime: session transcripts |
| `recordings/` | Created with `--record`: audio recordings |

Inside `listener.py`:

| Part | What it does |
|---|---|
| `MicSource` | Reads microphone audio in 100 ms blocks; picks the sample rate; notices when audio stops |
| `FileSource`, `FileClock` | Same for WAV files; keeps several files in step so the crosstalk filter works |
| `Channel` | One microphone = one thread: audio → Vosk → `partial` / `final` / `rejected` events; reconnecting |
| `Levels` | Keeps the loudness of every microphone for the last 3 minutes; used to detect crosstalk and the same mic used twice |
| `Vad` | Decides for every 100 ms whether the person is speaking (louder than the room noise); ends utterances after a pause |
| `Hub` | Distributes events: WebSocket, monitoring page, stdout, transcript file |
| `MONITOR_HTML` | The live transcript page (http://localhost:8766). Its buttons **Clear screens** and **Show survey QR** do not go through the listener: the page connects to the bridge (`?bridge=ws://localhost:8765`, default port 8765) at `/control` |

The WebSocket server and the web page use only the Python standard library; no separate server is needed.

---

## Installation

Requires Python 3.10 or newer (64-bit).

```bash
pip install -r requirements.txt
```

On Linux you also need `sudo apt install libportaudio2`. Nothing else is needed on Windows and macOS.

On first start the model `vosk-model-en-us-0.22-lgraph` (~128 MB) is downloaded to `~/.cache/vosk`
and reused from there afterwards. If the computer has no internet, download the model on another one
(https://alphacephei.com/vosk/models), unzip it, copy the folder over and pass it with `--model`.

---

## How to use it — step by step

### 1. Find the microphones

```bash
python listener.py --list-devices
```
```
Input devices (use the number with --mic A=<number>):

 *  1  Microphone (Jabra Evolve 20)   [Windows WASAPI, 16000 Hz, 1 ch]
    3  Microphone (USB Audio Device)  [Windows WASAPI, 48000 Hz, 1 ch]
    5  Mikrofon (DJI MIC MINI)        [Windows WASAPI, 48000 Hz, 2 ch]
```
The computer must see both microphones as two separate devices — **or** one stereo wireless receiver that carries
both people on separate channels (see "One receiver for two people" below).
Two identical USB headsets are fine; they are told apart by number.
Avoid two Bluetooth headsets on one computer: in microphone mode their quality is poor,
and two at once often do not work.

### 2. Check the levels

```bash
python listener.py --mic A=1 --mic B=3 --meter
```
```
A*[######################........]  -14.2 dB   B [######........................]  -46.0 dB
```
Let only person A speak. Their bar must be **clearly higher** (by 10 dB or more), and the `*` must be next to A.
Then do the same for B. Exit with Ctrl+C.

### 3. Calibrate (two different microphones)

If the two microphones are different devices (e.g. a laptop's built-in mic and Bluetooth headphones), their volumes
are not comparable, and the crosstalk filter would decide wrongly. Calibration measures each person on both mics:

```bash
python listener.py --mic A=1 --mic B=3 --calibrate
```
```
>>> Person A (MacBook Pro Microphone): press Enter, then talk normally for 6 s.
    measured: mic A -13.5 dB, mic B -49.1 dB
>>> Person B (WH-1000XM4): press Enter, then talk normally for 6 s.
    measured: mic A -19.5 dB, mic B -29.0 dB

Result: after correcting mic B by +22.6 dB, each person is 13.1 dB louder on their own mic
than on the other one  ->  GOOD

Use:  --offset B=+22.6 --crosstalk-margin 6.0
```
In this example the laptop mic hears person B *louder* than B's own headphones do — without the correction, all of B's
speech would be thrown away as crosstalk. Pass the printed options when starting.
`start.py` (in the main folder) does all of this automatically and remembers the result.

Quality: GOOD (≥ 10 dB) is fine, OK (≥ 5 dB) works, POOR means the mics hear both people almost equally —
move each mic closer to its person or seat the people further apart.

### 4. Start

```bash
python listener.py --mic A=1 --mic B=3
python listener.py --mic A=1 --mic B=3 --offset B=+22.6 --crosstalk-margin 6.0    # after calibration
python listener.py --mic A=default --mic B="WH-1000"                              # default mic / part of a name
```
```
 Live view:      http://localhost:8766
 Event stream:   ws://localhost:8766
 Transcript:     .../transcripts/20261025-181445.jsonl

18:15:46  A   you are so stupid   (conf 0.95)
18:15:46  B   [ignored: crosstalk] you are so stupid
18:15:49  B   thank you that is great   (conf 0.95)
```
Names can be anything: `--mic LEFT=1 --mic RIGHT=3`. A microphone can also be given by part of its name: `--mic A="Jabra"`.

### One receiver for two people (DJI Mic Mini 2, Warm Box)

A wireless system with two transmitters and **one** USB receiver appears as **one** device with 2 channels (`2 ch` in
`--list-devices`). Give each person one channel: `:L` / `:R` (or `:1` / `:2`):

```bash
python listener.py --mic A=5:L --mic B=5:R --meter        # check: A talks -> '*' at A, B talks -> '*' at B
python listener.py --mic A=5:L --mic B=5:R --calibrate
python listener.py --mic A=5:L --mic B=5:R
```
- The device is opened **once** and split into its channels (`SharedInput`), so both people share one clock;
  if the receiver drops out, both channels reconnect by themselves.
- **The receiver must be in stereo mode.** DJI Mic Mini 2: mode **S** — transmitter 1 = left, transmitter 2 = right.
  In mode M (mono) both channels are identical; in Ms (mono + safety track) both carry both people at different
  volumes. The calibration recognises both cases and says so; at runtime the listener warns that A and B
  "sound exactly the same".
- A receiver with only 1 channel cannot be split: the listener stops that channel with an error that says so.
- Transmitters swapped (transmitter 2 on person A)? The calibration notices ("SWAPPED") and `start.py` offers to swap.

### 5. Watch the live transcript

Open **http://localhost:8766**. There is one column per microphone with a level meter.
While someone is speaking, the words appear in grey italics. Words recognised with low confidence are highlighted in yellow,
dropped utterances are struck through with the reason. A disconnected microphone shows up in the column header.

### 6. Stop

Ctrl+C. The last utterance is still finished and saved.

---

## Event format

Every event is one JSON object. All of them have `type` and `seq` (sequence number).
All times are Unix seconds (`time.time()`) on the same clock for every microphone,
so utterances of different people can be sorted by time.

The `utterance` field ties together the events of one utterance: `A-7` is the seventh utterance on microphone A.

### `partial` — the person is still speaking

```json
{"type": "partial", "speaker": "A", "utterance": "A-7", "text": "you are so",
 "words": ["you", "are", "so"], "stable": 2, "time": 1792948591.2}
```
The text may change with every new `partial`. `stable` is how many leading words are unlikely to change any more
(the recogniser often still corrects the last word).

### `final` — the utterance is finished

```json
{"type": "final", "speaker": "A", "utterance": "A-7", "text": "you are so stupid",
 "start": 1792948591.15, "end": 1792948593.15, "duration": 2.0, "confidence": 0.95,
 "words": [{"word": "you", "start": 1792948591.15, "end": 1792948591.65, "conf": 0.95}, "..."],
 "level_db": -17.4, "other_levels_db": {"B": -37.4}, "forced": false, "ended_by": "silence",
 "time": 1792948593.7}
```

| Field | Meaning |
|---|---|
| `text` | The utterance (without words that were the other person, see `dropped_words`) |
| `start`, `end`, `duration` | When it started and ended, length in seconds |
| `confidence` | Average confidence, 0–1 |
| `words` | Every word with its own timing and confidence |
| `level_db`, `other_levels_db` | Loudness of this and the other microphones during the utterance |
| `forced` | `true` if the utterance was cut by `--max-utterance` |
| `ended_by` | What ended it: `silence` (pause of `--end-silence`), `recognizer` (Vosk itself), `max_length`, `audio_lost` (audio had to be skipped), `stop` |
| `dropped_words`, `full_text` | Only when some words were the other person's voice heard through this mic: those words, and the text before removing them |
| `crosstalk` | Only with `--keep-crosstalk`: some words look like the other person; each such word has `"crosstalk": true` |

### `rejected` — the utterance was dropped

Same fields as `final`, plus `reason`:

| `reason` | Why |
|---|---|
| `crosstalk` | Every word was louder on another microphone, so it was the other person speaking |
| `low_confidence` | A short utterance (1–2 words) with average confidence below `--min-confidence` |
| `noise` | A single "the", "um", "uh" and similar |
| `empty` | There were `partial` events, but nothing was recognised in the end |

If `partial` events of this utterance were already received, the consumer should undo whatever it showed from them.

### Housekeeping events (can be ignored)

| `type` | When |
|---|---|
| `hello` | First message to every new WebSocket client: session, model, list of microphones |
| `session` | Start settings; first line of the transcript |
| `status` | Microphone state: `listening`, `error`, `reconnecting`, `stopped` |
| `level` | Microphone levels 5 times per second, WebSocket only |
| `stats` | Every 10 s per microphone: `lag_s` (how far recognition is behind real time), `lost_audio_s` (audio skipped because the computer was too slow, total), `noise_floor_db` |
| `warning` | Something is wrong with the setup, e.g. `"code": "same_microphone"` |

### Reading the events from your own program

See `example_consumer.py`:
```bash
python example_consumer.py ws://localhost:8766                                # over the network, needs pip install websockets
python listener.py --mic A=1 --mic B=3 --json | python example_consumer.py -   # through a pipe
```

In `transcripts/*.jsonl` every line is one event. To open it in pandas:
```python
import pandas as pd
df = pd.read_json("transcripts/20261025-181445.jsonl", lines=True)
finals = df[df.type == "final"][["speaker", "start", "text", "confidence"]]
```
By default the file contains finished utterances, dropped utterances and status events; `partial` only with `--log-partials`.

---

## Filters in detail

| Problem | What the listener does | Setting |
|---|---|---|
| Mic B hears person A speaking | Compares the loudness of all microphones **for every single word**. A word that was louder on another microphone (by more than the margin) is the other person's and is left out; the rest of the utterance is kept. So when B answers right after A, A's words stay A's and B's words stay B's | `--crosstalk-margin 3` (dB); `--keep-crosstalk` — only mark, don't drop |
| Words "recognised" from noise | Drops short utterances (1–2 words) with average confidence below the threshold, and single "the/um/uh". Longer utterances always pass; every word has its own `conf` for module 3 | `--min-confidence 0.45` |
| End of utterance | The listener measures the room noise of every mic and ends the utterance after `--end-silence` of the person's own silence (the other person talking does not count as "still speaking"). Vosk's own detection is slower (~1.5 s) | `--end-silence 0.6`, `--vad-margin 8` |
| Never-ending utterance | Cut into pieces at the next short pause | `--max-utterance 15` (seconds) |
| Computer too slow | Live previews (`partial`) are only computed while someone speaks, at most every 0.3 s, and skipped while recognition is behind. If it is still more than 5 s behind, the oldest audio is skipped in one piece; timing stays correct, a warning is printed and the loss is in `stats` | `--partial-every 0.3` |
| Same microphone for both people | Warning in the console, on the monitor page and in the transcript after ~15 s | — |
| Microphone unplugged | Reports `error`, reconnects every 1–10 s | — |

In `partial` events the other person's words are left out the same way, so they do not flash up while speaking.

---

## Recording and re-transcribing

```bash
python listener.py --mic A=1 --mic B=3 --record          # + recordings/<session>/A.wav and B.wav
python listener.py --file A=recordings/<session>/A.wav --file B=recordings/<session>/B.wav --fast
```
Recordings help to check recognition accuracy or to re-transcribe a session with a better model.
With `--fast` files are processed many times faster than real time, and the crosstalk filter works the same way.
Recording participants' voices must be covered by the consent form.

---

## Models

| Model | Size | When to use |
|---|---|---|
| `vosk-model-small-en-us-0.15` | 40 MB | very weak computer or a quick test |
| `vosk-model-en-us-0.22-lgraph` | 128 MB | **default**: good accuracy, easily handles two microphones |
| `vosk-model-en-us-0.22` | 1.8 GB | more accurate, needs several GB of RAM; handy for re-transcribing recordings |

```bash
python listener.py --mic A=1 --model-name vosk-model-small-en-us-0.15    # downloaded automatically
python listener.py --mic A=1 --model path/to/unzipped/model              # downloaded by hand
```
All models: https://alphacephei.com/vosk/models

---

## All options

| Option | Default | Purpose |
|---|---|---|
| `--mic NAME=DEVICE` | — | Microphone (number, part of its name, or `default`); repeat for every person. `DEVICE:L` / `DEVICE:R` = one channel of a stereo receiver |
| `--file NAME=FILE.wav` | — | Transcribe a 16-bit WAV file instead of a microphone |
| `--fast` | off | With `--file`: don't wait for real time |
| `--list-devices` | — | List microphones and exit |
| `--meter` | off | Levels only, no recognition |
| `--calibrate` | off | Two mics: each person talks 6 s; prints `--offset` and `--crosstalk-margin` to use |
| `--offset NAME=dB` | — | Level correction for one mic, from `--calibrate` |
| `--model` / `--model-name` | lgraph | Vosk model |
| `--min-confidence` | 0.45 | Confidence threshold for short (1–2 word) utterances |
| `--crosstalk-margin` | 3.0 | Margin in dB for the crosstalk filter |
| `--keep-crosstalk` | off | Don't drop crosstalk, only mark it |
| `--max-utterance` | 15 | Maximum utterance length, s (cut at the next pause) |
| `--end-silence` | 0.6 | Pause that ends an utterance, s |
| `--vad-margin` | 8 | dB above the room noise that counts as speech; `0` = leave the end of utterances to Vosk |
| `--partial-every` | 0.3 | Seconds between live previews; larger = less CPU |
| `--host` | 127.0.0.1 | `0.0.0.0` — allow connections from other computers |
| `--port` | 8766 | Port for WebSocket and the monitoring page |
| `--json` | off | Events to stdout (human-readable text goes to stderr) |
| `--show-partials` | off | Also print unfinished utterances to the console |
| `--log-partials` | off | Also save `partial` events in the transcript |
| `--record [always\|conditions]` | off | Record audio to WAV. `always` (= plain `--record`): from start to stop, `A.wav`. `conditions`: only while the bridge says so (`{"cmd":"record","action":"start","name":"P07-1-C2"}` / `pause` / `resume` / `stop` sent to the listener's WebSocket); one file per condition, `P07-1-C2-A.wav`. `{"cmd":"new_session"}` (button New session): a new transcript file and a new audio folder for the next pair The listener answers every client with `{"type":"record","state":"recording"\|"paused"\|"idle"\|"off","name":...}` |
| `--no-save` | off | Don't write a transcript |

---

## Tips for the experiment

- **Headsets or lavalier mics are the best option.** A microphone at the mouth gives better accuracy and a large
  level difference for the crosstalk filter (15–25 dB). Desk microphones work if each one sits right in front of its person.
  Both microphones in the middle of the table is a bad setup.
- Run `--meter` for about 10 seconds before every session, so you don't lose a session to a muted microphone.
- Keep http://localhost:8766 open on the experimenter's laptop: you see at once that everything works.
- Close Zoom, Teams and other programs that may take over the microphone.
- Do a pilot session and look at the transcript: which words are recognised badly, is anything dropped that shouldn't be.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `[A] error: ... Invalid device` | Wrong number, check `--list-devices`. On Windows try the same microphone under "Windows WASAPI" |
| `no audio from the microphone for 3 s` | The microphone is unplugged or used by another program |
| Almost everything is marked `crosstalk` | Microphone volumes differ a lot. Run `--calibrate` (or `python start.py --calibrate`) |
| The other person's speech gets through as own speech | Raise `--crosstalk-margin`, move the microphones closer to the mouths |
| Normal utterances are dropped as `low_confidence` | Lower `--min-confidence`, e.g. to 0.3 |
| `WARNING: ... audio could not be recognised in time` / words missing or very late | The computer is too slow. Plug in the charger and set Windows to "best performance", close other programs, try `--partial-every 0.6`, or the small model. Check with `python report.py` |
| `WARNING: A and B sound exactly the same` | Both channels record one microphone. "Microsoft Sound Mapper" / "Primary Sound Capture Driver" are only other names for the default mic. Run `python start.py --setup` |
| Words of one person come only when they stop for a long time | Room noise is high: lower `--vad-margin` (e.g. 6) or use headsets |
| Poor recognition | Bigger model, microphone closer, less background noise |
| `pip install vosk` finds no package | You need 64-bit Python 3.10+ |

---

## Checking a session

After every pilot session (and ideally after every real one):
```bash
python report.py                                   # the newest session
python report.py transcripts/20261118-144841.jsonl
python report.py --all
```
It shows per person how many utterances and words reached module 3, why others were ignored, how much audio had to be
skipped, how far behind real time recognition was, how long after the last word an utterance was finished,
and warns if both channels recorded the same microphone or no calibration was used. Works with old transcripts too.

---

## Testing status

The module's logic was tested in a **simulation**: a fake recogniser and fake microphones with the same data format
as the real Vosk and sounddevice, plus synthetic audio of two "speakers". Tested:
- crosstalk, noise and low-confidence filters;
- splitting long utterances;
- reconnecting after a microphone is unplugged;
- calibration with a simulated laptop mic + headset of very different volumes;
- a microphone without 16 kHz support;
- WebSocket, `--json` pipe, monitoring page;
- audio recording and transcribing files, including `--fast`.

December 2026 version, again in simulation (fake Vosk whose cost grows with the utterance like the real one, fake
microphones in real time, a synthetic conversation in which B answers 0.3 s after A, a 21 s monologue, a word said
while the other person talks, room noise):
- all 56 words assigned to the right person (previous version: 14 words given to the wrong person,
  A's "i love this" dropped as crosstalk);
- end of utterance → `final` after 0.7 s instead of 1.5 s;
- slow computer: 0 s behind real time (previous version: falling behind more and more);
- overloaded computer: audio skipped in one piece, word times still correct (±0.1 s), warnings printed;
- same microphone twice detected, no false warnings with two different microphones;
- calibration, `start.py` device selection, `report.py`, and the bridge in live and final mode end to end.

**Still not tested with the real Vosk model and real microphones.** Do a pilot session with `--record`, run
`python report.py`, and if needed re-run the recording with `--file ... --fast` to try other settings.

---

## What changed in the December 2026 version

Found in the test sessions of 30.10. and 18.11.2026 (`python report.py --all`):

| Problem in the sessions | Cause | Fix |
|---|---|---|
| 18.11.: A and B produced the same text with the same loudness | A was "Microsoft Sound Mapper - Input", which is only another name for the default mic = B's Realtek mic | `start.py` no longer offers these names and refuses a config that uses them or one mic twice; the listener warns at runtime |
| 18.11.: ~90 s of 4 min audio per mic never recognised, words missing and up to 30 s late | Recognition was slower than real time; the audio queue (30 s) filled up and new audio was thrown away. The timestamps then drifted, so crosstalk compared the wrong moments | Live previews computed far less often and only during speech; utterances stay short; lost audio no longer shifts the clock; one clean cut instead of many holes; warnings + `stats` |
| 30.10.: every 6th utterance ended only at the 15 s limit; median 1.5 s from the last word to `final` | `--end-silence` had no effect (1.5 s instead of 0.6 s): the newest `vosk` on pip (0.3.45, Dec 2022) predates the function that changes Vosk's pause rules | Own pause detection based on the room noise of each mic |
| A's words dropped / B's words given to A when B answered quickly | Crosstalk was decided for the whole utterance | Decided per word |
| Longer utterances dropped as `low_confidence` (e.g. "this is one of his weird") | One average for the whole utterance | Only short utterances are rejected; each word keeps its own confidence for module 3 |
| Sound cards' clocks drift apart during a session | `t0` was measured once | Re-estimated continuously |

### December 2026, part 2: wireless clip-on microphones

| New | How |
|---|---|
| DJI Mic Mini 2 / Warm Box: two people on one USB receiver | `--mic A=5:L --mic B=5:R`; the receiver is opened once and split into channels (`SharedInput`, `SplitMicSource`) |
| Receiver in mono mode (both people mixed) | Calibration: "both channels of the receiver are identical / carry both people"; runtime: "same microphone" warning names the receiver |
| Transmitters / microphones swapped | Calibration result has `"swapped": true`; `start.py` offers to swap A and B and calibrates again |
| `--list-devices` | shows the number of channels (`2 ch`) |

Tested in the simulation (`tests/`, fake stereo receiver `FAKE_SD_STEREO`): 56/56 words to the right person, as with
two separate microphones; mono receiver warning; swapped calibration; receiver dropout with reconnection
(`FAKE_SD_STALL`). **Not yet tested with the real DJI / Warm Box hardware.**
