#!/usr/bin/env python3
"""
Listener - module 2 of Word Bubbles.

    microphones  ->  offline speech recognition (Vosk)  ->  JSON events

It only listens and transcribes. It knows nothing about bubbles, styles or screens.
Whoever wants the transcript connects to it (WebSocket) or reads its stdout (--json).

    python listener.py --list-devices                  which microphones exist
    python listener.py --mic A=1 --mic B=3 --meter     check levels / crosstalk, no recognition
    python listener.py --mic A=1 --mic B=3             listen and transcribe
    python listener.py --file A=a.wav --file B=b.wav   transcribe recordings instead of mics

Live view for the experimenter:   http://localhost:8766
Event stream for other programs:  ws://localhost:8766          (format: see README.md)
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import datetime as dt
import hashlib
import json
import math
import queue
import sys
import threading
import time
import wave
from array import array
from pathlib import Path

SCHEMA_VERSION = 1
HERE = Path(__file__).resolve().parent
BLOCK_S = 0.1                      # audio is processed in 100 ms blocks
DEFAULT_MODEL = "vosk-model-en-us-0.22-lgraph"
NOISE_WORDS = {"the", "a", "huh", "uh", "um", "hmm", "mm", "ah", "oh", "eh", "her", "and"}
SILENCE_DB = -90.0

json_mode = False                  # --json: events go to stdout, human-readable text to stderr
meter_mode = False                 # --meter: a level line is redrawn in place, keep messages off it


def say(msg: str) -> None:
    if meter_mode:
        msg = "\r\033[K" + msg
    print(msg, file=sys.stderr if json_mode or meter_mode else sys.stdout, flush=True)


def block_db(block: bytes) -> float:
    a = array("h")
    a.frombytes(block)
    if not a:
        return SILENCE_DB
    rms = math.sqrt(sum(x * x for x in a) / len(a))
    return max(SILENCE_DB, 20 * math.log10(rms / 32768)) if rms > 0 else SILENCE_DB


# ============================================================================
#  Loudness history of every channel, used to tell who really spoke
# ============================================================================
class Levels:
    def __init__(self):
        self.lock = threading.Lock()
        self.data: dict[str, collections.deque] = {}

    def register(self, speaker: str) -> None:
        with self.lock:
            self.data.setdefault(speaker, collections.deque(maxlen=int(180 / BLOCK_S)))  # last 3 min

    def add(self, speaker: str, t: float, db: float) -> None:
        with self.lock:
            self.data[speaker].append((t, db))

    def mean_db(self, speaker: str, t0: float, t1: float) -> float | None:
        """Average loudness (power average, in dB) of one channel between two wall-clock times."""
        with self.lock:
            vals = [db for t, db in self.data.get(speaker, ()) if t0 <= t <= t1]
        if not vals:
            return None
        return 10 * math.log10(sum(10 ** (v / 10) for v in vals) / len(vals))

    def speech_levels(self, speaker: str, names: list[str], t0: float, t1: float) -> dict[str, float]:
        """Loudness of every channel during the moments `speaker` was actually talking (their loudest 40 %)."""
        with self.lock:
            own = [(t, db) for t, db in self.data[speaker] if t0 <= t <= t1]
            others = {n: [(t, db) for t, db in self.data[n] if t0 - 0.2 <= t <= t1 + 0.2] for n in names}
        if not own:
            return {n: SILENCE_DB for n in names}
        threshold = sorted(db for _, db in own)[int(len(own) * 0.6)]
        times = [t for t, db in own if db >= threshold]

        def pmean(vals):
            return 10 * math.log10(sum(10 ** (v / 10) for v in vals) / len(vals)) if vals else SILENCE_DB

        out = {}
        for n in names:
            series = others[n]
            vals = [min(series, key=lambda p: abs(p[0] - t))[1] for t in times] if series else []
            out[n] = round(pmean(vals), 1)
        return out

    def recent(self, window: float = 0.25) -> dict[str, float]:
        now = time.time()
        out = {}
        with self.lock:
            for s, d in self.data.items():
                vals = [db for t, db in list(d)[-10:] if now - t <= window + 0.3]
                out[s] = round(max(vals), 1) if vals else SILENCE_DB
        return out

    def speakers(self) -> list[str]:
        with self.lock:
            return list(self.data)


# ============================================================================
#  Audio sources: a live microphone or a WAV file. Both yield 16-bit mono blocks.
# ============================================================================
class MicSource:
    kind = "mic"

    def __init__(self, device):
        self.device = device
        self.label = str(device)
        self.rate = 0
        self.t0 = 0.0             # wall-clock time of the first sample
        self.overflows = 0

    def blocks(self, stop: threading.Event):
        import sounddevice as sd

        info = sd.query_devices(self.device, "input")
        self.label = info["name"]
        try:  # 16 kHz is what the model wants; use it if the device supports it
            sd.check_input_settings(device=self.device, samplerate=16000, channels=1, dtype="int16")
            self.rate = 16000
        except Exception:
            self.rate = int(info["default_samplerate"])

        q: queue.Queue = queue.Queue(maxsize=int(30 / BLOCK_S))
        first = []

        def callback(indata, frames, t, status):
            if not first:
                first.append(time.time() - frames / self.rate)
            if status.input_overflow:
                self.overflows += 1
            try:
                q.put_nowait(bytes(indata))
            except queue.Full:
                self.overflows += 1

        with sd.RawInputStream(samplerate=self.rate, blocksize=int(self.rate * BLOCK_S),
                               device=self.device, channels=1, dtype="int16", callback=callback):
            while not stop.is_set():
                try:
                    block = q.get(timeout=3)
                except queue.Empty:
                    raise RuntimeError("no audio from the microphone for 3 s (unplugged?)") from None
                self.t0 = first[0]
                yield block


class FileClock:
    """Keeps several files in step, so every channel can compare its loudness with the others (crosstalk)."""

    def __init__(self):
        self.cond = threading.Condition()
        self.pos: dict[str, float] = {}
        self.finished: set[str] = set()

    def join(self, name: str) -> None:
        with self.cond:
            self.pos[name] = 0.0

    def advance(self, name: str, pos: float, stop: threading.Event) -> None:
        with self.cond:
            self.pos[name] = pos
            self.cond.notify_all()
            while not stop.is_set() and any(p < pos - BLOCK_S for n, p in self.pos.items()
                                             if n != name and n not in self.finished):
                self.cond.wait(0.5)

    def finish(self, name: str) -> None:
        with self.cond:
            self.finished.add(name)
            self.cond.notify_all()


class FileSource:
    kind = "file"

    def __init__(self, path: str, t0: float, realtime: bool, clock: FileClock, name: str):
        self.path = Path(path)
        self.label = self.path.name
        self.t0 = t0              # all files share one start time, so they stay aligned
        self.realtime = realtime
        self.rate = 0
        self.overflows = 0
        self.clock, self.name = clock, name
        clock.join(name)

    def blocks(self, stop: threading.Event):
        try:
            with wave.open(str(self.path), "rb") as w:
                if w.getsampwidth() != 2 or w.getcomptype() != "NONE":
                    raise ValueError(f"{self.path.name}: needs a 16-bit PCM WAV file")
                ch, self.rate = w.getnchannels(), w.getframerate()
                n = int(self.rate * BLOCK_S)
                started, i = time.monotonic(), 0
                while not stop.is_set():
                    data = w.readframes(n)
                    if not data:
                        return
                    if ch > 1:  # use the first channel
                        a = array("h")
                        a.frombytes(data)
                        data = a[0::ch].tobytes()
                    i += 1
                    self.clock.advance(self.name, i * BLOCK_S, stop)
                    if self.realtime:
                        delay = started + i * BLOCK_S - time.monotonic()
                        if delay > 0:
                            time.sleep(delay)
                    yield data
        finally:
            self.clock.finish(self.name)


# ============================================================================
#  One channel = one speaker = one audio source + its own recognizer, in its own thread
# ============================================================================
class Channel(threading.Thread):
    def __init__(self, name, source, model, cfg, emit, levels: Levels, stop: threading.Event, record_dir):
        super().__init__(daemon=True, name=f"channel-{name}")
        self.name_, self.source, self.model, self.cfg = name, source, model, cfg
        self.emit, self.levels, self.stop, self.record_dir = emit, levels, stop, record_dir
        self.offset = getattr(cfg, "offsets", {}).get(name, 0.0)   # calibration correction, dB
        self.n_utt = 0
        self.utt: dict | None = None
        self.done = False
        levels.register(name)

    # -------------------------------------------------------------- lifecycle
    def run(self):
        backoff = 1.0
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                self._run_once()
                if self.source.kind == "file" or self.stop.is_set():
                    break
            except Exception as e:  # noqa: BLE001 - a broken mic must never kill the listener
                self._status("error", f"{type(e).__name__}: {e}")
                if self.source.kind == "file":
                    break
                if time.monotonic() - started > 15:
                    backoff = 1.0
                self._status("reconnecting", f"retry in {backoff:.0f} s")
                if self.stop.wait(backoff):
                    break
                backoff = min(backoff * 2, 10)
        self._status("stopped")
        self.done = True

    def _status(self, state: str, message: str = "") -> None:
        self.emit({"type": "status", "speaker": self.name_, "state": state, "message": message,
                   "source": self.source.kind, "device": self.source.label, "sample_rate": self.source.rate,
                   "overflows": self.source.overflows, "time": round(time.time(), 3)})

    def _make_recognizer(self, rate):
        from vosk import KaldiRecognizer

        rec = KaldiRecognizer(self.model, rate)
        rec.SetWords(True)
        if hasattr(rec, "SetPartialWords"):
            rec.SetPartialWords(True)
        if hasattr(rec, "SetEndpointerDelays"):  # newer Vosk builds only
            try:
                rec.SetEndpointerDelays(5.0, self.cfg.end_silence, self.cfg.max_utterance)
            except Exception:  # noqa: BLE001
                pass
        return rec

    def _open_recording(self, rate):
        if not self.record_dir:
            return None
        self.record_dir.mkdir(parents=True, exist_ok=True)
        path, k = self.record_dir / f"{self.name_}.wav", 1
        while path.exists():
            k += 1
            path = self.record_dir / f"{self.name_}-part{k}.wav"
        w = wave.open(str(path), "wb")
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        say(f"[{self.name_}] recording to {path}")
        return w

    def _run_once(self):
        rec = recording = None
        samples, t = 0, time.time()
        self.utt = None
        try:
            for block in self.source.blocks(self.stop):
                if samples == 0:
                    self._status("listening")
                    recording = self._open_recording(self.source.rate)
                    if self.model is not None:
                        rec = self._make_recognizer(self.source.rate)
                samples += len(block) // 2
                t = self.source.t0 + samples / self.source.rate
                self.levels.add(self.name_, t, block_db(block) + self.offset)
                if recording:
                    recording.writeframes(block)
                if rec is None:
                    continue
                if rec.AcceptWaveform(block):
                    self._final(json.loads(rec.Result()), t)
                else:
                    self._partial(json.loads(rec.PartialResult()), t)
                    if self.utt and t - self.utt["start"] > self.cfg.max_utterance:
                        self._final(json.loads(rec.FinalResult()), t, forced=True)
            if rec is not None:  # end of file or shutting down: flush the last words
                self._final(json.loads(rec.FinalResult()), t)
        finally:
            if recording:
                recording.close()

    # -------------------------------------------------------------- recognition results
    def _new_utterance(self, start: float) -> dict:
        self.n_utt += 1
        return {"id": f"{self.name_}-{self.n_utt}", "start": start, "words": [], "text": "", "emitted": False}

    def _partial(self, res: dict, t: float) -> None:
        text = res.get("partial", "").strip()
        if not text:
            return
        if self.utt is None:
            pw = res.get("partial_result") or []
            start = self.source.t0 + pw[0]["start"] if pw and "start" in pw[0] else t - 0.5
            self.utt = self._new_utterance(min(start, t))
        u = self.utt
        if text == u["text"]:
            return
        words = text.split()
        same = 0
        for a, b in zip(u["words"], words):
            if a != b:
                break
            same += 1
        u["words"], u["text"] = words, text
        if self._crosstalk(u["start"] - 0.2, t)[0] and self.cfg.drop_crosstalk:
            return
        u["emitted"] = True
        self.emit({"type": "partial", "speaker": self.name_, "utterance": u["id"], "text": text,
                   "words": words, "stable": min(same, len(words) - 1), "time": round(t, 3)})

    def _final(self, res: dict, t: float, forced: bool = False) -> None:
        u, self.utt = self.utt, None
        text = res.get("text", "").strip()
        if not text:
            if u and u["emitted"]:  # partials were shown, but nothing real came out: tell consumers
                self.emit({"type": "rejected", "speaker": self.name_, "utterance": u["id"], "text": u["text"],
                           "reason": "empty", "time": round(t, 3)})
            return
        u = u or self._new_utterance(t - 1.0)

        words = []
        for w in res.get("result") or []:
            words.append({"word": w["word"], "start": round(self.source.t0 + w["start"], 3),
                          "end": round(self.source.t0 + w["end"], 3), "conf": round(float(w.get("conf", 1.0)), 3)})
        if words and self.source.t0 - 1 <= words[0]["start"] <= t + 1:
            start, end = words[0]["start"], words[-1]["end"]
        else:  # timestamps missing or implausible: use our own clock
            start, end = u["start"], t
        conf = sum(w["conf"] for w in words) / len(words) if words else 1.0

        crosstalk, own_db, others = self._crosstalk(start - 0.1, end + 0.1)
        reason = None
        if crosstalk and self.cfg.drop_crosstalk:
            reason = "crosstalk"
        elif conf < self.cfg.min_confidence:
            reason = "low_confidence"
        elif len(text.split()) == 1 and text in NOISE_WORDS:
            reason = "noise"

        ev = {"type": "rejected" if reason else "final", "speaker": self.name_, "utterance": u["id"],
              "text": text, "start": round(start, 3), "end": round(end, 3), "duration": round(end - start, 3),
              "confidence": round(conf, 3), "words": words, "level_db": own_db, "forced": forced,
              "time": round(t, 3)}
        if reason:
            ev["reason"] = reason
        elif crosstalk:
            ev["crosstalk"] = True
        if others:
            ev["other_levels_db"] = others
        self.emit(ev)

    def _crosstalk(self, t0: float, t1: float):
        """Was this really said into *our* mic? If another mic was clearly louder, it is the other person."""
        own = self.levels.mean_db(self.name_, t0, t1)
        others = {}
        for s in self.levels.speakers():
            if s != self.name_:
                v = self.levels.mean_db(s, t0, t1)
                if v is not None:
                    others[s] = round(v, 1)
        if own is None or not others:
            return False, (round(own, 1) if own is not None else None), others
        return any(v > own + self.cfg.crosstalk_margin for v in others.values()), round(own, 1), others


# ============================================================================
#  Output hub: WebSocket clients, live monitor page, stdout, JSONL transcript
# ============================================================================
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class Hub:
    def __init__(self, args, session: str, levels: Levels, transcript: Path | None):
        self.args, self.session, self.levels = args, session, levels
        self.clients: set[asyncio.StreamWriter] = set()
        self.channels: dict[str, dict] = {}
        self.seq = 0
        self.started = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        self.file = open(transcript, "a", encoding="utf-8") if transcript else None
        self.transcript = transcript

    def hello(self) -> dict:
        return {"type": "hello", "schema": SCHEMA_VERSION, "session": self.session, "started": self.started,
                "model": self.args.model or self.args.model_name, "channels": list(self.channels.values())}

    def publish(self, ev: dict) -> None:
        self.seq += 1
        ev["seq"] = self.seq
        kind = ev["type"]
        if kind == "status":
            self.channels[ev["speaker"]] = {k: ev[k] for k in ("speaker", "source", "device", "sample_rate", "state")}
        if self.file and (kind != "partial" or self.args.log_partials):
            self.file.write(json.dumps(ev, ensure_ascii=False) + "\n")
            self.file.flush()
        if json_mode:
            print(json.dumps(ev, ensure_ascii=False), flush=True)
        self._print(ev)
        self.broadcast(ev)

    def _print(self, ev: dict) -> None:
        kind = ev["type"]
        clock = dt.datetime.fromtimestamp(ev.get("start", ev.get("time", time.time()))).strftime("%H:%M:%S")
        if kind == "final":
            low = [w["word"] for w in ev["words"] if w["conf"] < 0.6]
            extra = f"conf {ev['confidence']:.2f}" + (f", unsure: {' '.join(low)}" if low else "")
            extra += ", crosstalk?" if ev.get("crosstalk") else ""
            extra += ", cut at max length" if ev["forced"] else ""
            say(f"{clock}  {ev['speaker']:<3} {ev['text']}   ({extra})")
        elif kind == "rejected":
            say(f"{clock}  {ev['speaker']:<3} [ignored: {ev['reason']}] {ev['text']}")
        elif kind == "partial" and self.args.show_partials:
            say(f"{clock}  {ev['speaker']:<3} ... {ev['text']}")
        elif kind == "status":
            msg = f" - {ev['message']}" if ev["message"] else ""
            rate = f" @ {ev['sample_rate']} Hz" if ev["sample_rate"] else ""
            say(f"[{ev['speaker']}] {ev['state']}: {ev['device']}{rate}{msg}")

    # ---------------- networking (standard library only) ----------------
    def broadcast(self, ev: dict) -> None:
        if not self.clients:
            return
        frame = self._frame(0x1, json.dumps(ev, ensure_ascii=False).encode("utf-8"))
        for w in list(self.clients):
            try:
                w.write(frame)
            except Exception:  # noqa: BLE001
                self.clients.discard(w)

    @staticmethod
    def _frame(opcode: int, payload: bytes) -> bytes:
        n = len(payload)
        if n < 126:
            head = bytes([0x80 | opcode, n])
        elif n < 65536:
            head = bytes([0x80 | opcode, 126]) + n.to_bytes(2, "big")
        else:
            head = bytes([0x80 | opcode, 127]) + n.to_bytes(8, "big")
        return head + payload

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        except Exception:  # noqa: BLE001
            writer.close()
            return
        lines = request.decode("latin-1").split("\r\n")
        headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:]) if v}
        key = headers.get("sec-websocket-key")
        if not key:  # plain browser visit -> live monitor page
            body = MONITOR_HTML.encode("utf-8")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nCache-Control: no-store\r\n"
                         b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)
            try:
                await writer.drain()
            finally:
                writer.close()
            return
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        writer.write(self._frame(0x1, json.dumps(self.hello(), ensure_ascii=False).encode("utf-8")))
        await writer.drain()
        self.clients.add(writer)
        try:
            while True:  # ignore what clients send, except close / ping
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
                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    writer.write(self._frame(0xA, payload))
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self.clients.discard(writer)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def level_loop(self, meter: bool) -> None:
        while True:
            await asyncio.sleep(0.1 if meter else 0.2)
            lv = self.levels.recent()
            if self.clients:
                self.broadcast({"type": "level", "time": round(time.time(), 3), "levels": lv})
            if meter:
                sys.stderr.write("\r" + format_levels(lv) + "  ")
                sys.stderr.flush()


MONITOR_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Listener monitor</title>
<style>
  :root { --bg:#0f1115; --panel:#14171d; --line:#232833; --text:#e6e8ec; --dim:#8b93a5; --faint:#5f6778;
          --ok:#2a9d8f; --warn:#e9c46a; --bad:#e76f51; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif; }
  header { height:44px; padding:0 16px; display:flex; gap:18px; align-items:center; border-bottom:1px solid var(--line);
           color:var(--dim); font-size:13px; }
  header b { color:var(--text); font-size:14px; }
  #conn::before { content:"●"; margin-right:6px; color:var(--bad); }
  #conn.on::before { color:var(--ok); }
  #cols { display:grid; grid-template-columns:repeat(auto-fit,minmax(300px,1fr)); gap:1px; background:var(--line);
          height:calc(100vh - 44px); }
  .col { background:var(--bg); display:flex; flex-direction:column; min-height:0; }
  .head { padding:12px 16px; display:flex; align-items:center; gap:12px; background:var(--panel); border-bottom:1px solid var(--line); }
  .name { font-weight:700; font-size:20px; min-width:28px; }
  .state { font-size:12px; color:var(--dim); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; max-width:40%; }
  .state.bad { color:var(--bad); }
  .meter { flex:1; height:8px; background:#1d212a; border-radius:4px; overflow:hidden; }
  .meter i { display:block; height:100%; width:0; background:var(--ok); transition:width .12s linear; }
  .meter i.hot { background:var(--bad); }
  .db { width:62px; text-align:right; font-variant-numeric:tabular-nums; color:var(--dim); font-size:12px; }
  .log { flex:1; overflow-y:auto; padding:8px 16px 24px; }
  .u { padding:5px 0; border-bottom:1px solid #171a21; }
  .t { color:var(--faint); font-size:12px; margin-right:10px; font-variant-numeric:tabular-nums; }
  .u.partial .txt { color:var(--dim); font-style:italic; }
  .u.rejected .txt { color:var(--faint); text-decoration:line-through; }
  .why { font-size:11px; margin-left:8px; color:var(--bad); }
  .meta { font-size:11px; margin-left:8px; color:var(--faint); }
  .low { color:var(--warn); }
  .empty { color:var(--faint); padding:40px 16px; }
</style></head>
<body>
<header><b>Listener</b><span id="conn">connecting</span><span id="sess"></span><span id="model"></span></header>
<div id="cols"><div class="empty">Waiting for the listener…</div></div>
<script>
(() => {
  const cols = {}, utts = {};
  const $ = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const clock = t => new Date(t * 1000).toLocaleTimeString([], { hour12: false });

  function col(name) {
    if (cols[name]) return cols[name];
    const box = document.getElementById('cols');
    box.querySelector('.empty')?.remove();
    const c = $('div', 'col'), head = $('div', 'head'), meter = $('div', 'meter'), bar = $('i');
    meter.append(bar);
    const state = $('span', 'state', ''), db = $('span', 'db', '–'), log = $('div', 'log');
    head.append($('span', 'name', name), meter, db, state);
    c.append(head, log);
    box.append(c);
    return cols[name] = { bar, db, state, log };
  }

  function render(ev) {
    const c = col(ev.speaker);
    const stick = c.log.scrollHeight - c.log.scrollTop - c.log.clientHeight < 60;
    let row = utts[ev.utterance];
    if (!row) { row = utts[ev.utterance] = $('div', 'u'); c.log.append(row); }
    row.className = 'u ' + ev.type;
    row.replaceChildren($('span', 't', clock(ev.start ?? ev.time)));
    const txt = $('span', 'txt');
    if (ev.type === 'final' && ev.words?.length) {
      ev.words.forEach((w, i) => {
        if (i) txt.append(' ');
        txt.append(w.conf < 0.6 ? $('span', 'low', w.word) : w.word);
      });
    } else txt.textContent = ev.text;
    row.append(txt);
    if (ev.type === 'final') row.append($('span', 'meta', (ev.confidence * 100).toFixed(0) + '%' + (ev.crosstalk ? ' · crosstalk?' : '')));
    if (ev.type === 'rejected') row.append($('span', 'why', ev.reason));
    if (stick) c.log.scrollTop = c.log.scrollHeight;
  }

  function connect() {
    const ws = new WebSocket(`ws://${location.host}`);
    const conn = document.getElementById('conn');
    ws.onopen = () => { conn.textContent = 'connected'; conn.className = 'on'; };
    ws.onclose = () => { conn.textContent = 'disconnected – retrying'; conn.className = ''; setTimeout(connect, 1500); };
    ws.onmessage = m => {
      const ev = JSON.parse(m.data);
      if (ev.type === 'hello') {
        document.getElementById('sess').textContent = 'session ' + ev.session;
        document.getElementById('model').textContent = ev.model || '';
        ev.channels.forEach(ch => { const c = col(ch.speaker); c.state.textContent = ch.state + ' · ' + ch.device; });
      } else if (ev.type === 'level') {
        for (const [s, db] of Object.entries(ev.levels)) {
          const c = col(s), pct = Math.max(0, Math.min(100, (db + 60) / 60 * 100));
          c.bar.style.width = pct + '%'; c.bar.classList.toggle('hot', db > -6);
          c.db.textContent = db <= -89 ? '–' : db.toFixed(0) + ' dB';
        }
      } else if (ev.type === 'status') {
        const c = col(ev.speaker);
        c.state.textContent = ev.state + ' · ' + ev.device + (ev.message ? ' · ' + ev.message : '');
        c.state.classList.toggle('bad', ev.state === 'error' || ev.state === 'reconnecting');
      } else if (ev.utterance) render(ev);
    };
  }
  connect();
})();
</script>
</body></html>
"""


