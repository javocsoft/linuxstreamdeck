"""Local Steam discovery, artwork and safe URI launching.

Steam already keeps the information LinuxStreamDeck needs on disk: registered
libraries, one manifest per installed title and artwork in its local cache.
Reading those files keeps this integration offline and avoids asking for a
Steam account, Web API key or profile visibility.

Only AppIDs are stored in key configuration.  Names, library locations and
artwork are resolved again on the current computer, which is what makes an
exported key portable between native, Flatpak and Snap Steam installations.
"""

from __future__ import annotations

import io
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageFilter, ImageOps

from . import host
from .icons import RENDER_LOCK

log = logging.getLogger(__name__)

FLATPAK_ID = "com.valvesoftware.Steam"
CLIENT_NATIVE = "native"
CLIENT_FLATPAK = "flatpak"

GAME_CACHE_SECONDS = 8.0
CLIENT_CACHE_SECONDS = 15.0
LAUNCH_COOLDOWN_SECONDS = 2.0
READ_TIMEOUT_SECONDS = 4.0
MAX_VDF_BYTES = 4 * 1024 * 1024
MAX_ART_BYTES = 16 * 1024 * 1024
MAX_PROCESS_ENVIRON_BYTES = 512 * 1024
ART_SIZE = 256
RECENT_GAME_LIMIT = 50

_APPID_RE = re.compile(r"^[1-9][0-9]{0,9}$")
_TOKEN_RE = re.compile(r'//[^\r\n]*|"((?:\\.|[^"\\])*)"|([{}])')
_PROCESS_APPID_KEYS = (
    b"STEAM_COMPAT_APP_ID",
    b"SteamAppId",
    b"SteamGameId",
)

# These manifests are compatibility tools and shared runtimes, not games.  A
# manifest does not expose a dependable application type, so the names Steam
# itself gives these components are the least invasive way to keep them out of
# a game picker.  Unknown titles remain visible instead of being guessed away.
_SUPPORT_EXACT = {
    "steamworks common redistributables",
    "steam controller configs",
    "steam input configs",
    "battleye runtime",
    "easy anti-cheat runtime",
}
_SUPPORT_PREFIXES = (
    "proton ",
    "steam linux runtime",
    "steam runtime",
)

SECTION_URIS = {
    "main": "steam://open/main",
    "library": "steam://open/games",
    "store": "steam://store",
    "downloads": "steam://open/downloads",
    "friends": "steam://open/friends",
    "settings": "steam://open/settings",
    "big_picture": "steam://open/bigpicture",
}


class SteamError(RuntimeError):
    """A Steam action cannot be completed on this computer."""


@dataclass(frozen=True)
class SteamGame:
    appid: str
    name: str
    last_played: int
    library: Path
    client: str = CLIENT_NATIVE


@dataclass(frozen=True)
class _Installation:
    root: Path
    client: str


_cache_lock = threading.RLock()
_games_cache: tuple[float, tuple[SteamGame, ...]] = (0.0, ())
_clients_cache: tuple[float, dict[str, str]] = (0.0, {})
_last_launch: dict[str, float] = {}


def _decode_vdf_string(value: str) -> str:
    # Valve's files escape only the delimiter and the escape character for the
    # fields used here.  Treating \n or \u as Python escapes would alter valid
    # game names and paths.
    return value.replace('\\"', '"').replace('\\\\', '\\')


def parse_vdf(text: str) -> dict:
    """Parse the quoted KeyValues subset used by Steam's local metadata."""
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(text):
        if match.group(0).startswith("//"):
            continue
        tokens.append(
            match.group(2)
            if match.group(2) is not None
            else _decode_vdf_string(match.group(1) or "")
        )

    def obj(position: int, nested: bool) -> tuple[dict, int]:
        result: dict = {}
        while position < len(tokens):
            key = tokens[position]
            position += 1
            if key == "}":
                if nested:
                    return result, position
                raise ValueError("Unexpected closing brace in Steam metadata")
            if key == "{":
                raise ValueError("Missing key before Steam metadata object")
            if position >= len(tokens):
                raise ValueError("Missing value in Steam metadata")
            value = tokens[position]
            position += 1
            if value == "{":
                value, position = obj(position, True)
            elif value == "}":
                raise ValueError("Missing value before closing brace")
            result[key] = value
        if nested:
            raise ValueError("Unclosed object in Steam metadata")
        return result, position

    parsed, _position = obj(0, False)
    return parsed


