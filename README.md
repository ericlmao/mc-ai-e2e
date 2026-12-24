# mc-ai-e2e

`mc-ai-e2e` proves a Paper plugin change in a running server rather than only in unit tests. Each
run starts its own offline-mode Paper server on `127.0.0.1` with the freshly built jars, and the
players who join it, all in one systemd user unit per run. Every player is a protocol bot
(mineflayer; one Node process holds all bots of a run). For screenshots, video, and Groovy recipes
the host has one real Minecraft client, the camera (DebugBridge mod, rendered off-screen on a
virtual display), which runs borrow in turn: it replaces a player's bot for a picture or a
sequence and hands the player back. Other clients on the same host can join over loopback.
No Minecraft account is needed. The run directory is deleted when the run stops.

The commands are built for AI test agents: compact, line-oriented output for chat, menus, items,
and the HUD, plus screenshots, video, and logs as evidence. `mc-ai-e2e guide` prints everything an
agent needs to drive a run; `mc-ai-e2e <command> --help` is the reference for every flag.

## mc-ai-e2e and Plugwright

Both tools test Paper plugins with Mineflayer bots. Use **mc-ai-e2e** for interactive
debugging and visual checks in a real Minecraft client. Use **[Plugwright][pw]** for
repeatable JavaScript or TypeScript regression suites in CI. Use **both** when you want to
inspect the world or a player's inventory after a scripted test.

