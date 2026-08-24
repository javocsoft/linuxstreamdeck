"""Stable identities and user-facing descriptions of built-in games."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class GameInfo:
    id: str
    name: str
    hint: str
    minimum_keys: int = 1
    play_cost: int = 10
    unlock_cost: int = 0

    @property
    def starter_unlocked(self) -> bool:
        return self.unlock_cost == 0


GAMES = (
    GameInfo(
        "mole_smash",
        "Mole Smash",
        "Press START, then hit each mole before it disappears.",
        play_cost=10,
    ),
    GameInfo(
        "circuit_breaker",
        "Circuit Breaker",
        "Turn every light off in as few moves as possible.",
        play_cost=5,
    ),
    GameInfo(
        "pulse_memory",
        "Pulse Memory",
        "Watch the illuminated sequence, then repeat it exactly.",
        play_cost=5,
        unlock_cost=75,
    ),
    GameInfo(
        "memory_match",
        "Memory Match",
        "Reveal two cards at a time and find every matching pair.",
        play_cost=10,
        unlock_cost=90,
    ),
    GameInfo(
        "minesweeper",
        "Minesweeper",
        "Reveal every safe cell; switch to Flag mode to mark suspected mines.",
        play_cost=10,
        unlock_cost=100,
    ),
    GameInfo(
        "tic_tac_toe",
        "Tic-Tac-Toe",
        "Make a line of three X marks before the computer does.",
        play_cost=5,
        unlock_cost=60,
    ),
    GameInfo(
        "mastermind",
        "Colour Mastermind",
        "Cycle the coloured pegs and crack the hidden code from its clues.",
        play_cost=10,
        unlock_cost=120,
    ),
    GameInfo(
        "neon_relay",
        "Neon Relay",
        "Rotate the neon route ahead of the spark and keep it alive.",
        play_cost=15,
        unlock_cost=150,
    ),
    GameInfo(
        "neon_jackpot",
        "Neon Jackpot",
        "Spin neon reels with holds, nudges, suspense and cinematic jackpots.",
        minimum_keys=8,
        play_cost=0,
    ),
)

GAME_BY_ID = {game.id: game for game in GAMES}
DEFAULT_GAME_ID = GAMES[0].id


def game_info(game_id: str) -> GameInfo | None:
    return GAME_BY_ID.get(str(game_id))
