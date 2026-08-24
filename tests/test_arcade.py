from __future__ import annotations

import time
import unittest
import tempfile
import threading
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from linuxstreamdeck.core.config import (
    ArcadeSettings,
    Config,
    GameSettings,
    KeyConfig,
    Profile,
)
from linuxstreamdeck.core.events import EventBus
from linuxstreamdeck.games.challenges import ChallengeService
from linuxstreamdeck.games.arcade_audio import (
    ASSET_ROOT,
    CUE_FILES,
    ArcadeSoundPlayer,
)
from linuxstreamdeck.games.economy import (
    JACKPOT_CONTRIBUTION_DENOMINATOR,
    JACKPOT_SEED,
    REFILL_SECONDS,
    ArcadeEconomy,
)
from linuxstreamdeck.games.manager import GameManager
from linuxstreamdeck.games.arcade_render import render_access_keys
from linuxstreamdeck.games.common import game_layout
from linuxstreamdeck.app import LinuxStreamDeckApp
from linuxstreamdeck.ui.arcade_settings import (
    ArcadeSettingsDialog,
    _set_challenge_state,
)
from linuxstreamdeck.ui.window import MainWindow


class _Deck:
    key_count = 15
    columns = 5
    dial_count = 0
    image_size = (72, 72)
    touch_size = (800, 100)
    screensaver_active = False

    def __init__(self):
        self.images = {}

    def set_key_image(self, index, image):
        self.images[index] = image

    def stop_screensaver(self):
        return None

    def set_screensaver_suppressed(self, *_args, **_kwargs):
        return None


class _Sound:
    def play(self, *_args):
        return None

    def cancel(self):
        return None

    def shutdown(self):
        return None


class ArcadeConfigTests(unittest.TestCase):
    def test_new_and_old_configurations_receive_the_welcome_wallet(self) -> None:
        new = Config()
        old_raw = new._serializable_dict()
        old_raw["games"].pop("arcade")

        migrated = Config.from_dict(old_raw)

        self.assertEqual(new.games.arcade.balance, 250)
        self.assertEqual(new.games.arcade.jackpot, JACKPOT_SEED)
        self.assertEqual(new.games.arcade.jackpot_progress, 0)
        self.assertEqual(migrated.games.arcade.balance, 250)
        self.assertEqual(migrated.games.arcade.jackpot, JACKPOT_SEED)
        self.assertEqual(migrated.games.arcade.jackpot_progress, 0)
        self.assertEqual(
            set(migrated.games.arcade.unlocked_games),
            {"circuit_breaker", "mole_smash", "neon_jackpot"},
        )

    def test_arcade_progress_round_trips_with_bounded_values(self) -> None:
        raw = Config()._serializable_dict()
        raw["games"]["arcade"] = {
            "balance": 432,
            "jackpot": 777,
            "jackpot_progress": 4,
            "unlocked_games": ["neon_relay", "neon_relay"],
            "completed_challenges": ["config.first_key"],
            "next_refill_at": 12345.5,
            "refill_sound_enabled": False,
            "refill_visual_enabled": True,
        }

        arcade = Config.from_dict(raw).games.arcade

        self.assertEqual(arcade.balance, 432)
        self.assertEqual(arcade.jackpot, 777)
        self.assertEqual(arcade.jackpot_progress, 4)
        self.assertEqual(arcade.unlocked_games, ["neon_relay"])
        self.assertEqual(arcade.completed_challenges, ["config.first_key"])
        self.assertEqual(arcade.next_refill_at, 12345.5)
        self.assertFalse(arcade.refill_sound_enabled)
        self.assertTrue(arcade.refill_visual_enabled)

    def test_portable_bundle_preserves_wallet_unlocks_and_challenges(self) -> None:
        source = Config()
        source.games.arcade.balance = 321
        source.games.arcade.jackpot = 654
        source.games.arcade.jackpot_progress = 3
        source.games.arcade.unlocked_games.append("neon_relay")
        source.games.arcade.completed_challenges.append("config.folder")
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "arcade.lsdconfig"
            source.export_bundle(bundle)
            destination = Config()

            destination.import_bundle(bundle)

        self.assertEqual(destination.games.arcade.balance, 321)
        self.assertEqual(destination.games.arcade.jackpot, 654)
        self.assertEqual(destination.games.arcade.jackpot_progress, 3)
        self.assertIn("neon_relay", destination.games.arcade.unlocked_games)
        self.assertIn(
            "config.folder", destination.games.arcade.completed_challenges
        )


class ArcadeEconomyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = 1_000.0
        self.bus = EventBus()
        self.settings = ArcadeSettings(next_refill_at=self.now + REFILL_SECONDS)
        self.economy = ArcadeEconomy(
            self.settings, self.bus, wall_clock=lambda: self.now
        )
        self.economy.initialize()

    def test_unlock_is_atomic_permanent_and_idempotent(self) -> None:
        self.assertTrue(self.economy.unlock("pulse_memory"))
        self.assertEqual(self.economy.balance, 175)
        self.assertTrue(self.economy.is_unlocked("pulse_memory"))

        self.assertTrue(self.economy.unlock("pulse_memory"))
        self.assertEqual(self.economy.balance, 175)

    def test_rescue_waits_for_both_zero_balance_and_24_hours(self) -> None:
        self.assertTrue(self.economy.spend(250))
        self.assertFalse(self.economy.check_refill())
        self.now += REFILL_SECONDS

        refills = []
        self.bus.subscribe("arcade.refill", lambda _t, data: refills.append(data))
        self.assertTrue(self.economy.check_refill())

        self.assertEqual(self.economy.balance, 100)
        self.assertEqual(refills[0]["amount"], 100)
        self.assertEqual(self.settings.next_refill_at, self.now + REFILL_SECONDS)

    def test_overdue_rescue_stays_ready_until_the_wallet_is_empty(self) -> None:
        self.now += REFILL_SECONDS
        self.assertFalse(self.economy.check_refill())
        self.assertTrue(self.economy.spend(250))
        self.assertEqual(self.economy.balance, 100)
        self.assertFalse(self.economy.check_refill())

    def test_challenge_reward_can_only_be_claimed_once(self) -> None:
        self.assertTrue(
            self.economy.award_challenge("one", 15, "One", announce=False)
        )
        self.assertFalse(
            self.economy.award_challenge("one", 15, "One", announce=False)
        )
        self.assertEqual(self.economy.balance, 265)

    def test_fractional_jackpot_contribution_survives_every_commit(self) -> None:
        for progress in range(1, JACKPOT_CONTRIBUTION_DENOMINATOR):
            self.economy.apply_jackpot(-1, JACKPOT_SEED, progress)
            self.assertEqual(self.economy.jackpot, JACKPOT_SEED)
            self.assertEqual(self.economy.jackpot_progress, progress)

        self.economy.apply_jackpot(-1, JACKPOT_SEED + 1, 0)

        self.assertEqual(self.economy.jackpot, JACKPOT_SEED + 1)
        self.assertEqual(self.economy.jackpot_progress, 0)
        self.assertEqual(self.economy.balance, 245)


class ChallengeServiceTests(unittest.TestCase):
    def test_existing_configuration_is_scanned_once_and_summarised(self) -> None:
        config = Config(
            profiles=[Profile(name="One"), Profile(name="Two")],
        )
        config.profiles[0].pages[0].keys[0] = KeyConfig(
            action="sys.clock",
            label="Clock",
        )
        bus = EventBus()
        economy = ArcadeEconomy(config.games.arcade, bus, wall_clock=lambda: 10.0)
        economy.initialize()
        summaries = []
        bus.subscribe(
            "arcade.challenge_summary", lambda _t, data: summaries.append(data)
        )
        service = ChallengeService(config, bus, economy)

        awarded = service.scan(retroactive=True)
        again = service.scan(retroactive=True)

        self.assertEqual(
            {challenge.id for challenge in awarded},
            {"config.first_key", "config.second_profile"},
        )
        self.assertEqual(again, ())
        self.assertEqual(economy.balance, 260)
        self.assertEqual(summaries[0]["count"], 2)

    def test_success_only_events_are_idempotent(self) -> None:
        config = Config()
        bus = EventBus()
        economy = ArcadeEconomy(config.games.arcade, bus, wall_clock=lambda: 10.0)
        economy.initialize()
        ChallengeService(config, bus, economy)

        bus.emit("obs.connected")
        bus.emit("obs.connected")
        bus.emit("action.succeeded", action="obs.record")
        bus.emit("action.succeeded", action="steam.game.launch")

        self.assertEqual(economy.balance, 280)
        self.assertTrue(economy.completed("service.obs_connect"))
        self.assertTrue(economy.completed("action.obs"))
        self.assertTrue(economy.completed("action.steam_launch"))


