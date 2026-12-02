#!/usr/bin/env python3
"""
Word Bubbles - starts everything with one command.

    python start.py              first time: choose the two microphones + calibrate, then start
    python start.py --setup      choose microphones / calibrate again
    python start.py --test       no microphones: type sentences, see the bubbles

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
    "mics": {},                      # filled by the setup
    "calibration": None,             # filled by the setup
    "screens": 2,                    # display windows to open
    "listener_args": [],             # extra options for listener.py, e.g. ["--record"]
    "bridge_args": [],               # extra options for bridge.py, e.g. ["--mode", "final"]
    "display_port": 8765,
    "listener_port": 8766,
}
ROLES = [("A", "person A, e.g. the laptop's own microphone"),
         ("B", "person B, e.g. the Sony headphones")]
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


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG.exists():
        try:
            cfg.update(json.loads(CONFIG.read_text(encoding="utf-8")))
        except json.JSONDecodeError as e:
            sys.exit(f"{CONFIG} is not valid JSON ({e}). Fix it or delete it to run the setup again.")
    return cfg


def save_config(cfg: dict) -> None:
    CONFIG.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ----------------------------------------------------------------------------- microphones
def input_devices(all_apis: bool = False) -> list[dict]:
    """Input devices. On Windows every mic is listed once per audio API; by default only the default API is shown."""
    import sounddevice as sd

    devices = sd.query_devices()
    default_in = sd.default.device[0] if sd.default.device[0] is not None and sd.default.device[0] >= 0 else None
    default_api = devices[default_in]["hostapi"] if default_in is not None else None
    out = []
    for i, d in enumerate(devices):
        if d["max_input_channels"] < 1 or ALIAS_DEVICE.search(d["name"]):
            continue
        if not all_apis and default_api is not None and d["hostapi"] != default_api:
            continue
        out.append({"index": i, "name": d["name"], "hostapi": sd.query_hostapis(d["hostapi"])["name"],
                    "rate": int(d["default_samplerate"]), "default": i == default_in})
    return out


def resolve_mic(saved: dict) -> int | None:
    """Device numbers can change after a reboot or re-plugging, so the mic is found again by its name."""
    devs = input_devices(all_apis=True)
    for d in devs:
        if d["name"] == saved["name"] and d["hostapi"] == saved["hostapi"]:
            return d["index"]
    for d in devs:
        if d["name"] == saved["name"]:
            return d["index"]
    return None


def choose_mics(cfg: dict, all_apis: bool) -> None:
    devs = input_devices(all_apis)
    if len(devs) < 2:
        say("\nFound fewer than two microphones:")
        for d in devs:
            say(f"   {d['name']}")
        sys.exit("Connect / pair the second microphone (for Bluetooth headphones: pair and connect them first),"
                 " then run  python start.py --setup")
    say("\nMicrophones on this computer:\n")
    for k, d in enumerate(devs, 1):
        tag = "   (system default)" if d["default"] else ""
        say(f"  {k:>2})  {d['name']}   [{d['hostapi']}]{tag}")
    say("\n  Bluetooth headphones usually appear as 'Headset' or 'Hands-Free'.")
    say("  Not in the list? Run  python start.py --setup --all-devices")
    mics, used = {}, set()
    for role, hint in ROLES:
        while True:
            raw = input(f"\nNumber of the microphone for {hint}: ").strip()
            # the same physical mic can be listed several times (once per audio API): compare names, not numbers
            if raw.isdigit() and 1 <= int(raw) <= len(devs) and devs[int(raw) - 1]["name"] not in used:
                d = devs[int(raw) - 1]
                used.add(d["name"])
                mics[role] = {"name": d["name"], "hostapi": d["hostapi"]}
                break
            say("  Please type one of the numbers above (a different one for each person).")
    cfg["mics"], cfg["calibration"] = mics, None
    save_config(cfg)
    say(f"\nSaved to {CONFIG.name}:  A = {mics['A']['name']},  B = {mics['B']['name']}")


def mic_args(cfg: dict) -> list[str]:
    names = [m["name"] for m in cfg["mics"].values()]
    for name in names:
        if ALIAS_DEVICE.search(name):
            sys.exit(f"'{name}' is not a real microphone, only another name for the default one: both people would"
                     " be recorded by the same mic.\nChoose two different microphones with:  python start.py --setup")
    if len(set(names)) < len(names):
        sys.exit("Both people use the same microphone. Choose two different ones with:  python start.py --setup")
    args = []
    for role, saved in cfg["mics"].items():
        idx = resolve_mic(saved)
        if idx is None:
            sys.exit(f"Microphone {role} ({saved['name']}) is not connected.\n"
                     "Connect it, or choose again with:  python start.py --setup")
        args += ["--mic", f"{role}={idx}"]
    return args


def run_calibration(cfg: dict) -> None:
    say("\n--- Calibration (about 20 seconds) ---------------------------------------------")
    say("Both people sit where they will sit in the experiment, wearing/using their microphone.")
    proc = subprocess.run([PY, str(LISTENER), "--calibrate", "--json"] + mic_args(cfg),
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
    cfg["calibration"] = result
    save_config(cfg)
    if result["quality"] == "poor":
        say("\nCalibration quality is POOR - see the hint above. You can start anyway and redo it with --setup.")


def calibration_args(cfg: dict) -> list[str]:
    cal = cfg.get("calibration")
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


def open_windows(display_url: str, screens: int, monitor_url: str | None) -> None:
    chromium = find_chromium()
    for _ in range(screens):
        if chromium:  # separate app windows without address bar: easy to drag to a monitor and press F11
            subprocess.Popen(chromium + ["--new-window", f"--app={display_url}"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            webbrowser.open_new(display_url)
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
    ap.add_argument("--setup", action="store_true", help="choose the microphones and calibrate again")
    ap.add_argument("--calibrate", action="store_true", help="only redo the calibration")
    ap.add_argument("--all-devices", action="store_true", help="setup: list microphones of all audio APIs")
    ap.add_argument("--test", action="store_true", help="no microphones: type sentences into the console")
    ap.add_argument("--no-browser", action="store_true", help="don't open browser windows")
    args = ap.parse_args()

    check_requirements(need_mics=not args.test)
    ensure_nrc()
    cfg = load_config()

    if not args.test:
        if args.setup or len(cfg.get("mics", {})) < 2:
            choose_mics(cfg, args.all_devices)
            if input("\nCalibrate now? Recommended. [Y/n] ").strip().lower() not in ("n", "no"):
                run_calibration(cfg)
        elif args.calibrate:
            run_calibration(cfg)
        if not cfg.get("calibration"):
            say("\nNOTE: the microphones are not calibrated. Without calibration the program may assign words to the"
                "\n      wrong person or drop them as 'crosstalk'. Recommended:  python start.py --calibrate")

    dport, lport = cfg["display_port"], cfg["listener_port"]
    display_url = f"http://localhost:{dport}/?ws=ws://localhost:{dport}"
    bridge_cmd = [PY, str(BRIDGE), "--port", str(dport), "--listener", f"ws://localhost:{lport}"] + cfg["bridge_args"]
    procs = []
    try:
        if args.test:
            bridge_cmd.append("--type")
        else:
            listener_cmd = ([PY, str(LISTENER), "--port", str(lport)] + mic_args(cfg)
                            + calibration_args(cfg) + cfg["listener_args"])
            say("\nStarting the listener (loading the speech model can take ~10 s) ...")
            procs.append(subprocess.Popen(listener_cmd, stdin=subprocess.DEVNULL))
        procs.append(subprocess.Popen(bridge_cmd))   # the bridge keeps the console input: /clear, /pause ...

        if not wait_for_port(dport, procs, 30):
            raise SystemExit("The bridge did not start - see the messages above.")
        if not args.test and not wait_for_port(lport, procs, 180):
            raise SystemExit("The listener did not start - see the messages above.")
        if not args.no_browser:
            open_windows(display_url, cfg["screens"], None if args.test else f"http://localhost:{lport}")
        say("\n" + "=" * 70)
        say(f" Running. Display: {display_url}")
        if not args.test:
            say(f" Live transcript for the experimenter: http://localhost:{lport}")
        say(" Drag one display window to each monitor and press F11 in it.")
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
