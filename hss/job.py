"""Job record, log and the one-job-at-a-time lock, all under the state directory.

  job.json      the running or last job: op, running, step, steps, errors, forced, started, finished
  hss.log       one line per event, local time with the time zone
  .lock         flock held while a shutdown or start runs
"""
import fcntl
import json
import os
import threading
import time

from . import util


def save_json(path, d):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, path)


def load_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


class Job:
    def __init__(self, state_dir, echo=True):
        self.dir = state_dir
        self.file = os.path.join(state_dir, "job.json")
        self.logfile = os.path.join(state_dir, "hss.log")
        self.lockfile = os.path.join(state_dir, ".lock")
        self.echo = echo
        self._mx = threading.RLock()
        self._lk = None

    # ---- record
    def get(self):
        return load_json(self.file, {}) or {}

    def update(self, **kv):
        with self._mx:
            j = self.get()
            j.update(kv)
            save_json(self.file, j)
            return j

    def log(self, msg):
        line = f"{util.local_time()} {msg}"
        with self._mx:
            with open(self.logfile, "a") as f:
                f.write(line + "\n")
        if self.echo:
            print(line, flush=True)

    def step(self, msg):
        self.log(msg)
        with self._mx:
            j = self.get()
            self.update(step=msg[:300], steps=(j.get("steps") or []) + [[round(time.time()), msg[:200]]])

    def add_error(self, key, msg):
        with self._mx:
            self.update(errors={**(self.get().get("errors") or {}), key: msg[:300]})
        self.log(f"ERROR {key}: {msg[:300]}")

    def add_warning(self, msg):
        """Something to look at that is not a failure: the run still ends "done"."""
        with self._mx:
            self.update(warnings=(self.get().get("warnings") or []) + [msg[:300]])
        self.log(f"WARNING {msg[:300]}")

    def add_forced(self, msg):
        with self._mx:
            self.update(forced=(self.get().get("forced") or []) + [msg[:160]])

    # ---- lock
    def acquire(self):
        self._lk = open(self.lockfile, "a")
        try:
            fcntl.flock(self._lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            self._lk.close()
            self._lk = None
            return False

    def release(self):
        if self._lk:
            fcntl.flock(self._lk, fcntl.LOCK_UN)
            self._lk.close()
            self._lk = None

    def busy(self):
        """True when another process holds the lock."""
        with open(self.lockfile, "a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f, fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True

    def tail(self, offset=0, limit=200_000):
        """(new text, next offset) of the log from a byte offset; a negative offset reads the last -offset bytes."""
        try:
            size = os.path.getsize(self.logfile)
        except OSError:
            return "", 0
        if offset < 0:
            offset = max(0, size + offset)
        if offset > size:
            offset = 0
        with open(self.logfile, "rb") as f:
            f.seek(offset)
            d = f.read(limit)
        return d.decode("utf-8", "replace"), offset + len(d)
