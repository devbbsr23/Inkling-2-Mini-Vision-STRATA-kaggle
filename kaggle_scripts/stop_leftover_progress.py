# Kaggle NOTEBOOK cell - stops ONLY the leftover "progress_thread" reporter of an older cell-1 run (the source of the repeating 0.00/19.35 GB lines).
# It changes nothing else: no download, no server, no process, no file. Run it in the same notebook kernel that prints the repeated lines.
import threading
n = 0
for t in threading.enumerate():
    try:
        if getattr(t, "_target", None) is not None and t._target.__name__ == "progress_thread" and t._args:
            t._args[0].set(); n += 1; print(f"stop signal sent to leftover progress thread: {t.name}")
    except Exception as e:
        print("could not inspect thread", t.name, e)
print(f"done: {n} leftover progress thread(s) signalled" + ("" if n else " (none found in this kernel - the lines may come from another kernel/session)"))
