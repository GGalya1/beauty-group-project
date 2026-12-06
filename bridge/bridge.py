#!/usr/bin/env python3
"""
Bridge - module 3 of Word Bubbles.

    listener (ws://localhost:8766)  ->  word analysis (VADER + NRC + custom_words.json)  ->  display screens

    python bridge.py                      connect to the listener, serve the display
    python bridge.py --type               no listener: type sentences to test ("a: you are so stupid")
    python bridge.py --download-nrc       download the NRC lexicon once
    python bridge.py --analyzer claude    Claude chooses the words instead of the lexicons (needs an API key,
                                          see claude_analyzer.py); falls back to the lexicons if it does not answer

Open the screens:  http://localhost:8765/?ws=ws://localhost:8765&speaker=A   (behind person A; &speaker=B behind B)

Console commands while running:  /clear  /pause  /resume  /lifetime <seconds>  /survey  /card  /play  /status  /quit
(/survey = show / hide the survey QR code, /card = show / hide "please read the next question from the card";
 only one of them at a time; also buttons on the listener page http://localhost:8766)

Study conditions (session bar on the listener page): the experimenter chooses the order of C0 / C1 / C2 (or Shuffle),
then Play starts the next condition for --condition-minutes (default 5). When the time is up the survey QR code
appears; the card and the next Play are done by hand.
    C0  No words             nothing on the screens (words are still recognised and logged)
    C1  Authentic keywords   the words the person really said (as before)
    C2  Random keywords      each word that C1 would show is replaced by a word from random_words.json:
                             same style (or, rarely, another one), never a word somebody said
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import datetime as dt
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from analyzer import STYLES, Analyzer, Candidate, download_nrc, find_nrc, tokenize, variants
from claude_analyzer import DEFAULT_MODEL, KEY_FILE, ClaudeAnalyzer, ClaudeError, load_key, missing_key_message

HERE = Path(__file__).resolve().parent
DISPLAY_PAGE = HERE.parent / "display" / "interface.html"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# --- Bubble size ---------------------------------------------------------------------------
BASE_PX, PX_PER_STRENGTH = 18, 10      # strength 1 -> 28 px, 2 -> 38, 3 -> 48, 4 -> 58
INTENSIFIED_X = 1.2                    # "so stupid", "really great"
ADDRESSED_X = 1.35                     # "you" nearby: aimed at the other person
REPEAT_STEP, REPEAT_MAX = 0.15, 3      # +15 % per earlier mention, up to 3 mentions
REPEAT_WINDOW_S = 120
MIN_PX, MAX_PX = 16, 140


def say(msg: str) -> None:
    print(msg, flush=True)


# ============================================================================
#  Minimal WebSocket (standard library only)
# ============================================================================
def ws_frame(opcode: int, payload: bytes, mask: bool = False) -> bytes:
    n = len(payload)
    b1 = 0x80 if mask else 0
    if n < 126:
        head = bytes([0x80 | opcode, b1 | n])
    elif n < 65536:
        head = bytes([0x80 | opcode, b1 | 126]) + n.to_bytes(2, "big")
    else:
        head = bytes([0x80 | opcode, b1 | 127]) + n.to_bytes(8, "big")
    if not mask:
        return head + payload
    key = os.urandom(4)
    return head + key + bytes(b ^ key[i % 4] for i, b in enumerate(payload))


async def ws_read(reader: asyncio.StreamReader):
    """Returns (opcode, payload) of one frame."""
    head = await reader.readexactly(2)
    opcode, masked, n = head[0] & 0x0F, head[1] & 0x80, head[1] & 0x7F
    if n == 126:
        n = int.from_bytes(await reader.readexactly(2), "big")
    elif n == 127:
        n = int.from_bytes(await reader.readexactly(8), "big")
    mask = await reader.readexactly(4) if masked else b""
    payload = await reader.readexactly(n)
    if mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


async def ws_client_messages(url: str):
    """Connects to a WebSocket server and yields its text messages."""
    u = urllib.parse.urlparse(url)
    host, port = u.hostname or "localhost", u.port or 80
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write((f"GET {u.path or '/'} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError(f"{url} is not a WebSocket server")
        parts: list[bytes] = []
        while True:
            opcode, payload = await ws_read(reader)
            if opcode == 0x8:
                return
            if opcode == 0x9:
                writer.write(ws_frame(0xA, payload, mask=True))
            elif opcode in (0x0, 0x1):
                parts.append(payload)
                yield b"".join(parts).decode("utf-8")
                parts = []
    finally:
        writer.close()


async def ws_send(url: str, obj: dict, timeout: float = 3.0) -> None:
    """Opens a WebSocket, sends one message, closes it (commands to the listener: start / stop recording)."""
    u = urllib.parse.urlparse(url)
    host, port = u.hostname or "localhost", u.port or 80
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    try:
        key = base64.b64encode(os.urandom(16)).decode()
        writer.write((f"GET {u.path or '/'} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                      f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError(f"{url} is not a WebSocket server")
        writer.write(ws_frame(0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"), mask=True))
        writer.write(ws_frame(0x8, b"", mask=True))
        await writer.drain()
    finally:
        writer.close()


IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".svg": "image/svg+xml",
               ".webp": "image/webp", ".gif": "image/gif", ".txt": "text/plain; charset=utf-8"}
OVERLAYS = {"survey": "survey QR code", "card": "'read the next question from the card'"}

# --- Study conditions ------------------------------------------------------------------------
CONDITIONS = {"C0": "No words", "C1": "Authentic keywords", "C2": "Random keywords"}
SHOWS = {"C0": None, "C1": "said", "C2": "random"}          # what the screens show in each condition
NOT_IMPLEMENTED: list[str] = []
RANDOM_WORDS = HERE / "random_words.json"


class RandomWords:
    """Condition C2: replaces each word that would be shown by a word from random_words.json.

    Same style as the real word, or - with probability `other` - a random other style. A pool word is never used if
    anybody said it (or a form of it) in this run, and every style is a shuffled deck: a word comes again only after
    all others of its style were shown. Size and timing stay those of the real word."""

    def __init__(self, path: Path, other: float, seed: int):
        data = json.loads(path.read_text(encoding="utf-8"))
        self.pool: dict[str, list[str]] = {}
        for style, words in data.get("words", {}).items():
            style = style.upper()
            if style not in STYLES:
                raise ValueError(f"{path}: unknown style {style!r}; use one of {', '.join(STYLES)}")
            clean = list(dict.fromkeys(" ".join(tokenize(w)) for w in words if tokenize(w)))
            if clean:
                self.pool[style] = clean
        if not self.pool:
            raise ValueError(f"{path}: no words")
        self.path, self.other, self.seed = path, other, seed
        self.rng = random.Random(seed)
        self.decks: dict[str, list[str]] = {}
        self.recent: dict[str, collections.deque] = {s: collections.deque(maxlen=max(1, len(w) // 3))
                                                     for s, w in self.pool.items()}
        self.said: set[str] = set()                    # every token heard in this run, with its base forms

    def heard(self, toks: list[str]) -> None:
        for t in toks:
            self.said.add(t)
            self.said.update(variants(t))

    def _was_said(self, phrase: str) -> bool:
        return any(t in self.said or any(v in self.said for v in variants(t))
                   for t in phrase.split() if len(t) > 2 and t not in ("you", "not", "don't", "the", "and"))

    def _draw(self, style: str) -> str | None:
        """Next word of the style's deck that nobody said; None if there is none left."""
        for _refill in range(2):
            deck = self.decks.setdefault(style, [])
            while deck:
                word = deck.pop()
                if not self._was_said(word):
                    self.recent[style].append(word)
                    return word
            deck[:] = self.pool.get(style, [])
            self.rng.shuffle(deck)
            recent = self.recent.get(style, ())
            deck.sort(key=lambda w: w not in recent)    # words shown last time come last (pop() takes the end)
        return None

    def pick(self, style: str) -> tuple[str, str, bool] | None:
        """-> (word, its style, other_style?) or None."""
        others = [s for s in self.pool if s != style]
        switch = style not in self.pool or (others and self.rng.random() < self.other)
        order = ([self.rng.choice(others)] if switch and others else []) + ([style] if style in self.pool else [])
        order += self.rng.sample(others, len(others))           # fallback: any style that still has words
        for st in dict.fromkeys(order):
            word = self._draw(st)
            if word:
                return word, st, st != style
        return None

    def summary(self) -> str:
        return ", ".join(f"{s} {len(w)}" for s, w in self.pool.items())


