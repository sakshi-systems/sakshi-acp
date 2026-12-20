# sakshi-acp

One Python client for Claude Code, Codex and Hermes Agent over the Agent Client Protocol. Standard library only; Python 3.12 or later.

## Commands

```bash
# Set up the environment with the test dependency
uv sync --extra dev

# Run the unit tests
uv run --extra dev python -m pytest -q

# Run one live turn against an installed, signed-in agent, then check that its process ended
uv run python scripts/smoke.py --agent claude --cwd DIR --model MODEL --effort EFFORT \
    [--prefix 'sudo -n -u USER -H --' --path PATH --start-dir DIR] [--env KEY=VALUE ...]
```

The smoke is not part of the unit tests: it needs the agents installed and signed in, and spends a real turn each.

## Documentation

| Doc | What it covers |
|-----|----------------|
| [README](README.md) | What the library does and does not do, its requirements and the adapter versions it is tested against |
| [A session](docs/session.md) | Starting, turns, continuing, cancelling, ending |
| [Given context](docs/given-context.md) | System prompt, tools, environment and loaded sources, per agent |
| [Faults](docs/faults.md) | The three fault kinds and how each agent maps onto them |
| [Another user](docs/another-user.md) | The run-as prefix and its traps |
| [Integration](docs/integration.md) | A sandbox user for an agent or a team, why and how |

## Tests

A test is written only for a surface that fails silently, giving wrong output with no crash; a surface that fails loudly gets none.

## Adapter versions

An adapter's pinned version moves only after the smoke passes against the new version. The pins themselves are the README's table.

## A public repository

Nothing private enters this repository: no names of people or machines, no local paths, no working memory. Every change arrives by pull request.

## Design

What may enter the library and where its lines run: [ARCHITECTURE.md](ARCHITECTURE.md).

If a review asks for a guard solely to guarantee that the program completes its own steps despite an interrupt between statements, a failed clock read or a failed print, narrow that promise instead of adding the guard. A script carries none of the library’s promises.
