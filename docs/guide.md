# mc-ai-e2e guide

mc-ai-e2e gives you a private, throwaway test run: an offline-mode Paper server on 127.0.0.1 with the
plugin jars under test, and one or more players who join it. Every player is a protocol bot
(mineflayer; about 100 MB for all bots of a run). For screenshots, video, `mc`, `hover` and your
own Groovy scripts, the host has one real Minecraft client, the camera, that runs borrow in turn
(see "Pictures and video"). Nobody else can join, no account is needed, and the run is deleted
when it stops. In a project, call it through the project's wrapper (`e2e/bin/mc-ai-e2e`);
`mc-ai-e2e <command> --help` lists every flag. `R` below is a run id or the `--name` of a live run.

## Run lifecycle

```bash
mc-ai-e2e up --module <gradle path> --name <label> [--player NAME]... [--op]
```

- `up` queues for a slot, starts the server and the players, and waits until all are in the world.
  Exit 0: ready; it prints one JSON line with `run`, `evidence_dir`, `server_dir`, `ports`,
  `phase_seconds`, `memory_at_ready`. Exit 1: the run failed (a plugin did not log "Enabling", a
  ready command was rejected, a timeout); it prints the reason and the decisive log lines; still
  run `down`. Exit 75: still queued or starting after `--wait-seconds` (540): run the printed
  `wait R` command, as often as needed. Never start a second run to get ahead.
- Start-ups are serialised host-wide (`waiting for another run's start-up`); waiters for a start
  and for the camera are served in arrival order.
- Other `up` flags: `--jar <path>` and `--overlay <dir>` (repeatable), `--module` repeatable,
  `--evidence <dir>`, `--no-client` (server only, no players), `--keep` (keep the run dir after
  teardown), `--allow-plugin-errors` (only when the error is expected), `--client [--record]`
  (see "Pictures and video").
- Players: `--player NAME` (repeatable; default `e2e_tester`; 3-16 letters, digits, `_`). Players
  are not operators; `--op` ops the first.
- `status [R] [--json]`: slots, admission, the camera, and every run with state, age, idle time,
  the unit's memory (`mem=`), the server's resident (`server=`), compressed (`zswap=`) and capped
  (`cap=`) memory and the cap's state.
- `restart R`: stops the server, re-copies every jar from its source (each prints `unchanged` or
  `sha256 a → b`), starts it with world and plugin data kept; every player rejoins. Plugin errors
  after a restart leave the run `degraded`; a clean restart returns it to ready.
- `down R`: stops the run, copies the logs into the evidence dir, prints it and the peak memory.
  Always run it, on every exit path.
- Memory: once ready, the server's cold pages are compressed until it holds about 400M (the cap);
  the first command after a long idle can be 0.1-0.4 s slower. A server throttled at the cap gets
  it raised; one that stops answering gets it lifted (`state.json` `memory_cap`).
- A run with no mc-ai-e2e command against it for 20 minutes stops itself; every run stops after 120.

## Players

Every player command (`cmd`, `say`, `chat`, `expect`, `screen`, `click`, `drag`, `close`, `inv`,
`item`, `hud`, `hotbar`, `rejoin`, `run`, `look`, `entities`, `block`) takes `--as NAME`; without
it, it acts as the first player. A bot and the camera print the same output for the same state.

```bash
mc-ai-e2e player R add e2e_second [--op]      # a bot joins now; `player R remove e2e_second` lets it leave
mc-ai-e2e player R list [--json]              # name, driver (bot|client), online, op, position
mc-ai-e2e cmd R --as e2e_second sv --wait-screen 6
mc-ai-e2e do R [--as NAME] 'console minecraft:give e2e_tester stone 16' 'cmd sv --wait-screen' 'click hotbar:1' 'screen'
```

- `do` runs its steps in order through the player's driver, each under a `# <step>` line: player
  subcommands without the run and `--as`, `console <command>` and `log …`. It stops at the first
  failing step with that step's exit code. One `do` instead of one call per step. `--report NAME`
  (letters, digits, `_ . -`; first a letter or digit) also writes `NAME.junit.xml` and
  `NAME.report.json` to the evidence dir for CI: each step's status, exit code and seconds, later
  steps `skipped`; `cmd`, `say`, `console`, `run` and `mc` steps without their arguments. A report
  not written is named on stderr (exit 1 only if all steps passed).
