# How to read the logs

There are two logs per run of `start.py`. [DATA.md](DATA.md) explains where they are and how to find the files of
one pair. This file explains what is inside them.

| | **Session log** (bridge) | **Transcript** (listener) |
|---|---|---|
| File | `bridge/logs/session-<time>.jsonl` | `listener/transcripts/<time>.jsonl` |
| Contains | the course of the session, and every word the system considered for the screens | everything that was recognised, with the time of every word |
| Use it for | when each condition ran; what was on the screens | the analysis of what people said: word counts, speech rate, pauses, speaking time (DV1, DV2, DV4) |
| Times | `time`: local time of the laptop, `"2026-12-06T16:30:44.483"` | Unix seconds, `1796570367.844` |

**Important for the analysis:** the session log is not a full transcript. It only contains the words the lexicons
(or Claude) found emotional. To count *all* words, or the share of negative words (DV1), use the transcript.

## General rules

- **One JSON object per line** (JSON Lines). Read line by line: `json.loads(line)` in Python,
  `jsonlite::stream_in(file(...))` in R.
- **Lines are in the order they happened.** Exception: with `--analyzer claude`, the words of a sentence are logged
  after Claude answered, up to 5 s after the sentence.
- **Read the fields you need and ignore the rest.** Later versions of the program may add fields.
- **Converting times:** for the session log, `datetime.fromisoformat(r["time"]).timestamp()` gives Unix seconds
  (same laptop, same clock as the transcript).
- **`speaker`** is always `"A"` or `"B"`, the seat (A = DJI transmitter 1, screen behind A). Who sat where is on the
  protocol sheet.
- **`utterance`** is the ID of a sentence, e.g. `"A-12"` (person A's 12th utterance since the program started; the
  numbers go on after New session, so the first sentence of a new pair can be `"A-57"`). The same ID is
  used in both logs, so you can join them on it.

---

## Session log (`bridge/logs/session-*.jsonl`)

Every line has `time` and `event`. **After the first Play**, every line also has `condition`: `"C0"`, `"C1"`,
`"C2"`, or `null` (between the conditions, i.e. survey / card time, or after the last condition). Lines written
before the first Play have no `condition` field. That is the time before the session, e.g. while testing the mics.

### Events

**Course of the session**

| `event` | When | Important fields |
|---|---|---|
| `start` | the bridge started, or **New session** | `settings` (all thresholds), `analyzer` (`lexicon` / `claude`), `lifetime_s`, `c2_seed`, `random_words`, `screens` (settings of the screens known so far) |
| `listener` | the bridge connected to the listener (also after New session) | `session`, `transcript`, `recordings`: the matching files |
| `session_id` | the pair ID was typed in | `session_id` |
| `session_order` | the order of the conditions was changed | `order`, `how` (`manual` / `shuffle`) |
| `condition_start` | Play: a condition begins | `condition`, `index` (1–3), `of`, `order`, `session_id`, `duration_s`, `recording` (name of its WAV files), `lifetime_s` (how long bubbles stay), `screens` (settings of each screen at this moment); in C2 also `c2_seed`, `c2_other_style` |
| `condition_pause` / `condition_resume` | the timer was paused / continued | `index`, `remaining` (seconds left) |
| `condition_end` | a condition ended | `condition`, `index`, `reason`: `time_up` (complete), `reset` (aborted), `bridge_stopped` (program closed during it) |
| `session_end` | the last condition ended with `time_up` | `session_id`, `order` |
| `session_reset` | **Reset session** was pressed | `started`: how many conditions had been started |
| `session_closed` | **New session** was pressed: last line of this file | `session_id`, `next_log`: the file where the next pair continues |
| `lifetime` | the bubble lifetime was changed (only possible between conditions) | `seconds` (0 = stay until pushed out), `source` (`panel` / `console`) |
| `stop` | the bridge stopped | – |

**Valid data:** a condition is complete only if its `condition_start` is followed by `condition_end` with
`"reason": "time_up"`. After a reset, the same `index` can be started again. In that case use the last run.

**What was said and shown**

| `event` | Meaning | Important fields |
|---|---|---|
| `utterance` | a recognised sentence (only the accepted ones, see `final` in the transcript) | `speaker`, `utterance`, `text`, `confidence` |
| `word` | a word or phrase that **could** go on a screen, whether it was shown or not | see the next section |
| `note` | words were shown from a sentence that the listener later rejected | `utterance`, `reason` |
| `claude`, `claude_error`, `claude_usage` | only with `--analyzer claude`: Claude's answer per sentence, errors (then the lexicons were used), costs | `answer`, `latency`, `error` |

**Screens and technical events**

| `event` | Meaning | Important fields |
|---|---|---|
| `command` | survey QR code / card text shown or hidden, screens cleared, console commands | `cmd` (`survey`, `card`, `clear`, `pause`, `resume`, `lifetime`), `show` (`true` / `false`) |
| `screen` | a screen reported its settings: when it connects and whenever they change | `screen` (`A` / `B`), `settings`: see below |
| `record_error`, `listener_error` | the bridge could not tell the listener to start / stop the audio recording, or to start a new session | `action`, `error` |

