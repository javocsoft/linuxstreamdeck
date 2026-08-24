"""Original sprite-backed key frames and Plus HUD for Neon Jackpot."""

from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw

from ..core.icons import RENDER_LOCK
from ..device import renderer
from .common import PHASE_LOBBY, PHASE_RESULTS
from .neon_jackpot import (
    PHASE_CELEBRATE,
    PHASE_READY,
    PHASE_SPINNING,
    DISPLAY_STRIP,
    NeonJackpotSnapshot,
)
from .rendering import BG, CYAN, GOLD, GREEN, INK, RED, game_font, lobby_control

ASSET_DIR = Path(__file__).resolve().parent.parent / "assets" / "games" / "neon_jackpot"

CABINET = "#061711"
PANEL = "#08100f"
EMERALD = "#0c4937"
DEEP_RED = "#5b1720"
MUTED = "#657d76"


@lru_cache(maxsize=64)
def _sprite(symbol: str, width: int, height: int) -> Image.Image:
    source = Image.open(ASSET_DIR / f"{symbol}.png").convert("RGBA")
    if bounds := source.getbbox():
        source = source.crop(bounds)
    source.thumbnail(
        (max(8, round(width * 0.86)), max(8, round(height * 0.84))),
        Image.Resampling.LANCZOS,
    )
    return source


