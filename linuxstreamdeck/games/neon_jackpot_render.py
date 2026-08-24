"""Original sprite-backed key frames and Plus HUD for Neon Jackpot."""

from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance

from ..core.icons import RENDER_LOCK
from ..device import renderer
from .common import PHASE_LOBBY, PHASE_RESULTS
from .economy import JACKPOT_CONTRIBUTION_DENOMINATOR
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

PRIZE_COLOURS = {
    "star_win": (255, 211, 68),
    "bell_win": (255, 156, 42),
    "diamond_win": (225, 249, 255),
    "wild_win": (240, 76, 255),
    "bonus": (54, 211, 255),
}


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
    elif snapshot.holds_available and snapshot.phase == PHASE_READY and payline:
        # A quiet cue makes the occasional recovery hold discoverable without
        # turning every idle reel into a permanently flashing control.
        draw.rounded_rectangle(
            (4, 4, width - 5, height - 5),
            radius=max(5, min(image.size) // 10),
            outline="#397e7d",
            width=max(1, min(image.size) // 32),
        )
        font = game_font(max(8, height // 9))
        draw.text((4, 3), "HOLD?", font=font, fill="#68b7b4")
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
    current_y = -round(offset * height) + _reel_bounce(snapshot, reel, height)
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
    bounce = _reel_bounce(snapshot, reel, height)
    for relative in (-1, 0, 1, 2):
        symbol = DISPLAY_STRIP[(position + relative) % len(DISPLAY_STRIP)]
        y = round((relative + 1 - offset) * height) + bounce
        _paste_symbol(strip, symbol, y, height)
    images = []
    for row in range(3):
        tile = strip.crop((0, row * height, width, (row + 1) * height))
        images.append(
            _decorate_reel_key(tile, snapshot, reel, payline=row == 1)
        )
    return tuple(images)  # type: ignore[return-value]


def _reel_bounce(snapshot: NeonJackpotSnapshot, reel: int, height: int) -> int:
    progress = snapshot.reel_impacts[reel]
    if progress < 0.0:
        return 0
    oscillation = math.sin(progress * math.pi * 2.4) * (1.0 - progress)
    return round(oscillation * height * 0.085)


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


def _deck_canvas(
    images: list[Image.Image],
    snapshot: NeonJackpotSnapshot,
    size: tuple[int, int],
) -> Image.Image:
    key_width, key_height = size
    columns = snapshot.layout.columns
    deck_width = columns * key_width
    deck_height = snapshot.layout.rows * key_height
    canvas = Image.new("RGB", (deck_width, deck_height), CABINET)
    for index, image in enumerate(images):
        canvas.paste(
            image,
            ((index % columns) * key_width, (index // columns) * key_height),
        )
    return canvas


def _split_deck(
    canvas: Image.Image,
    snapshot: NeonJackpotSnapshot,
    size: tuple[int, int],
    *,
    border_colours: tuple[tuple[int, int, int] | None, ...] = (),
) -> list[Image.Image]:
    key_width, key_height = size
    columns = snapshot.layout.columns
    result: list[Image.Image] = []
    border_width = max(2, min(size) // 24)
    for index in range(snapshot.layout.key_count):
        left = (index % columns) * key_width
        top = (index // columns) * key_height
        tile = canvas.crop((left, top, left + key_width, top + key_height))
        colour = border_colours[index] if index < len(border_colours) else None
        if colour is not None:
            ImageDraw.Draw(tile).rounded_rectangle(
                (1, 1, key_width - 2, key_height - 2),
                radius=max(5, min(size) // 10),
                outline=colour,
                width=border_width,
            )
        result.append(tile)
    return result


def _fitted_deck_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    maximum: int,
):
    size = max(10, int(maximum))
    while size > 10:
        font = game_font(size)
        if draw.textlength(text, font=font) <= max_width:
            return font
        size -= 2
    return game_font(10)


def _wager_deck_effect(
    images: list[Image.Image],
    snapshot: NeonJackpotSnapshot,
    size: tuple[int, int],
) -> list[Image.Image]:
    """Send one visible arcade token from BET to the growing jackpot."""
    canvas = _deck_canvas(images, snapshot, size)
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    progress = max(0.0, min(1.0, snapshot.wager_progress))
    eased = progress * progress * (3.0 - 2.0 * progress)
    key_width, key_height = size
    columns = snapshot.layout.columns

    def centre(index: int) -> tuple[float, float]:
        return (
            (index % columns + 0.5) * key_width,
            (index // columns + 0.5) * key_height,
        )

    start_x, start_y = centre(snapshot.slots.bet_key)
    end_x, end_y = centre(snapshot.slots.jackpot_key)
    x = start_x + (end_x - start_x) * eased
    y = (
        start_y
        + (end_y - start_y) * eased
        - math.sin(progress * math.pi) * min(canvas.height * 0.35, key_height * 1.15)
    )
    radius = max(5, min(size) // 10)
    for trail in range(4, 0, -1):
        previous = max(0.0, progress - trail * 0.035)
        previous_eased = previous * previous * (3.0 - 2.0 * previous)
        trail_x = start_x + (end_x - start_x) * previous_eased
        trail_y = (
            start_y
            + (end_y - start_y) * previous_eased
            - math.sin(previous * math.pi)
            * min(canvas.height * 0.35, key_height * 1.15)
        )
        trail_radius = max(1, radius - trail)
        draw.ellipse(
            (
                trail_x - trail_radius,
                trail_y - trail_radius,
                trail_x + trail_radius,
                trail_y + trail_radius,
            ),
            fill=(255, 195, 35, max(20, 125 - trail * 22)),
        )
    turn = abs(math.sin(progress * math.tau * 2.5))
    half_width = max(2, round(radius * (0.28 + 0.72 * turn)))
    draw.ellipse(
        (x - half_width, y - radius, x + half_width, y + radius),
        fill=(255, 194, 36, 255),
        outline=(255, 251, 190, 255),
        width=max(1, radius // 3),
    )
    token = str(snapshot.wager_amount)
    token_font = game_font(max(8, radius))
    left, top, right, bottom = draw.textbbox((0, 0), token, font=token_font)
    draw.text(
        (x - (right - left) / 2 - left, y - (bottom - top) / 2 - top),
        token,
        font=token_font,
        fill=(72, 37, 0, 255),
    )
    composite = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")
    borders: list[tuple[int, int, int] | None] = [None] * snapshot.layout.key_count
    glow = round(175 + 80 * progress)
    borders[snapshot.slots.bet_key] = (255, 180, 40)
    borders[snapshot.slots.jackpot_key] = (255, glow, 90)
    return _split_deck(composite, snapshot, size, border_colours=tuple(borders))


def _anticipation_deck_effect(
    images: list[Image.Image],
    snapshot: NeonJackpotSnapshot,
    size: tuple[int, int],
) -> list[Image.Image]:
    """Dim the cabinet and make the unresolved third reel demand attention."""
    focus = set(snapshot.slots.reel_windows[2])
    matching = set(snapshot.slots.reel_windows[0] + snapshot.slots.reel_windows[1])
    pulse = (math.sin(snapshot.anticipation_progress * math.tau * 4.0) + 1.0) / 2.0
    result: list[Image.Image] = []
    for index, source in enumerate(images):
        if index in focus:
            image = ImageEnhance.Brightness(source).enhance(1.02 + pulse * 0.16)
            draw = ImageDraw.Draw(image)
            colour = (255, round(178 + pulse * 77), round(35 + pulse * 160))
            draw.rounded_rectangle(
                (1, 1, size[0] - 2, size[1] - 2),
                radius=max(5, min(size) // 10),
                outline=colour,
                width=max(3, min(size) // 18),
            )
        else:
            factor = 0.62 if index in matching else 0.38
            image = ImageEnhance.Brightness(source).enhance(factor)
        result.append(image)
    return result


def _impact_deck_effect(
    images: list[Image.Image],
    snapshot: NeonJackpotSnapshot,
    size: tuple[int, int],
) -> list[Image.Image]:
    """Propagate a short light wave from every reel as it hits its stop."""
    active = [
        (reel, progress)
        for reel, progress in enumerate(snapshot.reel_impacts)
        if progress >= 0.0
    ]
    if not active:
        return images
    columns = snapshot.layout.columns
    max_radius = math.hypot(columns, snapshot.layout.rows)
    result: list[Image.Image] = []
    for index, source in enumerate(images):
        row, column = divmod(index, columns)
        strength = 0.0
        for reel, progress in active:
            origin = snapshot.slots.reel_keys[reel]
            origin_row, origin_column = divmod(origin, columns)
            distance = math.hypot(column - origin_column, row - origin_row)
            wave = progress * max_radius
            strength = max(
                strength,
                max(0.0, 1.0 - abs(distance - wave) / 0.82)
                * (1.0 - progress * 0.42),
            )
        image = source.copy()
        if strength > 0.02:
            gold = Image.new("RGB", size, (255, 198, 52))
            image = Image.blend(image, gold, min(0.24, strength * 0.20))
            ImageDraw.Draw(image).rounded_rectangle(
                (1, 1, size[0] - 2, size[1] - 2),
                radius=max(5, min(size) // 10),
                outline=(255, round(190 + strength * 65), 90),
                width=max(2, min(size) // 25),
            )
        result.append(image)
    return result


def _prize_deck_effect(
    images: list[Image.Image],
    snapshot: NeonJackpotSnapshot,
    size: tuple[int, int],
) -> list[Image.Image]:
    """Give every valuable symbol its own coordinated cabinet celebration."""
    colour = PRIZE_COLOURS.get(snapshot.celebration)
    if colour is None:
        return images
    canvas = _deck_canvas(images, snapshot, size)
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    progress = snapshot.effect_progress
    pulse = (math.sin(progress * math.tau * 3.0) + 1.0) / 2.0
    draw.rectangle(
        (0, 0, canvas.width, canvas.height),
        fill=(*colour, round(6 + pulse * 12)),
    )

    if snapshot.celebration == "star_win":
        for spark in range(max(12, snapshot.layout.key_count)):
            x = (spark * 83 + 19) % canvas.width
            y = (spark * 47 + 11) % canvas.height
            phase = (progress * 3.0 + spark * 0.19) % 1.0
            radius = max(2, round((1.0 - phase) * min(size) * 0.16))
            alpha = round(230 * (1.0 - phase))
            draw.line((x - radius, y, x + radius, y), fill=(*colour, alpha), width=2)
            draw.line((x, y - radius, x, y + radius), fill=(255, 255, 230, alpha), width=2)
    elif snapshot.celebration == "bell_win":
        centre = (canvas.width // 2, canvas.height // 2)
        limit = math.hypot(canvas.width, canvas.height) * 0.62
        for ring in range(3):
            phase = (progress * 1.8 + ring / 3.0) % 1.0
            radius = round(phase * limit)
            alpha = round(210 * (1.0 - phase))
            draw.ellipse(
                (
                    centre[0] - radius,
                    centre[1] - radius,
                    centre[0] + radius,
                    centre[1] + radius,
                ),
                outline=(*colour, alpha),
                width=max(2, min(size) // 24),
            )
    elif snapshot.celebration == "diamond_win":
        travel = progress * (canvas.width + canvas.height * 1.5)
        x = round(travel - canvas.height)
        band = max(12, min(size) // 3)
        draw.polygon(
            (
                (x - band, canvas.height),
                (x + band, canvas.height),
                (x + canvas.height + band, 0),
                (x + canvas.height - band, 0),
            ),
            fill=(255, 255, 255, 105),
        )
        draw.line(
            (x, canvas.height, x + canvas.height, 0),
            fill=(255, 255, 255, 235),
            width=max(2, min(size) // 18),
        )
    elif snapshot.celebration == "bonus":
        for bolt in range(4):
            base_y = (bolt + 1) * canvas.height / 5
            points = []
            for step in range(9):
                x = step * canvas.width / 8
                jitter = math.sin(progress * math.tau * 5 + bolt * 2.1 + step * 1.7)
                points.append((round(x), round(base_y + jitter * min(size) * 0.24)))
            draw.line(points, fill=(120, 238, 255, 225), width=max(2, min(size) // 20))
        banner = "3 FREE"
        font = _fitted_deck_font(draw, banner, canvas.width * 0.72, canvas.height * 0.26)
        bounds = draw.textbbox((0, 0), banner, font=font, stroke_width=2)
        draw.text(
            ((canvas.width - (bounds[2] - bounds[0])) / 2, canvas.height * 0.08),
            banner,
            font=font,
            fill=(220, 252, 255, 225),
            stroke_width=2,
            stroke_fill=(8, 76, 105, 235),
        )

    composite = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")
    borders: list[tuple[int, int, int] | None] = []
    rainbow = ((255, 70, 180), (75, 225, 255), (255, 215, 62), (105, 255, 145))
    for index in range(snapshot.layout.key_count):
        if snapshot.celebration == "wild_win":
            borders.append(rainbow[(index + int(progress * 18)) % len(rainbow)])
            continue
        phase = (math.sin(progress * math.tau * 3.2 - index * 0.62) + 1.0) / 2.0
        borders.append(
            tuple(round(channel + (255 - channel) * phase * 0.65) for channel in colour)
        )
    return _split_deck(composite, snapshot, size, border_colours=tuple(borders))


def _jackpot_deck_effect(
    images: list[Image.Image],
    snapshot: NeonJackpotSnapshot,
    size: tuple[int, int],
) -> list[Image.Image]:
    """A four-act full-deck jackpot reveal ending in the coin payout."""
    canvas = _deck_canvas(images, snapshot, size)
    progress = snapshot.effect_progress
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    if progress < 0.08:
        darkness = math.sin(progress / 0.08 * math.pi / 2.0) * 0.90
        canvas = Image.blend(canvas, Image.new("RGB", canvas.size, "#000000"), darkness)
    elif progress < 0.22:
        canvas = ImageEnhance.Brightness(canvas).enhance(0.13)
        reveal = (progress - 0.08) / 0.14
        text = "777"
        font = _fitted_deck_font(draw, text, canvas.width * 0.84, canvas.height * 0.66)
        bounds = draw.textbbox((0, 0), text, font=font, stroke_width=4)
        width = bounds[2] - bounds[0]
        height = bounds[3] - bounds[1]
        draw.text(
            ((canvas.width - width) / 2, (canvas.height - height) / 2 - bounds[1]),
            text,
            font=font,
            fill=(255, round(75 + reveal * 65), 32, 255),
            stroke_width=max(2, min(size) // 18),
            stroke_fill=(255, 222, 92, 255),
        )
    elif progress < 0.36:
        canvas = ImageEnhance.Brightness(canvas).enhance(0.18)
        reveal = (progress - 0.22) / 0.14
        centre = (canvas.width / 2, canvas.height / 2)
        ray_length = math.hypot(canvas.width, canvas.height)
        for ray in range(20):
            angle = math.tau * ray / 20 + reveal * 0.18
            draw.line(
                (
                    centre,
                    (
                        centre[0] + math.cos(angle) * ray_length,
                        centre[1] + math.sin(angle) * ray_length,
                    ),
                ),
                fill=(255, 184, 34, round(45 + reveal * 75)),
                width=max(1, min(size) // 28),
            )
        text = "JACKPOT"
        font = _fitted_deck_font(draw, text, canvas.width * 0.91, canvas.height * 0.34)
        bounds = draw.textbbox((0, 0), text, font=font, stroke_width=3)
        width = bounds[2] - bounds[0]
        height = bounds[3] - bounds[1]
        draw.text(
            ((canvas.width - width) / 2, (canvas.height - height) / 2 - bounds[1]),
            text,
            font=font,
            fill=(255, 247, 184, 255),
            stroke_width=max(2, min(size) // 22),
            stroke_fill=(166, 76, 0, 255),
        )
    else:
        rain = (progress - 0.36) / 0.64
        glow = (math.sin(rain * math.tau * 3.0) + 1.0) / 2.0
        draw.rectangle(
            (0, 0, canvas.width, canvas.height),
            fill=(255, 184, 24, round(7 + glow * 13)),
        )
        coin_count = max(36, snapshot.layout.key_count * 2)
        base_radius = max(3, min(size) // 15)
        for coin in range(coin_count):
            speed = 1.28 + (coin % 7) * 0.075
            fall = (rain * speed + (coin * 0.173) % 1.0) % 1.0
            x = (coin * 97 + coin * coin * 13) % max(1, canvas.width)
            y = round(-base_radius + fall * (canvas.height + base_radius * 2))
            turn = abs(math.sin(rain * math.tau * 5.0 + coin * 1.37))
            half_width = max(2, round(base_radius * (0.30 + turn * 0.70)))
            radius = base_radius + coin % 3 - 1
            draw.ellipse(
                (x - half_width, y - radius, x + half_width, y + radius),
                fill=(255, 199, 42, 220),
                outline=(255, 246, 170, 245),
                width=max(1, base_radius // 3),
            )
            highlight_x = x - max(1, half_width // 3)
            draw.line(
                (highlight_x, y - radius // 2, highlight_x, y + radius // 3),
                fill=(255, 255, 220, 210),
                width=1,
            )

    composite = Image.alpha_composite(canvas.convert("RGBA"), overlay).convert("RGB")
    borders: list[tuple[int, int, int] | None] = []
    for index in range(snapshot.layout.key_count):
        chase = (
            math.sin(progress * math.tau * 3.0 + index * 0.83) + 1.0
        ) / 2.0
        borders.append(
            (255, round(154 + chase * 96), round(35 + chase * 130))
        )
    return _split_deck(composite, snapshot, size, border_colours=tuple(borders))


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
        wagering = snapshot.wager_progress >= 0.0
        label = "WAGER" if wagering else "FREE" if snapshot.free_spins else "SPIN"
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
        wagering = snapshot.wager_progress >= 0.0
        return renderer.compose(
            size=size,
            bg="#624716" if wagering else "#18382e",
            center_text=str(snapshot.bet),
            label="BET",
            badge=f"-{snapshot.wager_amount}" if wagering else "",
            text_color=GOLD,
            active=wagering,
        )
    if index == slots.bank_key:
        shared = slots.bank_key == slots.jackpot_key
        paying = snapshot.phase == PHASE_CELEBRATE and bool(snapshot.last_win)
        flashing = snapshot.credit_pulse >= 0.28
        wager_lands = shared and snapshot.wager_progress >= 0.72
        contribution = snapshot.wager_amount / JACKPOT_CONTRIBUTION_DENOMINATOR
        badge = (
            f"+{snapshot.last_win}"
            if paying
            else f"+{contribution:g}"
            if wager_lands
            else f"J{snapshot.jackpot}"
            if shared
            else ""
        )
        return renderer.compose(
            size=size,
            bg=(
                "#6a5112"
                if flashing or wager_lands
                else "#173d30"
                if paying
                else "#102d25"
            ),
            center_text=str(snapshot.display_credits),
            label="JACKPOT!" if paying and snapshot.jackpot_win else "SPARKS",
            badge=badge,
            text_color="#fff3a8" if flashing else GOLD,
            active=flashing or wager_lands,
        )
    if index == slots.jackpot_key:
        won = snapshot.phase == PHASE_CELEBRATE and snapshot.jackpot_win
        flash = won and math.sin(snapshot.effect_progress * math.tau * 4.0) >= 0.0
        wager_lands = snapshot.wager_progress >= 0.72
        increment = (
            snapshot.wager_amount / JACKPOT_CONTRIBUTION_DENOMINATOR
            if wager_lands
            else 0.0
        )
        return renderer.compose(
            size=size,
            bg=(
                "#d99b08"
                if flash or wager_lands
                else "#5b4210"
                if won
                else "#3d3010"
            ),
            icon_path="mdi:crown",
            label="JACKPOT!" if won else f"Jack {snapshot.jackpot}",
            badge=(
                f"+{snapshot.last_win}"
                if won
                else f"+{increment:g}"
                if increment
                else ""
            ),
            icon_color=(
                "#251500" if flash or wager_lands else "#fff3a8" if won else GOLD
            ),
            text_color="#251500" if flash or wager_lands else GOLD,
            active=flash or wager_lands,
        )
    if index == slots.info_key:
        text = (
            "ONE MORE..."
            if snapshot.anticipation
            else "NUDGE"
            if snapshot.nudges
            else f"WIN {snapshot.last_win}"
            if snapshot.last_win
            else snapshot.paytable_hint
        )
        return renderer.compose(
            size=size,
            bg="#152a30",
            center_text=text,
            label="x2 FREE" if snapshot.multiplier > 1 else snapshot.result_label,
            text_color=CYAN if snapshot.nudges or snapshot.anticipation else GOLD,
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

        images = _impact_deck_effect(images, snapshot, size)
        if snapshot.wager_progress >= 0.0:
            images = _wager_deck_effect(images, snapshot, size)
        if snapshot.anticipation:
            images = _anticipation_deck_effect(images, snapshot, size)
        if snapshot.phase == PHASE_CELEBRATE:
            images = (
                _jackpot_deck_effect(images, snapshot, size)
                if snapshot.jackpot_win
                else _prize_deck_effect(images, snapshot, size)
            )

        if snapshot.phase == PHASE_RESULTS:
            free = [index for index in range(snapshot.layout.key_count) if index not in lobby_controls]
            if free:
                centre = free[len(free) // 2]
                images[centre] = renderer.compose(
                    size=size,
                    bg="#351921",
                    center_text=str(snapshot.high_score),
                    label="BEST SPARKS",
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
            line = "DECK SPARKS ONLY  ·  THREE REELS  ·  ONE PAYLINE"
            draw.text((205, 14), line, font=value, fill=INK)
            hint = "Dial 1: bet/spin  ·  Dials 2-4: brake, hold or nudge"
            draw.text((205, height - 25), hint, font=small, fill="#9db5ad")
            return image

        panel_left = 190
        panel_width = 74
        for reel, symbol in enumerate(snapshot.reel_symbols):
            left = panel_left + reel * (panel_width + 8)
            anticipation_focus = snapshot.anticipation and reel == 2
            held = reel in snapshot.held_reels
            hold_offer = snapshot.holds_available and snapshot.phase == PHASE_READY
            panel_outline = (
                CYAN
                if held
                else "#68b7b4"
                if hold_offer
                else "#fff3a8"
                if anticipation_focus
                else "#50645e"
                if snapshot.anticipation
                else GOLD
                if snapshot.reel_stopped[reel]
                else CYAN
            )
            draw.rounded_rectangle(
                (left, 8, left + panel_width, height - 9),
                radius=8,
                fill=PANEL,
                outline=panel_outline,
                width=4 if held or anticipation_focus else 3 if hold_offer else 2,
            )
            sprite = _sprite(symbol, panel_width, height - 18)
            image.paste(
                sprite,
                (left + (panel_width - sprite.width) // 2, (height - sprite.height) // 2),
                sprite,
            )
            if held or hold_offer:
                hold_label = "HOLD" if held else "HOLD?"
                draw.text(
                    (left + 4, height - 24),
                    hold_label,
                    font=small,
                    fill=CYAN if held else "#68b7b4",
                )

        stats_left = panel_left + 3 * (panel_width + 8) + 18
        bank_colour = "#fff3a8" if snapshot.credit_pulse >= 0.28 else INK
        draw.text(
            (stats_left, 12),
            f"SPARKS {snapshot.display_credits}",
            font=value,
            fill=bank_colour,
        )
        draw.text((stats_left, 40), f"BET {snapshot.bet}", font=small, fill=GOLD)
        draw.text((stats_left + 100, 40), f"JACK {snapshot.jackpot}", font=small, fill=GOLD)
        if snapshot.wager_progress >= 0.0:
            contribution = (
                snapshot.wager_amount / JACKPOT_CONTRIBUTION_DENOMINATOR
            )
            wager = (
                f"BET -{snapshot.wager_amount}  →  JACK {snapshot.jackpot} "
                f"(+{contribution:g})"
            )
            draw.text(
                (stats_left, height - 25),
                wager,
                font=small,
                fill=GOLD,
            )
        else:
            result = (
                "ONE MORE..."
                if snapshot.anticipation
                else snapshot.result_label or "PRESS SPIN"
            )
            result_colour = (
                GOLD
                if snapshot.last_win
                else CYAN
                if snapshot.nudges
                else "#9db5ad"
            )
            draw.text(
                (stats_left, height - 25),
                result,
                font=small,
                fill=result_colour,
            )
            if not snapshot.last_win and not snapshot.nudges:
                paytable = snapshot.paytable_hint
                draw.text(
                    (
                        width - draw.textlength(paytable, font=small) - 16,
                        height - 25,
                    ),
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
        if snapshot.phase == PHASE_CELEBRATE and snapshot.celebration == "bonus":
            pulse = (math.sin(snapshot.effect_progress * math.tau * 5.0) + 1.0) / 2.0
            electric = (120, round(220 + pulse * 35), 255)
            draw.rounded_rectangle(
                (1, 1, width - 2, height - 2),
                radius=max(8, height // 9),
                outline=electric,
                width=max(2, height // 28),
            )
            banner = "3 FREE SPINS"
            banner_width = draw.textlength(banner, font=value)
            draw.text(
                (width - banner_width - 16, height - 25),
                banner,
                font=value,
                fill=electric,
            )
        if snapshot.phase == PHASE_CELEBRATE and snapshot.jackpot_win:
            chase = (math.sin(snapshot.effect_progress * math.tau * 4.0) + 1.0) / 2.0
            marquee = (255, round(170 + 85 * chase), round(50 + 150 * chase))
            stroke = max(2, height // 35)
            draw.rounded_rectangle(
                (1, 1, width - 2, height - 2),
                radius=max(8, height // 9),
                outline=marquee,
                width=stroke,
            )
            banner = (
                "777"
                if snapshot.effect_progress < 0.22
                else "JACKPOT!"
            )
            banner_width = draw.textlength(banner, font=value)
            draw.text(
                (width - banner_width - 16, height - 25),
                banner,
                font=value,
                fill=marquee,
            )
        return image
