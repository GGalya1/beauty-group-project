"""Synthetic two-person conversation for the listener tests. Writes a.wav (mic A) and b.wav (mic B) + expected.json."""
import json, sys, wave
import numpy as np
sys.path.insert(0, "stubs")
from vosk import VOCAB

RATE, WORD, GAP = 16000, 0.35, 0.15
OWN, OTHER, NOISE = -20.0, -32.0, -55.0   # dBFS: speaker on own mic, on the other mic, room noise

script = [  # (start, speaker, words)
    (1.0, "A", "you are so stupid"),
    (3.3, "B", "thank you great idea"),          # B answers 0.3 s after A: both mics hear both
    (7.5, "A", "i love this"),
    (9.5, "B", " ".join(["we talk really maybe today well"] * 7)),   # ~21 s monologue, only short pauses
    (20.05, "A", "okay"),                        # A says something while B is talking
    (32.0, "A", "not bad"),
]
total = 36.0
n = int(total * RATE)
rng = np.random.default_rng(1)
mics = {s: rng.normal(0, 10 ** (NOISE / 20) * np.sqrt(2) / 2 * 1.0, n) for s in "AB"}
expected = []
for start, who, text in script:
    t = start
    for i, w in enumerate(text.split()):
        k = VOCAB.index(w)
        f = 300 + 60 * k
        s0, s1 = int(t * RATE), int((t + WORD) * RATE)
        tt = np.arange(s1 - s0) / RATE
        tone = np.sin(2 * np.pi * f * tt) * np.sqrt(2)
        env = np.minimum(1, np.minimum(tt, tt[::-1]) / 0.02)
        for m in "AB":
            lvl = OWN if m == who else OTHER
            mics[m][s0:s1] += tone * env * 10 ** (lvl / 20)
        expected.append({"speaker": who, "word": w, "start": round(t, 2)})
        t += WORD + GAP + (0.3 if (i + 1) % 6 == 0 else 0)
for m in "AB":
    with wave.open(f"{m.lower()}.wav", "wb") as wf:
        wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(RATE)
        wf.writeframes((np.clip(mics[m], -1, 1) * 32767).astype(np.int16).tobytes())
json.dump(expected, open("expected.json", "w"))
print(len(expected), "words,", total, "s")
