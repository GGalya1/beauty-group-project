# Module 1 — Display (word bubble website)

> **The code of this module was written 100% with AI** (Claude Opus 4.8, Anthropic).
> Please review it yourself before using it in the study.

A single HTML page (`interface.html`) that shows words as "bubbles" on a dark background.
The page **only displays**: it does not listen to the microphone, does not analyse text and requires nothing from the participants.
Words are sent to it by another program (module 3) over WebSocket, or can be added by hand through the debug panel.

---

## What it can do

- **Show a word or short phrase** in one of 6 styles and in any size (font size in pixels).
- **Lay out bubbles without overlaps.** A new word appears in the centre; the others glide to the nearest free spot.
- **Free up space automatically.** When the screen is full, the smallest bubble disappears (never the newest word).
- **Remove bubbles after a timeout** (optional), e.g. 10 seconds after they appeared.
- **Animate each style differently:** aggressive words shake when they appear, positive and friendly words bounce.
- **Receive words over WebSocket** from an external program and reconnect on its own if the connection drops.
- **Demo mode:** random words to check the look without the other modules.
- **Keep an area free of words** — by default the bottom centre, where the head of the person sitting in front of the
  screen covers it. Shown, moved and resized in the debug panel; remembered separately for each screen.
- **Make all bubbles smaller or bigger** on all screens at once (default × 0.75, for big TVs), so more words fit.
- **The same size in cm on TVs of different sizes** — measure each TV once with a tape measure (see "Real size").
- **Debug panel** (press **D**): add a word of any style and size, enable disappearing, clear the screen,
  no-word zone, size of all bubbles.
- **Work completely offline:** no external fonts, libraries or servers are needed.

## What it cannot do (and is not meant to)

- It does not recognise speech or choose words — that is modules 2 and 3.
- It does not decide a word's style or size — it shows exactly what it receives.
- It keeps no history: closing or reloading the page removes all bubbles. Logging is done by the other modules.
- It does not synchronise screens. With `&speaker=A` / `&speaker=B` in the address each page shows only the words of
  its person; without it, every open page shows every word (and the arrangement may differ between monitors).
- It does not wrap long text onto several lines: a word wider than the screen is scaled down to fit.
- It has no access control: anyone who can connect to the WebSocket address can send words.
- It is not meant for interaction: the cursor is hidden, text selection and right-click are disabled.

---

## What it consists of

Everything is in one file, `interface.html`:

| Part | What it does |
|---|---|
| CSS: `.bubble` and `.s-aggressive` … `.s-positive` | Bubble appearance, one class per style |
| `addWord()` | Creates a bubble, measures it and starts the layout |
| `layout()`, `findSpot()`, `tryPlace()` | Overlap-free layout (details below) |
| `render()` | Per-frame animation: smooth movement, appearing, disappearing, gentle floating |
| Debug panel | Buttons and settings behind the D key |
| Demo and WebSocket | Reads the `?demo` and `?ws=` parameters from the page address |

### Styles

| Style | Look | Appear animation |
|---|---|---|
| `AGGRESSIVE` | red, bold, UPPERCASE, almost square | shake |
| `NEGATIVE` | dark purple with a border | smooth |
| `SAD` | dark blue, italic | smooth |
| `NEUTRAL` | grey with a thin border | smooth |
| `FRIENDLY` | teal | bounce |
| `POSITIVE` | yellow, bold, glowing | bounce |

Style names are case-insensitive (`friendly` = `FRIENDLY`). The misspellings `AGGRESIVE` and `FRENDLY` are accepted too.
An unknown style is shown as `NEUTRAL`.

### Size

The size is the font size in pixels, from 10 to 200 (values outside are clamped).
On screen it is multiplied by the size factor (debug panel, default **× 0.75**, the same for all screens):
`size 40` → 30 px — and, once both TVs are measured, corrected so that it is the same number of **cm** on both.
The gap between bubbles shrinks with the factor (16 px at × 1, 12 px at × 0.75, at least 8 px).
Note for the method section: `bridge/logs` record the size the bridge sent, before this factor.
If the size is missing or not a number, 32 is used. In JavaScript there are shortcuts:
`Size.SMALL` (20), `Size.MEDIUM` (32), `Size.LARGE` (48), `Size.HUGE` (72).

### How the layout works

On every change (new word, a bubble disappearing, window resize) all positions are recalculated:

1. The newest word is placed in the centre of the screen.
2. Every other word looks for a free spot as close as possible to where it was, with a slight pull towards the centre.
   This keeps the picture stable, so bubbles do not jump around.
