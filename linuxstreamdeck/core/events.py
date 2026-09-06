"""Pub/sub event bus to decouple device, OBS and UI.

Emitters can run on any thread (the deck's read thread, the obs-websocket event
thread...). If a `dispatcher` is set (in the GTK app it is GLib.idle_add), every
call to the subscribers runs on the main thread.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable

log = logging.getLogger(__name__)

# Topics used across the application:
# Device-local topics also carry deck_id:str.
#   deck.key          index:int, pressed:bool   — key press on one physical deck
#   deck.connected    model:str, keys:int, columns:int, dials:int
#   deck.disconnected
#   deck.screensaver  active:bool, preview:bool, style:str
#   obs.connected
#   obs.disconnected
#   obs.outputs       recording:bool, streaming:bool
#   obs.state         what:str                  — any OBS state change
#   game.state        active:bool, game:str, name:str, phase:str, hint:str
#   game.settings                                    — preferences/record changed
#   game.request      game:str                        — switch games after release
#   game.completed    game, difficulty, won, record   — one paid run ended
#   arcade.state      balance, jackpot, unlocked, …   — wallet snapshot
#   arcade.refill     amount, balance, sound, visual  — 24-hour rescue granted
#   arcade.challenge  id, title, reward, balance      — one-time reward granted
#   configuration.changed                             — rescan durable challenges
#   action.succeeded  action:str                      — one action returned cleanly
#   twitch.auto_category enabled, paused, status, …  — detector/policy snapshot
#   page.changed      index:int, name:str
#   ui.key_image      index:int, png:bytes      — rendered image for the UI
#   ui.game_hud       png:bytes                 — Plus LCD game HUD; empty hides
#   ui.screensaver_frame size:(w,h), images:tuple[bytes|None, ...]  — RGB keys
#   status            text:str                  — messages for the status bar
#   notification      id, title, body            — quiet desktop notification


class EventBus:
    def __init__(self) -> None:
        self._subs: dict[str, list[Callable]] = {}
        self._lock = threading.Lock()
        # callable(fn) that runs fn() on the main thread; None = direct call
        self.dispatcher: Callable[[Callable], object] | None = None

    def subscribe(self, topic: str, callback: Callable) -> None:
        """callback(topic, data:dict). The '*' topic receives every event."""
        with self._lock:
            self._subs.setdefault(topic, []).append(callback)

    def unsubscribe(self, topic: str, callback: Callable) -> None:
        """Remove one callback previously registered for a topic."""
        with self._lock:
            callbacks = self._subs.get(topic)
            if callbacks is None:
                return
            self._subs[topic] = [
                registered
                for registered in callbacks
                if registered != callback
            ]
            if not self._subs[topic]:
                self._subs.pop(topic, None)

    def emit(self, topic: str, **data) -> None:
        with self._lock:
            callbacks = list(self._subs.get(topic, [])) + list(self._subs.get("*", []))
        for cb in callbacks:
            if self.dispatcher is not None:
                self.dispatcher(self._safe_call(cb, topic, data))
            else:
                self._safe_call(cb, topic, data)()

    @staticmethod
    def _safe_call(cb: Callable, topic: str, data: dict) -> Callable:
        def run():
            try:
                cb(topic, data)
            except Exception:
                log.exception("Error in subscriber of %s", topic)
            return False  # compatible with GLib.idle_add (don't repeat)

        return run


class ScopedEventBus:
    """A device-scoped facade over the process-wide EventBus.

    Device runtimes share global OBS/Twitch events, but their input and display
    events must never leak into another controller. Every emitted payload is
    tagged, and subscriptions to local topics are filtered at the facade.
    """

    LOCAL_TOPICS = frozenset({
        "deck.key",
        "deck.dial",
        "deck.touch",
        "deck.connected",
        "deck.disconnected",
        "deck.screensaver",
        "game.request",
    })

    def __init__(self, root: EventBus, deck_id: str) -> None:
        self.root = root
        self.deck_id = str(deck_id or "primary")
        self._wrappers: dict[tuple[str, Callable], Callable] = {}

    @property
    def dispatcher(self):
        return self.root.dispatcher

    def emit(self, topic: str, **data) -> None:
        data["deck_id"] = self.deck_id
        self.root.emit(topic, **data)

    def subscribe(self, topic: str, callback: Callable) -> None:
        if topic not in self.LOCAL_TOPICS:
            self.root.subscribe(topic, callback)
            return

        def scoped(received_topic: str, data: dict) -> None:
            if data.get("deck_id") == self.deck_id:
                callback(received_topic, data)

        self._wrappers[(topic, callback)] = scoped
        self.root.subscribe(topic, scoped)

    def unsubscribe(self, topic: str, callback: Callable) -> None:
        wrapped = self._wrappers.pop((topic, callback), callback)
        self.root.unsubscribe(topic, wrapped)