class Session:
    """Order of the conditions + timer of one study session. Only the state; the Bridge acts on it.

    phase  "setup"     not started yet: the order and the duration can still be changed
           "running"   condition order[index] is running, the timer counts down
           "paused"    the same condition, timer stopped (no words shown)
           "break"     condition order[index] is over (survey / card), Play starts the next one
           "finished"  all conditions are over
    """

    def __init__(self, duration: float):
        self.duration = duration
        self.order = list(CONDITIONS)
        self.session_id = ""
        self.index = -1
        self.phase = "setup"
        self.ends_at = 0.0            # time.monotonic() at which the running condition ends
        self.left = 0.0               # seconds left while paused
        self.timer: asyncio.TimerHandle | None = None

    @property
    def started(self) -> bool:
        return self.phase != "setup"

    @property
    def condition(self) -> str | None:
        """The condition that is running (or paused) now; None before, between and after the conditions."""
        return self.order[self.index] if self.phase in ("running", "paused") else None

    @property
    def next_condition(self) -> str | None:
        return self.order[self.index + 1] if self.index + 1 < len(self.order) else None

    def remaining(self) -> float:
        if self.phase == "running":
            return max(0.0, self.ends_at - time.monotonic())
        if self.phase == "paused":
            return self.left
        return self.duration if self.phase == "setup" else 0.0

    def state(self) -> dict:
        return {"cmd": "session", "phase": self.phase, "order": self.order, "index": self.index,
                "condition": self.condition, "next": self.next_condition if self.phase in ("setup", "break") else None,
                "remaining": round(self.remaining(), 2), "duration": self.duration, "session_id": self.session_id,
                "names": CONDITIONS, "not_implemented": NOT_IMPLEMENTED}