- Menus by content: `click R --name '^Buy$' [--item ID] [--lore RX] [--screen RX]` waits (5 s) for
  exactly one stack of the menu part (never your inventory) matching all of them on that stack and
  clicks it once (mode flags as for a slot), only into that menu unchanged (else it looks again);
  several matches or none click nothing, exit 1. A sent click is never repeated.
  `expect R --name RX` etc. waits for such a stack without clicking.
- Slot aliases (`click`, `drag`, `item`, `hover`): `hotbar:1`-`hotbar:9`, `inv:0`-`inv:26` and
  `offhand` name the player's own slots, resolved against the open menu (hotbar:1 is 81 in a
  54-slot menu, 54 in a 27-slot one, inventory slot 0 with none open); `screen` and `inv` show them.
- A kicked or disconnected bot shows why in `player R list`; its commands fail naming the reason;
  `rejoin R --as NAME` brings it back.

Only the camera does `shot` (which borrows it by itself), `record`, `packets`, `reload`, `mc`,
`hover`, `item --defaults`, and the client-only recipes; for a bot they exit 1 naming `mc-ai-e2e camera R on`.

## Pictures and video

The camera is lent to one run at a time; other runs wait while you hold it, so keep leases short.

```bash
# one picture: borrow the camera, run the steps on the real client, shoot, give the player back
mc-ai-e2e shot R menu --do 'cmd sv --wait-screen 6' --do 'click 12' [--hover 16] [--as NAME]
# a sequence or a video: hold the camera around it
mc-ai-e2e camera R on [--as NAME]     # the player's bot leaves, the real client joins as that player
mc-ai-e2e record R start flow; mc-ai-e2e click R 12; mc-ai-e2e record R stop
mc-ai-e2e camera R off                # the bot takes the player back
```

- `--do` steps are player subcommands without the run and `--as`, run in order on the real
  client; a failing step aborts. They really happen on the server: use them to reach what the
  picture shows, never for side effects. Inventory, position, op status and the held slot carry
  over in a handover; an open menu does not (reopen it with a step). A step whose only effect is
  a refusal message is fine.
- `camera on` and `shot` wait for the lease (printing who holds it) and exit 75 after 540 s
  (`--wait-seconds`): run the printed command again. A lease ends with `camera off`, with the run,
  and after 120 s without a camera command (the bot takes the player back).
- A handover takes about 5 s; a camera that has been stopped (after 30 idle minutes) first starts,
  about 50 s. `camera status` shows its state (stopped, idle, parked, leased), its memory, and who
  waits.
- `up --client [--record]` holds the camera for the first player from start to `down` (and records
  `session.mp4`): it blocks every other run's pictures, so prefer `shot`.

## Packets and shaders

```bash
mc-ai-e2e camera R on
mc-ai-e2e packets R start buy [--only ContainerClick,ContainerSetContent]   # filter: part of a Mojang class name
mc-ai-e2e click R 12; mc-ai-e2e packets R stop   # <evidence>/buy.packets.log, counts and top packets
mc-ai-e2e reload R [--pack build/pack.zip]       # F3+T; --pack: your pack (dir or zip) on top
```

- A capture has every packet the camera client sends (C2S) and receives (S2C), one line each:
  `[time] [S2C] ClientboundSystemChatPacket {content:"...",overlay:false}`, Mojang names. It ends
  with `stop` or the lease; grep the file for evidence of what the server sent.
- `reload` reloads core shaders, post effects and textures in the running client (about 10 s) and
  prints the client's WARN and ERROR lines meanwhile (a shader compiler error). A pack that fails
  to load makes the client drop every pack: exit 1. Run it again after each change to the pack;
  the camera removes the pack when the lease ends, so hold the lease (`camera on`) around `shot`s
  of it. A server resource pack is reapplied by the server sending it again, not by `reload`.

## Commands

