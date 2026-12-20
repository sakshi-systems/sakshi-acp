# Architecture: a thin library at its callers' edge

## Overview

sakshi-acp is a library, so it has no composition root of its own. Its callers are the roots, and it knows none of them by name. Each caller chooses the harness, the user an agent runs as, the bounds, and what to do when a turn fails. It stays thin so that it can be the one way every caller reaches the harnesses.

This page states what the library is made of, what may enter it, and where its lines run, with their reasons. What it does for a caller is the governing spec, the product's `README.md` and `docs/`. How to work in the repository is the product's `CLAUDE.md`. Which module holds what is read from the code.

## What may enter

A thing enters the library when every caller would otherwise write it, and write it the same way. That makes it a mechanism:
- the protocol connection;
- a harness's command and option names;
- the mapping of a harness's raw errors onto the fault kinds;
- reading a process's record;
- ending the process the library started.

A thing in which callers differ stays out. That makes it policy:
- whether and when a failed turn is sent again;
- how long a caller waits;
- which user contains which agents;
- when a session is loaded again;
- what a fault means for the caller's own work.

The library gives policy the facts it needs, such as the fault kind, the tool calls a turn already made, and the evidence of an end, and decides none of it.

A promise the operating system does not keep simply is not made. Where the library stops, the docs say what it does not reach, and the caller's design takes it from there. Each such promise grows guards against its own gaps, round after round, and a library many callers rest on cannot carry that. When a guarantee looks needed, the question is first whether it belongs to the caller.

## The edge

What the package exports is the contract with every caller. A change to it costs each caller a version, so it changes rarely and on purpose.

Everything not exported is internal and changes freely. A module offers other modules only its public names: a name that begins with an underscore is not used outside its module. Where another module needs it, it is offered openly or the need is answered another way.

## Two concerns

The library holds two concerns. One may use the other, never the reverse:
- **The harness client:** the protocol connection, a session with its turns, cancellation and loading, and one profile per harness. It knows the harnesses and the protocol, and nothing of the operating system beyond starting a process.
- **The end of a process:** ending the agent through the child the library started and [confirming that child’s exit](docs/session.md#ending). The explicit user-wide operation requests the [user-wide signal and reports what remains visible](docs/session.md#ending-a-dedicated-users-processes). It knows the operating system and nothing of the protocol.

The client starts and ends its agent through the second concern. The second never calls back into the client. The user-wide end is offered to callers directly and is never part of a session's end, because only the caller knows whether a user is dedicated.

## Where it varies

- **A harness** is one `AgentProfile`: its command, its option names, its least-asking mode, how it carries a session's given context, and how its errors map onto the fault kinds. Adding a fourth harness is one profile, with no branch on a harness's name anywhere else.
- **A platform** is selected at the platforms boundary. Agent startup checks support there before launch. Only the [dedicated-account operation](docs/session.md#ending-a-dedicated-users-processes) needs a process reader. Each supported platform supplies one behind `ProcessReaderProtocol`. Platform selection stays in one place.

## Dependency rules

Imports point one way, downward, with no cycles:

| Layer | What belongs there |
|---|---|
| The public face | the package's exports |
| A session | the session and its turns, over the connection and the profiles |
| The profiles | one per harness, over the connection and the vocabulary |
| The connection and the end | the protocol connection; starting, ending and proving a process's end; the user-wide end |
| The platforms | the process readers |
| Vocabulary | the shared types and faults, importing nothing of the package |

The library depends on nothing but Python's standard library. Each caller installs it beside its own dependencies, and callers can agree on nothing else as cheaply.

## Features

| Feature | Hashes |
|---------|--------|
