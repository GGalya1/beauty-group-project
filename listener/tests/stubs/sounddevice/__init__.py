"""Fake sounddevice: device i plays the WAV file given in FAKE_SD_FILES="0=a.wav,1=b.wav" in real time, then silence.
FAKE_SD_STEREO="2=a.wav+b.wav" adds a 2-channel device (like the DJI receiver in Stereo mode): a.wav on the left
channel, b.wav on the right."""
import os, threading, time, wave


class CallbackFlags:
    input_overflow = False


_files = dict(p.split("=", 1) for p in os.environ.get("FAKE_SD_FILES", "").split(",") if p)
_stereo = {k: v.split("+") for k, v in (p.split("=", 1) for p in os.environ.get("FAKE_SD_STEREO", "").split(",") if p)}
_n = max([2] + [int(k) + 1 for k in list(_files) + list(_stereo)])
_devs = [{"name": f"Fake Mic {i}", "max_input_channels": 1, "default_samplerate": 16000, "hostapi": 0}
         for i in range(_n)]
for k in _stereo:
    _devs[int(k)] = {"name": f"Fake Stereo Receiver {k}", "max_input_channels": 2, "default_samplerate": 48000,
                     "hostapi": 0}


class _Default:
    device = [0, 0]


default = _Default()


def query_devices(device=None, kind=None):
    return _devs if device is None else _devs[device]


def query_hostapis(i):
    return {"name": "FakeAPI"}


def check_input_settings(device=None, samplerate=None, channels=1, **kw):
    if channels > _devs[device]["max_input_channels"]:
        raise ValueError("Invalid number of channels")


_opened = [0]   # FAKE_SD_STALL=<s>: the FIRST stream stops delivering audio after <s> seconds (a dropout)


class RawInputStream:
    def __init__(self, samplerate, blocksize, device, channels, dtype, callback):
        if channels > _devs[device]["max_input_channels"]:
            raise ValueError("Invalid number of channels")
        self.rate, self.bs, self.cb, self.ch = samplerate, blocksize, callback, channels
        self.paths = _stereo.get(str(device)) or [_files.get(str(device))]
        self.stop_ev = threading.Event()
        _opened[0] += 1
        self.stall = float(os.environ["FAKE_SD_STALL"]) if os.environ.get("FAKE_SD_STALL") and _opened[0] == 1 else None

    def _run(self):
        ws = [wave.open(p, "rb") if p else None for p in self.paths]
        ws += [None] * (self.ch - len(ws))
        t0, i = time.monotonic(), 0
        while not self.stop_ev.is_set():
            chans = []
            for w in ws[:self.ch]:
                data = w.readframes(self.bs) if w else b""
                chans.append(data + b"\0\0" * (self.bs - len(data) // 2))
            if self.ch == 1:
                data = chans[0]
            else:  # interleave L R L R ...
                data = bytearray(self.bs * 2 * self.ch)
                for c, d in enumerate(chans):
                    for j in range(self.bs):
                        o = (j * self.ch + c) * 2
                        data[o:o + 2] = d[j * 2:j * 2 + 2]
                data = bytes(data)
            i += 1
            d = t0 + i * self.bs / self.rate - time.monotonic()
            if d > 0:
                time.sleep(d)
            if self.stop_ev.is_set():
                break
            if self.stall is not None and i * self.bs / self.rate > self.stall:
                continue
            self.cb(data, self.bs, None, CallbackFlags())

    def start(self):
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()

    def stop(self):
        self.stop_ev.set()
        if hasattr(self, "th"):
            self.th.join(timeout=2)

    def close(self):
        pass

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *a):
        self.stop_ev.set()
