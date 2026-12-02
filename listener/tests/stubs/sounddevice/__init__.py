"""Fake sounddevice: device i plays the WAV file given in FAKE_SD_FILES="0=a.wav,1=b.wav" in real time, then silence."""
import os, threading, time, wave


class CallbackFlags:
    input_overflow = False


_files = dict(p.split("=", 1) for p in os.environ.get("FAKE_SD_FILES", "").split(",") if p)
_devs = [{"name": f"Fake Mic {i}", "max_input_channels": 1, "default_samplerate": 16000, "hostapi": 0}
         for i in range(max(2, len(_files)))]


class _Default:
    device = [0, 0]


default = _Default()


def query_devices(device=None, kind=None):
    return _devs if device is None else _devs[device]


def query_hostapis(i):
    return {"name": "FakeAPI"}


def check_input_settings(**kw):
    pass


class RawInputStream:
    def __init__(self, samplerate, blocksize, device, channels, dtype, callback):
        self.rate, self.bs, self.cb = samplerate, blocksize, callback
        self.path = _files.get(str(device))
        self.stop = threading.Event()

    def _run(self):
        w = wave.open(self.path, "rb") if self.path else None
        t0, i = time.monotonic(), 0
        while not self.stop.is_set():
            data = w.readframes(self.bs) if w else b""
            if len(data) < self.bs * 2:
                data = data + b"\0\0" * (self.bs - len(data) // 2)
            i += 1
            d = t0 + i * self.bs / self.rate - time.monotonic()
            if d > 0:
                time.sleep(d)
            self.cb(data, self.bs, None, CallbackFlags())

    def __enter__(self):
        self.th = threading.Thread(target=self._run, daemon=True)
        self.th.start()
        return self

    def __exit__(self, *a):
        self.stop.set()
