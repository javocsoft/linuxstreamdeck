# LinuxStreamDeck marketing gallery

The downloadable [LinuxStreamDeck press kit](press-kit/README.md) complements
this gallery with the official SVG, transparent PNG icon exports, prepared
light and dark backgrounds, editorial copy, licensing and a self-contained
copy of every screenshot.

These images are reproducible marketing captures built from the current
application and its real rendering paths. They do not use generated user
interfaces, borrowed hardware mockups or features that LinuxStreamDeck does not
provide.

- `01-main-window.png` uses the current canonical application screenshot,
  including the device selector and two simultaneously active workspaces.
- `02-obs-and-live-feedback.png` shows supported OBS actions and representative
  live feedback produced by the configured-key renderer.
- `03-integrations-and-audio.png` shows real Twitch, Home Assistant, Key Light,
  web, desktop, mixer and soundboard capabilities.
- `04-built-in-games.png` renders deterministic gameplay states through all
  nine game engines and their normal render dispatcher, including Neon
  Jackpot's original transparent symbol sprites. The shipped Arcade ties them
  together with fictional Deck Sparks, permanent unlocks, per-run costs,
  one-time feature challenges and a zero-balance daily rescue; it has no
  purchases or cash-out.
- `05-animated-screensavers.png` renders eight of the eleven installed animated
  screen savers through the full-deck screen-saver renderer.
- `06-adaptive-device-layouts.png` presents multi-device operation and uses
  configured-key rendering for the Mini, Neo, MK.2, XL and Stream Deck +
  geometries, plus the real Stream Deck + LCD strip renderer. The MK.2 is
  tested on physical hardware; the other layouts and mixed-device operation
  are verified in simulation.

The dynamic numbers are representative values that the application can display,
not measurements captured from the developer's current computer. They are
included to demonstrate actual live-feedback states without exposing private
system or streaming data.

Regenerate the complete gallery from the project root with an isolated
configuration directory:

```bash
LSD_CONFIG_DIR="$(mktemp -d)" .venv/bin/python marketing/generate.py
```

Then rebuild the press kit and the archive offered by the landing page:

```bash
.venv/bin/python marketing/generate_press_kit.py
```
