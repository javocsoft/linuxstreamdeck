"""Multi-device discovery, identity, scoping and adaptive geometry."""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace

from linuxstreamdeck.core.config import EXPORT_CONFIG_FILE, Config
from linuxstreamdeck.core.controller import DeckController
from linuxstreamdeck.core.events import EventBus, ScopedEventBus
from linuxstreamdeck.device.fleet import DeckFleet
from linuxstreamdeck.device.manager import (
    OPEN_FAILURES_BEFORE_WARNING,
    DeckManager,
    _device_columns,
    _is_visual,
)
from linuxstreamdeck.device.startup_animation import (
    TITLE,
    TITLE_FORMS,
    title_layout as _title_layout,
)


class FakeDevice:
    def __init__(
        self,
        path: str,
        kind: str = "Stream Deck Original V2",
        layout: tuple[int, int] = (3, 5),
        visual: bool = True,
        serial: str = "SERIAL-A",
    ) -> None:
        self._path = path
        self._kind = kind
        self._layout = layout
        self._visual = visual
        self._serial = serial
        self.opened = False
        self.present = True

    def id(self) -> str:
        return self._path

    def deck_type(self) -> str:
        return self._kind

    def key_layout(self) -> tuple[int, int]:
        return self._layout

    def is_visual(self) -> bool:
        return self._visual

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.opened = False

    def connected(self) -> bool:
        return self.present

    def get_serial_number(self) -> str:
        return self._serial

    def vendor_id(self) -> int:
        return 0x0FD9

    def product_id(self) -> int:
        return 0x006D


class SilentDevice(FakeDevice):
    """A device whose driver answers nothing useful before it is opened."""

    def id(self):
        raise RuntimeError("not open")

    def deck_type(self):
        raise RuntimeError("not open")


class FakeEndpoint:
    def __init__(self, workspace) -> None:
        self.deck_id = workspace.id
        self.connected = False
        self.reconnect_requested = False
        self.key_count = 15
        self.columns = 5
        self.dial_count = 0
        self.touch_size = (800, 100)
        self.device = None
        self.attachments = 0
        self.stop_requested = False
        self.stopped = False

    def start(self) -> None:
        pass

    def attach_device(self, device, *, already_open=False) -> bool:
        self.device = device
        self.connected = True
        self.attachments += 1
        return True

    def alive(self) -> bool:
        return bool(self.device and self.device.present)

    def detach_device(self, *, emit=True) -> None:
        if self.device is not None:
            self.device.close()
        self.device = None
        self.connected = False
        self.reconnect_requested = False

    def request_stop(self) -> None:
        self.stop_requested = True

    def stop(self) -> None:
        self.stopped = True


class FleetDiscoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bus = EventBus()
        self.config = Config()
        self.endpoints = {}

        def build(workspace):
            endpoint = FakeEndpoint(workspace)
            self.endpoints[workspace.id] = endpoint
            return endpoint

        self.fleet = DeckFleet(self.bus, self.config, build)

    def test_every_enumerated_deck_gets_an_independent_workspace(self) -> None:
        self.fleet._scan_once([
            FakeDevice("/dev/a", serial="A"),
            FakeDevice("/dev/b", "Stream Deck XL", (4, 8), serial="B"),
        ])

        self.assertEqual(len(self.config.decks), 2)
        self.assertEqual(
            {workspace.serial_number for workspace in self.config.decks},
            {"A", "B"},
        )
        self.assertTrue(all(endpoint.connected for endpoint in self.endpoints.values()))

    def test_a_serial_reconnects_to_the_same_workspace_on_a_new_path(self) -> None:
        first = FakeDevice("/dev/a", serial="A")
        self.fleet._scan_once([first])
        workspace_id = self.config.decks[0].id
        first.present = False

        replacement = FakeDevice("/dev/new-path", serial="A")
        self.fleet._scan_once([replacement])

        self.assertEqual(len(self.config.decks), 1)
        self.assertIs(self.endpoints[workspace_id].device, replacement)
        self.assertEqual(self.endpoints[workspace_id].attachments, 2)

    def test_rescanning_does_not_open_an_owned_path_twice(self) -> None:
        device = FakeDevice("/dev/a", serial="A")
        self.fleet._scan_once([device])
        endpoint = next(iter(self.endpoints.values()))

        self.fleet._scan_once([device])

        self.assertEqual(endpoint.attachments, 1)

    def test_portable_workspaces_prefer_their_remembered_device_model(self) -> None:
        mini = self.config.workspace
        mini.name = "Travel controls"
        mini.model = "Stream Deck Mini"
        xl = self.config.add_workspace("Studio controls")
        xl.model = "Stream Deck XL"

        self.fleet._scan_once([
            FakeDevice(
                "/dev/xl",
                "Stream Deck XL",
                (4, 8),
                serial="XL-SERIAL",
            )
        ])

        self.assertEqual(xl.serial_number, "XL-SERIAL")
        self.assertEqual(mini.serial_number, "")
        self.assertTrue(self.endpoints[xl.id].connected)

    def test_an_endpoint_start_is_idempotent_before_and_after_assignment(self) -> None:
        manager = DeckManager(
            EventBus(), deck_id="endpoint", enumerate_devices=False
        )
        manager.start()
        first_thread = manager._screensaver_thread
        try:
            manager.start()
            self.assertIs(manager._screensaver_thread, first_thread)
        finally:
            manager.stop()

    def test_fleet_shutdown_cancels_every_endpoint_before_stopping_it(self) -> None:
        second = self.config.add_workspace("Second")
        endpoints = (
            self.fleet.endpoint(self.config.workspace.id),
            self.fleet.endpoint(second.id),
        )

        self.fleet.stop()

        self.assertTrue(all(item.stop_requested for item in endpoints))
        self.assertTrue(all(item.stopped for item in endpoints))


class ScopedEventTests(unittest.TestCase):
    def test_physical_input_only_reaches_its_own_runtime(self) -> None:
        root = EventBus()
        seen = []
        ScopedEventBus(root, "a").subscribe(
            "deck.key", lambda _t, _d: seen.append("a")
        )
        ScopedEventBus(root, "b").subscribe(
            "deck.key", lambda _t, _d: seen.append("b")
        )

        root.emit("deck.key", deck_id="b", index=1, pressed=True)

        self.assertEqual(seen, ["b"])

    def test_runtime_output_is_tagged_with_its_deck(self) -> None:
        root = EventBus()
        payloads = []
        root.subscribe("ui.key_image", lambda _t, data: payloads.append(data))

        ScopedEventBus(root, "deck-a").emit("ui.key_image", index=2, png=b"x")

        self.assertEqual(payloads[0]["deck_id"], "deck-a")

    def test_a_local_event_without_identity_reaches_no_device(self) -> None:
        root = EventBus()
        seen = []
        ScopedEventBus(root, "a").subscribe(
            "deck.key", lambda _t, _d: seen.append("a")
        )
        ScopedEventBus(root, "b").subscribe(
            "deck.key", lambda _t, _d: seen.append("b")
        )

        root.emit("deck.key", index=1, pressed=True)

        self.assertEqual(seen, [])

    def test_two_real_controllers_do_not_handle_each_others_press(self) -> None:
        class Deck:
            screensaver_active = False
            key_count = 15
            columns = 5
            image_size = (72, 72)
            dial_count = 0

            def __init__(self, deck_id):
                self.deck_id = deck_id

            def record_activity(self):
                return False

            def set_key_image(self, *_args):
                pass

            def set_screensaver_suppressed(self, *_args, **_kwargs):
                pass

        root = EventBus()
        config = Config()
        second = config.add_workspace("Second")
        obs = SimpleNamespace(connected=False)
        first_controller = DeckController(
            config.view("primary"), root, obs, Deck("primary")
        )
        second_controller = DeckController(
            config.view(second.id), root, obs, Deck(second.id)
        )
        seen = []
        first_controller.key_down = lambda index: seen.append(("first", index))
        second_controller.key_down = lambda index: seen.append(("second", index))
        try:
            root.emit("deck.key", deck_id=second.id, index=4, pressed=True)
        finally:
            first_controller.shutdown()
            second_controller.shutdown()

        self.assertEqual(seen, [("second", 4)])