class GameManagerEconomyTests(unittest.TestCase):
    def _manager(self, settings: GameSettings, arcade_sound=None):
        bus = EventBus()
        economy = ArcadeEconomy(settings.arcade, bus, wall_clock=lambda: time.time())
        return GameManager(
            bus,
            _Deck(),
            settings,
            lambda: None,
            sound_player=_Sound(),
            economy=economy,
            arcade_sound=arcade_sound,
        )

    def test_locked_game_requires_confirmation_then_charges_each_run(self) -> None:
        settings = GameSettings()
        sounds = []
        manager = self._manager(settings, sounds.append)
        try:
            self.assertTrue(manager.start("pulse_memory"))
            self.assertEqual(manager.phase, "locked")
            start = manager._engine.layout.start_key

            manager.press_virtual(start)
            self.assertEqual(settings.arcade.balance, 250)
            self.assertEqual(manager.phase, "locked")
            self.assertEqual(sounds, ["unlock_prompt"])
            manager.press_virtual(start)
            self.assertEqual(settings.arcade.balance, 175)
            self.assertEqual(manager.phase, "lobby")
            self.assertEqual(
                sounds, ["unlock_prompt", "unlock_success"]
            )

            manager.press_virtual(start)
            self.assertEqual(settings.arcade.balance, 170)
            self.assertNotEqual(manager.phase, "lobby")
        finally:
            manager.shutdown()

    def test_starter_game_still_costs_sparks_on_start_and_again(self) -> None:
        settings = GameSettings()
        manager = self._manager(settings)
        try:
            self.assertTrue(manager.start("circuit_breaker"))
            start = manager._engine.layout.start_key
            manager.press_virtual(start)
            self.assertEqual(settings.arcade.balance, 245)
            with manager._lock:
                manager._engine.phase = "results"
            manager.press_virtual(start)
            self.assertEqual(settings.arcade.balance, 240)
        finally:
            manager.shutdown()

    def test_result_specific_again_key_is_also_charged(self) -> None:
        settings = GameSettings(
            arcade=ArcadeSettings(
                unlocked_games=[
                    "circuit_breaker",
                    "minesweeper",
                    "mole_smash",
                    "neon_jackpot",
                ]
            )
        )
        manager = self._manager(settings)
        try:
            self.assertTrue(manager.start("minesweeper"))
            manager.press_virtual(manager._engine.layout.start_key)
            self.assertEqual(settings.arcade.balance, 240)
            with manager._lock:
                manager._engine.phase = "results"
            manager.press_virtual(manager._engine._mode_key)
            self.assertEqual(settings.arcade.balance, 230)
        finally:
            manager.shutdown()

    def test_jackpot_uses_the_global_wallet_and_progressive_pot(self) -> None:
        settings = GameSettings(
            arcade=ArcadeSettings(balance=50, jackpot=222)
        )
        manager = self._manager(settings)
        try:
            self.assertTrue(manager.start("neon_jackpot"))
            manager.press_virtual(manager._engine.layout.start_key)
            self.assertEqual(manager._engine.credits, 50)
            self.assertEqual(manager._engine.jackpot, 222)

            manager.press_virtual(manager._engine.slots.spin_key)
            self.assertEqual(settings.arcade.balance, 49)
            self.assertEqual(settings.arcade.jackpot, 222)
            self.assertEqual(settings.arcade.jackpot_progress, 1)
        finally:
            manager.shutdown()


class ArcadeRenderTests(unittest.TestCase):
    def test_every_access_mode_fills_every_supported_grid(self) -> None:
        for keys, columns in ((6, 3), (8, 4), (15, 5), (32, 8)):
            layout = game_layout(keys, columns)
            for mode, confirming in (
                ("locked", False),
                ("locked", True),
                ("funds", False),
            ):
                with self.subTest(keys=keys, mode=mode, confirming=confirming):
                    images = render_access_keys(
                        layout,
                        (72, 72),
                        name="Colour Mastermind",
                        balance=42,
                        cost=120,
                        mode=mode,
                        confirming=confirming,
                    )
                    self.assertEqual(len(images), keys)
                    self.assertTrue(
                        all(image.size == (72, 72) for image in images)
                    )