3. There is always a gap between bubbles (16 px × size factor) and a margin to the screen edges (28 px).
   The no-word zone counts as an obstacle that is already there: no bubble may touch it.
4. If this does not work out, three more strategies are tried (big words first, compact packing from the centre).
5. If nothing works, the smallest bubble is removed and everything is tried again.

---

## How to use it

### Opening the page

No server is needed: just open the page in a browser (Chrome, Edge, Firefox).
For the experiment press **F11** (full screen). For two monitors, open two windows, drag each one to its monitor and press F11 in both.

| Address | What happens |
|---|---|
| `interface.html` | Empty screen. Add words via the panel (D) or the browser console |
| `interface.html?demo` | A random word every 1.2 s |
| `interface.html?demo=500` | A random word every 500 ms |
| `interface.html?ws=ws://localhost:8765` | Receive words from a program at this address (all words) |
| `interface.html?ws=ws://localhost:8765&speaker=A` | Only words with `"speaker": "A"` — the screen behind person A. The window title becomes "Word Bubbles – A" |

> If the page is not opened as a file but served over `http://` and `?ws=` is not given, it tries to connect to `ws://`
> on the same address. If there is no WebSocket server there, it just keeps retrying quietly.
> To avoid surprises, always pass `?ws=` explicitly.

### Debug panel (D key)

- **Spawn bubble** — 6 buttons, each adds a random word of its style.
- **Size of next bubble** — size of the next word (10–160 px).
- **Real size** — shows which screens are measured and how big `size 40` is in cm on every screen.
  **Measure this screen** opens a yellow bar: measure it with a tape measure, type the length in cm, Enter.
  **Same drawing area on every TV** — see "Real size" below.
- **All bubbles, all screens** — size factor for every word, × 0.3 … × 1.5 (default × 0.75). Existing bubbles
  resize immediately, on the other screen too.
- **No-word zone** — while the panel is open the zone is shown as a dashed yellow box. **Drag** it to move it,
  drag the **yellow handles** to resize it; bubbles move out of the way at once. Untick to switch it off,
  "Zone back to bottom centre" restores the default (28 % wide, 44 % high, at the bottom, centred).
  Outside debug mode the zone is invisible.
- **Bubbles disappearing** — make bubbles disappear after N seconds (1–600).
- **Remove all bubbles** — clear the screen.

The zone and the measurement are saved in the browser (`localStorage`) **separately per screen**
(`&speaker=A` and `&speaker=B`); the size factor and "same drawing area" are **shared** by both screens (a change in
one window reaches the other at once). Everything comes back after a restart. The zone is stored in % of the screen, so F11 or
another resolution keeps it in the same place. Set them once per TV before the first session, with the people
sitting where they will sit. From the console: `WordBubbles.setScale(0.6)`, `WordBubbles.setZone({x: 0.3, w: 0.4})`.
- The bottom line shows how many bubbles are on screen.

While the panel is open the cursor is visible. Press D again to hide it.
D works with any keyboard layout.

### WebSocket message format

The page connects to the address from `?ws=` and expects JSON. You can send one message or an array of messages.

Add a word:
```json
{"word": "thank you", "style": "FRIENDLY", "size": 40}
```

Several words at once:
```json
[{"word": "great", "style": "POSITIVE", "size": 48}, {"word": "maybe", "style": "NEUTRAL", "size": 20}]
```

Commands:
```json
{"cmd": "clear"}
{"cmd": "lifetime", "seconds": 10}
```
`lifetime` with `0` means bubbles never disappear on their own.

`"speaker": "A"` is used by pages opened with `&speaker=...` to show only that person's words; other extra fields are ignored.
Commands (`clear`, `lifetime`) always apply to every page.
Empty words are ignored. Invalid JSON produces a warning in the browser console (F12) and is ignored as well.
If the connection drops, the page reconnects every 2 seconds.

### Control from the browser console (F12 → Console)

```js
addWord("hello", Style.FRIENDLY, 40);   // add a word
WordBubbles.clear();                     // clear the screen
WordBubbles.setLifetime(10);             // disappear after 10 s (0 = never)
WordBubbles.count;                       // number of bubbles on screen
WordBubbles.config.gap = 24;             // change a setting live
```

### Settings (`CONFIG` in the code)

