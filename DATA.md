# Where the study data is

How to read the logs field by field: **[LOGS.md](LOGS.md)**.

Every run of `python start.py` writes three things. Each is named after the time it started (`YYYYMMDD-HHMMSS`):

| What | Where | Contents |
|---|---|---|
| **Audio**: one WAV per condition and person | `listener/recordings/20261206-160934/P07-1-C2-A.wav`, `P07-1-C2-B.wav`, … | only the time a condition ran |
| **Transcript** | `listener/transcripts/20261206-160934.jsonl` | everything that was recognised: who, what, when |
| **Session log** | `bridge/logs/session-20261206-160934.jsonl` | conditions, timer, survey/card, which words were shown |

**One pair = 3 conditions × 2 people = 6 WAV files.** The name says everything:

```
P07-1-C2-A.wav
 │   │ │  └── person A or B
 │   │ └───── condition (C0 no words, C1 authentic, C2 random)
 │   └─────── position in this session (1st, 2nd, 3rd)
 └─────────── pair ID (typed into the session bar before the first Play)
```

A recording starts with **Play** and ends when the timer runs out. Talk before the first Play, during the survey and
card breaks, and while the timer is paused is **not recorded**.

**Person A / B:** A is DJI transmitter 1 (left channel) and the screen behind A. The program doesn't know names.
Write down on the protocol sheet which participant sat in seat A and which in seat B.

## Finding the files of one pair

- **Audio:** search `listener/recordings/` for the pair ID (`P07-*`).
- **Transcript and session log:** search `bridge/logs/` for `"session_id": "P07"`. The `listener` record in that
  file names the matching transcript and audio folder exactly:

  ```json
  {"event": "listener", "session": "20261206-160934", "transcript": "listener/transcripts/20261206-160934.jsonl",
   "recordings": "listener/recordings/20261206-160934"}
  ```

**Press New session for every pair** (session bar, after the last condition). That closes the files of this
pair; the next pair gets a new session log, a new transcript and a new audio folder, without restarting the
program. The old session log ends with `session_closed`, which names the next log file. Restarting `start.py` works
too.

If a condition is started twice (e.g. after **Reset session**), the second recording is `P07-1-C2-A-take2.wav`.
The first is never overwritten. The session log says which take is valid: `condition_end` has
`"reason": "time_up"` for a complete condition and `"reset"` for an aborted one.

**Bubble lifetime:** bubbles disappear after 30 s by default. The experimenter can change it in the session bar
between the conditions, not while one runs. The value is the same on both screens and is logged with every
`condition_start` (`lifetime_s`).

## What is in the files

**Audio** (`*.wav`): mono WAV, 16 bit, 16 kHz, about 2 MB per minute and person.
- The recording has no gaps, even when the speech recognition is too slow and skips audio.
- The `.json` with the same name gives `session_id`, `condition`, `index`, the device, `duration_s`, and the
  **`segments`**. A segment is a stretch of continuous audio with the time of its first sample
  (`started_unix`, `started`).
- Normally there is one segment. A **pause** of the timer (or a receiver dropout) cuts the paused time out of the
  file and starts a new segment, so the WAV is shorter than the wall-clock time by the length of the pause.
- `listener/recordings/` is in `.gitignore` and is never committed.

**Transcript** (one JSON object per line, times in Unix seconds):
- `final`: one utterance. Has `speaker`, `text`, `start`, `end`, `words` (each word with `start`, `end` and the
  recogniser's confidence `conf`), and `level_db`, the loudness.
- `rejected`: recognised but not used, with a `reason`, e.g. `crosstalk` when it was really the other person heard
  through this mic, or `noise`.
- `record`: recording started / paused / stopped. `recording`: a WAV file was opened.
- `status`, `stats`, `warning`: technical records (mic dropouts, lost audio).
- The transcript covers the whole run, not only the conditions. For the analysis, use the utterances whose `start`
  lies inside a condition (see below).

Check a session for technical problems with `python listener/report.py listener/transcripts/<session>.jsonl`.

**Session log** (one JSON object per line, `time` = local time of the laptop):
- `session_id`, `session_order`: the pair ID and the order of the conditions.
- `condition_start`: when a condition started; `recording` gives the name of its WAV files.
- `condition_end`: when it ended, with a `reason`: `time_up`, `reset` or `bridge_stopped`.
- `condition_pause` / `condition_resume`: the timer was paused and continued.
- `command`: the survey QR code and the card text were shown or hidden.
- `utterance`, `word`: what was said and which words were shown or held back (`shown`, `reason`).
  In C2, `word` / `style` is what the person said, and `shown_word` / `shown_style` is the random word that
  was on the screen instead (`other_style: true` = it was taken from another style on purpose).
- After the first Play, every record has `condition`: `"C0"`, `"C1"`, `"C2"`, or `null` between the conditions.

## Matching times

All files use the clock of the same laptop:
- the session log's `time` is local time, and Python converts it with `datetime.fromisoformat(t).timestamp()`;
- a moment with Unix time `t` inside segment `s` of a WAV is at second `s["wav_from_s"] + (t - s["started_unix"])`
  of the file.

Example: the utterances of each condition, from the transcript:

```python
import datetime as dt, json

log = [json.loads(l) for l in open("bridge/logs/session-20261206-160934.jsonl", encoding="utf-8")]
transcript = next(r["transcript"] for r in log if r["event"] == "listener")
said = [json.loads(l) for l in open(transcript, encoding="utf-8")]
unix = lambda r: dt.datetime.fromisoformat(r["time"]).timestamp()

for r in log:
    if r["event"] == "condition_start":
        begin, name = unix(r), r["recording"]
    elif r["event"] == "condition_end" and r["reason"] == "time_up":
        utts = [u for u in said if u["type"] == "final" and begin <= u["start"] < unix(r)]
        print(f'{name}: {len(utts)} utterances, A: {sum(u["speaker"] == "A" for u in utts)}')
```

(If the timer was paused, also leave out the utterances between `condition_pause` and `condition_resume`.)

## After every session

1. Press **New session** for the next pair. At the end of the day, stop with **Ctrl+C** in the `start.py` window,
   not by closing the window. (If the window is closed anyway, the WAV files are still fine; only the `.json` may be
   up to 10 s short.) Copy the files of a pair only after its New session, or after stopping, so that they are
   complete.
2. Check that there are 6 WAV files, and listen to a few seconds of an A and a B file: is each person on their own
   track?
3. Copy the audio folder, the transcript and the session log to the university storage, in one folder per pair ID.
   Then delete them from the laptop.
4. Transcripts and session logs contain what the participants said too. Treat them like the audio: pair IDs only,
   never names, and better not in git.

While a condition runs, the session bar shows **● REC P07-1-C2**. If it blinks red **⚠ AUDIO NOT RECORDING**,
the listener is not running or recording is switched off. `"record"` in `config.json` sets the mode:
`"conditions"` (default), `"always"` (everything from start to stop, `A.wav` / `B.wav`, e.g. for a pilot), or
`false`. `start.py` warns if less than 2 GB of disk space is free.
