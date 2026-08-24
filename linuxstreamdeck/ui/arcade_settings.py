"""Arcade wallet, game access and Spark Challenge progress."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from ..games.catalog import GAMES
from ..games.challenges import CHALLENGES


def _duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes = remainder // 60
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


def _set_challenge_state(row, icon, reward, description: str, done: bool) -> None:
    """Make completion visible without relying on one subtitle word."""
    icon.set_visible(bool(done))
    if done:
        row.add_css_class("arcade-challenge-complete")
        reward.remove_css_class("dim-label")
        reward.add_css_class("success")
        row.set_subtitle(f"Completed — {description}")
    else:
        row.remove_css_class("arcade-challenge-complete")
        reward.remove_css_class("success")
        reward.add_css_class("dim-label")
        row.set_subtitle(f"Available — {description}")


class ArcadeSettingsDialog(Adw.Window):
    def __init__(self, parent, app, on_close=None) -> None:
        super().__init__(
            transient_for=parent,
            modal=True,
            title="Arcade",
            default_width=620,
            default_height=720,
        )
        self.app = app
        self._on_close = on_close
        self._game_rows = {}
        self._challenge_rows = {}
        self._challenge_icons = {}
        self._challenge_rewards = {}

        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()

        wallet = Adw.PreferencesGroup(
            title="Deck Sparks",
            description=(
                "A fictional, local Arcade currency with no monetary value, "
                "purchases or cash-out. Progress travels with configuration "
                "exports and backups."
            ),
        )
        self.balance = Adw.ActionRow(title="Balance")
        wallet.add(self.balance)
        self.refill = Adw.ActionRow(title="Daily rescue")
        wallet.add(self.refill)
        self.refill_sound = Adw.SwitchRow(
            title="Refill sound",
            subtitle="Play the special sound when 100 rescue Sparks arrive",
        )
        wallet.add(self.refill_sound)
        self.refill_visual = Adw.SwitchRow(
            title="Refill deck flash",
            subtitle="Show a restrained gold pulse across the Stream Deck",
        )
        wallet.add(self.refill_visual)

        jackpot = Adw.ActionRow(
            title="Earn Sparks in Neon Jackpot",
            subtitle="Entry is free; each reel spin uses the wager shown on the deck",
        )
        play = Gtk.Button(label="Play", valign=Gtk.Align.CENTER)
        play.add_css_class("suggested-action")
        play.connect("clicked", self._play_jackpot)
        jackpot.add_suffix(play)
        wallet.add(jackpot)
        page.add(wallet)

        games = Adw.PreferencesGroup(
            title="Games",
            description=(
                "Unlocks are permanent. Every new run still costs Sparks; "
                "unlocking a game never turns it into free play."
            ),
        )
        for game in sorted(GAMES, key=lambda item: item.name.casefold()):
            row = Adw.ActionRow(title=game.name)
            row.set_activatable(True)
            row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
            row.connect(
                "activated",
                lambda activated, game_id=game.id: self._launch_game(
                    activated, game_id
                ),
            )
            self._game_rows[game.id] = row
            games.add(row)
        page.add(games)

        challenges = Adw.PreferencesGroup(
            title="Spark Challenges",
            description=(
                "One-time rewards for exploring useful features. Repeating an "
                "action never farms Sparks, and risky actions are not rewarded."
            ),
        )
        for challenge in CHALLENGES:
            row = Adw.ActionRow(title=challenge.title)
            icon = Gtk.Image.new_from_icon_name("emblem-ok-symbolic")
            icon.add_css_class("success")
            row.add_prefix(icon)
            reward = Gtk.Label(label=f"+{challenge.reward} Sparks")
            reward.add_css_class("caption")
            row.add_suffix(reward)
            self._challenge_rows[challenge.id] = row
            self._challenge_icons[challenge.id] = icon
            self._challenge_rewards[challenge.id] = reward
            challenges.add(row)
        page.add(challenges)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(page)
        view.set_content(scroller)
        self.set_content(view)

        self.refill_sound.connect("notify::active", self._options_changed)
        self.refill_visual.connect("notify::active", self._options_changed)
        self.connect("close-request", self._on_close_request)
        self.app.bus.subscribe("arcade.state", self._on_state)
        self._refresh(self.app.arcade.state())

    def _refresh(self, state: dict) -> None:
        balance = int(state.get("balance") or 0)
        self.balance.set_subtitle(f"{balance} Sparks")
        seconds = int(state.get("seconds_until_refill") or 0)
        if seconds:
            self.refill.set_subtitle(
                f"100 Sparks in {_duration(seconds)} if the balance reaches zero"
            )
        elif balance:
            self.refill.set_subtitle("Ready immediately if the balance reaches zero")
        else:
            self.refill.set_subtitle("The rescue is being applied")

        self.refill_sound.handler_block_by_func(self._options_changed)
        self.refill_visual.handler_block_by_func(self._options_changed)
        self.refill_sound.set_active(bool(state.get("refill_sound_enabled")))
        self.refill_visual.set_active(bool(state.get("refill_visual_enabled")))
        self.refill_sound.handler_unblock_by_func(self._options_changed)
        self.refill_visual.handler_unblock_by_func(self._options_changed)

        unlocked = set(state.get("unlocked") or ())
        for game in GAMES:
            row = self._game_rows[game.id]
            if game.starter_unlocked or game.id in unlocked:
                row.set_subtitle(
                    "Free entry · wager per spin"
                    if not game.play_cost
                    else f"Unlocked · {game.play_cost} Sparks per run"
                )
            else:
                row.set_subtitle(
                    f"Locked · {game.unlock_cost} Sparks to unlock · "
                    f"{game.play_cost} per run"
                )

        completed = set(state.get("completed") or ())
        for challenge in CHALLENGES:
            done = challenge.id in completed
            row = self._challenge_rows[challenge.id]
            icon = self._challenge_icons[challenge.id]
            reward = self._challenge_rewards[challenge.id]
            _set_challenge_state(
                row,
                icon,
                reward,
                challenge.description,
                done,
            )

    def _on_state(self, _topic, state: dict) -> None:
        if self.get_visible():
            self._refresh(state)

    def _options_changed(self, *_args) -> None:
        self.app.arcade.set_refill_options(
            self.refill_sound.get_active(),
            self.refill_visual.get_active(),
        )

    def _play_jackpot(self, _button) -> None:
        self.close()
        self.app.request_game("neon_jackpot")

    def _launch_game(self, _row, game_id: str) -> None:
        self.close()
        self.app.request_game(str(game_id))

    def _on_close_request(self, *_args) -> bool:
        self.app.bus.unsubscribe("arcade.state", self._on_state)
        if self._on_close is not None:
            self._on_close(self)
        return False