class WorkspaceConfigurationTests(unittest.TestCase):
    def test_a_malformed_deck_collection_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "non-empty list"):
            Config.from_dict({"decks": {}})

    def test_a_legacy_configuration_becomes_the_primary_workspace(self) -> None:
        config = Config.from_dict({
            "profiles": [
                {"name": "Broadcast", "pages": [{"name": "Live"}]}
            ],
            "brightness": 55,
        })

        self.assertEqual(len(config.decks), 1)
        self.assertEqual(config.decks[0].id, "primary")
        self.assertEqual(config.profile.name, "Broadcast")
        self.assertEqual(config.brightness, 55)

    def test_a_fixed_view_never_follows_the_ui_selection(self) -> None:
        config = Config()
        first = config.workspace
        second = config.add_workspace("Studio XL")
        first.brightness = 30
        second.brightness = 90
        first_view = config.view(first.id)

        config.selected_deck_id = second.id

        self.assertEqual(config.brightness, 90)
        self.assertEqual(first_view.brightness, 30)

    def test_round_trip_keeps_independent_workspaces(self) -> None:
        config = Config()
        config.workspace.name = "Desk"
        config.workspace.brightness = 35
        second = config.add_workspace("Booth")
        second.brightness = 95
        config.selected_deck_id = second.id

        restored = Config.from_dict(config._serializable_dict())

        self.assertEqual([item.name for item in restored.decks], ["Desk", "Booth"])
        self.assertEqual([item.brightness for item in restored.decks], [35, 95])
        self.assertEqual(restored.selected_deck_id, second.id)

    def test_portable_export_removes_this_computers_hardware_bindings(self) -> None:
        config = Config()
        config.workspace.serial_number = "SERIAL-A"
        config.workspace.vendor_id = 0x0FD9
        config.workspace.product_id = 0x006D
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / "multi.lsdconfig"
            config.export_bundle(bundle)
            with zipfile.ZipFile(bundle) as archive:
                raw = json.loads(archive.read(EXPORT_CONFIG_FILE))

        self.assertEqual(raw["decks"][0]["serial_number"], "")
        self.assertEqual(raw["decks"][0]["vendor_id"], 0)
        self.assertEqual(raw["decks"][0]["product_id"], 0)


class FleetGameOwnershipTests(unittest.TestCase):
    def test_a_second_deck_cannot_start_a_concurrent_arcade_session(self) -> None:
        from linuxstreamdeck.app import LinuxStreamDeckApp

        class Games:
            def __init__(self, active, name):
                self.active = active
                self.game_name = name

        class Controller:
            def __init__(self, active=False, name=""):
                self.games = Games(active, name)
                self.started = []

            def start_game(self, game_id):
                self.started.append(game_id)

        app = LinuxStreamDeckApp.__new__(LinuxStreamDeckApp)
        app.bus = EventBus()
        messages = []
        app.bus.subscribe("status", lambda _t, data: messages.append(data["text"]))
        first = Controller(True, "Neon Jackpot")
        second = Controller()
        app._controllers = {"first": first, "second": second}
        app.config = SimpleNamespace(selected_deck_id="second")
        app.window = None

        app.request_game("mole_smash")

        self.assertEqual(second.started, [])
        self.assertIn("Stop Neon Jackpot", messages[0])


