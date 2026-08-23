"""Pure three-reel arcade slot game for visual Stream Deck models."""

from __future__ import annotations

import random
from dataclasses import dataclass

from ..core.config import DEFAULT_GAME_DIFFICULTY, GAME_DIFFICULTIES
from .common import PHASE_LOBBY, PHASE_RESULTS, EngineEvent, GameLayout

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


@dataclass(frozen=True)
class SlotDifficulty:
    starting_credits: int
    nudge_chance: float
    spin_seconds: float
    reward_multiplier: int


DIFFICULTIES = {
    "easy": SlotDifficulty(120, 0.35, 2.25, 1),
    "normal": SlotDifficulty(100, 0.25, 1.95, 1),
    "hard": SlotDifficulty(80, 0.16, 1.72, 2),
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
    bet: int
    jackpot: int
    high_score: int
    new_high_score: bool
    visible_symbols: tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]
    reel_symbols: tuple[str, str, str]
    reel_stopped: tuple[bool, bool, bool]
    reel_offsets: tuple[float, float, float]
    held_reels: tuple[int, ...]
    nudges: int
    free_spins: int
    multiplier: int
    last_win: int
    result_label: str
    paytable_hint: str
    winning_symbol: str
    jackpot_win: bool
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
        self.jackpot = 100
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
        self._start_positions = [0, 4, 8]
        self._stopped = [True, True, True]
        self._stop_announced = [True, True, True]
        self._stop_times = [float(now)] * 3
        self._spin_started = float(now)
        self._effect_started = float(now)
        self._effect_deadline = float(now)
        self._holds: set[int] = set()
        self._spin_holds: set[int] = set()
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
            for reel, stop_at in enumerate(self._stop_times):
                if self._stopped[reel] or now < stop_at:
                    continue
                self._stopped[reel] = True
                self._reels[reel] = self._targets[reel]
                if not self._stop_announced[reel]:
                    self._stop_announced[reel] = True
                    events.append(EngineEvent(cue="reel_stop"))
            if all(self._stopped):
                events.extend(self._settle(now, allow_nudge=True))
        elif self.phase == PHASE_CELEBRATE and now >= self._effect_deadline:
            self.phase = PHASE_RESULTS if self.credits <= 0 and self.free_spins <= 0 else PHASE_READY
        return tuple(events)

    def snapshot(self, now: float) -> NeonJackpotSnapshot:
        now = float(now)
        symbols: list[tuple[str, ...]] = []
        offsets: list[float] = []
        centres: list[str] = []
        for reel, window in enumerate(self.slots.reel_windows):
            centre, offset = self._visible_centre(reel, now)
            centre_index = REEL_STRIP.index(centre)
            if len(window) == 1:
                view = (centre,)
            else:
                view = (
                    REEL_STRIP[(centre_index - 1) % len(REEL_STRIP)],
                    centre,
                    REEL_STRIP[(centre_index + 1) % len(REEL_STRIP)],
                )
            symbols.append(view)
            centres.append(centre)
            offsets.append(offset)
        effect_progress = 0.0
        if self.phase == PHASE_CELEBRATE:
            duration = max(0.001, self._effect_deadline - self._effect_started)
            effect_progress = max(0.0, min(1.0, (now - self._effect_started) / duration))
        return NeonJackpotSnapshot(
            phase=self.phase,
            layout=self.layout,
            slots=self.slots,
            difficulty=self.difficulty,
            sound_enabled=self.sound_enabled,
            credits=self.credits,
            bet=self.bet,
            jackpot=self.jackpot,
            high_score=self.high_score,
            new_high_score=self.new_high_score,
            visible_symbols=tuple(symbols),  # type: ignore[arg-type]
            reel_symbols=tuple(centres),  # type: ignore[arg-type]
            reel_stopped=tuple(self._stopped),  # type: ignore[arg-type]
            reel_offsets=tuple(offsets),  # type: ignore[arg-type]
            held_reels=tuple(sorted(self._holds or self._spin_holds)),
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
        self.credits = settings.starting_credits
        self.bet = 1
        self.jackpot = 100
        self.free_spins = 0
        self.multiplier = 1
        self.last_win = 0
        self.result_label = "PRESS SPIN"
        self.winning_symbol = ""
        self.jackpot_win = False
        self.nudges = 0
        self._holds.clear()
        self._spin_holds.clear()
        self._current_free = False
        self._paytable_page = -1
        self._reels = ["cherry", "lemon", "bell"]
        self._targets = list(self._reels)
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
        if free:
            self.free_spins -= 1
        else:
            self.credits -= self.bet
            self.jackpot += max(1, self.bet // 2)
        self.phase = PHASE_SPINNING
        self._current_free = free
        self.last_win = 0
        self.result_label = "FREE SPIN" if free else "SPINNING"
        self.winning_symbol = ""
        self.jackpot_win = False
        self.nudges = 0
        self._spin_holds = set(self._holds)
        self._holds.clear()
        self._start_positions = [self._strip_index(symbol) for symbol in self._reels]
        self._targets = [
            self._reels[reel] if reel in self._spin_holds else self._rng.choice(REEL_STRIP)
            for reel in range(3)
        ]
        settings = DIFFICULTIES[self.difficulty]
        self._spin_started = float(now)
        self._stop_times = [
            float(now) + settings.spin_seconds * factor for factor in (0.66, 0.84, 1.0)
        ]
        self._stopped = [reel in self._spin_holds for reel in range(3)]
        self._stop_announced = list(self._stopped)
        return (EngineEvent(cue="spin"),)

    def _brake(self, reel: int | None, now: float) -> tuple[EngineEvent, ...]:
        if reel is None or self._stopped[reel]:
            return ()
        earliest = self._spin_started + 0.38 + reel * 0.08
        self._stop_times[reel] = min(self._stop_times[reel], max(float(now) + 0.10, earliest))
        return (EngineEvent(cue="brake"),)

    def _settle(self, now: float, *, allow_nudge: bool) -> tuple[EngineEvent, ...]:
        factor, symbol, jackpot = self._evaluate(tuple(self._reels))
        reward = self.bet * factor * DIFFICULTIES[self.difficulty].reward_multiplier
        if jackpot:
            reward += self.jackpot
            self.jackpot = 100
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
            and reward == 0
            and self.credits > 0
            and self._rng.random() < DIFFICULTIES[self.difficulty].nudge_chance
            else 0
        )
        changed = self.credits > self.high_score
        if changed:
            self.high_score = self.credits
            self.new_high_score = True
        self.phase = PHASE_CELEBRATE
        self._effect_started = float(now)
        self._effect_deadline = float(now) + (1.55 if jackpot else 1.0 if reward else 0.62)
        cue = "jackpot" if jackpot else "bonus" if symbol == "bolt" and factor else "win" if reward else "lose"
        return (EngineEvent(cue=cue, high_score_changed=changed),)

    def _nudge(self, reel: int, now: float) -> tuple[EngineEvent, ...]:
        if not self.nudges:
            return ()
        position = self._strip_index(self._reels[reel])
        self._reels[reel] = REEL_STRIP[(position + 1) % len(REEL_STRIP)]
        self._targets[reel] = self._reels[reel]
        self.nudges = 0
        return (EngineEvent(cue="nudge"), *self._settle(now, allow_nudge=False))

    def _toggle_hold(self, reel: int) -> tuple[EngineEvent, ...]:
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

    def _visible_centre(self, reel: int, now: float) -> tuple[str, float]:
        if self.phase != PHASE_SPINNING or self._stopped[reel]:
            return self._reels[reel], 0.0
        elapsed = max(0.0, float(now) - self._spin_started)
        travel = elapsed * (15.0 + reel * 2.2)
        step = int(travel)
        return REEL_STRIP[(self._start_positions[reel] + step) % len(REEL_STRIP)], travel % 1.0

    @staticmethod
    def _strip_index(symbol: str) -> int:
        try:
            return REEL_STRIP.index(symbol)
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