def _field(mapping: dict, name: str, default=""):
    wanted = name.casefold()
    for key, value in mapping.items():
        if str(key).casefold() == wanted:
            return value
    return default


def valid_appid(value) -> str:
    appid = str(value or "").strip()
    return appid if _APPID_RE.fullmatch(appid) else ""


def _safe_int(value) -> int:
    try:
        return max(0, int(str(value or "0")))
    except (TypeError, ValueError, OverflowError):
        return 0


def _candidate_installations() -> tuple[_Installation, ...]:
    home = Path.home()
    entries = (
        _Installation(home / ".local/share/Steam", CLIENT_NATIVE),
        _Installation(home / ".steam/steam", CLIENT_NATIVE),
        _Installation(home / ".steam/root", CLIENT_NATIVE),
        _Installation(home / ".steam/debian-installation", CLIENT_NATIVE),
        _Installation(
            home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
            CLIENT_FLATPAK,
        ),
        _Installation(home / "snap/steam/common/.local/share/Steam", CLIENT_NATIVE),
    )
    # Symlinked native roots often name the same directory.  These candidates
    # all live below home, so resolving them does not touch registered game
    # libraries that may currently sit on an absent mount.
    result: list[_Installation] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        try:
            canonical = entry.root.resolve(strict=False)
        except OSError:
            canonical = entry.root
        key = (os.path.normpath(str(canonical)), entry.client)
        if key not in seen:
            seen.add(key)
            result.append(entry)
    return tuple(result)


