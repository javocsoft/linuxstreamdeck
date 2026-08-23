"""Keep the Twitch category aligned with the Steam game being played.

Detection stays local and credential-free: Steam AppIDs come from running
same-user processes and are matched against the manifests already indexed by
``core.steam``.  Twitch is touched only while OBS reports an active stream,
after one game has stayed stable long enough to outlive launchers and loading
helpers.  Ambiguity always leaves the category alone.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict, dataclass
from typing import Callable

from ..core import steam
from ..core.config import (
    MAX_TWITCH_CATEGORY_ID_CHARS,
    MAX_TWITCH_CATEGORY_MAPPINGS,
    MAX_TWITCH_CATEGORY_NAME_CHARS,
    Config,
    TwitchCategoryMapping,
)
from .http import TwitchError

log = logging.getLogger(__name__)

STATE_TOPIC = "twitch.auto_category"
COMMAND_TOPIC = "twitch.auto_category.command"

POLL_SECONDS = 4.0
STABLE_SECONDS = 12.0
RETRY_INITIAL_SECONDS = 15.0
RETRY_MAX_SECONDS = 120.0
# A channel snapshot held from before our own PATCH must not be mistaken for a
# manual override while Twitch is still propagating the new category.
MANUAL_OVERRIDE_GRACE_SECONDS = 35.0


@dataclass(frozen=True)
class AutomaticCategoryState:
    enabled: bool = False
    paused: bool = False
    streaming: bool = False
    status: str = "Automatic category updates are off."
    detected_appid: str = ""
    detected_name: str = ""
    pending_appid: str = ""
    pending_name: str = ""
    category_name: str = ""


class AutomaticCategoryManager:
    """One bounded detector worker plus the persistent policy it applies."""

    def __init__(
        self,
        config: Config,
        bus,
        twitch,
        *,
        detector: Callable[[], tuple[steam.SteamGame, ...]] = steam.running_games,
        clock: Callable[[], float] = time.monotonic,
        poll_seconds: float = POLL_SECONDS,
        stable_seconds: float = STABLE_SECONDS,
        start_worker: bool = True,
    ) -> None:
        self.config = config
        self.bus = bus
        self.twitch = twitch
        self._detector = detector
        self._clock = clock
        self._poll_seconds = max(0.1, float(poll_seconds))
        self._stable_seconds = max(0.0, float(stable_seconds))
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wakeup = threading.Event()
        self._streaming = False
        self._seen_appids: set[str] = set()
        self._candidate_appid = ""
        self._candidate_name = ""
        self._candidate_since = 0.0
        self._applied_appid = ""
        self._applied_at = 0.0
        self._manual_appid = ""
        self._unresolved_appid = ""
        self._retry_appid = ""
        self._retry_after = 0.0
        self._retry_delay = RETRY_INITIAL_SECONDS
        self._state = AutomaticCategoryState(
            enabled=config.twitch.automatic_category,
            paused=config.twitch.automatic_category_paused,
        )
        self._thread: threading.Thread | None = None

        bus.subscribe("obs.outputs", self._on_obs_outputs)
        bus.subscribe("twitch.state", self._on_twitch_state)
        bus.subscribe(COMMAND_TOPIC, self._on_command)
        if start_worker:
            self._thread = threading.Thread(
                target=self._run,
                daemon=True,
                name="twitch-auto-category",
            )
            self._thread.start()

    # ---------- public state and settings ----------

    def snapshot(self) -> AutomaticCategoryState:
        with self._lock:
            return self._state

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            settings = self.config.twitch
            settings.automatic_category = bool(enabled)
            settings.automatic_category_paused = False
            self._reset_session_locked(clear_seen=True)
        self.config.save()
        self._wakeup.set()
        self._publish_policy_state()

    def toggle(self) -> None:
        with self._lock:
            settings = self.config.twitch
            if not settings.automatic_category:
                settings.automatic_category = True
                settings.automatic_category_paused = False
                message = "Automatic Twitch categories enabled"
            elif settings.automatic_category_paused:
                settings.automatic_category_paused = False
                message = "Automatic Twitch categories resumed"
            else:
                settings.automatic_category_paused = True
                message = "Automatic Twitch categories paused"
            self._candidate_appid = ""
            self._candidate_name = ""
            self._candidate_since = 0.0
        self.config.save()
        self._wakeup.set()
        self.bus.emit("status", text=message)
        self._publish_policy_state()

    def set_mapping(
        self,
        appid: str,
        category_id: str,
        category_name: str,
        *,
        automatic: bool = False,
    ) -> None:
        appid = steam.valid_appid(appid)
        category_id = str(category_id or "").strip()
        category_name = str(category_name or "").strip()
        if not appid:
            raise ValueError("Choose an installed Steam game")
        if (
            not category_id.isascii()
            or not category_id.isdigit()
            or len(category_id) > MAX_TWITCH_CATEGORY_ID_CHARS
        ):
            raise ValueError("Choose a category offered by Twitch")
        if not category_name:
            raise ValueError("Choose a category offered by Twitch")
        category_name = category_name[:MAX_TWITCH_CATEGORY_NAME_CHARS]
        with self._lock:
            mappings = self.config.twitch.category_mappings
            if appid not in mappings and len(mappings) >= MAX_TWITCH_CATEGORY_MAPPINGS:
                raise ValueError("Too many Twitch category mappings are saved")
            mappings[appid] = TwitchCategoryMapping(category_id, category_name)
            self._unresolved_appid = ""
            if not automatic:
                self._applied_appid = ""
                self._manual_appid = ""
                self._retry_appid = ""
        self.config.save()
        self._wakeup.set()
        self._publish_policy_state()

    def remove_mapping(self, appid: str) -> None:
        appid = steam.valid_appid(appid)
        with self._lock:
            removed = self.config.twitch.category_mappings.pop(appid, None)
            if removed is None:
                return
            if self._candidate_appid == appid:
                self._applied_appid = ""
                self._manual_appid = ""
                # Do not recreate an exact-name mapping on the very next poll
                # while its removal dialog is still closing.  The active game
                # becomes the normal pending choice; a later game session may
                # be matched automatically again.
                self._unresolved_appid = appid
        self.config.save()
        self._wakeup.set()
        self._publish_policy_state()

    def configuration_changed(self) -> None:
        """Apply an imported/restored Twitch policy to the live worker."""
        with self._lock:
            self._reset_session_locked(clear_seen=True)
        self._wakeup.set()
        self._publish_policy_state()

    def stop(self) -> None:
        self._stop.set()
        self._wakeup.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        self.bus.unsubscribe("obs.outputs", self._on_obs_outputs)
        self.bus.unsubscribe("twitch.state", self._on_twitch_state)
        self.bus.unsubscribe(COMMAND_TOPIC, self._on_command)

    # ---------- bus input ----------

    def _on_obs_outputs(self, _topic, data: dict) -> None:
        streaming = bool(data.get("streaming", False))
        with self._lock:
            changed = streaming != self._streaming
            self._streaming = streaming
            if changed:
                self._reset_session_locked(clear_seen=True)
        self._wakeup.set()
        self._publish_policy_state()

    def _on_twitch_state(self, _topic, _data) -> None:
        self._wakeup.set()
        self._publish_policy_state()

    def _on_command(self, _topic, data: dict) -> None:
        command = str(data.get("command") or "")
        if command == "toggle":
            self.toggle()
        elif command == "manual":
            self._note_manual_override()
        elif command == "map_exact":
            try:
                self.set_mapping(
                    data.get("appid", ""),
                    data.get("category_id", ""),
                    data.get("category_name", ""),
                    automatic=True,
                )
            except ValueError:
                log.debug("Could not save an exact automatic category mapping", exc_info=True)

    def _note_manual_override(self) -> None:
        with self._lock:
            if not self._candidate_appid:
                return
            self._manual_appid = self._candidate_appid
            self._applied_appid = ""
            game_name = self._candidate_name
        self._publish(
            f"Keeping the manually selected Twitch category for {game_name}.",
            detected_appid=self._candidate_appid,
            detected_name=game_name,
        )

    # ---------- worker ----------

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wakeup.wait(self._poll_seconds)
            self._wakeup.clear()
            if self._stop.is_set():
                break
            try:
                self.poll_once()
            except Exception:
                # This is an unattended convenience worker.  A programming
                # error belongs in the log with its traceback, but must not
                # take the application or later detection attempts with it.
                log.exception("Automatic Twitch category detection failed")
                self._publish("Could not check the current Steam game.")

    def poll_once(self, now: float | None = None) -> None:
        """Run one detector pass; public so the policy can be tested purely."""
        now = self._clock() if now is None else float(now)
        reason = self._ineligible_reason()
        if reason:
            with self._lock:
                self._candidate_appid = ""
                self._candidate_name = ""
                self._candidate_since = 0.0
                self._seen_appids.clear()
            self._publish(reason)
            return

        try:
            games = tuple(self._detector())
        except Exception:
            log.exception("Could not inspect running Steam games")
            self._publish("Could not check the current Steam game.")
            return

        selected = self._select_game(games)
        if selected is None:
            return
        with self._lock:
            if selected.appid != self._candidate_appid:
                if self._manual_appid and self._manual_appid != selected.appid:
                    self._manual_appid = ""
                self._candidate_appid = selected.appid
                self._candidate_name = selected.name
                self._candidate_since = now
                self._unresolved_appid = ""
                self._retry_appid = ""
                candidate_since = now
            else:
                self._candidate_name = selected.name
                candidate_since = self._candidate_since
            manual = self._manual_appid == selected.appid

        if now - candidate_since < self._stable_seconds:
            self._publish(
                f"Confirming {selected.name}…",
                detected_appid=selected.appid,
                detected_name=selected.name,
            )
            return
        if manual:
            self._publish(
                f"Keeping the manually selected Twitch category for {selected.name}.",
                detected_appid=selected.appid,
                detected_name=selected.name,
            )
            return
        self._handle_stable_game(selected, now)

    def _select_game(
        self, games: tuple[steam.SteamGame, ...]
    ) -> steam.SteamGame | None:
        by_id = {game.appid: game for game in games}
        current = set(by_id)
        with self._lock:
            previous = set(self._seen_appids)
            self._seen_appids = current
            candidate = self._candidate_appid
            applied = self._applied_appid

        if not current:
            with self._lock:
                self._reset_session_locked(clear_seen=False)
            self._publish("Waiting for a Steam game.")
            return None
        if len(current) == 1:
            return by_id[next(iter(current))]

        newly_seen = current - previous
        if previous and len(newly_seen) == 1:
            # A new game appeared while another was already open.  This is the
            # one multi-process transition with an unambiguous direction.
            return by_id[next(iter(newly_seen))]
        if candidate in current and not newly_seen:
            return by_id[candidate]
        if applied in current and not newly_seen:
            return by_id[applied]

        with self._lock:
            self._candidate_appid = ""
            self._candidate_name = ""
            self._candidate_since = 0.0
        self._publish("More than one Steam game is running; category unchanged.")
        return None

    def _handle_stable_game(self, game: steam.SteamGame, now: float) -> None:
        with self._lock:
            mapping = self.config.twitch.category_mappings.get(game.appid)
            applied = self._applied_appid == game.appid
            unresolved = self._unresolved_appid == game.appid
            retrying = self._retry_appid == game.appid and now < self._retry_after

        if mapping is None:
            if unresolved:
                self._publish_pending(game)
                return
            if retrying:
                return
            try:
                exact = self.twitch.exact_category(game.name)
            except TwitchError as error:
                log.debug("Could not resolve a Twitch category", exc_info=True)
                with self._lock:
                    self._retry_appid = game.appid
                    self._retry_after = now + self._retry_delay
                    self._retry_delay = min(
                        RETRY_MAX_SECONDS, self._retry_delay * 2
                    )
                self._publish(
                    f"Could not look up {game.name} on Twitch; it will retry.",
                    detected_appid=game.appid,
                    detected_name=game.name,
                )
                log.warning("Could not search Twitch categories: %s", error)
                return
            if exact is None:
                with self._lock:
                    self._unresolved_appid = game.appid
                self._publish_pending(game, notify=True)
                return
            mapping = TwitchCategoryMapping(exact.id, exact.name)
            # Persistence is dispatched onto GTK's main thread in the real
            # application.  The stable local value can be applied immediately.
            self.bus.emit(
                COMMAND_TOPIC,
                command="map_exact",
                appid=game.appid,
                category_id=exact.id,
                category_name=exact.name,
            )

        if applied:
            if self._external_manual_override(mapping, now):
                with self._lock:
                    self._manual_appid = game.appid
                    self._applied_appid = ""
                self._publish(
                    f"Keeping the manually selected Twitch category for {game.name}.",
                    detected_appid=game.appid,
                    detected_name=game.name,
                )
                return
            self._publish_watching(game, mapping)
            return
        if retrying:
            return
        self._apply_mapping(game, mapping, now)

    def _apply_mapping(
        self,
        game: steam.SteamGame,
        mapping: TwitchCategoryMapping,
        now: float,
    ) -> None:
        try:
            current = self.twitch.channel() or {}
        except Exception:
            current = {}
        same = (
            str(current.get("category_id") or "") == mapping.category_id
            or (
                not current.get("category_id")
                and str(current.get("category") or "").casefold()
                == mapping.category_name.casefold()
            )
        )
        try:
            if not same:
                self.twitch.set_category_id(
                    mapping.category_id, mapping.category_name
                )
        except TwitchError as error:
            with self._lock:
                if self._retry_appid == game.appid:
                    self._retry_delay = min(
                        RETRY_MAX_SECONDS, self._retry_delay * 2
                    )
                else:
                    self._retry_delay = RETRY_INITIAL_SECONDS
                self._retry_appid = game.appid
                self._retry_after = now + self._retry_delay
            log.warning("Could not update the Twitch category: %s", error)
            self._publish(
                f"Could not update Twitch for {game.name}; it will retry.",
                detected_appid=game.appid,
                detected_name=game.name,
            )
            return

        with self._lock:
            self._applied_appid = game.appid
            self._applied_at = now
            self._retry_appid = ""
            self._retry_after = 0.0
            self._retry_delay = RETRY_INITIAL_SECONDS
        self._publish_watching(game, mapping)
        if not same:
            message = f"Twitch category updated to {mapping.category_name}"
            self.bus.emit("status", text=message)
            self.bus.emit(
                "notification",
                id="twitch-auto-category",
                title="Twitch category updated",
                body=f"{game.name} → {mapping.category_name}",
            )

    def _external_manual_override(
        self, mapping: TwitchCategoryMapping, now: float
    ) -> bool:
        # Reading during the grace period is intentional: `channel()` remains
        # non-blocking, but it schedules a fresh snapshot once the cache TTL
        # expires.  By the time comparison is allowed, the cache has normally
        # observed Twitch's post-PATCH state instead of the pre-PATCH one.
        try:
            current = self.twitch.channel() or {}
        except Exception:
            return False
        with self._lock:
            if now - self._applied_at < MANUAL_OVERRIDE_GRACE_SECONDS:
                return False
        category_id = str(current.get("category_id") or "")
        if category_id:
            return category_id != mapping.category_id
        category_name = str(current.get("category") or "")
        return bool(
            category_name
            and category_name.casefold() != mapping.category_name.casefold()
        )

    # ---------- state helpers ----------

    def _ineligible_reason(self) -> str:
        with self._lock:
            settings = self.config.twitch
            enabled = settings.automatic_category
            paused = settings.automatic_category_paused
            streaming = self._streaming
        if not enabled:
            return "Automatic category updates are off."
        if paused:
            return "Automatic category updates are paused."
        if not getattr(self.twitch, "linked", False):
            return "Connect a Twitch account to use automatic categories."
        try:
            missing = tuple(self.twitch.missing_scopes())
        except Exception:
            missing = ()
        if "channel:manage:broadcast" in missing:
            return "Reconnect Twitch to allow automatic category updates."
        if not streaming:
            return "Waiting for an OBS stream."
        return ""

    def _publish_policy_state(self) -> None:
        reason = self._ineligible_reason()
        if reason:
            self._publish(reason)
            return
        with self._lock:
            status = self._state.status
        self._publish(status)

    def _publish_pending(self, game: steam.SteamGame, notify: bool = False) -> None:
        message = f"Choose a Twitch category for {game.name}."
        self._publish(
            message,
            detected_appid=game.appid,
            detected_name=game.name,
            pending_appid=game.appid,
            pending_name=game.name,
        )
        if notify:
            self.bus.emit("status", text=message)
            self.bus.emit(
                "notification",
                id="twitch-category-mapping",
                title="Twitch category needs confirmation",
                body=f"Choose the category to use for {game.name}.",
            )

    def _publish_watching(
        self, game: steam.SteamGame, mapping: TwitchCategoryMapping
    ) -> None:
        self._publish(
            f"Watching {game.name} · {mapping.category_name}",
            detected_appid=game.appid,
            detected_name=game.name,
            category_name=mapping.category_name,
        )

    def _publish(
        self,
        status: str,
        *,
        detected_appid: str = "",
        detected_name: str = "",
        pending_appid: str = "",
        pending_name: str = "",
        category_name: str = "",
    ) -> None:
        with self._lock:
            state = AutomaticCategoryState(
                enabled=self.config.twitch.automatic_category,
                paused=self.config.twitch.automatic_category_paused,
                streaming=self._streaming,
                status=status,
                detected_appid=detected_appid,
                detected_name=detected_name,
                pending_appid=pending_appid,
                pending_name=pending_name,
                category_name=category_name,
            )
            if state == self._state:
                return
            self._state = state
        self.bus.emit(STATE_TOPIC, **asdict(state))

    def _reset_session_locked(self, *, clear_seen: bool) -> None:
        if clear_seen:
            self._seen_appids.clear()
        self._candidate_appid = ""
        self._candidate_name = ""
        self._candidate_since = 0.0
        self._applied_appid = ""
        self._applied_at = 0.0
        self._manual_appid = ""
        self._unresolved_appid = ""
        self._retry_appid = ""
        self._retry_after = 0.0
        self._retry_delay = RETRY_INITIAL_SECONDS
