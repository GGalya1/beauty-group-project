#!/usr/bin/env python3
"""
Minimal example of a program that uses the listener's output (this is how module 3 will start).

Two ways to receive events - pick one:

    # 1) over the network (listener running in another terminal)       needs: pip install websockets
    python example_consumer.py ws://localhost:8766

    # 2) through a pipe                                                  no extra packages
    python listener.py --mic A=1 --mic B=3 --json | python example_consumer.py -
"""
import asyncio
import json
import sys
from datetime import datetime


def handle(ev: dict) -> None:
    kind = ev["type"]
    if kind == "hello":
        print(f"connected to session {ev['session']}, speakers: {[c['speaker'] for c in ev['channels']]}")
    elif kind == "partial":
        # words are still being spoken; ev["words"][:ev["stable"]] will most likely not change any more
        stable = " ".join(ev["words"][:ev["stable"]])
        print(f"  {ev['speaker']} ...  {stable}")
    elif kind == "final":
        # the finished, trusted sentence with a timestamp and confidence for every word
        print(f"{ev['speaker']}: {ev['text']}   (confidence {ev['confidence']:.2f})")
        for w in ev["words"]:  # start/end are Unix timestamps (seconds), same clock for all speakers
            start = datetime.fromtimestamp(w["start"]).strftime("%H:%M:%S.%f")[:-4]
            print(f"      {w['word']:<14} at {start}  ({w['end'] - w['start']:.2f} s, conf {w['conf']:.2f})")
    elif kind == "rejected":
        # this utterance turned out to be noise / the other person's voice: undo anything shown from its partials
        print(f"  (ignore utterance {ev['utterance']}: {ev['reason']})")
    # other types ("level", "status", "session") can simply be ignored


async def from_websocket(url: str) -> None:
    import websockets  # pip install websockets

    while True:
        try:
            async with websockets.connect(url) as ws:
                async for message in ws:
                    handle(json.loads(message))
        except (OSError, websockets.ConnectionClosed):
            print("listener not reachable, retrying in 2 s ...")
            await asyncio.sleep(2)


if __name__ == "__main__":
    source = sys.argv[1] if len(sys.argv) > 1 else "ws://localhost:8766"
    try:
        if source == "-":
            for line in sys.stdin:
                if line.strip():
                    handle(json.loads(line))
        else:
            asyncio.run(from_websocket(source))
    except KeyboardInterrupt:
        pass