def _paste_symbol(
    image: Image.Image,
    symbol: str,
    y: int,
    slot_height: int,
) -> None:
    sprite = _sprite(symbol, image.width, slot_height)
    x = (image.width - sprite.width) // 2
    image.paste(sprite, (x, y + (slot_height - sprite.height) // 2), sprite)


def _reel_background(size: tuple[int, int]) -> Image.Image:
    width, height = size
    image = Image.new("RGB", size, PANEL)
    draw = ImageDraw.Draw(image)
    step = max(7, min(size) // 7)
    for x in range(0, width, step):
        draw.line((x, 0, x, height), fill="#0b1b18", width=1)
    for y in range(0, height, step):
        draw.line((0, y, width, y), fill="#0b1b18", width=1)
    return image


def _decorate_reel_key(
    image: Image.Image,
    snapshot: NeonJackpotSnapshot,
    reel: int,
    *,
    payline: bool,
) -> Image.Image:
    width, height = image.size
    draw = ImageDraw.Draw(image)

    held = reel in snapshot.held_reels
    if held:
        draw.rounded_rectangle(
            (2, 2, width - 3, height - 3),
            radius=max(5, min(image.size) // 10),
            outline=CYAN,
            width=max(2, min(image.size) // 25),
        )
        if payline:
            font = game_font(max(8, height // 9))
            draw.text((4, 3), "HOLD", font=font, fill=CYAN)
    elif snapshot.nudges and snapshot.phase == PHASE_READY and payline:
        font = game_font(max(8, height // 9))
        draw.text((4, 3), "NUDGE", font=font, fill=GOLD)

    if payline:
        colour = GOLD if snapshot.phase != PHASE_SPINNING else "#816b2b"
        draw.line((0, height // 2, width, height // 2), fill=colour, width=2)
        draw.rounded_rectangle(
            (1, 1, width - 2, height - 2),
            radius=max(5, min(image.size) // 10),
            outline=colour,
            width=max(1, min(image.size) // 30),
        )
    if (
        snapshot.phase == PHASE_CELEBRATE
        and snapshot.last_win
        and payline
    ):
        pulse = (math.sin(snapshot.effect_progress * math.tau * 3) + 1.0) / 2.0
        colour = "#fff3a8" if pulse > 0.45 else GOLD
        draw.rounded_rectangle(
            (2, 2, width - 3, height - 3),
            radius=max(5, min(image.size) // 10),
            outline=colour,
            width=max(2, min(image.size) // 18),
        )
    return image


def _compact_reel_key(
    snapshot: NeonJackpotSnapshot,
    reel: int,
    size: tuple[int, int],
) -> Image.Image:
    """Scroll one exact strip sequence inside a compact single-key reel."""
    height = size[1]
    image = _reel_background(size)
    position = snapshot.reel_positions[reel]
    offset = snapshot.reel_offsets[reel]
    current_y = -round(offset * height)
    _paste_symbol(image, DISPLAY_STRIP[position], current_y, height)
    if offset:
        _paste_symbol(
            image,
            DISPLAY_STRIP[(position + 1) % len(DISPLAY_STRIP)],
            current_y + height,
            height,
        )
    return _decorate_reel_key(image, snapshot, reel, payline=True)


def _vertical_reel_keys(
    snapshot: NeonJackpotSnapshot,
    reel: int,
    size: tuple[int, int],
) -> tuple[Image.Image, Image.Image, Image.Image]:
    """Render one continuous tall strip, then split it over three keys."""
    width, height = size
    strip = _reel_background((width, height * 3))
    position = snapshot.reel_positions[reel]
    offset = snapshot.reel_offsets[reel]
    for relative in (-1, 0, 1, 2):
        symbol = DISPLAY_STRIP[(position + relative) % len(DISPLAY_STRIP)]
        y = round((relative + 1 - offset) * height)
        _paste_symbol(strip, symbol, y, height)
    images = []
    for row in range(3):
        tile = strip.crop((0, row * height, width, (row + 1) * height))
        images.append(
            _decorate_reel_key(tile, snapshot, reel, payline=row == 1)
        )
    return tuple(images)  # type: ignore[return-value]


def _ambient_key(index: int, size: tuple[int, int]) -> Image.Image:
    image = Image.new("RGB", size, CABINET)
    draw = ImageDraw.Draw(image)
    width, height = size
    pad = max(5, min(size) // 8)
    draw.rounded_rectangle(
        (pad, pad, width - pad, height - pad),
        radius=max(5, pad),
        outline="#163b31",
        width=max(1, min(size) // 32),
    )
    colour = GOLD if index % 4 == 0 else "#0e6b54" if index % 2 else DEEP_RED
    radius = max(2, min(size) // 24)
    draw.ellipse(
        (width // 2 - radius, height // 2 - radius, width // 2 + radius, height // 2 + radius),
        fill=colour,
    )
    return image


def _control_key(snapshot: NeonJackpotSnapshot, index: int, size) -> Image.Image | None:
    slots = snapshot.slots
    if index == slots.back_key:
        return renderer.compose(
            size=size,
            bg="#401820",
            icon_path="mdi:arrow-left",
            label="Back",
            icon_color=INK,
        )
    if index == slots.spin_key:
        label = "FREE" if snapshot.free_spins else "SPIN"
        return renderer.compose(
            size=size,
            bg=GREEN if snapshot.phase == PHASE_READY else "#315143",
            icon_path="mdi:rotate-right",
            label=label,
            badge=str(snapshot.free_spins) if snapshot.free_spins else "",
            icon_color="#062015",
            text_color="#062015" if snapshot.phase == PHASE_READY else MUTED,
            active=snapshot.phase == PHASE_READY,
        )
    if index == slots.bet_key:
        return renderer.compose(
            size=size,
            bg="#18382e",
            center_text=str(snapshot.bet),
            label="BET",
            text_color=GOLD,
        )
    if index == slots.bank_key:
        shared = slots.bank_key == slots.jackpot_key
        paying = snapshot.phase == PHASE_CELEBRATE and bool(snapshot.last_win)
        flashing = snapshot.credit_pulse >= 0.28
        badge = f"+{snapshot.last_win}" if paying else (
            f"J{snapshot.jackpot}" if shared else ""
        )
        return renderer.compose(
            size=size,
            bg="#6a5112" if flashing else "#173d30" if paying else "#102d25",
            center_text=str(snapshot.display_credits),
            label="CREDITS",
            badge=badge,
            text_color="#fff3a8" if flashing else GOLD,
            active=flashing,
        )
    if index == slots.jackpot_key:
        return renderer.compose(
            size=size,
            bg="#3d3010",
            icon_path="mdi:crown",
            label=f"Jack {snapshot.jackpot}",
            icon_color=GOLD,
        )
    if index == slots.info_key:
        text = "NUDGE" if snapshot.nudges else f"WIN {snapshot.last_win}" if snapshot.last_win else snapshot.paytable_hint
        return renderer.compose(
            size=size,
            bg="#152a30",
            center_text=text,
            label="x2 FREE" if snapshot.multiplier > 1 else snapshot.result_label,
            text_color=CYAN if snapshot.nudges else GOLD,
        )
    return None


def render_neon_jackpot_keys(
    snapshot: NeonJackpotSnapshot,
    size: tuple[int, int],
) -> tuple[Image.Image, ...]:
    """Render one adaptive slot cabinet frame."""
    with RENDER_LOCK:
        images: list[Image.Image] = []
        lobby_controls = {
            snapshot.layout.start_key,
            snapshot.layout.exit_key,
            snapshot.layout.difficulty_key,
            snapshot.layout.sound_key,
            snapshot.layout.record_key,
        }
        reel_images: dict[int, Image.Image] = {}
        if snapshot.phase not in (PHASE_LOBBY, PHASE_RESULTS):
            for reel, window in enumerate(snapshot.slots.reel_windows):
                rendered = (
                    (_compact_reel_key(snapshot, reel, size),)
                    if len(window) == 1
                    else _vertical_reel_keys(snapshot, reel, size)
                )
                reel_images.update(zip(window, rendered))
        for index in range(snapshot.layout.key_count):
            if snapshot.phase in (PHASE_LOBBY, PHASE_RESULTS):
                control = lobby_control(snapshot, index, size, f"Best {snapshot.high_score}")
                image = control if control is not None else _ambient_key(index, size)
            elif index in reel_images:
                image = reel_images[index]
            else:
                image = _control_key(snapshot, index, size) or _ambient_key(index, size)
            images.append(image)

        if snapshot.phase == PHASE_RESULTS:
            free = [index for index in range(snapshot.layout.key_count) if index not in lobby_controls]
            if free:
                centre = free[len(free) // 2]
                images[centre] = renderer.compose(
                    size=size,
                    bg="#351921",
                    center_text=str(snapshot.high_score),
                    label="BEST BANK",
                    text_color=GOLD,
                )
        return tuple(images)


def neon_jackpot_hud(
    snapshot: NeonJackpotSnapshot,
    size: tuple[int, int],
) -> Image.Image:
    """Panoramic cabinet display and real Plus dial hints."""
    with RENDER_LOCK:
        width, height = size
        image = Image.new("RGB", size, CABINET)
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 0, width, 3), fill=GOLD)
        title = game_font(max(12, height // 5))
        value = game_font(max(15, height // 4))
        small = game_font(max(9, height // 8), bold=False)
        draw.text((16, 9), "NEON JACKPOT", font=title, fill=GOLD)

        if snapshot.phase == PHASE_LOBBY:
            line = "ARCADE CREDITS ONLY  ·  THREE REELS  ·  ONE PAYLINE"
            draw.text((205, 14), line, font=value, fill=INK)
            hint = "Dial 1: bet/spin  ·  Dials 2-4: brake, hold or nudge"
            draw.text((205, height - 25), hint, font=small, fill="#9db5ad")
            return image

        panel_left = 190
        panel_width = 74
        for reel, symbol in enumerate(snapshot.reel_symbols):
            left = panel_left + reel * (panel_width + 8)
            draw.rounded_rectangle(
                (left, 8, left + panel_width, height - 9),
                radius=8,
                fill=PANEL,
                outline=GOLD if snapshot.reel_stopped[reel] else CYAN,
                width=2,
            )
            sprite = _sprite(symbol, panel_width, height - 18)
            image.paste(
                sprite,
                (left + (panel_width - sprite.width) // 2, (height - sprite.height) // 2),
                sprite,
            )

        stats_left = panel_left + 3 * (panel_width + 8) + 18
        bank_colour = "#fff3a8" if snapshot.credit_pulse >= 0.28 else INK
        draw.text(
            (stats_left, 12),
            f"BANK {snapshot.display_credits}",
            font=value,
            fill=bank_colour,
        )
        draw.text((stats_left, 40), f"BET {snapshot.bet}", font=small, fill=GOLD)
        draw.text((stats_left + 100, 40), f"JACK {snapshot.jackpot}", font=small, fill=GOLD)
        result = snapshot.result_label or "PRESS SPIN"
        result_colour = GOLD if snapshot.last_win else CYAN if snapshot.nudges else "#9db5ad"
        draw.text((stats_left, height - 25), result, font=small, fill=result_colour)
        if not snapshot.last_win and not snapshot.nudges:
            paytable = snapshot.paytable_hint
            draw.text(
                (width - draw.textlength(paytable, font=small) - 16, height - 25),
                paytable,
                font=small,
                fill="#78958b",
            )
        if snapshot.free_spins:
            free = f"FREE {snapshot.free_spins}  x{snapshot.multiplier}"
            draw.text(
                (width - draw.textlength(free, font=value) - 16, 12),
                free,
                font=value,
                fill=CYAN,
            )
        return image
