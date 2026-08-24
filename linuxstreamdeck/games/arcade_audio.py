"""One bounded player for global Arcade refill and unlock feedback."""

from __future__ import annotations

import logging
import queue
import threading
from pathlib import Path

from ..core.audio import play_audio

log = logging.getLogger(__name__)

ASSET_ROOT = Path(__file__).resolve().parent.parent / "assets" / "arcade"
CUE_FILES = {
    "refill": ("refill.wav", 58),
    "unlock_prompt": ("unlock-prompt.wav", 48),
    "unlock_success": ("unlock-success.wav", 58),
}


class ArcadeSoundPlayer:
    def __init__(self) -> None:
        self._stop = threading.Event()
        self._queue: queue.Queue[tuple[Path, int] | None] = queue.Queue(6)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def play_refill(self) -> None:
        self.play("refill")

    def play(self, cue: str) -> None:
        item = CUE_FILES.get(str(cue))
        if item is None:
            return
        filename, volume = item
        queued = (ASSET_ROOT / filename, volume)
        with self._lock:
            if self._stop.is_set():
                return
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._worker,
                    daemon=True,
                    name="arcade-audio",
                )
                self._thread.start()
            try:
                self._queue.put_nowait(queued)
            except queue.Full:
                # Unlock feedback matters now. Never let a burst of stale
                # global cues play long after its screen has gone.
                try:
                    self._queue.get_nowait()
                    self._queue.task_done()
                except queue.Empty:
                    pass
                try:
                    self._queue.put_nowait(queued)
                except queue.Full:
                    pass

    def shutdown(self) -> None:
        with self._lock:
            if self._stop.is_set():
                return
            self._stop.set()
            thread = self._thread
        while True:
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except queue.Empty:
                break
        if thread is not None:
            self._queue.put(None)
            if thread is not threading.current_thread():
                thread.join()

    def _worker(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                path, volume = item
                play_audio(path, volume, stop_requested=self._stop.is_set)
            except Exception:
                if not self._stop.is_set():
                    log.warning("Could not play an Arcade sound", exc_info=True)
            finally:
                self._queue.task_done()
