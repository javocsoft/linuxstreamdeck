"""Steam actions backed entirely by the user's local installation."""

from __future__ import annotations

from .core import steam
from .core.actions import Action, Param, register

CAT_STEAM = "Steam"

SHOW_NAME_YES = "yes"
SHOW_NAME_NO = "no"
SHOW_NAME_LABELS = {
    SHOW_NAME_YES: "Yes",
    SHOW_NAME_NO: "No",
}

SECTION_LABELS = {
    "main": "Steam home",
    "library": "Library",
    "store": "Store",
    "downloads": "Downloads",
    "friends": "Friends",
    "settings": "Settings",
    "big_picture": "Big Picture",
}
SECTION_ICONS = {
    "main": "mdi:steam",
    "library": "mdi:library-shelves",
    "store": "mdi:store",
    "downloads": "mdi:download",
    "friends": "mdi:account-group",
    "settings": "mdi:cog",
    "big_picture": "mdi:monitor-dashboard",
}


def _show_name_param() -> Param:
    return Param(
        "show_name",
        "Show game name on key",
        kind="choice",
        default=SHOW_NAME_YES,
        choices=list(SHOW_NAME_LABELS),
        choice_labels=dict(SHOW_NAME_LABELS),
    )


def _status(ctx, game: steam.SteamGame, sent: bool, destination: str) -> None:
    target = f" {destination}" if destination else ""
    text = (
        f"Opening {game.name}{target} in Steam"
        if sent
        else f"Steam already received the request for {game.name}"
    )
    ctx.bus.emit("status", text=text)


class _SelectedGameAction(Action):
    """Shared portable AppID, artwork, label and availability behaviour."""

    def _game(self, params: dict) -> steam.SteamGame | None:
        return steam.game(params.get("appid"))

    def icon_for(self, params: dict) -> str:
        path = steam.artwork_path(params.get("appid"))
        return path or self.default_icon

    def label_for(self, params: dict) -> str:
        if str(params.get("show_name") or SHOW_NAME_YES) == SHOW_NAME_NO:
            return ""
        found = self._game(params)
        return found.name if found is not None else ""

    def is_available(self, params: dict) -> bool:
        return self._game(params) is not None and steam.client_available()


@register
class LaunchSteamGame(_SelectedGameAction):
    id = "steam.game.launch"
    name = "Launch Steam game"
    category = CAT_STEAM
    description = (
        "Launch an installed Steam game. The key stores its portable AppID and "
        "uses artwork already present in Steam's local cache."
    )
    default_icon = "mdi:steam"
    params = [
        Param("appid", "Game", choices_source="steam_games"),
        _show_name_param(),
    ]

    def execute(self, ctx, params):
        found, sent = steam.launch_game(params.get("appid"))
        _status(ctx, found, sent, "")


@register
class ResumeLastSteamGame(Action):
    id = "steam.game.resume"
    name = "Resume last Steam game"
    category = CAT_STEAM
    description = (
        "Launch the installed game with the most recent Last Played time in "
        "Steam's local library."
    )
    default_icon = "mdi:history"
    params = [_show_name_param()]

    @staticmethod
    def _game() -> steam.SteamGame | None:
        return steam.last_played_game()

    def icon_for(self, params: dict) -> str:
        found = self._game()
        path = steam.artwork_path(found.appid) if found is not None else ""
        return path or self.default_icon

    def label_for(self, params: dict) -> str:
        if str(params.get("show_name") or SHOW_NAME_YES) == SHOW_NAME_NO:
            return ""
        found = self._game()
        return found.name if found is not None else ""

    def is_available(self, params: dict) -> bool:
        return self._game() is not None and steam.client_available()

    def execute(self, ctx, params):
        found = self._game()
        if found is None:
            raise steam.SteamError("No previously played Steam game is installed")
        launched, sent = steam.launch_game(found.appid)
        _status(ctx, launched, sent, "")


@register
class OpenSteamSection(Action):
    id = "steam.open"
    name = "Open Steam section"
    category = CAT_STEAM
    description = (
        "Open Steam home, Library, Store, Downloads, Friends, Settings or "
        "Big Picture."
    )
    default_icon = "mdi:steam"
    params = [
        Param(
            "section",
            "Section",
            kind="choice",
            default="library",
            choices=list(SECTION_LABELS),
            choice_labels=dict(SECTION_LABELS),
        )
    ]

    def is_available(self, params: dict) -> bool:
        return steam.client_available()

    def icon_for(self, params: dict) -> str:
        section = str(params.get("section") or "library")
        return SECTION_ICONS.get(section, self.default_icon)

    def label_for(self, params: dict) -> str:
        section = str(params.get("section") or "library")
        return SECTION_LABELS.get(section, "Steam")

    def execute(self, ctx, params):
        sent = steam.open_section(params.get("section") or "library")
        label = SECTION_LABELS.get(
            str(params.get("section") or "library"), "Steam"
        )
        ctx.bus.emit(
            "status",
            text=(
                f"Opening {label} in Steam"
                if sent
                else f"{label} is already opening"
            ),
        )


@register
class OpenSteamGameDetails(_SelectedGameAction):
    id = "steam.game.details"
    name = "Open Steam game details"
    category = CAT_STEAM
    description = "Open an installed game's details page in the Steam Library."
    default_icon = "mdi:information-outline"
    params = [
        Param("appid", "Game", choices_source="steam_games"),
        _show_name_param(),
    ]

    def feedback(self, ctx, params):
        # The same cover can be used by a launch key next to this one; a small
        # mark makes the details destination distinguishable at a glance.
        return {"badge": "INFO"}

    def execute(self, ctx, params):
        found, sent = steam.open_game_details(params.get("appid"))
        _status(ctx, found, sent, "details")


@register
class LaunchRecentSteamGame(_SelectedGameAction):
    id = "steam.game.recent"
    name = "Launch recent Steam game"
    category = CAT_STEAM
    description = (
        "Choose among installed games that Steam records as previously played, "
        "ordered with the most recent first."
    )
    default_icon = "mdi:history"
    params = [
        Param("appid", "Recent game", choices_source="steam_recent_games"),
        _show_name_param(),
    ]

    def execute(self, ctx, params):
        found, sent = steam.launch_game(params.get("appid"))
        _status(ctx, found, sent, "")
