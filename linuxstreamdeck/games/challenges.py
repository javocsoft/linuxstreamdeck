"""One-time Spark Challenges derived from useful LinuxStreamDeck features."""

from __future__ import annotations

from dataclasses import dataclass

from ..core.actions import REGISTRY
from ..core.config import (
    EXIT_DISPLAY_DEFAULT,
    KIND_FOLDER,
    KIND_MULTI,
    KIND_PRESS,
    KIND_TOGGLE,
    STEP_FIELDS,
)


@dataclass(frozen=True)
class SparkChallenge:
    id: str
    title: str
    description: str
    reward: int


CHALLENGES = (
    SparkChallenge("config.first_key", "Create your first key", "Save any configured key.", 5),
    SparkChallenge("config.second_profile", "Create a second profile", "Keep separate layouts for two activities.", 5),
    SparkChallenge("config.page_navigation", "Build page navigation", "Create another page and a key that moves between pages.", 10),
    SparkChallenge("config.folder", "Create a folder", "Organise keys inside a nested folder.", 10),
    SparkChallenge("config.multi_three", "Build a three-step action", "Use at least three steps in one multiple action.", 15),
    SparkChallenge("config.toggle", "Create a toggle key", "Configure separate ON and OFF action lists.", 15),
    SparkChallenge("config.press_gesture", "Use an advanced press", "Configure a double-press or long-press action.", 15),
    SparkChallenge("config.steam_key", "Create a Steam game key", "Put an installed Steam game on the deck.", 15),
    SparkChallenge("action.steam_launch", "Launch a Steam game", "Successfully launch a game from its deck key.", 5),
    SparkChallenge("service.obs_connect", "Connect OBS", "Complete a successful obs-websocket connection.", 10),
    SparkChallenge("action.obs", "Run an OBS action", "Successfully execute any OBS key action.", 15),
    SparkChallenge("config.five_categories", "Mix five action categories", "Use actions from five different catalogue categories.", 20),
    SparkChallenge("config.export", "Back up your setup", "Export a portable LinuxStreamDeck configuration.", 20),
    SparkChallenge("config.screensaver", "Configure a screen saver", "Enable an animated idle display.", 10),
    SparkChallenge("config.exit_display", "Configure the exit display", "Choose a clean-exit display other than the default.", 10),
    SparkChallenge("game.first_victory", "Win an Arcade game", "Earn your first clear victory outside Neon Jackpot.", 10),
    SparkChallenge("game.complete.easy", "Complete Easy", "Finish any Arcade game on Easy difficulty.", 5),
    SparkChallenge("game.complete.normal", "Complete Normal", "Finish any Arcade game on Normal difficulty.", 5),
    SparkChallenge("game.complete.hard", "Complete Hard", "Finish any Arcade game on Hard difficulty.", 5),
    SparkChallenge("game.first_record", "Set an Arcade record", "Set your first new built-in game record.", 5),
)

CHALLENGE_BY_ID = {challenge.id: challenge for challenge in CHALLENGES}


def _walk_key(key):
    yield key
    contents = getattr(key, "contents", None)
    if contents is not None:
        for child in contents.keys.values():
            yield from _walk_key(child)


def configured_keys(config):
    workspaces = getattr(config, "decks", ())
    profile_groups = (
        (workspace.profiles for workspace in workspaces)
        if workspaces
        else (config.profiles,)
    )
    for profiles in profile_groups:
        for profile in profiles:
            for page in profile.pages:
                for key in page.keys.values():
                    yield from _walk_key(key)
                for dial in page.dials.values():
                    yield dial


def _action_ids(key) -> list[str]:
    result = []
    if getattr(key, "action", ""):
        result.append(key.action)
    for field_name in STEP_FIELDS:
        result.extend(
            step.action for step in getattr(key, field_name, ()) if step.action
        )
    return result


