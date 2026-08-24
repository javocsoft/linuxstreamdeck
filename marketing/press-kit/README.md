# LinuxStreamDeck press kit

LinuxStreamDeck is a free and open-source GTK4 desktop application that turns
an Elgato Stream Deck into a native Linux control surface. It combines deep OBS
Studio integration with Twitch, Home Assistant, Elgato Key Lights, system and
per-application audio, live system feedback, configurable workflows, animated
screen savers and built-in games. Several Stream Decks can remain active at
once, each with its own profiles, pages, keys and display settings.

## Project facts

- **Product name:** LinuxStreamDeck (without a space)
- **Developer:** JavocSoft
- **License:** GPL-3.0-or-later
- **Website:** <https://javocsoft.github.io/linuxstreamdeck>
- **Source:** <https://github.com/javocsoft/linuxstreamdeck>
- **Platforms:** Linux
- **Interface:** GTK4 and Libadwaita

LinuxStreamDeck is an independent open-source project and is not affiliated
with or endorsed by Elgato.

## Suggested descriptions

**One line:** LinuxStreamDeck turns an Elgato Stream Deck into a powerful,
native and open-source control surface for Linux.

**Short description:** LinuxStreamDeck is a GTK4 application for configuring
and using an Elgato Stream Deck on Linux. It offers deep OBS Studio integration,
live key feedback, Twitch and Home Assistant controls, per-application audio,
portable multi-device workspaces, animated screen savers and games that run
directly on the deck. Its local Arcade uses fictional Deck Sparks to connect
Neon Jackpot, permanent game unlocks and one-time feature challenges, with no
purchases, monetary value or cash-out.

**Suggested credit:** LinuxStreamDeck by JavocSoft —
<https://javocsoft.github.io/linuxstreamdeck>

## Icon files

The icon in `icons/linuxstreamdeck-icon.svg` is the master vector copied
byte-for-byte from the application package. The transparent PNG exports are
available at 1024, 512, 256 and 128 pixels. The light and dark files are
1200-pixel square previews with the unchanged icon centred on a prepared
background.

When using the icon:

- Preserve its aspect ratio, colours and internal spacing.
- Prefer the SVG or a transparent PNG for editorial layouts.
- Use the prepared light or dark image when a complete square asset is easier.
- Do not redraw the icon or imply that Elgato endorses the project.

## Screenshots

The `screenshots/` directory contains six 1600x900 RGB images:

1. `01-main-window.png` — the current application window, device selector and
   key editor.
2. `02-obs-and-live-feedback.png` — supported OBS controls and live key states.
3. `03-integrations-and-audio.png` — Twitch, Home Assistant, Key Lights, web,
   desktop, mixer and soundboard capabilities.
4. `04-built-in-games.png` — all nine game engines rendered through the app.
5. `05-animated-screensavers.png` — eight of the eleven installed animations.
6. `06-adaptive-device-layouts.png` — simultaneous multi-device support across
   Mini, Neo, MK.2, XL and Stream Deck + layouts.

The images are reproducible presentations built from the application's real
rendering code. Dynamic values are representative supported values rather than
private live data. Only the 15-key Original / MK.2 has been tested on physical
hardware; the other device layouts are verified in simulation.
Mixed-device assignment and reconnection are also verified in simulation.

## Licensing

The application and its official icon are distributed under
GPL-3.0-or-later. The complete license text is included as `LICENSE.txt`.
Checksums for every other file are provided in `SHA256SUMS`.

The press kit is generated from canonical repository assets. To rebuild it
after updating the icon or marketing gallery, run from the project root:

```bash
.venv/bin/python marketing/generate_press_kit.py
```
