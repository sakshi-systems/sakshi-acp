# What a session is given besides the prompt

A session is shaped by more than its prompts:

- a system prompt;
- the tools it may and may not use;
- the environment of the agent and of its tools;
- the settings, memory files, skills, hooks and MCP servers the harness loads.

The three harnesses let a client set these in very different places. Some are set **per session**, when the session starts. Some only **per agent process**, through the environment or configuration the process is started with, so sessions that differ need separate processes. Some only in **the harness's own profile**, its configuration on disk, so sessions that differ need separate profiles. The library sets each value at the level its harness allows. A session asked for a value its harness cannot set per session is **refused at its start**. The refusal names the value and where that harness allows it: per agent process, or in its profile. A session is never started with the value dropped, because a deny list that is silently not enforced gives a role the tool it was denied.

## The agent process environment

On a direct launch, omitting `agent_env` from `start` or passing `None` lets the agent inherit the caller’s environment. A supplied mapping is the entire environment passed to the new process. Passing `agent_env={}` starts the process with an empty environment. Include `PATH`, `HOME` and any other values needed for executable lookup and login. The library never logs these values.

With a [run-as prefix](another-user.md#getting-the-prefix-right), the prefix controls inheritance and the wrapper adds the supplied values. Starting `hermes acp` leaves the environment of an already running [Hermes gateway](#hermes-agent) unchanged.

For a direct launch with [the smoke command](../scripts/smoke.py), omit `--env` to inherit the environment. If you supply `--env KEY=VALUE`, repeat it for every variable the process needs. Command-line arguments can be visible to other users. Keep secrets out of them.

## Claude Code

Nearly everything is set per session, through the options the adapter passes to Claude Code.

| What | Where | How |
|---|---|---|
| System prompt, replace or append | per session | ACP's own system-prompt field, in override or append mode |
| Tools denied | per session | a denied-tools list of Claude's own tool names; the adapter adds its own entries to it |
| Tool set, restricted | per session | the base tool set, by Claude's own tool names. Restricting the tool set and auto-approving tools are different options: auto-approval restricts nothing |
| Environment of the tools | per session | an environment merged over the agent's own, which reaches its shell |
| Environment of the agent | per agent process | the start command |
| Settings sources | per session | which of the user, project and local settings load |
| Memory files (CLAUDE.md) | per session | they follow the settings sources, plus exclusions and an auto-memory switch |
| Skills | per session | an explicit skill list. An empty list also turns the bundled skills off; a list that names skills leaves them alone |
| Hooks | per session | file hooks follow the settings sources, with a switch that turns them all off |
| MCP servers | per session | servers named at the start are added; a strict switch drops the user's own MCP configuration |

**Cutting the user settings source drops the login when the token lives there.** A subscription token kept in the user's settings is part of that source. A session started without it fails its first turn with "Authentication required". To isolate a session from the user's skills, memory, hooks and MCP while keeping that login, keep the user source and turn the others off by their own switches.

## Codex

Only instructions are set per session, and only appended.

| What | Where | How |
|---|---|---|
| Instructions, append | per session | ACP's system-prompt field in append mode, sent as developer instructions |
| Instructions, replace | not available | a replace request is refused when the session starts |
| Base instructions | per agent process | Codex's configuration given to the adapter process |
| Tools denied | per agent process | Codex's feature switches in that configuration. Per session there are only the sandbox modes and a planning mode |
| Environment of the tools | per agent process | Codex's shell-environment policy |
| AGENTS.md, user configuration, skills, hooks | per agent process | that configuration, or a separate Codex home directory. A separate home also leaves behind the login stored in the user's home |
| MCP servers | per session, add only | servers named at the start are added; the user's own cannot be removed per session |

Sessions that need different tools, environments or sources run in **one agent process per distinct profile**, each started with its own configuration.

## Hermes Agent

Hermes takes a working directory, MCP servers, model and effort per session. The client can also [deny editor approvals](#enforcing-a-deny-list) for that session.

| What | Where | How |
|---|---|---|
| Model, effort | per session | set after the session starts |
| MCP servers | per session | servers named at the start are used, alongside the profile's own |
| System prompt | profile | Hermes's configuration; a system prompt sent with the session is ignored |
| Tools and toolsets | profile | Hermes's configuration |
| Environment of the tools | the gateway | Hermes runs its tools inside its gateway process, with the gateway's environment, not the `hermes acp` process's |
| Context files, memory | per agent process | one switch turns them all off together |
| Skills, plugins, hooks | profile and the gateway | — |

Sessions that need different prompts or tools use **one Hermes profile per distinct role**.

## Enforcing a deny list

A session can carry a deny list of tools, and an allowed list. What an entry names depends on the harness, since each list is enforced where that harness can enforce it:

- **On Claude**, the lists take Claude's own tool names, such as `Bash` or `Read`. An ACP tool kind in a Claude list is refused at the start, because Claude would not apply it.
- **On Codex**, tool switches apply per agent process. The library refuses either list per session.
- **On Hermes**, the only supported denied entry is `edit`. Repeating it is allowed. An empty deny list denies no named kind. The library refuses every allowed list, including an empty one, and every other denied entry before asking Hermes to start or load a session. The refusal points to the [profile’s toolsets](#hermes-agent).

Claude enforces its native tool lists. Hermes delegates editor approvals to the client in `default` mode, which the library selects whenever a deny list is supplied. With no list it selects `dont_ask`, which can still ask about sensitive paths. Denying `edit` refuses editor approvals of that kind. Commands and other tools can still change files. Hermes can request approval for commands its detector flags, while unflagged commands can run without asking. A clarification can also arrive as a permission request.

A supplied list, even an empty one, makes the library refuse a permission request whose kind is missing, empty or anything other than a string. With no list, a known owner can still approve a request without a kind. The library answers requests unattended according to [session ownership](session.md#continuing-and-loading).