def _read(path: Path, limit: int) -> bytes | None:
    try:
        with path.open("rb") as stream:
            payload = stream.read(limit + 1)
    except (OSError, ValueError):
        payload = None
    if payload is not None:
        return payload if len(payload) <= limit else None
    if not host.in_flatpak() or host.which("cat") is None:
        return None
    try:
        result = subprocess.run(
            host.argv(["cat", "--", str(path)]),
            capture_output=True,
            timeout=READ_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or len(result.stdout) > limit:
        return None
    return result.stdout


def _read_vdf(path: Path) -> dict | None:
    payload = _read(path, MAX_VDF_BYTES)
    if payload is None:
        return None
    try:
        return parse_vdf(payload.decode("utf-8", errors="replace"))
    except (TypeError, ValueError):
        log.debug("Could not parse Steam metadata at %s", path, exc_info=True)
        return None


def _manifest_paths(steamapps: Path) -> list[Path]:
    try:
        found = sorted(
            entry
            for entry in steamapps.iterdir()
            if entry.is_file()
            and entry.name.startswith("appmanifest_")
            and entry.suffix == ".acf"
        )
    except OSError:
        found = []
    if found or not host.in_flatpak() or host.which("find") is None:
        return found
    try:
        result = subprocess.run(
            host.argv([
                "find", str(steamapps), "-maxdepth", "1", "-type", "f",
                "-name", "appmanifest_*.acf", "-print0",
            ]),
            capture_output=True,
            timeout=READ_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0 or len(result.stdout) > MAX_VDF_BYTES:
        return []
    return sorted(
        Path(os.fsdecode(item))
        for item in result.stdout.split(b"\0")
        if item
    )


def _library_paths(installation: _Installation) -> list[Path]:
    roots = [installation.root]
    for filename in (
        installation.root / "steamapps/libraryfolders.vdf",
        installation.root / "config/libraryfolders.vdf",
    ):
        parsed = _read_vdf(filename)
        table = _field(parsed or {}, "libraryfolders", {})
        if not isinstance(table, dict):
            continue
        for number, value in table.items():
            if not str(number).isdigit():
                continue
            raw = _field(value, "path") if isinstance(value, dict) else value
            if isinstance(raw, str) and raw.strip():
                path = Path(os.path.expanduser(raw.strip()))
                if path.is_absolute():
                    roots.append(path)
        break

    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = os.path.normpath(str(root))
        if key not in seen:
            seen.add(key)
            unique.append(root)
    return unique


def _support_component(name: str) -> bool:
    normalized = " ".join(str(name).casefold().split())
    return normalized in _SUPPORT_EXACT or normalized.startswith(_SUPPORT_PREFIXES)


def _game_from_manifest(
    path: Path, library: Path, client: str
) -> SteamGame | None:
    parsed = _read_vdf(path)
    state = _field(parsed or {}, "AppState", {})
    if not isinstance(state, dict):
        return None
    appid = valid_appid(_field(state, "appid"))
    name = str(_field(state, "name") or "").strip()
    flags = _safe_int(_field(state, "StateFlags"))
    size = _safe_int(_field(state, "SizeOnDisk"))
    # Bit 2 is the fully-installed state.  Older manifests occasionally omit
    # flags, so an installed directory with data remains acceptable.
    installed = bool(flags & 4) or size > 0
    if not appid or not name or not installed or _support_component(name):
        return None
    return SteamGame(
        appid=appid,
        name=name,
        last_played=_safe_int(_field(state, "LastPlayed")),
        library=library,
        client=client,
    )


def _scan_games() -> tuple[SteamGame, ...]:
    games: dict[str, SteamGame] = {}
    for installation in _candidate_installations():
        for library in _library_paths(installation):
            for manifest in _manifest_paths(library / "steamapps"):
                game = _game_from_manifest(manifest, library, installation.client)
                if game is None:
                    continue
                previous = games.get(game.appid)
                # Prefer native when both clients own the same AppID, then the
                # copy with the newest play time.  The launch route follows it.
                if previous is None or (
                    previous.client != CLIENT_NATIVE
                    and game.client == CLIENT_NATIVE
                ) or (
                    previous.client == game.client
                    and game.last_played > previous.last_played
                ):
                    games[game.appid] = game
    return tuple(sorted(games.values(), key=lambda item: item.name.casefold()))


def installed_games(refresh: bool = False) -> tuple[SteamGame, ...]:
    global _games_cache
    now = time.monotonic()
    with _cache_lock:
        if (
            not refresh
            and _games_cache[0] > 0
            and now - _games_cache[0] < GAME_CACHE_SECONDS
        ):
            return _games_cache[1]
        games = _scan_games()
        _games_cache = (now, games)
        return games


def recent_games() -> tuple[SteamGame, ...]:
    return tuple(
        sorted(
            (game for game in installed_games() if game.last_played > 0),
            key=lambda item: (-item.last_played, item.name.casefold()),
        )
    )


def game(appid) -> SteamGame | None:
    wanted = valid_appid(appid)
    if not wanted:
        return None
    return next((item for item in installed_games() if item.appid == wanted), None)


def game_choices(recent: bool = False) -> list[str]:
    games = recent_games()[:RECENT_GAME_LIMIT] if recent else installed_games()
    return [item.appid for item in games]


def game_label(appid) -> str:
    found = game(appid)
    return found.name if found is not None else f"Steam AppID {appid}"


def last_played_game() -> SteamGame | None:
    recent = recent_games()
    return recent[0] if recent else None


def _process_ids(proc_root: Path) -> tuple[str, ...]:
    """PIDs whose environments can identify a running Steam title.

    A normal package sees the machine's procfs directly.  A Flatpak may see a
    private process view, so it asks the host's ``ps`` for the current user's
    PIDs and reads those environments through the same host-aware path used by
    Steam metadata.  Failure is an empty answer: automatic category detection
    is optional and must never disturb the key renderer.
    """
    if proc_root == Path("/proc") and host.in_flatpak():
        executable = host.which("ps")
        if executable is None:
            return ()
        try:
            result = subprocess.run(
                host.argv([
                    executable,
                    "-u",
                    str(os.getuid()),
                    "-o",
                    "pid=",
                ]),
                capture_output=True,
                text=True,
                timeout=READ_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ()
        if result.returncode != 0:
            return ()
        return tuple(
            value for value in (part.strip() for part in result.stdout.split())
            if value.isascii() and value.isdigit()
        )
    try:
        entries = tuple(proc_root.iterdir())
    except OSError:
        return ()
    found: list[str] = []
    for entry in entries:
        if not entry.name.isascii() or not entry.name.isdigit():
            continue
        try:
            owned = entry.stat().st_uid == os.getuid()
        except OSError:
            # Processes disappear between listing and stat constantly; one
            # short-lived PID must not blank the whole detector pass.
            continue
        if owned:
            found.append(entry.name)
    return tuple(found)


def _process_appid(payload: bytes | None) -> str:
    if not payload:
        return ""
    environment: dict[bytes, bytes] = {}
    for item in payload.split(b"\0"):
        key, separator, value = item.partition(b"=")
        if separator and key in _PROCESS_APPID_KEYS:
            environment[key] = value
    for key in _PROCESS_APPID_KEYS:
        try:
            candidate = environment.get(key, b"").decode("ascii")
        except UnicodeDecodeError:
            continue
        if appid := valid_appid(candidate):
            return appid
    return ""


def running_games(
    *,
    proc_root: Path = Path("/proc"),
    pids: tuple[str, ...] | None = None,
    games: tuple[SteamGame, ...] | None = None,
) -> tuple[SteamGame, ...]:
    """Installed Steam games represented by a live same-user process.

    Steam and Proton normally pass an AppID through the launched process
    environment.  It is a deliberately layered signal rather than a claim
    about an executable name: Proton, launchers and native binaries all look
    different, while their stable AppID maps directly onto the manifests the
    integration already indexes.  Unreadable and unknown processes are simply
    ignored.
    """
    known = {
        item.appid: item
        for item in (games if games is not None else installed_games())
    }
    if not known:
        return ()
    found: set[str] = set()
    for pid in pids if pids is not None else _process_ids(proc_root):
        appid = _process_appid(
            _read(proc_root / str(pid) / "environ", MAX_PROCESS_ENVIRON_BYTES)
        )
        if appid in known:
            found.add(appid)
    return tuple(
        sorted((known[appid] for appid in found), key=lambda item: item.name.casefold())
    )


def _cache_directory() -> Path:
    isolated = os.environ.get("LSD_CONFIG_DIR")
    if isolated:
        return Path(isolated) / "cache/steam"
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "linuxstreamdeck/steam"


def _art_source(appid: str) -> bytes | None:
    names = (
        "library_600x900.jpg",
        "library_600x900.png",
        "header.jpg",
        "library_header.jpg",
        "logo.png",
    )
    for installation in _candidate_installations():
        folder = installation.root / "appcache/librarycache" / appid
        for name in names:
            if payload := _read(folder / name, MAX_ART_BYTES):
                return payload
        # The hash-named 32 px image is Steam's application icon.  It is a
        # useful last resort when the richer library artwork was never cached.
        try:
            hashed = sorted(
                entry for entry in folder.iterdir()
                if entry.is_file()
                and re.fullmatch(r"[0-9a-fA-F]{40}\.(?:jpg|png)", entry.name)
            )
        except OSError:
            hashed = []
        for path in hashed:
            if payload := _read(path, MAX_ART_BYTES):
                return payload
    return None


def _make_square_art(payload: bytes) -> Image.Image:
    with Image.open(io.BytesIO(payload)) as source:
        source.load()
        rgba = source.convert("RGBA")
    rgb = Image.new("RGB", rgba.size, "#11151d")
    rgb.paste(rgba, mask=rgba.getchannel("A"))
    background = ImageOps.fit(
        rgb, (ART_SIZE, ART_SIZE), method=Image.Resampling.LANCZOS
    ).filter(ImageFilter.GaussianBlur(12))
    # Darkening the blurred fill keeps a portrait cover legible rather than
    # turning its side bars into the brightest part of a key.
    shade = Image.new("RGB", background.size, "#05070c")
    background = Image.blend(background, shade, 0.42)
    foreground = ImageOps.contain(
        rgba, (ART_SIZE - 16, ART_SIZE - 16), method=Image.Resampling.LANCZOS
    )
    left = (ART_SIZE - foreground.width) // 2
    top = (ART_SIZE - foreground.height) // 2
    background.paste(foreground, (left, top), foreground)
    return background


def artwork_path(appid) -> str:
    wanted = valid_appid(appid)
    if not wanted or game(wanted) is None:
        return ""
    target = _cache_directory() / f"{wanted}.png"
    with _cache_lock:
        if target.is_file():
            return str(target)
    payload = _art_source(wanted)
    if payload is None:
        return ""
    try:
        encoded = io.BytesIO()
        with RENDER_LOCK:
            image = _make_square_art(payload)
            image.save(encoded, format="PNG", optimize=True)
    except (OSError, ValueError, Image.DecompressionBombError):
        log.debug("Could not render Steam artwork for %s", wanted, exc_info=True)
        return ""
    with _cache_lock:
        if target.is_file():
            return str(target)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_suffix(".tmp")
            temporary.write_bytes(encoded.getvalue())
            temporary.replace(target)
        except OSError:
            log.debug("Could not cache Steam artwork for %s", wanted, exc_info=True)
            return ""
    return str(target)


def _clients(refresh: bool = False) -> dict[str, str]:
    global _clients_cache
    now = time.monotonic()
    with _cache_lock:
        if (
            not refresh
            and _clients_cache[0] > 0
            and now - _clients_cache[0] < CLIENT_CACHE_SECONDS
        ):
            return dict(_clients_cache[1])

    clients: dict[str, str] = {}
    if executable := host.which("steam"):
        clients[CLIENT_NATIVE] = executable
    if flatpak := host.which("flatpak"):
        try:
            result = subprocess.run(
                host.argv([flatpak, "info", FLATPAK_ID]),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=READ_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode == 0:
            clients[CLIENT_FLATPAK] = flatpak
    with _cache_lock:
        _clients_cache = (time.monotonic(), dict(clients))
    return clients


def client_available(preference: str = "") -> bool:
    clients = _clients()
    return preference in clients if preference else bool(clients)


def _command(uri: str, preference: str = "") -> list[str]:
    clients = _clients()
    chosen = preference if preference in clients else (
        CLIENT_NATIVE if CLIENT_NATIVE in clients else CLIENT_FLATPAK
    )
    executable = clients.get(chosen)
    if executable is None:
        raise SteamError("Steam is not installed")
    if chosen == CLIENT_FLATPAK:
        return [executable, "run", FLATPAK_ID, uri]
    return [executable, uri]


def launch_uri(uri: str, preference: str = "") -> bool:
    """Send one internally-built Steam URI without a shell.

    False means the same URI was already sent in the last two seconds.  A
    double press should not queue two game launches or open two detail pages.
    """
    if not uri.startswith("steam://") or any(char.isspace() for char in uri):
        raise SteamError("Invalid Steam destination")
    now = time.monotonic()
    with _cache_lock:
        previous = _last_launch.get(uri)
        if previous is not None and now - previous < LAUNCH_COOLDOWN_SECONDS:
            return False
    command = _command(uri, preference)
    try:
        subprocess.Popen(
            host.argv(command),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as error:
        raise SteamError(f"Steam could not be opened: {error}") from error
    with _cache_lock:
        _last_launch[uri] = now
    return True


def launch_game(appid) -> tuple[SteamGame, bool]:
    found = game(appid)
    if found is None:
        raise SteamError("Choose a Steam game installed on this computer")
    return found, launch_uri(f"steam://run/{found.appid}", found.client)


def open_game_details(appid) -> tuple[SteamGame, bool]:
    found = game(appid)
    if found is None:
        raise SteamError("Choose a Steam game installed on this computer")
    return found, launch_uri(
        f"steam://nav/games/details/{found.appid}", found.client
    )


def open_section(section: str) -> bool:
    uri = SECTION_URIS.get(str(section or "").strip())
    if uri is None:
        raise SteamError("Choose a Steam section")
    return launch_uri(uri)


def forget() -> None:
    """Drop discovery and launch caches.  Tests use this between fake homes."""
    global _games_cache, _clients_cache
    with _cache_lock:
        _games_cache = (0.0, ())
        _clients_cache = (0.0, {})
        _last_launch.clear()