# ============================================================================
def load_model(args):
    try:
        from vosk import Model, SetLogLevel
    except ImportError:
        sys.exit("Speech recognition needs:  pip install vosk sounddevice")
    SetLogLevel(-1)
    if args.model:
        say(f"[model] loading {args.model} ...")
        model = Model(model_path=args.model)
    else:
        say(f"[model] loading {args.model_name} (downloaded once into ~/.cache/vosk) ...")
        model = Model(model_name=args.model_name)
    say("[model] ready")
    return model


def parse_specs(specs: list[str], what: str):
    out, names = [], set()
    for i, spec in enumerate(specs):
        name, sep, value = spec.partition("=")
        if not sep:
            name, value = ("AB"[i] if i < 2 else f"S{i + 1}"), spec
        name = name.strip().upper()
        if not name or name in names:
            sys.exit(f"{what} {spec!r}: every speaker needs a unique name, e.g. A=1")
        names.add(name)
        value = value.strip()
        if what == "--mic" and value.lower() == "default":
            value = None                      # the system's default microphone
        elif what == "--mic" and value.isdigit():
            value = int(value)
        out.append((name, value))
    return out


def parse_offsets(specs: list[str]) -> dict[str, float]:
    out = {}
    for spec in specs:
        name, sep, value = spec.partition("=")
        try:
            out[name.strip().upper()] = float(value)
        except ValueError:
            sys.exit(f"--offset {spec!r}: use NAME=dB, e.g. --offset B=+6.5")
    return out


