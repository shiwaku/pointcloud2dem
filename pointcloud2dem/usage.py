"""Sample the process tree and the temporary point/TIN workspace for a run."""

import os
from contextlib import suppress
from pathlib import Path
from threading import Event, Thread
from time import monotonic

import psutil


class Usage:
    def __init__(self):
        self.process = psutil.Process()
        self.started = monotonic()
        self.rss = self.work = 0
        self.temp = None
        self.stop = Event()
        self.thread = Thread(target=self._measure, daemon=True)

    def _memory(self):
        with suppress(psutil.Error, OSError):
            rss = self.process.memory_info().rss
            for child in self.process.children(recursive=True):
                with suppress(psutil.Error, OSError):
                    rss += child.memory_info().rss
            self.rss = max(self.rss, rss)

    def sample_disk(self):
        # A temporary file may disappear between enumeration and stat().
        if not self.temp:
            return
        size = 0
        for folder, _, files in os.walk(self.temp):
            for name in files:
                with suppress(OSError):
                    size += (Path(folder) / name).stat().st_size
        self.work = max(self.work, size)

    def _measure(self):
        n = 0
        while not self.stop.wait(0.25):
            self._memory()
            n += 1
            if n % 8 == 0:
                self.sample_disk()

    def __enter__(self):
        self._memory()
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()

    def report(self):
        self._memory()
        return {
            "elapsed_s": round(monotonic() - self.started, 3),
            "peak_rss_sampled_bytes": self.rss,
            "peak_point_workspace_sampled_bytes": self.work,
        }
