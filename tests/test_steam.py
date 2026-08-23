"""Local Steam discovery and the five user-facing Steam actions."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from linuxstreamdeck import steam_actions as _steam_actions  # noqa: F401
from linuxstreamdeck.core import actions as registry
from linuxstreamdeck.core import steam
from linuxstreamdeck.core.actions import Action
from linuxstreamdeck.core.config import KIND_DIAL, ActionStep, KeyConfig
from linuxstreamdeck.core.controller import DeckController


def _manifest(
    appid: str,
    name: str,
    *,
    last_played: int = 0,
    flags: int = 4,
    size: int = 1000,
) -> str:
    return f'''"AppState"
{{
    "appid" "{appid}"
    "name" "{name}"
    "StateFlags" "{flags}"
    "installdir" "{name}"
    "LastPlayed" "{last_played}"
    "SizeOnDisk" "{size}"
}}
'''


def _write_manifest(
    root: Path,
    appid: str,
    name: str,
    *,
    last_played: int = 0,
    flags: int = 4,
    size: int = 1000,
) -> None:
    steamapps = root / "steamapps"
    steamapps.mkdir(parents=True, exist_ok=True)
    (steamapps / f"appmanifest_{appid}.acf").write_text(
        _manifest(
            appid,
            name,
            last_played=last_played,
            flags=flags,
            size=size,
        ),
        encoding="utf-8",
    )


class VdfTests(unittest.TestCase):
    def test_nested_values_comments_and_escapes_are_parsed(self) -> None:
        parsed = steam.parse_vdf(
            r'''
            // "this is not a key"
            "libraryfolders"
            {
                "1" { "path" "/mnt/My\\ Library" }
                "label" "A \"quoted\" name"
            }
            '''
        )

        table = parsed["libraryfolders"]
        self.assertEqual(table["1"]["path"], r"/mnt/My\ Library")
        self.assertEqual(table["label"], 'A "quoted" name')

    def test_malformed_objects_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            steam.parse_vdf('"AppState" { "appid" "123"')

    def test_only_numeric_nonzero_appids_are_accepted(self) -> None:
        self.assertEqual(steam.valid_appid(" 12345 "), "12345")
        for value in ("", "0", "-1", "12 3", "game", "1" * 11):
            with self.subTest(value=value):
                self.assertEqual(steam.valid_appid(value), "")


class DiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.native = self.base / "native"
        self.extra = self.base / "extra library"
        self.flatpak = self.base / "flatpak"
        steam.forget()
        self.addCleanup(steam.forget)

    def _installations(self):
        return (
            steam._Installation(self.native, steam.CLIENT_NATIVE),
            steam._Installation(self.flatpak, steam.CLIENT_FLATPAK),
        )

    def _scan(self):
        with (
            patch.object(steam, "_candidate_installations", self._installations),
            patch.object(steam.host, "in_flatpak", return_value=False),
        ):
            return steam.installed_games(refresh=True)

    def test_registered_libraries_clients_filtering_and_order(self) -> None:
        (self.native / "steamapps").mkdir(parents=True)
        (self.native / "steamapps/libraryfolders.vdf").write_text(
            f'''"libraryfolders"
{{
    "0" {{ "path" "{self.native}" }}
    "1" {{ "path" "{self.extra}" }}
}}
''',
            encoding="utf-8",
        )
        _write_manifest(self.native, "100", "Zulu Game", last_played=10)
        _write_manifest(self.native, "228980", "Steamworks Common Redistributables")
        _write_manifest(self.native, "1070560", "Proton Experimental")
        _write_manifest(self.native, "150", "Incomplete", flags=2, size=0)
        _write_manifest(self.extra, "200", "Alpha Game", last_played=30)
        # A pending update still has a complete installation and should launch
        # through Steam, which can finish the update itself.
        _write_manifest(self.extra, "250", "Update Needed", flags=2, size=500)
        _write_manifest(self.flatpak, "300", "Flatpak Game", last_played=20)

        games = self._scan()

        self.assertEqual(
            [(game.appid, game.name) for game in games],
            [
                ("200", "Alpha Game"),
                ("300", "Flatpak Game"),
                ("250", "Update Needed"),
                ("100", "Zulu Game"),
            ],
        )
        self.assertEqual(steam.game("300").client, steam.CLIENT_FLATPAK)
        self.assertEqual(steam.game("200").library, self.extra)

    def test_duplicate_appid_prefers_the_native_installation(self) -> None:
        _write_manifest(self.native, "100", "Native Copy", last_played=1)
        _write_manifest(self.flatpak, "100", "Flatpak Copy", last_played=999)

        games = self._scan()

        self.assertEqual(len(games), 1)
        self.assertEqual(games[0].name, "Native Copy")
        self.assertEqual(games[0].client, steam.CLIENT_NATIVE)

    def test_recent_games_are_newest_first_and_unplayed_are_absent(self) -> None:
        _write_manifest(self.native, "100", "Older", last_played=10)
        _write_manifest(self.native, "200", "Never", last_played=0)
        _write_manifest(self.native, "300", "Newest", last_played=30)

        self._scan()

        self.assertEqual(
            [game.appid for game in steam.recent_games()], ["300", "100"]
        )
        self.assertEqual(steam.last_played_game().appid, "300")

    def test_flatpak_can_read_host_only_metadata(self) -> None:
        completed = SimpleNamespace(returncode=0, stdout=b'"answer" "yes"')
        missing = self.base / "not-visible.vdf"
        with (
            patch.object(steam.host, "in_flatpak", return_value=True),
            patch.object(steam.host, "which", return_value="/usr/bin/cat"),
            patch.object(steam.host, "argv", side_effect=lambda command: command),
            patch.object(steam.subprocess, "run", return_value=completed) as run,
        ):
            payload = steam._read(missing, 100)

        self.assertEqual(payload, completed.stdout)
        self.assertIn(str(missing), run.call_args.args[0])


class RunningGameTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.proc = Path(self.temporary.name)
        self.games = (
            steam.SteamGame("100", "Portal 2", 0, Path("/games")),
            steam.SteamGame("200", "Doom", 0, Path("/games")),
        )

    def _process(self, pid: str, *values: bytes) -> None:
        folder = self.proc / pid
        folder.mkdir()
        (folder / "environ").write_bytes(b"\0".join(values) + b"\0")

    def test_native_and_proton_environment_ids_find_installed_games(self) -> None:
        self._process("10", b"PATH=/usr/bin", b"SteamAppId=100")
        self._process("20", b"STEAM_COMPAT_APP_ID=200", b"WINEPREFIX=/tmp/p")

        found = steam.running_games(proc_root=self.proc, games=self.games)

        self.assertEqual([game.appid for game in found], ["200", "100"])

    def test_unknown_invalid_and_duplicate_processes_are_ignored(self) -> None:
        self._process("10", b"SteamAppId=100")
        self._process("11", b"SteamGameId=100")
        self._process("12", b"SteamAppId=999")
        self._process("13", b"SteamAppId=not-a-game")
        self._process("14", b"PATH=/usr/bin")

        found = steam.running_games(proc_root=self.proc, games=self.games)

        self.assertEqual([game.appid for game in found], ["100"])


class ArtworkTests(unittest.TestCase):
    def test_local_portrait_art_becomes_a_square_cached_key_image(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            root = base / "steam"
            cache = base / "isolated-config"
            _write_manifest(root, "100", "Cover Game", last_played=10)
            source = root / "appcache/librarycache/100/library_600x900.jpg"
            source.parent.mkdir(parents=True)
            Image.new("RGB", (300, 450), "#d42a42").save(source)

            with (
                patch.dict(os.environ, {"LSD_CONFIG_DIR": str(cache)}),
                patch.object(
                    steam,
                    "_candidate_installations",
                    return_value=(
                        steam._Installation(root, steam.CLIENT_NATIVE),
                    ),
                ),
                patch.object(steam.host, "in_flatpak", return_value=False),
            ):
                steam.forget()
                path = Path(steam.artwork_path("100"))
                source.unlink()
                cached = steam.artwork_path("100")

            self.assertTrue(path.is_file())
            self.assertEqual(cached, str(path))
            with Image.open(path) as rendered:
                self.assertEqual(rendered.size, (steam.ART_SIZE, steam.ART_SIZE))
                self.assertEqual(rendered.mode, "RGB")
            steam.forget()

    def test_missing_art_uses_the_action_icon(self) -> None:
        action = registry.get("steam.game.launch")
        with (
            patch.object(steam, "artwork_path", return_value=""),
            patch.object(steam, "game", return_value=Mock(name="game")),
        ):
            self.assertEqual(action.icon_for({"appid": "100"}), "mdi:steam")


class LaunchTests(unittest.TestCase):
    def setUp(self) -> None:
        steam.forget()
        self.addCleanup(steam.forget)

    def test_native_game_uri_is_sent_once_on_a_double_press(self) -> None:
        popen = Mock()
        with (
            patch.object(
                steam, "_clients", return_value={steam.CLIENT_NATIVE: "/usr/bin/steam"}
            ),
            patch.object(steam.host, "argv", side_effect=lambda command: command),
            patch.object(steam.subprocess, "Popen", popen),
            patch.object(steam.time, "monotonic", side_effect=(10.0, 11.0)),
        ):
            first = steam.launch_uri("steam://run/100", steam.CLIENT_NATIVE)
            second = steam.launch_uri("steam://run/100", steam.CLIENT_NATIVE)

        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(popen.call_args.args[0], ["/usr/bin/steam", "steam://run/100"])
        self.assertNotIn("shell", popen.call_args.kwargs)

    def test_flatpak_game_uses_the_flatpak_application(self) -> None:
        popen = Mock()
        with (
            patch.object(
                steam, "_clients", return_value={steam.CLIENT_FLATPAK: "/usr/bin/flatpak"}
            ),
            patch.object(steam.host, "argv", side_effect=lambda command: command),
            patch.object(steam.subprocess, "Popen", popen),
        ):
            steam.launch_uri("steam://run/200", steam.CLIENT_FLATPAK)

        self.assertEqual(
            popen.call_args.args[0],
            [
                "/usr/bin/flatpak",
                "run",
                steam.FLATPAK_ID,
                "steam://run/200",
            ],
        )

    def test_external_or_malformed_destinations_are_refused(self) -> None:
        for uri in ("https://example.com", "steam://run/1 bad", ""):
            with self.subTest(uri=uri), self.assertRaises(steam.SteamError):
                steam.launch_uri(uri)

    def test_every_section_has_an_internal_steam_uri(self) -> None:
        self.assertEqual(
            set(steam.SECTION_URIS), set(_steam_actions.SECTION_LABELS)
        )
        self.assertEqual(
            set(steam.SECTION_URIS), set(_steam_actions.SECTION_ICONS)
        )
        self.assertTrue(
            all(uri.startswith("steam://") for uri in steam.SECTION_URIS.values())
        )


class SteamActionTests(unittest.TestCase):
    IDS = {
        "steam.game.launch",
        "steam.game.resume",
        "steam.open",
        "steam.game.details",
        "steam.game.recent",
    }

    def test_exactly_the_requested_catalogue_is_registered(self) -> None:
        steam_ids = {
            identifier for identifier in registry.REGISTRY if identifier.startswith("steam.")
        }
        self.assertEqual(steam_ids, self.IDS)
        self.assertTrue(
            all(registry.get(identifier).category == "Steam" for identifier in self.IDS)
        )

    def test_game_parameters_store_appids_from_the_right_local_lists(self) -> None:
        self.assertEqual(
            registry.get("steam.game.launch").params[0].choices_source,
            "steam_games",
        )
        self.assertEqual(
            registry.get("steam.game.details").params[0].choices_source,
            "steam_games",
        )
        self.assertEqual(
            registry.get("steam.game.recent").params[0].choices_source,
            "steam_recent_games",
        )

    def test_selected_game_inherits_local_art_and_name(self) -> None:
        found = steam.SteamGame("100", "Portable Name", 5, Path("/games"))
        action = registry.get("steam.game.launch")
        with (
            patch.object(steam, "game", return_value=found),
            patch.object(steam, "artwork_path", return_value="/cache/100.png"),
            patch.object(steam, "client_available", return_value=True),
        ):
            self.assertEqual(action.icon_for({"appid": "100"}), "/cache/100.png")
            self.assertEqual(action.label_for({"appid": "100"}), "Portable Name")
            self.assertEqual(
                action.label_for({"appid": "100", "show_name": "no"}), ""
            )
            self.assertTrue(action.is_available({"appid": "100"}))

    def test_launch_action_reports_what_it_opened(self) -> None:
        found = steam.SteamGame("100", "A Game", 5, Path("/games"))
        bus = Mock()
        with patch.object(steam, "launch_game", return_value=(found, True)):
            registry.get("steam.game.launch").execute(
                SimpleNamespace(bus=bus), {"appid": "100"}
            )

        bus.emit.assert_called_once_with(
            "status", text="Opening A Game in Steam"
        )

    def test_steam_sections_inherit_a_distinct_label_and_icon(self) -> None:
        action = registry.get("steam.open")
        icons = {
            action.icon_for({"section": section})
            for section in _steam_actions.SECTION_LABELS
        }

        self.assertEqual(
            action.label_for({"section": "downloads"}), "Downloads"
        )
        self.assertEqual(
            action.icon_for({"section": "downloads"}), "mdi:download"
        )
        self.assertEqual(len(icons), len(_steam_actions.SECTION_LABELS))

    def test_details_cover_is_marked_as_information(self) -> None:
        action = registry.get("steam.game.details")
        self.assertEqual(action.feedback(SimpleNamespace(), {}), {"badge": "INFO"})

    def test_resume_tracks_whichever_game_is_now_most_recent(self) -> None:
        found = steam.SteamGame("300", "Newest", 50, Path("/games"))
        action = registry.get("steam.game.resume")
        bus = Mock()
        with (
            patch.object(steam, "last_played_game", return_value=found),
            patch.object(steam, "artwork_path", return_value="/cache/300.png"),
            patch.object(steam, "client_available", return_value=True),
            patch.object(steam, "launch_game", return_value=(found, True)) as launch,
        ):
            self.assertEqual(action.label_for({}), "Newest")
            self.assertEqual(action.icon_for({}), "/cache/300.png")
            action.execute(SimpleNamespace(bus=bus), {})

        launch.assert_called_once_with("300")

    def test_missing_local_game_fades_the_key(self) -> None:
        action = registry.get("steam.game.launch")
        with patch.object(steam, "game", return_value=None):
            self.assertFalse(action.is_available({"appid": "100"}))


class EditorAndControllerTests(unittest.TestCase):
    def test_editor_shows_names_but_keeps_appids(self) -> None:
        from linuxstreamdeck.ui.steps import _display_options

        with patch.object(
            steam, "game_label", side_effect=("Same Name", "Same Name")
        ):
            labels, values = _display_options("steam_games", ["100", "200"])

        self.assertEqual(labels, ["Same Name", "Same Name (AppID 200)"])
        self.assertEqual(values["Same Name"], "100")
        self.assertEqual(values["Same Name (AppID 200)"], "200")

    def test_empty_steam_list_keeps_a_portable_appid_editable(self) -> None:
        from linuxstreamdeck.ui.steps import (
            LOCAL_CHOICE_SOURCES,
            SETTLED_CHOICE_SOURCES,
        )

        self.assertIn("steam_games", LOCAL_CHOICE_SOURCES)
        self.assertIn("steam_recent_games", LOCAL_CHOICE_SOURCES)
        self.assertNotIn("steam_games", SETTLED_CHOICE_SOURCES)
        self.assertNotIn("steam_recent_games", SETTLED_CHOICE_SOURCES)

    def test_generic_local_unavailability_marks_an_action_blocked(self) -> None:
        class Missing(Action):
            id = "test.local-missing"

            def is_available(self, params):
                return False

        controller = object.__new__(DeckController)
        controller.obs = SimpleNamespace(connected=True)
        controller.twitch = None
        controller.home_assistant = None

        self.assertTrue(controller._action_blocked(Missing(), {}))
        self.assertFalse(controller._action_blocked(Action(), {}))

    def test_dynamic_name_is_only_a_fallback_for_an_empty_key_label(self) -> None:
        controller = object.__new__(DeckController)
        controller.ctx = SimpleNamespace(for_key=lambda _key: SimpleNamespace())
        controller._tkey = lambda _index: (0, 0, (), 0)
        controller._busy_state = lambda _index: (False, False)
        action = registry.get("steam.game.launch")
        with (
            patch.object(action, "feedback", return_value=None),
            patch.object(action, "icon_for", return_value="mdi:steam"),
            patch.object(action, "label_for", return_value="Game Name"),
        ):
            inherited = controller._single_spec(
                0,
                KeyConfig(action=action.id, params={"appid": "100"}),
                (72, 72),
            )
            explicit = controller._single_spec(
                0,
                KeyConfig(
                    action=action.id,
                    params={"appid": "100"},
                    label="My shortcut",
                ),
                (72, 72),
            )

        self.assertEqual(inherited["label"], "Game Name")
        self.assertEqual(explicit["label"], "My shortcut")

    def test_sheet_and_plus_strip_use_the_same_dynamic_game_identity(self) -> None:
        from linuxstreamdeck.device.layout_sheet import _default_label as sheet_label
        from linuxstreamdeck.device.touchscreen import (
            _default_icon as dial_icon,
            _default_label as dial_label,
        )

        action = registry.get("steam.game.launch")
        key = KeyConfig(action=action.id, params={"appid": "100"})
        dial = KeyConfig(kind=KIND_DIAL)
        dial.steps_press = [ActionStep(action=action.id, params={"appid": "100"})]
        with (
            patch.object(action, "icon_for", return_value="/cache/100.png"),
            patch.object(action, "label_for", return_value="Game Name"),
        ):
            self.assertEqual(sheet_label(key), "Game Name")
            self.assertEqual(dial_icon(dial), "/cache/100.png")
            self.assertEqual(dial_label(dial), "Game Name")


if __name__ == "__main__":
    unittest.main()