class Screens:
    """HTTP + WebSocket server for the display pages (module 1).
    Also serves pictures / texts from the page's folder (display/survey-qr.png, display/card-text.txt) and takes
    commands from the control panel (the listener page connects to ws://.../control and sends
    {"cmd": "overlay", "mode": "survey"}, {"cmd": "overlay", "mode": "card"} or {"cmd": "overlay", "mode": null}).
    An overlay replaces the words on all screens; there is never more than one."""

    def __init__(self, page: Path):
        self.page = page
        self.clients: set[asyncio.StreamWriter] = set()     # display pages: words + commands
        self.controls: set[asyncio.StreamWriter] = set()    # control panels: only the state
        self.overlay: str | None = None                     # None = words, "survey" = QR code, "card" = card text
        self.on_command = None                              # set by Bridge: callable(dict)
        self.control_state = None                           # set by Bridge: callable() -> dict (session + timer)
        self.display_state = None                           # set by Bridge: callable() -> list of dicts for a screen

    def state(self) -> dict:
        return {"cmd": "overlay", "mode": self.overlay}

    def _send_to(self, writers: set, obj: dict) -> None:
        frame = ws_frame(0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))
        for w in list(writers):
            try:
                w.write(frame)
            except Exception:  # noqa: BLE001
                writers.discard(w)

    def set_overlay(self, mode: str | None) -> None:
        self.overlay = mode
        self._send_to(self.clients, self.state())
        self._send_to(self.controls, self.state())

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        except Exception:  # noqa: BLE001
            writer.close()
            return
        lines = request.decode("latin-1").split("\r\n")
        path = (lines[0].split(" ") + ["/", "/"])[1].split("?")[0]
        headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:]) if v}
        key = headers.get("sec-websocket-key")
        if not key:
            picture = self.page.parent / path.lstrip("/")
            if path in ("/", "/index.html", "/interface.html") and self.page.exists():
                body, ctype, status = self.page.read_bytes(), "text/html; charset=utf-8", "200 OK"
            elif (re.fullmatch(r"/[\w.-]+", path) and picture.suffix.lower() in IMAGE_TYPES
                  and picture.is_file()):          # e.g. /survey-qr.png -> display/survey-qr.png (no subfolders)
                body, ctype, status = picture.read_bytes(), IMAGE_TYPES[picture.suffix.lower()], "200 OK"
            else:
                body, ctype, status = b"Not found\n", "text/plain", "404 Not Found"
            writer.write(f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                         "Cache-Control: no-store\r\nConnection: close\r\n\r\n".encode() + body)
            try:
                await writer.drain()
            finally:
                writer.close()
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        await writer.drain()
        control = path.rstrip("/") == "/control"
        group, what = (self.controls, "control panel") if control else (self.clients, "display")
        group.add(writer)
        self._send_to({writer}, self.state())          # a (re)connecting screen shows the QR code if it is on
        if control and self.control_state:
            self._send_to({writer}, self.control_state())   # a reloaded panel shows the running condition + timer
        if not control and self.display_state:
            for obj in self.display_state():               # a reloaded screen gets the bubble lifetime again
                self._send_to({writer}, obj)
        say(f"[screens] {what} connected ({len(group)} open)")
        try:
            while True:
                opcode, payload = await ws_read(reader)
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    writer.write(ws_frame(0xA, payload))
                elif opcode == 0x1 and self.on_command:
                    try:
                        msg = json.loads(payload.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if isinstance(msg, dict) and msg.get("cmd"):
                        self.on_command(msg)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            group.discard(writer)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
            say(f"[screens] {what} disconnected ({len(group)} open)")

    def send(self, obj: dict) -> None:
        self._send_to(self.clients, obj)

    def send_control(self, obj: dict) -> None:
        self._send_to(self.controls, obj)


# ============================================================================
#  The bridge logic
# ============================================================================
class Bridge:
    def __init__(self, args, analyzer: Analyzer, screens: Screens, logfile, claude: ClaudeAnalyzer | None = None):
        self.args, self.analyzer, self.screens, self.logfile = args, analyzer, screens, logfile
        self.claude = claude
        self.history: collections.deque = collections.deque(maxlen=max(0, args.context))   # (speaker, text)
        self.claude_fail_streak = 0
        self.paused = False
        self.utts: collections.OrderedDict[str, dict] = collections.OrderedDict()
        self.mentions: dict[str, list[float]] = collections.defaultdict(list)
        self.last_shown: dict[str, float] = {}
        self.typed = 0
        self.quit = asyncio.Event()
        self.session = Session(args.condition_minutes * 60)
        self.random_words = self.new_random_words()
        self.lifetime = max(0.0, args.lifetime)  # seconds a bubble stays on the screens (0 = until pushed out)
        self.screen_info: dict[str, dict] = {}   # latest settings reported by each screen (A, B)
        self.listener_session: str | None = None
        self.record_cmds: list[dict] = []      # record commands of the running condition (sent again if the
                                               # listener restarts in the middle of it)
        self.to_listener: asyncio.Queue | None = None   # commands to the listener, sent one after the other
        screens.on_command = self.on_command
        screens.control_state = self.panel_state
        screens.display_state = lambda: [{"cmd": "lifetime", "seconds": self.lifetime, "from": "bridge"}]

    def new_random_words(self) -> RandomWords:
        seed = self.args.c2_seed if self.args.c2_seed is not None else random.randrange(10**6)
        return RandomWords(Path(self.args.random_words), self.args.c2_other_style, seed)

    def panel_state(self) -> dict:
        return {**self.session.state(), "lifetime_s": self.lifetime, "log": self.logfile.name if self.logfile else None}

    # ---------------- log file (one per session = per pair; New session starts the next one) ----------------
    @staticmethod
    def open_logfile():
        (HERE / "logs").mkdir(exist_ok=True)
        path, k = HERE / "logs" / f"session-{dt.datetime.now():%Y%m%d-%H%M%S}.jsonl", 1
        while path.exists():                        # two New session clicks within one second
            k += 1
            path = path.with_name(f"session-{dt.datetime.now():%Y%m%d-%H%M%S}-{k}.jsonl")
        return open(path, "a", encoding="utf-8")

    def log_start(self) -> None:
        args, analyzer, claude = self.args, self.analyzer, self.claude
        self.log(event="start", mode=args.mode, listener=None if args.type else args.listener,
                 analyzer=args.analyzer, claude_model=args.claude_model if claude else None,
                 claude_prompt=str(claude.prompt_file) if claude else None,
                 claude_prompt_version=claude.prompt_id if claude else None,
                 custom_words=str(analyzer.custom_path), vader_words=len(analyzer.vader), nrc_words=len(analyzer.nrc),
                 settings={k: getattr(args, k) for k in ("min_strength", "max_words", "cooldown", "size_scale",
                                                          "lookahead", "min_word_conf", "context", "claude_timeout",
                                                          "condition_minutes", "c2_other_style")},
                 lifetime_s=self.lifetime, random_words=str(self.random_words.path), c2_seed=self.random_words.seed,
                 screens=self.screen_info or None)

    def log(self, **rec) -> None:
        if self.logfile:
            head = {"time": dt.datetime.now().isoformat(timespec="milliseconds")}
            if self.session.started and "condition" not in rec:
                head["condition"] = self.session.condition     # None = between the conditions (survey / card)
            self.logfile.write(json.dumps({**head, **rec}, ensure_ascii=False) + "\n")
            self.logfile.flush()

    def utt(self, uid: str) -> dict:
        st = self.utts.get(uid)
        if st is None:
            st = self.utts[uid] = {"shown": set(), "count": 0}
            while len(self.utts) > 200:
                self.utts.popitem(last=False)
        return st

    # ---------------- events from the listener ----------------
    def on_event(self, ev: dict) -> None:
        kind = ev.get("type")
        if kind == "hello":
            mics = ", ".join(f"{c['speaker']}={c['device']}" for c in ev.get("channels", []))
            say(f"[listener] connected: session {ev.get('session')}" + (f" ({mics})" if mics else ""))
            self.log(event="listener", session=ev.get("session"), transcript=ev.get("transcript"),
                     recordings=ev.get("recordings"), record=ev.get("record"))
            restarted = self.listener_session not in (None, ev.get("session"))
            self.listener_session = ev.get("session")
            if restarted:                          # a NEW listener during a condition: record the rest of it
                for cmd in self.record_cmds:
                    self.send_record(cmd, again=True)
            if ev.get("recordings"):
                say(f"[listener] audio recorded to {ev['recordings']}/")
        elif kind == "partial" and self.args.mode == "live":
            toks = tokenize(" ".join(ev.get("words", [])[:ev.get("stable", 0)]))
            self.random_words.heard(toks)
            self.process(ev, toks, None, complete=False)
        elif kind == "final":
            toks, confs = [], []
            for w in ev.get("words") or []:
                for t in tokenize(w["word"]):
                    toks.append(t)
                    confs.append(w.get("conf", 1.0))
            if not toks:
                toks, confs = tokenize(ev.get("text", "")), None
            self.random_words.heard(toks)               # C2 never shows a word somebody said
            self.log(event="utterance", speaker=ev.get("speaker"), utterance=ev.get("utterance"),
                     text=ev.get("text"), confidence=ev.get("confidence"))
            if self.claude is not None and toks:
                history = list(self.history)                 # context = everything said BEFORE this utterance
                self.history.append((ev.get("speaker", "?"), " ".join(toks)))
                asyncio.get_running_loop().create_task(self.process_claude(ev, toks, confs, history))
                return
            if toks:
                self.history.append((ev.get("speaker", "?"), " ".join(toks)))
            self.process(ev, toks, confs, complete=True)
            self.utts.pop(ev.get("utterance"), None)
        elif kind == "rejected":
            st = self.utts.pop(ev.get("utterance"), None)
            if st and st["count"]:
                self.log(event="note", utterance=ev.get("utterance"), reason=ev.get("reason"),
                         note="words were already shown from this utterance before it was rejected")

    async def process_claude(self, ev: dict, toks: list[str], confs, history: list) -> None:
        """Ask Claude in a background thread; if it fails or is too slow, use the lexicons for this utterance."""
        uid, speaker = ev.get("utterance", "?"), ev.get("speaker", "?")
        cands, claude = None, self.claude
        try:
            if claude is None:
                raise ClaudeError("switched off after an earlier error")
            res = await asyncio.wait_for(
                asyncio.to_thread(claude.ask, history, speaker, " ".join(toks)), self.args.claude_timeout + 0.5)
            cands, bad = claude.to_candidates(toks, res["words"])
            self.claude_fail_streak = 0
            self.log(event="claude", speaker=speaker, utterance=uid, latency=res["latency"], answer=res["words"],
                     ignored=bad, usage=res["usage"])
            if bad:
                say(f"   [claude] ignored: " + ", ".join(f"{b.get('phrase', b.get('item'))!r} ({b['why']})" for b in bad))
        except (ClaudeError, asyncio.TimeoutError) as e:
            msg = str(e) or f"no answer within {self.args.claude_timeout} s"
            self.claude_fail_streak += 1
            self.log(event="claude_error", speaker=speaker, utterance=uid, error=msg, fallback="lexicon")
            say(f"   [claude] {msg} -> lexicons used for this sentence")
            if getattr(e, "fatal", False):
                say("   [claude] this will not fix itself - check the key / model, then restart the bridge."
                    " Until then the lexicons are used.")
                self.claude = None                         # stop sending requests that cannot work
            elif self.claude_fail_streak == 3:
                say("   [claude] 3 failures in a row - is the internet connection working?")
        except Exception as e:  # noqa: BLE001 - never lose an utterance because of a bug here
            self.log(event="claude_error", speaker=speaker, utterance=uid, error=repr(e), fallback="lexicon")
            say(f"   [claude] unexpected error {e!r} -> lexicons used for this sentence")
        try:
            self.process(ev, toks, confs, complete=True, cands=cands)
        except Exception as e:  # noqa: BLE001 - a task must not die silently
            say(f"   [bridge] could not show the words of {uid}: {type(e).__name__}: {e}")
        self.utts.pop(uid, None)

    def process(self, ev: dict, toks: list[str], confs, complete: bool, cands: list | None = None) -> None:
        uid, speaker = ev.get("utterance", "?"), ev.get("speaker", "?")
        st = self.utt(uid)
        if cands is None:
            cands = self.analyzer.analyze(toks, complete=complete, lookahead=self.args.lookahead)
            if complete and self.args.mode == "final":
                cands.sort(key=lambda c: -c.strength)   # with only final results, keep the strongest words
        for c in cands:
            if c.key in st["shown"]:
                continue
            st["shown"].add(c.key)
            info = dict(speaker=speaker, utterance=uid, phase="final" if complete else "partial", **c.as_dict())
            if confs and min(confs[c.start:c.end]) < self.args.min_word_conf:
                self.log(event="word", **info, shown=False, reason="unsure_recognition")
                continue
            if st["count"] >= self.args.max_words:
                self.log(event="word", **info, shown=False, reason="max_words_per_utterance")
                continue
            if self.show(c, info):
                st["count"] += 1

    def show(self, c: Candidate, info: dict) -> bool:
        now = time.monotonic()
        recent = [t for t in self.mentions[c.key] if now - t < REPEAT_WINDOW_S]
        repeats = len(recent)
        self.mentions[c.key] = recent + [now]

        if self.paused:
            self.log(event="word", **info, repeats=repeats, shown=False, reason="paused")
            return False
        ses = self.session
        if ses.started:                  # study session: only a running condition that shows the said words
            why = {"paused": "condition_paused", "break": "between_conditions", "finished": "session_finished"}
            if ses.phase in why:
                self.log(event="word", **info, repeats=repeats, shown=False, reason=why[ses.phase])
                return False
            if SHOWS[ses.condition] is None:
                self.log(event="word", **info, repeats=repeats, shown=False, reason=f"condition_{ses.condition}")
                return False
        if self.screens.overlay:         # QR code / card text on the screens: no words until it is hidden again
            self.log(event="word", **info, repeats=repeats, shown=False, reason=self.screens.overlay)
            return False
        if now - self.last_shown.get(c.key, -1e9) < self.args.cooldown:
            self.log(event="word", **info, repeats=repeats, shown=False, reason="cooldown")
            return False

        px = BASE_PX + PX_PER_STRENGTH * c.strength
        if c.intensified:
            px *= INTENSIFIED_X
        if c.addressed:
            px *= ADDRESSED_X
        px *= 1 + REPEAT_STEP * min(repeats, REPEAT_MAX)
        size = int(round(max(MIN_PX, min(MAX_PX, px * self.args.size_scale))))

        word, style, extra = c.word, c.style, {}
        if ses.started and SHOWS[ses.condition] == "random":     # C2: another word, same size and moment
            picked = self.random_words.pick(c.style)
            if picked is None:
                self.log(event="word", **info, repeats=repeats, shown=False, reason="c2_no_unsaid_word_left")
                return False
            word, style, other = picked
            extra = {"shown_word": word, "shown_style": style, "other_style": other}

        self.last_shown[c.key] = now
        self.screens.send({"word": word, "style": style, "size": size, "speaker": info["speaker"]})
        self.log(event="word", **info, repeats=repeats, size=size, shown=True, **extra)
        if extra:
            say(f"   -> {info['speaker']:<3} {word!r:<20} {style:<10} {size:>3}px   (C2 random"
                f"{', other style' if extra['other_style'] else ''}; said: {c.word!r} {c.style})")
            return True

        why = [f"claude: {c.explanation}" if c.source == "claude" else "",
               f"vader {c.valence:+.1f}" if c.valence is not None else "",
               f"nrc {'/'.join(c.emotions)}" if c.emotions else "",
               "custom" if c.source == "custom" else "",
               "negated" if c.negated else "", "intensified" if c.intensified else "",
               "to the other person" if c.addressed else "", f"said {repeats + 1}x" if repeats else ""]
        say(f"   -> {info['speaker']:<3} {c.word!r:<20} {c.style:<10} {size:>3}px   ({', '.join(x for x in why if x)})")
        return True

    # ---------------- overlays: survey QR code / card text (buttons on the listener page, /survey, /card) ------
    def set_overlay(self, mode: str | None) -> None:
        """Show `mode` ("survey", "card") instead of the words, or None = words again. Switching from one overlay to
        the other hides the first one: there is never more than one."""
        old = self.screens.overlay
        if mode not in OVERLAYS:
            mode = None
        if mode == old:
            return
        self.screens.set_overlay(mode)
        if old:
            self.log(event="command", cmd=old, show=False)
        if mode:
            self.log(event="command", cmd=mode, show=True)
            say(f"[cmd] {OVERLAYS[mode]} SHOWN on the screens (words paused)")
        else:
            say(f"[cmd] {OVERLAYS[old]} hidden" + (" - words are shown again" if not self.session.started else ""))

    def toggle_overlay(self, mode: str, show="toggle") -> None:
        on = self.screens.overlay == mode
        want = (not on) if show in (None, "toggle") else bool(show)
        self.set_overlay(mode if want else (None if on else self.screens.overlay))

    def on_command(self, msg: dict) -> None:
        """Commands from the control panel (the listener page)."""
        cmd = msg.get("cmd")
        if cmd == "overlay":
            mode = msg.get("mode")
            if msg.get("toggle") and mode == self.screens.overlay:
                mode = None
            self.set_overlay(mode)
        elif cmd in OVERLAYS:                                   # {"cmd": "survey", "show": true/false/"toggle"}
            self.toggle_overlay(cmd, msg.get("show", "toggle"))
        elif msg.get("cmd") == "clear":
            self.screens.send({"cmd": "clear"})
            self.log(event="command", cmd="clear", source="panel")
            say("[cmd] screens cleared")
        elif cmd == "session":
            self.session_command(msg)
        elif cmd == "screen_info":
            self.on_screen_info(msg)

    # ---------------- settings of the screens (size factor, real size, no-word zone, ...) -----------------------
    def on_screen_info(self, msg: dict) -> None:
        """A screen reports its settings when it connects and whenever they change (debug panel, window size)."""
        name, info = str(msg.get("screen") or "?")[:10], msg.get("settings")
        if not isinstance(info, dict) or self.screen_info.get(name) == info:
            return
        first = name not in self.screen_info
        self.screen_info[name] = info
        self.log(event="screen", screen=name, settings=info)
        if not first and self.session.phase in ("running", "paused"):
            say(f"[screens] NOTE: screen {name} changed its settings during condition {self.session.condition}"
                " (see the log)")

    # ---------------- bubble lifetime (session bar; the same on all screens, changed only between conditions) ---
    def set_lifetime(self, seconds, source: str) -> None:
        try:
            sec = max(0.0, min(600.0, float(seconds)))
        except (TypeError, ValueError):
            return
        if self.session.phase in ("running", "paused"):
            say("[lifetime] cannot be changed while a condition runs - it applies from the next Play")
            return
        if sec == self.lifetime:
            return
        self.lifetime = sec
        self.screens.send({"cmd": "lifetime", "seconds": sec, "from": "bridge"})
        self.log(event="lifetime", seconds=sec, source=source)
        say(f"[lifetime] bubbles disappear after {sec:g} s" if sec else "[lifetime] bubbles stay until pushed out")

    # ---------------- audio recording per condition (the listener records, the bridge says when) ----------------
    def send_record(self, cmd: dict, again: bool = False) -> None:
        if self.args.type:
            return                                     # test mode: no listener, nothing is recorded
        if not again:
            self.record_cmds = [] if cmd["action"] == "stop" else self.record_cmds + [cmd]
        self.send_listener({"cmd": "record", **cmd})

    def send_listener(self, msg: dict) -> None:
        """Commands to the listener go through ONE queue, so they arrive in the order they were given
        (separate connections could overtake each other: a 'pause' before its 'start')."""
        if self.args.type:
            return
        if self.to_listener is None:
            self.to_listener = asyncio.Queue()
            asyncio.get_running_loop().create_task(self._listener_sender())
        self.to_listener.put_nowait(msg)

    async def _listener_sender(self) -> None:
        while True:
            msg = await self.to_listener.get()
            what = msg.get("action") or msg.get("cmd")
            try:
                await ws_send(self.args.listener, msg)
            except (OSError, ConnectionError, asyncio.TimeoutError, EOFError) as e:
                say(f"[listener] WARNING: could not send '{what}' to the listener ({type(e).__name__}) - is it running?")
                self.log(event="record_error" if msg.get("cmd") == "record" else "listener_error",
                         action=what, error=f"{type(e).__name__}: {e}")

    # ---------------- study session: conditions C0 / C1 / C2 + timer (session bar on the listener page) ----------
    def send_session(self) -> None:
        self.screens.send_control(self.panel_state())

    def session_command(self, msg: dict) -> None:
        """{"cmd": "session", "action": ...} from the panel:
             set_order  {"order": ["C2", "C0", "C1"], "how": "manual"|"shuffle"}   only before the first Play
             set_id     {"session_id": "P07"}
             play       start the next condition (or continue a paused one)
             pause      stop the timer of the running condition (no words while paused)
             reset      back to "not started" (the order is kept)"""
        ses, action = self.session, msg.get("action")
        if action == "set_order":
            order = msg.get("order")
            if ses.started:
                say("[session] the order cannot be changed after the first Play (Reset first)")
            elif not isinstance(order, list) or sorted(order) != sorted(CONDITIONS):
                say(f"[session] invalid order {order!r}")
            elif order != ses.order:
                ses.order = list(order)
                how = msg.get("how") if msg.get("how") in ("manual", "shuffle") else "manual"
                self.log(event="session_order", order=ses.order, how=how, session_id=ses.session_id)
                say(f"[session] order ({how}): {' -> '.join(ses.order)}")
        elif action == "set_id":
            sid = str(msg.get("session_id") or "").strip()[:40]
            if sid != ses.session_id:
                ses.session_id = sid
                self.log(event="session_id", session_id=sid)
                say(f"[session] session / pair ID: {sid or '(none)'}")
        elif action == "play":
            self.session_play()
        elif action == "pause":
            self.session_pause()
        elif action == "reset":
            self.session_reset()
        elif action == "set_lifetime":
            self.set_lifetime(msg.get("seconds"), "panel")
        elif action == "new_session":
            self.new_session()
        self.send_session()                 # always: the panel shows what the bridge really has

    def session_play(self) -> None:
        ses = self.session
        if ses.phase == "paused":
            ses.phase = "running"
            ses.ends_at = time.monotonic() + ses.left
            ses.timer = asyncio.get_running_loop().call_later(ses.left, self.session_time_up)
            self.log(event="condition_resume", index=ses.index + 1, remaining=round(ses.left, 1))
            self.send_record({"action": "resume"})
            say(f"[session] {ses.condition} continues ({ses.left:.0f} s left)")
            return
        if ses.phase not in ("setup", "break"):
            return                          # running: a double click does nothing; finished: Reset first
        self.set_overlay(None)              # away with the QR code / card (logged before the condition starts) ...
        self.screens.send({"cmd": "clear"})  # ... and with the words of the condition before
        # Every condition starts fresh: words said before it (earlier condition, survey break) must not make the
        # bubbles of this one bigger (repeats) or hold them back (cooldown) - otherwise the ORDER would matter.
        self.mentions.clear()
        self.last_shown.clear()
        ses.index += 1
        ses.phase = "running"
        ses.ends_at = time.monotonic() + ses.duration
        ses.timer = asyncio.get_running_loop().call_later(ses.duration, self.session_time_up)
        cond = ses.condition
        rec_name = "-".join(x for x in (ses.session_id, str(ses.index + 1), cond) if x)   # P07-1-C2
        self.send_record({"action": "start", "name": rec_name,
                          "info": {"session_id": ses.session_id, "condition": cond, "index": ses.index + 1,
                                   "order": ses.order}})
        self.log(event="condition_start", condition=cond, name=CONDITIONS[cond], index=ses.index + 1,
                 of=len(ses.order), order=ses.order, session_id=ses.session_id, duration_s=ses.duration,
                 recording=rec_name, lifetime_s=self.lifetime, screens=self.screen_info or None,
                 **({"c2_seed": self.random_words.seed, "c2_other_style": self.args.c2_other_style}
                    if SHOWS[cond] == "random" else {}))
        say(f"[session] condition {ses.index + 1}/{len(ses.order)}: {cond} {CONDITIONS[cond]}"
            f" - {ses.duration / 60:g} min"
            + (f"  (random words, {self.args.c2_other_style:.0%} from another style)" if SHOWS[cond] == "random" else ""))

    def session_pause(self) -> None:
        ses = self.session
        if ses.phase != "running":
            return
        ses.left = ses.remaining()
        if ses.timer:
            ses.timer.cancel()
        ses.phase = "paused"
        self.log(event="condition_pause", index=ses.index + 1, remaining=round(ses.left, 1))
        self.send_record({"action": "pause"})
        say(f"[session] {ses.condition} PAUSED ({ses.left:.0f} s left) - no words until Play")

    def session_time_up(self) -> None:
        ses = self.session
        if ses.phase != "running":
            return
        cond = ses.condition
        self.log(event="condition_end", condition=cond, index=ses.index + 1, reason="time_up")
        self.send_record({"action": "stop"})
        ses.timer = None
        ses.phase = "finished" if ses.next_condition is None else "break"
        self.screens.send({"cmd": "clear"})
        self.set_overlay("survey")
        nxt = ses.next_condition
        say(f"[session] {cond} is over - survey QR code shown."
            + (f" Next: {nxt} {CONDITIONS[nxt]} (card, then Play)" if nxt else " That was the last condition."))
        if ses.phase == "finished":
            self.log(event="session_end", session_id=ses.session_id, order=ses.order)
        self.send_session()

    def session_reset(self) -> None:
        ses = self.session
        if not ses.started:
            return
        if ses.timer:
            ses.timer.cancel()
            ses.timer = None
        if ses.phase in ("running", "paused"):
            self.log(event="condition_end", condition=ses.condition, index=ses.index + 1, reason="reset",
                     remaining=round(ses.remaining(), 1))
            self.send_record({"action": "stop"})
        self.log(event="session_reset", session_id=ses.session_id, order=ses.order, started=ses.index + 1)
        ses.phase, ses.index = "setup", -1
        say("[session] reset - not started; the order can be changed again")

    def new_session(self) -> None:
        """Next pair without restarting: new log file, new transcript + audio folder in the listener, fresh state.
        Not while a condition runs (Reset first)."""
        ses = self.session
        if ses.phase in ("running", "paused"):
            say("[session] New session is not possible while a condition runs - wait for its end or Reset")
            return
        old = self.logfile
        if old:
            new = self.open_logfile()
            self.log(event="session_closed", session_id=ses.session_id, next_log=Path(new.name).name)
            old.close()
            self.logfile = new
        order = ses.order
        self.session = Session(self.args.condition_minutes * 60)
        self.session.order = order                       # keep the order; the experimenter sets the next one
        self.mentions.clear()
        self.last_shown.clear()
        self.utts.clear()
        self.history.clear()                             # Claude: no context from the previous pair
        self.random_words = self.new_random_words()       # C2: "said" starts empty again, new seed
        self.record_cmds = []
        self.set_overlay(None)
        self.screens.send({"cmd": "clear"})
        self.log_start()
        self.send_listener({"cmd": "new_session"})       # listener: new transcript + new audio folder
        say("=" * 70)
        say(f"[session] NEW SESSION" + (f" - log: {self.logfile.name}" if self.logfile else ""))
        say("=" * 70)

    def session_status(self) -> str:
        ses = self.session
        r = ses.remaining()
        where = {"setup": "not started", "finished": "finished",
                 "break": f"break after {ses.index + 1}/{len(ses.order)}, next {ses.next_condition}",
                 "running": f"{ses.condition} running ({ses.index + 1}/{len(ses.order)}), {int(r) // 60}:{int(r) % 60:02d} left",
                 "paused": f"{ses.condition} PAUSED ({ses.index + 1}/{len(ses.order)}), {int(r) // 60}:{int(r) % 60:02d} left"}
        return f"[session] {ses.session_id or '(no ID)'}  order {' -> '.join(ses.order)}  -  {where[ses.phase]}"

    # ---------------- console ----------------
    def on_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        if line.startswith("/"):
            cmd, *rest = line[1:].split()
            cmd = cmd.lower()
            if cmd == "clear":
                self.screens.send({"cmd": "clear"})
                self.log(event="command", cmd="clear")
                say("[cmd] screens cleared")
            elif cmd in ("pause", "resume"):
                self.paused = cmd == "pause"
                self.log(event="command", cmd=cmd)
                say("[cmd] paused: words are logged but not shown" if self.paused else "[cmd] resumed")
            elif cmd == "lifetime" and rest:
                self.set_lifetime(rest[0], "console")
                self.send_session()
            elif cmd in OVERLAYS:
                arg = (rest[0].lower() if rest else "toggle")
                self.toggle_overlay(cmd, {"on": True, "off": False}.get(arg, "toggle"))
            elif cmd == "play":
                self.session_command({"action": "play"})
            elif cmd == "status":
                say(self.session_status())
            elif cmd in ("quit", "exit", "q"):
                self.quit.set()
            else:
                say("commands: /clear  /pause  /resume  /lifetime <seconds>  /survey [on|off]  /card [on|off]"
                    "  /play  /status  /quit")
        elif self.args.type:
            m = re.match(r"^\s*([A-Za-z]\w{0,9})\s*:\s*(.+)$", line)
            speaker, text = (m.group(1).upper(), m.group(2)) if m else ("A", line)
            self.typed += 1
            say(f"{speaker}: {text}")
            self.on_event({"type": "final", "speaker": speaker, "utterance": f"typed-{self.typed}", "text": text})
        else:
            say("(commands: /clear  /pause  /resume  /lifetime <seconds>  /survey  /card  /play  /status  /quit)")

    async def listen(self) -> None:
        warned = False
        while not self.quit.is_set():
            try:
                async for msg in ws_client_messages(self.args.listener):
                    warned = False
                    try:
                        self.on_event(json.loads(msg))
                    except Exception as e:  # noqa: BLE001 - one bad event must not stop the bridge
                        say(f"[bridge] could not handle an event: {type(e).__name__}: {e}")
                say("[listener] disconnected")
            except (OSError, ConnectionError, EOFError, asyncio.TimeoutError) as e:
                if not warned:
                    say(f"[listener] not reachable at {self.args.listener} ({type(e).__name__}) - waiting for it ...")
                    warned = True
            await asyncio.sleep(1)


def stdin_worker(on_line) -> None:
    try:
        for line in sys.stdin:
            on_line(line.rstrip("\n"))
    except (OSError, ValueError):
        pass


def start_claude(args) -> ClaudeAnalyzer:
    key = load_key()
    if not key:
        sys.exit(missing_key_message())
    claude = ClaudeAnalyzer(key, args.claude_model, Path(args.claude_prompt), args.max_words, args.claude_timeout,
                            args.claude_url)
    say(f"[claude] testing {args.claude_model} ...")
    try:
        res = claude.ask([], "A", "thank you that was really helpful")
        say(f"[claude] ready: answer in {res['latency']} s  (prompt {claude.prompt_file.name}, version {claude.prompt_id})")
    except ClaudeError as e:
        if e.fatal:
            sys.exit(f"[claude] {e}\nCheck the key in {KEY_FILE}"
                     f" or ANTHROPIC_API_KEY, and the model name ({args.claude_model}).")
        say(f"[claude] WARNING: test request failed: {e}\n"
            "         Starting anyway; every sentence Claude does not answer is analysed with the lexicons.")
    return claude


async def run(args) -> None:
    analyzer = Analyzer.load(Path(args.custom), Path(args.nrc) if args.nrc else None, args.min_strength)
    claude = None
    if args.analyzer == "claude":
        if args.mode == "live":
            say("[claude] Claude analyses whole sentences, so words appear when a sentence is finished (--mode final).")
            args.mode = "final"
        claude = await asyncio.to_thread(start_claude, args)
    screens = Screens(Path(args.page))
    server = await asyncio.start_server(screens.handle, args.host, args.port)

    logfile = None if args.no_log else Bridge.open_logfile()
    bridge = Bridge(args, analyzer, screens, logfile, claude)
    bridge.log_start()

    loop = asyncio.get_running_loop()
    threading.Thread(target=stdin_worker, daemon=True,
                     args=(lambda line: loop.call_soon_threadsafe(bridge.on_line, line),)).start()

    host = "localhost" if args.host in ("127.0.0.1", "0.0.0.0") else args.host
    say("=" * 70)
    say(f" Screen behind A:  http://{host}:{args.port}/?ws=ws://{host}:{args.port}&speaker=A")
    say(f" Screen behind B:  http://{host}:{args.port}/?ws=ws://{host}:{args.port}&speaker=B")
    if claude:
        say(f" Words: Claude ({args.claude_model}), {args.context} earlier sentences as context;"
            f" lexicons if it does not answer within {args.claude_timeout:g} s")
    else:
        say(f" Words: VADER {len(analyzer.vader)} + NRC {len(analyzer.nrc)} + custom {len(analyzer.phrases)}"
            f"   mode: {args.mode}")
    if logfile:
        say(f" Log: {logfile.name}")
    say(f" Bubbles disappear after {bridge.lifetime:g} s (session bar of the listener page)" if bridge.lifetime
        else " Bubbles stay until pushed out (session bar of the listener page)")
    say(f" Conditions: {args.condition_minutes:g} min each - order + Play in the session bar of the listener page")
    say(f" C2 random words: {bridge.random_words.summary()}  ({args.c2_other_style:.0%} from another style)")
    say(" Commands: /clear  /pause  /resume  /lifetime <s>  /survey  /card  /play  /status  /quit")
    if args.type:
        say(" Test mode: type sentences like   a: you are so stupid")
    say("=" * 70)

    tasks = [] if args.type else [asyncio.create_task(bridge.listen())]
    try:
        await bridge.quit.wait()
    finally:
        for t in tasks:
            t.cancel()
        server.close()
        if claude:
            say(f"[claude] {claude.summary()}")
            bridge.log(event="claude_usage", requests=claude.requests, failures=claude.failures,
                       input_tokens=claude.tokens_in, output_tokens=claude.tokens_out, cost_usd_estimate=claude.cost())
        if bridge.session.phase in ("running", "paused"):
            bridge.log(event="condition_end", condition=bridge.session.condition, index=bridge.session.index + 1,
                       reason="bridge_stopped", remaining=round(bridge.session.remaining(), 1))
        bridge.log(event="stop")
        if bridge.logfile:
            bridge.logfile.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--listener", default="ws://localhost:8766", help="WebSocket address of the listener")
    ap.add_argument("--type", action="store_true", help="no listener: type sentences into the console")
    ap.add_argument("--mode", choices=["live", "final"], default="live",
                    help="live: show words while people are still speaking (default); final: only after each sentence")
    ap.add_argument("--host", default="127.0.0.1", help="0.0.0.0 if the displays run on another computer")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--page", default=str(DISPLAY_PAGE), help="the display page to serve")
    ap.add_argument("--custom", default=str(HERE / "custom_words.json"))
    ap.add_argument("--nrc", help="path to NRC-Emotion-Lexicon-Wordlevel-*.txt (default: found in lexicons/)")
    ap.add_argument("--download-nrc", action="store_true", help="download the NRC lexicon and exit")
    ap.add_argument("--min-strength", type=float, default=1.0, help="ignore lexicon words weaker than this (VADER 0..4)")
    ap.add_argument("--max-words", type=int, default=3, help="at most this many bubbles per sentence")
    ap.add_argument("--cooldown", type=float, default=5.0, help="seconds before the same word may appear again")
    ap.add_argument("--size-scale", type=float, default=1.0, help="multiply all bubble sizes (e.g. 1.5 for 4K)")
    ap.add_argument("--lookahead", type=int, default=2,
                    help="live mode: words to wait for after a word before showing it (to see 'not', 'you')")
    ap.add_argument("--min-word-conf", type=float, default=0.5,
                    help="don't show a word the recogniser was unsure about (0..1)")
    ap.add_argument("--no-log", action="store_true", help="don't write logs/session-*.jsonl")
    ap.add_argument("--lifetime", type=float, default=30.0,
                    help="seconds a bubble stays on the screens (0 = until pushed out); can be changed between"
                         " the conditions in the session bar")
    ap.add_argument("--random-words", default=str(RANDOM_WORDS), help="word pool for condition C2")
    ap.add_argument("--c2-other-style", type=float, default=0.1,
                    help="C2: probability that the random word comes from ANOTHER style than the real word (0..1)")
    ap.add_argument("--c2-seed", type=int, help="C2: random seed (default: new each run; it is logged)")
    ap.add_argument("--condition-minutes", type=float, default=5.0,
                    help="length of each study condition (C0 / C1 / C2); e.g. 0.2 to test")
    cl = ap.add_argument_group("Claude (--analyzer claude)")
    cl.add_argument("--analyzer", choices=["lexicon", "claude"], default="lexicon",
                    help="who chooses the words: the lexicons (offline, default) or Claude (online)")
    cl.add_argument("--claude-model", default=DEFAULT_MODEL, help=f"default {DEFAULT_MODEL}")
    cl.add_argument("--claude-prompt", default=str(HERE / "claude_prompt.md"), help="instructions for Claude")
    cl.add_argument("--claude-timeout", type=float, default=5.0,
                    help="seconds to wait for Claude; then the lexicons are used for that sentence")
    cl.add_argument("--context", type=int, default=6, help="earlier sentences sent along as context")
    cl.add_argument("--claude-url", default="https://api.anthropic.com/v1/messages", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.download_nrc:
        found = find_nrc()
        say(f"NRC lexicon already present: {found}") if found else download_nrc()
        return
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass
    say("bridge stopped")


if __name__ == "__main__":
    main()
