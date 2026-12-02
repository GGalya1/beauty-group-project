"""python run.py <listener.py> [args]  - runs a listener with the fake vosk / sounddevice."""
import os, runpy, sys
sys.path.insert(0, os.path.abspath("stubs"))
path = sys.argv[1]
sys.path.insert(1, os.path.dirname(os.path.abspath(path)))
sys.argv = [path] + sys.argv[2:]
if os.environ.get("QUEUE_S"):   # make the audio queue small, to test dropping without waiting minutes
    import importlib.util
    spec = importlib.util.spec_from_file_location("listener_mod", path)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    mod.QUEUE_S = float(os.environ["QUEUE_S"])
    try:
        mod.main()
    except SystemExit:
        pass
else:
    runpy.run_path(path, run_name="__main__")