| Setting | Default | Meaning |
|---|---|---|
| `gap` | 16 | minimum gap between bubbles, px |
| `margin` | 28 | distance from the screen edges, px |
| `pull` | 0.12 | how strongly older bubbles drift to the centre (0–1) |
| `smoothing` | 0.12 | movement smoothness (0–1, lower = smoother) |
| `growMs` / `fadeMs` | 650 / 450 | appear / disappear duration, ms |
| `floatAmp` | 2.5 | floating amplitude, px (keep below `gap / 2`) |
| `minFont` / `maxFont` | 10 / 200 | font size limits |
| `lifetimeMs` | 0 | bubble lifetime, ms (0 = forever) |

Style colours are changed in the CSS classes `.s-aggressive` … `.s-positive`.

---

## Tips

- Before the experiment, check how everything looks on the real monitors with `?demo`.
- Test in full screen (F11). In a small window big bubbles do not fit next to each other, so an older bubble is
  removed to make room for the newest one — it looks as if a word was never shown.
- The `Inter` font is not bundled. If it is not installed, a system font is used (Segoe UI, Roboto, Arial).
  To make both monitors look the same, run both windows from the same computer and browser.
- Turn off monitor sleep and notifications for the duration of a session.

## Real size: the same words in cm on two different TVs

**Why words differ without it:** sizes are pixels, and a pixel is a share of the screen, not a length. Two TVs with
the same resolution (e.g. both 1920 × 1080) show a 30 px word as the same share of the screen — so on a 65" TV it
is physically 65/50 = 1.3 × bigger than on a 50" TV. Windows scaling, browser zoom and TV overscan change it further.
Browser zoom cannot fix it: it is set per address, and both windows use the same address.

**What the page does:** each screen is measured once with a tape measure → *CSS pixels per cm*. This includes
resolution, Windows scaling, browser zoom and overscan, whatever they are. The screen with the most pixels per cm
(usually the smaller TV) is the **reference** and stays as it is; every other screen multiplies all sizes (font,
gaps, margins) by `its px per cm / reference px per cm`. Result: `size 40` is the same number of cm everywhere —
the panel shows it, e.g. "size 40 → 1.5 cm font size".

**Same drawing area** (on by default): the bigger TV uses only a centred area of the same size in cm as the smaller
one (dashed outline in debug mode). Without it the bigger TV fits more words, so one person would see more words of
the other than the other way round. Untick it if the full screen should be used.

**How to do it (once, ~2 minutes per TV):**
1. `python start.py`, drag each window to its TV, press **F11** (full screen, as in the experiment).
2. In window A press **D** → **Measure this screen** → measure the yellow bar from edge to edge → type cm → Enter.
3. The same in window B. The panel now says "size 40 → … cm" on both screens and shows the same number.
4. Set the size factor and the no-word zone, press **D** again.

**Measure again** when the resolution, Windows display scaling (Settings → Display → Scale), the browser zoom
(Ctrl + / Ctrl −) or the TV changes. Until both screens are measured, the panel warns that sizes are not equal yet.

**Viewing distance:** equal cm look equal only from equal distance. Put both chairs at the same distance from the
TV the person looks at.

For the paper: `bridge/logs` record the size the bridge sent; on screen it is `size × factor × cmPerUnit` — the
console gives `WordBubbles.realSize.cmPerUnit` (cm per size unit, already including the factor).

## Survey QR code and card text (overlays)

`{"cmd":"overlay","mode":"survey"}` or `"card"` (buttons **Show survey QR** / **Show card text** on the listener page,
or `/survey` / `/card` in the bridge console): the bubbles fade out (they are kept, not deleted) and the overlay
appears in the **top-left corner**, away from the head. `"mode": null` brings the bubbles back. Only one overlay at a
time. (The older `{"cmd":"survey","show":true}` still works.)

- **survey** — QR code + "Scan for survey". Picture: `display/survey-qr.png` — replace the file to change the link
  (`survey-qr.svg/.jpg/.jpeg/.webp` also work). If no picture is found, the screen says so. The project contains a
  placeholder whose QR text says "PLACEHOLDER". Size: 20 cm (`CONFIG.surveyQrCm`) on a measured screen, otherwise
  40 % of the screen height; the page adds a white border (phones need it on a dark background).
- **card** — text only, default "Please read the next question from the card". The text is `display/card-text.txt`
  (line breaks kept); without the file (or when the page is opened as a file) `CONFIG.cardText` is shown.
  Size: 4.5 cm letters (`CONFIG.cardTextCm`) on a measured screen, otherwise 7.5 % of the screen height.
- Both files are loaded fresh every time the overlay is shown: no restart after editing them.
- From the browser console (only this window): `WordBubbles.setOverlay('card')`, `'survey'`, `null`.
