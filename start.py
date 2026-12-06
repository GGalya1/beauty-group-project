#!/usr/bin/env python3
"""
Word Bubbles - starts everything with one command.

    python start.py              choose today's microphone setup, (first time: choose devices + calibrate), start
    python start.py --mics dji   skip the question: legacy | dji | warmbox
    python start.py --setup      choose the devices of a setup / calibrate again
    python start.py --test       no microphones: type sentences, see the bubbles

Microphone setups (each remembers its own devices and calibration in config.json):
    legacy    laptop's built-in microphone + Sony Bluetooth headphones (two separate devices)
    dji       DJI Mic Mini 2: ONE USB receiver, transmitter 1 = person A (left channel), 2 = person B (right)
    warmbox   Warm Box wireless lavalier mics: one receiver (stereo) or two receivers (one per mic)

What runs:
    listener/listener.py   microphones -> text                 (live transcript: http://localhost:8766)
    bridge/bridge.py       text -> words, style, size -> screens
    display/interface.html the bubbles, opened in two browser windows (one per monitor)

Stop everything with Ctrl+C.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.json"
LISTENER = ROOT / "listener" / "listener.py"
BRIDGE = ROOT / "bridge" / "bridge.py"
PY = sys.executable

DEFAULT_CONFIG = {
    "setup": None,                   # microphone setup used last time: "legacy", "dji" or "warmbox"
    "setups": {},                    # per setup: {"mics": {...}, "calibration": {...}}, filled by the setup
    "screens": 2,                    # display windows to open
    "record": "conditions",          # audio: "conditions" = one WAV per condition and person (Play .. time up),
                                     # "always" = everything from start to stop, false = no recording
    "listener_args": [],             # extra options for listener.py, e.g. ["--min-confidence", "0.5"]
    "bridge_args": [],               # extra options for bridge.py, e.g. ["--mode", "final"]
    "display_port": 8765,
    "listener_port": 8766,
}
ROLES = ["A", "B"]

# kind "two":    two separate devices, one per person
# kind "stereo": ONE receiver for both people, left channel = person A, right channel = person B
# kind "ask":    ask whether one receiver (stereo) or two receivers are used
SETUPS = {
    "legacy": {
        "title": "Laptop microphone + Sony headphones (old setup)",
        "kind": "two",
        "hints": {"A": "person A, e.g. the laptop's own microphone",
                  "B": "person B, e.g. the Sony headphones (Bluetooth: 'Headset' / 'Hands-Free')"},
        "check": "Sony headphones paired and connected; laptop placed close to person A.",
        "tips": ["Bluetooth headphones: pair and connect them first. They appear as 'Headset' or 'Hands-Free'.",
                 "Make sure no other app (Zoom, Teams) uses the headphones' microphone."],
    },
    "dji": {
        "title": "DJI Mic Mini 2 (one receiver, two transmitters)",
        "kind": "stereo",
        "match": r"dji|mic ?mini",
        "check": "receiver plugged in, mode S (Stereo); transmitter 1 -> person A, transmitter 2 -> person B.",
        "tips": ["Plug the receiver into the laptop (USB-C) and switch both transmitters on.",
                 "Recording mode must be S (Stereo): then transmitter 1 arrives on the LEFT channel (= person A)"
                 " and transmitter 2 on the RIGHT channel (= person B). In mode M or Ms both people are mixed"
                 " together and cannot be told apart.",
                 "Mark the transmitters 'A' and 'B' with tape. Clip each one on the chest, ~20 cm below the mouth.",
                 "Noise cancellation on or off - but the same in every session."],
    },
    "warmbox": {
        "title": "Warm Box wireless lavalier mics",
        "kind": "ask",
        "match": r"warm|wireless|lavalier|lapel|usb",
        "check": "receiver(s) plugged in, both mics switched on, reverb OFF.",
        "tips": ["Switch the REVERB effect OFF on both mics: it smears speech and makes recognition worse."
                 " Noise reduction on or off - but the same in every session.",
                 "Clip each mic on the chest, ~20 cm below the mouth.",
                 "One receiver for both mics: whether it sends them on separate channels (stereo) depends on the"
                 " model. The calibration shows it. If it mixes them, use two receivers (one per mic) or the DJI."],
    },
}
# Windows lists the default microphone a second time under these names. Choosing one of them plus the real device
# means both people are recorded by the SAME microphone (this happened in the session of 18.11.2026).
ALIAS_DEVICE = re.compile(r"sound ?mapper|primary sound capture|prim(ä|ae)rer soundaufnahme", re.IGNORECASE)


def say(msg: str = "") -> None:
    print(msg, flush=True)


def check_requirements(need_mics: bool) -> None:
    missing = []
    for module, package in [("vaderSentiment", "vaderSentiment")] + (
            [("vosk", "vosk"), ("sounddevice", "sounddevice")] if need_mics else []):
        try:
            __import__(module)
        except ImportError:
            missing.append(package)
        except OSError as e:  # sounddevice without the PortAudio library (Linux)
            sys.exit(f"{module} could not load a system library ({e}).\nOn Linux:  sudo apt install libportaudio2")
    if missing:
        sys.exit(f"Missing Python packages: {', '.join(missing)}\nInstall them with:\n"
                 f"  {Path(PY).name} -m pip install -r {ROOT / 'requirements.txt'}")


def ensure_nrc() -> None:
    sys.path.insert(0, str(ROOT / "bridge"))
    from analyzer import download_nrc, find_nrc  # noqa: E402
    if not find_nrc():
        download_nrc()


def check_disk_space() -> None:
    """Audio: about 2 MB per minute and person (16 kHz, 16 bit) -> a 1-hour session of two people is ~230 MB."""
    free_gb = shutil.disk_usage(ROOT).free / 1e9
    if free_gb < 2:
        say(f"\nWARNING: only {free_gb:.1f} GB free on the disk of {ROOT}. Recording needs ~0.25 GB per hour"
            " and session - make space (or move old recordings to the university storage).")


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if CONFIG.exists():
        try:
            cfg.update(json.loads(CONFIG.read_text(encoding="utf-8")))
        except json.JSONDecodeError as e:
            sys.exit(f"{CONFIG} is not valid JSON ({e}). Fix it or delete it to run the setup again.")
    # config.json from before December 2026: one set of mics = the laptop mic + Sony headphones setup
    if "mics" in cfg:
        old = {"mics": cfg.pop("mics") or {}, "calibration": cfg.pop("calibration", None)}
        if old["mics"]:
            cfg["setups"].setdefault("legacy", old)
            cfg["setup"] = cfg.get("setup") or "legacy"
    cfg.pop("calibration", None)
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def get_setup(cfg: dict, name: str) -> dict:
    return cfg["setups"].setdefault(name, {"mics": {}, "calibration": None})


def is_ready(cfg: dict, name: str) -> bool:
    return len(cfg["setups"].get(name, {}).get("mics", {})) >= 2


def interactive() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


def choose_setup(cfg: dict, wanted: str | None) -> str:
    """Which microphones are used today? Asked at every start (Enter = the same as last time)."""
    if wanted:
        return wanted
    last = cfg.get("setup") if cfg.get("setup") in SETUPS else None
    names = list(SETUPS)
    if not interactive():
        return last or "legacy"
    say("\nWhich microphones are used today?\n")
    for k, name in enumerate(names, 1):
        state = "ready" if is_ready(cfg, name) else "not set up yet"
        if is_ready(cfg, name) and not cfg["setups"][name].get("calibration"):
            state = "ready, not calibrated"
        mark = ", last used" if name == last else ""
        say(f"  {k})  {SETUPS[name]['title']:<52} [{state}{mark}]")
    default = names.index(last) + 1 if last else None
    while True:
        raw = input(f"\nNumber{f' [Enter = {default}]' if default else ''}: ").strip()
        if not raw and default:
            return names[default - 1]
        if raw.isdigit() and 1 <= int(raw) <= len(names):
            return names[int(raw) - 1]
        if raw.lower() in SETUPS:
            return raw.lower()
        say(f"  Please type a number from 1 to {len(names)}.")


# ----------------------------------------------------------------------------- microphones
def input_devices(all_apis: bool = False) -> list[dict]:
    """Input devices. On Windows every mic is listed once per audio API; by default only the default API is shown.
    'nth' tells identical devices apart (e.g. two identical receivers): 0 = first one with this name and API."""
    import sounddevice as sd

    devices = sd.query_devices()
    default_in = sd.default.device[0] if sd.default.device[0] is not None and sd.default.device[0] >= 0 else None
    default_api = devices[default_in]["hostapi"] if default_in is not None else None
    out, seen = [], {}
    for i, d in enumerate(devices):
        if d["max_input_channels"] < 1 or ALIAS_DEVICE.search(d["name"]):
            continue
        api = sd.query_hostapis(d["hostapi"])["name"]
        nth = seen.get((d["name"], api), 0)
        seen[(d["name"], api)] = nth + 1
        if not all_apis and default_api is not None and d["hostapi"] != default_api:
            continue
        out.append({"index": i, "name": d["name"], "hostapi": api, "nth": nth, "channels": d["max_input_channels"],
                    "rate": int(d["default_samplerate"]), "default": i == default_in})
    return out


def resolve_mic(saved: dict) -> dict | None:
    """Device numbers can change after a reboot or re-plugging, so the mic is found again by its name."""
    devs = input_devices(all_apis=True)
    same = [d for d in devs if d["name"] == saved["name"] and d["hostapi"] == saved["hostapi"]]
    if same:
        nth = saved.get("nth", 0)
        return same[nth] if nth < len(same) else same[0]
    for d in devs:
        if d["name"] == saved["name"]:
            return d
    return None


def mic_entry(d: dict, channel: int | None = None) -> dict:
    return {"name": d["name"], "hostapi": d["hostapi"], "nth": d["nth"], "channel": channel}


def describe(m: dict) -> str:
    ch = m.get("channel")
    return m["name"] + ("" if ch is None else f" [{'left' if ch == 0 else 'right' if ch == 1 else f'channel {ch + 1}'}]")


def ask_number(prompt: str, devs: list[dict], suggest: int | None = None) -> dict:
    while True:
        raw = input(f"\n{prompt}{f' [Enter = {suggest}]' if suggest else ''}: ").strip()
        if not raw and suggest:
            raw = str(suggest)
        if raw.isdigit() and 1 <= int(raw) <= len(devs):
            return devs[int(raw) - 1]
        say("  Please type one of the numbers above.")


def stereo_receiver(devs: list[dict], what: str, match: str | None) -> dict[str, dict]:
    """One receiver for both people: left channel = A, right channel = B."""
    hits = [k for k, d in enumerate(devs, 1) if d["channels"] >= 2 and match and re.search(match, d["name"], re.I)]
    while True:
        d = ask_number(f"Number of the {what}", devs, hits[0] if len(hits) == 1 else None)
        if d["channels"] >= 2:
            say(f"  -> person A = left channel (transmitter 1), person B = right channel (transmitter 2)")
            return {"A": mic_entry(d, 0), "B": mic_entry(d, 1)}
        say(f"  '{d['name']}' delivers only ONE channel, so it cannot keep the two people apart."
            "\n  - Wrong device? Choose the receiver (it should show '2 ch')."
            "\n  - DJI: set the receiver to mode S (Stereo), unplug it and plug it in again."
            "\n  - Windows: Settings > Sound > the receiver > Properties: format should be '2 channels'.")
        if input("  Try another number? [Y/n] ").strip().lower() in ("n", "no"):
            sys.exit("Setup cancelled. Run  python start.py --setup  when the receiver is ready.")


def two_devices(devs: list[dict], hints: dict[str, str]) -> dict[str, dict]:
    mics: dict[str, dict] = {}
    for role in ROLES:
        while True:
            d = ask_number(f"Number of the microphone for {hints[role]}", devs)
            if role == "B" and d["index"] == mics["A"]["index"]:
                if d["channels"] >= 2 and input(
                        f"  Same device as person A. It has {d['channels']} channels - use the LEFT channel for A"
                        " and the RIGHT channel for B (stereo receiver)? [y/N] ").strip().lower() in ("y", "yes"):
                    return {"A": mic_entry(d, 0), "B": mic_entry(d, 1)}
                say("  Every person needs their own microphone - choose a different number.")
                continue
            if role == "B" and d["name"] == mics["A"]["name"] and d["hostapi"] != mics["A"]["hostapi"]:
                say("  That is the same microphone as person A (only under another audio API) - choose another.")
                continue
            mics[role] = d
            break
    return {r: mic_entry(d) for r, d in mics.items()}


def choose_mics(cfg: dict, name: str, all_apis: bool) -> None:
    spec, setup = SETUPS[name], get_setup(cfg, name)
    devs = input_devices(all_apis)
    say(f"\n--- Setup: {spec['title']} ---")
    for tip in spec["tips"]:
        say(f"  * {tip}")
    if not devs:
        sys.exit("\nNo microphone found. Connect the microphones / receiver, then run  python start.py --setup")
    say("\nMicrophones on this computer:\n")
    for k, d in enumerate(devs, 1):
        tag = "   (system default)" if d["default"] else ""
        say(f"  {k:>2})  {d['name']}   [{d['hostapi']}, {d['channels']} ch]{tag}")
    say("\n  Not in the list? Connect it, then run  python start.py --setup --all-devices")

    kind = spec["kind"]
    if kind == "ask":
        while True:
            raw = input("\nHow many Warm Box receivers are plugged in? 1 = one for both mics, 2 = one per mic: ").strip()
            if raw in ("1", "2"):
                kind = "stereo" if raw == "1" else "two"
                break
            say("  Please type 1 or 2.")
    if kind == "stereo":
        mics = stereo_receiver(devs, "receiver" if name != "dji" else "DJI receiver", spec.get("match"))
    else:
        if len(devs) < 2 and not any(d["channels"] >= 2 for d in devs):
            sys.exit("Found fewer than two microphones. Connect / pair the second one, then run"
                     "  python start.py --setup")
        hints = spec.get("hints") or {"A": "person A (the receiver of mic A)", "B": "person B (the receiver of mic B)"}
        mics = two_devices(devs, hints)
    setup["mics"], setup["calibration"] = mics, None
    save_config(cfg)
    say(f"\nSaved to {CONFIG.name} ({name}):  A = {describe(mics['A'])},  B = {describe(mics['B'])}")


def mic_args(setup: dict) -> list[str]:
    mics = setup["mics"]
    for m in mics.values():
        if ALIAS_DEVICE.search(m["name"]):
            sys.exit(f"'{m['name']}' is not a real microphone, only another name for the default one: both people"
                     " would be recorded by the same mic.\nChoose two different microphones with:"
                     "  python start.py --setup")
    entries = list(mics.values())
    for i, a in enumerate(entries):
        for b in entries[i + 1:]:
            same_device = a["name"] == b["name"] and (a["hostapi"] != b["hostapi"]
                                                      or a.get("nth", 0) == b.get("nth", 0))
            if same_device and (a.get("channel") is None or b.get("channel") is None
                                or a.get("channel") == b.get("channel")):
                sys.exit("Both people use the same microphone. Choose two different ones with:"
                         "  python start.py --setup")
    args = []
    for role, saved in mics.items():
        d = resolve_mic(saved)
        if d is None:
            sys.exit(f"Microphone {role} ({saved['name']}) is not connected.\n"
                     "Connect it, or choose again with:  python start.py --setup")
        ch = saved.get("channel")
        if ch is not None and d["channels"] <= ch:
            sys.exit(f"'{d['name']}' delivers {d['channels']} channel(s) right now, but person {role} needs the "
                     f"{'right' if ch == 1 else f'channel {ch + 1}'} one. Is the receiver in Stereo mode (DJI: 'S')?"
                     " Unplug it and plug it in again.")
        args += ["--mic", f"{role}={d['index']}" + ("" if ch is None else ":" + {0: "L", 1: "R"}.get(ch, str(ch + 1)))]
    return args


def run_calibration(cfg: dict, name: str, swap_offered: bool = False) -> None:
    setup = get_setup(cfg, name)
    say("\n--- Calibration (about 20 seconds) ---------------------------------------------")
    say("Both people sit where they will sit in the experiment, wearing/using their microphone.")
    proc = subprocess.run([PY, str(LISTENER), "--calibrate", "--json"] + mic_args(setup),
                          stdout=subprocess.PIPE, text=True)
    result = None
    for line in proc.stdout.splitlines():
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if data.get("type") == "calibration":
            result = data
    if proc.returncode != 0 or not result:
        say("Calibration did not finish. You can still start; the crosstalk filter then uses no correction."
            "\nRun it again later with:  python start.py --setup")
        return
    if result.get("swapped") and not swap_offered:
        if input("\nA and B are swapped. Swap them now and calibrate once more? [Y/n] ").strip().lower() not in (
                "n", "no"):
            setup["mics"] = {"A": setup["mics"]["B"], "B": setup["mics"]["A"]}
            setup["calibration"] = None
            save_config(cfg)
            say(f"Swapped:  A = {describe(setup['mics']['A'])},  B = {describe(setup['mics']['B'])}")
            run_calibration(cfg, name, swap_offered=True)
            return
    setup["calibration"] = result
    save_config(cfg)
    if result["quality"] == "poor":
        say("\nCalibration quality is POOR - see the hint above. You can start anyway and redo it with --setup.")


def calibration_args(setup: dict) -> list[str]:
    cal = setup.get("calibration")
    if not cal:
        return []
    args = [f"--offset={role}={db:+.1f}" for role, db in cal["offsets"].items() if db]
    return args + ["--crosstalk-margin", str(cal["crosstalk_margin"])]


# ----------------------------------------------------------------------------- browser windows
def find_chromium() -> list[str] | None:
    system = platform.system()
    if system == "Windows":
        roots = [os.environ.get(v, "") for v in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        for rel in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe"):
            for r in roots:
                p = Path(r) / rel
                if r and p.exists():
                    return [str(p)]
    elif system == "Darwin":
        for app in ("Google Chrome", "Microsoft Edge", "Chromium"):
            if Path(f"/Applications/{app}.app").exists():
                return ["open", "-na", app, "--args"]
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            if shutil.which(name):
                return [shutil.which(name)]
    return None


def screen_urls(display_url: str, screens: int) -> list[str]:
    """One screen behind each person, showing only that person's words. One screen: everybody's words."""
    if screens == 1:
        return [display_url]
    return [display_url + (f"&speaker={role}" if i < len(ROLES) else "")
            for i, role in zip(range(screens), ROLES + [""] * screens)]


def open_windows(display_url: str, screens: int, monitor_url: str | None) -> None:
    chromium = find_chromium()
    for url in screen_urls(display_url, screens):
        if chromium:  # separate app windows without address bar: easy to drag to a monitor and press F11
            subprocess.Popen(chromium + ["--new-window", f"--app={url}"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            webbrowser.open_new(url)
        time.sleep(0.7)
    if monitor_url:
        webbrowser.open_new_tab(monitor_url)


def wait_for_port(port: int, procs: list, timeout: float = 120) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if any(p.poll() is not None for p in procs):
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.3)
    return False


# ----------------------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mics", choices=list(SETUPS), help="microphone setup to use (otherwise asked at the start)")
    ap.add_argument("--setup", action="store_true", help="choose the devices of the setup and calibrate again")
    ap.add_argument("--calibrate", action="store_true", help="only redo the calibration")
    ap.add_argument("--all-devices", action="store_true", help="setup: list microphones of all audio APIs")
    ap.add_argument("--test", action="store_true", help="no microphones: type sentences into the console")
    ap.add_argument("--no-browser", action="store_true", help="don't open browser windows")
    args = ap.parse_args()

    check_requirements(need_mics=not args.test)
    ensure_nrc()
    cfg = load_config()

    setup = None
    if not args.test:
        name = choose_setup(cfg, args.mics)
        cfg["setup"] = name
        save_config(cfg)
        setup = get_setup(cfg, name)
        if args.setup or len(setup.get("mics", {})) < 2:
            choose_mics(cfg, name, args.all_devices)
            if input("\nCalibrate now? Recommended. [Y/n] ").strip().lower() not in ("n", "no"):
                run_calibration(cfg, name)
        elif args.calibrate:
            run_calibration(cfg, name)
        say(f"\nMicrophones: {SETUPS[name]['title']}")
        say(f"   A = {describe(setup['mics']['A'])},  B = {describe(setup['mics']['B'])}")
        say(f"   Check: {SETUPS[name]['check']}")
        if not setup.get("calibration"):
            say("\nNOTE: the microphones are not calibrated. Without calibration the program may assign words to the"
                "\n      wrong person or drop them as 'crosstalk'. Recommended:  python start.py --calibrate")

    dport, lport = cfg["display_port"], cfg["listener_port"]
    display_url = f"http://localhost:{dport}/?ws=ws://localhost:{dport}"
    panel_url = f"http://localhost:{lport}/?bridge=ws://localhost:{dport}"   # listener page + controls of the screens
    bridge_cmd = [PY, str(BRIDGE), "--port", str(dport), "--listener", f"ws://localhost:{lport}"] + cfg["bridge_args"]
    procs = []
    try:
        if args.test:
            bridge_cmd.append("--type")
        else:
            listener_cmd = ([PY, str(LISTENER), "--port", str(lport)] + mic_args(setup)
                            + calibration_args(setup) + cfg["listener_args"])
            record = cfg.get("record", "conditions")
            record = {True: "conditions", "true": "conditions"}.get(record, record)
            if "--record" in listener_cmd:
                pass                                 # given in listener_args: as written there
            elif record in ("conditions", "always"):
                listener_cmd += ["--record", record]
                check_disk_space()
            else:
                say("\nNOTE: audio is NOT recorded (\"record\": false in config.json).")
            say("\nStarting the listener (loading the speech model can take ~10 s) ...")
            procs.append(subprocess.Popen(listener_cmd, stdin=subprocess.DEVNULL))
        procs.append(subprocess.Popen(bridge_cmd))   # the bridge keeps the console input: /clear, /pause ...

        if not wait_for_port(dport, procs, 30):
            raise SystemExit("The bridge did not start - see the messages above.")
        if not args.test and not wait_for_port(lport, procs, 180):
            raise SystemExit("The listener did not start - see the messages above.")
        if not args.no_browser:
            open_windows(display_url, cfg["screens"], None if args.test else panel_url)
        say("\n" + "=" * 70)
        say(" Running. Screens:")
        for url in screen_urls(display_url, cfg["screens"]):
            who = url.rsplit("speaker=", 1)[1] if "speaker=" in url else "everybody"
            say(f"   behind {who}: {url}")
        if not args.test:
            say(f" Experimenter page (live transcript, survey QR button): {panel_url}")
        say(" Drag window 'Word Bubbles – A' to the monitor behind person A, '– B' behind B; press F11 in each.")
        say(" Type /clear, /pause, /resume here.  Ctrl+C stops everything.")
        say("=" * 70 + "\n")

        while True:
            for p in procs:
                if p.poll() is not None:
                    name = "listener" if p is procs[0] and not args.test else "bridge"
                    if p.returncode == 0:
                        raise SystemExit(f"The {name} was closed - stopping everything.")
                    raise SystemExit(f"\nThe {name} stopped with an error (exit code {p.returncode})"
                                     " - see the messages above. Stopping everything.")
            time.sleep(0.5)
    except KeyboardInterrupt:
        say("\nStopping ...")
        for p in procs:                     # Ctrl+C reaches the children too; let them save and exit
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    main()