class ChallengeService:
    """Scans durable configuration and listens for success-only milestones."""

    def __init__(self, config, bus, economy) -> None:
        self.config = config
        self.bus = bus
        self.economy = economy
        bus.subscribe("configuration.changed", self._scan_event)
        bus.subscribe("profile.changed", self._scan_event)
        bus.subscribe("page.changed", self._scan_event)
        bus.subscribe("config.exported", self._exported)
        bus.subscribe("obs.connected", self._obs_connected)
        bus.subscribe("action.succeeded", self._action_succeeded)
        bus.subscribe("game.completed", self._game_completed)

    def adopt(self, config) -> None:
        self.config = config
        self.scan(retroactive=True)

    def scan(self, *, retroactive: bool = False) -> tuple[SparkChallenge, ...]:
        keys = list(configured_keys(self.config))
        actions = [action for key in keys for action in _action_ids(key)]
        categories = {
            registered.category
            for action in actions
            if (registered := REGISTRY.get(action)) is not None
            and registered.category
        }
        workspaces = tuple(getattr(self.config, "decks", ()))
        profiles = (
            [
                profile
                for workspace in workspaces
                for profile in workspace.profiles
            ]
            if workspaces
            else list(self.config.profiles)
        )
        total_pages = sum(len(profile.pages) for profile in profiles)
        observed = {
            "config.first_key": any(not key.is_empty() for key in keys),
            "config.second_profile": len(profiles) >= 2,
            "config.page_navigation": total_pages >= 2 and any(
                action.startswith("nav.page.") for action in actions
            ),
            "config.folder": any(key.kind == KIND_FOLDER for key in keys),
            "config.multi_three": any(
                key.kind == KIND_MULTI and len(key.steps) >= 3 for key in keys
            ),
            "config.toggle": any(key.kind == KIND_TOGGLE for key in keys),
            "config.press_gesture": any(
                key.kind == KIND_PRESS and (key.steps_double or key.steps_long)
                for key in keys
            ),
            "config.steam_key": any(
                action in {"steam.game.launch", "steam.game.recent"}
                for action in actions
            ),
            "config.five_categories": len(categories) >= 5,
            "config.screensaver": (
                any(workspace.screensaver.enabled for workspace in workspaces)
                if workspaces
                else bool(self.config.screensaver.enabled)
            ),
            "config.exit_display": (
                any(
                    workspace.exit_display.mode != EXIT_DISPLAY_DEFAULT
                    for workspace in workspaces
                )
                if workspaces
                else self.config.exit_display.mode != EXIT_DISPLAY_DEFAULT
            ),
        }
        awarded = self._award_many(
            challenge_id for challenge_id, met in observed.items() if met
        )
        if retroactive and awarded:
            total = sum(challenge.reward for challenge in awarded)
            self.bus.emit(
                "arcade.challenge_summary",
                count=len(awarded),
                reward=total,
                balance=self.economy.balance,
            )
        return awarded

    def _scan_event(self, _topic, _data) -> None:
        self.scan()

    def _exported(self, _topic, _data) -> None:
        self._award("config.export")

    def _obs_connected(self, _topic, _data) -> None:
        self._award("service.obs_connect")

    def _action_succeeded(self, _topic, data) -> None:
        action = str(data.get("action") or "")
        if action.startswith("obs."):
            self._award("action.obs")
        if action in {"steam.game.launch", "steam.game.resume", "steam.game.recent"}:
            self._award("action.steam_launch")

    def _game_completed(self, _topic, data) -> None:
        difficulty = str(data.get("difficulty") or "")
        if difficulty in {"easy", "normal", "hard"}:
            self._award(f"game.complete.{difficulty}")
        if data.get("won"):
            self._award("game.first_victory")
        if data.get("record"):
            self._award("game.first_record")

    def _award_many(self, challenge_ids) -> tuple[SparkChallenge, ...]:
        awarded = []
        for challenge_id in challenge_ids:
            challenge = CHALLENGE_BY_ID[challenge_id]
            if self.economy.award_challenge(
                challenge.id,
                challenge.reward,
                challenge.title,
                announce=False,
            ):
                awarded.append(challenge)
        return tuple(awarded)

    def _award(self, challenge_id: str) -> bool:
        challenge = CHALLENGE_BY_ID[challenge_id]
        return self.economy.award_challenge(
            challenge.id, challenge.reward, challenge.title
        )
