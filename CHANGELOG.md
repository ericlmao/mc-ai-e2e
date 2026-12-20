# Changelog

## Unreleased

- **Packet capture.** `packets <run> start <name> [--only NAME]` / `stop` records every packet the
  camera client sends and receives, with its data and Mojang class and field names, into
  `<evidence>/<name>.packets.log`. The camera runs Fabric Packet Logger 1.2.3 by HelixCraft
  (`[tools.packet_logger]`) with Fabric API 0.141.7 (`[tools.fabric_api]`), both pinned by sha256;
  `setup` also fetches Mojang's client mappings (sha1-verified) for the names.
- **Resource reload.** `reload <run> [--pack PATH]` reloads the camera's resource packs and
  shaders as F3+T does, optionally with a pack of the run's own on top, and reports shader errors
  (exit 1 when the pack fails to load). The camera removes the pack and stops packet logging when
  a lease ends.
- `selftest --client` checks both.
- `setup` builds the server template with `[paper] template_heap` (1G): Paper's first boot remaps
  the server while it starts and ran out of the 448M run heap.
- `setup` and `up` refuse, and `doctor` reports, a cache home that is a source checkout (`.git`,
  `bin/mc-ai-e2e`, `lib/mc_ai_e2e`); setup used to write its tools into it. Upgrading: a host
  with the harness cloned at `~/.cache/mc-ai-e2e` moves that clone (for example to
  `~/mc-ai-e2e`) or sets `MC_AI_E2E_HOME` to an empty directory.
- The camera publishes its directory in `<runtime dir>/mc-ai-e2e/camera.json`; runs from another
  cache home use the running camera, with the configuration, mods and client version it was
  started with, instead of their own empty camera directory (once the running camera is one of
  this version: an older camera publishes nothing).

## 0.2.0

- First public release, under the MIT license, as `mc-ai-e2e`: the command, the Python package
  `mc_ai_e2e`, the `MC_AI_E2E_*` environment variables and the `mc-ai-e2e-camera` unit.
- `[limits] agents_cgroup` is optional; empty (the default) admits runs by `MemAvailable`.

- **Bot players.** Every player is a mineflayer bot (one Node process per run, about 100 MB for
  its bots); `--player` and `player <run> add|remove|list` give a run several accounts. Bots run
  the world recipes (`look`, `use`, `break`, `place`, `walk`, `sign`, `anvil`, `book`, `dialog`,
  `button`, `pack`, `wait`, ...) and `look`, `entities`, `block`, and print the same output as the
  real client (`selftest --parity`).
- **The shared camera.** One real client per host (unit `mc-ai-e2e-camera`) is leased to a run for
  `shot`, `record`, `mc`, `hover`, and Groovy scripts and hands the player back to its bot; it
  parks (frozen, compressed) when unused and stops after 30 idle minutes. Waiters for it and for a
  start-up are served in arrival order.
- **The low-memory server.** A 448M Serial-GC C1 heap, trimmed server threads, and an idle memory
  cap of 400M per server cgroup (cold pages compressed in zswap, reached stepwise after the join,
  raised when the server is throttled at it, lifted when it stops answering).
- `do R '<step>'...` runs several player, `console` and `log` steps in one call; `cmd --expect RX
  [--timeout S]` waits for a slow reply; slot aliases `hotbar:N`, `inv:N` and `offhand` in `click`,
  `drag`, `item` and `hover`; `player list` and player commands name an offline bot's disconnect
  reason; `entities --json` carries a dropped stack's components.
- Fixes: `log --mark` and `chat --mark` only set the mark (they printed the whole log); console and
  RCON feedback is no longer broadcast into operators' chat; `item --component` exits 0 for an
  absent component; a bot's chat mark no longer counts its own line as new.
- Resume hints after exit 75 name the project wrapper when it exports `MC_AI_E2E_ARGV0`.
- Measured on a 12 GB, 6 vCPU host: five bots-only runs (three bare, one with one large plugin, one with
  two large plugins) take 2.3 GB together after 3 idle minutes (329-656 MB each) and 0.59
  cores; the camera adds 1.36 GB while in use and 0.41 GB parked. In 0.1.0 a bare run took about
  1.9 GB, so five took about 10 GB.

## 0.1.0

- First standalone release: each run gets its own offline Paper server
  and its own real Minecraft client (DebugBridge, rendered in software on Xvfb) in one systemd user
  unit, with screenshots, video, and the command set for chat, menus, items, and the HUD.
