"""Shared Deck Sparks access screens and paid-play lobby controls."""

from __future__ import annotations

from PIL import Image

from ..core.icons import RENDER_LOCK
from ..device import renderer

BG = "#10151d"
CYAN = "#35c8e6"
GREEN = "#36c98f"
GOLD = "#ffcc4d"
INK = "#f7fbff"


def render_access_keys(
    layout,
    size: tuple[int, int],
    *,
    name: str,
    balance: int,
    cost: int,
    mode: str,
    confirming: bool = False,
) -> tuple[Image.Image, ...]:
    """A complete, adaptive lock/insufficient-funds screen."""
    with RENDER_LOCK:
        images = []
        for index in range(layout.key_count):
            if index == layout.exit_key:
                image = renderer.compose(
                    size=size,
                    bg="#4a2028",
                    icon_path="mdi:arrow-left",
                    label="Back",
                    icon_color=INK,
                )
            elif index == layout.start_key:
                if mode == "locked":
                    image = renderer.compose(
                        size=size,
                        bg="#5b4211" if confirming else "#3a3015",
                        center_text="CONFIRM" if confirming else "UNLOCK",
                        label=f"{cost} Sparks",
                        text_color=GOLD,
                        active=confirming,
                    )
                else:
                    image = renderer.compose(
                        size=size,
                        bg="#153e37",
                        center_text="JACKPOT",
                        label="Earn Sparks",
                        text_color=GREEN,
                    )
            elif index == layout.difficulty_key:
                image = renderer.compose(
                    size=size,
                    bg="#15343d",
                    icon_path="mdi:slot-machine",
                    label="Earn Sparks",
                    icon_color=CYAN,
                )
            elif index == layout.record_key:
                image = renderer.compose(
                    size=size,
                    bg="#263044",
                    center_text=str(balance),
                    label="SPARKS",
                    text_color=GOLD,
                )
            elif index == layout.sound_key:
                image = renderer.compose(
                    size=size,
                    bg="#232a35",
                    icon_path="mdi:lock" if mode == "locked" else "mdi:timer-sand",
                    label="LOCKED" if mode == "locked" else "24H REFILL",
                    icon_color=GOLD if mode == "locked" else CYAN,
                )
            else:
                words = name.upper().split()
                word = words[index % len(words)] if words else "ARCADE"
                image = renderer.compose(
                    size=size,
                    bg=BG,
                    center_text=word,
                    text_color="#657384",
                )
            images.append(image)
        return tuple(images)


def paid_start_key(
    size: tuple[int, int],
    *,
    again: bool,
    cost: int,
    balance: int,
) -> Image.Image:
    """START/AGAIN control that makes both price and wallet visible."""
    with RENDER_LOCK:
        return renderer.compose(
            size=size,
            bg=GREEN if balance >= cost else "#4a2028",
            center_text="AGAIN" if again else "START",
            label=f"{cost} Sparks",
            badge=f"{balance} S",
            text_color="#071711" if balance >= cost else INK,
        )
