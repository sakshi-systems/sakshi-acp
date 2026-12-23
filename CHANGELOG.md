# Changelog

## 0.2.0 — 2026-12-23

### What to do on upgrade

- **Look at every place that calls `session.cancel()`.** With no prompt outstanding it used to send nothing; it now asks the agent to stop whatever the session is doing. A cancel on a timeout that arrives just after the reply is such a call. On Claude Code it stops the session's background workflows, on an idle session too. If you rely on work an agent goes on with after its answer, do not cancel a session whose turn has already returned.
- **Move the Claude adapter to `@agentclientprotocol/claude-agent-acp` 0.119.2,** the version this release is tested against. Under 0.118.1 a new session on Opus 5.6 or Sonnet 5.6 is refused at its start.
- **If you parse a Claude turn's answer, check it under the new adapter.** What Claude writes between tool calls can now arrive as answer text, where it used to arrive as a thought, and it then becomes part of `TurnResult.text`.
- **If you read a Claude session's update stream, expect one more update after a load.** Loading a session that already holds a conversation is followed by a usage update with no cost in it.

### What changed

- **A prompt takes content blocks.** `Session.prompt` takes a list of the protocol's content blocks beside a string, such as text, images and references to files, and sends it unchanged and in order. A string works as before. The library checks no block. Claude Code and Codex refuse a block of a kind they do not take, which is a fault of kind `other`. An agent can also skip a block with no sign: Hermes does so with audio, and Claude Code with an embedded file of a type it cannot read. Before relaying blocks, read `promptCapabilities` in `agent.info`; it names the kinds an agent takes, not the contents it can read.
- **A cancel reaches a turn the agent began.** An agent can start a turn no prompt asked for, when a message from another session wakes it for example, and `Session.cancel` can now stop it. Such a cancel is written ahead of any prompt sent after it; when the agent acts on it is the agent's own. While a prompt sent through another handle is outstanding, it still sends nothing. Claude Code stops the turn. Hermes ends only prompts of its own client, so a turn begun elsewhere goes on with no sign. Codex has not been tried.
- **Tested against** `@agentclientprotocol/claude-agent-acp` 0.119.2, `@agentclientprotocol/codex-acp` 2.16.1 and Hermes Agent 1.0.7, all on ACP protocol version 1.

## 0.1.0 — 2026-12-20

### What to do on upgrade

Nothing. This is the first release.

### What changed

The first version of the library: one Python client for Claude Code, Codex and Hermes Agent over the Agent Client Protocol, standard library only, on macOS and Linux with Python 3.12 or later.

- **A session by the agent's name.** `start("claude" | "codex" | "hermes")` starts the agent's ACP server and opens the protocol with it, optionally within a startup timeout. A session opens in a working directory with a model and a reasoning effort, all three required, under one name for every agent; the library sets whichever option the agent offers and has no default of its own. It reports the session's id and the models and efforts the agent lists.
- **Turns.** A turn returns its answer text, its stop reason, its token usage and, where the agent sends it, the subscription quota. Its progress streams to the caller while it runs, and a turn no prompt asked for arrives on the session's update stream. A session continues turn after turn, and another process loads it by id and continues where it stopped; an unknown id is a fault, never a new session. The caller can request cancellation of the current prompt.
- **What a session is given.** A session's system prompt, its allowed and denied tools, the agent process's environment and the sources the harness loads are set at the level each agent allows. A value an agent cannot set per session refuses the session at its start, naming where that agent allows it, and is never silently dropped. Permission requests are answered unattended by the owning session's tool policy, and a request without an owner grants nothing.
- **Faults.** Every failed turn is `quota`, `transient` or `other`, carrying the agent's raw error unchanged and the tool calls the turn made before it failed. The library retries nothing and bounds no turn; both are the caller's policy.
- **Another OS user.** An agent can run as another operating-system user through a caller-given prefix such as `sudo -n -u <user> -H --`. Closing an agent closes its input, then sends TERM, then KILL to the child the library started, or through the prefix to that child's process group, and signals only while it still holds that child unreaped. `end_user` ends the processes of a dedicated account on request and reports what remains visible; closing an agent never does it.
- **A smoke command,** `scripts/smoke.py`, runs one session against an installed agent and prints a JSON report.
- **Tested against** `@agentclientprotocol/claude-agent-acp` 0.118.1, `@agentclientprotocol/codex-acp` 2.16.1 and Hermes Agent 1.0.7, all on ACP protocol version 1.
