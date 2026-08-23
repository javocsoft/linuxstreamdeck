"""Automatic Steam game → Twitch category policy and its toggle key."""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from linuxstreamdeck.core import actions as registry
from linuxstreamdeck.core.config import (
    Config,
    TwitchCategoryMapping,
)
from linuxstreamdeck.core.events import EventBus
from linuxstreamdeck.core.steam import SteamGame
from linuxstreamdeck.twitch import actions as _twitch_actions  # noqa: F401
from linuxstreamdeck.twitch.auto_category import (
    COMMAND_TOPIC,
    AutomaticCategoryManager,
)
from linuxstreamdeck.twitch.client import CategorySuggestion
from linuxstreamdeck.twitch.http import TwitchError


def game(appid: str, name: str) -> SteamGame:
    return SteamGame(appid, name, 0, Path("/games"))


class FakeTwitch:
    linked = True

    def __init__(self) -> None:
        self.categories: list[tuple[str, str]] = []
        self.exact: dict[str, CategorySuggestion] = {}
        self.snapshot: dict = {}
        self.failure: Exception | None = None

    @staticmethod
    def missing_scopes():
        return ()

    def exact_category(self, name: str):
        if self.failure:
            raise self.failure
        return self.exact.get(name)

    def channel(self) -> dict:
        return dict(self.snapshot)

    def set_category_id(self, category_id: str, name: str = "") -> str:
        if self.failure:
            raise self.failure
        self.categories.append((category_id, name))
        self.snapshot = {"category_id": category_id, "category": name}
        return name


class AutomaticCategoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = Config()
        self.config.twitch.automatic_category = True
        self.config.save = Mock()
        self.bus = EventBus()
        self.twitch = FakeTwitch()
        self.running: list[SteamGame] = []
        self.manager = AutomaticCategoryManager(
            self.config,
            self.bus,
            self.twitch,
            detector=lambda: tuple(self.running),
            stable_seconds=10,
            start_worker=False,
        )
        self.addCleanup(self.manager.stop)
        self.bus.emit("obs.outputs", recording=False, streaming=True)

    def _stable(self, now: float = 0.0) -> None:
        self.manager.poll_once(now)
        self.manager.poll_once(now + 11)

    def test_a_saved_mapping_updates_twitch_after_the_game_is_stable(self) -> None:
        self.config.twitch.category_mappings["100"] = TwitchCategoryMapping(
            "509658", "Just Chatting"
        )
        self.running = [game("100", "Portal 2")]

        self._stable()

        self.assertEqual(self.twitch.categories, [("509658", "Just Chatting")])
        state = self.manager.snapshot()
        self.assertEqual(state.detected_appid, "100")
        self.assertEqual(state.category_name, "Just Chatting")

    def test_an_exact_twitch_name_is_learned_and_applied_once(self) -> None:
        self.running = [game("100", "Portal 2")]
        self.twitch.exact["Portal 2"] = CategorySuggestion(
            "Portal 2", "", "490272"
        )

        self._stable()

        mapping = self.config.twitch.category_mappings["100"]
        self.assertEqual((mapping.category_id, mapping.category_name), (
            "490272", "Portal 2"
        ))
        self.assertEqual(self.twitch.categories, [("490272", "Portal 2")])
        self.assertTrue(self.config.save.called)

    def test_an_uncertain_name_waits_for_a_mapping_without_changing_twitch(self) -> None:
        self.running = [game("100", "Skyrim Special Edition")]

        self._stable()

        state = self.manager.snapshot()
        self.assertEqual(state.pending_appid, "100")
        self.assertIn("Choose a Twitch category", state.status)
        self.assertEqual(self.twitch.categories, [])

    def test_multiple_games_at_first_detection_are_never_guessed(self) -> None:
        self.running = [game("100", "Portal 2"), game("200", "Doom")]

        self._stable()

        self.assertIn("More than one", self.manager.snapshot().status)
        self.assertEqual(self.twitch.categories, [])

    def test_one_new_game_wins_a_transition_while_the_old_one_is_still_open(self) -> None:
        self.config.twitch.category_mappings.update({
            "100": TwitchCategoryMapping("1", "Portal 2"),
            "200": TwitchCategoryMapping("2", "Doom"),
        })
        old = game("100", "Portal 2")
        new = game("200", "Doom")
        self.running = [old]
        self._stable(0)
        self.running = [old, new]

        self._stable(20)

        self.assertEqual(self.twitch.categories, [
            ("1", "Portal 2"), ("2", "Doom")
        ])

    def test_a_manual_choice_is_kept_until_the_game_changes(self) -> None:
        self.config.twitch.category_mappings["100"] = TwitchCategoryMapping(
            "1", "Portal 2"
        )
        self.running = [game("100", "Portal 2")]
        self._stable()

        self.bus.emit(COMMAND_TOPIC, command="manual")
        self.manager.poll_once(30)

        self.assertEqual(self.twitch.categories, [("1", "Portal 2")])
        self.assertIn("manually selected", self.manager.snapshot().status)

    def test_an_external_category_change_is_kept_after_the_grace_period(self) -> None:
        self.config.twitch.category_mappings["100"] = TwitchCategoryMapping(
            "1", "Portal 2"
        )
        self.running = [game("100", "Portal 2")]
        self._stable()
        self.twitch.snapshot = {"category_id": "2", "category": "Just Chatting"}

        self.manager.poll_once(50)

        self.assertEqual(self.twitch.categories, [("1", "Portal 2")])
        self.assertIn("manually selected", self.manager.snapshot().status)

    def test_it_does_nothing_while_obs_is_not_streaming_or_it_is_paused(self) -> None:
        self.config.twitch.category_mappings["100"] = TwitchCategoryMapping(
            "1", "Portal 2"
        )
        self.running = [game("100", "Portal 2")]
        self.bus.emit("obs.outputs", recording=True, streaming=False)

        self._stable()

        self.assertEqual(self.twitch.categories, [])
        self.assertIn("OBS stream", self.manager.snapshot().status)
        self.config.twitch.automatic_category_paused = True
        self.bus.emit("obs.outputs", recording=False, streaming=True)
        self._stable(20)
        self.assertEqual(self.twitch.categories, [])
        self.assertIn("paused", self.manager.snapshot().status)

    def test_a_twitch_failure_retries_instead_of_becoming_an_unresolved_game(self) -> None:
        self.running = [game("100", "Portal 2")]
        self.twitch.failure = TwitchError("network down")

        self._stable()

        state = self.manager.snapshot()
        self.assertEqual(state.pending_appid, "")
        self.assertIn("will retry", state.status)