class VirtualDeckVisibilityTests(unittest.TestCase):
    def test_only_the_selected_visible_workspace_prepares_saver_frames(
        self,
    ) -> None:
        from linuxstreamdeck.app import LinuxStreamDeckApp

        class Endpoint:
            def __init__(self) -> None:
                self.visible = []

            def set_virtual_screensaver_visible(self, visible):
                self.visible.append(visible)

        app = LinuxStreamDeckApp.__new__(LinuxStreamDeckApp)
        first = Endpoint()
        second = Endpoint()
        app.config = SimpleNamespace(selected_deck_id="first")
        app._decks = {"first": first, "second": second}
        app._virtual_screensaver_deck_id = None

        app.set_virtual_screensaver_visible(True)
        app.config.selected_deck_id = "second"
        app.set_virtual_screensaver_visible(True)
        app.set_virtual_screensaver_visible(False)

        self.assertEqual(first.visible, [True, False, False])
        self.assertEqual(second.visible, [False, True, False])


class DeckGeometryTests(unittest.TestCase):
    """Full-deck images are split along the deck's real column count.

    Assuming five columns scrambled the screen saver, the startup sequence and
    the custom exit image on every model that is not the 15-key original: a Mini
    has three columns and an XL has eight.
    """

    def test_the_column_count_comes_from_the_device(self) -> None:
        for kind, layout, expected in (
            ("Stream Deck Mini", (2, 3), 3),
            ("Stream Deck Original V2", (3, 5), 5),
            ("Stream Deck XL", (4, 8), 8),
            ("Stream Deck +", (2, 4), 4),
        ):
            device = FakeDevice("/dev/a", kind, layout=layout)
            self.assertEqual(
                _device_columns(device, 15), expected, kind
            )

    def test_a_driver_that_cannot_say_falls_back_sanely(self) -> None:
        """Never more columns than there are keys, whatever happens."""
        class Mute(FakeDevice):
            def key_layout(self):
                raise RuntimeError("no layout")

        self.assertEqual(_device_columns(Mute("/dev/a"), 15), 5)
        self.assertEqual(_device_columns(Mute("/dev/a"), 3), 3)

    def test_a_nonsense_layout_is_not_trusted(self) -> None:
        device = FakeDevice("/dev/a", layout=(1, 0))
        self.assertGreaterEqual(_device_columns(device, 15), 1)

    def test_every_model_splits_into_exactly_its_own_keys(self) -> None:
        from linuxstreamdeck.device.exit_display import blank_exit_tiles
        from linuxstreamdeck.device.screensaver import screensaver_frame
        from linuxstreamdeck.device.startup_animation import startup_frames

        for name, keys, columns in (
            ("Mini", 6, 3), ("Neo", 8, 4), ("Original", 15, 5), ("XL", 32, 8),
        ):
            saver = screensaver_frame(
                "matrix_code", 1.0, keys, (72, 72), 40, columns=columns
            )
            first = next(iter(startup_frames(keys, (72, 72), 40, columns=columns)))
            self.assertEqual(len(saver.images), keys, name)
            self.assertEqual(len(first.images), keys, name)
            self.assertEqual(len(blank_exit_tiles(keys, (72, 72))), keys, name)


class NonVisualDeckTests(unittest.TestCase):
    """A Stream Deck Pedal has keys but no screens, so it is refused."""

    def setUp(self) -> None:
        self.messages: list[str] = []
        bus = EventBus()
        bus.subscribe("status", lambda _t, d: self.messages.append(d["text"]))
        self.manager = DeckManager(bus)

    def test_a_deck_without_displays_is_not_visual(self) -> None:
        self.assertFalse(_is_visual(FakeDevice("/dev/a", visual=False)))
        self.assertTrue(_is_visual(FakeDevice("/dev/a")))

    def test_a_driver_that_cannot_say_is_assumed_visual(self) -> None:
        """Refusing a deck we merely failed to ask about would be worse."""
        class Mute:
            pass

        self.assertTrue(_is_visual(Mute()))

    def test_refusing_one_says_why(self) -> None:
        self.manager._reject_device(
            FakeDevice("/dev/a", "Stream Deck Pedal", visual=False)
        )

        self.assertEqual(len(self.messages), 1)
        self.assertIn("Stream Deck Pedal", self.messages[0])
        self.assertIn("no key displays", self.messages[0])

    def test_the_refusal_is_not_repeated_every_scan(self) -> None:
        pedal = FakeDevice("/dev/a", "Stream Deck Pedal", visual=False)
        for _ in range(5):
            self.manager._reject_device(pedal)

        self.assertEqual(len(self.messages), 1)


