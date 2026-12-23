# Faults

A turn that fails ends in exactly one of three fault kinds. The caller branches on the kind. The agent's raw error, its JSON-RPC code, message and data, always travels with it unchanged.

| Kind | Meaning |
|---|---|
| `quota` | The subscription's usage limit, spend cap or credit is exhausted, so a retry before the reset is pointless. The fault carries the reset time where the agent gives one. |
| `transient` | A failure the agent reports as temporary: a server error, an overload or a rate limit short of the usage limit. A network failure is `transient` where the agent reports it as one of these. |
| `other` | Everything else: authentication, a bad request, an unknown model or session, the agent process dying, an agent-specific failure. |

## What a fault carries

Besides its kind and the raw error, every fault carries the **tool calls the turn streamed before it failed**, each with the name and kind the agent gave it, where it gave them. A failed turn may already have edited files or run commands. Whether it did, and whether the turn may be sent again, is the caller's judgment, made from those calls. The library does not reduce them to a yes or no.

## How each agent maps onto the kinds

### Claude Code

- A usage limit arrives as JSON-RPC error `-32003` with the window's reset time, and is `quota`.
- A prompt with a content block of a kind the adapter does not take is refused before the turn starts, as `-32602`, and is `other`.
- Every other failed turn is `-32603` with an error kind in its data:
  - `billing_error` and `account_on_hold` are `quota`;
  - `overloaded`, `rate_limit` (a limit that is not the usage limit) and `server_error` are `transient`;
  - everything else is `other`. That covers `authentication_failed`, `invalid_request`, `model_not_found`, `max_output_tokens`, and the adapter's own `transport_lost`, `worker_shutdown` and `no_result`.

Claude retries a lost connection on its own for about three minutes. Only then does it fail the turn, as `server_error`, with the message "API Error: Connection refused … (ECONNREFUSED)". A network cut therefore reaches the caller as `transient`, indistinguishable by kind from a server failure. The raw message tells them apart.

### Codex

- A usage limit or a spend limit arrives as `-32003`, and is `quota`.
- A prompt with a content block of a kind the adapter does not take is refused before the turn starts, as `-32602`, and is `other`.
- Every other failed turn is `-32603` with Codex's error info in its data:
  - `serverOverloaded`, `rateLimitExceeded` and `internalServerError` are `transient`;
  - everything else is `other`, including `unauthorized`, `badRequest`, `modelNotFound` and `contextWindowExceeded`.
- A missing session is `-32603` with the detail "no rollout found for thread id …", and is `other`.

Codex does not fail a turn on a network cut. It keeps the turn open and announces "Reconnecting... waiting for network" about once a minute. The caller can [request cancellation](session.md#cancelling). If the turn stays open, the caller can choose to [end the agent](session.md#ending).

### Hermes Agent

Every failed request is `-32603` with a short detail string, such as `model_resolution_failed`, `not_found` or `invalid_params`. Hermes sends no usage-limit code, so every Hermes fault is `other`.

Hermes's provider calls are made by its gateway process, not by the `hermes acp` process the library starts. A failure between the gateway and its provider reaches the library only as Hermes reports it.

## Where the mappings come from

The network, cancel, unknown-model, unknown-session and working-directory shapes were provoked and recorded against real agents. The overload, rate-limit and usage-limit mappings come from the adapters' published sources at the [pinned versions](../README.md#tested-against).

## No retries

A failed turn is reported once, with its kind. Whether to retry, how often and after how long, and the rule that a turn which may have changed files is never sent again, belong to the caller.
