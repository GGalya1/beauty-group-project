# Simulation tests for the listener

No microphones, no Vosk model needed (only `numpy`). `stubs/` contains a fake `vosk` (a "word" is a tone burst,
its pitch says which word), a fake `sounddevice` (plays WAV files as live microphones) and a tiny fake VADER.

```bash
cd listener/tests
python make_conversation.py                     # a.wav / b.wav: two people, crosstalk, a 21 s monologue, room noise
python run.py ../listener.py --file A=a.wav --file B=b.wav --fast --json --no-save > out.jsonl
python score.py out.jsonl                       # which words went to whom (should be 56/56, 0 wrong)

# live microphones in real time, on a simulated slow computer:
#   Linux/macOS:  FAKE_SD_FILES="0=a.wav,1=b.wav" FAKE_VOSK_SLOW=0.03 FAKE_VOSK_PARTIAL_COST=0.006 \
#                 python run.py ../listener.py --mic A=0 --mic B=1 --json --no-save | python stamp.py > slow.jsonl
#   (stop with Ctrl+C after ~40 s)
python latency.py slow.jsonl                    # how long after a word module 3 receives it
```
`FAKE_VOSK_SLOW` = extra seconds per 100 ms block, `FAKE_VOSK_PARTIAL_COST` = seconds per word for every live preview,
`QUEUE_S=2` = smaller audio queue (to see audio being skipped quickly).

One stereo receiver for both people (like the DJI Mic Mini 2 in mode S): a.wav on the left channel, b.wav on the right.
```bash
FAKE_SD_STEREO="2=a.wav+b.wav" python run.py ../listener.py --mic A=2:L --mic B=2:R --json --no-save > st.jsonl
python score.py st.jsonl                        # same result as with two microphones
# FAKE_SD_STALL=6 ...  the first stream stops after 6 s (a dropout): both channels must reconnect
```
