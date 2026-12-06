#!/usr/bin/env python3
"""
Listener - module 2 of Word Bubbles.

    microphones  ->  offline speech recognition (Vosk)  ->  JSON events

It only listens and transcribes. It knows nothing about bubbles, styles or screens.
Whoever wants the transcript connects to it (WebSocket) or reads its stdout (--json).

    python listener.py --list-devices                  which microphones exist
    python listener.py --mic A=1 --mic B=3 --meter     check levels / crosstalk, no recognition
    python listener.py --mic A=1 --mic B=3             listen and transcribe
    python listener.py --mic A=5:L --mic B=5:R         one stereo receiver (DJI Mic Mini 2, mode S): left = A, right = B
    python listener.py --file A=a.wav --file B=b.wav   transcribe recordings instead of mics
    python report.py transcripts/<session>.jsonl       check a session afterwards (lost audio, delays, ...)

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
import re
import sys
import threading
import time
import wave
from array import array
from pathlib import Path

SCHEMA_VERSION = 1                 # events only got new fields / types since version 1, nothing was removed
HERE = Path(__file__).resolve().parent
BLOCK_S = 0.1                      # audio is processed in 100 ms blocks
DEFAULT_MODEL = "vosk-model-en-us-0.22-lgraph"
NOISE_WORDS = {"the", "a", "huh", "uh", "um", "hmm", "mm", "ah", "oh", "eh", "her", "and"}
SILENCE_DB = -90.0
MIN_SPEECH_DB = -70.0              # quieter than this is never speech, however quiet the room
QUEUE_S = 5.0                      # audio waiting for the recogniser; if it falls further behind, the oldest is dropped
KEEP_AFTER_DROP_S = 1.0            # ... all but the newest second: one clean cut instead of many small holes
PARTIAL_MAX_BACKLOG_S = 0.5        # behind real time by more than this: skip the live preview, catch up first
MAX_OVERRUN_S = 3.0                # a too long utterance is cut at the next pause, at the latest this much later
SHORT_UTTERANCE_WORDS = 2          # --min-confidence only rejects utterances this short
MIN_WORD_WINDOW_S = 0.12           # crosstalk check of a very short word looks at least at this much audio
STATS_EVERY_S = 10.0
# Windows lists the default microphone a second time under these names. Using one of them for person A and the
# real device for person B means BOTH channels record the SAME microphone.
ALIAS_DEVICE = re.compile(r"sound ?mapper|primary sound capture|prim(ä|ae)rer soundaufnahme", re.IGNORECASE)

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


def power_mean(vals) -> float | None:
    """Average of dB values as a power average (one loud block counts more than several quiet ones)."""
    vals = list(vals)
    if not vals:
        return None
    return 10 * math.log10(sum(10 ** (v / 10) for v in vals) / len(vals))


def is_alias_device(name: str) -> bool:
    return bool(ALIAS_DEVICE.search(name or ""))


# ============================================================================
#  Loudness history of every channel, used to tell who really spoke
# ============================================================================
class Levels:
    """One value per 100 ms block and channel, for the last 3 minutes: (time of the block's middle, dB after the
    calibration offset, raw dB). Written by the channel threads; read for crosstalk decisions and level meters."""

    def __init__(self):
        self.cond = threading.Condition()
        self.data: dict[str, collections.deque] = {}
        self.active: set[str] = set()          # channels currently delivering audio

    def register(self, speaker: str) -> None:
        with self.cond:
            self.data.setdefault(speaker, collections.deque(maxlen=int(180 / BLOCK_S)))

    def add(self, speaker: str, t: float, db: float, raw: float) -> None:
        with self.cond:
            self.data[speaker].append((t, db, raw))
            self.active.add(speaker)
            self.cond.notify_all()

    def close(self, speaker: str) -> None:
        """The channel stopped (unplugged, file ended): nobody should wait for its audio."""
        with self.cond:
            self.active.discard(speaker)
            self.cond.notify_all()

    def _latest(self, speaker: str) -> float | None:
        d = self.data.get(speaker)
        return d[-1][0] if d else None

    def wait_for_others(self, speaker: str, t: float, timeout: float) -> None:
        """Wait (at most `timeout` s) until every other running channel has delivered audio up to time t,
        so a crosstalk decision compares the same moments on all microphones."""
        def ready():
            return all((self._latest(s) or 0) >= t for s in self.active if s != speaker)
        with self.cond:
            self.cond.wait_for(ready, timeout)

    def _values(self, speaker: str, t0: float, t1: float, idx: int) -> list[float]:
        out = []
        for item in reversed(self.data.get(speaker, ())):   # newest first: words are recent, so this stops early
            if item[0] < t0:
                break
            if item[0] <= t1:
                out.append(item[idx])
        return out

    def mean_db(self, speaker: str, t0: float, t1: float) -> float | None:
        """Average loudness (calibrated, power average) of one channel between two wall-clock times."""
        with self.cond:
            vals = self._values(speaker, t0, t1, 1)
        return power_mean(vals)

    def speech_levels(self, speaker: str, names: list[str], t0: float, t1: float) -> dict[str, float]:
        """Loudness of every channel during the moments `speaker` was actually talking (their loudest 40 %)."""
        with self.cond:
            own = [(t, db) for t, db, _ in self.data[speaker] if t0 <= t <= t1]
            others = {n: [(t, db) for t, db, _ in self.data[n] if t0 - 0.2 <= t <= t1 + 0.2] for n in names}
        if not own:
            return {n: SILENCE_DB for n in names}
        threshold = sorted(db for _, db in own)[int(len(own) * 0.6)]
        times = [t for t, db in own if db >= threshold]
        out = {}
        for n in names:
            series = others[n]
            vals = [min(series, key=lambda p: abs(p[0] - t))[1] for t in times] if series else []
            out[n] = round(power_mean(vals) or SILENCE_DB, 1)
        return out

    def recent(self, window: float = 0.25) -> dict[str, float]:
        now = time.time()
        out = {}
        with self.cond:
            for s, d in self.data.items():
                vals = []
                for t, db, _ in reversed(d):
                    if len(vals) >= 10 or now - t > window + 0.3:
                        break
                    vals.append(db)
                out[s] = round(max(vals), 1) if vals else SILENCE_DB
        return out

    def speakers(self) -> list[str]:
        with self.cond:
            return list(self.data)

    def louder_elsewhere(self, speaker: str, t: float, db: float, margin: float) -> bool:
        """Is another microphone clearly louder right now (= the other person is talking, we only hear them)?"""
        with self.cond:
            for s, d in self.data.items():
                if s == speaker or not d:
                    continue
                for ot, odb, _ in reversed(d):          # the other channel's block closest to time t
                    if ot <= t + BLOCK_S / 2:
                        if ot >= t - 2.5 * BLOCK_S and odb > db + margin:
                            return True
                        break
        return False

    def same_mic_pairs(self, window: float = 20.0) -> list[tuple[str, str]]:
        """Pairs of channels whose raw loudness was practically identical second by second while there was sound:
        then both record the same microphone (e.g. 'Microsoft Sound Mapper' + the real device)."""
        with self.cond:
            snap = {s: list(d)[-int(window / BLOCK_S):] for s, d in self.data.items()}
        seconds = {}
        for s, items in snap.items():
            bins = collections.defaultdict(list)
            for t, _, raw in items:
                bins[int(t)].append(raw)
            seconds[s] = {k: power_mean(v) for k, v in bins.items() if len(v) >= 5}
        names, out = sorted(seconds), []
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                common = [k for k in seconds[a] if k in seconds[b] and max(seconds[a][k], seconds[b][k]) > -55]
                if len(common) < 8:
                    continue
                same = sum(abs(seconds[a][k] - seconds[b][k]) < 1.0 for k in common)
                if same / len(common) >= 0.8:
                    out.append((a, b))
        return out


class Vad:
    """Is a 100 ms block speech? It must be clearly louder than the channel's own background noise
    (the 20th percentile of the last 20 s). Used to end utterances quickly after a pause."""

    def __init__(self, margin_db: float):
        self.margin = margin_db
        self.hist: collections.deque = collections.deque(maxlen=int(20 / BLOCK_S))
        self.floor = SILENCE_DB

    def __call__(self, raw_db: float) -> bool | None:
        self.hist.append(raw_db)
        if len(self.hist) < 50 or len(self.hist) % 5 == 0:   # recompute twice per second
            s = sorted(self.hist)
            self.floor = s[len(s) // 5]
        if self.margin <= 0:
            return None                                       # switched off: "don't know"
        return raw_db > max(self.floor + self.margin, MIN_SPEECH_DB)


# ============================================================================
#  Audio sources: a live microphone, one channel of a stereo receiver, or a WAV file.
#  All yield (16-bit mono block, index of its first sample). The index counts ALL audio the device delivered,
#  so blocks that had to be dropped show up as a jump and the clock stays right.
# ============================================================================
CHANNEL_NAMES = {"L": 0, "LEFT": 0, "R": 1, "RIGHT": 1}


def channel_name(ch: int) -> str:
    return {0: "left", 1: "right"}.get(ch, f"channel {ch + 1}")


def drop_oldest_put(q: queue.Queue, item) -> None:
    """Put a block into a full-or-not queue. If the recogniser is QUEUE_S behind real time, drop the OLDEST audio in
    one piece (keeping the newest second): words on the screen 5 s late are useless, and one cut damages fewer
    utterances than many small holes."""
    while True:
        try:
            q.put_nowait(item)
            return
        except queue.Full:
            try:
                while q.qsize() > KEEP_AFTER_DROP_S / BLOCK_S:
                    q.get_nowait()
            except queue.Empty:
                pass



def rel_path(path: Path | None) -> str | None:
    """Path as the team sees it in the project folder, e.g. listener/recordings/20261206-160012."""
    if path is None:
        return None
    try:
        return path.resolve().relative_to(HERE.parent).as_posix()
    except ValueError:
        return str(path)


class Recorder:
    """Saves one person's microphone as WAV WITHOUT gaps.

    It is fed directly by the sound card callback, i.e. BEFORE the recogniser's queue - that queue drops audio when
    the computer is too slow (words on the screen 5 s late are useless), the recording must not. Writing happens in
    its own thread; the callback only puts the block into a queue. Commands go through the same queue, so a
    recording starts / stops exactly at the block where the command arrived.

    mode "always":     one file from start to stop of the program: A.wav
    mode "conditions": only between start() and stop() - the bridge sends them when a study condition begins and
                       ends (Play / time is up). One file per condition and person: P07-1-C2-A.wav.
                       pause() / resume() leave the paused time out of the file.

    Next to every WAV: a .json with the "segments" of the file - each segment is a stretch of continuous audio with
    the wall-clock time of its first sample (a new segment after a pause or a receiver dropout).
    The WAV header is updated with every block, so the file is usable even if the program is killed."""

    CLOCK_WINDOW_S = 30.0      # start time of a segment = least delayed block of its first 30 s
    SAVE_EVERY_S = 10.0        # the .json is rewritten this often

    def __init__(self, folder: Path, speaker: str, emit, always: bool):
        self.folder, self.speaker, self.emit, self.always = folder, speaker, emit, always
        self.q: queue.Queue = queue.Queue()               # unbounded: writing a WAV is much faster than real time
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"record-{speaker}")
        self.thread.start()

    # ---- from the audio source (sound card thread / channel thread)
    def open(self, rate: int, device: str) -> None:
        self.q.put(("open", rate, device))

    def write(self, data: bytes, arrived: float) -> None:
        self.q.put(("data", data, arrived))

    def close(self) -> None:
        """The stream stopped (dropout, end): the file stays open, the next audio starts a new segment."""
        self.q.put(("close",))

    # ---- from the experimenter (bridge -> listener), mode "conditions"
    def start(self, name: str, info: dict) -> None:
        self.q.put(("start", name, info))

    def pause(self) -> None:
        self.q.put(("pause",))

    def resume(self) -> None:
        self.q.put(("resume",))

    def stop(self) -> None:
        self.q.put(("stop",))

    def set_folder(self, folder: Path) -> None:
        """New session: next files go into another folder (closes the current file first)."""
        self.q.put(("folder", folder))

    def finish(self, timeout: float = 5.0) -> None:
        """Program end: write what is left and close the file."""
        self.q.put(("quit",))
        self.thread.join(timeout)

    # ---- the writer thread
    def _run(self) -> None:
        rate, device = 0, ""
        armed, name, info = self.always, None, {}
        w = meta = seg = None
        frames, t_saved = 0, 0.0

        def finalize():
            nonlocal w, meta, seg
            if w is not None:
                w.close()
                self._save(meta, frames, done=True)
                say(f"[{self.speaker}] recording {meta['file']} closed ({frames / meta['sample_rate'] / 60:.1f} min)")
            w = meta = seg = None

        while True:
            item = self.q.get()
            kind = item[0]
            if kind == "open":
                _, new_rate, device = item
                if w is not None and new_rate != rate:
                    finalize()                       # other sample rate: cannot continue in the same WAV
                rate, seg = new_rate, None
            elif kind == "close":
                seg = None
            elif kind == "start":
                finalize()
                _, name, info = item
                armed = True
            elif kind == "pause":
                armed, seg = False, None
                if w is not None:
                    self._save(meta, frames, done=False)
            elif kind == "resume":
                armed = self.always or name is not None
            elif kind == "stop":
                finalize()
                armed, name, info = self.always, None, {}
            elif kind == "folder":
                finalize()
                self.folder = item[1]
                armed, name, info = self.always, None, {}
            elif kind == "quit":
                finalize()
                return
            elif kind == "data" and armed and rate:
                _, data, arrived = item
                if w is None:
                    w, meta = self._new_file(rate, device, name, info)
                    frames, t_saved = 0, 0.0
                    if w is None:                    # could not create the file
                        armed = False
                        continue
                if seg is None:
                    seg = {"wav_from_s": round(frames / rate, 3), "started_unix": None, "_t_first": arrived,
                           "_frames": 0}
                    meta["segments"].append(seg)
                n = len(data) // 2
                frames += n
                seg["_frames"] += n
                est = arrived - seg["_frames"] / rate       # when the segment's first sample was recorded
                if seg["started_unix"] is None or (arrived - seg["_t_first"] < self.CLOCK_WINDOW_S
                                                   and est < seg["started_unix"]):
                    seg["started_unix"] = est
                w.writeframes(data)
                if seg["_frames"] == n or arrived - t_saved >= self.SAVE_EVERY_S:
                    t_saved = arrived
                    self._save(meta, frames, done=False)

    def _new_file(self, rate: int, device: str, name: str | None, info: dict):
        base = f"{name}-{self.speaker}" if name else self.speaker
        stem, k = base, 1
        while (self.folder / f"{stem}.wav").exists():         # never overwrite a recording
            k += 1
            stem = f"{base}-part{k}" if not name else f"{base}-take{k}"
        path = self.folder / f"{stem}.wav"
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            w = wave.open(str(path), "wb")
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
        except OSError as e:
            say(f"[{self.speaker}] RECORDING FAILED: {e}")
            self.emit({"type": "warning", "code": "recording_failed", "speaker": self.speaker,
                       "message": f"Audio of {self.speaker} is NOT recorded: {e}", "time": round(time.time(), 3)})
            return None, None
        meta = {"speaker": self.speaker, "file": path.name, "name": name, **(info or {}), "device": device,
                "sample_rate": rate, "channels": 1, "sample_width_bytes": 2, "segments": [],
                "_json": self.folder / f"{stem}.json"}
        say(f"[{self.speaker}] recording to {path}")
        self.emit({"type": "recording", "speaker": self.speaker, "file": path.name, "name": name,
                   "time": round(time.time(), 3)})
        return w, meta

    def _save(self, meta: dict, frames: int, done: bool) -> None:
        rate = meta["sample_rate"]
        segs = []
        for i, s in enumerate(meta["segments"]):
            nxt = meta["segments"][i + 1]["wav_from_s"] if i + 1 < len(meta["segments"]) else frames / rate
            start = s["started_unix"]
            segs.append({"wav_from_s": s["wav_from_s"], "duration_s": round(nxt - s["wav_from_s"], 2),
                         "started_unix": round(start, 3) if start else None,
                         "started": (dt.datetime.fromtimestamp(start).astimezone().isoformat(timespec="milliseconds")
                                     if start else None)})
        rec = {k: v for k, v in meta.items() if not k.startswith("_") and k != "segments"}
        first = segs[0] if segs else {}
        rec.update(started_unix=first.get("started_unix"), started=first.get("started"), frames=frames,
                   duration_s=round(frames / rate, 2), segments=segs, complete=done)
        try:
            meta["_json"].write_text(json.dumps(rec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError:
            pass


def attach_recorder(source, recorder: "Recorder") -> None:
    """Give a microphone source its recorder (SplitMicSource: the shared stereo device records each channel)."""
    if isinstance(source, SplitMicSource):
        source.shared.recorders[source.channel] = recorder
    else:
        source.recorder = recorder


class MicSource:
    kind = "mic"

    def __init__(self, device):
        self.device = device
        self.label = str(device)
        self.rate = 0
        self.t0 = 0.0              # wall-clock time of sample 0
        self.overflows = 0         # the sound driver itself reported lost input
        self._q: queue.Queue | None = None
        self._est: collections.deque = collections.deque(maxlen=int(30 / BLOCK_S))
        self._lock = threading.Lock()
        self.recorder: Recorder | None = None

    def backlog(self) -> float:
        """Seconds of audio waiting for the recogniser (about 0 = keeping up with real time)."""
        q = self._q
        return q.qsize() * BLOCK_S if q is not None else 0.0

    def blocks(self, stop: threading.Event):
        import sounddevice as sd

        info = sd.query_devices(self.device, "input")
        self.label = info["name"]
        try:  # 16 kHz is what the model wants; use it if the device supports it
            sd.check_input_settings(device=self.device, samplerate=16000, channels=1, dtype="int16")
            self.rate = 16000
        except Exception:
            self.rate = int(info["default_samplerate"])

        q: queue.Queue = queue.Queue(maxsize=int(QUEUE_S / BLOCK_S))
        self._q = q
        with self._lock:
            self._est.clear()
        pos = [0]

        rec = self.recorder

        def callback(indata, frames, t, status):
            if status.input_overflow:
                self.overflows += 1
            start = pos[0]
            pos[0] += frames
            now = time.time()
            with self._lock:  # when sample 0 must have been recorded, judging by this block's arrival
                self._est.append(now - pos[0] / self.rate)
            data = bytes(indata)
            if rec is not None:
                rec.write(data, now)           # the recording gets EVERY block, even if recognition falls behind
            drop_oldest_put(q, (data, start))

        if rec is not None:
            rec.open(self.rate, self.label)
        try:
            with sd.RawInputStream(samplerate=self.rate, blocksize=int(self.rate * BLOCK_S),
                                   device=self.device, channels=1, dtype="int16", callback=callback):
                n = 0
                while not stop.is_set():
                    try:
                        block, start = q.get(timeout=3)
                    except queue.Empty:
                        raise RuntimeError("no audio from the microphone for 3 s (unplugged?)") from None
                    if n % 10 == 0:
                        # The least delayed block gives the best estimate of when sample 0 was recorded.
                        # Re-estimated over the last 30 s, so the clock follows the sound card's own clock
                        # (two devices drift apart by up to ~0.5 s in 10 minutes otherwise).
                        with self._lock:
                            self.t0 = min(self._est)
                    n += 1
                    yield block, start
        finally:
            self._q = None
            if rec is not None:
                rec.close()


class SharedInput:
    """One device that carries SEVERAL people, e.g. the receiver of the DJI Mic Mini 2 in Stereo mode: transmitter 1
    on the left channel, transmitter 2 on the right. The device is opened ONCE with all its channels and every
    channel goes to its own speaker (SplitMicSource). One stream = one clock for both people (the crosstalk filter
    compares exactly the same moments) and the device is never opened twice."""

    _registry: dict = {}
    _registry_lock = threading.Lock()

    @classmethod
    def for_device(cls, device) -> "SharedInput":
        with cls._registry_lock:
            if device not in cls._registry:
                cls._registry[device] = cls(device)
            return cls._registry[device]

    def __init__(self, device):
        self.device = device
        self.label = str(device)
        self.rate = 0
        self.nch = 0
        self.overflows = 0
        self.generation = 0        # +1 every time the stream is closed; blocks of an old stream are not used
        self.queues: dict[int, queue.Queue] = {}
        self.recorders: dict[int, Recorder] = {}   # channel -> recorder (with --record)
        self._lock = threading.Lock()          # open / close / users. NEVER taken in the audio callback:
        self._est_lock = threading.Lock()      # stream.stop() waits for the callback, that would deadlock
        self._est: collections.deque = collections.deque(maxlen=int(30 / BLOCK_S))
        self._users = 0
        self._stream = None
        self._pos = 0

    def register(self, ch: int) -> None:
        self.queues.setdefault(ch, queue.Queue(maxsize=int(QUEUE_S / BLOCK_S)))

    def clock(self) -> float:
        """Wall-clock time of the stream's sample 0 (least delayed block of the last 30 s, see MicSource)."""
        with self._est_lock:
            return min(self._est) if self._est else time.time()

    def _open(self) -> None:
        import sounddevice as sd

        info = sd.query_devices(self.device, "input")
        self.label = info["name"]
        need = max(self.queues) + 1
        if info["max_input_channels"] < need:
            raise RuntimeError(
                f"'{info['name']}' delivers {info['max_input_channels']} channel(s), but {channel_name(need - 1)} "
                f"is needed. A wireless receiver must be in STEREO mode (DJI: mode 'S'), and the computer must "
                f"use it as a stereo device")
        self.nch = need
        try:
            sd.check_input_settings(device=self.device, samplerate=16000, channels=self.nch, dtype="int16")
            self.rate = 16000
        except Exception:
            self.rate = int(info["default_samplerate"])
        self._pos = 0
        with self._est_lock:
            self._est.clear()
        nch, queues, gen, recorders = self.nch, dict(self.queues), self.generation, dict(self.recorders)

        def callback(indata, frames, t, status):
            if status.input_overflow:
                self.overflows += 1
            start = self._pos
            self._pos += frames
            now = time.time()
            with self._est_lock:
                self._est.append(now - self._pos / self.rate)
            a = array("h")
            a.frombytes(bytes(indata))
            for ch, q in queues.items():                # interleaved L R L R ... -> one mono block per channel
                mono = a[ch::nch].tobytes()
                if ch in recorders:
                    recorders[ch].write(mono, now)      # every block, even if recognition falls behind
                drop_oldest_put(q, (mono, start, gen))

        for ch, rec in recorders.items():
            rec.open(self.rate, f"{self.label} [{channel_name(ch)}]")

        stream = sd.RawInputStream(samplerate=self.rate, blocksize=int(self.rate * BLOCK_S), device=self.device,
                                   channels=self.nch, dtype="int16", callback=callback)
        stream.start()
        self._stream = stream

    def _close(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:  # noqa: BLE001 - an unplugged device may fail to close; it is gone anyway
                pass
            self._stream = None
            for rec in self.recorders.values():
                rec.close()                             # after a dropout the next part gets its own start time
        self.generation += 1

    def acquire(self, ch: int) -> int:
        """Start using channel `ch`; opens the device if nobody uses it yet. Returns the stream's generation."""
        with self._lock:
            if self._stream is None:
                self._open()
            self._users += 1
            q = self.queues[ch]
            try:
                while True:                              # leftovers from an earlier attempt
                    q.get_nowait()
            except queue.Empty:
                pass
            return self.generation

    def release(self) -> None:
        with self._lock:
            self._users -= 1
            if self._users <= 0:
                self._users = 0
                self._close()

    def failed(self, generation: int) -> None:
        """A speaker got no audio for 3 s: close the stream, so the next acquire() opens the device again
        (the other speaker notices the new generation and reconnects too)."""
        with self._lock:
            if generation == self.generation:
                self._close()


class SplitMicSource:
    """One channel of a SharedInput: the same interface as MicSource."""
    kind = "mic"

    def __init__(self, device, channel: int):
        self.shared = SharedInput.for_device(device)
        self.channel = channel
        self.shared.register(channel)
        self.label = f"{device} [{channel_name(channel)}]"
        self.rate = 0
        self.t0 = 0.0

    @property
    def overflows(self) -> int:
        return self.shared.overflows

    def backlog(self) -> float:
        return self.shared.queues[self.channel].qsize() * BLOCK_S

    def blocks(self, stop: threading.Event):
        gen = self.shared.acquire(self.channel)
        self.rate = self.shared.rate
        self.label = f"{self.shared.label} [{channel_name(self.channel)}]"
        q = self.shared.queues[self.channel]
        base, n = None, 0
        try:
            while not stop.is_set():
                try:
                    block, start, g = q.get(timeout=3)
                except queue.Empty:
                    self.shared.failed(gen)
                    raise RuntimeError("no audio from the receiver for 3 s (unplugged / switched off?)") from None
                if g != gen:
                    raise RuntimeError("the receiver was opened again after a dropout")
                if base is None:
                    base = start            # this speaker's sample 0 (the stream may have run before)
                if n % 10 == 0:
                    self.t0 = self.shared.clock() + base / self.rate
                n += 1
                yield block, start - base
        finally:
            self.shared.release()


def make_mic_source(value):
    """value from parse_specs('--mic'): (device, channel or None)."""
    device, channel = value
    return MicSource(device) if channel is None else SplitMicSource(device, channel)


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

    def backlog(self) -> float:
        return 0.0

    def blocks(self, stop: threading.Event):
        try:
            with wave.open(str(self.path), "rb") as w:
                if w.getsampwidth() != 2 or w.getcomptype() != "NONE":
                    raise ValueError(f"{self.path.name}: needs a 16-bit PCM WAV file")
                ch, self.rate = w.getnchannels(), w.getframerate()
                n = int(self.rate * BLOCK_S)
                started, i, frame = time.monotonic(), 0, 0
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
                    yield data, frame
                    frame += len(data) // 2
        finally:
            self.clock.finish(self.name)


# ============================================================================
#  One channel = one speaker = one audio source + its own recognizer, in its own thread
# ============================================================================
class Channel(threading.Thread):
    def __init__(self, name, source, model, cfg, emit, levels: Levels, stop: threading.Event):
        super().__init__(daemon=True, name=f"channel-{name}")
        self.name_, self.source, self.model, self.cfg = name, source, model, cfg
        self.emit, self.levels, self.stop = emit, levels, stop
        self.offset = getattr(cfg, "offsets", {}).get(name, 0.0)   # calibration correction, dB
        self.vad = Vad(getattr(cfg, "vad_margin", 8.0))
        self.n_utt = 0
        self.utt: dict | None = None
        self.done = False
        self.lost_s = 0.0          # audio that could not be recognised because the computer was too slow (total)
        self._stats_at = time.time()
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
                   "overflows": self.source.overflows, "lost_audio_s": round(self.lost_s, 1),
                   "time": round(time.time(), 3)})

    def _make_recognizer(self, rate):
        from vosk import KaldiRecognizer

        rec = KaldiRecognizer(self.model, rate)
        rec.SetWords(True)
        if hasattr(rec, "SetPartialWords"):
            rec.SetPartialWords(True)
        if hasattr(rec, "SetEndpointerDelays"):  # newer Vosk builds only; the listener's own pause detection
            try:                                  # (Vad) does the same job on every build
                rec.SetEndpointerDelays(5.0, self.cfg.end_silence, self.cfg.max_utterance)
            except Exception:  # noqa: BLE001
                pass
        return rec

    def _run_once(self):
        src = self.source
        rec = None
        started = False
        t = time.time()
        self.utt = None
        self.speech_start = self.last_speech = None   # set by the pause detector (Vad)
        self.next_frame = 0                           # index of the next sample we expect from the source
        self.fed = 0                                  # samples given to the recogniser
        self.gaps: list[tuple[int, int]] = []         # (samples fed before the gap, samples lost)
        self._last_partial = 0.0
        try:
            for block, frame in src.blocks(self.stop):
                n = len(block) // 2
                if not started:
                    started = True
                    self._status("listening")
                    if self.model is not None:
                        rec = self._make_recognizer(src.rate)

                if frame > self.next_frame:
                    # Audio was dropped because recognition fell behind. Finish what was said before the gap
                    # and remember the gap, so the time of every later word is still right.
                    lost = frame - self.next_frame
                    self.lost_s += lost / src.rate
                    if rec is not None:
                        self._final(json.loads(rec.FinalResult()), src.t0 + self.next_frame / src.rate,
                                    ended_by="audio_lost")
                        self.gaps.append((self.fed, lost))
                self.next_frame = frame + n
                t = src.t0 + self.next_frame / src.rate         # wall-clock time at the end of this block

                raw = block_db(block)
                speech = self.vad(raw)
                mid = t - n / src.rate / 2
                self.levels.add(self.name_, mid, raw + self.offset, raw)
                if speech and self.levels.louder_elsewhere(self.name_, mid, raw + self.offset,
                                                           self.cfg.crosstalk_margin):
                    speech = False   # only the other person, heard through our mic: our own utterance may end
                self._stats(t)
                if rec is None:
                    continue

                if speech:
                    self.last_speech = t
                    if self.speech_start is None:
                        self.speech_start = t - n / src.rate
                ended = rec.AcceptWaveform(block)
                self.fed += n
                if ended:                                       # Vosk found the end of the utterance itself
                    self._final(json.loads(rec.Result()), t)
                    continue
                why = self._end_reason(t, speech)
                if why:                                         # our pause detector / length limit was faster
                    self._final(json.loads(rec.FinalResult()), t, ended_by=why)
                elif self._partial_due(t):
                    self._partial(json.loads(rec.PartialResult()), t)
            if rec is not None:  # end of file or shutting down: flush the last words
                self._final(json.loads(rec.FinalResult()), t, ended_by="stop")
        finally:
            self.levels.close(self.name_)

    # -------------------------------------------------------------- when does an utterance end?
    def _end_reason(self, t: float, speech: bool | None) -> str | None:
        start = self.speech_start if self.speech_start is not None else (self.utt["start"] if self.utt else None)
        if start is None:
            return None
        if speech is False and self.last_speech is not None and t - self.last_speech >= self.cfg.end_silence:
            return "silence"
        length = t - start
        if length > self.cfg.max_utterance and (not speech or length > self.cfg.max_utterance + MAX_OVERRUN_S):
            return "max_length"       # cut at the next quiet block, not in the middle of a word
        return None

    def _partial_due(self, t: float) -> bool:
        """Live previews cost CPU (they grow with the utterance), so: only while someone talks, at most every
        --partial-every seconds, and not while recognition is behind real time."""
        if self.vad.margin > 0 and self.speech_start is None and self.utt is None:
            return False
        if t - self._last_partial < self.cfg.partial_every:
            return False
        if self.source.backlog() > PARTIAL_MAX_BACKLOG_S:
            return False
        self._last_partial = t
        return True

    # -------------------------------------------------------------- recognition results
    def _abs(self, vt: float) -> float:
        """Vosk counts time in the audio it was given; turn that into wall-clock time (adds audio lost before it)."""
        rate = self.source.rate
        lost = sum(n for fed_at, n in self.gaps if fed_at <= vt * rate + 1)
        return self.source.t0 + vt + lost / rate

    def _new_utterance(self, start: float) -> dict:
        self.n_utt += 1
        return {"id": f"{self.name_}-{self.n_utt}", "start": start, "words": [], "text": "", "emitted": False,
                "ct": {}}

    def _partial(self, res: dict, t: float) -> None:
        text = (res.get("partial") or "").strip()
        if not text:
            return
        pw = res.get("partial_result") or []
        timed = bool(pw) and all("start" in w for w in pw)
        if self.utt is None:
            start = self._abs(pw[0]["start"]) if timed else t - 0.5
            self.utt = self._new_utterance(min(start, t))
        u = self.utt
        if timed:   # leave out the words that were the other person (crosstalk), keep this person's words
            words = [w["word"] for w in pw if not (self.cfg.drop_crosstalk and self._word_crosstalk(u, w, t))]
        else:
            words = text.split()
            if self.cfg.drop_crosstalk and self._is_crosstalk(t - 1.0, t):
                return
        if words == u["words"]:
            return
        same = 0
        for a, b in zip(u["words"], words):
            if a != b:
                break
            same += 1
        u["words"], u["text"] = words, " ".join(words)
        if not words:
            return
        u["emitted"] = True
        self.emit({"type": "partial", "speaker": self.name_, "utterance": u["id"], "text": u["text"],
                   "words": words, "stable": min(same, len(words) - 1), "time": round(t, 3)})

    def _word_crosstalk(self, u: dict, w: dict, t: float) -> bool:
        key = (w["word"], round(w["start"], 2))
        if key in u["ct"]:
            return u["ct"][key]
        s, e = self._abs(w["start"]), self._abs(w["end"])
        ct = self._is_crosstalk(s, e)
        if t - e > 1.0:   # old enough: all microphones' levels are in, the decision won't change any more
            u["ct"][key] = ct
        return ct

    def _final(self, res: dict, t: float, ended_by: str = "recognizer") -> None:
        u, self.utt = self.utt, None
        self.speech_start = self.last_speech = None
        text = (res.get("text") or "").strip()
        if not text:
            if u and u["emitted"]:  # partials were shown, but nothing real came out: tell consumers
                self.emit({"type": "rejected", "speaker": self.name_, "utterance": u["id"], "text": u["text"],
                           "reason": "empty", "ended_by": ended_by, "time": round(t, 3)})
            return
        u = u or self._new_utterance(t - 1.0)

        words = []
        for w in res.get("result") or []:
            if "start" in w:
                words.append({"word": w["word"], "start": round(self._abs(w["start"]), 3),
                              "end": round(self._abs(w["end"]), 3), "conf": round(float(w.get("conf", 1.0)), 3)})
        timed = bool(words) and self.source.t0 - 1 <= words[0]["start"] <= t + 1
        start, end = (words[0]["start"], words[-1]["end"]) if timed else (u["start"], t)

        # Crosstalk, decided WORD BY WORD: when B answers right after A, A's microphone hears both and Vosk puts
        # them into one utterance. B's words are dropped from it, A's words are kept.
        self.levels.wait_for_others(self.name_, end, timeout=0.6)
        if timed:
            for w in words:
                if self._is_crosstalk(w["start"], w["end"]):
                    w["crosstalk"] = True
            all_ct = all(w.get("crosstalk") for w in words)
        else:
            all_ct = self._is_crosstalk(start - 0.1, end + 0.1)
            for w in words:
                w["crosstalk"] = all_ct
        n_ct = sum(bool(w.get("crosstalk")) for w in words)
        drop = self.cfg.drop_crosstalk
        kept = [w for w in words if not w.get("crosstalk")] if drop else words
        out_text = " ".join(w["word"] for w in kept) if (drop and n_ct and kept) else text

        basis = kept or words
        conf = sum(w["conf"] for w in basis) / len(basis) if basis else 1.0
        n_words = len(basis) if basis else len(text.split())
        reason = None
        if drop and all_ct:
            reason = "crosstalk"
        elif conf < self.cfg.min_confidence and n_words <= SHORT_UTTERANCE_WORDS:
            reason = "low_confidence"          # longer utterances always pass; every word carries its own conf
        elif n_words == 1 and out_text in NOISE_WORDS:
            reason = "noise"

        if not reason and timed and kept:
            start, end = kept[0]["start"], kept[-1]["end"]
        own_db, others = self._levels_over(start - 0.1, end + 0.1)
        ev = {"type": "rejected" if reason else "final", "speaker": self.name_, "utterance": u["id"],
              "text": text if reason else out_text, "start": round(start, 3), "end": round(end, 3),
              "duration": round(end - start, 3), "confidence": round(conf, 3),
              "words": words if reason else kept, "level_db": own_db,
              "forced": ended_by == "max_length", "ended_by": ended_by, "time": round(t, 3)}
        if reason:
            ev["reason"] = reason
        elif n_ct and drop:
            ev["dropped_words"] = [w["word"] for w in words if w.get("crosstalk")]
            ev["full_text"] = text
        elif n_ct:
            ev["crosstalk"] = True             # --keep-crosstalk: kept, but marked
        if others:
            ev["other_levels_db"] = others
        self.emit(ev)

    def _is_crosstalk(self, t0: float, t1: float) -> bool:
        """Was this really said into *our* mic? If another mic was clearly louder, it is the other person."""
        if t1 - t0 < MIN_WORD_WINDOW_S:
            pad = (MIN_WORD_WINDOW_S - (t1 - t0)) / 2
            t0, t1 = t0 - pad, t1 + pad
        own = self.levels.mean_db(self.name_, t0, t1)
        if own is None:
            return False
        for s in self.levels.speakers():
            if s != self.name_:
                v = self.levels.mean_db(s, t0, t1)
                if v is not None and v > own + self.cfg.crosstalk_margin:
                    return True
        return False

    def _levels_over(self, t0: float, t1: float):
        own = self.levels.mean_db(self.name_, t0, t1)
        others = {}
        for s in self.levels.speakers():
            if s != self.name_:
                v = self.levels.mean_db(s, t0, t1)
                if v is not None:
                    others[s] = round(v, 1)
        return (round(own, 1) if own is not None else None), others

    def _stats(self, t: float) -> None:
        now = time.time()
        if now - self._stats_at < STATS_EVERY_S:
            return
        self._stats_at = now
        live = self.source.kind == "mic" or getattr(self.source, "realtime", False)
        self.emit({"type": "stats", "speaker": self.name_,
                   "lag_s": round(max(0.0, now - t), 2) if live else None,
                   "backlog_s": round(self.source.backlog(), 1), "lost_audio_s": round(self.lost_s, 1),
                   "device_overflows": self.source.overflows, "noise_floor_db": round(self.vad.floor, 1),
                   "time": round(now, 3)})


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
        self.record_dir: Path | None = None   # set by run() with --record
        self.recorders: list = []             # set by run() with --record
        self.record_mode: str | None = None   # "always" / "conditions" / None (no recording)
        self.record = {"state": "off" if not args.record else "idle", "name": None}   # sent to every client
        self.lost_seen: dict[str, float] = {}
        self.warned: set = set()
        self.warnings: list[dict] = []

    def session_event(self) -> dict:
        args = self.args
        return {"type": "session", "session": self.session, "started": self.started,
                "model": None if args.meter else (args.model or args.model_name),
                "settings": {k: getattr(args, k) for k in ("min_confidence", "crosstalk_margin", "drop_crosstalk",
                                                            "max_utterance", "end_silence", "vad_margin",
                                                            "partial_every", "offsets")}}

    def new_session(self) -> None:
        """{"cmd": "new_session"} from the bridge (button New session): the next pair gets its own transcript and
        its own audio folder, without restarting. A recording that still runs is stopped first."""
        if self.record["state"] in ("recording", "paused"):
            for r in self.recorders:
                r.stop()
        old = self.transcript
        base = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        session, k = base, 1
        while session == self.session or (self.transcript and self.transcript.with_name(f"{session}.jsonl").exists()):
            k += 1                                      # two clicks within one second
            session = f"{base}-{k}"
        if self.file:
            self.publish({"type": "session_closed", "next_session": session, "time": round(time.time(), 3)})
            self.file.close()
            self.transcript = old.with_name(f"{session}.jsonl")
            self.file = open(self.transcript, "a", encoding="utf-8")
        self.session, self.seq = session, 0
        self.started = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        if self.record_dir:
            self.record_dir = self.record_dir.with_name(session)
            for r in self.recorders:
                r.set_folder(self.record_dir)
        self.record = {"state": "recording" if self.record_mode == "always" else "idle" if self.record_dir else "off",
                       "name": None}
        self.publish(self.session_event())
        say("=" * 66 + f"\n NEW SESSION {session}\n Transcript:     {self.transcript}"
            + (f"\n Recordings:     {self.record_dir}" if self.record_dir else "") + "\n" + "=" * 66)
        self.broadcast(self.hello())                    # bridge + panel: new files, new session ID

    def hello(self) -> dict:
        return {"type": "hello", "schema": SCHEMA_VERSION, "session": self.session, "started": self.started,
                "model": self.args.model or self.args.model_name, "channels": list(self.channels.values()),
                "transcript": rel_path(self.transcript), "recordings": rel_path(self.record_dir),
                "record": self.record, "warnings": self.warnings}

    def publish(self, ev: dict) -> None:
        self.seq += 1
        ev["seq"] = self.seq
        kind = ev["type"]
        if kind == "status":
            self.channels[ev["speaker"]] = {k: ev[k] for k in ("speaker", "source", "device", "sample_rate", "state")}
        elif kind == "warning":
            self.warnings.append(ev)
        if self.file and (kind != "partial" or self.args.log_partials):
            self.file.write(json.dumps(ev, ensure_ascii=False) + "\n")
            self.file.flush()
        if json_mode:
            print(json.dumps(ev, ensure_ascii=False), flush=True)
        self._print(ev)
        self.broadcast(ev)

    def warn(self, key, message: str, **fields) -> None:
        if key in self.warned:
            return
        self.warned.add(key)
        self.publish({"type": "warning", "message": message, "time": round(time.time(), 3), **fields})

    def _print(self, ev: dict) -> None:
        kind = ev["type"]
        clock = dt.datetime.fromtimestamp(ev.get("start", ev.get("time") or time.time())).strftime("%H:%M:%S")
        if kind == "final":
            low = [w["word"] for w in ev["words"] if w["conf"] < 0.6]
            extra = f"conf {ev['confidence']:.2f}" + (f", unsure: {' '.join(low)}" if low else "")
            extra += f", left out (other person): {' '.join(ev['dropped_words'])}" if ev.get("dropped_words") else ""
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
        elif kind == "stats":
            s, lost = ev["speaker"], ev["lost_audio_s"]
            new_loss = lost - self.lost_seen.get(s, 0.0)
            self.lost_seen[s] = lost
            if new_loss > 0:
                say(f"[{s}] WARNING: {new_loss:.1f} s of audio could not be recognised in time and was skipped "
                    f"({lost:.1f} s in total). The computer is too slow: close other programs, plug in the charger, "
                    f"use a smaller --partial-every, or the small Vosk model.")
            elif (ev["lag_s"] or 0) > 2:
                say(f"[{s}] WARNING: recognition is {ev['lag_s']:.1f} s behind real time.")
        elif kind == "warning":
            say("\n" + "!" * 70 + f"\n  WARNING: {ev['message']}\n" + "!" * 70)

    # ---------------- commands from clients: recording per study condition ----------------
    def on_client_message(self, msg: dict) -> None:
        """{"cmd": "record", "action": "start", "name": "P07-1-C2", "info": {...}} / "pause" / "resume" / "stop".
        Sent by the bridge when a condition starts, is paused / continued, and ends. Answered to ALL clients with
        {"type": "record", "state": "recording" | "paused" | "idle" | "off", "name": ...} (the panel shows it)."""
        if msg.get("cmd") == "new_session":
            self.new_session()
            return
        if msg.get("cmd") != "record":
            return
        action = msg.get("action")
        if self.record_mode != "conditions":
            if action == "start":
                say("[record] the bridge asked to record, but the listener was started "
                    + ("without --record" if not self.record_mode else "with --record always (records everything)"))
            self.publish({"type": "record", "state": self.record["state"], "name": self.record["name"],
                          "action": action, "time": round(time.time(), 3)})
            return
        if action == "start":
            name = re.sub(r"[^\w-]+", "_", str(msg.get("name") or "recording")).strip("_")[:60] or "recording"
            info = msg.get("info") if isinstance(msg.get("info"), dict) else {}
            for r in self.recorders:
                r.start(name, info)
            self.record = {"state": "recording", "name": name}
            say(f"[record] START {name}")
        elif action == "pause" and self.record["state"] == "recording":
            for r in self.recorders:
                r.pause()
            self.record = {**self.record, "state": "paused"}
            say(f"[record] paused {self.record['name']}")
        elif action == "resume" and self.record["state"] == "paused":
            for r in self.recorders:
                r.resume()
            self.record = {**self.record, "state": "recording"}
            say(f"[record] continues {self.record['name']}")
        elif action == "stop" and self.record["state"] in ("recording", "paused"):
            for r in self.recorders:
                r.stop()
            say(f"[record] STOP {self.record['name']}")
            self.record = {"state": "idle", "name": None}
        self.publish({"type": "record", **self.record, "action": action, "time": round(time.time(), 3)})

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
            while True:  # clients only send commands {"cmd": "record", ...} (the bridge), close and ping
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
                elif opcode == 0x1:
                    try:
                        msg = json.loads(payload.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        continue
                    if isinstance(msg, dict):
                        self.on_client_message(msg)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self.clients.discard(writer)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    async def level_loop(self, meter: bool) -> None:
        last_check = time.monotonic()
        while True:
            await asyncio.sleep(0.1 if meter else 0.2)
            lv = self.levels.recent()
            if self.clients:
                self.broadcast({"type": "level", "time": round(time.time(), 3), "levels": lv})
            if meter:
                sys.stderr.write("\r" + format_levels(lv) + "  ")
                sys.stderr.flush()
            if time.monotonic() - last_check >= 5:
                last_check = time.monotonic()
                for a, b in self.levels.same_mic_pairs():
                    self.warn(("same_mic", a, b),
                              f"{a} and {b} sound exactly the same - they are most likely the SAME microphone "
                              f"(e.g. 'Microsoft Sound Mapper' is only another name for the default mic). "
                              f"Words cannot be assigned to the right person. Choose two different microphones. "
                              f"(Both channels of one wireless receiver? It mixes both transmitters: switch it to "
                              f"Stereo mode, DJI: 'S'.)",
                              code="same_microphone", speakers=[a, b])


MONITOR_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Listener monitor</title>
<style>
  :root { --bg:#0f1115; --panel:#14171d; --line:#232833; --text:#e6e8ec; --dim:#8b93a5; --faint:#5f6778;
          --ok:#2a9d8f; --warn:#e9c46a; --bad:#e76f51; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text); font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;
         height:100vh; display:flex; flex-direction:column; }
  header { flex:none; height:44px; padding:0 16px; display:flex; gap:18px; align-items:center; border-bottom:1px solid var(--line);
           color:var(--dim); font-size:13px; }
  header b { color:var(--text); font-size:14px; }
  #conn::before { content:"●"; margin-right:6px; color:var(--bad); }
  #conn.on::before { color:var(--ok); }
  #warn { flex:none; display:none; padding:10px 16px; background:#3a1d17; color:#ffd2c4; border-bottom:1px solid var(--bad); font-size:14px; }
  #cols { flex:1; min-height:0; display:grid; grid-template-columns:repeat(auto-fit,minmax(300px,1fr)); gap:1px;
          background:var(--line); }
  .col { background:var(--bg); display:flex; flex-direction:column; min-height:0; }
  .head { padding:12px 16px; display:flex; align-items:center; gap:12px; background:var(--panel); border-bottom:1px solid var(--line); flex-wrap:wrap; }
  .name { font-weight:700; font-size:20px; min-width:28px; }
  .state { font-size:12px; color:var(--dim); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; max-width:40%; }
  .state.bad { color:var(--bad); }
  .diag { font-size:12px; color:var(--faint); width:100%; }
  .diag.bad { color:var(--bad); }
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
  /* control of the screens (via the bridge): survey QR code, clear */
  .ctl { margin-left:auto; display:flex; align-items:center; gap:10px; }
  #bconn { font-size:12px; }
  #bconn::before { content:"●"; margin-right:6px; color:var(--bad); }
  #bconn.on::before { color:var(--ok); }
  .ctl button { font:600 13px/1 system-ui,-apple-system,"Segoe UI",sans-serif; padding:7px 14px; border-radius:6px;
                border:1px solid var(--line); background:#1d212a; color:var(--text); cursor:pointer; }
  .ctl button:hover:not(:disabled) { border-color:var(--dim); }
  .ctl button:disabled { opacity:.4; cursor:default; }
  .ctl button.on { background:var(--warn); border-color:var(--warn); color:#111; }
  /* study session: order of the conditions + timer (state lives in the bridge) */
  #session { flex:none; display:flex; align-items:center; gap:18px; padding:10px 16px; background:var(--panel);
             border-bottom:1px solid var(--line); flex-wrap:wrap; }
  #session.off { opacity:.45; pointer-events:none; }
  #session .lbl { font-size:11px; text-transform:uppercase; letter-spacing:.06em; color:var(--faint); display:block; }
  #session input { font:600 14px system-ui,sans-serif; width:110px; padding:6px 8px; border-radius:6px;
                   border:1px solid var(--line); background:#1d212a; color:var(--text); }
  #session button { font:600 13px/1 system-ui,-apple-system,"Segoe UI",sans-serif; padding:8px 14px; border-radius:6px;
                    border:1px solid var(--line); background:#1d212a; color:var(--text); cursor:pointer; }
  #session button:hover:not(:disabled) { border-color:var(--dim); }
  #session button:disabled { opacity:.35; cursor:default; }
  #orderbox { display:flex; align-items:center; gap:8px; }
  #order { display:flex; gap:6px; }
  .chip { display:flex; align-items:center; gap:6px; padding:5px 8px; border-radius:8px; border:1px solid var(--line);
          background:#1a1e26; font-size:13px; white-space:nowrap; }
  .chip .n { color:var(--faint); font-variant-numeric:tabular-nums; }
  .chip b { font-size:14px; }
  .chip .nm { color:var(--dim); }
  .chip .ni { color:var(--warn); font-size:11px; }
  .chip button { padding:2px 6px !important; font-size:12px !important; }
  .chip.done { opacity:.45; } .chip.done b::after { content:" ✓"; color:var(--ok); }
  .chip.current { border-color:var(--ok); background:#173a35; }
  .chip.current.paused { border-color:var(--warn); background:#3a3317; }
  .chip.next { border-style:dashed; border-color:var(--dim); }
  #timerbox { flex:1 1 420px; min-width:420px; display:flex; align-items:center; gap:14px; padding:2px 14px;
              border-radius:10px; transition:background .3s; }
  #timer { font:700 46px/1 ui-monospace,"SF Mono",Consolas,monospace; font-variant-numeric:tabular-nums; min-width:150px; }
  #timer.low { color:var(--warn); } #timer.zero { color:var(--bad); } #timer.paused { color:var(--warn); animation:blink 1s steps(2) infinite; }
  @keyframes blink { 50% { opacity:.35; } }
  #phase { font-size:14px; flex:1; min-width:200px; } #phase small { display:block; color:var(--dim); font-size:12px; }
  #timerbox.alert { background:#3a1d17; }
  #sbtns { flex:none; margin-left:auto; display:flex; gap:8px; }
  #life input { width:64px; }
  #life small { display:block; color:var(--faint); font-size:11px; }
  #snew { border-style:dashed !important; }
  #rec { font:600 13px system-ui,sans-serif; padding:6px 10px; border-radius:6px; border:1px solid var(--line);
         color:var(--faint); white-space:nowrap; }
  #rec.on { color:#fff; background:#b3261e; border-color:#b3261e; }
  #rec.on::first-letter { animation:blink 1.2s steps(2) infinite; }
  #rec.paused { color:#111; background:var(--warn); border-color:var(--warn); }
  #rec.bad { color:#fff; background:var(--bad); border-color:var(--bad); animation:blink .8s steps(2) infinite; }
  #play { background:var(--ok) !important; border-color:var(--ok) !important; color:#fff !important; font-size:15px !important;
          padding:10px 18px !important; }
</style></head>
<body>
<header><b>Listener</b><span id="conn">connecting</span><span id="sess"></span><span id="model"></span>
<span class="ctl"><span id="bconn">screens: connecting</span>
<button id="clear" disabled title="Remove all words from both screens">Clear screens</button>
<button id="card" disabled title="Show / hide 'Please read the next question from the card' on both screens">Show card text</button>
<button id="survey" disabled title="Show / hide the survey QR code on both screens">Show survey QR</button></span></header>
<div id="warn"></div>
<div id="session" class="off">
  <label><span class="lbl">Session / pair ID</span><input id="sid" placeholder="e.g. P07" maxlength="40"></label>
  <div><span class="lbl">Order of the conditions</span>
    <div id="orderbox"><div id="order"></div>
      <button id="shuffle" title="Random order of C0 / C1 / C2 (only before the first Play)">Shuffle</button></div></div>
  <label id="life" title="How long a bubble stays on the screens. The same on both screens; can only be changed between the conditions, it applies from the next Play">
    <span class="lbl">Bubbles disappear after</span><input id="lifesec" type="number" min="0" max="600" step="1"> s
    <small>0 = stay until pushed out</small></label>
  <div id="timerbox"><div id="timer">5:00</div><div id="phase">bridge not running</div></div>
  <div id="rec" title="Audio recording (done by the listener, one WAV per condition and person)">audio: –</div>
  <div id="sbtns">
    <button id="play" title="Start the next condition (or continue a paused one)">▶ Play</button>
    <button id="spause" title="Stop the timer of the running condition; no words are shown while paused">Pause</button>
    <button id="sreset" title="Back to 'not started' (the order is kept)">Reset session</button>
    <button id="snew" title="Next pair: new log file, new transcript, new audio folder - without restarting">New session</button>
  </div>
</div>
<div id="cols"><div class="empty">Waiting for the listener…</div></div>
<script>
(() => {
  const cols = {}, utts = {}, warned = new Set();
  let recState = null, renderRec = () => {};     // audio recording, reported by the listener (see below)
  let shownSession = null;                        // listener session whose transcript the columns show
  const $ = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const clock = t => new Date(t * 1000).toLocaleTimeString([], { hour12: false });

  function col(name) {
    if (cols[name]) return cols[name];
    const box = document.getElementById('cols');
    box.querySelector('.empty')?.remove();
    const c = $('div', 'col'), head = $('div', 'head'), meter = $('div', 'meter'), bar = $('i');
    meter.append(bar);
    const state = $('span', 'state', ''), db = $('span', 'db', '–'), diag = $('span', 'diag', ''), log = $('div', 'log');
    head.append($('span', 'name', name), meter, db, state, diag);
    c.append(head, log);
    box.append(c);
    return cols[name] = { bar, db, state, diag, log };
  }

  function warn(ev) {
    if (warned.has(ev.message)) return;
    warned.add(ev.message);
    const w = document.getElementById('warn');
    w.style.display = 'block';
    w.append($('div', '', '⚠ ' + ev.message));
    document.body.classList.add('warned');
    document.body.style.setProperty('--warnh', w.offsetHeight + 'px');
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
    if (ev.type === 'final') {
      let m = (ev.confidence * 100).toFixed(0) + '%';
      if (ev.crosstalk) m += ' · crosstalk?';
      if (ev.dropped_words?.length) m += ' · left out (other person): ' + ev.dropped_words.join(' ');
      row.append($('span', 'meta', m));
    }
    if (ev.type === 'rejected') row.append($('span', 'why', ev.reason));
    if (stick) c.log.scrollTop = c.log.scrollHeight;
  }

  function connect() {
    const ws = new WebSocket(`ws://${location.host}`);
    const conn = document.getElementById('conn');
    ws.onopen = () => { conn.textContent = 'connected'; conn.className = 'on'; };
    ws.onclose = () => { conn.textContent = 'disconnected – retrying'; conn.className = ''; recState = null; renderRec();
                         setTimeout(connect, 1500); };
    ws.onmessage = m => {
      const ev = JSON.parse(m.data);
      if (ev.type === 'record') { recState = ev; renderRec(); }
      if (ev.type === 'hello') {
        recState = ev.record || null; renderRec();
        if (shownSession && ev.session !== shownSession)          // New session: start with empty columns
          for (const c of Object.values(cols)) c.log.replaceChildren();
        shownSession = ev.session;
      }
      if (ev.type === 'hello') {
        document.getElementById('sess').textContent = 'session ' + ev.session;
        document.getElementById('model').textContent = ev.model || '';
        ev.channels.forEach(ch => { const c = col(ch.speaker); c.state.textContent = ch.state + ' · ' + ch.device; });
        (ev.warnings || []).forEach(warn);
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
      } else if (ev.type === 'stats') {
        const c = col(ev.speaker);
        const lag = ev.lag_s == null ? '' : 'behind real time ' + ev.lag_s.toFixed(1) + ' s · ';
        c.diag.textContent = lag + 'skipped audio ' + ev.lost_audio_s.toFixed(1) + ' s · noise ' + ev.noise_floor_db.toFixed(0) + ' dB';
        c.diag.classList.toggle('bad', ev.lost_audio_s > 0 || (ev.lag_s || 0) > 2);
      } else if (ev.type === 'warning') warn(ev);
      else if (ev.utterance) render(ev);
    };
  }
  connect();

  // ---- Control of the screens: a WebSocket to the bridge (not the listener) ----
  // ?bridge=ws://host:port overrides the address; start.py passes it.
  const bridgeUrl = (new URLSearchParams(location.search).get('bridge') || `ws://${location.hostname}:8765`)
                    .replace(/\/+$/, '') + '/control';
  const surveyBtn = document.getElementById('survey'), cardBtn = document.getElementById('card');
  const clearBtn = document.getElementById('clear'), bconn = document.getElementById('bconn');
  const buttons = [clearBtn, cardBtn, surveyBtn];
  let bws = null;
  // Only one overlay at a time: the bridge switches the other one off and reports the current state
  const showOverlay = mode => {
    surveyBtn.classList.toggle('on', mode === 'survey');
    surveyBtn.textContent = mode === 'survey' ? 'QR code is shown – back to words' : 'Show survey QR';
    cardBtn.classList.toggle('on', mode === 'card');
    cardBtn.textContent = mode === 'card' ? 'Card text is shown – back to words' : 'Show card text';
  };
  function connectBridge() {
    bws = new WebSocket(bridgeUrl);
    bws.onopen = () => { bconn.textContent = 'screens: connected'; bconn.className = 'on';
                         buttons.forEach(b => b.disabled = false); sessionBox.classList.remove('off'); };
    bws.onclose = () => { bconn.textContent = 'screens: bridge not running'; bconn.className = '';
                          buttons.forEach(b => b.disabled = true); sessionBox.classList.add('off');
                          phaseEl.textContent = 'bridge not running'; setTimeout(connectBridge, 2000); };
    bws.onmessage = m => {
      let ev; try { ev = JSON.parse(m.data); } catch (e) { return; }
      if (ev.cmd === 'overlay') showOverlay(ev.mode);
      else if (ev.cmd === 'session') showSession(ev);
    };
  }
  const sendBridge = obj => { if (bws && bws.readyState === 1) bws.send(JSON.stringify(obj)); };
  surveyBtn.onclick = () => sendBridge({ cmd: 'overlay', mode: 'survey', toggle: true });
  cardBtn.onclick = () => sendBridge({ cmd: 'overlay', mode: 'card', toggle: true });
  clearBtn.onclick = () => sendBridge({ cmd: 'clear' });

  // ---- Study session: order of C0 / C1 / C2, Play, timer. The bridge keeps the state (a reloaded page gets it
  //      back); this page only shows it and sends {"cmd":"session","action":...}.
  const sessionBox = document.getElementById('session'), orderEl = document.getElementById('order');
  const timerBox = document.getElementById('timerbox'), timerEl = document.getElementById('timer');
  const phaseEl = document.getElementById('phase'), sidEl = document.getElementById('sid');
  const playBtn = document.getElementById('play'), pauseBtn = document.getElementById('spause');
  const resetBtn = document.getElementById('sreset'), shuffleBtn = document.getElementById('shuffle');
  const newBtn = document.getElementById('snew'), lifeEl = document.getElementById('lifesec');
  let ses = null, endsAt = 0;                       // endsAt: performance.now() at which the running condition ends
  let phaseSince = 0;                               // performance.now() when the phase last changed
  const recEl = document.getElementById('rec');
  renderRec = () => {
    const st = recState && recState.state, running = ses && ses.phase === 'running';
    let text = 'audio: listener offline', cls = '';
    if (st === 'recording') { text = '● REC ' + (recState.name || ''); cls = 'on'; }
    else if (st === 'paused') { text = '❚❚ REC paused'; cls = 'paused'; }
    else if (st === 'off') text = 'audio recording off';
    else if (st === 'idle') text = '○ not recording';
    // a running condition must be recorded (unless recording is switched off on purpose)
    if (running && st !== 'recording' && st !== 'off' && performance.now() - phaseSince > 2500) {
      text = '⚠ AUDIO NOT RECORDING'; cls = 'bad';
    }
    if (recEl.textContent !== text) recEl.textContent = text;
    recEl.className = cls;
  };
  const fmt = s => { s = Math.max(0, Math.ceil(s)); return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0'); };
  const nameOf = c => c + ' ' + (ses.names[c] || '');
  const sendSession = (action, extra) => sendBridge({ cmd: 'session', action, ...extra });

  function showSession(s) {
    const before = ses && ses.phase;
    if (before !== s.phase) phaseSince = performance.now();
    ses = s;
    endsAt = performance.now() + s.remaining * 1000;
    if (document.activeElement !== sidEl) sidEl.value = s.session_id || '';
    const setup = s.phase === 'setup', n = s.order.length;
    orderEl.replaceChildren(...s.order.map((c, i) => {
      const chip = $('div', 'chip');
      if (i < s.index || (i === s.index && (s.phase === 'break' || s.phase === 'finished'))) chip.classList.add('done');
      if (i === s.index && (s.phase === 'running' || s.phase === 'paused')) chip.classList.add('current');
      if (s.phase === 'paused' && i === s.index) chip.classList.add('paused');
      if (s.next === c) chip.classList.add('next');
      chip.append($('span', 'n', (i + 1) + '.'), $('b', '', c), $('span', 'nm', s.names[c]));
      if (s.not_implemented.includes(c)) { chip.append($('span', 'ni', '(not impl.)'));
                                           chip.title = 'Random words are not implemented yet: the screens stay empty'; }
      if (setup) {
        const left = $('button', '', '◀'), right = $('button', '', '▶');
        left.disabled = i === 0; right.disabled = i === n - 1;
        left.title = 'Earlier'; right.title = 'Later';
        left.onclick = () => move(i, -1); right.onclick = () => move(i, +1);
        chip.prepend(left); chip.append(right);
      }
      return chip;
    }));
    shuffleBtn.style.display = setup ? '' : 'none';
    const ni = c => s.not_implemented.includes(c) ? ' – not implemented yet, screens stay empty' : '';
    const pos = `${s.index + 1}/${n}`;
    phaseEl.replaceChildren();
    if (setup) phaseEl.append(`Not started · ${n} conditions × ${+(s.duration / 60).toFixed(2)} min`,
                              $('small', '', 'Set the order (or Shuffle), then Play'));
    else if (s.phase === 'running') phaseEl.append(`Condition ${pos}: ${nameOf(s.condition)}`,
                                                    $('small', '', 'running' + ni(s.condition)));
    else if (s.phase === 'paused') phaseEl.append(`PAUSED · condition ${pos}: ${nameOf(s.condition)}`,
                                                   $('small', '', 'no words while paused – Play continues'));
    else if (s.phase === 'break') phaseEl.append(`Condition ${pos} over – survey QR is shown`,
                                                  $('small', '', `Then "Show card text", then Play → ${nameOf(s.next)}`));
    else phaseEl.append('Session finished', $('small', '', 'survey QR is shown · New session for the next pair'));
    playBtn.disabled = !(setup || s.phase === 'break' || s.phase === 'paused');
    playBtn.textContent = s.phase === 'paused' ? '▶ Continue' : s.phase === 'running' ? 'running…'
                        : s.phase === 'finished' ? 'finished' : `▶ Play ${s.next} (${s.index + 2}/${n})`;
    pauseBtn.disabled = s.phase !== 'running';
    resetBtn.disabled = setup;
    const inCondition = s.phase === 'running' || s.phase === 'paused';
    newBtn.disabled = inCondition;
    lifeEl.disabled = inCondition;
    if (document.activeElement !== lifeEl) lifeEl.value = s.lifetime_s ?? '';
    if (s.phase === 'break' || s.phase === 'finished') {
      if (before === 'running') timerBox.classList.add('alert');      // time is up: catch the experimenter's eye
    } else timerBox.classList.remove('alert');
    tick();
  }

  function tick() {
    renderRec();
    if (!ses) return;
    const running = ses.phase === 'running';
    const left = running ? (endsAt - performance.now()) / 1000 : ses.remaining;
    timerEl.textContent = (ses.phase === 'break' || ses.phase === 'finished') ? '0:00' : fmt(left);
    timerEl.className = ses.phase === 'paused' ? 'paused'
                      : (ses.phase === 'break' || ses.phase === 'finished' || (running && left <= 0)) ? 'zero'
                      : (running && left <= 30) ? 'low' : '';
  }
  setInterval(tick, 200);

  function move(i, d) {
    const o = ses.order.slice(), j = i + d;
    [o[i], o[j]] = [o[j], o[i]];
    sendSession('set_order', { order: o, how: 'manual' });
  }
  shuffleBtn.onclick = () => {
    const o = ses.order.slice();
    for (let i = o.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [o[i], o[j]] = [o[j], o[i]]; }
    sendSession('set_order', { order: o, how: 'shuffle' });
  };
  sidEl.onchange = () => sendSession('set_id', { session_id: sidEl.value });
  lifeEl.onchange = () => {
    const v = Number(lifeEl.value);
    if (Number.isFinite(v) && v >= 0) sendSession('set_lifetime', { seconds: v });
    else lifeEl.value = ses ? ses.lifetime_s : '';
  };
  lifeEl.onkeydown = e => { if (e.key === 'Enter') lifeEl.blur(); };
  newBtn.onclick = () => {
    if (confirm('Start a NEW SESSION for the next pair?\n\nThe log, the transcript and the audio of this pair are ' +
                'closed; the next pair gets new files. Type the new pair ID afterwards.')) sendSession('new_session');
  };
  sidEl.onkeydown = e => { if (e.key === 'Enter') sidEl.blur(); };
  playBtn.onclick = () => sendSession('play');
  pauseBtn.onclick = () => sendSession('pause');
  resetBtn.onclick = () => {
    const msg = ses.phase === 'running' || ses.phase === 'paused'
      ? `Condition ${ses.condition} is still running. Stop it and reset the whole session?`
      : 'Reset the session (back to "not started")?';
    if (confirm(msg)) sendSession('reset');
  };
  connectBridge();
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
    out, names, values = [], set(), set()
    for i, spec in enumerate(specs):
        name, sep, value = spec.partition("=")
        if not sep:
            name, value = ("AB"[i] if i < 2 else f"S{i + 1}"), spec
        name = name.strip().upper()
        if not name or name in names:
            sys.exit(f"{what} {spec!r}: every speaker needs a unique name, e.g. A=1")
        names.add(name)
        value = value.strip()
        if what == "--mic":
            value = parse_mic_value(value, spec)
            device, channel = value
            # the same device twice is only allowed as different channels of one stereo receiver
            clash = any(d == device and (c is None or channel is None or c == channel) for d, c in values)
        else:
            clash = value in values
        if clash:
            sys.exit(f"{what} {spec!r}: the same {'microphone' if what == '--mic' else 'file'} is used twice. "
                     "Every person needs their own (or their own channel of a stereo receiver, e.g. A=5:L B=5:R).")
        values.add(value)
        out.append((name, value))
    return out


def parse_mic_value(value: str, spec: str):
    """'3' / 'default' / 'part of a name', optionally with ':L', ':R' or ':<channel number>' for one channel of a
    stereo device (e.g. the DJI receiver: A=3:L B=3:R). Returns (device, channel index or None)."""
    channel = None
    head, sep, tail = value.rpartition(":")
    if sep and head:
        t = tail.strip().upper()
        if t in CHANNEL_NAMES:
            channel = CHANNEL_NAMES[t]
        elif t.isdigit() and 1 <= int(t) <= 32:
            channel = int(t) - 1
        if channel is not None:
            value = head.strip()
    if value.lower() == "default":
        return None, channel                  # the system's default microphone
    if value.isdigit():
        return int(value), channel
    if not value:
        sys.exit(f"--mic {spec!r}: no microphone given")
    return value, channel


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

    channels = [Channel(n, make_mic_source(d), None, args, emit, levels, stop, None) for n, d in specs]
    split = any(isinstance(ch.source, SplitMicSource) for ch in channels)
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
    # each person clearly louder on the OTHER mic: the microphones (or the receiver's channels) are swapped
    swapped = d_a < -3 and d_b < -3
    mixed = quality == "poor" and not swapped and abs(d_a + d_b) < 3
    if swapped:
        say(f"  ! Person {a} is louder on mic {b} and person {b} louder on mic {a}: the microphones are SWAPPED."
            + (" (Transmitter 1 = left channel = person A, transmitter 2 = right = person B.)" if split else "")
            + " Swap them (start.py offers this), then calibrate again.")
    elif abs(d_a) < 1.0 and abs(d_b) < 1.0:
        if split:
            say("  ! Both channels of the receiver are identical: it MIXES both transmitters into one signal"
                " (DJI: mode 'M' instead of 'S'). Switch the receiver to Stereo mode, or use two receivers.")
        else:
            say("  ! Both microphones measured the same for both people: they are most likely the SAME microphone"
                " (e.g. 'Microsoft Sound Mapper' = the default mic). Choose two different devices.")
    elif quality == "poor":
        if split and mixed:
            say("  ! Both channels of the receiver carry both people (only the volume differs): it is not in Stereo"
                " mode (DJI: 'Ms' = mono + safety track). Switch it to 'S', or use two receivers.")
        else:
            say("  ! The two mics hear both people almost equally. Put each mic closer to its own person"
                " (headset / lavalier, clipped ~20 cm below the chin), or further apart."
                " Otherwise words may be assigned to the wrong person.")
    result = {"type": "calibration", "offsets": {a: 0.0, b: offset_b}, "crosstalk_margin": margin,
              "headroom_db": headroom, "quality": quality, "levels": results, "swapped": swapped}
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
            alias = "   <- only another name for the default mic, don't use" if is_alias_device(d["name"]) else ""
            ch = d["max_input_channels"]
            print(f" {mark}{i:>3}  {d['name']}   [{api}, {int(d['default_samplerate'])} Hz, {ch} ch]{alias}")
    print("\n * = system default.  On Windows the same mic appears once per audio API; any of them works,"
          "\n     'Windows WASAPI' usually has the lowest latency. Never give the same physical mic to two people."
          "\n     A stereo wireless receiver (2 ch, e.g. DJI Mic Mini 2 in mode S) carries both people:"
          "\n     --mic A=<number>:L --mic B=<number>:R")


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

    channels, recorders = [], []
    t0, clock = time.time(), FileClock()
    for name, dev in parse_specs(args.mic, "--mic"):
        src = make_mic_source(dev)
        if record_dir:
            recorders.append(Recorder(record_dir, name, emit, always=args.record == "always"))
            attach_recorder(src, recorders[-1])
        channels.append(Channel(name, src, model, args, emit, levels, stop))
    for name, path in parse_specs(args.file, "--file"):
        if not Path(path).is_file():
            sys.exit(f"--file {name}={path}: file not found")
        channels.append(Channel(name, FileSource(path, t0, not args.fast, clock, name), model, args, emit,
                                levels, stop))
    if record_dir and not recorders:
        record_dir = None                     # --file: the audio already is a file, nothing to record
    hub.record_dir, hub.recorders = record_dir, recorders
    hub.record_mode = args.record if record_dir else None
    hub.record = {"state": "recording" if hub.record_mode == "always" else "idle" if record_dir else "off", "name": None}

    host = "localhost" if args.host in ("127.0.0.1", "0.0.0.0") else args.host
    say("=" * 66)
    say(f" Live view:      http://{host}:{args.port}")
    say(f" Event stream:   ws://{host}:{args.port}")
    if transcript:
        say(f" Transcript:     {transcript}")
    if record_dir:
        say(f" Recordings:     {record_dir}"
            + ("  (only while a condition runs)" if args.record == "conditions" else ""))
    say(" Meter mode: speak into each mic - '*' marks the loudest channel." if args.meter else " Ctrl+C to stop")
    say("=" * 66)
    hub.publish(hub.session_event())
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
        for r in recorders:
            r.finish()                    # write the rest, close the WAV files, final .json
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
                     help="microphone number (or part of its name) from --list-devices; one per speaker."
                          " One channel of a stereo receiver: A=5:L B=5:R")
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
                     help="ignore SHORT utterances (1-2 words) whose average word confidence is below this (0..1);"
                          " longer ones always pass, every word carries its own confidence")
    rec.add_argument("--crosstalk-margin", type=float, default=3.0,
                     help="dB: a word is the other person's if their mic was louder by more than this")
    rec.add_argument("--keep-crosstalk", dest="drop_crosstalk", action="store_false",
                     help="don't drop crosstalk, only mark it with \"crosstalk\": true")
    rec.add_argument("--max-utterance", type=float, default=15.0,
                     help="seconds; longer speech is cut into pieces (at the next pause)")
    rec.add_argument("--end-silence", type=float, default=0.6, help="seconds of silence that end an utterance")
    rec.add_argument("--vad-margin", type=float, default=8.0,
                     help="dB above the mic's background noise that counts as speech, for --end-silence;"
                          " 0 = leave the end of utterances to Vosk alone (slower)")
    rec.add_argument("--partial-every", type=float, default=0.3,
                     help="seconds between live 'partial' updates; larger = less CPU (default 0.3)")

    out = ap.add_argument_group("output")
    out.add_argument("--host", default="127.0.0.1", help="0.0.0.0 to allow other computers to connect")
    out.add_argument("--port", type=int, default=8766)
    out.add_argument("--json", action="store_true", help="print events as JSON lines to stdout (for piping)")
    out.add_argument("--show-partials", action="store_true", help="also print words while they are being spoken")
    out.add_argument("--log-partials", action="store_true", help="also save partial results in the transcript")
    out.add_argument("--record", nargs="?", const="always", choices=["always", "conditions"],
                     help="save each microphone as WAV in recordings/<session>/. --record (= always): everything from"
                          " start to stop; --record conditions: only while a study condition runs (the bridge sends"
                          " start / stop), one file per condition")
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