def format_levels(lv: dict[str, float]) -> str:
    parts = []
    loudest = max(lv, key=lv.get) if lv else None
    for s, db in lv.items():
        n = int(max(0, min(30, (db + 60) / 2)))
        mark = "*" if s == loudest and db > -45 else " "
        parts.append(f"{s}{mark}[{'#' * n}{'.' * (30 - n)}] {db:6.1f} dB")
    return "   ".join(parts)


def calibrate(args) -> None:
    """Each person speaks for a few seconds. From how loud they are on *every* mic, a level offset is computed
    that lets the crosstalk filter tell the two people apart even with very different microphones
    (e.g. a laptop's built-in mic and Bluetooth headphones)."""
    specs = parse_specs(args.mic, "--mic")
    if len(specs) != 2:
        sys.exit("--calibrate needs exactly two --mic")
    args.offsets = {}
    levels, stop, problems = Levels(), threading.Event(), []

    def emit(ev):
        if ev["type"] == "status" and ev["state"] == "error":
            problems.append(f"{ev['speaker']}: {ev['message']}")
            say(f"[{ev['speaker']}] ERROR {ev['message']}")

    channels = [Channel(n, MicSource(d), None, args, emit, levels, stop, None) for n, d in specs]
    for ch in channels:
        ch.start()
    time.sleep(1.5)
    if problems:
        stop.set()
        sys.exit("A microphone could not be opened - check the device numbers (--list-devices).")

    names = [n for n, _ in specs]
    results: dict[str, dict[str, float]] = {}
    for who, ch in zip(names, channels):
        say(f"\n>>> Person {who} ({ch.source.label}): press Enter, then talk normally for {args.calibrate_seconds:.0f} s."
            f"\n    The other person stays quiet. (Count, describe the room, anything.)")
        try:
            input()
        except EOFError:
            stop.set()
            sys.exit("calibration cancelled")
        t0 = time.time()
        while time.time() - t0 < args.calibrate_seconds:
            left = args.calibrate_seconds - (time.time() - t0)
            sys.stderr.write(f"\r  {left:4.1f} s  " + format_levels(levels.recent()) + "  ")
            sys.stderr.flush()
            time.sleep(0.1)
        sys.stderr.write("\n")
        time.sleep(0.4)  # last blocks
        results[who] = levels.speech_levels(who, names, t0, time.time())
        say("    measured: " + ", ".join(f"mic {m} {v:.1f} dB" for m, v in results[who].items()))
    stop.set()

    a, b = names
    d_a = results[a][a] - results[a][b]        # how much louder A's mic is than B's while A speaks
    d_b = results[b][b] - results[b][a]
    offset_b = round((d_a - d_b) / 2, 1)       # added to mic B's levels so both sides are equally safe
    headroom = round((d_a + d_b) / 2, 1)       # after the offset: own mic louder by this much, for both people
    margin = round(max(1.0, min(6.0, headroom / 2)), 1)
    quality = "good" if headroom >= 10 else "ok" if headroom >= 5 else "poor"

    say(f"\nResult: after correcting mic {b} by {offset_b:+.1f} dB, each person is {headroom:.1f} dB louder"
        f" on their own mic than on the other one  ->  {quality.upper()}")
    for who in names:
        if results[who][who] < -55:
            say(f"  ! Person {who} is very quiet on their own mic ({results[who][who]:.0f} dB): wrong device, muted, or too far away?")
    if quality == "poor":
        say("  ! The two mics hear both people almost equally. Put each mic closer to its own person"
            " (headset / lavalier), or further apart. Otherwise words may be assigned to the wrong person.")
    result = {"type": "calibration", "offsets": {a: 0.0, b: offset_b}, "crosstalk_margin": margin,
              "headroom_db": headroom, "quality": quality, "levels": results}
    if json_mode:
        print(json.dumps(result), flush=True)
    else:
        say(f"\nUse:  --offset {b}={offset_b:+.1f} --crosstalk-margin {margin}")


