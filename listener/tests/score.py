"""Compare the listener's final events with expected.json."""
import json, sys
exp = json.load(open("expected.json"))
evs = [json.loads(l) for l in open(sys.argv[1]) if l.startswith("{")]
fin = [e for e in evs if e["type"] == "final"]
rej = [e for e in evs if e["type"] == "rejected"]
t0 = min((e["start"] for e in fin + rej if "start" in e), default=0)
print(f"{'':2}{'time':>6} {'who':3} {'type':8} {'ended_by':12} text")
for e in sorted(fin + rej, key=lambda e: e.get("start", 0)):
    extra = f"  [left out: {' '.join(e['dropped_words'])}]" if e.get("dropped_words") else ""
    print(f"  {e.get('start', 0) - t0 + 0:6.1f} {e['speaker']:3} {e['type'][:3] + (':' + e['reason'] if e['type'] == 'rejected' else ''):8} "
          f"{e.get('ended_by', '-'):12} {e['text'][:70]}{extra}")
# word-level: each expected word should appear exactly once, in the right speaker's finals
got = {"A": [], "B": []}
for e in fin:
    for w in e.get("words") or [{"word": x} for x in e["text"].split()]:
        got[e["speaker"]].append(w["word"])
ok = wrong = 0
for s in "AB":
    want = [w["word"] for w in exp if w["speaker"] == s]
    have = list(got[s])
    for w in want:
        if w in have:
            have.remove(w); ok += 1
    wrong += len(have)
print(f"\n  correct words: {ok}/{len(exp)}   words given to the wrong person / extra: {wrong}")
st = [e for e in evs if e["type"] in ("stats", "warning")]
for e in st[-4:]:
    print("  ", {k: e[k] for k in e if k in ("type", "speaker", "lag_s", "lost_audio_s", "backlog_s", "message")})
