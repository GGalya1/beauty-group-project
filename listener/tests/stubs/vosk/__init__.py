"""Fake Vosk for tests. A 'word' is a tone burst; its frequency says which word (VOCAB[k], f = 300 + 60 k Hz).
Like real Vosk it hears everything above -45 dB on its microphone - also the other person (crosstalk).
Its own end-of-utterance detection is slow (1.5 s of silence), like Vosk's default rules.
FAKE_VOSK_SLOW: extra seconds per 100 ms block (a slow computer).
FAKE_VOSK_PARTIAL_COST: seconds per word already in the utterance for every PartialResult (cost grows with length)."""
import json, os, time
import numpy as np

VOCAB = ["you", "are", "so", "stupid", "thank", "great", "idea", "not", "bad", "i", "love", "this",
         "really", "happy", "okay", "well", "maybe", "today", "we", "talk"]
SLOW = float(os.environ.get("FAKE_VOSK_SLOW", "0"))
PCOST = float(os.environ.get("FAKE_VOSK_PARTIAL_COST", "0"))
CALLS = {"partial": 0, "accept": 0}


def SetLogLevel(x): pass


class Model:
    def __init__(self, model_path=None, model_name=None): pass


class KaldiRecognizer:
    def __init__(self, model, rate):
        self.rate, self.samples, self.words, self.cur, self.silence = rate, 0, [], None, 0.0

    def SetWords(self, x): pass
    def SetPartialWords(self, x): pass

    def _close(self):
        if self.cur:
            self.words.append({"word": VOCAB[self.cur["k"] % len(VOCAB)], "start": self.cur["start"],
                               "end": self.cur["end"], "conf": 0.9})
            self.cur = None

    def AcceptWaveform(self, data):
        CALLS["accept"] += 1
        if SLOW:
            time.sleep(SLOW)
        a = np.frombuffer(data, dtype=np.int16).astype(np.float64) / 32768
        t0 = self.samples / self.rate
        self.samples += len(a)
        t1 = self.samples / self.rate
        rms = np.sqrt(np.mean(a * a)) if len(a) else 0
        db = 20 * np.log10(rms) if rms > 0 else -90
        if db > -45:
            spec = np.abs(np.fft.rfft(a * np.hanning(len(a))))
            f = np.argmax(spec) * self.rate / len(a)
            k = int(round((f - 300) / 60))
            if self.cur and self.cur["k"] == k:
                self.cur["end"] = t1
            else:
                self._close()
                self.cur = {"k": k, "start": t0, "end": t1}
            self.silence = 0.0
        else:
            self._close()
            self.silence += len(a) / self.rate
        return bool(self.words) and self.cur is None and self.silence >= 1.5

    def _res(self):
        r = {"text": " ".join(w["word"] for w in self.words), "result": self.words}
        self.words = []
        return json.dumps(r)

    def Result(self):
        return self._res()

    def FinalResult(self):
        self._close()
        self.silence = 0.0
        return self._res()

    def PartialResult(self):
        CALLS["partial"] += 1
        pw = list(self.words)
        if self.cur:
            pw.append({"word": VOCAB[self.cur["k"] % len(VOCAB)], "start": self.cur["start"], "end": self.cur["end"], "conf": 0.9})
        if PCOST:
            time.sleep(PCOST * len(pw))
        return json.dumps({"partial": " ".join(w["word"] for w in pw), "partial_result": pw})