def list_devices() -> None:
    try:
        import sounddevice as sd
    except ImportError:
        sys.exit("pip install sounddevice")
    default_in = sd.default.device[0]
    print("Input devices (use the number with --mic A=<number>):\n")
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0:
            api = sd.query_hostapis(d["hostapi"])["name"]
            mark = "*" if i == default_in else " "
            print(f" {mark}{i:>3}  {d['name']}   [{api}, {int(d['default_samplerate'])} Hz]")
    print("\n * = system default.  On Windows the same mic appears once per audio API; any of them works,"
          "\n     'Windows WASAPI' usually has the lowest latency.")


async def run(args) -> None:
    session = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    levels = Levels()
    transcript = None
    if not args.no_save and not args.meter:
        (HERE / "transcripts").mkdir(exist_ok=True)
        transcript = HERE / "transcripts" / f"{session}.jsonl"
    hub = Hub(args, session, levels, transcript)
    loop = asyncio.get_running_loop()
    server = await asyncio.start_server(hub.handle, args.host, args.port)

    model = None if args.meter else load_model(args)
    record_dir = (HERE / "recordings" / session) if args.record else None
    stop = threading.Event()
    emit = lambda ev: loop.call_soon_threadsafe(hub.publish, ev)  # noqa: E731  (threads -> event loop)

    channels = []
    t0, clock = time.time(), FileClock()
    for name, dev in parse_specs(args.mic, "--mic"):
        channels.append(Channel(name, MicSource(dev), model, args, emit, levels, stop, record_dir))
    for name, path in parse_specs(args.file, "--file"):
        if not Path(path).is_file():
            sys.exit(f"--file {name}={path}: file not found")
        channels.append(Channel(name, FileSource(path, t0, not args.fast, clock, name), model, args, emit,
                                levels, stop, record_dir))

    host = "localhost" if args.host in ("127.0.0.1", "0.0.0.0") else args.host
    say("=" * 66)
    say(f" Live view:      http://{host}:{args.port}")
    say(f" Event stream:   ws://{host}:{args.port}")
    if transcript:
        say(f" Transcript:     {transcript}")
    if record_dir:
        say(f" Recordings:     {record_dir}")
    say(" Meter mode: speak into each mic - '*' marks the loudest channel." if args.meter else " Ctrl+C to stop")
    say("=" * 66)
    hub.publish({"type": "session", "session": session, "started": hub.started,
                 "model": None if args.meter else (args.model or args.model_name),
                 "settings": {k: getattr(args, k) for k in ("min_confidence", "crosstalk_margin", "drop_crosstalk",
                                                             "max_utterance", "end_silence")}})
    for ch in channels:
        ch.start()

    level_task = asyncio.create_task(hub.level_loop(args.meter))
    try:
        while True:
            await asyncio.sleep(0.2)
            if args.file and not args.mic and all(ch.done for ch in channels):
                await asyncio.sleep(0.3)  # let the last events go out
                break
    finally:
        stop.set()
        for ch in channels:
            ch.join(timeout=3)
        await asyncio.sleep(0.1)          # deliver events queued by the threads
        level_task.cancel()
        server.close()
        if hub.file:
            hub.file.close()
        if args.meter:
            sys.stderr.write("\n")


