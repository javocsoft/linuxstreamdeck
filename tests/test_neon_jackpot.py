from __future__ import annotations

import itertools
import random
import unittest
import wave

from PIL import Image, ImageChops

from linuxstreamdeck.core.config import GameSettings
from linuxstreamdeck.core.events import EventBus
from linuxstreamdeck.games.common import PHASE_RESULTS, game_layout
from linuxstreamdeck.games.economy import (
    JACKPOT_CONTRIBUTION_DENOMINATOR,
    JACKPOT_SEED,
)
from linuxstreamdeck.games.manager import GameManager
from linuxstreamdeck.games.neon_jackpot import (
    DIFFICULTIES,
    PAYOUT_VISUALS,
    PHASE_CELEBRATE,
    PHASE_READY,
    PHASE_SPINNING,
    REEL_STRIP,
    WAGER_SECONDS,
    NeonJackpotEngine,
    slot_layout,
)
from linuxstreamdeck.games.neon_jackpot_render import ASSET_DIR
from linuxstreamdeck.games.render import frame_write_order, render_keys, touchscreen_hud


class _OutcomeRandom:
    def __init__(self, outcomes, *, nudge=1.0, rolls=()):
        self.outcomes = iter(outcomes)
        self.nudge = nudge
        self.rolls = iter(rolls)

    def choice(self, _values):
        return next(self.outcomes)

    def random(self):
        return next(self.rolls, self.nudge)


