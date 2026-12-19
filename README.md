# sakshi-acp

One Python client for three coding agents over the [Agent Client Protocol](https://agentclientprotocol.com) (ACP). A program that needs an agent to work in a directory names the agent and gets a session. It sends turns, reads each answer, its token usage and the quota left, and branches on why a turn failed. It never speaks a harness's own command-line dialect.

| Agent | ACP server, by its makers | Started as |
|---|---|---|
| Claude Code | [`@agentclientprotocol/claude-agent-acp`](https://github.com/agentclientprotocol/claude-agent-acp) | `claude-agent-acp` |
| Codex | [`@agentclientprotocol/codex-acp`](https://github.com/agentclientprotocol/codex-acp) | `codex-acp` |
| Hermes Agent | built in ([NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)) | `hermes acp` |

## What it does

- Starts a session in a working directory with a model and an effort, both required, under one name for all agents.
- Returns each turn's answer, stop reason, token usage and, where the agent sends it, subscription quota.
- Continues a session, loads it by id from another process, and lets the caller [request cancellation](docs/session.md#cancelling) of its current prompt.
- Sets a session's system prompt, tools, environment and loaded sources where each agent allows, and refuses to start a session whose value its agent cannot set per session.
- Answers permission requests unattended using the owning session’s tool policy and [refuses requests without an owner](docs/session.md#continuing-and-loading).
- Reports every failed turn as `quota`, `transient` or `other`, with the raw error and the tool calls already made.
- Runs the agent as another OS user through a caller-given prefix, ends the agent process it started and proves it ended, and on explicit request attempts to stop a dedicated account’s processes and [reports what remains visible](docs/session.md#ending-a-dedicated-users-processes).

## What it does not do

- No retries, and no time bound on a turn: both are the caller's policy.
- No adapter of its own: the ACP servers are their makers'.
- No installation, login or credentials: agents arrive installed and signed in.
- No output schema for Codex, whose ACP server offers none.
- No starting of Hermes's gateway, which Hermes needs running for every session.
- No tracking of the processes an agent starts: a user dedicated to the agent or its team contains them ([Integration](docs/integration.md)).

## Requirements

macOS or Linux, whose process records the library reads; any other system is refused when an agent starts. Python 3.12 or later, standard library only. Node.js 22 or later for the two npm adapters. Hermes Agent with its `acp` extra and a running gateway, for Hermes sessions.

## Tested against

The adapters change fast, so the versions are pinned on purpose. A pin moves only after a test run passes against the new version. All three speak ACP protocol version 1.

| Adapter | Version | As of |
|---|---|---|
| `@agentclientprotocol/claude-agent-acp` | 0.118.1 | 2026-12-18 |
| `@agentclientprotocol/codex-acp` | 2.16.1 | 2026-12-18 |
| Hermes Agent | commit `b3b4d4a` (1.0.7) | 2026-12-18 |

## Documentation

- [A session](docs/session.md): starting, turns, continuing, cancelling, ending.
- [Given context](docs/given-context.md): system prompt, tools, environment and loaded sources, per agent.
- [Faults](docs/faults.md): the three kinds and how each agent maps onto them.
- [Another user](docs/another-user.md): the run-as prefix and its traps.
- [Integration](docs/integration.md): a sandbox user for an agent or a team, why and how.

## License

Apache License 2.0. See [LICENSE](LICENSE).