class OpenFailureTests(unittest.TestCase):
    """A deck that is plugged in but never opens should say so.

    The reason was only ever in the log, so the symptom was a deck that simply
    never appeared. The usual cause is the USB permission rule.
    """

    def setUp(self) -> None:
        self.messages: list[str] = []
        bus = EventBus()
        bus.subscribe("status", lambda _t, d: self.messages.append(d["text"]))
        self.manager = DeckManager(bus)
        self.device = FakeDevice("/dev/a", "Stream Deck XL")

    def _fail(self, times: int = 1, device=None) -> None:
        for _ in range(times):
            self.manager._note_open_failure(device or self.device)

    def test_one_failure_stays_quiet(self) -> None:
        """A deck just plugged in often refuses the first attempt."""
        self._fail()
        self.assertEqual(self.messages, [])

    def test_a_second_failure_reports_it(self) -> None:
        self._fail(OPEN_FAILURES_BEFORE_WARNING)

        self.assertEqual(len(self.messages), 1)
        self.assertIn("Stream Deck XL", self.messages[0])
        self.assertIn("could not be opened", self.messages[0])

    def test_the_message_points_at_the_likely_causes(self) -> None:
        self._fail(OPEN_FAILURES_BEFORE_WARNING)

        self.assertIn("permission", self.messages[0])
        self.assertIn("other program", self.messages[0])

    def test_it_is_not_repeated_on_every_scan(self) -> None:
        self._fail(12)
        self.assertEqual(len(self.messages), 1)

    def test_another_deck_failing_is_reported_on_its_own(self) -> None:
        self._fail(OPEN_FAILURES_BEFORE_WARNING)
        self._fail(
            OPEN_FAILURES_BEFORE_WARNING,
            device=FakeDevice("/dev/b", "Stream Deck Mini"),
        )

        self.assertEqual(len(self.messages), 2)
        self.assertIn("Stream Deck Mini", self.messages[1])

    def test_a_deck_that_finally_opens_clears_the_history(self) -> None:
        """Unplug, fix the rule, plug back in: it must warn again if it fails."""
        self._fail(OPEN_FAILURES_BEFORE_WARNING)
        self.manager._clear_open_failures()

        self._fail(OPEN_FAILURES_BEFORE_WARNING)

        self.assertEqual(len(self.messages), 2)

    def test_a_device_that_answers_nothing_is_still_reported(self) -> None:
        self._fail(OPEN_FAILURES_BEFORE_WARNING, device=SilentDevice("/dev/a"))

        self.assertEqual(len(self.messages), 1)
        self.assertIn("Stream Deck", self.messages[0])


class OpenFailureLoggingTests(unittest.TestCase):
    """Every broad handler in the manager keeps its traceback.

    The one in `_try_open` did not, so a TypeError from our own code read
    exactly like a missing udev rule. That cost a bisection once.
    """

    def test_try_open_logs_the_traceback(self) -> None:
        import inspect

        from linuxstreamdeck.device import manager

        source = inspect.getsource(manager.DeckManager._try_open)
        opening = source[source.index("except Exception as e:"):]

        self.assertIn("exc_info=True", opening)