**Screen settings** (`screens` in `condition_start`, `settings` in `screen`): `window_px` (window size),
`px_per_cm` (measured with the tape measure; `null` = not measured), `window_cm`, `size_factor` (size of all
bubbles), `cm_per_size_unit` (real size: a bubble of size 40 has a font of 40 × this many cm on every screen;
`null` until both screens are measured), `same_area` and `drawing_area_px` (where bubbles may be),
`no_word_zone` (fractions of the window), `lifetime_s`. If a screen changes its settings while a condition runs,
the bridge console warns, and the `screen` record shows what changed.

### The `word` record

One line per word or phrase the analysis found, **per sentence**. If a sentence contains the same word twice, it is
logged once.

```json
{"time": "2026-12-06T16:30:44.483", "condition": "C2", "event": "word", "speaker": "A", "utterance": "A-1",
 "phase": "final", "start": 3, "end": 4, "word": "stupid", "key": "stupid", "style": "AGGRESSIVE",
 "strength": 2.5, "valence": -2.5, "emotions": [], "source": "custom", "negated": false,
 "intensified": true, "addressed": true, "repeats": 0, "size": 70, "shown": true,
 "shown_word": "liar", "shown_style": "AGGRESSIVE", "other_style": false}
```

| Field | Meaning |
|---|---|
| `word` | what the person said, as the program understood it (can be a phrase: `"shut up"`, `"not bad"`) |
| `style` | its category: `AGGRESSIVE`, `NEGATIVE`, `SAD`, `NEUTRAL`, `FRIENDLY`, `POSITIVE` |
| `strength` | how strong, about 1 (mild) to 4 (very strong); decides the bubble size |
| `valence` | VADER score, −4 … +4 (after "not"); `null` if it came from Claude or is a custom NEUTRAL word |
| `emotions` | NRC emotions of the word, e.g. `["anger", "disgust"]` |
| `source` | where the decision came from: `lexicon` (VADER + NRC), `custom` (`custom_words.json`), `claude` |
| `negated` / `intensified` / `addressed` | "not …" before it / "so", "really" before it / "you" nearby (aimed at the other person, bubble bigger) |
| `repeats` | how often this word was already said in the last 2 minutes (bubble bigger) |
| `phase` | `partial`: chosen while the person was still speaking (live mode); `final`: after the sentence ended. **Not** the session phase |
| `start`, `end` | position of the word **in the sentence** (token numbers), **not times**. For times use the transcript |
| `key` | internal ID of the word for repeats, e.g. `"not good"` |
| `explanation` | only with Claude: why it chose the word |
| `shown` | `true` = it went on the screen behind `speaker` |
| `size` | bubble size in px (only if shown) |
| `reason` | only if `shown` is `false`: why not (next table) |
| `shown_word`, `shown_style`, `other_style` | **only in C2**: the random word that was on the screen instead of `word`, its style, and whether it was taken from another style on purpose |

**What was on the screen:** take records with `"shown": true`. The text on the screen is `shown_word` if the
field is there (C2), otherwise `word` (C1).

**Why a word was not shown** (`reason`, checked in this order):

| `reason` | Meaning |
|---|---|
| `unsure_recognition` | the recogniser was unsure about the word (confidence below `--min-word-conf`) |
| `max_words_per_utterance` | the sentence already had `--max-words` (3) bubbles |
| `paused` | words paused with `/pause` in the bridge console |
| `condition_paused` | the timer of the condition was paused |
| `between_conditions` | survey / card time between two conditions |
| `session_finished` | after the last condition |
| `condition_C0` | condition C0: nothing is shown (the word is still logged, so C0 can be compared with C1/C2) |
| `survey` / `card` | the QR code or the card text was on the screens |
| `cooldown` | the same word was shown less than 5 s ago |
| `c2_no_unsaid_word_left` | C2: no word of the pool left that nobody had said (should practically never happen) |
| `condition_C2` | only in logs from before 06.12.2026, when C2 was not implemented yet |

---

## Transcript (`listener/transcripts/*.jsonl`)

Every line has `type` and `seq` (a running number). Most have `time`: Unix seconds when the event was produced.

### Events

| `type` | Meaning |
|---|---|
| `session` | first line: `session` ID, `model` (speech recogniser), `settings` (thresholds, calibration `offsets`) |
| `final` | **an accepted utterance**: this is what to analyse |
| `rejected` | an utterance that was recognised but not used (see `reason`). Not shown on screens, not in the bridge's `utterance` records |
| `record` | audio recording started / paused / continued / stopped: `state`, `name` (e.g. `P07-1-C2`), `action` |
| `session_closed` | **New session**: last line of this file; `next_session` = name of the next transcript |
| `recording` | a WAV file was opened: `speaker`, `file` |
| `status` | microphone state per person: `listening`, `error`, `reconnecting`, `stopped`, with `device` and `message` |
| `stats` | every 10 s per person: `lag_s` (how far recognition is behind), `lost_audio_s` (audio skipped because the computer was too slow, **total since the program started**, also across New session), `noise_floor_db` |
| `warning` | a problem the experimenter should have seen, `message`, `code` (e.g. `same_microphone`, `recording_failed`) |
| `partial` | live previews of a sentence while it is spoken. Not saved unless the listener runs with `--log-partials` |

