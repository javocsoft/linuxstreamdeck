"""Persistent, local-only Deck Sparks economy for the built-in Arcade."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from ..core.config import MAX_GAME_SCORE, ArcadeSettings
from .catalog import GAME_BY_ID

STARTING_SPARKS = 250
REFILL_SPARKS = 100
REFILL_SECONDS = 24 * 60 * 60
JACKPOT_SEED = 40
# Paid spins contribute exactly 20% of their wager. The remainder is persisted
# in fifths so low bets cannot round a whole Spark into the pot on every spin.
JACKPOT_CONTRIBUTION_DENOMINATOR = 5
MAX_SPARKS = MAX_GAME_SCORE


class ArcadeEconomy:
    """One authoritative wallet shared by every game and Arcade screen.

    The lock matters because game settlements happen on the game worker while
    settings and catch-up refills happen on GTK's main thread. Events are
    emitted only after a complete transaction, so consumers never see an
    unlock without its matching debit or a jackpot payout half applied.
    """

    def __init__(
        self,
        settings: ArcadeSettings,
        bus,
        *,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.bus = bus
        self._wall_clock = wall_clock
        self._lock = threading.RLock()

    def initialize(self) -> bool:
        """Repair old/missing economy fields and start the refill clock."""
        changed = False
        with self._lock:
            starters = {
                game.id for game in GAME_BY_ID.values() if game.starter_unlocked
            }
            unlocked = set(self.settings.unlocked_games)
            if not starters.issubset(unlocked):
                unlocked.update(starters)
                self.settings.unlocked_games = sorted(unlocked)
                changed = True
            jackpot = max(
                JACKPOT_SEED,
                min(MAX_SPARKS, int(self.settings.jackpot)),
            )
            progress = max(0, int(self.settings.jackpot_progress))
            jackpot = min(
                MAX_SPARKS,
                jackpot + progress // JACKPOT_CONTRIBUTION_DENOMINATOR,
            )
            progress %= JACKPOT_CONTRIBUTION_DENOMINATOR
            if (
                jackpot != self.settings.jackpot
                or progress != self.settings.jackpot_progress
            ):
                self.settings.jackpot = jackpot
                self.settings.jackpot_progress = progress
                changed = True
            if self.settings.next_refill_at <= 0:
                self.settings.next_refill_at = self._wall_clock() + REFILL_SECONDS
                changed = True
        if changed:
            self._changed("initialize")
        else:
            self.publish()
        return changed

    def adopt(self, settings: ArcadeSettings) -> None:
        """Follow a GameSettings object replaced by import or backup restore."""
        with self._lock:
            self.settings = settings
        self.initialize()

    @property
    def balance(self) -> int:
        with self._lock:
            return max(0, int(self.settings.balance))

    @property
    def jackpot(self) -> int:
        with self._lock:
            return max(JACKPOT_SEED, int(self.settings.jackpot))

    @property
    def jackpot_progress(self) -> int:
        with self._lock:
            return max(
                0,
                min(
                    JACKPOT_CONTRIBUTION_DENOMINATOR - 1,
                    int(self.settings.jackpot_progress),
                ),
            )

    def is_unlocked(self, game_id: str) -> bool:
        info = GAME_BY_ID.get(str(game_id))
        if info is None:
            return False
        with self._lock:
            return info.starter_unlocked or info.id in self.settings.unlocked_games

    def spend(self, amount: int, reason: str = "play") -> bool:
        amount = max(0, int(amount))
        with self._lock:
            if self.settings.balance < amount:
                return False
            self.settings.balance -= amount
        self._changed(reason)
        if self.balance == 0:
            self.check_refill()
        return True

    def award(self, amount: int, reason: str = "award") -> int:
        amount = max(0, int(amount))
        if not amount:
            return 0
        with self._lock:
            before = self.settings.balance
            self.settings.balance = min(MAX_SPARKS, before + amount)
            granted = self.settings.balance - before
        if granted:
            self._changed(reason)
        return granted

    def unlock(self, game_id: str) -> bool:
        info = GAME_BY_ID.get(str(game_id))
        if info is None:
            return False
        with self._lock:
            if info.starter_unlocked or info.id in self.settings.unlocked_games:
                return True
            if self.settings.balance < info.unlock_cost:
                return False
            self.settings.balance -= info.unlock_cost
            self.settings.unlocked_games = sorted(
                {*self.settings.unlocked_games, info.id}
            )
        self._changed("unlock")
        self.bus.emit(
            "arcade.unlocked",
            game=info.id,
            name=info.name,
            cost=info.unlock_cost,
            balance=self.balance,
        )
        if self.balance == 0:
            self.check_refill()
        return True

    def apply_jackpot(
        self,
        sparks_delta: int,
        jackpot: int | None,
        jackpot_progress: int | None = None,
    ) -> None:
        """Commit one atomic Neon Jackpot wager or settlement."""
        with self._lock:
            self.settings.balance = max(
                0,
                min(MAX_SPARKS, self.settings.balance + int(sparks_delta)),
            )
            if jackpot is not None:
                self.settings.jackpot = max(
                    JACKPOT_SEED,
                    min(MAX_SPARKS, int(jackpot)),
                )
            if jackpot_progress is not None:
                self.settings.jackpot_progress = max(
                    0,
                    min(
                        JACKPOT_CONTRIBUTION_DENOMINATOR - 1,
                        int(jackpot_progress),
                    ),
                )
        self._changed("jackpot")
        if self.balance == 0:
            self.check_refill()

    def award_challenge(
        self,
        challenge_id: str,
        amount: int,
        title: str,
        *,
        announce: bool = True,
    ) -> bool:
        challenge_id = str(challenge_id)
        with self._lock:
            if challenge_id in self.settings.completed_challenges:
                return False
            self.settings.completed_challenges = [
                *self.settings.completed_challenges,
                challenge_id,
            ]
            before = self.settings.balance
            self.settings.balance = min(MAX_SPARKS, before + max(0, int(amount)))
            granted = self.settings.balance - before
        self._changed("challenge")
        if announce:
            self.bus.emit(
                "arcade.challenge",
                id=challenge_id,
                title=str(title),
                reward=granted,
                balance=self.balance,
            )
        return True

    def completed(self, challenge_id: str) -> bool:
        with self._lock:
            return str(challenge_id) in self.settings.completed_challenges

    def seconds_until_refill(self, now: float | None = None) -> int:
        current = self._wall_clock() if now is None else float(now)
        with self._lock:
            return max(0, int(self.settings.next_refill_at - current + 0.999))

    def check_refill(self, now: float | None = None) -> bool:
        """Grant the 24-hour rescue only when the wallet is empty."""
        current = self._wall_clock() if now is None else float(now)
        with self._lock:
            if self.settings.balance > 0 or current < self.settings.next_refill_at:
                return False
            self.settings.balance = min(
                MAX_SPARKS, self.settings.balance + REFILL_SPARKS
            )
            self.settings.next_refill_at = current + REFILL_SECONDS
        self._changed("refill")
        self.bus.emit(
            "arcade.refill",
            amount=REFILL_SPARKS,
            balance=self.balance,
            sound=bool(self.settings.refill_sound_enabled),
            visual=bool(self.settings.refill_visual_enabled),
        )
        return True

    def set_refill_options(self, sound: bool, visual: bool) -> None:
        with self._lock:
            self.settings.refill_sound_enabled = bool(sound)
            self.settings.refill_visual_enabled = bool(visual)
        self._changed("settings")

    def state(self) -> dict:
        with self._lock:
            return {
                "balance": max(0, int(self.settings.balance)),
                "jackpot": max(JACKPOT_SEED, int(self.settings.jackpot)),
                "jackpot_progress": self.jackpot_progress,
                "unlocked": tuple(self.settings.unlocked_games),
                "completed": tuple(self.settings.completed_challenges),
                "next_refill_at": float(self.settings.next_refill_at),
                "seconds_until_refill": self.seconds_until_refill(),
                "refill_sound_enabled": bool(
                    self.settings.refill_sound_enabled
                ),
                "refill_visual_enabled": bool(
                    self.settings.refill_visual_enabled
                ),
            }

    def publish(self) -> None:
        self.bus.emit("arcade.state", **self.state())

    def _changed(self, reason: str) -> None:
        self.bus.emit("game.settings")
        self.bus.emit("arcade.state", reason=str(reason), **self.state())
