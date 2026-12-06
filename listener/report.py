#!/usr/bin/env python3
"""
Check a listener session afterwards: was audio lost, were words late, why were utterances ignored,
were both people recorded by the same microphone?

    python report.py                                  the newest session in transcripts/
    python report.py transcripts/20261118-144841.jsonl
    python report.py --all                            every session, one after the other

Works with transcripts of older listener versions too (some numbers are then estimated).
"""
from __future__ import annotations

import argparse
import collections
import json
import statistics as st
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def fmt(x, unit="s", nd=1):
    return "-" if x is None else f"{x:.{nd}f} {unit}".strip()


def report(path: Path) -> None:
    evs = load(path)
    print("=" * 78)
    print(f" Session {path.stem}")
    print("=" * 78)
    utts = [e for e in evs if e.get("type") in ("final", "rejected") and "start" in e]
    if not utts:
        print(" Nothing was recognised in this session.\n")
        return
    session = next((e for e in evs if e.get("type") == "session"), {})
    status = [e for e in evs if e.get("type") == "status"]
    stats = [e for e in evs if e.get("type") == "stats"]
    speakers = sorted({e["speaker"] for e in utts} | {e["speaker"] for e in status})
    devices = {e["speaker"]: e["device"] for e in status if e.get("device")}
    wall = [e["time"] for e in status + stats if e.get("time")]
    wall_len = (max(wall) - min(wall)) if len(wall) > 1 else None
    audio_len = max(e["end"] for e in utts) - min(e["start"] for e in utts)
    if not wall_len or wall_len < audio_len:   # listener was killed: no "stopped" event
        wall_len = audio_len
    if session.get("settings"):
        s = session["settings"]
        print(f" Settings: " + ", ".join(f"{k}={v}" for k, v in s.items()))
    print(f" Length:   {fmt(wall_len / 60 if wall_len else None, 'min')}")
    problems = []

    print("\n Per person:")
    for sp in speakers:
        mine = [e for e in utts if e["speaker"] == sp]
        fin = [e for e in mine if e["type"] == "final"]
        rej = collections.Counter(e.get("reason") for e in mine if e["type"] == "rejected")
        last_status = [e for e in status if e["speaker"] == sp]
        overflows = max((e.get("overflows", 0) for e in last_status), default=0)
        lost = max([e.get("lost_audio_s", 0) for e in last_status + [x for x in stats if x["speaker"] == sp]],
                   default=0)
        if not lost and overflows:   # older listener: every overflow was one lost 100 ms block
            lost = overflows * 0.1
        lags = [x["lag_s"] for x in stats if x["speaker"] == sp and x.get("lag_s") is not None]
        forced = sum(bool(e.get("forced")) for e in mine)
        dropped = sum(len(e.get("dropped_words", [])) for e in fin)
        words = sum(len(e.get("words") or e["text"].split()) for e in fin)
        print(f"  {sp}  ({devices.get(sp, '?')})")
        print(f"     shown to module 3: {len(fin)} utterances, {words} words"
              + (f"   (+ {dropped} words left out as the other person's)" if dropped else ""))
        print(f"     ignored:           " + (", ".join(f"{n}x {r}" for r, n in rej.most_common()) or "none"))
        print(f"     cut at max length: {forced}x" + ("   <- utterance end was not detected" if forced else ""))
        print(f"     audio skipped:     {fmt(lost)}" + (f"   ({overflows} driver/queue overflows)" if overflows else ""))
        if lags:
            print(f"     behind real time:  median {fmt(st.median(lags))}, max {fmt(max(lags))}")
        if lost and wall_len:
            problems.append(f"{sp}: {lost:.0f} s of audio ({lost / wall_len:.0%} of the session) was never "
                            f"recognised - the computer could not keep up. Words from that time are missing.")
        if fin and forced / max(1, len(mine)) > 0.1:
            problems.append(f"{sp}: {forced} of {len(mine)} utterances only ended at the length limit, so their "
                            f"words came very late. (Fixed in the new listener by its own pause detection.)")
        if fin:
            med = st.median(e.get("level_db") or -90 for e in fin)
            if med < -50:
                problems.append(f"{sp}: very quiet on their own microphone (median {med:.0f} dB). "
                                f"Move the mic closer / use a headset.")

    # end delay: from the end of the last word to the moment the utterance was finished
    delays = [e["time"] - e["end"] for e in utts if e.get("time") and e.get("end")]
    delays = [d for d in delays if 0 <= d < 60]
    if delays:
        print(f"\n Delay after the last word until the utterance was finished: "
              f"median {fmt(st.median(delays))}, max {fmt(max(delays))}")
        if st.median(delays) > 1.2:
            problems.append(f"Utterances were finished {st.median(delays):.1f} s after the last word (median). "
                            f"In --mode final the bubbles appear that much later.")

    # same microphone twice: the same text at the same time on two channels, with the same level
    finals = [e for e in utts if e["type"] == "final"]
    twins = 0
    for i, a in enumerate(finals):
        for b in finals[i + 1:]:
            if a["speaker"] != b["speaker"] and abs(a["start"] - b["start"]) < 0.5 \
                    and a.get("level_db") is not None and a.get("level_db") == b.get("level_db"):
                twins += 1
    warnings = [e for e in evs if e.get("type") == "warning"]
    if twins >= 3 or any(w.get("code") == "same_microphone" for w in warnings):
        problems.insert(0, f"Both channels recorded the SAME microphone ({twins} utterances appear twice with "
                           f"identical loudness). Devices: {', '.join(f'{k}={v}' for k, v in devices.items())}. "
                           f"'Microsoft Sound Mapper' is only another name for the default mic. Both channels of one "
                           f"wireless receiver (:L / :R)? Then it was not in Stereo mode (DJI: 'S').")
    if not session.get("settings", {}).get("offsets") and len(speakers) == 2:
        problems.append("No calibration offsets were used (python start.py --calibrate).")

    print("\n Verdict:")
    if problems:
        for p in problems:
            print(f"  ! {p}")
    else:
        print("  No problems found.")
    print()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*", type=Path, help="transcript files (default: the newest one)")
    ap.add_argument("--all", action="store_true", help="all sessions in transcripts/")
    args = ap.parse_args()
    files = args.files
    if not files:
        found = sorted((HERE / "transcripts").glob("*.jsonl"))
        if not found:
            sys.exit("No transcripts found in transcripts/")
        files = found if args.all else found[-1:]
    for f in files:
        report(f)


if __name__ == "__main__":
    main()