### `final` and `rejected`

```json
{"type": "final", "speaker": "A", "utterance": "A-1", "text": "you are so stupid",
 "start": 1796570367.844, "end": 1796570369.744, "duration": 1.9, "confidence": 0.9,
 "words": [{"word": "you", "start": 1796570367.844, "end": 1796570368.244, "conf": 0.9}, ...],
 "level_db": -22.1, "forced": false, "ended_by": "silence", "time": 1796570370.944,
 "dropped_words": ["thank", "you"], "full_text": "you are so stupid thank you", "other_levels_db": {"B": -34.1}, "seq": 11}
```

| Field | Meaning |
|---|---|
| `start`, `end`, `duration` | when the utterance was spoken (Unix seconds), from its first to its last word |
| `words` | every word with its own `start`, `end` and `conf` (recogniser confidence 0–1): the basis for speech rate and pauses |
| `text` | the words joined. In `final` without the other person's words; in `rejected` everything that was heard |
| `confidence` | mean `conf` of the words |
| `level_db` | average loudness of this person's mic from the first to the last word (dB, 0 = maximum; with the calibration offset) |
| `other_levels_db` | loudness of the other mic at the same time |
| `dropped_words`, `full_text` | the other person's words heard through this mic, removed from `text` (crosstalk); `full_text` = before removing |
| `ended_by` | why the utterance ended: `silence` (pause of 0.6 s), `recognizer`, `max_length` (cut after 15 s; then `forced: true`), `audio_lost`, `stop` |
| `reason` | only `rejected`: `crosstalk` (it was the other person, heard through this mic), `low_confidence` (1–2 words the recogniser was unsure about), `noise` (one filler word like "uh", "hmm"), `empty` (nothing recognised) |

The recognition is automatic and makes mistakes (the research plan uses manually corrected transcripts for DV1).
Words with low `conf` deserve a look, and the audio recordings are there to check them.

---

## Things that are easy to get wrong

1. **Session log ≠ transcript.** Words that are not emotional never appear in the session log. Count words in the
   transcript.
2. **`start` / `end` mean different things:** in the session log they are word positions in the sentence, in the
   transcript they are times.
3. **In C2, `word` is what was said, not what was shown.** What was on the screen is `shown_word`.
4. **C0 words are in the session log too** (with `"shown": false, "reason": "condition_C0"`). Filter on `shown`
   when you mean "what participants saw".
5. **Reset:** a condition can have more than one `condition_start`. Use the run that ends with `time_up`.
6. **Pause:** the time between `condition_pause` and `condition_resume` belongs to no condition. Leave out
   utterances from that time.
7. **`lost_audio_s` > 0 in `stats`:** speech recognition skipped audio there, so words are missing in the transcript.
   The audio recording is complete, and the time can be transcribed again later from it.
8. **`phase` in the `word` record** is about the sentence (`partial` / `final`), not about the session.

## Example (Python, no extra packages)

What was on the screens per condition and style, and how many words each person said per condition:

```python
import collections, datetime as dt, json

log = [json.loads(l) for l in open("bridge/logs/session-20261206-160934.jsonl", encoding="utf-8")]
said = [json.loads(l) for l in open(next(r["transcript"] for r in log if r["event"] == "listener"),
                                    encoding="utf-8")]
unix = lambda r: dt.datetime.fromisoformat(r["time"]).timestamp()

# 1. on the screens: condition -> style -> number of bubbles
screens = collections.defaultdict(collections.Counter)
for r in log:
    if r["event"] == "word" and r["shown"] and r.get("condition"):
        screens[r["condition"]][r.get("shown_style", r["style"])] += 1
for cond, styles in sorted(screens.items()):
    print(cond, dict(styles))

# 2. spoken words per person in each complete condition (pauses left out)
windows, begin, cut = [], None, []
for r in log:
    if r["event"] == "condition_start":
        begin, cut = unix(r), []
    elif r["event"] == "condition_pause":
        cut.append([unix(r), None])
    elif r["event"] == "condition_resume":
        cut[-1][1] = unix(r)
    elif r["event"] == "condition_end" and r["reason"] == "time_up":
        windows.append((r["condition"], begin, unix(r), cut))

for cond, t0, t1, pauses in windows:
    n = collections.Counter()
    for u in said:
        if u["type"] == "final" and t0 <= u["start"] < t1 and not any(a <= u["start"] < b for a, b in pauses):
            n[u["speaker"]] += len(u["words"])
    print(cond, "words spoken:", dict(n))
```
