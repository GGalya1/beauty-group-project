# Module 3 — Bridge

> **The code of this module was written 100% with AI** (Claude Opus 5.5, Anthropic).
> Please review it yourself before using it in the study (see "Testing status" at the end).

The bridge connects the other two modules. It reads what the listener heard, decides which words are worth showing,
gives each word a **style** and a **size**, and sends it to the display pages.

```
 listener  ── ws://localhost:8766 ──>  bridge  ── ws://localhost:8765 ──>  display (2 windows)
 "you are so stupid"                   stupid → AGGRESSIVE, 70 px          [ STUPID ]
```

Everything runs offline, for free, and gives the same result for the same sentence every time.
No AI model is used for the analysis — only published word lists (lexicons) and fixed rules.

---

## Two ways to choose the words

| | Lexicons (`--analyzer lexicon`, default) | Claude (`--analyzer claude`) |
|---|---|---|
| How | Published word lists + fixed rules (below) | Claude reads the last sentences and decides (see "Claude mode") |
| Context, sarcasm, "like" vs "like" | no | yes, as far as the text shows it |
| Internet | no | yes; if Claude does not answer, the lexicons are used for that sentence |
| Same sentence → same result | always | usually, not guaranteed |
| When words appear | while speaking (live) or after the sentence | after the sentence (+ ~1 s for the answer) |
| Cost | free | API usage, about $0.05 per 10-minute conversation with Haiku |

---

## What it can do

- **Pick the meaningful words** of every sentence using two research lexicons and your own word list.
- **Choose one of the 6 display styles** from the word's emotion (anger, sadness, joy …).
- **Size bubbles by how strong a word is**, bigger if it is **aimed at the other person**
  ("you are stupid", "thank you"), intensified ("so stupid") or repeated.
- **Handle negation:** "not happy" is shown as *not happy* in NEGATIVE style, "not bad" as FRIENDLY.
- **Show words while people are still speaking** (live mode), about 1 second after the word was said.
- **Avoid noise on the screens:** max. 3 bubbles per sentence, the same word at most once per 5 seconds,
  no words the recogniser was unsure about.
- **Serve the display page** and send every word to all open display windows at once.
- **Log every decision** (shown or not, and why) for the analysis of the study.
- **Test mode without microphones:** type sentences and watch the bubbles.
- **Reconnect** automatically when the listener is restarted.

## What it cannot do

- **No understanding of context, irony or sarcasm.** "You're such a genius" (sarcastic) is shown as POSITIVE.
  The rules only look at single words and their direct neighbours.
- **No word senses.** "I *like* this" vs. "it was *like* …" cannot be told apart; that is why `like` is ignored by default.
- **Lexicons are not perfect.** Some words carry surprising emotions in NRC (it lists associations, not meanings).
  Wrong or missing words can be fixed in `custom_words.json`.
- **English only** — like the listener and both lexicons.
- **Cannot take a bubble back.** If the listener later rejects a sentence, words already shown from it stay on screen
  (this is rare: crosstalk is filtered before words are sent; it is noted in the log).
- **Recognition errors pass through.** If the listener misheard a word, the bridge analyses the wrong word.

---

## How a word is analysed

1. **Your list first** (`custom_words.json`): phrases like *shut up*, *thank you*, *no problem*, *don't like* and fixes.
   Longer phrases win. Words in its `ignore` list are skipped (fillers such as *like*, *kind of*, *pretty*).
2. **VADER** (Hutto & Gilbert, 2014): ~7,500 English words rated by people from −4 (very negative) to +4 (very positive).
   It gives the **strength**. Words weaker than 1.0 are not shown.
3. **NRC Emotion Lexicon** (Mohammad & Turney, 2013): ~14,000 words marked with 8 emotions
   (anger, fear, anticipation, trust, surprise, sadness, joy, disgust). It gives the **style**.
4. If a word is not in a lexicon, simple base forms are tried (*hated → hate*, *worries → worry*).

### Style

| Word is … | NRC emotions | Style |
|---|---|---|
| negative | anger or disgust, **and** aimed at the other person or very strong (≤ −3) | `AGGRESSIVE` |
| negative | anger or disgust otherwise | `NEGATIVE` |
| negative | sadness or fear | `SAD` |
| negative | none of these | `NEGATIVE` |
| positive | strong (≥ 2.5), or joy and ≥ 1.5 | `POSITIVE` |
| positive | otherwise | `FRIENDLY` |
| from your list | — | the style you gave it |