| Task | mc-ai-e2e | Plugwright |
|---|---|---|
| Run tests | Drive a live run with CLI commands or group steps with `do` | Run named specs with hooks and fixtures through Gradle |
| Choose a server | Start an isolated local Paper server with the jars under test | Run a [matrix of local and external environments][pw-env], including staging |
| Restart locally | Refresh jars, show hash changes and reconnect players | Use `server.restart()` with an optional `whileStopped` hook, then `player.rejoin()` |
| Click a menu item | Match ID, name and lore on one stack. Reject ambiguous clicks and recheck the slot before sending | Define a live locator with a predicate and click the first matching item |
| Check player state | Wait for an inventory total with `expect --inv` or a position with `expect --near` | Use polling matchers such as `toContainItem`, `toHaveLore` and `toBeNear` |
| Collect evidence | Capture screenshots, video and packets with the [camera](#the-camera). Record jar hashes and build commits | Inspect bot events, test failures and per-environment logs from matrix runs |
| Report to CI | `do --report` writes JSON and JUnit XML with a result for each step | [JSON and JUnit XML reports][pw-reports] give a result for each test in each environment |

### Using both on one server

1. Start the run with `mc-ai-e2e up` as in the [workflow](#workflow). Read `run` and
   `ports.server` from the JSON printed when the server is ready.
2. Run Plugwright on the same host in [external mode][pw-external]. Connect to `127.0.0.1`
   on `ports.server` with the run's Minecraft version. Under `accounts`, configure `pool` or
   `autoRegister` (we used `pw_%s`) so each connected bot has a distinct offline name.
   If a spec needs the console, use `ports.rcon` and pass the run's RCON password through
   a Plugwright secret reference.
3. After the bot disconnects, use its `botUsername` from Plugwright's JSON report as
   `<name>` in `mc-ai-e2e player <run> add <name>`. Inspect the saved inventory with
   `mc-ai-e2e inv <run> --as <name>`. Always finish with `mc-ai-e2e down <run>`.

We tested this workflow on Paper 1.21.11 build 133 with the [MCCitiesNetwork fork at
`60ac803`][pw-revision]. In the [example shop][pw-shop], a Plugwright bot spent one of
64 emeralds. After rejoining through mc-ai-e2e, the buyer had one diamond and 63 emeralds,
matching the server counts.

In a separate chest test, each bot shift-clicked two paper tickets into its inventory.
With the chest open, the server and mc-ai-e2e counted both tickets. Plugwright's
[`toContainItem` matcher][pw-items] counted zero until the chest closed, then two.
For this flow, close the chest before checking the player's inventory in Plugwright.

[pw]: https://github.com/MCCitiesNetwork/plugwright
[pw-revision]: https://github.com/MCCitiesNetwork/plugwright/tree/60ac803c59d56a186f00263cac59b74026bf902e
[pw-env]: https://github.com/MCCitiesNetwork/plugwright/blob/60ac803c59d56a186f00263cac59b74026bf902e/docs/environments.mdx
[pw-reports]: https://github.com/MCCitiesNetwork/plugwright/blob/60ac803c59d56a186f00263cac59b74026bf902e/docs/reports.mdx
[pw-external]: https://github.com/MCCitiesNetwork/plugwright/blob/60ac803c59d56a186f00263cac59b74026bf902e/docs/external-servers.mdx
[pw-shop]: https://github.com/MCCitiesNetwork/plugwright/blob/60ac803c59d56a186f00263cac59b74026bf902e/example_plugin/src/test/e2e/tests/shop.spec.ts
[pw-items]: https://github.com/MCCitiesNetwork/plugwright/blob/60ac803c59d56a186f00263cac59b74026bf902e/runner-package/lib/matchers.ts#L135-L163

## For AI agents

Give the agent one line in the project's `AGENTS.md` or `CLAUDE.md`:

```markdown
For in-game verification, run `e2e/bin/mc-ai-e2e guide` and follow it. Every run you start ends with `mc-ai-e2e down <run>`.
```

`mc-ai-e2e guide` prints the whole workflow, the commands and their output forms in a compact form
meant for a model's context; `mc-ai-e2e guide --list` names its sections. Agents working on the
harness itself follow [AGENTS.md](AGENTS.md).

## Install

A project normally pins a version and calls the harness through a small wrapper (see
[Adopting it in a project](#adopting-it-in-a-project)), which clones this repository on first use.
To use a checkout directly:

```bash
git clone https://github.com/ericlmao/mc-ai-e2e.git ~/mc-ai-e2e
~/mc-ai-e2e/bin/mc-ai-e2e doctor
~/mc-ai-e2e/bin/mc-ai-e2e setup
```

### Host requirements

`mc-ai-e2e doctor` checks every item and exits non-zero when one is missing. It also shows which
slots are held and whether a second slot would be admitted now.

- Linux with systemd user services (`systemd-run --user`) and cgroup v2 with the memory
  controller delegated to the user manager. Without them runs fall back to a detached supervisor
  without the per-run memory limits or the server's idle memory cap, and `doctor` reports a
  problem.
- Python 3.11 or newer (`tomllib`)
- Java 21 or newer; `setup` also enforces the minimum PaperMC publishes for the Minecraft version (25
  for 26.4) and `paper.min_java`
- Xvfb
- Mesa's llvmpipe software renderer (the swrast or gallium driver)
- Node 20 or newer, for the bot host (`lib/players/`) and the mcdev MCP client that talks to
  DebugBridge
- A cache directory on disk, not under `/tmp` or `/dev/shm`, and not a git checkout (keep the
  harness clone elsewhere, such as `~/mc-ai-e2e`)

The first `mc-ai-e2e setup` (or the first `up`) downloads the pinned tools into `~/.cache/mc-ai-e2e/`
(or `$MC_AI_E2E_HOME`): PortableMC, ffmpeg, the camera's mods (DebugBridge, Fabric API, and
Fabric Packet Logger), the mcdev npm packages, the Minecraft client with Mojang's client mappings
(sha1 from the version manifest), and the Paper build, then builds the server template. Every
download with a `sha256` in `env/base.toml` is verified. Later runs need no network except for a module's own
third-party downloads, which are cached by hash after the first use.

## Adopting it in a project

The harness resolves everything project-specific against the *project root*: the environment
variable `MC_AI_E2E_PROJECT`, else the global option `--project <dir>` (before the subcommand), else
`git rev-parse --show-toplevel` of the current directory. Project-relative are the module
manifests, overlays and fixtures, the jars under `build/libs/`, the default evidence directory
`build/e2e/runs/<run>/`, the git commit recorded in `build-identity.txt`, and the staleness check.
`setup`, `doctor`, `status`, `down`, `gc`, `selftest`, and `guide` work from any directory.

A project adds:

```
e2e/bin/mc-ai-e2e          wrapper: clones the pinned ref of this repository and runs it
e2e/mc-ai-e2e.ref          the pinned git ref: a tag such as v0.1.0, a branch, or a commit
e2e/env/project.toml    optional configuration layer, e.g. [project] module_prefix
e2e/env/modules/*.toml  one manifest per Gradle module that can be tested
e2e/fixtures/<module>/  config overlays, laid out as the server root
```

A typical wrapper resolves the project root from its own
location, runs `$MC_AI_E2E_DEV/bin/mc-ai-e2e` when `MC_AI_E2E_DEV` names a local checkout, and otherwise
clones the pinned ref once into `${MC_AI_E2E_INSTALL:-~/.local/share/mc-ai-e2e}/<ref>/` (a clone beside
it, then a rename, so concurrent starts never see a half clone). A tag or commit directory is
never updated; a branch ref is fetched at most once an hour. It then runs the tool with
`MC_AI_E2E_PROJECT` set. Raise the version by changing `e2e/mc-ai-e2e.ref`. The wrapper should also
`export MC_AI_E2E_ARGV0="$0"`: the commands mc-ai-e2e prints to resume a wait (`wait`, `camera on`,
`shot` after exit 75) then name the wrapper the caller used instead of the installed copy.

Set `[project] module_prefix` in `e2e/env/project.toml` when the project's Gradle paths share a
prefix that manifest names should leave out (for example `":plugins:"`).

## Workflow

1. Build the jar. `mc-ai-e2e` never runs Gradle, and refuses a jar that is missing or older than its
   sources:
   ```bash
   ./gradlew :plugins:exampleshop:shadowJar
   ```
2. Start a run. It waits for a slot, starts the server and the players, and prints one JSON object
   once they are in the world; keep its `run` value (pictures come from `shot`, see [The camera](#the-camera)):
   ```bash
   e2e/bin/mc-ai-e2e up --module :plugins:exampleshop --name buy-flow \
     --evidence build/e2e/exampleshop/buy-flow/$(date +%Y%m%d-%H%M%S)
   ```
3. Drive it as the player and read the result:
   ```bash
   e2e/bin/mc-ai-e2e cmd <run> /shop
   e2e/bin/mc-ai-e2e screen <run>
   e2e/bin/mc-ai-e2e click <run> 13
   e2e/bin/mc-ai-e2e expect <run> --chat 'Purchased'
   e2e/bin/mc-ai-e2e log <run> --grep 'ERROR|WARN|Exception'
   ```
4. Stop it. `down` prints the evidence directory and the peak memory:
   ```bash
   e2e/bin/mc-ai-e2e down <run>
   ```

## Players

A run has one player, `e2e_tester`, unless `--player` names others (repeatable). Players are
offline-mode names (3-16 letters, digits, `_`), not operators unless `--op` (the first player);
`mc-ai-e2e cmd <run> --op …` runs a single step as an operator. `mc-ai-e2e player <run> add <name>
[--op]`, `remove <name>`, and `list` change and show the players of a live run. Every player
command takes `--as <name>` and acts as the first player without it.

Each player has a driver: `bot` (the run's bot host, `lib/players/bot-host.mjs`, over
`players.sock` in the run directory) or `client` (the camera while the run holds its lease, through
the camera's MCP bridge and the Groovy scripts in `lib/groovy/`). Both drivers return the same structures,
normalised in `lib/mc_ai_e2e/normalize.py` (text components, registry names, item components in
their codec JSON form, angles in Minecraft's convention), and one renderer prints them, so
`screen`, `inv`, `item`, `chat`, `hud`, and `cmd` print the same text for either; `selftest
--parity` checks that. `record`, `mc`, `hover`, `item --defaults`, and the client-only recipes
(your own `.groovy` files, `type` outside an anvil, `key` for other bindings) need the camera
(`camera <run> on`) and exit 1 with that hint otherwise; `shot` borrows it by itself; every other
recipe of `run` works on a bot. mineflayer and its dependencies are pinned in
`lib/players/package.json` and `package-lock.json` and installed by `setup` into
`<cache>/players/<lock hash>/`.

The world is flat, at fixed noon, with clear weather and no monsters. Set up the starting state
through `mc-ai-e2e console` (`minecraft:give` where a plugin replaces `/give`). The recipes for world
interaction, movement, signs, books, dialogs, resource packs, and waits are in
`mc-ai-e2e guide --section recipes`.

## Commands

| Command | What it does |
|---|---|
| `setup [--refresh]` | Install the tools, Paper, the client, and the server template |
| `doctor` | Check host prerequisites, the cache, and slot state |
| `up` | Start a run and wait until it is ready (`--module`, `--jar`, `--overlay`, `--evidence`, `--name`, `--player` (repeatable), `--op`, `--client` (the camera for the first player until `down`), `--record` (with `--client`), `--no-client` (server only), `--keep`, `--allow-plugin-errors`, `--wait-seconds`) |
| `wait <run>` | Resume waiting for a run that is still queued or starting |
| `status [run] [--json]` | Slots and runs, with age, idle time, the run unit's memory, and the server's resident, compressed, and capped memory |
| `console <run> <command>` | Run a server console command and print its reply; exits 1 on an error reply. A bare run uses RCON; a run with plugins writes to the console and reads the reply from the server log, because plugin commands answer after RCON has replied (`--rcon`, `--log`, `--wait`) |
| `log <run>` | Read the server `latest.log`, or the camera's with `--client` while the run has it (`--since-mark`, `--grep`, `--tail`; `--mark` alone only sets the mark and prints `mark set`) |
| `do <run> [--as NAME] [--report NAME] '<step>'…` | Several steps in one call: player subcommands without the run and `--as`, `console <command>`, and `log …`, in order, each under a `# <step>` line; stops at the first failing step with its exit code. `--report NAME` also writes `NAME.junit.xml` (JUnit) and `NAME.report.json` into the evidence directory: per step its status (`passed`, `failed`, `skipped` for the steps after a failure), exit code and seconds. Output and exit codes are unchanged. Steps are named by their parsed subcommand and arguments, except `cmd`, `say`, `console`, `run` and `mc`, whose arguments (which can hold passwords) are left out; step output is not recorded. An interrupted `do` still writes its report. `NAME` starts with a letter or digit, then letters, digits, `_ . -` (at most 64, no path); an invalid one exits 2 before any step runs. A report that cannot be written is named on stderr and exits 1 only when every step passed (a failing step keeps its exit code) |
| `player <run> add\|remove <name>` / `list` | Add a bot player (`--op`), let one leave, or list name, driver, online, operator, position, and an offline bot's disconnect reason and age |
| `cmd <run> [--op] <command>` | Run a command as the player and print the chat, action bar, title, or menu it caused; `--wait-screen [S]` waits for a menu to open; `--expect <regex> [--timeout S]` (10 s) waits for a matching chat line, action bar, or title (exit 1 on timeout, naming what arrived); `--op` ops the player for that one command and deops it again (an operator stays one) |
| `say <run> <text>` | Type plain chat as the player and print what it caused |
| `expect <run> --chat\|--screen\|--actionbar\|--title <regex>` / `--no-screen` | Wait (`--timeout`, 5 s) for the condition and print what matched; exit 1 on timeout, naming what it waited for and what it saw last; exit 2 for a bad flag combination, item id, regex, or a timeout that is negative or not finite |
| `expect <run> --inv <id> [--count N]` | Wait for at least N (1) of an item across the inventory's stacks (slots 0-35 and the offhand; the held item is one of them, armour is not counted); `diamond` means `minecraft:diamond`. The bot recipe `run <run> wait slot=…` checks one slot instead |
| `expect <run> [--item <id>] [--name <regex>] [--lore <regex>] [--screen <regex>]` | Wait for a stack in the menu part of the open screen (not the player's own inventory) with that id, a matching name and a matching lore line, all on the same stack; `--screen` also requires the title. Prints every matching slot |
| `expect <run> --near X Y Z\|X Z [--tolerance B]` | Wait until the player is within B (1, any finite number >= 0) blocks of the point on every axis; with X Z the height is ignored |
| `chat <run>` | Recent chat of the player, plain or `--json` (bots keep 1000 lines, the client 100) |
| `screen <run>` | The open screen: title, slots with name and lore, cursor, widgets. Slots holding an identical item share one line with a slot range (`0-2,9-11 minecraft:paper x1 "Season Access"`), filler panes show `(no name)`; `--all` and `--json` list every slot |
| `item <run> cursor\|held\|offhand\|slot N` | One item: id, count, name, lore, and its data components as `key = value` with the value in the codec's JSON form (`--component <id>` for one, or `absent`, exit 0 when absent and 1 for a slot without an item; `--defaults` with a real client; `--json`). A slot is the open menu's, else the player inventory's; `hotbar:1-9`, `inv:0-26` and `offhand` name player-inventory slots in either case (also in `click`, `drag`, `hover`) |
| `click <run> <slot>` | Click a slot of the open container and print what changed |
| `click <run> [--item <id>] [--name <regex>] [--lore <regex>] [--screen <regex>] [--timeout S]` | Click by item: wait (5 s) until exactly one stack of the menu part (never the player's own inventory) matches, print `clicked <slot>: <item>` and what changed. The mode flags (`--right`, `--shift`, `--hotbar N`, …) and `--json` (with a `selected` key) work as for a slot. Several matches or a timeout click nothing and exit 1. The click is sent only into the menu it was selected in, unchanged (same window, title, menu size and contents; any slot update counts) with the slot, one of the menu's own, holding the selected stack; otherwise nothing is sent and it selects again until the timeout. `--timeout 0` looks once; a later look never clicks after the deadline, and a sent click (or one whose fate is unknown) is never repeated. A run whose bot host predates this refuses it: start a new run |
| `drag <run> <slot,slot,…>` | Drag the cursor stack across slots |
| `close <run>` | Close the open screen as Escape does |
| `inv <run>` | Inventory, armour, offhand, and held item |
| `hud <run>` | Action bar, title, boss bars, sidebar, tab list, and player status |
| `hotbar <run> <1-9>` | Select a hotbar slot |
| `rejoin <run>` | Leave the server and join the run's own server again; prints the time taken |
| `camera <run> on [--as NAME]` / `off`, `camera status` / `stop` | Borrow or return the camera for a player; the camera's state ([The camera](#the-camera)) |
| `shot <run> <name> [--do STEP]… [--hover SLOT]` | Screenshot through the camera into the evidence directory; a bot player is handed to the camera for it and back, after the `--do` player subcommands ran on the real client (navigation only: they really happen) |
| `run <run> <recipe> key=value… [--json]` | World interaction: a bot runs the bot host's recipe (`lib/mc_ai_e2e/recipes.py`, one line of output); the real client a Groovy script from `lib/groovy/` or a path |
| `look <run>` / `entities <run> [--range N] [--type ID]` / `block <run> <x> <y> <z>` | Bots: crosshair target, nearby entities, a block's state and sign text (`--json`) |
| `hover <run> <slot>` | Camera: hover a slot of the open menu so its tooltip shows |
| `mc <run> <tool> '<json>'` | Camera: call any mcdev client tool directly (`--list` names them) |
| `record <run> start <name>` / `stop` | Camera: record its display into the evidence directory |
| `packets <run> start <name> [--only NAME]…` / `stop` | Camera: capture every packet the client sends and receives, with its data, into `<name>.packets.log` ([Packets and resource reload](#packets-and-resource-reload)) |
| `reload <run> [--pack PATH] [--json]` | Camera: reload resource packs and shaders as F3+T does, optionally with a pack of the run's own on top; prints shader and pack errors, exit 1 when the pack fails to load |
| `restart <run>` | Restart the server with re-copied jars, keeping world and plugin data; every player rejoins |
| `down <run>` / `down --all` | Stop a run and wait for teardown; prints the peak memory of the run unit and of the server |
| `gc` | Remove run directories whose unit is gone |
| `selftest [--client\|--parity]` | A bare run with two bots: commands and each other's chat, a chest both see change, restart, one `shot --do` through the camera (skipped when the camera is off or pinned for another version). `--client` (`up --client`): console, client chat, screenshot, recording, packet capture, resource reload with a pack, restart. `--parity`: the same chest, inventory, and items through a bot and the real client must print identical `--json` |
| `guide [--list] [--section NAME]` | Print the agent guide (`docs/guide.md`) or one section of it |

Global options: `--project <dir>` and `--version`.

## Manifests and fixtures

`--module <gradle path>` reads `<project>/e2e/env/modules/<key>.toml`, where `<key>` is the Gradle
path without the project's `module_prefix` and with `:` replaced by `-` (with prefix `:plugins:`,
`:plugins:shop:shop-server` is `shop-shop-server.toml`). `up` fails unless every
plugin the manifest names, and every installed jar's declared plugin, logs that it enabled.

```toml
module = ":plugins:exampleshop"
jar = "ExampleShop.jar"          # required: file name under <project>/build/libs/
plugin = "ExampleShop"           # Bukkit plugin name
overlay = "e2e/fixtures/<dir>"     # optional: copied over the server root before it starts
ready_commands = ["..."]           # optional: console commands once the server is ready
sources = ["plugins/<dir>"]        # optional: paths whose changes make the jar stale
heap = "512M"                      # optional: raise the server's [paper] heap
memory_high = "450M"               # optional: raise the server's idle memory cap ("0": no cap)

[[companion]]                      # optional: other jars built from this project
module = ":plugins:<path>"
jar = "<Name>.jar"
plugin = "<Name>"
sources = ["..."]                  # optional

[[download]]                       # optional: third-party plugins
name = "PlayerPoints"              # installed as PlayerPoints.jar
url = "https://cdn.modrinth.com/..."
sha256 = "<64 lower-case hex digits>"   # required
```

Unknown keys are rejected. Every download is pinned by its `sha256` in the manifest, served over
HTTPS, and cached in `~/.cache/mc-ai-e2e/plugins/<sha256>.jar`. Paths (`overlay`, `sources`) are
relative to the project root.

A jar is stale when a file under its sources is newer than the jar. Without `sources`, the sources
are the product directory: the `module_prefix`'s directory plus the first path segment after it
(`plugins/shop/` for `:plugins:shop:shop-server`), so a change in a shaded sibling module
also marks the jar stale. A source that does not exist is ignored. The error names the Gradle task
to run (`<module>:shadowJar`).

`heap` and `memory_high` raise the configured `[paper]` values for runs with that module; with
several modules the largest value wins (a cap of `"0"` counts as unlimited), and a manifest never
lowers the configuration. `up` prints the effective values (`server heap 448M, idle memory cap
400M`). Most plugins need neither: the defaults were measured with two large plugins.
Set `heap` when a plugin's live set is larger (an `OutOfMemoryError` in the server log, or full GC
pauses that make start-up slow), and `memory_high` when a capped idle server answers slowly or
the cap is lifted (see [Memory](#memory)).

Config fixtures live in `e2e/fixtures/<module>/`, laid out as the server root, for example
`plugins/ExamplePlugin/features/test-env.yml`. `mc-ai-e2e guide --section manifests-and-fixtures` shows
how to build one from the defaults a plugin writes.

A required dependency that is paid or has no public, versioned download cannot go in a manifest.
Pass a copy you hold locally with `up --jar <path>` for a manual run, and never commit the jar.

## Evidence

The evidence directory is `--evidence`, or `<project>/build/e2e/runs/<run>/` by default
(`~/.cache/mc-ai-e2e/evidence/<run>/` when there is no project). It holds:

- `build-identity.txt`, written when the run is created: the project's git commit, branch, and
  dirty flag, the Paper build, the manifests used, and every installed jar with its sha256,
  source, and `build-commit` (the `Build-Commit` attribute of the jar's manifest, the commit
  the jar was built from). Compare it with `sha256sum build/libs/<jar>` to prove which build was
  tested.
- `<name>.jpg` for each `mc-ai-e2e shot`, at the client's 854x480 resolution (never kept in the
  camera's own directories).
- `<name>.mp4` for each `mc-ai-e2e record` (10 fps, at most 300 s by default), and `session.mp4` for
  a whole run started with `up --record` (5 fps).
- `<name>.packets.log` for each `mc-ai-e2e packets` capture: one line per packet,
  `[time] [S2C|C2S] <Mojang class name> {fields}`.
- Added at teardown: `server.log`, `players.log`, `supervisor.log`, and the
  final `state.json` with timings, stop reason, and peak memory.

## Configuration

Every tunable lives in `env/base.toml`. Two layers are merged over it table by table, so each
names only what it changes:

1. the project's `e2e/env/project.toml`, when it exists;
2. the host's `~/.config/mc-ai-e2e/config.toml`, or the file named by `MC_AI_E2E_CONFIG`.

```toml
[limits]
slots = 1
```

A run snapshots the merged configuration when it is created, so an edit never changes a running
one. Download seeds (`seed` keys under `[tools.*]`) name local files and belong in the host file.

## Capacity and limits

Each run holds one slot. Slot 0 is always usable; a further slot is admitted only while the
agents' memory cgroup has headroom: its non-file memory plus the starting run's reserve
(`run_reserve_mb`) must stay at or below its `memory.high` minus `margin_mb`. `up` queues until a
slot is free and admitted. Slots are per host and shared by every project. Slot i uses server port
25600+i and RCON port 25700+i; the camera uses DebugBridge port `camera.bridge_port` (9886).

A booting server briefly needs about twice its idle memory, until its idle cap applies. At most
`concurrent_starts` runs (1) may be between server launch and cap applied at once, host-wide
(`<runtime dir>/mc-ai-e2e/start.<i>.lock`); `up` prints `waiting for another run's start-up` while it
waits, and a `restart` waits the same way. Waiters for a start lock and for the camera lease are
served in arrival order: each registers in `start-waiters/` or `camera-waiters/` under the runtime
directory and only the earliest live one tries the lock. Slots themselves have no order.

| Setting in `[limits]` | Default | Meaning |
|---|---|---|
| `slots` | 6 | Concurrent runs |
| `concurrent_starts` | 1 | Runs booting a server at once |
| `run_memory_high` / `run_memory_max` | 1400M / 1600M | Memory throttle and hard cap of a run's unit |
| `run_reserve_mb` / `margin_mb` | 1000 / 768 | Admission rule for a further slot |
| `cpu_weight` | 50 | CPU share of a run's unit |
| `idle_timeout_minutes` | 20 | A run with no `mc-ai-e2e` command against it for this long stops itself |
| `max_lifetime_minutes` | 120 | A run stops after this long regardless |

`[players]` sets the bot host: `node_heap_mb` (96; at 48 V8 collected without end at 2 cores
with one bot, at 96 one bot idles at 0.05 cores and four at 0.10, at the same 140-150 MB resident),
`view_distance` (2), `chat_lines` (1000), `spawn_timeout` (60 s).

Measured on a 12 GB, 6 vCPU host shared with other agents (version 0.2.0): five bots-only runs,
one bot each, started at once, then 3 idle minutes. Start-ups are serialised (each holds the start
lock from launch until its cap is set), so the first run was ready after 47 s and the fifth after
437 s.

| Run | Unit `memory.current` | Unit peak | Server resident | Compressed (holding) | Bot host resident |
|---|---|---|---|---|---|
| bare (3 runs) | 329-425 MB | 937-968 MB | 204-312 MB | 59-88 MB (308-428 MB) | 94-108 MB |
| one large plugin | 472 MB | 1115 MB | 340 MB | 86 MB (408 MB) | 102 MB |
| two large plugins | 656 MB | 1140 MB | 520 MB | 73 MB (326 MB) | 113 MB |
| **all five** | **2294 MB** | | 1673 MB | 376 MB | 523 MB |

The five units used 0.59 cores together over 60 s (0.10-0.13 each), and `cmd <run> help` answered
in 0.55-0.68 s in each (the whole CLI call). For comparison, 0.1.0 gave every run its own real
client: a bare run used about 1.9 GB, so five took about 10 GB. The camera adds about 1.4 GB while
in use and about 0.4 GB parked (see below).

## The camera

The host has one real client, the camera: the systemd user unit `mc-ai-e2e-camera`, which no run
owns. It holds Xvfb, the client (Fabric with DebugBridge on port `camera.bridge_port`, Fabric API
and Fabric Packet Logger; game dir
`<cache>/camera/client/`) and its persistent MCP bridge, all in the unit's `client` cgroup leaf,
and a small supervisor (`mc-ai-e2e _camera`, log `<cache>/camera/camera.log`, state
`<cache>/camera/state.json`, control socket `camera.sock`). `<cache>` is the cache home of the
process that started the camera: the camera names its directory in `<runtime dir>/mc-ai-e2e/camera.json`,
and runs from another cache home (`MC_AI_E2E_HOME`) use that camera, as it was configured by its
starter, instead of looking in their own.

- **Lease.** A run borrows the camera through a host-wide lease: an flock on
  `<runtime dir>/mc-ai-e2e/camera.lease.lock`, held by the run's own supervisor and naming the run,
  player and server port. `camera <run> on [--as NAME]` waits for it (printing the holder; exit
  75 after `camera.lease_wait_seconds`), starts the camera when it is stopped (after the same memory
  admission as a slot, with `camera.reserve_mb`) or wakes it when parked, disconnects the player's
  bot, joins the run's server from the client under the player's name, clears what a join leaves
  on screen (the "Chat messages can't be verified" toast, titles, chat), waits until the world shows
  with no screen open and the command tree has arrived, and switches the player's driver to
  `client`. `camera <run> off` reverses it. `shot` does both around one picture.
- **Names.** The client's offline name is switched at runtime before a join (the `User` object is
  replaced through reflection; the join then checks the name and offline UUID the server gave the
  client). Should that check fail, the client is relaunched under the new name (a cold start).
- **Ends by itself.** The lease ends with the run (the lock is the supervisor's file descriptor,
  so a stopped or killed run frees it), after `camera.lease_idle_seconds` without a client command
  from the holder (the bot takes the player back; the next client-only command says why), and when
  the camera's client restarts or the camera unit stops. The camera itself drops the connection
  as soon as the holder no longer holds the lease, and joins only the holder's port (the bridge
  reads it from `<cache>/camera/allow.json` at every `mc_join_server`).
- **Not owned by a run.** A run going down never stops the camera; the camera restarts its client
  when it dies. Screenshots and recordings land in the requesting run's evidence directory; the
  recording runs in the run's unit and grabs the camera's display.
- **Parking.** Without a lease the camera is parked after `camera.park_after_seconds`: its `client`
  leaf is frozen (`cgroup.freeze`; it is connected to no server, so nothing times out), its memory
  is reclaimed into zswap in steps down to `camera.park_memory_high`, writeback to disk off, and
  `memory.high` holds it there. A lease thaws it; a park in progress gives way to a lease. After
  `camera.stop_after_seconds` without a lease the unit stops.
- **Cost** (6 vCPU / 12 GB host, measured with five runs up): idle or leased about 1.36 GB
  resident; parked about 406 MB (156 MB still resident plus 250 MB compressed in zswap, holding
  about 1 GB raw), parked in about 27 s. From `camera on` to a usable client: about 4-5 s idle,
  about 50 s stopped (a 40 s cold start plus the join). `shot --do` with one step: about 6.5 s
  from another run's lease, 54 s from stopped. `status` shows this footprint as
  `mem=406MB(resident 156MB + compressed 250MB holding 1014MB)`.
- `mc-ai-e2e status` and `camera status [--json]` show the camera: stopped, starting, idle, parked or
  leased (to which run and player, for how long), its memory, and the runs waiting.
  `camera stop` stops the unit (refused while leased without `--force`).
- `up --client` holds the lease for the run's first player from start to `down` and never lets it
  expire; `--record` records the camera for that time. Every other run's pictures wait meanwhile.

| Setting in `[camera]` | Default | Meaning |
|---|---|---|
| `bridge_port` | 9886 | The camera's DebugBridge port (the mod binds 9876-9886) |
| `memory_high` / `memory_max` | 1800M / 2000M | Memory throttle and hard cap of the camera unit |
| `reserve_mb` / `unpark_reserve_mb` | 1300 / 900 | Admission headroom for a cold start / for waking a parked camera |
| `lease_idle_seconds` | 120 | A lease ends after this long without a client command (0: never) |
| `lease_wait_seconds` | 540 | `camera on` and `shot` wait this long for the lease, then exit 75 |
| `park_after_seconds` | 60 | Park an unleased camera after this long (0: never) |
| `stop_after_seconds` | 1800 | Stop an unleased camera after this long (0: never) |
| `park_memory_high` / `park_reclaim_step_mb` | 64M / 64 | Parking target and reclaim step |

The camera's client throttles itself: most of its idle CPU is drawing frames in software (llvmpipe), so the client
throttles itself: after `client.idle_after_seconds` (15) without a client command its frame limit
drops to `client.idle_fps` (2), and the next command, and any recording, restores `client.fps`
(10) first. A screenshot taken right after an idle spell waits for a fresh frame. The client keeps
20 ticks per second at 2 fps, so the server never times it out. Both JVMs run with
`MALLOC_ARENA_MAX=2` and a dynamic Class Data Sharing archive kept in `<cache>/cds/` (written when
the first run with a new Paper build or client version stops), and the server runs C1 only
(`-XX:TieredStopAtLevel=1`).

### Packets and resource reload

- **Packet capture.** The camera runs [Fabric Packet Logger](https://modrinth.com/mod/fabric-packet-logger)
  by HelixCraft (pinned in `[tools.packet_logger]`, with Fabric API in `[tools.fabric_api]`; the
  jar and Modrinth state MIT, its repository GPL-3.0 since July 2026: it is downloaded at setup,
  never redistributed or copied). Its logging is off (`config/packet-logger-config.json`).
  `packets <run> start <name>` turns it on in the running client through DebugBridge
  (`lib/groovy/packets.groovy`) for every packet in both directions; `packets <run> stop`, and
  the end of the lease, turn it off and collect its files (one per join, so a rejoin or a
  `restart` continues the same capture) into `<evidence>/<name>.packets.log`. The harness drops
  the logger's own (Yarn) packet names, so every class and field arrives as its intermediary name
  and is written as its Mojang name, from the installed intermediary jar and Mojang's client
  mappings (`<cache>/mappings/`; without them the names stay `class_N`). `--only NAME`
  (repeatable or comma-separated) keeps the packets whose Mojang name contains NAME. `stop`
  prints the counts per direction and the most frequent packets.
- **Resource reload.** `reload <run>` reloads the client's resource packs as F3+T does: core
  shaders, post effects, textures, models. `--pack PATH` (a directory or zip with `pack.mcmeta`)
  copies the pack to `<cache>/camera/client/resourcepacks/mc-ai-e2e-<run>` and selects it on top
  first; run it again after each change. It prints the time, the selected packs, the client's
  pack format, and the WARN and ERROR lines the client logged meanwhile (a shader's compiler
  error, for one). A pack that fails to load makes the client drop every pack, as vanilla does:
  `reload` then exits 1. The camera removes the run's pack (and reloads) when the lease ends, and
  turns packet logging off, so the next lease starts clean.

## Memory

The server is tuned to run in little memory, and every setting below lives in `env/base.toml`
with the measurement behind it.

- **Heap.** `[paper] heap = "448M"` with `-Xms64M`, `-XX:+UseSerialGC`, C1 only, a fixed 32 MB
  young generation (`-Xmn32m`), and `-XX:MetaspaceSize=192m`. The heap grows only as far as it is
  used. Measured need: 320M bare, 384M with one large plugin, 448M with two large plugins;
  256M fails while Paper loads its mappings. Only the template boot in `setup` uses
  `[paper] template_heap` (1G): Paper's first boot remaps the server while it starts, and 448M
  runs out of heap there. The small young generation is what makes a small
  heap work: with the default ratio the old generation is smaller than a big plugin's live set,
  and start-up thrashes in full GCs (36 s became 94 to 173 s).
- **Server files.** `[server_files."<path>"]` tables set dotted YAML keys in each run's copy of a
  server file, before the overlays are copied: one chunk worker and I/O thread, one idle chat thread (the chat executor may grow: capped at one it drops chat),
  one Netty thread, a region file cache of 16, and no spark. A key that the file no longer has is
  named in `supervisor.log`. `server.properties` also turns off compression on the loopback
  connection (`network-compression-threshold=-1`).
- **Idle cap.** The run unit is delegated, so the supervisor gives the server a cgroup of its own
  inside the unit, with zswap writeback off. Once the server is ready and the player has joined,
  and again after each `restart`, the supervisor waits `memory_cap_settle_s` (8), reclaims the
  server's cold pages in steps of `memory_reclaim_step_mb` (32) with `memory_reclaim_pause_s`
  (0.5) between them, down to `memory_cap_headroom_mb` (64) below `[paper] memory_high` (400M),
  stopping when a step frees less than a quarter of its size, and then sets `memory.high` to
  the cap, so the kernel keeps them compressed in RAM (about 4 to 5 times smaller). The
  cap is lifted before the server stops. Applying it from boot or in one jump stalls the server,
  which is why it is stepwise and late. Measured with one large plugin: 450M and 350M keep the server
  responsive (average tick 4 to 10 ms, commands 0.1 to 0.4 s slower after a long idle), 280M is
  the floor, 220M thrashes. `memory_high = ""` or `"0"` turns it off.
  Measured on 9 runs (6 bare, 3 with one large plugin; GC log on, five at once): the cap was set 22-35 s
  after ready; the worst tick from ready + 3 s until 60 s after the cap was 109-874 ms (the worst
  ones during the reclaim steps), with no GC pause over 200 ms. The slowest ticks of a run, 0.7 to
  1.4 s, come before that: a full GC when the heap first grows past about 350 MB during the join.
- **Guard.** A cap can still be too tight for a later allocation burst: with two large
  plugins at 400M, the AFK kick 5 minutes after the join (the plugin kicks idle players)
  froze the whole JVM for 57 s, throttled at `memory.high`. While capped, a guard thread reads the
  server cgroup's `memory.pressure` and `memory.events` every 0.2 s; when all of the server's
  tasks stalled on memory for `memory_cap_guard_stall_ms` (250) within
  `memory_cap_guard_window_s` (1) while its usage went over the cap, it raises the cap by
  `memory_cap_guard_step_mb` (64) above the usage and logs `memory cap raised to …`.
- **Safety.** While capped, the supervisor runs a console command over RCON every 30 s; two
  timeouts (10 s) in a row lift the cap for the rest of the run, log it, and set `memory_cap` to
  `lifted` in `state.json`. Without a delegated systemd unit (`MC_AI_E2E_NO_SYSTEMD=1`, or no memory
  controller) the server runs as before, uncapped, and `supervisor.log` says so once.

`status` shows, per run, the unit's `memory.current` (`mem=`), the server's resident set
(`server=`), its compressed zswap pool and what it holds uncompressed (`zswap=40MB(180MB raw)`),
the cap in force (`cap=`), and the cap's state: `pending`, `reclaiming`, `capped`, `released`
(lifted for a stop or restart), `lifted` (unresponsive), `off`, or `unavailable`. `--json` has the
same as `memory_current_mb`, `server_rss_mb`, `server_cgroup_mb`, `server_zswap_mb`,
`server_zswapped_mb`, `server_memory_high_mb`, and `memory_cap`. `down` prints the peak of the
unit and of the server; both are in the final `state.json` (`memory_peak_mb`,
`server_memory_peak_mb`).

## Troubleshooting

**`up` exits 75.** The run is still queued or starting after `--wait-seconds` (540 by default).
It keeps its place: run the `mc-ai-e2e wait <run>` command it printed, as often as needed, and check
`mc-ai-e2e status` to see who holds the slots. Do not start a second run to get ahead.

**A plugin fails to enable.** `up` marks the run failed and prints the decisive log lines. Read
them, then `mc-ai-e2e log <run> --tail 200` for context. A missing dependency belongs in the
manifest; an exception is a finding about the build. Pass `--allow-plugin-errors` only when the
error is expected. `mc-ai-e2e down <run>` releases it.

**The run is degraded after a restart.** `mc-ai-e2e restart` hit plugin enable errors. The server is
up and client commands still work, but the run is not clean. Read the errors with
`mc-ai-e2e log <run> --grep 'ERROR|Exception'`, fix the cause, and restart again; a clean restart
returns the run to ready.

**`no project`.** A command that needs a project (`up --module`) found none: run it through the
project's wrapper, inside the project's git checkout, or with `--project <dir>`.

**Leftover run directories.** A failed run frees its processes and slot but keeps its directory
under `~/.cache/mc-ai-e2e/runs/` until `down`, the idle timeout, or `mc-ai-e2e gc`, which removes every
run directory whose unit is gone.

**A new Paper build.** `paper.build = "latest"` is resolved once and then reused offline. Run
`mc-ai-e2e setup --refresh` to resolve the newest build through the PaperMC API and rebuild the
server template.

## Development

- The harness is Python in `lib/mc_ai_e2e/`: `cli.py` (commands), `supervisor.py` (the per-run
  process that owns the server, the bot host, the recorder, and its side of the camera lease in
  `lease.py`), `camera.py` (the camera unit: Xvfb, the client, its bridge, parking, and the lease
  record), `slots.py` (queue, admission, start locks), `players.py` and `drivers.py` (players and their bot or client driver),
  `normalize.py` (the canonical form both drivers return), `capture.py` (packet capture and
  resource reload on the camera),
  `manifest.py`, `setup.py`, `memcap.py` (the server's cgroup and idle memory cap), `common.py`
  (paths, project root, configuration), and the client
  bridge (`client.py`, `uds.py`, `lib/mcp-bridge.mjs`, `lib/mcp-call.mjs`). Client scripts are in
  `lib/groovy/`; the bot host is `lib/players/bot-host.mjs` with its pure parts in
  `lib/players/convert.mjs`.
- Unit tests: `python3 -m unittest discover -s tests` (it also runs the bot host's
  `node --test lib/players/test/convert.test.mjs`). With `MC_AI_E2E_PROJECT=<checkout>` they also
  validate that project's manifests.
- End-to-end check of a host: `bin/mc-ai-e2e selftest`, `selftest --client`, `selftest --parity`.
- Try a change from a project without tagging it: `MC_AI_E2E_DEV=~/mc-ai-e2e e2e/bin/mc-ai-e2e …`.
- Release: raise `VERSION`, tag `v<VERSION>`, push the tag, then raise each project's
  `e2e/mc-ai-e2e.ref`.
- `AGENTS.md` holds the rules for agents working on the harness.

## Experimental protocol-only versions

The shipped dependency lock and camera remain the default supported stack. A newer server
version is not automatically supported just because its release name appears in version metadata.
For an isolated bot-only port, use a reviewed, build-ready **project-local** npm lock and an
explicit version/build. [`examples/experimental-26.4`](examples/experimental-26.4/README.md) ships
one for Minecraft 26.4: copy its `players/` to `e2e/players-26.4/` (package.json and
package-lock.json required) and merge its `project.toml`, in short:

```toml
[minecraft]
version = "26.4"
[paper]
build = 71
min_java = 25
[server_properties]
white-list = "false"  # Paper 26.4 generates true, which refuses the bots
[players]
dependency_dir = "e2e/players-26.4"
[camera]
enabled = false
```

This is configuration for an experimental port, not a claim that the stock npm dependencies
support 26.4. `setup` checks the actual installed exact packet/registry data and both protocol
and Mineflayer supported-version declarations before opening a server. An alternate lock is
isolated in a separate content-addressed cache, installed without running package lifecycle
scripts; private/pre-release packages must be built first and pinned to immutable URLs (`file:`
dependencies are refused). A
server-only `up --no-client` does not require bot compatibility; `player <run> add` is refused there
when the bots cannot speak the version. `camera.enabled=false` skips
client/mod downloads and refuses camera requests; no fake screenshots or downgraded client. The same
happens when `minecraft.version` differs from `camera.minecraft_version`: `setup` says so and leaves
the camera out, and bot players work as usual.
When using a different genuine camera client version, explicitly pin matching mods with
`camera.minecraft_version` before enabling it. Each successful version probe still needs real
local native server smoke, menu and movement tests; the harness's offline test users are not
substitutes for authenticated user sessions on online-mode servers.

## License

[MIT](LICENSE)
