# AGENTS.md

Rules for agents working on the mc-ai-e2e harness itself. To drive a test run, read
`bin/mc-ai-e2e guide` instead; `README.md` is the human reference.

## Layout

- `bin/mc-ai-e2e`: entry point; `lib/mc_ai_e2e/`: the Python package (`cli.py` commands,
  `supervisor.py` the per-run process, `memcap.py` the server cgroup and idle memory cap,
  `slots.py` queue and admission, `camera.py` the host's shared real client (unit mc-ai-e2e-camera)
  and its lease, `lease.py` the run side of that lease, `manifest.py`, `setup.py`,
  `common.py` paths, project root and configuration, `client.py` and `uds.py` the client bridge,
  `players.py`, `drivers.py` and `normalize.py` the players, their bot or client driver, and the
  one output form both drivers return, `capture.py` packet capture and resource reload on the camera,
  `conditions.py` the inventory, menu-item and position conditions of `expect` and the menu-item
  selector `click` shares, `report.py` the `do --report` files).
- `lib/players/`: the bot host (`bot-host.mjs`, pure parts in `convert.mjs`, tests in `test/`) with
  its pinned `package.json` and `package-lock.json`; `setup` installs them into the cache.
- `lib/groovy/`: client scripts for `mc-ai-e2e run`; `lib/*.mjs`: the mcdev MCP bridge and client.
- `env/base.toml`: every default. `docs/guide.md`: the agent guide printed by `mc-ai-e2e guide`.
- `tests/`: unit tests. `VERSION`: the release, printed by `mc-ai-e2e --version`.

## Constraints

- The tool knows nothing about a particular project: no module names, plugin names, or paths of
  one repository. Project data (manifests, fixtures, `e2e/env/project.toml`) lives in the project.
- Keep `docs/guide.md` compact and true: it is read into a model's context on every run. Change it
  with the code it describes, and check each statement against `--help` and the code.
- Keep `README.md` in step with commands, flags, and configuration keys.

## Testing

- Unit tests: `python3 -m unittest discover -s tests` (add tests with every change).
- End to end: `bin/mc-ai-e2e selftest` (two bots and one `shot --do` through the camera, about 2
  minutes with a cold camera), `selftest --client` (the camera through `up --client`) and
  `selftest --parity` (bot and client print the same). From a
  project: `MC_AI_E2E_DEV=<this checkout> e2e/bin/mc-ai-e2e selftest`.

## Host rules

- Never write to `/tmp` or `/dev/shm` (RAM-backed); scratch files go under `~/.cache/`.
- Wait for a slot; never stop another run or bypass the queue.
- Never leave a run up: every run you start ends with `mc-ai-e2e down <run>`, and
  `systemctl --user list-units 'mc-ai-e2e-*'` shows none of yours when you finish.

## Commits

- Conventional commit messages (`feat:`, `fix:`, `docs:`, `chore:`); commit and push each
  working unit on `main` or a branch. Never force-push.
- No mention of AI tooling in commits, tags, or merge requests.
- A release raises `VERSION` and is tagged `v<VERSION>`; projects pin that tag.
