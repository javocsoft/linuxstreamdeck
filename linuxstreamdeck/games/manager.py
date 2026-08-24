"""Exclusive Stream Deck game session and its worker lifecycle."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from ..core.config import GameSettings
from .audio import GameSoundPlayer
from .arcade_render import paid_start_key, render_access_keys
from .catalog import DEFAULT_GAME_ID, game_info
from .common import PHASE_LOBBY, PHASE_RESULTS, EngineEvent, game_layout
from .economy import ArcadeEconomy
from .circuit_breaker import CircuitBreakerEngine
from .memory_match import MemoryMatchEngine
from .mastermind import MastermindEngine
from .minesweeper import MinesweeperEngine
from .mole_smash import MoleSmashEngine
from .neon_relay import NeonRelayEngine
from .neon_jackpot import NeonJackpotEngine
from .pulse_memory import PulseMemoryEngine
from .tic_tac_toe import TicTacToeEngine
from .render import frame_write_order, render_keys, to_png_bytes, touchscreen_hud

log = logging.getLogger(__name__)

FRAME_SECONDS = 0.05
SAVER_RELEASE_SECONDS = 2.0

_GAME_ENGINES = {
    "mole_smash": MoleSmashEngine,
    "circuit_breaker": CircuitBreakerEngine,
    "pulse_memory": PulseMemoryEngine,
    "memory_match": MemoryMatchEngine,
    "minesweeper": MinesweeperEngine,
    "tic_tac_toe": TicTacToeEngine,
    "mastermind": MastermindEngine,
    "neon_relay": NeonRelayEngine,
    "neon_jackpot": NeonJackpotEngine,
}

_SETTING_FIELDS = {
    "mole_smash": (
        "mole_difficulty",
        "mole_sound_enabled",
        "mole_volume",
        "mole_high_scores",
    ),
    "circuit_breaker": (
        "circuit_difficulty",
        "circuit_sound_enabled",
        "circuit_volume",
        "circuit_best_moves",
    ),
    "pulse_memory": (
        "pulse_difficulty",
        "pulse_sound_enabled",
        "pulse_volume",
        "pulse_high_scores",
    ),
    "memory_match": (
        "memory_difficulty",
        "memory_sound_enabled",
        "memory_volume",
        "memory_best_moves",
    ),
    "minesweeper": (
        "mines_difficulty",
        "mines_sound_enabled",
        "mines_volume",
        "mines_best_times",
    ),
    "tic_tac_toe": (
        "tic_tac_toe_difficulty",
        "tic_tac_toe_sound_enabled",
        "tic_tac_toe_volume",
        "tic_tac_toe_wins",
    ),
    "mastermind": (
        "mastermind_difficulty",
        "mastermind_sound_enabled",
        "mastermind_volume",
        "mastermind_best_attempts",
    ),
    "neon_relay": (
        "relay_difficulty",
        "relay_sound_enabled",
        "relay_volume",
        "relay_high_scores",
    ),
    "neon_jackpot": (
        "slot_difficulty",
        "slot_sound_enabled",
        "slot_volume",
        "slot_high_scores",
    ),
}


class GameManager:
    """Owns input and pixels while one built-in game is active."""

    def __init__(
        self,
        bus,
        deck,
        settings: GameSettings,
        restore: Callable[[], None],
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sound_player: GameSoundPlayer | None = None,
        economy: ArcadeEconomy | None = None,
        arcade_sound: Callable[[str], None] | None = None,
    ) -> None:
        self.bus = bus
        self.deck = deck
        self.settings = settings
        self._restore = restore
        self._monotonic = monotonic
        self._lock = threading.RLock()
        self._active = threading.Event()
        self._stop = threading.Event()
        self._shutdown = threading.Event()
        self._thread: threading.Thread | None = None
        self._finishing = False
        self._engine = None
        self._game_id = ""
        self._game_name = ""
        self._owned_down: set[int] = set()
        self._last_png: dict[int, bytes] = {}
        self._last_touch_png = b""
        self._announced_phase = ""
        self.economy = economy or ArcadeEconomy(settings.arcade, bus)
        self.economy.initialize()
        self._gate_mode = ""
        self._unlock_confirming = False
        self._next_game_id = ""
        self._run_record = False
        # Lazily created on the first session. Most controller tests and users
        # who never open Games should not pay for two idle audio workers.
        self._sound = sound_player
        self._arcade_sound = arcade_sound or (lambda _cue: None)
        self._subscriptions = (
            ("deck.disconnected", self._on_deck_disconnected),
            ("deck.connected", self._on_deck_connected),
            ("arcade.state", self._on_arcade_state),
        )
        for topic, callback in self._subscriptions:
            bus.subscribe(topic, callback)

    @property
    def active(self) -> bool:
        return self._active.is_set()

    @property
    def phase(self) -> str:
        with self._lock:
            if self._gate_mode:
                return self._gate_mode
            return self._engine.phase if self._engine is not None else ""

    @property
    def game_id(self) -> str:
        with self._lock:
            return self._game_id

    @property
    def game_name(self) -> str:
        with self._lock:
            return self._game_name

    def start(self, game_id: str = DEFAULT_GAME_ID) -> bool:
        info = game_info(game_id)
        engine_type = _GAME_ENGINES.get(str(game_id))
        fields = _SETTING_FIELDS.get(str(game_id))
        if (
            info is None
            or engine_type is None
            or fields is None
            or self._shutdown.is_set()
        ):
            return False
        with self._lock:
            if self._active.is_set() or self._finishing:
                return False
            layout = self._layout()
            if layout.key_count < info.minimum_keys:
                self.bus.emit(
                    "status",
                    text=(
                        f"{info.name} needs at least {info.minimum_keys} display keys; "
                        f"this deck has {layout.key_count}"
                    ),
                )
                return False
            if self._sound is None:
                self._sound = GameSoundPlayer(self._sound_error)
            difficulty_field, sound_field, _volume_field, scores_field = fields
            difficulty = getattr(self.settings, difficulty_field)
            score_key = f"{layout.score_id}:{difficulty}"
            scores = getattr(self.settings, scores_field)
            engine_kwargs = {
                "difficulty": difficulty,
                "sound_enabled": getattr(self.settings, sound_field),
                "high_score": scores.get(score_key, 0),
                "now": self._monotonic(),
            }
            if info.id == "neon_jackpot":
                engine_kwargs.update(
                    credits=self.economy.balance,
                    jackpot=self.economy.jackpot,
                    jackpot_progress=self.economy.jackpot_progress,
                )
            self._engine = engine_type(layout, **engine_kwargs)
            self._game_id = info.id
            self._game_name = info.name
            self._stop.clear()
            self._owned_down.clear()
            self._last_png.clear()
            self._last_touch_png = b""
            self._announced_phase = PHASE_LOBBY
            self._gate_mode = (
                "" if self.economy.is_unlocked(info.id) else "locked"
            )
            self._unlock_confirming = False
            self._next_game_id = ""
            self._run_record = False
            self._active.set()
            self._suppress_saver(True)
            stop_saver = getattr(self.deck, "stop_screensaver", None)
            if callable(stop_saver):
                stop_saver()
            self._thread = threading.Thread(
                target=self._loop,
                daemon=True,
                name=f"game-{info.id}",
            )
            self._thread.start()
        self._emit_state(True, self._gate_mode or PHASE_LOBBY)
        return True

    def stop(self) -> bool:
        if not self._active.is_set():
            return False
        self._stop.set()
        return True

    def adopt_settings(self, settings: GameSettings) -> None:
        """Follow a configuration object replaced by import or backup restore."""
        with self._lock:
            self.settings = settings
            self.economy.adopt(settings.arcade)

    def handle_key(self, index: int, pressed: bool) -> bool:
        """Consume both edges of every press that began inside the game."""
        index = int(index)
        with self._lock:
            if pressed and self._active.is_set():
                self._owned_down.add(index)
                self._press_locked(index)
                return True
            if not pressed and index in self._owned_down:
                self._owned_down.discard(index)
                return True
            return self._active.is_set()

    def press_virtual(self, index: int) -> bool:
        with self._lock:
            if not self._active.is_set():
                return False
            self._press_locked(int(index))
            return True

    def handle_dial(self, index: int, direction: str, ticks: int = 1) -> bool:
        """Give an active game first refusal of a Plus dial or strip gesture."""
        with self._lock:
            if not self._active.is_set():
                return False
            engine = self._engine
            handler = getattr(engine, "dial", None)
            if callable(handler):
                events = handler(
                    int(index),
                    str(direction),
                    int(ticks),
                    self._monotonic(),
                )
                self._handle_events_locked(events)
            # Every game owns the whole device during its session. A game that
            # ignores dials must not leak the gesture to a configured action.
            return True

    def shutdown(self) -> None:
        self._shutdown.set()
        self._stop.set()
        for topic, callback in self._subscriptions:
            self.bus.unsubscribe(topic, callback)
        self._subscriptions = ()
        with self._lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        with self._lock:
            sound = self._sound
            self._sound = None
        if sound is not None:
            sound.shutdown()

    def _layout(self):
        return game_layout(
            int(getattr(self.deck, "key_count", 15)),
            int(getattr(self.deck, "columns", 5)),
            bool(getattr(self.deck, "dial_count", 0)),
        )

    def _press_locked(self, index: int) -> None:
        engine = self._engine
        if engine is None:
            return
        if self._gate_mode:
            self._press_gate_locked(index)
            return
        info = game_info(self._game_id)
        if (
            info is not None
            and info.play_cost
            and engine.phase in (PHASE_LOBBY, PHASE_RESULTS)
            and index == self._run_start_key(engine)
        ):
            if not self.economy.spend(info.play_cost, f"play:{info.id}"):
                self._gate_mode = "funds"
                self._unlock_confirming = False
                self._last_png.clear()
                self.bus.emit(
                    "status",
                    text=(
                        f"{info.name} costs {info.play_cost} Sparks; "
                        f"you have {self.economy.balance}"
                    ),
                )
                self._emit_state(True, "funds")
                return
            self._run_record = False
        events = engine.press(index, self._monotonic())
        self._handle_events_locked(events)

    def _press_gate_locked(self, index: int) -> None:
        engine = self._engine
        info = game_info(self._game_id)
        if engine is None or info is None:
            return
        layout = engine.layout
        if index == layout.exit_key:
            if self._gate_mode == "funds" and self.economy.is_unlocked(info.id):
                self._gate_mode = ""
                self._last_png.clear()
                self._emit_state(True, engine.phase)
            else:
                self._stop.set()
            return
        if index == layout.difficulty_key or (
            self._gate_mode == "funds" and index == layout.start_key
        ):
            self._next_game_id = "neon_jackpot"
            self._stop.set()
            return
        if self._gate_mode != "locked" or index != layout.start_key:
            return
        if self.economy.balance < info.unlock_cost:
            self._gate_mode = "funds"
            self._unlock_confirming = False
            self._last_png.clear()
            self.bus.emit(
                "status",
                text=(
                    f"Unlocking {info.name} needs {info.unlock_cost} Sparks; "
                    f"you have {self.economy.balance}"
                ),
            )
            self._emit_state(True, "funds")
            return
        if not self._unlock_confirming:
            self._unlock_confirming = True
            self._last_png.clear()
            self._play_arcade_sound("unlock_prompt")
            self.bus.emit(
                "status",
                text=f"Press UNLOCK again to spend {info.unlock_cost} Sparks",
            )
            return
        if self.economy.unlock(info.id):
            self._gate_mode = ""
            self._unlock_confirming = False
            self._last_png.clear()
            self._play_arcade_sound("unlock_success")
            self.bus.emit(
                "status",
                text=f"{info.name} unlocked permanently",
            )
            self._emit_state(True, engine.phase)

    def _loop(self) -> None:
        try:
            deadline = self._monotonic() + SAVER_RELEASE_SECONDS
            while (
                bool(getattr(self.deck, "screensaver_active", False))
                and self._monotonic() < deadline
                and not self._stop.wait(0.02)
            ):
                pass
            while not self._stop.is_set() and not self._shutdown.is_set():
                started = self._monotonic()
                with self._lock:
                    engine = self._engine
                    if engine is None:
                        break
                    events = engine.tick(started)
                    self._handle_events_locked(events)
                    snapshot = engine.snapshot(started)
                if self._stop.is_set():
                    break
                self._paint(snapshot)
                remaining = FRAME_SECONDS - (self._monotonic() - started)
                if remaining > 0:
                    self._stop.wait(remaining)
        except Exception:
            name = self.game_name or "The game"
            log.exception("%s session failed", name)
            self.bus.emit("status", text=f"{name} stopped after an unexpected error")
        finally:
            self._finish()

    def _handle_events_locked(self, events: tuple[EngineEvent, ...]) -> None:
        engine = self._engine
        if engine is None:
            return
        fields = _SETTING_FIELDS.get(self._game_id)
        if fields is None:
            return
        difficulty_field, sound_field, volume_field, scores_field = fields
        persist = False
        for event in events:
            if event.exit_requested:
                self._stop.set()
            if event.settings_changed:
                setattr(self.settings, difficulty_field, engine.difficulty)
                setattr(self.settings, sound_field, engine.sound_enabled)
                scores = getattr(self.settings, scores_field)
                engine.set_high_score(scores.get(engine.score_key, 0))
                persist = True
            if event.high_score_changed:
                scores = getattr(self.settings, scores_field)
                scores[engine.score_key] = engine.high_score
                persist = True
                self._run_record = True
            if (
                event.sparks_delta
                or event.jackpot_value is not None
                or event.jackpot_progress is not None
            ):
                self.economy.apply_jackpot(
                    event.sparks_delta,
                    event.jackpot_value,
                    event.jackpot_progress,
                )
                # The engine has already applied the same delta. Re-syncing
                # makes the persisted wallet authoritative if a rescue or
                # challenge arrived between two spins.
                if self._game_id == "neon_jackpot":
                    engine.credits = self.economy.balance
                    engine.jackpot = self.economy.jackpot
                    engine.jackpot_progress = self.economy.jackpot_progress
            if event.cue and engine.sound_enabled:
                if self._sound is not None:
                    self._sound.play(
                        self._game_id,
                        event.cue,
                        getattr(self.settings, volume_field),
                    )
        if persist:
            self.bus.emit("game.settings")
        if engine.phase != self._announced_phase:
            if engine.phase == PHASE_RESULTS:
                self.bus.emit(
                    "game.completed",
                    game=self._game_id,
                    difficulty=engine.difficulty,
                    won=self._completed_as_win(engine),
                    record=self._run_record,
                )
            self._announced_phase = engine.phase
            self._emit_state(True, engine.phase)

    def _paint(self, snapshot) -> None:
        size = tuple(self.deck.image_size)
        with self._lock:
            gate_mode = self._gate_mode
            confirming = self._unlock_confirming
            info = game_info(self._game_id)
        if gate_mode and info is not None:
            images = render_access_keys(
                snapshot.layout,
                size,
                name=info.name,
                balance=self.economy.balance,
                cost=info.unlock_cost,
                mode=gate_mode,
                confirming=confirming,
            )
        else:
            images = list(render_keys(snapshot, size))
            if (
                info is not None
                and info.play_cost
                and snapshot.phase in (PHASE_LOBBY, PHASE_RESULTS)
            ):
                start_key = self._run_start_key(self._engine)
                images[start_key] = paid_start_key(
                    size,
                    again=snapshot.phase == PHASE_RESULTS,
                    cost=info.play_cost,
                    balance=self.economy.balance,
                )
        for index in frame_write_order(snapshot):
            image = images[index]
            png = to_png_bytes(image)
            if self._last_png.get(index) == png:
                continue
            self._last_png[index] = png
            self.deck.set_key_image(index, image)
            self.bus.emit("ui.key_image", index=index, png=png)
        if snapshot.layout.touchscreen_hud and getattr(self.deck, "dial_count", 0):
            touch = touchscreen_hud(snapshot, tuple(self.deck.touch_size))
            png = to_png_bytes(touch)
            if png != self._last_touch_png:
                self._last_touch_png = png
                self.deck.set_touchscreen_image(touch)
                self.bus.emit("ui.game_hud", png=png)

    def _finish(self) -> None:
        with self._lock:
            was_active = self._active.is_set()
            self._finishing = True
            sound = self._sound
            name = self._game_name or "The game"
            next_game_id = self._next_game_id
        if sound is not None:
            sound.cancel()
        self._suppress_saver(False)
        # Keep _finishing true through the restore. A menu callback dispatched
        # by the inactive event must not start a replacement session while this
        # one is still releasing its screen-saver reason and pixels.
        with self._lock:
            self._active.clear()
            self._engine = None
            self._last_png.clear()
            self._last_touch_png = b""
            self.bus.emit("ui.game_hud", png=b"")
            self._announced_phase = ""
            try:
                if was_active:
                    self._emit_state(False, "")
                    if not self._shutdown.is_set():
                        self._restore()
            except Exception:
                log.exception("Could not restore the deck after %s", name)
                self.bus.emit(
                    "status",
                    text=f"{name} ended, but the deck could not be restored",
                )
            finally:
                self._game_id = ""
                self._game_name = ""
                self._gate_mode = ""
                self._unlock_confirming = False
                self._next_game_id = ""
                self._thread = None
                self._finishing = False
        if next_game_id and not self._shutdown.is_set():
            self.bus.emit("game.request", game=next_game_id)

    def _suppress_saver(self, suppressed: bool) -> None:
        setter = getattr(self.deck, "set_screensaver_suppressed", None)
        if not callable(setter):
            return
        try:
            setter(bool(suppressed), reason="game")
        except TypeError:
            # Test doubles and third-party integrations written against the
            # earlier one-argument method keep working.
            setter(bool(suppressed))

    def _emit_state(self, active: bool, phase: str) -> None:
        info = game_info(self._game_id) if active else None
        self.bus.emit(
            "game.state",
            active=bool(active),
            game=self._game_id if active else "",
            name=self._game_name if active else "",
            phase=str(phase),
            hint=info.hint if info is not None else "",
        )

    def _sound_error(self, text: str) -> None:
        self.bus.emit("status", text=text)

    def _play_arcade_sound(self, cue: str) -> None:
        try:
            self._arcade_sound(str(cue))
        except Exception:
            # A missing audio backend must never prevent a confirmed purchase
            # from completing or leave the access screen half transitioned.
            log.warning("Could not queue the Arcade %s sound", cue, exc_info=True)

    def _on_deck_disconnected(self, _topic, _data) -> None:
        name = self.game_name or "The game"
        if self.stop():
            self.bus.emit(
                "status",
                text=f"{name} ended because the Stream Deck disconnected",
            )

    def _on_deck_connected(self, _topic, _data) -> None:
        # A game started against the virtual default geometry cannot safely
        # continue when a differently shaped physical deck appears underneath.
        name = self.game_name or "The game"
        if self.stop():
            self.bus.emit(
                "status",
                text=f"{name} ended because the deck layout changed",
            )

    def _on_arcade_state(self, _topic, _data) -> None:
        """Keep a running Jackpot view aligned with external wallet awards."""
        with self._lock:
            if not self._active.is_set() or self._engine is None:
                return
            self._last_png.clear()
            if self._game_id == "neon_jackpot":
                self._engine.credits = self.economy.balance
                self._engine.jackpot = self.economy.jackpot
                self._engine.jackpot_progress = self.economy.jackpot_progress

    def _completed_as_win(self, engine) -> bool:
        if self._game_id in {"circuit_breaker", "memory_match"}:
            return True
        if self._game_id in {"minesweeper", "mastermind"}:
            return bool(getattr(engine, "won", False))
        if self._game_id == "tic_tac_toe":
            return getattr(engine, "winner", "") == "X"
        if self._game_id in {"mole_smash", "pulse_memory", "neon_relay"}:
            return int(getattr(engine, "score", 0)) > 0
        return False

    def _run_start_key(self, engine) -> int:
        """The key that starts the next paid run in this exact phase."""
        if engine is None or engine.phase != PHASE_RESULTS:
            return engine.layout.start_key if engine is not None else 0
        if self._game_id == "minesweeper":
            return int(engine._mode_key)
        if self._game_id == "tic_tac_toe":
            return int(engine._result_control_keys()[0])
        if self._game_id == "mastermind":
            return int(engine._submit_key)
        return engine.layout.start_key
