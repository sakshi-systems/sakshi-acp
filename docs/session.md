# A session

A session is one conversation with one agent, rooted in one working directory. This page states how a session starts, what a turn returns, how a session continues and how it ends. What a session is given besides its prompts is [Given context](given-context.md). How a failed turn is reported is [Faults](faults.md). Running the agent as another operating-system user is [Another user](another-user.md).

## Starting

The caller starts a session with three values, all of them required:

- **the working directory**, which the agent can read and write;
- **the model**;
- **the reasoning effort**.

The library has no default of its own for any of them. The agents name the model and effort options differently: Claude calls them `model` and `effort`, while Codex and Hermes call them `model` and `reasoning_effort`, and Hermes writes models as `provider:model`. The library takes one model and one effort and sets whichever option the agent offers. The values themselves are the agent's. The session reports the models and efforts the agent lists. A value the agent does not list is refused by the agent itself, and that refusal reaches the caller as a failed start.

The agent assigns the session an id, and the library reports it when the session starts.

The library starts each agent by its usual command. A caller whose adapter is installed at a pinned path gives that command instead.

The library starts its child in a new session and process group and keeps the process handle. The library alone must wait for and reap that child. Do not poll or wait on its process handle, reap it in a child-exit handler or arrange for automatic reaping. A [run-as prefix](another-user.md#getting-the-prefix-right) must keep the agent in that group.

**Startup timeout.** To bound the wait for the agent to initialize, pass `timeout` in seconds to `start`. Omitting it or passing `None` leaves the wait unbounded. A supplied duration must be positive and finite or `start` raises `ValueError` before launch.

One monotonic budget starts before launch. A blocked launch can overrun it. The library checks for expiry when it acquires the child. Connection setup and queueing the opening request also consume the budget. Only the remaining time is available to wait for the `initialize` reply. If the wait reports an answer, the library takes it even on a late wakeup. Once the wait reports timeout, a later reply cannot revive the start.

On expiry, [cleanup](#ending) runs with its own waits. After confirming the started child’s exit, `start` raises `StartRefused` with step `initialize` and a timeout message. If cleanup fails, the caller receives `AgentNotEnded` and can retry cleanup as described below.

**Interrupts.** If a library call is interrupted, close the `Agent` you hold. An interrupt can fall between the operating system creating the agent process and the library storing its handle, including the instant between `Popen` returning and assignment. The library cannot clean up an agent for which it has no handle. [Ending](#ending) explains how it protects the process group if it loses the signal helper’s handle.

If startup fails or is interrupted, the library calls `close()` with the state it has. After successful cleanup, a refusal of the opening request reaches the caller as `StartRefused` and other failures propagate unchanged. If cleanup fails, the caller receives `AgentNotEnded` with the original start failure as its cause. Call `close()` on that exception to retry cleanup when no agent handle was returned.

This applies to launching the agent. A failure to open or configure a later session on a running agent leaves the agent and its other sessions in the caller’s hands.

## A turn

A prompt is a string or a list of the protocol’s [content blocks](https://agentclientprotocol.com/protocol/content), such as text, images and references to files. The library sends a string as one text block and a list unchanged and in order, checking no block. An agent may refuse a block it does not take, which is a [fault](faults.md), or skip it with no sign, so a caller that relays blocks first reads the `promptCapabilities` of the `initialize` answer in `agent.info`. They name kinds only: a block of a kind the agent takes can still be skipped with no sign when the agent cannot read its content, such as an attached archive.

Each connection accepts one outstanding prompt per session ID. A prompt becomes outstanding when it enters the outgoing queue, after the library finishes encoding it. A competing prompt for that ID is refused even through another handle. While a prompt is outstanding, the handle that started it receives the session’s updates and supplies the tool policy for permission requests. Its turn retains the streamed text and tool calls. For an interrupted call, follow [Starting](#starting).

When the turn ends, the caller receives:

- **the answer text** the agent streamed;
- **the stop reason**: the turn ended, was cancelled, or was refused;
- **the token usage** of the turn as the agent reports it: input, output and cached tokens, and reasoning tokens and cost where the agent reports them;
- **the subscription quota**, where the agent sends it. Claude and Codex announce each window's used percentage and its reset time on the stream. Hermes sends none, so its quota is absent, never zero.

While a turn runs, the caller can watch its progress as it streams: tool calls, partial text and usage updates.

Updates run in order on the connection’s reader thread. Return promptly so other updates and replies can arrive. A callback may [request cancellation](#cancelling). A synchronous request that would wait for the same reader raises `SakshiAcpError` before sending anything or changing session routing. If handling an update or invoking its callback raises an ordinary exception, the reader skips the rest of that update and continues with the next message. Only strings contribute to the answer text. If a valid turn reply follows a non-string text chunk, the result retains earlier tool calls and the stop reason from that reply. Catch `CancelNotSent` inside the callback if the caller needs to act on it.

A turn that fails after admission raises a [fault](faults.md). A malformed response to a pending request fails that request and releases its waiter.

## Continuing and loading

The same process continues a session turn after turn. Another process, later, loads the session by its id and the same working directory, and continues where it stopped. The agent replays its history, and the next turn sees everything before it. The replayed history reaches the caller as updates, through the same update stream a running turn uses. Loading an id the agent does not know is a fault, never a silent new session.

Each agent registers one handle per exact session ID. IDs are nonempty strings. The library compares them as supplied and cannot detect aliases that an agent resolves internally. A load registers its handle before sending the request so replay reaches that handle. A new session registers its handle after receiving a valid ID and before configuration. The first registration owns the ID. An invalid or already registered ID causes a local `StartRefused` without displacing an existing owner.

From registration onward, the handle receives updates and supplies the [permission policy](given-context.md#enforcing-a-deny-list), including during configuration. The caller receives the handle after configuration succeeds. An ordinary load or configuration failure removes only the registration made by that attempt. For an interrupted call, follow [Starting](#starting).

For a missing, invalid or unknown ID the library drops updates and grants no permission. When it can read the options, it prefers a one-time rejection, then a standing rejection, then a cancelled answer if neither is offered. A cancelled answer gives no assurance that the remote tool stopped.

If the permission handler raises an ordinary exception, for example because the options are unreadable, the library replies with a JSON-RPC error and keeps reading messages for all sessions. The error grants no permission. The harness determines what happens to the tool and the turn.

## Cancelling

`session.cancel()` takes no arguments. It asks the agent to stop what the session is doing, whether or not a prompt is outstanding. On an open connection it looks once for the session’s outstanding prompt and takes it as its target. A prompt still being prepared is not outstanding, nor is one whose reply the connection already accepted, even if the prompting thread has yet to wake up. A prompt started through another handle is not this handle’s to cancel, and the call returns `None` without sending anything.

The library keeps to what it found while preparing the cancellation. If the target is still current, or there was no outstanding prompt and there is still none, the library queues the cancellation behind earlier messages. Otherwise it sends nothing. The call returns `None` without waiting for pipe space, delivery or a reply.

A cancellation with no target is for [a turn the agent began](#unsolicited-turns). It goes out ahead of any prompt sent after it and is never meant for that prompt. What it stops is the agent’s to decide. Claude Code stops the turn it began, and the session’s background workflows with it, on an idle session too. Hermes ends only its own client’s prompts, so a turn begun elsewhere goes on with no sign. Codex has not been tried.

If the target ends before the first cancellation byte is written, the library drops the cancellation. Once a byte goes out, the writer finishes that message before sending a successor prompt unless the connection fails. This ordering governs what the client writes. The notification carries only the session ID, so the library cannot control when the agent handles it.

`CancelNotSent` means the connection has already failed or closed when the library checks for a target or tries to queue the cancellation. That failure takes precedence even on an idle handle. A later connection failure reaches outstanding prompts through [the usual failure path](#ending). Only the prompting call tells how a prompt’s turn ended. Its stop reason can be `cancelled` or another reason, or the call can raise a [fault](faults.md).

Cancellation never closes the agent. If the agent ignores the request, the caller may [close the agent](#ending), closing the client connection shared by all its sessions, then [load the session](#continuing-and-loading) by ID on another agent.

How long to let a turn run before cancelling it is the caller's policy, as retries are. A caller usually wants such a bound, because an agent may never return: Codex, for one, keeps a turn open indefinitely across a network cut and announces only that it is reconnecting.

## Unsolicited turns

An agent may start a turn that no prompt asked for. A Claude session does this when another Claude session messages it. The library reports such a turn to the caller through the session's update stream, attributed to its session. It arrives there, not as a turn result. The caller can [request its cancellation](#cancelling).

## Ending

Closing the agent closes the client connection shared by all its sessions. The library waits for the child it started, which is the agent itself or a [trusted launcher](another-user.md#getting-the-prefix-right). Both grace periods must be finite and nonnegative. A zero grace allows immediate escalation.

1. **Close the agent’s input** and wait for the input grace.
2. **Send TERM to the started child** if it is still running and wait for the termination grace. A waiting launcher relays TERM to its command.
3. **Escalate to KILL** if the child still runs. For a direct launch the library kills its child. With a prefix it requests a kill of the child’s process group through the same prefix. The final bounded wait for the child follows the signal operation.

An interrupt during helper dispatch propagates unchanged from `close()`. If the library recorded the helper’s handle, it waits for that helper first on retry, even if dispatch was interrupted immediately after recording it. The helper wait has a separate bound. If the helper is still running, `close()` raises `AgentNotEnded` and retains the helper. The library never kills or cancels it. After an interruption or timeout, the library waits for the recorded helper to finish before it polls, waits for, reaps or signals the started child again.

If dispatch begins and no handle is recorded, the library treats the helper as potentially active even when process creation raised an ordinary exception. Every retry of `close()` raises `AgentNotEnded` without polling, waiting for, reaping or signalling the child or dispatching another helper.

After an interrupted or unsuccessful close, keep the `Agent` or the `AgentNotEnded` exception alive. For recoverable failures, retry `close()` until cleanup finishes. If the helper’s handle is lost, cleanup cannot finish. In that case, keep that reference for the rest of the calling process’s life. With the library’s [exclusive right to reap the child](#starting), this keeps the group number reserved. Discarding both references can release the number while a helper can still act.

When startup or close raises `AgentNotEnded`, the [smoke command](../scripts/smoke.py) flushes one JSON report with the failure and any startup cause, then retries the latest exception’s `close()` once a second until it succeeds, keeping the failed verdict. A `KeyboardInterrupt` delivered to the script propagates and leaves cleanup to whoever ran it, so if the library turns the first interrupt into `AgentNotEnded`, a second Ctrl-C stops the retries.

The library signals only while it still holds the unreaped child. Once the child exits and the library reaps it, escalation stops. A successful close confirms only that the child the library started has exited. If that child is a waiting launcher, the adapter’s exit remains unverified.

A failed signal or a child still running at the final bound raises `AgentNotEnded`. The library cannot distinguish a lingering launcher from one waiting for a command that left the group. It does not force the launcher alone to exit. The agent’s `ended` remains false and the caller can retry `close()`. Concurrent calls wait for the current attempt to finish. After a successful close, further calls do nothing.

A blocked write cannot delay input closure or prevent termination. Closing input, losing the connection or encountering a fatal write error releases callers waiting for replies. A reply already accepted by the reader stands. Other outstanding requests fail.

### What ending does not reach

A group kill can also reach other processes in the group. A tool in another group can survive, as can a process left behind when the agent exits on input closure or TERM. The library does not follow descendants or prove that the group is empty. This limit applies on both macOS and Linux.

A [dedicated account](integration.md#why) can contain an agent’s tools even after they detach. Only the caller knows whether that account is dedicated. Closing an agent never requests a user-wide end.

### Ending a dedicated user’s processes

Call `end_user(run_as, reader)` explicitly to end the processes of the dedicated account named by the [trusted prefix](another-user.md#verifying-a-dedicated-account). Create the reader with `reader = sakshi_acp.process_reader()` on a host with [visibility into that account](integration.md#setting-up-a-sandbox-user). This synchronous call can block while the prefix or helper is unresponsive. The library sets no deadline. It takes the cutoff from that reader immediately before writing the confirmation line and uses the same reader to list the account’s processes afterward.

The operating system decides which processes the helper can signal. The library cannot guarantee delivery to every process or complete disappearance of the account’s processes.

A failure before the library tries to write the line raises `UserEndRefused`. From the first write attempt onward, a communication, wait or observation failure raises `UserEndUncertain` with the report if available. A failed listing leaves the report unavailable. An interrupt propagates to the caller and can leave the outcome unknown without a report. The library never retries automatically. A second request can affect work that began after the first.

The report gives the account UID, the cutoff and a snapshot of `sakshi_acp.ProcessRecord` values for that real UID, including command names and start times. `survivors()` selects those whose recorded start precedes the cutoff. A start equal to the cutoff is indeterminate at the clock’s resolution. Later starts can still precede signal delivery. Both groups remain in the full listing. An empty listing means the reader observed no matching processes at that time. Neither the listing nor a helper exit status proves which processes received a signal. See [what else is at risk](integration.md#what-a-user-wide-end-also-ends).

If `UserEndUncertain.report` is `None` and you already know the account’s numeric real UID, call `reader.of_user(uid)` to inspect it again without sending another signal. This fresh listing cannot recover the original cutoff.