class ArcadeSoundTests(unittest.TestCase):
    def test_every_global_arcade_cue_is_bundled_pcm_audio(self) -> None:
        self.assertEqual(
            set(CUE_FILES),
            {"refill", "unlock_prompt", "unlock_success"},
        )
        for filename, _volume in CUE_FILES.values():
            with self.subTest(filename=filename), wave.open(
                str(ASSET_ROOT / filename), "rb"
            ) as source:
                self.assertEqual(source.getnchannels(), 1)
                self.assertEqual(source.getsampwidth(), 2)
                self.assertEqual(source.getframerate(), 44_100)
                self.assertGreater(source.getnframes(), 0)

    @patch("linuxstreamdeck.games.arcade_audio.play_audio")
    def test_prompt_and_success_are_queued_in_order(self, play_audio) -> None:
        played = []
        both = threading.Event()

        def capture(path, _volume, **_kwargs):
            played.append(Path(path).name)
            if len(played) == 2:
                both.set()

        play_audio.side_effect = capture
        player = ArcadeSoundPlayer()
        try:
            player.play("unlock_prompt")
            player.play("unlock_success")
            self.assertTrue(both.wait(1.0))
        finally:
            player.shutdown()

        self.assertEqual(
            played, ["unlock-prompt.wav", "unlock-success.wav"]
        )


class ArcadeDialogTests(unittest.TestCase):
    def test_opening_arcade_twice_presents_one_dialog(self) -> None:
        instances = []

        class FakeDialog:
            def __init__(self, parent, app, on_close=None):
                self.parent = parent
                self.app = app
                self.on_close = on_close
                self.presented = 0
                instances.append(self)

            def present(self):
                self.presented += 1

        window = SimpleNamespace(_arcade_dialog=None, app=object())
        window._arcade_dialog_closed = (
            lambda dialog: MainWindow._arcade_dialog_closed(window, dialog)
        )
        with patch(
            "linuxstreamdeck.ui.arcade_settings.ArcadeSettingsDialog",
            FakeDialog,
        ):
            MainWindow.open_arcade_settings(window)
            MainWindow.open_arcade_settings(window)

        self.assertEqual(len(instances), 1)
        self.assertEqual(instances[0].presented, 2)

        instances[0].on_close(instances[0])
        self.assertIsNone(window._arcade_dialog)

    def test_activating_a_game_row_closes_arcade_then_requests_it(self) -> None:
        calls = []
        dialog = SimpleNamespace(
            close=lambda: calls.append("close"),
            app=SimpleNamespace(
                request_game=lambda game: calls.append(("game", game))
            ),
        )

        ArcadeSettingsDialog._launch_game(dialog, None, "neon_relay")

        self.assertEqual(calls, ["close", ("game", "neon_relay")])

    def test_completed_challenge_has_icon_tint_and_highlighted_reward(self) -> None:
        class FakeWidget:
            def __init__(self):
                self.classes = set()
                self.visible = False
                self.subtitle = ""

            def add_css_class(self, css):
                self.classes.add(css)

            def remove_css_class(self, css):
                self.classes.discard(css)

            def set_visible(self, visible):
                self.visible = bool(visible)

            def set_subtitle(self, subtitle):
                self.subtitle = subtitle

        row, icon, reward = FakeWidget(), FakeWidget(), FakeWidget()

        _set_challenge_state(row, icon, reward, "Save any key.", True)
        self.assertTrue(icon.visible)
        self.assertIn("arcade-challenge-complete", row.classes)
        self.assertIn("success", reward.classes)
        self.assertTrue(row.subtitle.startswith("Completed"))

        _set_challenge_state(row, icon, reward, "Save any key.", False)
        self.assertFalse(icon.visible)
        self.assertNotIn("arcade-challenge-complete", row.classes)
        self.assertIn("dim-label", reward.classes)


class ArcadeAlertTests(unittest.TestCase):
    def test_refill_alert_waits_for_game_and_obs_then_honours_each_switch(self) -> None:
        bus = EventBus()
        notifications = []
        bus.subscribe("notification", lambda _t, data: notifications.append(data))
        calls = []
        app = SimpleNamespace(
            _arcade_game_active=True,
            _arcade_obs_active=True,
            _arcade_alerts=[
                {
                    "id": "refill",
                    "title": "Daily rescue",
                    "body": "+100 Sparks",
                    "sound": True,
                    "visual": False,
                }
            ],
            bus=bus,
            arcade_sound=SimpleNamespace(
                play_refill=lambda: calls.append("sound")
            ),
            controller=SimpleNamespace(
                show_arcade_flash=lambda: calls.append("visual")
            ),
        )

        LinuxStreamDeckApp._flush_arcade_alerts(app)
        self.assertEqual(notifications, [])
        app._arcade_game_active = False
        LinuxStreamDeckApp._flush_arcade_alerts(app)
        self.assertEqual(notifications, [])
        app._arcade_obs_active = False
        LinuxStreamDeckApp._flush_arcade_alerts(app)

        self.assertEqual(len(notifications), 1)
        self.assertEqual(calls, ["sound"])


if __name__ == "__main__":
    unittest.main()