So *"I hate Mondays"* → hate NEGATIVE, but *"I hate you"* → hate AGGRESSIVE.

### Context rules

| Rule | Example | Effect |
|---|---|---|
| Negation (*not, never, don't, …* up to 3 words before) | *not happy*, *not bad* | strength × −0.74 (VADER's own factor); shown with the negation; style from the new sign |
| Imperative | *don't be stupid* | stays AGGRESSIVE (not a negation) |
| Intensifier (*so, really, very, totally, …* right before) | *so stupid* | size × 1.2 |
| Aimed at the other person (*you, your, you're …* within 3 words before / 2 after) | *thank you*, *I hate you* | size × 1.35; can make an angry word AGGRESSIVE. *you know / you see / you mean* do not count |
| Repetition (same word in the last 2 minutes) | 2nd, 3rd, 4th time | size + 15 % each, up to + 45 % |

### Size

`size = 18 px + 10 px × strength`, then the multipliers above, limited to 16–140 px.
Strength 1 → 28 px, 2 → 38 px, 3 → 48 px, 4 → 58 px. `--size-scale` multiplies everything (e.g. for 4K monitors).

### Live vs. final mode

- **live** (default): words are shown while the person is still talking, using the listener's `partial` results.
  A word is shown once 2 more words after it are known (to see a following *you*), so about 1 second after it was said.
- **final** (`--mode final`): words are shown only after the sentence ended. Slightly more reliable, but later
  (a long sentence's first word appears only after the whole sentence).

---

## What it consists of

| File | What it is |
|---|---|
| `bridge.py` | The module: WebSocket client to the listener, WebSocket + HTTP server for the display, decisions, log, console commands |
| `analyzer.py` | The word analysis only (lexicons + rules), no networking. Can be run on its own to test sentences |
| `claude_analyzer.py` | Claude mode: the request to the Claude API and the check of its answer |
| `claude_prompt.md` | Claude's instructions: what to pick, the 6 styles, strength, sarcasm, examples |
| `claude_api_key.txt` | Your API key (you create it; not in git) |
| `custom_words.json` | Your own words, phrases and ignore list |
| `lexicons/` | The NRC lexicon is downloaded here on the first start |
| `logs/` | Created at runtime: one log file per session |

The VADER word list comes with the `vaderSentiment` Python package.
The NRC lexicon is **not included** in this project: its terms do not allow redistributing it. It is free for
non-commercial research and is downloaded automatically from the author's website on the first start
(https://saifmohammad.com/WebPages/NRC-Emotion-Lexicon.htm). If the download fails, download the zip in a browser
and put it into `bridge/lexicons/`.

---

## Claude mode

```bash
python bridge.py --analyzer claude            # or in config.json:  "bridge_args": ["--analyzer", "claude"]
python bridge.py --analyzer claude --type     # test without microphones
python claude_analyzer.py "you are so stupid" "thank you great idea"    # test only the analysis
```

**API key (once):** create one at https://console.anthropic.com (the Claude API is paid separately from a
Claude.ai subscription; buy a few dollars of credit). Put it into `bridge/claude_api_key.txt` (one line), or set the
environment variable `ANTHROPIC_API_KEY`. The file is in `.gitignore`: never commit it or send it to anyone.

**What happens:** for every finished sentence the bridge sends Claude the previous 6 sentences of both people
(context) and the new one, plus the instructions in **`claude_prompt.md`**. Claude answers with up to 3 words or
short phrases, each with style, strength 0–4, "aimed at the other person" and a short reason.
The bridge then checks the answer:
- a phrase that does not literally occur in what was said is **never shown** (Claude must not invent words);
- only the 6 display styles are accepted; strength is limited to 0–4;
- size, repetition, cooldown, max. words and unsure recognition work exactly as for lexicon words.

**If Claude does not answer** within `--claude-timeout` (5 s), is overloaded or there is no internet, that sentence is
analysed with the lexicons, and the log says so. A wrong key stops the bridge at the start with a clear message.

**For the study:**
- **Freeze `claude_prompt.md`** before the first real session. The log records its version (a hash) and the model in the
  `start` event, so you can show that every session used the same instructions.
- The log gets a `claude` event per sentence (Claude's raw answer, ignored items, time, tokens) and every word has
  `source: "claude"` and Claude's `explanation`. At the end: `claude_usage` with tokens and an estimated cost.
- Only the **text** of what was said is sent to Anthropic, never audio. Put this into the consent form and
  check it with your supervisor.
- Claude is not fully deterministic: the same sentence can occasionally get a different word or style.
  Mention it in the method section.

| Option | Default | Purpose |
|---|---|---|
| `--analyzer lexicon\|claude` | lexicon | Who chooses the words |
| `--claude-model` | claude-haiku-5-5 | `claude-sonnet-5-5` understands more but answers slower and costs ~20× more |
| `--claude-prompt` | claude_prompt.md | Instructions for Claude |
| `--claude-timeout` | 5 | Seconds to wait, then the lexicons are used |
| `--context` | 6 | Earlier sentences sent along as context |

---

## How to use it

Normally it is started together with everything else by `python start.py` (see the main README).
To run it alone:

```bash
pip install vaderSentiment
python bridge.py --download-nrc      # once
python bridge.py                     # connects to the listener at ws://localhost:8766
python bridge.py --type              # no listener: type sentences
```
Open `http://localhost:8765/?ws=ws://localhost:8765` in a browser window on each monitor.

### Testing words quickly

```bash
python analyzer.py "you are so stupid" "i am not happy with this"
```
```
you are so stupid
   'stupid'   AGGRESSIVE strength 2.5   vader -2.5  nrc []  custom intensified addressed
i am not happy with this
   'not happy'   NEGATIVE strength 1.998   vader -1.998  nrc []  lexicon negated
```

### Console commands

| Command | What it does |
|---|---|
| `/clear` | Remove all bubbles (e.g. between two pairs of participants) |
| `/pause`, `/resume` | Stop / continue showing words (words are still logged) |
| `/lifetime 10` | Bubbles disappear after 10 s; `/lifetime 0` = never. Only between the conditions (same as the session bar) |
| `/survey`, `/survey on`, `/survey off` | Show / hide the survey QR code on all screens (same as the button on the listener page). While shown, words are logged with `"reason": "survey"` but not shown |
| `/card`, `/card on`, `/card off` | The same for "Please read the next question from the card" (`"reason": "card"`). Only one of QR code / card text at a time: showing one hides the other |
| `/play` | Start the next study condition / continue a paused one (same as ▶ Play on the listener page) |
| `/status` | Print the session: ID, order, running condition, time left |
| `/quit` | Stop |

### Options

| Option | Default | Purpose |
|---|---|---|
| `--listener URL` | ws://localhost:8766 | Where the listener is |
| `--type` | off | Test mode without listener |
| `--mode live\|final` | live | When words appear |
| `--condition-minutes N` | 5 | Length of each study condition (C0 / C1 / C2); e.g. 0.2 to test |
| `--lifetime S` | 30 | Seconds a bubble stays on the screens (0 = until pushed out); changeable between the conditions in the session bar |
| `--random-words FILE` | random_words.json | C2: the word pool, a list of words per style (edit freely) |
| `--c2-other-style P` | 0.1 | C2: probability that the random word is from ANOTHER style than the real one |
| `--c2-seed N` | new each run | C2: random seed; it is logged (`start`, `condition_start`), so a run can be repeated |
| `--min-strength` | 1.0 | Ignore lexicon words weaker than this (VADER scale 0–4) |
| `--max-words` | 3 | Max. bubbles per sentence |
| `--cooldown` | 5 | Seconds before the same word may appear again |
| `--size-scale` | 1.0 | Multiply all bubble sizes |
| `--lookahead` | 2 | Live mode: words to wait for after a word |
| `--min-word-conf` | 0.5 | Don't show words the recogniser was less sure about |
| `--custom FILE` | custom_words.json | Your word list |
| `--nrc FILE` | found in lexicons/ | NRC word-level file |
| `--port` / `--host` | 8765 / 127.0.0.1 | Where the display connects |
| `--no-log` | off | Don't write logs |

### Log

`logs/session-<date-time>.jsonl`, one JSON object per line:
- `utterance` — every finished sentence (speaker, text, confidence);
- `word` — every candidate word: style, strength, VADER value, NRC emotions, negated / intensified / addressed,
  repeats, size, `shown` and, if not shown, the `reason` (`cooldown`, `max_words_per_utterance`, `unsure_recognition`, `paused`);
- `command` — `/clear`, `/pause`, … with time.

```python
import pandas as pd
log = pd.read_json("logs/session-20261030-165045.jsonl", lines=True)
shown = log[(log.event == "word") & (log.shown == True)]
shown.groupby(["speaker", "style"]).size()
```

---

## Tips

- **Do a pilot conversation** and look at the log: which words appear that shouldn't, which are missing.
  Fix them in `custom_words.json`. Then **freeze the list** for all sessions so every pair has the same conditions,
  and mention the list in the method section.
- Cite the lexicons in the paper:
  - Hutto, C.J. & Gilbert, E. (2014). VADER: A Parsimonious Rule-based Model for Sentiment Analysis of Social Media Text. ICWSM.
  - Mohammad, S.M. & Turney, P.D. (2013). Crowdsourcing a Word-Emotion Association Lexicon. Computational Intelligence 29(3).

## Testing status

Tested in a simulation (no internet access in the development environment): fake microphones, a fake recogniser,
a small VADER subset and a small NRC file in the real format. Tested: the analysis rules, live and final mode,
crosstalk handling together with the listener's calibration, two display windows in a real (headless) browser,
console commands, test mode, start and stop through `start.py`.
**Not yet tested with the full VADER and NRC lexicons and real speech** — do a pilot session first.

### Control panel and pictures

- `ws://localhost:8765/control` — control panel connection (the button row on the listener page
  `http://localhost:8766/?bridge=ws://localhost:8765`). It sends `{"cmd":"overlay","mode":"survey","toggle":true}`,
  the same with `"card"`, `{"cmd":"overlay","mode":null}` and `{"cmd":"clear"}`; it receives the current state
  `{"cmd":"overlay","mode":"survey"}` (`"card"` / `null`) and never words.
- The overlay state is sent to every screen that connects, so a reloaded window shows it too.
- Study session (session bar on the listener page): the panel sends `{"cmd":"session","action":...}` with
  `set_order` (`"order":["C2","C0","C1"]`, `"how":"manual"|"shuffle"`; only before the first Play), `set_id`
  (`"session_id":"P07"`), `play`, `pause`, `reset`, `set_lifetime` (`"seconds":30`; refused while a condition
  runs), `new_session` (new log file, fresh state; tells the listener `{"cmd":"new_session"}`). After every command (and to a panel that connects) the bridge
  sends `{"cmd":"session","phase":"setup"|"running"|"paused"|"break"|"finished","order":[...],"index":0,
  "condition":"C2","next":"C0","remaining":287.4,"duration":300,"session_id":"P07",...}`; the panel counts the
  timer down itself. The timer runs in the bridge (`Session` class, `Bridge.session_*`): at the end it logs
  `condition_end`, clears the screens and shows the survey QR code. It also tells the listener to record:
  `{"cmd":"record","action":"start","name":"P07-1-C2","info":{...}}` at Play, `pause` / `resume`, `stop` at the end
  (one short WebSocket connection per command, sent strictly one after the other through a queue; if the listener
  restarts during a condition, the bridge sends them again). `Bridge.show()` lets words through only while
  a C1 condition is running (before the first Play: always, as before).
- Screens: the bridge sends `{"cmd":"lifetime","seconds":30,"from":"bridge"}` to every screen that connects.
  Each screen reports its settings `{"cmd":"screen_info","screen":"A","settings":{...}}` when it connects and when
  they change; the bridge logs them (`screen`) and adds the latest ones to `start` and `condition_start`.
- **C2 (random keywords)** — `RandomWords` in `bridge.py`: every word that `show()` would put on the screen in C1 is
  replaced by a word from `random_words.json` of the same style (with `--c2-other-style` probability: another style).
  Timing, size, cooldown and the per-sentence limit come from the real word, so C1 and C2 have the same pace.
  A pool word is skipped if anybody said it (or a form of it: idiots/idiot) in this run; every style is a shuffled
  deck, and the words shown last come last in the next round. The `word` record in the log keeps the real word
  (`word`, `style`) and adds `shown_word`, `shown_style`, `other_style`.
- Files in the display folder are served at the top level: `http://localhost:8765/survey-qr.png`,
  `/card-text.txt` (png, jpg, jpeg, svg, webp, gif, txt; no subfolders).
