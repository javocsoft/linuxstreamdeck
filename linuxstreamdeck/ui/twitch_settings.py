"""Twitch account dialog: link an account with a device code, or disconnect it.

The whole flow happens off the GTK thread. Requesting a code is one network
round trip and polling for the answer takes as long as the user takes to type
it into a browser, so doing either inline would freeze the window for minutes.
Every result comes back through `GLib.idle_add`.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from ..core import steam  # noqa: E402
from ..twitch import auth  # noqa: E402
from ..twitch.auto_category import STATE_TOPIC  # noqa: E402
from ..twitch.constants import (  # noqa: E402
    CONNECTIONS_URL,
    DEFAULT_CLIENT_ID,
    SCOPES,
)
from ..twitch.http import TwitchError  # noqa: E402
from .steps import _CompletionPopup  # noqa: E402

log = logging.getLogger(__name__)


class TwitchSettingsDialog(Adw.Window):
    def __init__(self, parent, app) -> None:
        super().__init__(
            transient_for=parent,
            modal=True,
            title="Twitch account",
            default_width=520,
            default_height=700,
        )
        self.app = app
        self._flow: threading.Thread | None = None
        self._cancel = threading.Event()
        self._updating_automatic = False

        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()

        self.account_group = Adw.PreferencesGroup(title="Account")
        self.account_row = Adw.ActionRow(title="Not connected")
        self.account_group.add(self.account_row)
        page.add(self.account_group)

        # The code the user has to type, hidden until there is one. It is
        # selectable because reading six characters off a screen and typing
        # them into a phone is exactly where people make mistakes.
        self.code_group = Adw.PreferencesGroup(
            title="Authorize this application",
            description=(
                "Open the address below and enter this code. Nothing is sent "
                "anywhere else, and you can revoke it at any time from your "
                "Twitch settings."
            ),
        )
        self.code_label = Gtk.Label(selectable=True, margin_top=6)
        self.code_label.add_css_class("title-1")
        self.code_group.add(self.code_label)
        self.open_button = Gtk.Button(label="Open Twitch", margin_top=6)
        self.open_button.add_css_class("suggested-action")
        self.open_button.connect("clicked", self._open_verification)
        self.code_group.add(self.open_button)
        self.code_group.set_visible(False)
        page.add(self.code_group)

        self.settings_group = Adw.PreferencesGroup(
            title="Application",
            description=self._client_id_help(),
        )
        self.client_id = Adw.EntryRow(
            title="Client ID", text=app.config.twitch.client_id
        )
        self.settings_group.add(self.client_id)
        page.add(self.settings_group)

        self.automatic_group = Adw.PreferencesGroup(
            title="Automatic category",
            description=(
                "Keep the Twitch category aligned with the Steam game that "
                "is running while OBS is streaming. Ambiguous games are never "
                "guessed."
            ),
        )
        self.automatic_switch = Adw.SwitchRow(
            title="Automatically update Twitch category",
            subtitle="Exact matches are remembered; uncertain ones wait for you",
        )
        self.automatic_switch.connect(
            "notify::active", self._on_automatic_changed
        )
        self.automatic_group.add(self.automatic_switch)
        self.automatic_status = Adw.ActionRow(title="Status")
        self.automatic_group.add(self.automatic_status)
        self.mapping_row = Adw.ActionRow(title="Game mappings")
        self.mapping_button = Gtk.Button(
            label="Manage…", valign=Gtk.Align.CENTER
        )
        self.mapping_button.connect("clicked", self._open_mappings)
        self.mapping_row.add_suffix(self.mapping_button)
        self.mapping_row.set_activatable_widget(self.mapping_button)
        self.automatic_group.add(self.mapping_row)
        page.add(self.automatic_group)

        actions = Adw.PreferencesGroup()
        self.link_button = Gtk.Button(label="Connect a Twitch account", margin_top=6)
        self.link_button.add_css_class("suggested-action")
        self.link_button.connect("clicked", self._start_link)
        actions.add(self.link_button)
        self.unlink_button = Gtk.Button(label="Disconnect", margin_top=6)
        self.unlink_button.add_css_class("destructive-action")
        self.unlink_button.connect("clicked", self._unlink)
        actions.add(self.unlink_button)
        # Shown only after disconnecting. Twitch keeps the authorization in its
        # own list whatever this application does with the token, and there is
        # no API to remove it, so the honest end of the flow is to hand the
        # user the page where they can.
        self.connections_button = Gtk.Button(
            label="Remove it on Twitch too", margin_top=6, visible=False
        )
        self.connections_button.connect("clicked", self._open_connections)
        actions.add(self.connections_button)
        self.status = Gtk.Label(margin_top=10, wrap=True, justify=Gtk.Justification.CENTER)
        self.status.add_css_class("dim-label")
        actions.add(self.status)
        page.add(actions)

        view.set_content(page)
        self.set_content(view)

        # Kept as a bound method rather than a lambda: `unsubscribe` matches on
        # the callback itself, so a fresh lambda could never be removed.
        app.bus.subscribe("twitch.state", self._on_twitch_state)
        app.bus.subscribe(STATE_TOPIC, self._on_automatic_state)
        self.connect("close-request", self._on_close)
        self._refresh()

    def _on_twitch_state(self, _topic, _data) -> None:
        GLib.idle_add(self._refresh)

    def _on_automatic_state(self, _topic, _data) -> None:
        GLib.idle_add(self._refresh_automatic)

    # ---------- presentation ----------

    @staticmethod
    def _client_id_help() -> str:
        if DEFAULT_CLIENT_ID:
            return (
                "This application has its own Twitch Client ID, so you do not "
                "need one. Fill this in only if you want to use your own "
                "registered application."
            )
        return (
            "This build has no Client ID of its own, so you need to supply "
            "one. Create an application at dev.twitch.tv/console/apps with "
            "the OAuth Redirect URL http://localhost and the client type "
            "Public, then paste its Client ID here. It is a public "
            "identifier, not a secret."
        )

    def _capability_note(self) -> str:
        """What this account can and cannot do, in one line.

        Only ad breaks depend on it. Reading the type may need a request, so it
        is asked for here — a dialog can wait — and never from the key grid.
        """
        try:
            kind = self.app.twitch.broadcaster_type()
        except Exception:
            log.debug("Could not read the Twitch account type", exc_info=True)
            kind = None
        if kind is None:
            return "Every Twitch key can use this account."
        if kind in ("affiliate", "partner"):
            return f"Twitch {kind.capitalize()}, so ad breaks work too."
        return (
            "Every Twitch key can use this account except ad breaks, which "
            "Twitch allows only for Affiliates and Partners."
        )

    def _refresh(self) -> bool:
        twitch = self.app.twitch
        linked = twitch.linked
        login = twitch.account
        self.account_row.set_title(
            f"Connected as {login}" if login else
            "Connected" if linked else "Not connected"
        )
        missing = twitch.missing_scopes() if linked else ()
        if missing:
            # An account linked before an action existed holds a token that
            # cannot perform it, and Twitch reports that as a 401 that reads
            # exactly like an expired token. Saying so here is the difference
            # between a fixable problem and an error nobody can act on.
            self.account_row.set_subtitle(
                "Connect again to allow: " + ", ".join(missing)
            )
        elif linked:
            # The account type is worth stating here rather than leaving it to
            # be discovered from a faded key: it is not something wrong with
            # the setup, and there is nothing to fix.
            self.account_row.set_subtitle(self._capability_note())
        else:
            self.account_row.set_subtitle(
                "No Twitch key can do anything until an account is connected."
            )
        self.unlink_button.set_visible(linked)
        self.link_button.set_label(
            "Connect a different account" if linked else "Connect a Twitch account"
        )
        self._refresh_automatic()
        return False

    def _refresh_automatic(self) -> bool:
        manager = self.app.twitch_categories
        state = manager.snapshot()
        self._updating_automatic = True
        self.automatic_switch.set_active(state.enabled)
        self._updating_automatic = False
        self.automatic_status.set_subtitle(state.status)
        mappings = self.app.config.twitch.category_mappings
        subtitle = (
            f"{len(mappings)} saved mapping"
            f"{'s' if len(mappings) != 1 else ''}"
        )
        if state.pending_name:
            subtitle += f" · {state.pending_name} needs a category"
        self.mapping_row.set_subtitle(subtitle)
        return False

    def _on_automatic_changed(self, row, _param) -> None:
        if self._updating_automatic:
            return
        self.app.twitch_categories.set_enabled(row.get_active())

    def _open_mappings(self, _button) -> None:
        TwitchCategoryMappingsDialog(self, self.app).present()

    # ---------- linking ----------

    def _start_link(self, _btn) -> None:
        client_id = self.client_id.get_text().strip() or DEFAULT_CLIENT_ID
        if not client_id:
            self.status.set_label(
                "Enter a Twitch application Client ID first."
            )
            return
        self._persist_client_id()
        self._cancel.clear()
        self.link_button.set_sensitive(False)
        self.status.set_label("Asking Twitch for a code…")
        self._flow = threading.Thread(
            target=self._run_flow,
            args=(client_id,),
            daemon=True,
            name="twitch-link",
        )
        self._flow.start()

    def _persist_client_id(self) -> None:
        """Save the Client ID, and tell the live client about it.

        Saved before the flow rather than after it succeeds: a code that is
        never completed still leaves the value the user typed in place, so a
        second attempt does not start by asking for it again.
        """
        value = self.client_id.get_text().strip()
        if value == self.app.config.twitch.client_id:
            self.app.twitch.set_client_id(value)
            return
        self.app.config.twitch.client_id = value
        self.app.config.save()
        self.app.twitch.set_client_id(value)

    def _run_flow(self, client_id: str) -> None:
        """The whole device flow, on its own thread."""
        try:
            code = auth.request_device_code(client_id, SCOPES)
        except TwitchError as error:
            GLib.idle_add(self._flow_failed, str(error))
            return
        GLib.idle_add(self._show_code, code)
        try:
            tokens = auth.poll_for_tokens(
                client_id, code, should_stop=self._cancel.is_set
            )
        except TwitchError as error:
            GLib.idle_add(self._flow_failed, str(error))
            return
        if tokens is None:
            GLib.idle_add(
                self._flow_failed,
                "The code expired before it was entered. Try again."
                if not self._cancel.is_set()
                else "",
            )
            return
        GLib.idle_add(self._flow_succeeded, tokens)

    def _show_code(self, code: auth.DeviceCode) -> bool:
        self._verification_uri = code.open_uri
        self.code_label.set_label(code.user_code)
        self.code_group.set_visible(True)
        self.status.set_label("Waiting for you to authorize it on Twitch…")
        return False

    def _flow_succeeded(self, tokens: auth.Tokens) -> bool:
        self.code_group.set_visible(False)
        self.connections_button.set_visible(False)
        self.link_button.set_sensitive(True)
        self.app.twitch.link(tokens)
        self.status.set_label("Twitch account connected.")
        self._refresh()
        return False

    def _flow_failed(self, message: str) -> bool:
        self.code_group.set_visible(False)
        self.link_button.set_sensitive(True)
        self.status.set_label(message)
        return False

    def _open_verification(self, _btn) -> None:
        uri = getattr(self, "_verification_uri", "")
        if not uri:
            return
        Gtk.UriLauncher(uri=uri).launch(self, None, None)

    def _unlink(self, _btn) -> None:
        self._cancel.set()
        self.code_group.set_visible(False)
        self.app.twitch.unlink()
        # Deliberately not "disconnected", full stop. The tokens are gone from
        # this computer and have been revoked, but Twitch has no API to undo
        # the authorization itself, so it stays listed under Connections until
        # the user removes it there. Claiming otherwise would be the kind of
        # unearned reassurance the pre-flight board exists to avoid.
        self.status.set_label(
            "Disconnected here, and the tokens have been revoked. Twitch still "
            "lists the application under Connections until you remove it there."
        )
        self.connections_button.set_visible(True)

    def _open_connections(self, _btn) -> None:
        Gtk.UriLauncher(uri=CONNECTIONS_URL).launch(self, None, None)

    # ---------- lifetime ----------

    def _on_close(self, *_a) -> bool:
        """Stop the poll loop and drop the bus subscription.

        A dialog that closed while polling would keep a thread asking Twitch
        for an authorization nobody is going to give, and a subscriber left on
        the bus would touch widgets that no longer exist.
        """
        self._cancel.set()
        self.app.bus.unsubscribe("twitch.state", self._on_twitch_state)
        self.app.bus.unsubscribe(STATE_TOPIC, self._on_automatic_state)
        return False


class TwitchCategoryMappingsDialog(Adw.Window):
    """Saved Steam AppID → Twitch category choices, plus the pending game."""

    def __init__(self, parent, app) -> None:
        super().__init__(
            transient_for=parent,
            modal=True,
            title="Twitch game mappings",
            default_width=620,
            default_height=540,
        )
        self.app = app
        self._rows: list[Gtk.Widget] = []
        self._closed = False

        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.add_button = Gtk.Button(
            icon_name="list-add-symbolic",
            tooltip_text="Add game mapping",
        )
        self.add_button.connect("clicked", self._add)
        header.pack_end(self.add_button)
        view.add_top_bar(header)

        page = Adw.PreferencesPage()
        self.group = Adw.PreferencesGroup(
            title="Steam games",
            description=(
                "Each choice is stored by Steam AppID and Twitch category ID, "
                "so it stays exact and can travel in an exported configuration."
            ),
        )
        page.add(self.group)
        view.set_content(page)
        self.set_content(view)
        app.bus.subscribe(STATE_TOPIC, self._on_state)
        self.connect("close-request", self._on_close)
        self._refresh()

    def _on_state(self, _topic, _data) -> None:
        GLib.idle_add(self._refresh)

    def _refresh(self) -> bool:
        if self._closed:
            return False
        for row in self._rows:
            self.group.remove(row)
        self._rows.clear()

        mappings = self.app.config.twitch.category_mappings
        state = self.app.twitch_categories.snapshot()
        if state.pending_appid and state.pending_appid not in mappings:
            row = Adw.ActionRow(
                title=state.pending_name,
                subtitle="Detected now · choose its Twitch category",
            )
            choose = Gtk.Button(label="Choose…", valign=Gtk.Align.CENTER)
            choose.add_css_class("suggested-action")
            choose.connect("clicked", self._edit, state.pending_appid)
            row.add_suffix(choose)
            row.set_activatable_widget(choose)
            self._append(row)

        def game_name(appid: str) -> str:
            found = steam.game(appid)
            return found.name if found is not None else f"Steam AppID {appid}"

        for appid, mapping in sorted(
            mappings.items(), key=lambda item: game_name(item[0]).casefold()
        ):
            row = Adw.ActionRow(
                title=game_name(appid),
                subtitle=mapping.category_name,
            )
            edit = Gtk.Button(
                icon_name="document-edit-symbolic",
                tooltip_text="Edit mapping",
                valign=Gtk.Align.CENTER,
            )
            edit.connect("clicked", self._edit, appid)
            remove = Gtk.Button(
                icon_name="user-trash-symbolic",
                tooltip_text="Remove mapping",
                valign=Gtk.Align.CENTER,
            )
            remove.add_css_class("destructive-action")
            remove.connect("clicked", self._confirm_remove, appid, game_name(appid))
            row.add_suffix(edit)
            row.add_suffix(remove)
            row.set_activatable_widget(edit)
            self._append(row)

        if not self._rows:
            self._append(Adw.ActionRow(
                title="No game mappings yet",
                subtitle=(
                    "Exact Steam and Twitch names are remembered automatically."
                ),
            ))
        games = steam.installed_games()
        self.add_button.set_sensitive(bool(games) and self.app.twitch.linked)
        return False

    def _append(self, row: Gtk.Widget) -> None:
        self._rows.append(row)
        self.group.add(row)

    def _add(self, _button) -> None:
        state = self.app.twitch_categories.snapshot()
        self._open_editor(state.pending_appid)

    def _edit(self, _button, appid: str) -> None:
        self._open_editor(appid)

    def _open_editor(self, appid: str = "") -> None:
        TwitchCategoryMappingDialog(
            self,
            self.app,
            appid=appid,
            on_saved=self._refresh,
        ).present()

    def _confirm_remove(self, _button, appid: str, name: str) -> None:
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading="Remove this mapping?",
            body=(
                f"{name} will wait for a new Twitch category choice the next "
                "time it is detected."
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Remove")
        dialog.set_response_appearance(
            "remove", Adw.ResponseAppearance.DESTRUCTIVE
        )
        dialog.connect("response", self._remove_response, appid)
        dialog.present()

    def _remove_response(self, _dialog, response: str, appid: str) -> None:
        if response != "remove":
            return
        self.app.twitch_categories.remove_mapping(appid)
        self._refresh()

    def _on_close(self, *_args) -> bool:
        self._closed = True
        self.app.bus.unsubscribe(STATE_TOPIC, self._on_state)
        return False


class TwitchCategoryMappingDialog(Adw.Window):
    """Pick one installed Steam game and one confirmed Twitch category."""

    def __init__(self, parent, app, *, appid: str = "", on_saved=None) -> None:
        super().__init__(
            transient_for=parent,
            modal=True,
            title="Game category mapping",
            default_width=520,
            default_height=360,
        )
        self.app = app
        self._on_saved = on_saved
        self._closed = False
        self._games = list(steam.installed_games())
        mapping = app.config.twitch.category_mappings.get(appid)
        if appid and all(game.appid != appid for game in self._games):
            self._games.insert(
                0,
                steam.SteamGame(
                    appid=appid,
                    name=f"Steam AppID {appid}",
                    last_played=0,
                    library=Path(),
                ),
            )

        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title="Association",
            description=(
                "The Twitch value must be chosen from its suggestions. This "
                "prevents a similarly named game from being selected on air."
            ),
        )
        self.game = Adw.ComboRow(title="Steam game")
        self.game.set_model(Gtk.StringList.new([item.name for item in self._games]))
        selected = next(
            (index for index, item in enumerate(self._games) if item.appid == appid),
            0,
        )
        self.game.set_selected(selected)
        group.add(self.game)

        category_row = Adw.ActionRow(title="Twitch category")
        self.category = Gtk.Entry(
            text=mapping.category_name if mapping is not None else "",
            width_chars=28,
            hexpand=True,
            valign=Gtk.Align.CENTER,
            placeholder_text="Start typing a game category",
        )
        category_row.add_suffix(self.category)
        group.add(category_row)
        if app.twitch.linked:
            self.category._completion = _CompletionPopup(
                self.category,
                lambda text: app.twitch.search_categories(text, 8),
                app.twitch.box_art,
            )
        page.add(group)

        actions = Adw.PreferencesGroup()
        self.save_button = Gtk.Button(label="Save mapping", margin_top=6)
        self.save_button.add_css_class("suggested-action")
        self.save_button.connect("clicked", self._save)
        actions.add(self.save_button)
        self.status = Gtk.Label(
            margin_top=8,
            wrap=True,
            justify=Gtk.Justification.CENTER,
        )
        self.status.add_css_class("dim-label")
        actions.add(self.status)
        page.add(actions)
        view.set_content(page)
        self.set_content(view)

        self.save_button.set_sensitive(bool(self._games) and app.twitch.linked)
        self.connect("close-request", self._on_close)
        if not app.twitch.linked:
            self.status.set_label("Connect a Twitch account before choosing a category.")
        elif not self._games:
            self.status.set_label("No installed Steam games were found.")

    def _save(self, _button) -> None:
        selected = self.game.get_selected()
        if not 0 <= selected < len(self._games):
            self.status.set_label("Choose an installed Steam game.")
            return
        wanted = self.category.get_text().strip()
        if not wanted:
            self.status.set_label("Choose a category offered by Twitch.")
            return
        appid = self._games[selected].appid
        self.save_button.set_sensitive(False)
        self.game.set_sensitive(False)
        self.category.set_sensitive(False)
        self.status.set_label("Checking the category with Twitch…")
        threading.Thread(
            target=self._resolve,
            args=(appid, wanted),
            daemon=True,
            name="twitch-category-mapping",
        ).start()

    def _resolve(self, appid: str, wanted: str) -> None:
        try:
            category = self.app.twitch.exact_category(wanted)
            if category is None:
                raise ValueError(
                    "Pick an exact category from the Twitch suggestions."
                )
        except (TwitchError, ValueError) as error:
            GLib.idle_add(self._failed, str(error))
            return
        GLib.idle_add(self._resolved, appid, category.id, category.name)

    def _failed(self, message: str) -> bool:
        if self._closed:
            return False
        self.save_button.set_sensitive(True)
        self.game.set_sensitive(True)
        self.category.set_sensitive(True)
        self.status.set_label(message or "Twitch could not check that category.")
        return False

    def _resolved(self, appid: str, category_id: str, name: str) -> bool:
        if self._closed:
            return False
        try:
            self.app.twitch_categories.set_mapping(appid, category_id, name)
        except ValueError as error:
            return self._failed(str(error))
        if self._on_saved is not None:
            self._on_saved()
        self.close()
        return False

    def _on_close(self, *_args) -> bool:
        self._closed = True
        return False