class DeckHealthTests(unittest.TestCase):
    """USB presence and a usable HID handle are separate after system resume."""

    class Device:
        def __init__(self, *, opened: bool, connected: bool) -> None:
            self.opened = opened
            self.present = connected
            self.connected_calls = 0

        def is_open(self) -> bool:
            return self.opened

        def connected(self) -> bool:
            self.connected_calls += 1
            return self.present

    def setUp(self) -> None:
        self.manager = DeckManager(EventBus())

    def test_an_open_enumerated_device_is_alive(self) -> None:
        self.manager.deck = self.Device(opened=True, connected=True)

        self.assertTrue(self.manager._alive())

    def test_a_closed_handle_is_dead_even_when_usb_still_enumerates(self) -> None:
        deck = self.Device(opened=False, connected=True)
        self.manager.deck = deck

        self.assertFalse(self.manager._alive())
        # The cheap handle test short-circuits before another USB enumeration.
        self.assertEqual(deck.connected_calls, 0)

    def test_an_open_handle_is_dead_when_the_usb_path_disappears(self) -> None:
        self.manager.deck = self.Device(opened=True, connected=False)

        self.assertFalse(self.manager._alive())

    def test_the_monitor_reopens_a_closed_handle_in_the_same_pass(self) -> None:
        self.manager.deck = self.Device(opened=False, connected=True)
        calls = []

        def close(*, emit: bool) -> None:
            calls.append(("close", emit))
            self.manager.deck = None

        def reopen() -> None:
            calls.append(("open", True))
            self.manager._stop.set()
            self.manager._monitor_wakeup.set()

        self.manager._close = close
        self.manager._try_open = reopen
        self.manager._scan_loop()

        self.assertEqual(calls, [("close", True), ("open", True)])


class StartupTitleLayoutTests(unittest.TestCase):
    """The name is spread one character per key, so it depends on the grid."""

    def _rendered(self, columns: int, rows: int) -> str:
        return "".join(c for _cell, c in _title_layout(columns, rows))

    def test_the_original_deck_is_unchanged(self) -> None:
        """The one model actually tested on hardware must not shift."""
        layout = _title_layout(5, 3)
        self.assertEqual([cell for cell, _c in layout], list(range(15)))
        self.assertEqual(self._rendered(5, 3), TITLE)

    def test_a_bigger_deck_gets_the_whole_name_centered(self) -> None:
        layout = _title_layout(8, 4)          # XL
        self.assertEqual(self._rendered(8, 4), TITLE)
        # Two rows of a four-row grid, so it sits in the middle, not the top.
        rows = {cell // 8 for cell, _c in layout}
        self.assertEqual(rows, {1, 2})

    def test_a_small_deck_gets_a_shorter_but_complete_name(self) -> None:
        """A fragment like "LinuxS" says less than a shorter whole word.

        The title screen saver shares this, and it would be a black screen if
        a deck too small simply showed nothing.
        """
        self.assertEqual(self._rendered(3, 2), "Linux")   # Mini
        self.assertEqual(self._rendered(4, 2), "Linux")   # Neo, Stream Deck +
        for text in TITLE_FORMS:
            self.assertNotIn(text, ("LinuxS", "LinuxSt"))

    def test_a_continuation_row_starts_at_the_left(self) -> None:
        """A lone trailing character centered in a row reads as a mistake."""
        layout = _title_layout(4, 2)
        self.assertEqual(layout[-1][0], 4)                # first cell of row 1

    def test_no_two_characters_share_a_key(self) -> None:
        for columns, rows in ((5, 3), (8, 4), (5, 4), (15, 1)):
            layout = _title_layout(columns, rows)
            cells = [cell for cell, _c in layout]
            self.assertEqual(len(cells), len(set(cells)), (columns, rows))

    def test_every_character_lands_inside_the_grid(self) -> None:
        for columns, rows in ((5, 3), (8, 4), (5, 4), (16, 1)):
            for cell, _c in _title_layout(columns, rows):
                self.assertLess(cell, columns * rows, (columns, rows))

    def test_the_reveal_order_is_still_the_reading_order(self) -> None:
        self.assertEqual(self._rendered(8, 4), TITLE)
        self.assertEqual(self._rendered(5, 4), TITLE)


if __name__ == "__main__":
    unittest.main()