class AutomaticCategoryToggleActionTests(unittest.TestCase):
    def test_the_key_enables_then_pauses_the_global_policy(self) -> None:
        config = Config()
        config.save = Mock()
        bus = EventBus()
        twitch = FakeTwitch()
        manager = AutomaticCategoryManager(
            config, bus, twitch, start_worker=False
        )
        self.addCleanup(manager.stop)
        ctx = SimpleNamespace(
            bus=bus,
            controller=SimpleNamespace(twitch_categories=manager),
        )
        action = registry.get("twitch.auto_category")

        action.execute(ctx, {})
        enabled = action.feedback(ctx, {})
        action.execute(ctx, {})
        paused = action.feedback(ctx, {})

        self.assertTrue(config.twitch.automatic_category)
        self.assertTrue(config.twitch.automatic_category_paused)
        self.assertTrue(enabled["active"])
        self.assertEqual(enabled["badge"], "AUTO")
        self.assertEqual(paused["badge"], "PAUSE")


class AutomaticCategoryConfigTests(unittest.TestCase):
    def test_policy_and_public_mappings_round_trip_in_the_exported_config(self) -> None:
        config = Config()
        config.twitch.automatic_category = True
        config.twitch.automatic_category_paused = True
        config.twitch.category_mappings["100"] = TwitchCategoryMapping(
            "490272", "Portal 2"
        )

        restored = Config.from_dict(config._serializable_dict())

        self.assertTrue(restored.twitch.automatic_category)
        self.assertTrue(restored.twitch.automatic_category_paused)
        self.assertEqual(
            restored.twitch.category_mappings["100"].category_name,
            "Portal 2",
        )

    def test_malformed_mapping_entries_are_dropped(self) -> None:
        restored = Config.from_dict({
            "twitch": {
                "category_mappings": {
                    "not-an-app": {"category_id": "1", "category_name": "X"},
                    "100": {"category_id": "bad", "category_name": "X"},
                    "200": {"category_id": "2", "category_name": "Doom"},
                }
            }
        })

        self.assertEqual(list(restored.twitch.category_mappings), ["200"])


if __name__ == "__main__":
    unittest.main()