class NeonJackpotEngineTests(unittest.TestCase):
    @staticmethod
    def _engine(outcomes=("cherry", "lemon", "star"), **kwargs):
        engine = NeonJackpotEngine(
            game_layout(15, 5),
            sound_enabled=False,
            rng=_OutcomeRandom(outcomes, **kwargs),
        )
        engine.press(engine.layout.start_key, 0.0)
        return engine

    def test_supported_geometries_have_three_reels_and_unique_controls(self) -> None:
        for keys, columns, plus, window_size in (
            (8, 4, False, 1),
            (8, 4, True, 1),
            (15, 5, False, 3),
            (32, 8, False, 3),
        ):
            with self.subTest(keys=keys, plus=plus):
                slots = slot_layout(game_layout(keys, columns, plus))
                self.assertTrue(all(len(window) == window_size for window in slots.reel_windows))
                self.assertEqual(len(set(slots.reel_keys)), 3)
                self.assertTrue(all(0 <= key < keys for key in slots.cabinet_keys))

    def test_jackpot_outcome_is_fixed_before_optional_brakes(self) -> None:
        engine = self._engine(("seven", "seven", "seven"))

        engine.press(engine.slots.spin_key, 1.0)
        targets = tuple(engine._targets)
        for step, key in enumerate(engine.slots.reel_keys):
            engine.press(key, 1.45 + step * 0.1)
        events = engine.tick(4.0)

        self.assertEqual(targets, ("seven", "seven", "seven"))
        self.assertEqual(tuple(engine._reels), targets)
        self.assertEqual(engine.phase, PHASE_CELEBRATE)
        self.assertTrue(engine.jackpot_win)
        self.assertEqual(engine.last_win, 50 + JACKPOT_SEED)
        self.assertEqual(engine.jackpot, JACKPOT_SEED)
        self.assertIn("jackpot", {event.cue for event in events})

    def test_every_reel_animation_lands_on_its_predetermined_symbol(self) -> None:
        engine = self._engine(("diamond", "seven", "wild"))
        engine.press(engine.slots.spin_key, 1.0)
        for step, key in enumerate(engine.slots.reel_keys):
            engine.press(key, 1.45 + step * 0.1)

        for reel, stop_at in enumerate(engine._stop_times):
            snapshot = engine.snapshot(stop_at)
            self.assertEqual(snapshot.reel_symbols[reel], engine._targets[reel])
            self.assertEqual(snapshot.reel_offsets[reel], 0.0)

    def test_two_holds_are_kept_for_exactly_one_spin(self) -> None:
        engine = self._engine(
            ("diamond", "lemon", "star", "bell"),
            rolls=(1.0, 0.0, 0.0),
        )

        # HOLD is earned by an ordinary paid loss; it is not permanently
        # available before every spin.
        self.assertEqual(engine.press(engine.slots.reel_keys[0], 0.1), ())
        engine.press(engine.slots.spin_key, 1.0)
        engine.tick(max(engine._stop_times) + 0.01)
        engine.tick(engine._effect_deadline + 0.01)
        original = tuple(engine._reels)
        self.assertTrue(engine.holds_available)

        engine.press(engine.slots.reel_keys[0], 0.1)
        engine.press(engine.slots.reel_keys[1], 0.2)
        engine.press(engine.slots.reel_keys[2], 0.3)

        self.assertEqual(engine._holds, {0, 1})
        engine.press(engine.slots.spin_key, engine._effect_deadline + 0.1)
        self.assertEqual(tuple(engine._targets), (original[0], original[1], "bell"))
        engine.tick(max(engine._stop_times) + 0.01)
        self.assertFalse(engine._spin_holds)
        self.assertFalse(engine.holds_available)
        self.assertEqual(engine.nudges, 0)
        self.assertEqual(engine.press(engine.slots.reel_keys[0], 20.0), ())

    def test_five_one_spark_spins_grow_the_pot_by_exactly_one(self) -> None:
        engine = self._engine(("cherry", "lemon", "star") * 5)

        now = 1.0
        for expected_progress in (1, 2, 3, 4, 0):
            events = engine.press(engine.slots.spin_key, now)
            self.assertEqual(events[0].jackpot_progress, expected_progress)
            engine.tick(max(engine._stop_times) + 0.01)
            engine.tick(engine._effect_deadline + 0.01)
            now = engine._effect_deadline + 0.1

        self.assertEqual(engine.jackpot, JACKPOT_SEED + 1)
        self.assertEqual(engine.jackpot_progress, 0)

    def test_independent_paid_spin_return_stays_below_seventy_percent(self) -> None:
        engine = self._engine()
        outcomes = tuple(itertools.product(REEL_STRIP, repeat=3))
        base_return = sum(engine._evaluate(reels)[0] for reels in outcomes) / len(outcomes)
        jackpot_rate = sum(engine._evaluate(reels)[2] for reels in outcomes) / len(outcomes)
        long_run_return = (
            base_return
            + 1 / JACKPOT_CONTRIBUTION_DENOMINATOR
            + JACKPOT_SEED * jackpot_rate
        )

        self.assertGreater(long_run_return, 0.65)
        self.assertLess(long_run_return, 0.70)

    def test_recovery_assists_remain_occasional_on_every_difficulty(self) -> None:
        expected = {
            "easy": (0.12, 0.05),
            "normal": (0.10, 0.04),
            "hard": (0.08, 0.03),
        }

        self.assertEqual(
            {
                name: (settings.nudge_chance, settings.hold_chance)
                for name, settings in DIFFICULTIES.items()
            },
            expected,
        )

    def test_restart_keeps_the_live_wallet_and_progressive_pot(self) -> None:
        engine = NeonJackpotEngine(
            game_layout(15, 5),
            credits=50,
            jackpot=222,
            jackpot_progress=3,
        )
        engine.press(engine.layout.start_key, 0.0)
        engine.credits = 100
        engine.jackpot = 231
        engine.jackpot_progress = 4
        engine.phase = PHASE_RESULTS

        engine.press(engine.layout.start_key, 1.0)

        self.assertEqual(engine.credits, 100)
        self.assertEqual(engine.jackpot, 231)
        self.assertEqual(engine.jackpot_progress, 4)

    def test_a_losing_spin_can_award_one_nudge(self) -> None:
        engine = self._engine(("cherry", "lemon", "star"), nudge=0.0)
        engine.press(engine.slots.spin_key, 1.0)
        stopped_at = max(engine._stop_times)
        engine.tick(stopped_at + 0.01)
        engine.tick(stopped_at + 1.1)

        self.assertEqual(engine.phase, PHASE_READY)
        self.assertEqual(engine.nudges, 1)
        self.assertFalse(engine.holds_available)
        events = engine.press(engine.slots.reel_keys[0], 5.1)
        self.assertEqual(engine.nudges, 0)
        self.assertEqual(events[0].cue, "nudge")

    def test_a_free_spin_cannot_award_another_recovery_assist(self) -> None:
        engine = self._engine(
            ("bolt", "bolt", "bolt", "cherry", "lemon", "star"),
            nudge=0.0,
        )
        engine.press(engine.slots.spin_key, 1.0)
        engine.tick(max(engine._stop_times) + 0.01)
        engine.tick(engine._effect_deadline + 0.01)

        engine.press(engine.slots.spin_key, engine._effect_deadline + 0.1)
        engine.tick(max(engine._stop_times) + 0.01)

        self.assertEqual(engine.nudges, 0)
        self.assertFalse(engine.holds_available)

    def test_three_bolts_award_free_spins_and_multiplier(self) -> None:
        engine = self._engine(("bolt", "bolt", "bolt"))
        engine.press(engine.slots.spin_key, 1.0)
        events = engine.tick(max(engine._stop_times) + 0.01)

        self.assertEqual(engine.free_spins, 3)
        self.assertEqual(engine.multiplier, 2)
        self.assertIn("FREE", engine.result_label)
        self.assertIn("bonus", {event.cue for event in events})

    def test_an_ordinary_prize_plays_the_coin_win_cue(self) -> None:
        engine = self._engine(("cherry", "cherry", "cherry"))
        engine.press(engine.slots.spin_key, 1.0)

        events = engine.tick(max(engine._stop_times) + 0.01)

        self.assertGreater(engine.last_win, 0)
        self.assertIn("win", {event.cue for event in events})

    def test_credit_display_counts_up_on_the_coin_cadence(self) -> None:
        engine = self._engine(("cherry", "cherry", "cherry"))
        engine.press(engine.slots.spin_key, 1.0)
        engine.tick(max(engine._stop_times) + 0.01)
        started = engine._effect_started
        duration, delay, _coins = PAYOUT_VISUALS["win"]
        base = engine.credits - engine.last_win

        before = engine.snapshot(started + delay - 0.01)
        first_coin = engine.snapshot(started + delay + 0.001)
        middle = engine.snapshot(started + delay + (duration - delay) * 0.55)
        finished = engine.snapshot(started + duration)

        self.assertEqual(before.display_credits, base)
        self.assertGreater(first_coin.display_credits, base)
        self.assertGreater(middle.display_credits, first_coin.display_credits)
        self.assertEqual(finished.display_credits, engine.credits)
        self.assertGreater(first_coin.credit_pulse, 0.9)
        self.assertEqual(finished.credit_pulse, 0.0)

    def test_plus_dials_change_bet_spin_and_brake_reels(self) -> None:
        engine = NeonJackpotEngine(
            game_layout(8, 4, True),
            sound_enabled=False,
            rng=random.Random(2),
        )
        engine.press(engine.layout.start_key, 0.0)
        engine.dial(0, "right", 1, 0.1)
        self.assertEqual(engine.bet, 2)
        engine.dial(0, "press", 1, 0.2)
        self.assertEqual(engine.phase, PHASE_SPINNING)
        before = engine._stop_times[0]
        engine.dial(1, "press", 1, engine._spin_started + 0.15)
        self.assertLess(engine._stop_times[0], before)

    def test_paid_spin_animates_the_wager_before_the_reels_move(self) -> None:
        engine = self._engine()

        events = engine.press(engine.slots.spin_key, 1.0)

        self.assertEqual([event.cue for event in events], ["bet"])
        self.assertEqual(engine._spin_started, 1.0 + WAGER_SECONDS)
        middle = engine.snapshot(1.0 + WAGER_SECONDS / 2)
        self.assertAlmostEqual(middle.wager_progress, 0.5)
        self.assertEqual(middle.wager_amount, engine.bet)
        self.assertEqual(engine.snapshot(engine._spin_started + 0.01).wager_progress, -1.0)
        self.assertEqual(engine.tick(engine._spin_started + 0.01), ())

    def test_each_reel_clicks_when_a_symbol_crosses_the_centre(self) -> None:
        engine = self._engine(("star", "bell", "diamond"))
        engine.press(engine.slots.spin_key, 1.0)
        counts = [0, 0, 0]
        now = engine._spin_started
        while not all(engine._stopped):
            now += 0.05
            for event in engine.tick(now):
                if event.cue.startswith("reel_tick_"):
                    counts[int(event.cue[-1]) - 1] += 1

        self.assertEqual(counts, [steps - 1 for steps in engine._total_steps])
        stopped_counts = tuple(counts)
        for event in engine.tick(now + 1.0):
            if event.cue.startswith("reel_tick_"):
                counts[int(event.cue[-1]) - 1] += 1
        self.assertEqual(tuple(counts), stopped_counts)

    def test_matching_first_reels_trigger_fair_decelerating_anticipation(self) -> None:
        engine = self._engine(("lemon", "lemon", "star"))
        engine.press(engine.slots.spin_key, 1.0)
        targets = tuple(engine._targets)
        engine.tick(engine._stop_times[0] + 0.01)
        before = engine._stop_times[2]

        events = engine.tick(engine._stop_times[1] + 0.01)

        self.assertIn("anticipation", {event.cue for event in events})
        self.assertTrue(engine.snapshot(engine._anticipation_started).anticipation)
        self.assertGreater(engine._stop_times[2], before)
        quarter = engine._anticipation_started + engine._anticipation_duration * 0.25
        middle = engine._anticipation_started + engine._anticipation_duration * 0.50
        late = engine._anticipation_started + engine._anticipation_duration * 0.75
        first_distance = engine._travel_at(2, middle) - engine._travel_at(2, quarter)
        second_distance = engine._travel_at(2, late) - engine._travel_at(2, middle)
        self.assertGreater(first_distance, second_distance)
        engine.tick(engine._stop_times[2] + 0.01)
        self.assertEqual(tuple(engine._reels), targets)

    def test_unrelated_first_reels_do_not_fake_anticipation(self) -> None:
        engine = self._engine(("star", "bell", "diamond"))
        engine.press(engine.slots.spin_key, 1.0)
        engine.tick(engine._stop_times[0] + 0.01)

        events = engine.tick(engine._stop_times[1] + 0.01)

        self.assertNotIn("anticipation", {event.cue for event in events})
        self.assertFalse(engine.snapshot(engine._stop_times[1] + 0.02).anticipation)

    def test_reels_have_distinct_stop_cues_and_short_impact_windows(self) -> None:
        engine = self._engine(("star", "bell", "diamond"))
        engine.press(engine.slots.spin_key, 1.0)
        cues = []
        for reel in range(3):
            moment = engine._stop_times[reel] + 0.01
            cues.extend(event.cue for event in engine.tick(moment))
            impact = engine.snapshot(moment + 0.05).reel_impacts[reel]
            self.assertGreaterEqual(impact, 0.0)
            self.assertLess(impact, 1.0)

        self.assertTrue(
            {"reel_stop_1", "reel_stop_2", "reel_stop_3"}.issubset(cues)
        )

    def test_bet_cycles_only_through_values_the_bank_can_cover(self) -> None:
        engine = self._engine()
        engine.credits = 3
        engine.bet = 2

        engine.press(engine.slots.bet_key, 0.1)
        self.assertEqual(engine.bet, 1)
        engine.press(engine.slots.bet_key, 0.2)
        self.assertEqual(engine.bet, 2)

    def test_info_key_cycles_the_declared_paytable(self) -> None:
        engine = self._engine()
        self.assertEqual(engine.snapshot(0.0).paytable_hint, "3 MATCH = WIN")

        engine.press(engine.slots.info_key, 0.1)
        self.assertEqual(engine.snapshot(0.1).paytable_hint, "CHERRY x3")