| Command | What it does |
|---|---|
| `cmd R [--op] <command> [--wait S] [--wait-screen [S]] [--expect RX [--timeout S]] [--json]` | Run a command as typed in chat; prints the chat, action bar, title and screen change it caused within S s (1.5; a later reply is not a failure: `--expect` waits for it). `--wait-screen` waits up to S s (5) for a menu instead, exit 1 if none. `--expect` waits (10 s) for a matching chat line, action bar or title and prints it; exit 1 with what arrived. `--op` ops the player for this one command |
| `say R <text> [--wait S] [--json]` | Plain chat (e.g. the answer to a chat prompt); waits for the server's echo (exit 1 without one: check `log R --grep`) |
| `expect R (--chat RX \| --screen RX \| --no-screen \| --actionbar RX \| --title RX \| --inv ID [--count N] \| --near X [Y] Z [--tolerance B] \| [--item ID] [--name RX] [--lore RX]) [--timeout S]` | Wait (5 s) for the condition, print the match; exit 1 on timeout naming what it saw last, 2 for a bad flag, id or regex. `--chat` matches lines since the last `cmd`/`say`. `--inv`: at least N (1) of the id across slots 0-35 and the offhand (`diamond` = `minecraft:diamond`). `--near`: every axis within B (1) blocks. `--item`/`--name`/`--lore`: a menu stack, as `click` selects it |
| `chat R [--limit N] [--json] [--mark] [--since-mark]` | Recent chat (20 lines), or components with colours and click/hover events; `--mark` alone only sets the mark; `--since-mark` prints what came after it |
| `screen R [--all] [--json]` | The open screen: title, slots with item, name and lore, cursor, widgets (identical items share a line; `--all` lists every slot). Exit 1 when none is open |
| `item R cursor\|held\|offhand\|slot N [--component ID]... [--defaults] [--json]` | One item's data components as `key = value` (codec JSON). `slot N`: the open menu's slot, else the inventory's (0-35, 36-39 armour, 40 offhand). `--component` filters (`= absent` is an answer, exit 0; exit 1 for an empty or unknown slot); `--defaults` (camera) adds the type's own |
| `click R <slot> [--right\|--middle\|--shift\|--double\|--drop\|--drop-stack\|--offhand\|--hotbar N] [--json]` | Click a slot of the open container; prints every changed slot, the cursor and a screen change. `click R --outside [--right]` clicks outside the window. `--item ID --name RX --lore RX [--screen RX] [--timeout S]` instead of the slot: the one matching menu stack (see Players) |
| `drag R <slot,slot,...> [--right]` | Drag the cursor stack across slots (`--right`: one item each) |
| `close R` | Close the open screen as Escape does |
| `inv R [--json]` / `hud R [--json]` / `hotbar R <1-9>` | Inventory, armour, offhand, held item / action bar, title, boss bars, sidebar, tab list, position, health, resource pack / select a hotbar slot |
| `rejoin R [--timeout S]` | Leave and join again (join and quit listeners) |
| `player R add NAME [--op] \| remove NAME \| list [--json]` | Add, remove or list bot players |
| `console R [--wait S] [--rcon\|--log] <command>` | Server console command; prints the reply, exit 1 on an error reply (with plugins the reply is read from the log) |
| `do R [--as NAME] [--report NAME] '<step>'...` | Several player steps and `console ...`/`log ...` steps in one call; stops at the first failure |
| `log R [--client] [--tail N] [--grep RX] [--mark] [--since-mark]` | Server `latest.log` (`--client`: the camera's, while the run holds it); `--mark` alone only sets the mark |
| `look R` / `entities R [--range N] [--type ID]` / `block R <x> <y> <z>` | What the crosshair hits; nearby entities (id, type, name, position, health, held items, a dropped stack); a block's state and a sign's text. `--json` for all three |
| `run R <recipe> key=value... [--json] [--timeout-ms N]` | World interaction (see Recipes) |
| `shot R <name> [--do STEP]... [--hover SLOT] [--downscale N] [--quality Q]` | Screenshot through the camera to `<evidence>/<name>.jpg` |
| `camera R on [--as NAME] \| off`, `camera status \| stop` | Borrow or return the camera; its state |
| `record R start <name> [--fps N] [--max-seconds S]` / `record R stop` | Camera video to `<evidence>/<name>.mp4` (10 fps, 300 s cap) |
| `packets R start <name> [--only NAME]` / `packets R stop` | Camera packet capture to `<evidence>/<name>.packets.log` (see "Packets and shaders") |
| `reload R [--pack PATH] [--json]` | Camera: reload resource packs and shaders, optionally with your pack on top; exit 1 when it fails to load |
| `hover R <slot>` | Camera: pointer over a menu slot so its tooltip shows |
| `mc R <tool> ['<json>'] ...` / `mc R --list` | Camera: call an mcdev client tool (`mc_block_details`, `mc_nearby_entities`, `mc_execute`, ...); `--list` names them |
| `setup` / `doctor` | Install tools, Paper, client, template (`up` does it on first use) / check the host; exit 1 on a problem |
| `selftest [--client\|--parity]` | Two bots (chat, a shared chest, restart, one picture unless the camera is off); `--client`: `up --client` (also packets, reload); `--parity`: bot and camera print the same |
| `guide [--list] [--section NAME]` | This guide |

## Recipes

`mc-ai-e2e run R [--as P] <recipe> key=value…` (values parse as int/float/bool/string). A bot prints one
line; failure exits 1 with the reason.

```bash
run R look x=6 y=-60 z=12 use=true      # block minecraft:chest at 6 -60 12 face north (3.2 m) ...; used -> screen "Chest"
run R look entity=11 use=true           # right-click an entity (ids from `entities`); attack=true hits it (reach 3)
run R place x=4 y=-61 z=15 face=up      # placed minecraft:oak_planks at 4 -60 15 against minecraft:grass_block up
run R break x=4 y=-60 z=15              # broke minecraft:oak_planks in 3005 ms (expected 3000 ms); now minecraft:air
run R use [hand=off] [hold=ms]          # used minecraft:written_book x1 (main hand) -> book opened
run R walk blocks=2 [key=down] [sprint=true] [sneak=true] [jump=true]   # or x=5.5 z=14 (exit 1 when blocked)
run R jump | sneak [on=false] | sprint [on=false] | offhand | drop [stack=true]
run R pickup [entity=ID] [range=8]      # picked up minecraft:iron_ingot x1 (entity 29) in 1721 ms
run R sign [x=4 y=-60 z=12] line1=First line2=Second   # a sign at x y z, or the editor a placed sign opened
run R anvil name='Renamed Ingot'        # in an open anvil (type text=... too)
run R book [slot=N] [hand=off]          # minecraft:written_book "Guide" by Op, 2 page(s): 1: Page one | ...
run R dialog                            # dialog multi_action "Pick one": ...; buttons: "Hi" (run_command), ...
run R button label=Greet [index=0] [in_who=Zed]  # press a dialog button (in_<key> fills an input)
run R pack [accept=false] [auto=accept|decline|ask]   # answer the last resource pack request; auto: future ones
run R key name=swapOffhand|drop|jump|shift|sprint|up|down|left|right [hold=ms]
run R wait chat=RX | screen=open|closed|RX | title=X | actionbar=RX | hudtitle=RX [timeoutMs=10000]
run R wait entity=pig [name=RX] [range=8] [absent=true] | block=8,-60,12 is='redstone_lamp[lit=true]' | slot=held|offhand|cursor|N item=ID|empty [count=N]
```

- `look` aims at the block centre or the entity's middle; `use`/`attack` act on what the crosshair
  hits, within 3 blocks: `walk` closer first (`look` prints the distance). Bots see about 3 chunks. A server dialog shows in `screen` (`body:` lines, buttons);
  `open_url`, `copy_to_clipboard` and `suggest_command` buttons only act in a client.
- A pack sent at join is answered by `auto`; `up`, `restart` and `rejoin` accept it.
- Camera only: `hover`, `key` for other bindings (`inventory`, `chat`, ...), `type` outside an anvil
  (`clear=true`, `enter=true`; signs and books), `button` on a non-dialog screen, `click`, and your
  own `.groovy` file (`run R path/to/x.groovy key=value`): Groovy 5 in the client with Mojang names,
  classes via `java.type('net.minecraft…')`, game access inside `sync { … }`, the map `P` for the
  arguments, helpers from `lib/groovy/_prelude.groovy`; print one JSON line (an `error` key or
  `"ok": false` exits 1); `--timeout-ms` (10 s, max 300000).
- Containers: the server sends contents only once opened (`run look … use=true`, then `screen`).
  In an open menu `click R <slot> --offhand` swaps with the offhand (button 40, as F does).
- Bundles take items on a left click (1.21.2+); a filled one in one step:
  `console R 'minecraft:give e2e_tester bundle[bundle_contents=[{id:"minecraft:diamond",count:3}]]'`,
  then `item R slot 36 --component bundle_contents`. Use `minecraft:` so a plugin's /give is skipped.

## Evidence

The evidence dir is `--evidence <dir>`, else `<project>/build/e2e/runs/<run>/` (outside a
project: `~/.cache/mc-ai-e2e/evidence/<run>/`). It holds `build-identity.txt` (written at `up`: git
commit, branch and dirty flag, Paper build, manifests, every jar with its sha256, source and
`build-commit`; compare the sha256 with `sha256sum build/libs/<jar>` to prove which build ran),
`<name>.jpg` per `shot`, `<name>.mp4` per `record`, `<name>.packets.log` per `packets`,
`session.mp4` for `up --record`, `<name>.junit.xml` and `<name>.report.json` per `do --report`, and after
`down` `server.log`, `players.log`, `supervisor.log` and the final `state.json`. A screenshot is
evidence only once you have opened and looked at it.

## Manifests and fixtures

`--module <gradle path>` reads `<project>/e2e/env/modules/<key>.toml`: the path without the
project's `[project] module_prefix` (`e2e/env/project.toml`), `:` replaced by `-` (with prefix
`:plugins:`, `:plugins:shop:shop-server` is `shop-shop-server.toml`). Unknown keys are
rejected.

