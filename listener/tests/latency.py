"""How long after a word was said did module 3 get it? (realtime runs only)"""
import json, statistics as st, sys
evs = [json.loads(l) for l in open(sys.argv[1])]
exp = json.load(open("expected.json"))
t0 = next(e for e in evs if e["type"] == "status")["time"]  # roughly the start
fin, part = [], []
seen_partial = {}
for e in evs:
    if e["type"] == "partial":
        for w in e["words"][:e["stable"] + 1]:
            seen_partial.setdefault((e["speaker"], w, e["utterance"]), e["_recv"])
    if e["type"] == "final":
        for w in e["words"]:
            fin.append(e["_recv"] - w["end"])
print(f"  final:   word end -> module 3 gets it: median {st.median(fin):.2f} s, 90% {sorted(fin)[int(len(fin)*.9)]:.2f} s, max {max(fin):.2f} s  ({len(fin)} words)")
n_p = sum(1 for e in evs if e["type"] == "partial")
print(f"  partial events: {n_p}")
ends = [e["_recv"] - e["words"][-1]["end"] for e in evs if e["type"] == "final" and e["words"]]
print(f"  end of last word -> final event: median {st.median(ends):.2f} s, max {max(ends):.2f} s  ({len(ends)} utterances)")
