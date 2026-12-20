# Changelog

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
