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

Console commands while running:  /clear  /pause  /resume  /lifetime <seconds>  /quit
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
import re
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from analyzer import Analyzer, Candidate, download_nrc, find_nrc, tokenize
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


class Screens:
    """HTTP + WebSocket server for the display pages (module 1)."""

    def __init__(self, page: Path):
        self.page = page
        self.clients: set[asyncio.StreamWriter] = set()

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
            if path in ("/", "/index.html", "/interface.html") and self.page.exists():
                body, ctype, status = self.page.read_bytes(), "text/html; charset=utf-8", "200 OK"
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
        self.clients.add(writer)
        say(f"[screens] display connected ({len(self.clients)} open)")
        try:
            while True:
                opcode, payload = await ws_read(reader)
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    writer.write(ws_frame(0xA, payload))
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self.clients.discard(writer)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
            say(f"[screens] display disconnected ({len(self.clients)} open)")

    def send(self, obj: dict) -> None:
        frame = ws_frame(0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))
        for w in list(self.clients):
            try:
                w.write(frame)
            except Exception:  # noqa: BLE001
                self.clients.discard(w)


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

    def log(self, **rec) -> None:
        if self.logfile:
            self.logfile.write(json.dumps({"time": dt.datetime.now().isoformat(timespec="milliseconds"), **rec},
                                          ensure_ascii=False) + "\n")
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
        elif kind == "partial" and self.args.mode == "live":
            toks = tokenize(" ".join(ev.get("words", [])[:ev.get("stable", 0)]))
            self.process(ev, toks, None, complete=False)
        elif kind == "final":
            toks, confs = [], []
            for w in ev.get("words") or []:
                for t in tokenize(w["word"]):
                    toks.append(t)
                    confs.append(w.get("conf", 1.0))
            if not toks:
                toks, confs = tokenize(ev.get("text", "")), None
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

        self.last_shown[c.key] = now
        self.screens.send({"word": c.word, "style": c.style, "size": size, "speaker": info["speaker"]})
        self.log(event="word", **info, repeats=repeats, size=size, shown=True)

        why = [f"claude: {c.explanation}" if c.source == "claude" else "",
               f"vader {c.valence:+.1f}" if c.valence is not None else "",
               f"nrc {'/'.join(c.emotions)}" if c.emotions else "",
               "custom" if c.source == "custom" else "",
               "negated" if c.negated else "", "intensified" if c.intensified else "",
               "to the other person" if c.addressed else "", f"said {repeats + 1}x" if repeats else ""]
        say(f"   -> {info['speaker']:<3} {c.word!r:<20} {c.style:<10} {size:>3}px   ({', '.join(x for x in why if x)})")
        return True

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
                self.screens.send({"cmd": "lifetime", "seconds": float(rest[0])})
                self.log(event="command", cmd="lifetime", seconds=float(rest[0]))
                say(f"[cmd] bubbles disappear after {rest[0]} s (0 = never)")
            elif cmd in ("quit", "exit", "q"):
                self.quit.set()
            else:
                say("commands: /clear  /pause  /resume  /lifetime <seconds>  /quit")
        elif self.args.type:
            m = re.match(r"^\s*([A-Za-z]\w{0,9})\s*:\s*(.+)$", line)
            speaker, text = (m.group(1).upper(), m.group(2)) if m else ("A", line)
            self.typed += 1
            say(f"{speaker}: {text}")
            self.on_event({"type": "final", "speaker": speaker, "utterance": f"typed-{self.typed}", "text": text})
        else:
            say("(commands: /clear  /pause  /resume  /lifetime <seconds>  /quit)")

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

    logfile = None
    if not args.no_log:
        (HERE / "logs").mkdir(exist_ok=True)
        logfile = open(HERE / "logs" / f"session-{dt.datetime.now():%Y%m%d-%H%M%S}.jsonl", "a", encoding="utf-8")
    bridge = Bridge(args, analyzer, screens, logfile, claude)
    bridge.log(event="start", mode=args.mode, listener=None if args.type else args.listener,
               analyzer=args.analyzer, claude_model=args.claude_model if claude else None,
               claude_prompt=str(claude.prompt_file) if claude else None,
               claude_prompt_version=claude.prompt_id if claude else None,
               custom_words=str(analyzer.custom_path), vader_words=len(analyzer.vader), nrc_words=len(analyzer.nrc),
               settings={k: getattr(args, k) for k in ("min_strength", "max_words", "cooldown", "size_scale",
                                                        "lookahead", "min_word_conf", "context",
                                                        "claude_timeout")})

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
    say(" Commands: /clear  /pause  /resume  /lifetime <s>  /quit")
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
        bridge.log(event="stop")
        if logfile:
            logfile.close()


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