def main() -> None:
    global json_mode, meter_mode
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_argument_group("audio input")
    src.add_argument("--mic", action="append", default=[], metavar="NAME=DEVICE",
                     help="microphone number (or part of its name) from --list-devices; one per speaker")
    src.add_argument("--file", action="append", default=[], metavar="NAME=FILE.wav",
                     help="transcribe a 16-bit WAV file instead of a microphone")
    src.add_argument("--fast", action="store_true", help="with --file: process as fast as possible, not in real time")
    src.add_argument("--list-devices", action="store_true", help="list microphones and exit")
    src.add_argument("--meter", action="store_true", help="only show input levels (setup check), no recognition")
    src.add_argument("--calibrate", action="store_true",
                     help="two mics: measure each person on both mics and suggest --offset / --crosstalk-margin")
    src.add_argument("--calibrate-seconds", type=float, default=6.0, help=argparse.SUPPRESS)
    src.add_argument("--offset", action="append", default=[], metavar="NAME=dB",
                     help="level correction for one mic, from --calibrate (e.g. B=+6.5)")

    rec = ap.add_argument_group("recognition")
    rec.add_argument("--model", help="path to an unzipped Vosk model folder")
    rec.add_argument("--model-name", default=DEFAULT_MODEL,
                     help=f"Vosk model to download automatically (default {DEFAULT_MODEL})")
    rec.add_argument("--min-confidence", type=float, default=0.45,
                     help="ignore utterances whose average word confidence is below this (0..1)")
    rec.add_argument("--crosstalk-margin", type=float, default=3.0,
                     help="dB: an utterance is the other person's if their mic was louder by more than this")
    rec.add_argument("--keep-crosstalk", dest="drop_crosstalk", action="store_false",
                     help="don't drop crosstalk, only mark it with \"crosstalk\": true")
    rec.add_argument("--max-utterance", type=float, default=15.0, help="seconds; longer speech is cut into pieces")
    rec.add_argument("--end-silence", type=float, default=0.6,
                     help="seconds of silence that end an utterance (only on Vosk builds that support it)")

    out = ap.add_argument_group("output")
    out.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to allow other computers to connect")
    out.add_argument("--port", type=int, default=8766)
    out.add_argument("--json", action="store_true", help="print events as JSON lines to stdout (for piping)")
    out.add_argument("--show-partials", action="store_true", help="also print words while they are being spoken")
    out.add_argument("--log-partials", action="store_true", help="also save partial results in the transcript")
    out.add_argument("--record", action="store_true", help="save each microphone as a WAV file in recordings/")
    out.add_argument("--no-save", action="store_true", help="don't write transcripts/<session>.jsonl")
    args = ap.parse_args()

    if args.list_devices:
        list_devices()
        return
    if not args.mic and not args.file:
        ap.error("give at least one --mic (see --list-devices) or --file")
    json_mode, meter_mode = args.json, args.meter
    args.offsets = parse_offsets(args.offset)
    if args.calibrate:
        try:
            calibrate(args)
        except KeyboardInterrupt:
            sys.exit("calibration cancelled")
        return
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass
    say("stopped")


if __name__ == "__main__":
    main()