class _Deck:
    key_count = 6
    columns = 3
    dial_count = 0
    image_size = (72, 72)
    touch_size = (800, 100)
    screensaver_active = False


class NeonJackpotManagerTests(unittest.TestCase):
    def test_six_key_mini_is_rejected_with_a_clear_status(self) -> None:
        bus = EventBus()
        statuses = []
        bus.subscribe("status", lambda _topic, data: statuses.append(data["text"]))
        manager = GameManager(bus, _Deck(), GameSettings(), lambda: None)
        try:
            self.assertFalse(manager.start("neon_jackpot"))
            self.assertFalse(manager.active)
            self.assertIn("at least 8", statuses[-1])
        finally:
            manager.shutdown()


class NeonJackpotRenderTests(unittest.TestCase):
    def test_all_symbols_are_transparent_original_assets(self) -> None:
        for path in sorted(ASSET_DIR.glob("*.png")):
            with self.subTest(symbol=path.stem):
                image = Image.open(path)
                self.assertEqual(image.mode, "RGBA")
                self.assertEqual(image.getpixel((0, 0))[3], 0)
                self.assertIsNotNone(image.getbbox())
        self.assertEqual(len(tuple(ASSET_DIR.glob("*.png"))), 8)

    def test_coin_payouts_grow_with_the_size_of_the_prize(self) -> None:
        durations = {}
        for name in ("win", "bonus", "jackpot"):
            with wave.open(str(ASSET_DIR / f"{name}.wav"), "rb") as sound:
                durations[name] = sound.getnframes() / sound.getframerate()

        self.assertGreater(durations["win"], 0.9)
        self.assertGreater(durations["bonus"], durations["win"])
        self.assertGreater(durations["jackpot"], durations["bonus"])

    def test_extended_machine_soundscape_is_bundled(self) -> None:
        durations = {}
        for name in (
            "bet",
            "reel-tick",
            "anticipation",
            "reel-stop-1",
            "reel-stop-2",
            "reel-stop-3",
            "star-win",
            "bell-win",
            "diamond-win",
            "wild-win",
        ):
            with wave.open(str(ASSET_DIR / f"{name}.wav"), "rb") as sound:
                durations[name] = sound.getnframes() / sound.getframerate()

        self.assertGreater(durations["reel-tick"], 0.02)
        self.assertLess(durations["reel-tick"], 0.08)
        self.assertGreater(durations["anticipation"], 1.5)
        self.assertGreater(durations["reel-stop-3"], durations["reel-stop-1"])

    def test_credit_key_flashes_without_changing_the_payout_step(self) -> None:
        engine = NeonJackpotEngine(
            game_layout(15, 5),
            rng=_OutcomeRandom(("cherry", "cherry", "cherry")),
            now=0.0,
        )
        engine.press(engine.layout.start_key, 0.0)
        engine.press(engine.slots.spin_key, 1.0)
        engine.tick(max(engine._stop_times) + 0.01)
        duration, delay, coins = PAYOUT_VISUALS["win"]
        interval = (duration - delay) / coins
        bright = engine.snapshot(engine._effect_started + delay + 0.001)
        dim = engine.snapshot(engine._effect_started + delay + interval * 0.8)

        self.assertEqual(bright.display_credits, dim.display_credits)
        bright_key = render_keys(bright, (72, 72))[engine.slots.bank_key]
        dim_key = render_keys(dim, (72, 72))[engine.slots.bank_key]
        self.assertIsNotNone(ImageChops.difference(bright_key, dim_key).getbbox())

    def test_jackpot_celebration_animates_every_key_and_its_button(self) -> None:
        engine = NeonJackpotEngine(
            game_layout(15, 5),
            rng=_OutcomeRandom(("seven", "seven", "seven")),
            now=0.0,
        )
        engine.press(engine.layout.start_key, 0.0)
        engine.press(engine.slots.spin_key, 1.0)
        engine.tick(max(engine._stop_times) + 0.01)
        first = render_keys(
            engine.snapshot(engine._effect_started + 0.23),
            (72, 72),
        )
        second = render_keys(
            engine.snapshot(engine._effect_started + 0.47),
            (72, 72),
        )

        changed = [
            index
            for index, (before, after) in enumerate(zip(first, second))
            if ImageChops.difference(before, after).getbbox() is not None
        ]
        self.assertEqual(changed, list(range(15)))
        jackpot_key = engine.slots.jackpot_key
        self.assertIsNotNone(
            ImageChops.difference(first[jackpot_key], second[jackpot_key]).getbbox()
        )

    def test_jackpot_cinematic_has_blackout_777_title_and_coin_acts(self) -> None:
        engine = NeonJackpotEngine(
            game_layout(15, 5),
            rng=_OutcomeRandom(("seven", "seven", "seven")),
            now=0.0,
        )
        engine.press(engine.layout.start_key, 0.0)
        engine.press(engine.slots.spin_key, 1.0)
        engine.tick(max(engine._stop_times) + 0.01)
        moments = (0.05, 0.15, 0.29, 0.58)
        frames = [
            render_keys(
                engine.snapshot(
                    engine._effect_started
                    + PAYOUT_VISUALS["jackpot"][0] * progress
                ),
                (72, 72),
            )
            for progress in moments
        ]

        for before, after in zip(frames, frames[1:]):
            self.assertTrue(
                any(
                    ImageChops.difference(first, second).getbbox() is not None
                    for first, second in zip(before, after)
                )
            )

    def test_wager_token_crosses_the_deck_before_the_reels_move(self) -> None:
        engine = NeonJackpotEngine(game_layout(15, 5), rng=random.Random(8), now=0.0)
        engine.press(engine.layout.start_key, 0.0)
        engine.press(engine.slots.spin_key, 1.0)
        first = render_keys(engine.snapshot(1.05), (72, 72))
        second = render_keys(engine.snapshot(1.25), (72, 72))

        self.assertTrue(
            any(
                ImageChops.difference(before, after).getbbox() is not None
                for before, after in zip(first, second)
            )
        )
        self.assertEqual(engine.snapshot(1.20).reel_offsets, (0.0, 0.0, 0.0))

    def test_each_valuable_symbol_has_a_full_deck_celebration(self) -> None:
        cases = (
            ("star", "star_win"),
            ("bell", "bell_win"),
            ("diamond", "diamond_win"),
            ("wild", "wild_win"),
            ("bolt", "bonus"),
        )
        for symbol, celebration in cases:
            with self.subTest(symbol=symbol):
                engine = NeonJackpotEngine(
                    game_layout(15, 5),
                    rng=_OutcomeRandom((symbol, symbol, symbol)),
                    now=0.0,
                )
                engine.press(engine.layout.start_key, 0.0)
                engine.press(engine.slots.spin_key, 1.0)
                engine.tick(max(engine._stop_times) + 0.01)
                duration = PAYOUT_VISUALS[celebration][0]
                first = render_keys(
                    engine.snapshot(engine._effect_started + duration * 0.28),
                    (72, 72),
                )
                second = render_keys(
                    engine.snapshot(engine._effect_started + duration * 0.54),
                    (72, 72),
                )

                self.assertEqual(engine.snapshot(engine._effect_started).celebration, celebration)
                changed = sum(
                    ImageChops.difference(before, after).getbbox() is not None
                    for before, after in zip(first, second)
                )
                self.assertEqual(changed, 15)

    def test_every_supported_geometry_renders_a_complete_cabinet(self) -> None:
        for keys, columns in ((8, 4), (15, 5), (32, 8)):
            with self.subTest(keys=keys):
                engine = NeonJackpotEngine(game_layout(keys, columns), now=0.0)
                engine.press(engine.layout.start_key, 0.0)
                images = render_keys(engine.snapshot(0.1), (72, 72))
                self.assertEqual(len(images), keys)
                self.assertTrue(all(image.size == (72, 72) for image in images))
                self.assertGreater(len({image.tobytes() for image in images}), 4)

    def test_transient_effects_render_on_every_supported_geometry(self) -> None:
        for keys, columns in ((8, 4), (15, 5), (32, 8)):
            with self.subTest(keys=keys):
                engine = NeonJackpotEngine(
                    game_layout(keys, columns),
                    rng=_OutcomeRandom(("lemon", "lemon", "star")),
                    now=0.0,
                )
                engine.press(engine.layout.start_key, 0.0)
                engine.press(engine.slots.spin_key, 1.0)
                wager = render_keys(
                    engine.snapshot(1.0 + WAGER_SECONDS * 0.55),
                    (72, 72),
                )
                engine.tick(engine._stop_times[0] + 0.01)
                engine.tick(engine._stop_times[1] + 0.01)
                anticipation = render_keys(
                    engine.snapshot(
                        engine._anticipation_started
                        + engine._anticipation_duration * 0.45
                    ),
                    (72, 72),
                )

                jackpot = NeonJackpotEngine(
                    game_layout(keys, columns),
                    rng=_OutcomeRandom(("seven", "seven", "seven")),
                    now=0.0,
                )
                jackpot.press(jackpot.layout.start_key, 0.0)
                jackpot.press(jackpot.slots.spin_key, 1.0)
                jackpot.tick(max(jackpot._stop_times) + 0.01)
                cinematic = render_keys(
                    jackpot.snapshot(jackpot._effect_started + 1.25),
                    (72, 72),
                )

                for frame in (wager, anticipation, cinematic):
                    self.assertEqual(len(frame), keys)
                    self.assertTrue(all(image.size == (72, 72) for image in frame))

    def test_spinning_reel_frame_moves_without_changing_the_outcome(self) -> None:
        engine = NeonJackpotEngine(
            game_layout(15, 5),
            rng=random.Random(4),
            now=0.0,
        )
        engine.press(engine.layout.start_key, 0.0)
        engine.press(engine.slots.spin_key, 0.1)
        targets = tuple(engine._targets)
        first = render_keys(
            engine.snapshot(engine._spin_started + 0.10),
            (72, 72),
        )[engine.slots.reel_keys[0]]
        second = render_keys(
            engine.snapshot(engine._spin_started + 0.14),
            (72, 72),
        )[engine.slots.reel_keys[0]]

        self.assertEqual(tuple(engine._targets), targets)
        self.assertIsNotNone(ImageChops.difference(first, second).getbbox())

    def test_reels_move_by_less_than_one_quarter_key_per_logical_frame(self) -> None:
        engine = NeonJackpotEngine(
            game_layout(15, 5),
            rng=random.Random(4),
            now=0.0,
        )
        engine.press(engine.layout.start_key, 0.0)
        engine.press(engine.slots.spin_key, 0.1)

        self.assertLess(max(engine._reel_speeds) * 0.05, 0.25)

    def test_vertical_reel_is_continuous_across_a_strip_step(self) -> None:
        engine = NeonJackpotEngine(
            game_layout(15, 5),
            rng=random.Random(4),
            now=0.0,
        )
        engine.press(engine.layout.start_key, 0.0)
        engine.press(engine.slots.spin_key, 0.1)
        speed = engine._reel_speeds[0]
        before = engine._spin_started + 0.999 / speed
        after = engine._spin_started + 1.001 / speed

        frames = [
            render_keys(engine.snapshot(moment), (72, 72))
            for moment in (before, after)
        ]
        stacks = []
        for frame in frames:
            stack = Image.new("RGB", (72, 216))
            for row, key in enumerate(engine.slots.reel_windows[0]):
                stack.paste(frame[key], (0, row * 72))
            stacks.append(stack)

        self.assertEqual(stacks[0].tobytes(), stacks[1].tobytes())

    def test_physical_writes_group_each_vertical_reel(self) -> None:
        engine = NeonJackpotEngine(game_layout(15, 5), now=0.0)
        engine.press(engine.layout.start_key, 0.0)
        snapshot = engine.snapshot(0.1)

        order = frame_write_order(snapshot)

        expected_reels = tuple(
            key for window in engine.slots.reel_windows for key in window
        )
        self.assertEqual(order[:9], expected_reels)
        self.assertEqual(tuple(sorted(order)), tuple(range(15)))

    def test_plus_hud_contains_visible_reels_and_stats(self) -> None:
        engine = NeonJackpotEngine(game_layout(8, 4, True), now=0.0)
        engine.press(engine.layout.start_key, 0.0)
        image = touchscreen_hud(engine.snapshot(0.1), (800, 100))

        self.assertEqual(image.size, (800, 100))
        background = Image.new("RGB", image.size, "#061711")
        self.assertIsNotNone(ImageChops.difference(image, background).getbbox())


if __name__ == "__main__":
    unittest.main()
