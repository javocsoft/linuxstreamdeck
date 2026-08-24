"""Central discovery and stable assignment of multiple Stream Decks."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from ..core.config import Config, DeckWorkspace
from ..core.events import EventBus
from .manager import SCAN_SECONDS, DeckManager, _device_id, _device_name, _is_visual

log = logging.getLogger(__name__)


def _hardware_identity(device) -> tuple[int, int, str]:
    """Read the identity which survives unplugging and a USB path change."""
    try:
        vendor_id = int(device.vendor_id())
    except Exception:
        vendor_id = 0
    try:
        product_id = int(device.product_id())
    except Exception:
        product_id = 0
    try:
        serial = str(device.get_serial_number() or "").strip()
    except Exception:
        serial = ""
    # Every display-equipped Elgato model normally has a serial. A path is a
    # deliberately explicit last resort: it keeps two unusual devices distinct
    # for this session without pretending that the path is portable hardware ID.
    if not serial:
        serial = f"path:{_device_id(device)}"
    return vendor_id, product_id, serial[:200]


class DeckFleet:
    """The only component allowed to enumerate and assign physical devices.

    Each assigned device is owned by one DeckManager endpoint. Centralising the
    scan prevents several managers from racing to open the same HID path.
    """

    def __init__(
        self,
        bus: EventBus,
        config: Config,
        endpoint_factory: Callable[[DeckWorkspace], DeckManager],
    ) -> None:
        self.bus = bus
        self.config = config
        self._endpoint_factory = endpoint_factory
        self._endpoints: dict[str, DeckManager] = {}
        self._paths: dict[str, str] = {}
        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._failed_attempts: dict[str, int] = {}
        self._reported_failures: set[str] = set()
        self._reported_rejected: set[str] = set()

    def endpoint(self, deck_id: str) -> DeckManager:
        with self._lock:
            endpoint = self._endpoints.get(deck_id)
            if endpoint is None:
                workspace = self.config.workspace_by_id(deck_id)
                endpoint = self._endpoint_factory(workspace)
                self._endpoints[deck_id] = endpoint
            return endpoint

    def endpoints(self) -> tuple[DeckManager, ...]:
        with self._lock:
            return tuple(self._endpoints.values())

    def remove_endpoint(self, deck_id: str) -> None:
        """Forget one already-disconnected runtime after its controller stops."""
        with self._lock:
            endpoint = self._endpoints.pop(deck_id, None)
            self._paths = {
                path: assigned
                for path, assigned in self._paths.items()
                if assigned != deck_id
            }
        if endpoint is not None:
            endpoint.stop()

    def wake(self) -> None:
        self._wakeup.set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._wakeup.clear()
        # Offline remembered workspaces still need virtual rendering and their
        # independent screen-saver preview loop.
        for workspace in tuple(self.config.decks):
            self.endpoint(workspace.id).start()
        self._thread = threading.Thread(
            target=self._scan_loop,
            daemon=True,
            name="deck-fleet-monitor",
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wakeup.set()
        # A scan may be inside an endpoint's startup animation. Cancel every
        # endpoint before joining discovery, or shutdown would wait for each
        # remaining frame before it could reach DeckManager.stop().
        for endpoint in self.endpoints():
            endpoint.request_stop()
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        # Controllers are stopped by the application before this point. The
        # endpoint order then preserves saver -> monitor -> exit display -> HID.
        for endpoint in self.endpoints():
            endpoint.stop()

    def _scan_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._scan_once()
            except Exception:
                log.exception("Error while scanning the Stream Deck fleet")
            self._wakeup.wait(SCAN_SECONDS)
            self._wakeup.clear()

    def _scan_once(self, devices=None) -> None:
        # Detach stale handles first so the same USB path can be reopened in
        # this pass after resume rather than waiting another polling interval.
        for endpoint in self.endpoints():
            if endpoint.connected and (
                endpoint.reconnect_requested or not endpoint.alive()
            ):
                log.info("Reconnecting Stream Deck workspace %s", endpoint.deck_id)
                endpoint.detach_device(emit=True)
                with self._lock:
                    self._paths = {
                        path: deck_id
                        for path, deck_id in self._paths.items()
                        if deck_id != endpoint.deck_id
                    }

        if devices is None:
            try:
                from StreamDeck.DeviceManager import DeviceManager

                devices = DeviceManager().enumerate()
            except Exception as error:
                log.debug("Could not enumerate HID devices: %s", error)
                return

        connected_ids = {
            endpoint.deck_id
            for endpoint in self.endpoints()
            if endpoint.connected
        }
        for device in devices:
            if self._stop.is_set():
                return
            path = _device_id(device)
            mapped = self._paths.get(path)
            if mapped in connected_ids:
                continue
            try:
                device.open()
                if not _is_visual(device):
                    self._report_rejected(path, device)
                    device.close()
                    continue
                identity = _hardware_identity(device)
                workspace = self._workspace_for(identity, connected_ids, device)
                endpoint = self.endpoint(workspace.id)
                if self._stop.is_set():
                    device.close()
                    return
                endpoint.start()
                if not endpoint.attach_device(device, already_open=True):
                    continue
                self._remember_hardware(workspace, identity, endpoint, device)
                with self._lock:
                    self._paths[path] = workspace.id
                connected_ids.add(workspace.id)
                self._failed_attempts.pop(path, None)
                self._reported_failures.discard(path)
            except Exception as error:
                log.warning(
                    "Could not open %s: %s",
                    device,
                    error,
                    exc_info=True,
                )
                self._report_open_failure(path, device)
                try:
                    device.close()
                except Exception:
                    pass

    def _workspace_for(
        self,
        identity: tuple[int, int, str],
        connected_ids: set[str],
        device,
    ) -> DeckWorkspace:
        for workspace in self.config.decks:
            if (
                workspace.id not in connected_ids
                and workspace.connected_identity == identity
            ):
                return workspace
        # A migrated configuration and a portable import start unbound. Assign
        # a matching remembered model first, then use persisted order. This
        # keeps an imported Mini layout with the Mini and an XL layout with the
        # XL even when USB enumeration returns them in a different order.
        unbound = [
            workspace
            for workspace in self.config.decks
            if workspace.id not in connected_ids and not workspace.serial_number
        ]
        model = _device_name(device)
        for workspace in unbound:
            if workspace.model and workspace.model == model:
                return workspace
        if unbound:
            return unbound[0]
        workspace = self.config.add_workspace()
        self.bus.emit("deck.workspace_added", deck_id=workspace.id)
        return workspace

    def _remember_hardware(
        self,
        workspace: DeckWorkspace,
        identity: tuple[int, int, str],
        endpoint: DeckManager,
        device,
    ) -> None:
        workspace.vendor_id, workspace.product_id, workspace.serial_number = identity
        workspace.model = _device_name(device)
        if workspace.name in ("", "Stream Deck"):
            taken = {
                item.name for item in self.config.decks if item.id != workspace.id
            }
            workspace.name = workspace.model
            suffix = 2
            while workspace.name in taken:
                workspace.name = f"{workspace.model} {suffix}"
                suffix += 1
        workspace.key_count = endpoint.key_count
        workspace.columns = endpoint.columns
        workspace.dial_count = endpoint.dial_count
        workspace.touch_width, workspace.touch_height = endpoint.touch_size
        self.config.save()
        self.bus.emit("deck.list_changed", deck_id=workspace.id)

    def _report_rejected(self, path: str, device) -> None:
        if path in self._reported_rejected:
            return
        self._reported_rejected.add(path)
        message = (
            f"{_device_name(device)} has no key displays, so it is not supported. "
            "LinuxStreamDeck needs a deck with screens on its keys."
        )
        log.warning(message)
        self.bus.emit("status", text=message)

    def _report_open_failure(self, path: str, device) -> None:
        attempts = self._failed_attempts.get(path, 0) + 1
        self._failed_attempts[path] = attempts
        if attempts < 2 or path in self._reported_failures:
            return
        self._reported_failures.add(path)
        message = (
            f"{_device_name(device)} was found but could not be opened. "
            "Check the USB permission rule and that no other program is using it."
        )
        log.warning(message)
        self.bus.emit("status", text=message)
