"""Pure three-reel arcade slot game for visual Stream Deck models."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass

from ..core.config import DEFAULT_GAME_DIFFICULTY, GAME_DIFFICULTIES
from .common import PHASE_LOBBY, PHASE_RESULTS, EngineEvent, GameLayout
from .economy import JACKPOT_CONTRIBUTION_DENOMINATOR, JACKPOT_SEED

GAME_ID = "neon_jackpot"
GAME_NAME = "Neon Jackpot"

PHASE_READY = "ready"
PHASE_SPINNING = "spinning"
PHASE_CELEBRATE = "celebrate"

SYMBOLS = (
    "cherry",
    "lemon",
    "star",
    "bell",
    "bolt",
    "diamond",
    "seven",
    "wild",
)
# The weighted outcome strip may repeat symbols, but the animated reel must not:
# one stable visual position per symbol is what lets a sprite travel continuously
# across adjacent keys without changing identity halfway through the motion.
DISPLAY_STRIP = SYMBOLS
REEL_STRIP = (
    "cherry", "lemon", "star", "cherry", "bell", "lemon", "bolt",
    "cherry", "diamond", "star", "lemon", "seven", "bell", "cherry",
    "wild", "lemon", "bolt", "star", "cherry", "diamond", "bell",
)
BET_OPTIONS = (1, 2, 5, 10)
PAYOUTS = {
    "cherry": 3,
    "lemon": 4,
    "star": 6,
    "bell": 8,
    "bolt": 10,
    "diamond": 15,
    "wild": 25,
    "seven": 50,
}
PAYTABLE_HINTS = (
    "CHERRY x3",
    "LEMON x4",
    "STAR x6",
    "BELL x8",
    "BOLT x10 + FREE",
    "DIAMOND x15",
    "WILD x25",
    "SEVEN x50 + JACK",
    "2 CHERRY x1",
)

# The game loop targets 20 Hz, while a physical deck needs several USB writes
# for one three-key-tall reel.  Keeping travel below one quarter of a key per
# logical frame makes a symbol possible to follow instead of appearing to turn
# into the next one between frames.
MAX_REEL_SPEED = 4.5
MAX_BRAKE_SPEED = 8.0
REEL_STAGGER_SECONDS = 0.25
WAGER_SECONDS = 0.34
ANTICIPATION_GAP_SECONDS = 0.62
REEL_IMPACT_SECONDS = 0.28

# Celebration length, delay before the first synthesized coin reaches the
# tray, and number of audible coin strikes.  The credit key uses the same
# timing, so its count-up and flashes follow the bundled WAV rather than a
# separate arbitrary animation.
PAYOUT_VISUALS = {
    "win": (1.20, 0.35, 8),
    "star_win": (1.35, 0.38, 10),
    "bell_win": (1.45, 0.40, 11),
    "diamond_win": (1.75, 0.48, 14),
    "wild_win": (1.90, 0.60, 16),
    "bonus": (2.35, 0.72, 20),
    "jackpot": (4.20, 1.52, 36),
}

SYMBOL_WIN_CUES = {
    "star": "star_win",
    "bell": "bell_win",
    "diamond": "diamond_win",
    "wild": "wild_win",
}


@dataclass(frozen=True)
class SlotDifficulty:
    starting_credits: int
    nudge_chance: float
    hold_chance: float
    spin_seconds: float
    reward_multiplier: int


DIFFICULTIES = {
    "easy": SlotDifficulty(120, 0.12, 0.05, 2.25, 1),
    "normal": SlotDifficulty(100, 0.10, 0.04, 1.95, 1),
    # Difficulty changes reel speed and the help offered by nudges/HOLD.
    # Doubling every Hard payout made it the only rational choice once credits
    # became a shared currency, so rewards intentionally stay equal across modes.
    "hard": SlotDifficulty(80, 0.08, 0.03, 1.72, 1),
}


@dataclass(frozen=True)
class SlotLayout:
    reel_windows: tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]
    reel_keys: tuple[int, int, int]
    bank_key: int
    jackpot_key: int
    bet_key: int
    spin_key: int
    info_key: int
    back_key: int

    @property
    def cabinet_keys(self) -> frozenset[int]:
        controls = {
            self.bank_key,
            self.jackpot_key,
            self.bet_key,
            self.spin_key,
            self.info_key,
            self.back_key,
        }
        return frozenset(
            controls.union(*(set(window) for window in self.reel_windows))
        )


def slot_layout(layout: GameLayout) -> SlotLayout:
    """Place three reels and six controls on every supported geometry."""
    count = layout.key_count
    columns = layout.columns
    if layout.rows >= 4 and columns >= 8:
        start = max(1, (columns - 3) // 2)
        windows = tuple(
            tuple(row * columns + column for row in range(3))
            for column in range(start, start + 3)
        )
        return SlotLayout(
            reel_windows=windows,  # type: ignore[arg-type]
            reel_keys=tuple(window[1] for window in windows),  # type: ignore[arg-type]
            bank_key=0,
            jackpot_key=columns - 1,
            back_key=count - columns,
            bet_key=count - columns + 1,
            info_key=count - 2,
            spin_key=count - 1,
        )
    if layout.rows >= 3 and columns >= 5:
        start = max(1, (columns - 3) // 2)
        windows = tuple(
            tuple(row * columns + column for row in range(3))
            for column in range(start, start + 3)
        )
        return SlotLayout(
            reel_windows=windows,  # type: ignore[arg-type]
            reel_keys=tuple(window[1] for window in windows),  # type: ignore[arg-type]
            bank_key=0,
            jackpot_key=columns - 1,
            bet_key=columns,
            spin_key=columns * 2 - 1,
            back_key=columns * 2,
            info_key=min(count - 1, columns * 3 - 1),
        )

    # Stream Deck Neo and Plus: three single-key reels plus five controls.
    # Bank and jackpot share one status key because only eight keys exist.
    return SlotLayout(
        reel_windows=((0,), (1,), (2,)),
        reel_keys=(0, 1, 2),
        bank_key=3,
        jackpot_key=3,
        back_key=4,
        bet_key=5,
        info_key=6,
        spin_key=7,
    )


@dataclass(frozen=True)
class NeonJackpotSnapshot:
    phase: str
    layout: GameLayout
    slots: SlotLayout
    difficulty: str
    sound_enabled: bool
    credits: int
    display_credits: int
    credit_pulse: float
    wager_progress: float
    wager_amount: int
    bet: int
    jackpot: int
    high_score: int
    new_high_score: bool
    visible_symbols: tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]
    reel_symbols: tuple[str, str, str]
    reel_positions: tuple[int, int, int]
    reel_stopped: tuple[bool, bool, bool]
    reel_offsets: tuple[float, float, float]
    reel_impacts: tuple[float, float, float]
    anticipation: bool
    anticipation_progress: float
    held_reels: tuple[int, ...]
    holds_available: bool
    nudges: int
    free_spins: int
    multiplier: int
    last_win: int
    result_label: str
    paytable_hint: str
    winning_symbol: str
    jackpot_win: bool
    celebration: str
    effect_progress: float


class NeonJackpotEngine:
    """Predetermine fair outcomes, then animate and optionally brake each reel."""

    def __init__(
        self,
        layout: GameLayout,
        difficulty: str = DEFAULT_GAME_DIFFICULTY,
        sound_enabled: bool = True,
        high_score: int = 0,
        *,
        rng: random.Random | None = None,
        now: float = 0.0,
        credits: int | None = None,
        jackpot: int | None = None,
        jackpot_progress: int = 0,
    ) -> None:
        self.layout = layout
        self.slots = slot_layout(layout)
        self.difficulty = (
            difficulty if difficulty in DIFFICULTIES else DEFAULT_GAME_DIFFICULTY
        )
        self.sound_enabled = bool(sound_enabled)
        self.high_score = max(0, int(high_score))
        self.new_high_score = False
        self.phase = PHASE_LOBBY
        self.credits = 0
        self.bet = 1
        self.jackpot = JACKPOT_SEED
        self.jackpot_progress = max(
            0,
            min(
                JACKPOT_CONTRIBUTION_DENOMINATOR - 1,
                int(jackpot_progress),
            ),
        )
        self._initial_credits = None if credits is None else max(0, int(credits))
        self._initial_jackpot = (
            None if jackpot is None else max(JACKPOT_SEED, int(jackpot))
        )
        self._has_begun = False
        self.free_spins = 0
        self.multiplier = 1
        self.last_win = 0
        self.result_label = ""
        self.winning_symbol = ""
        self.jackpot_win = False
        self.nudges = 0
        self._rng = rng or random.Random()
        self._reels = ["cherry", "lemon", "bell"]
        self._targets = list(self._reels)
        self._start_positions = [0, 1, 3]
        self._target_positions = [0, 1, 3]
        self._stopped = [True, True, True]
        self._stop_announced = [True, True, True]
        self._stop_times = [float(now)] * 3
        self._total_steps = [0, 0, 0]
        self._segment_started = [float(now)] * 3
        self._segment_travel = [0.0, 0.0, 0.0]
        self._reel_speeds = [0.0, 0.0, 0.0]
        self._spin_started = float(now)
        self._wager_started = float(now)
        self._wager_amount = 0
        self._last_tick_steps = [0, 0, 0]
        self._reel_stopped_at = [-1e9, -1e9, -1e9]
        self._anticipation_active = False
        self._anticipation_announced = False
        self._anticipation_started = float(now)
        self._anticipation_duration = 0.0
        self._anticipation_travel = 0.0
        self._anticipation_remaining = 0.0
        self._effect_started = float(now)
        self._effect_deadline = float(now)
        self._payout_cue = ""
        self._holds: set[int] = set()
        self._spin_holds: set[int] = set()
        self.holds_available = False
        self._current_free = False
        self._paytable_page = -1

    @property
    def score_key(self) -> str:
        return f"{self.layout.score_id}:{self.difficulty}"

    def set_high_score(self, value: int) -> None:
        self.high_score = max(0, int(value))

    def press(self, index: int, now: float) -> tuple[EngineEvent, ...]:
        index = int(index)
        now = float(now)
        if self.phase in (PHASE_LOBBY, PHASE_RESULTS):
            return self._press_lobby(index, now)
        if self.phase == PHASE_SPINNING:
            reel = self._reel_for_key(index)
            return self._brake(reel, now) if reel is not None else ()
        if self.phase != PHASE_READY:
            return ()
        if index == self.slots.back_key:
            return (EngineEvent(exit_requested=True),)
        if index == self.slots.spin_key:
            return self._spin(now)
        if index == self.slots.bet_key:
            return self._change_bet(1)
        if index == self.slots.info_key:
            self._paytable_page = (self._paytable_page + 1) % len(PAYTABLE_HINTS)
            return (EngineEvent(cue="select"),)
        reel = self._reel_for_key(index)
        if reel is None:
            return ()
        if self.nudges:
            return self._nudge(reel, now)
        return self._toggle_hold(reel)

    def dial(
        self,
        index: int,
        direction: str,
        ticks: int,
        now: float,
    ) -> tuple[EngineEvent, ...]:
        if not self.layout.touchscreen_hud:
            return ()
        index = int(index)
        if index == 0:
            if direction == "press":
                return self.press(self.slots.spin_key, now)
            delta = 1 if direction == "right" else -1 if direction == "left" else 0
            if delta:
                events: tuple[EngineEvent, ...] = ()
                for _step in range(max(1, min(8, abs(int(ticks))))):
                    events = self._change_bet(delta)
                return events
            return ()
        if 1 <= index <= 3:
            reel = index - 1
            if self.phase == PHASE_SPINNING:
                return self._brake(reel, float(now))
            if direction == "press" and self.phase == PHASE_READY:
                return self._nudge(reel, float(now)) if self.nudges else self._toggle_hold(reel)
        return ()

    def tick(self, now: float) -> tuple[EngineEvent, ...]:
        now = float(now)
        events: list[EngineEvent] = []
        if self.phase == PHASE_SPINNING:
            if now >= self._spin_started:
                for reel, stop_at in enumerate(self._stop_times):
                    if self._stopped[reel] or now >= stop_at:
                        continue
                    step = math.floor(self._travel_at(reel, now) + 1e-9)
                    if step > self._last_tick_steps[reel]:
                        self._last_tick_steps[reel] = step
                        events.append(EngineEvent(cue=f"reel_tick_{reel + 1}"))
            for reel, stop_at in enumerate(self._stop_times):
                if self._stopped[reel] or now < stop_at:
                    continue
                self._stopped[reel] = True
                self._reels[reel] = self._targets[reel]
                self._reel_stopped_at[reel] = now
                if reel == 2:
                    self._anticipation_active = False
                if not self._stop_announced[reel]:
                    self._stop_announced[reel] = True
                    events.append(EngineEvent(cue=f"reel_stop_{reel + 1}"))
            if self._should_anticipate(now):
                self._start_anticipation(now)
                events.append(EngineEvent(cue="anticipation"))
            if all(self._stopped):
                events.extend(self._settle(now, allow_nudge=True))
        elif self.phase == PHASE_CELEBRATE and now >= self._effect_deadline:
            self.phase = PHASE_RESULTS if self.credits <= 0 and self.free_spins <= 0 else PHASE_READY
        return tuple(events)

    def snapshot(self, now: float) -> NeonJackpotSnapshot:
        now = float(now)
        symbols: list[tuple[str, ...]] = []
        positions: list[int] = []
        offsets: list[float] = []
        centres: list[str] = []
        for reel, window in enumerate(self.slots.reel_windows):
            centre_index, offset = self._visible_position(reel, now)
            centre = DISPLAY_STRIP[centre_index]
            if len(window) == 1:
                view = (centre,)
            else:
                view = (
                    DISPLAY_STRIP[(centre_index - 1) % len(DISPLAY_STRIP)],
                    centre,
                    DISPLAY_STRIP[(centre_index + 1) % len(DISPLAY_STRIP)],
                )
            symbols.append(view)
            positions.append(centre_index)
            centres.append(centre)
            offsets.append(offset)
        effect_progress = 0.0
        if self.phase == PHASE_CELEBRATE:
            duration = max(0.001, self._effect_deadline - self._effect_started)
            effect_progress = max(0.0, min(1.0, (now - self._effect_started) / duration))
        wager_progress = -1.0
        if (
            self.phase == PHASE_SPINNING
            and self._wager_amount
            and now <= self._spin_started
        ):
            wager_progress = max(
                0.0,
                min(1.0, (now - self._wager_started) / WAGER_SECONDS),
            )
        reel_impacts = tuple(
            (
                max(0.0, min(1.0, (now - stopped_at) / REEL_IMPACT_SECONDS))
                if 0.0 <= now - stopped_at < REEL_IMPACT_SECONDS
                else -1.0
            )
            for stopped_at in self._reel_stopped_at
        )
        anticipation_progress = 0.0
        if self._anticipation_active and self._anticipation_duration > 0.0:
            anticipation_progress = max(
                0.0,
                min(
                    1.0,
                    (now - self._anticipation_started) / self._anticipation_duration,
                ),
            )
        display_credits, credit_pulse = self._credit_display(now)
        return NeonJackpotSnapshot(
            phase=self.phase,
            layout=self.layout,
            slots=self.slots,
            difficulty=self.difficulty,
            sound_enabled=self.sound_enabled,
            credits=self.credits,
            display_credits=display_credits,
            credit_pulse=credit_pulse,
            wager_progress=wager_progress,
            wager_amount=self._wager_amount,
            bet=self.bet,
            jackpot=self.jackpot,
            high_score=self.high_score,
            new_high_score=self.new_high_score,
            visible_symbols=tuple(symbols),  # type: ignore[arg-type]
            reel_symbols=tuple(centres),  # type: ignore[arg-type]
            reel_positions=tuple(positions),  # type: ignore[arg-type]
            reel_stopped=tuple(self._stopped),  # type: ignore[arg-type]
            reel_offsets=tuple(offsets),  # type: ignore[arg-type]
            reel_impacts=reel_impacts,  # type: ignore[arg-type]
            anticipation=self._anticipation_active,
            anticipation_progress=anticipation_progress,
            held_reels=tuple(sorted(self._holds or self._spin_holds)),
            holds_available=self.holds_available,
            nudges=self.nudges,
            free_spins=self.free_spins,
            multiplier=self.multiplier,
            last_win=self.last_win,
            result_label=self.result_label,
            paytable_hint=(
                PAYTABLE_HINTS[self._paytable_page]
                if self._paytable_page >= 0
                else "3 MATCH = WIN"
            ),
            winning_symbol=self.winning_symbol,
            jackpot_win=self.jackpot_win,
            celebration=self._payout_cue,
            effect_progress=effect_progress,
        )

    def _press_lobby(self, index: int, now: float) -> tuple[EngineEvent, ...]:
        if index == self.layout.exit_key:
            return (EngineEvent(exit_requested=True),)
        if index == self.layout.difficulty_key:
            current = GAME_DIFFICULTIES.index(self.difficulty)
            self.difficulty = GAME_DIFFICULTIES[(current + 1) % len(GAME_DIFFICULTIES)]
            self.new_high_score = False
            return (EngineEvent(cue="select", settings_changed=True),)
        if index == self.layout.sound_key:
            self.sound_enabled = not self.sound_enabled
            return (EngineEvent(cue="select", settings_changed=True),)
        if index == self.layout.start_key:
            changed = self._begin(now)
            return (EngineEvent(cue="start", high_score_changed=changed),)
        return ()

    def _begin(self, now: float) -> bool:
        settings = DIFFICULTIES[self.difficulty]
        self.phase = PHASE_READY
        if not self._has_begun:
            self.credits = (
                settings.starting_credits
                if self._initial_credits is None
                else self._initial_credits
            )
            self.jackpot = (
                JACKPOT_SEED
                if self._initial_jackpot is None
                else self._initial_jackpot
            )
            self._has_begun = True
        self.bet = 1
        self.free_spins = 0
        self.multiplier = 1
        self.last_win = 0
        self.result_label = "PRESS SPIN"
        self.winning_symbol = ""
        self.jackpot_win = False
        self.nudges = 0
        self._holds.clear()
        self._spin_holds.clear()
        self.holds_available = False
        self._current_free = False
        self._paytable_page = -1
        self._payout_cue = ""
        self._wager_amount = 0
        self._last_tick_steps = [0, 0, 0]
        self._reel_stopped_at = [-1e9, -1e9, -1e9]
        self._anticipation_active = False
        self._anticipation_announced = False
        self._reels = ["cherry", "lemon", "bell"]
        self._targets = list(self._reels)
        self._target_positions = [self._strip_index(symbol) for symbol in self._targets]
        self._stopped = [True, True, True]
        changed = self.credits > self.high_score
        if changed:
            self.high_score = self.credits
            self.new_high_score = True
        return changed

    def _spin(self, now: float) -> tuple[EngineEvent, ...]:
        free = self.free_spins > 0
        if not free and self.credits < self.bet:
            self._fit_bet()
        if not free and self.credits < self.bet:
            self.phase = PHASE_RESULTS
            return (EngineEvent(cue="game_over"),)
        wager = 0
        if free:
            self.free_spins -= 1
        else:
            wager = self.bet
            self.credits -= self.bet
            self.jackpot_progress += self.bet
            growth, self.jackpot_progress = divmod(
                self.jackpot_progress,
                JACKPOT_CONTRIBUTION_DENOMINATOR,
            )
            self.jackpot += growth
        self.phase = PHASE_SPINNING
        self._current_free = free
        self.last_win = 0
        self.result_label = "FREE SPIN" if free else "SPINNING"
        self.winning_symbol = ""
        self.jackpot_win = False
        self.nudges = 0
        self.holds_available = False
        self._payout_cue = ""
        self._spin_holds = set(self._holds)
        self._holds.clear()
        self._start_positions = [self._strip_index(symbol) for symbol in self._reels]
        self._targets = [
            self._reels[reel] if reel in self._spin_holds else self._rng.choice(REEL_STRIP)
            for reel in range(3)
        ]
        self._target_positions = [
            self._strip_index(symbol) for symbol in self._targets
        ]
        settings = DIFFICULTIES[self.difficulty]
        self._wager_started = float(now)
        self._wager_amount = wager
        self._spin_started = float(now) + (WAGER_SECONDS if wager else 0.0)
        self._stopped = [reel in self._spin_holds for reel in range(3)]
        self._stop_announced = list(self._stopped)
        self._last_tick_steps = [0, 0, 0]
        self._reel_stopped_at = [-1e9, -1e9, -1e9]
        self._anticipation_active = False
        self._anticipation_announced = False
        self._anticipation_duration = 0.0
        self._total_steps = [0, 0, 0]
        self._segment_started = [self._spin_started] * 3
        self._segment_travel = [0.0, 0.0, 0.0]
        self._reel_speeds = [0.0, 0.0, 0.0]
        self._stop_times = [self._spin_started] * 3
        previous_duration = 0.0
        for reel, factor in enumerate((0.76, 0.96, 1.16)):
            if self._stopped[reel]:
                continue
            # At least one complete stable visual strip passes every reel.  The
            # target is selected from the weighted outcome strip above, but the
            # displayed sprites always retain their identity while travelling.
            total_steps = self._aligned_steps(reel, len(DISPLAY_STRIP))
            duration = max(
                settings.spin_seconds * factor,
                total_steps / MAX_REEL_SPEED,
                previous_duration
                + (
                    ANTICIPATION_GAP_SECONDS
                    if reel == 2 and self._pair_can_win(*self._targets[:2])
                    else REEL_STAGGER_SECONDS
                ),
            )
            self._total_steps[reel] = total_steps
            self._reel_speeds[reel] = total_steps / duration
            self._stop_times[reel] = self._spin_started + duration
            previous_duration = duration
        return (
            EngineEvent(
                cue="bet",
                sparks_delta=-wager,
                jackpot_value=self.jackpot,
                jackpot_progress=self.jackpot_progress,
            ),
        ) if wager else ()

    def _brake(self, reel: int | None, now: float) -> tuple[EngineEvent, ...]:
        if reel is None or self._stopped[reel] or float(now) < self._spin_started:
            return ()
        earliest = self._spin_started + 0.38 + reel * 0.08
        current_steps = self._travel_at(reel, now)
        total_steps = self._aligned_steps(reel, current_steps + 1.0)
        remaining = total_steps - current_steps
        duration = max(
            0.22,
            earliest - float(now),
            remaining / MAX_BRAKE_SPEED,
        )
        new_stop = float(now) + duration
        if new_stop >= self._stop_times[reel]:
            return ()
        if reel == 2:
            self._anticipation_active = False
        # Start a new constant-speed segment from the exact current position;
        # changing the rate without this anchor would make the strip jump.
        self._segment_travel[reel] = current_steps
        self._segment_started[reel] = float(now)
        self._reel_speeds[reel] = remaining / duration
        self._total_steps[reel] = total_steps
        self._stop_times[reel] = new_stop
        return (EngineEvent(cue="brake"),)

    def _settle(self, now: float, *, allow_nudge: bool) -> tuple[EngineEvent, ...]:
        spin_was_free = self._current_free
        used_holds = bool(self._spin_holds)
        factor, symbol, jackpot = self._evaluate(tuple(self._reels))
        reward = self.bet * factor * DIFFICULTIES[self.difficulty].reward_multiplier
        if jackpot:
            reward += self.jackpot
            self.jackpot = JACKPOT_SEED
        if symbol == "bolt" and factor:
            self.free_spins += 3
            self.multiplier = 2
        reward *= self.multiplier
        self.credits += reward
        self.last_win = reward
        self.winning_symbol = symbol
        self.jackpot_win = jackpot
        if jackpot:
            self.result_label = f"JACKPOT +{reward}"
        elif symbol == "bolt" and factor:
            self.result_label = f"BONUS +{reward} / 3 FREE"
        elif reward:
            self.result_label = f"WIN +{reward}"
        else:
            self.result_label = "TRY AGAIN"
        self._spin_holds.clear()
        if self._current_free and self.free_spins <= 0 and symbol != "bolt":
            self.multiplier = 1
        self._current_free = False
        self.nudges = (
            1
            if allow_nudge
            and not spin_was_free
            and not used_holds
            and reward == 0
            and self.credits > 0
            and self._rng.random() < DIFFICULTIES[self.difficulty].nudge_chance
            else 0
        )
        # HOLD is a bounded recovery aid, not a permanent strategy. It is only
        # offered after an ordinary paid loss, never alongside a nudge, after a
        # free spin, after a win, or immediately after a spin that used HOLD.
        self.holds_available = bool(
            allow_nudge
            and not spin_was_free
            and not used_holds
            and reward == 0
            and self.credits > 0
            and not self.nudges
            and self._rng.random() < DIFFICULTIES[self.difficulty].hold_chance
        )
        changed = self.credits > self.high_score
        if changed:
            self.high_score = self.credits
            self.new_high_score = True
        self.phase = PHASE_CELEBRATE
        self._effect_started = float(now)
        bonus = symbol == "bolt" and bool(factor)
        cue = (
            "jackpot"
            if jackpot
            else "bonus"
            if bonus
            else SYMBOL_WIN_CUES.get(symbol, "win")
            if reward
            else "lose"
        )
        self._payout_cue = cue
        effect_seconds = PAYOUT_VISUALS.get(cue, (0.62, 0.0, 0))[0]
        self._effect_deadline = float(now) + effect_seconds
        return (
            EngineEvent(
                cue=cue,
                high_score_changed=changed,
                sparks_delta=reward,
                jackpot_value=self.jackpot,
                jackpot_progress=self.jackpot_progress,
            ),
        )

    def _nudge(self, reel: int, now: float) -> tuple[EngineEvent, ...]:
        if not self.nudges:
            return ()
        position = self._strip_index(self._reels[reel])
        self._reels[reel] = DISPLAY_STRIP[(position + 1) % len(DISPLAY_STRIP)]
        self._targets[reel] = self._reels[reel]
        self._target_positions[reel] = self._strip_index(self._reels[reel])
        self.nudges = 0
        return (EngineEvent(cue="nudge"), *self._settle(now, allow_nudge=False))

    def _toggle_hold(self, reel: int) -> tuple[EngineEvent, ...]:
        if not self.holds_available:
            return ()
        if reel in self._holds:
            self._holds.remove(reel)
        elif len(self._holds) < 2:
            self._holds.add(reel)
        else:
            return ()
        return (EngineEvent(cue="hold"),)

    def _change_bet(self, delta: int) -> tuple[EngineEvent, ...]:
        if self.phase != PHASE_READY or self.free_spins:
            return ()
        affordable = tuple(value for value in BET_OPTIONS if value <= self.credits)
        if not affordable:
            return ()
        current = affordable.index(self.bet) if self.bet in affordable else 0
        self.bet = affordable[(current + int(delta)) % len(affordable)]
        return (EngineEvent(cue="select"),)

    def _fit_bet(self) -> None:
        affordable = [value for value in BET_OPTIONS if value <= self.credits]
        if affordable and self.bet > self.credits:
            self.bet = affordable[-1]

    def _reel_for_key(self, index: int) -> int | None:
        for reel, window in enumerate(self.slots.reel_windows):
            if index in window:
                return reel
        return None

    def _visible_position(self, reel: int, now: float) -> tuple[int, float]:
        if self.phase != PHASE_SPINNING or self._stopped[reel]:
            return self._strip_index(self._reels[reel]), 0.0
        if float(now) >= self._stop_times[reel]:
            return self._target_positions[reel], 0.0
        travel = self._travel_at(reel, now)
        step = int(travel)
        return (
            (self._start_positions[reel] + step) % len(DISPLAY_STRIP),
            travel % 1.0,
        )

    def _travel_at(self, reel: int, now: float) -> float:
        if reel == 2 and self._anticipation_active:
            progress = max(
                0.0,
                min(
                    1.0,
                    (float(now) - self._anticipation_started)
                    / max(0.001, self._anticipation_duration),
                ),
            )
            eased = 2.0 * progress - progress * progress
            return min(
                self._total_steps[reel],
                self._anticipation_travel + self._anticipation_remaining * eased,
            )
        elapsed = max(0.0, float(now) - self._segment_started[reel])
        return min(
            self._segment_travel[reel] + elapsed * self._reel_speeds[reel],
            self._total_steps[reel],
        )

    def _credit_display(self, now: float) -> tuple[int, float]:
        visual = PAYOUT_VISUALS.get(self._payout_cue)
        if self.phase != PHASE_CELEBRATE or not self.last_win or visual is None:
            return self.credits, 0.0

        effect_seconds, coin_delay, coin_count = visual
        elapsed = max(0.0, float(now) - self._effect_started)
        base = max(0, self.credits - self.last_win)
        if elapsed < coin_delay:
            return base, 0.0

        cascade = max(0.001, effect_seconds - coin_delay)
        progress = max(0.0, min(1.0, (elapsed - coin_delay) / cascade))
        if progress >= 1.0:
            return self.credits, 0.0

        # Each audible strike advances one payout step. Large jackpots batch
        # several credits per strike rather than stretching the sound for
        # minutes; small wins still visibly count one credit at a time.
        position = progress * coin_count
        step = min(coin_count, int(position) + 1)
        paid = math.ceil(self.last_win * step / coin_count)
        coin_phase = position % 1.0
        pulse = max(0.0, 1.0 - coin_phase / 0.62)
        return min(self.credits, base + paid), pulse

    def _should_anticipate(self, now: float) -> bool:
        return (
            not self._anticipation_active
            and not self._anticipation_announced
            and self.phase == PHASE_SPINNING
            and float(now) >= self._spin_started
            and self._stopped[0]
            and self._stopped[1]
            and not self._stopped[2]
            and self._pair_can_win(self._reels[0], self._reels[1])
            and self._stop_times[2] > float(now)
        )

    def _start_anticipation(self, now: float) -> None:
        current = self._travel_at(2, now)
        remaining = max(0.001, self._total_steps[2] - current)
        speed = max(0.1, self._reel_speeds[2])
        duration = max(0.80, min(1.90, 2.0 * remaining / speed))
        self._anticipation_active = True
        self._anticipation_announced = True
        self._anticipation_started = float(now)
        self._anticipation_duration = duration
        self._anticipation_travel = current
        self._anticipation_remaining = remaining
        self._stop_times[2] = float(now) + duration

    @staticmethod
    def _pair_can_win(first: str, second: str) -> bool:
        return first == second or "wild" in (first, second)

    def _aligned_steps(self, reel: int, minimum: float) -> int:
        size = len(DISPLAY_STRIP)
        delta = (
            self._target_positions[reel] - self._start_positions[reel]
        ) % size
        cycles = max(0, math.ceil((float(minimum) - delta) / size))
        steps = delta + cycles * size
        return steps if steps > 0 else size

    @staticmethod
    def _strip_index(symbol: str) -> int:
        try:
            return DISPLAY_STRIP.index(symbol)
        except ValueError:
            return 0

    @staticmethod
    def _evaluate(reels: tuple[str, str, str]) -> tuple[int, str, bool]:
        non_wild = {symbol for symbol in reels if symbol != "wild"}
        if len(non_wild) <= 1:
            symbol = next(iter(non_wild), "wild")
            return PAYOUTS[symbol], symbol, symbol == "seven"
        if reels.count("cherry") == 2 and ("wild" in reels or len(set(reels)) == 2):
            return 1, "cherry", False
        return 0, "", False