```toml
module = ":plugins:exampleshop"
jar = "ExampleShop.jar"          # required: file name under <project>/build/libs/
plugin = "ExampleShop"           # Bukkit plugin name; up fails unless it logs that it enabled
overlay = "e2e/fixtures/<dir>"     # optional, project-relative: copied over the server root
ready_commands = ["..."]           # optional: console commands once the server is ready
sources = ["plugins/<dir>"]        # optional, project-relative: what makes the jar stale
heap = "512M"                      # optional: raise the server heap (default 448M)
memory_high = "450M"               # optional: raise the idle memory cap (default 400M; "0": none)

[[companion]]                      # optional: other jars of this project (module, jar, plugin, sources)
module = ":plugins:<path>"
jar = "<Name>.jar"

[[download]]                       # optional: third-party plugins, cached by sha256
name = "PlayerPoints"              # installed as PlayerPoints.jar; required to enable
url = "https://cdn.modrinth.com/..."
sha256 = "<64 lower-case hex digits>"
```

- mc-ai-e2e never runs Gradle. `up` refuses a jar that is missing or older than its sources and names
  the task (`<module>:shadowJar`). Without `sources`, the product directory counts
  (`plugins/shop/` for the example above).
- `heap` / `memory_high`: the largest of the run wins and only raises the default. Raise `heap` on
  an `OutOfMemoryError` or a start-up slowed by full GCs; raise `memory_high` when a capped idle
  server answers slowly.
- A paid dependency or one without a public, versioned download cannot go in a manifest: pass a
  local copy with `up --jar <path>` and never commit it.
- A config fixture is a directory laid out as the server root
  (`e2e/fixtures/<module>/plugins/<Plugin>/config.yml`). To make one: `up --name cfg --jar
  build/libs/<Plugin>.jar` without the overlay, copy the file the plugin wrote under `server_dir`
  (`status cfg --json`), change only the keys the scenario needs, save it at the same relative path
  in the fixture, `down cfg`, and point the manifest's `overlay` at it (or pass `--overlay`).

## Rules

- Only your own run: touch only the server your `up` started; never make the camera connect
  anywhere else.
- Only through the harness: never start a server, client, Xvfb or recorder by hand, never
  `camera stop` while another run may use it, never edit the mc-ai-e2e configuration or
  `~/.cache/mc-ai-e2e/`.
- Borrow the camera only for pictures and video, as briefly as possible; `camera off` before long
  bot-only work.
- Hold one run at a time and always `down` it, on every exit path, including a failed `up`. On
  exit 75 run the printed command again; never stop another run or start a second one.
- `up` and `restart` can take minutes: give the shell command a 600 s timeout.
- Trigger the behaviour under test as the player (`cmd`, `say`, `click`, `run look … use=true`);
  use the console for fixtures only (`cmd --op` for one operator step, never `console op`).
- Assert on structured output (`screen`, `chat`, `hud`, `inv`, `item`, the log), then take
  screenshots as proof. After each action group: `log R --mark` before,
  `log R --since-mark --grep 'ERROR|WARN|Exception'` after.
- Wait on conditions (`expect`, `cmd --wait-screen`, `run R wait …`), not fixed sleeps: a plugin
  menu can open seconds after its command.
