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

The library records the process handle when it starts the agent, then records the agent’s identity before opening ACP. A [run-as prefix](another-user.md#getting-the-prefix-right) must let the library verify that identity before the agent command runs.

**Interrupts.** If a library call is interrupted, close the `Agent` you hold. [Closing](#ending) uses whatever the library has recorded. During startup an interrupt can fall between the operating system creating the process and the library storing its handle, including the instant between `Popen` returning and assignment. The library cannot clean up a process for which it has no handle.

If startup fails or is interrupted, the library calls `close()` with the state it has. After successful cleanup, a refusal of the opening request reaches the caller as `StartRefused` and other failures propagate unchanged. If cleanup fails, the caller receives `AgentNotEnded` with the original start failure as its cause. Call `close()` on that exception to retry cleanup when no agent handle was returned.

This applies to launching the agent. A failure to open or configure a later session on a running agent leaves the agent and its other sessions in the caller’s hands.

## A turn

Each connection accepts one outstanding prompt per session ID. A prompt becomes outstanding when it enters the outgoing queue, after the library finishes encoding it. A competing prompt for that ID is refused even through another handle. While a prompt is outstanding, the handle that started it receives the session’s updates and supplies the tool policy for permission requests. Its turn retains the streamed text and tool calls. For an interrupted call, follow [Starting](#starting).

When the turn ends, the caller receives:

- **the answer text** the agent streamed;
- **the stop reason**: the turn ended, was cancelled, or was refused;
- **the token usage** of the turn as the agent reports it: input, output and cached tokens, and reasoning tokens and cost where the agent reports them;
- **the subscription quota**, where the agent sends it. Claude and Codex announce each window's used percentage and its reset time on the stream. Hermes sends none, so its quota is absent, never zero.

While a turn runs, the caller can watch its progress as it streams: tool calls, partial text and usage updates.

Updates run in order on the connection’s reader thread. Return promptly so other updates and replies can arrive. A callback may [request cancellation](#cancelling). A synchronous request that would wait for the same reader raises `SakshiAcpError` before sending anything or changing session routing. Ordinary exceptions from an update callback leave the reader running. Catch `CancelNotSent` inside the callback if the caller needs to act on it.

A turn that fails after admission raises a [fault](faults.md). A malformed response to a pending request fails that request and releases its waiter.

## Continuing and loading

The same process continues a session turn after turn. Another process, later, loads the session by its id and the same working directory, and continues where it stopped. The agent replays its history, and the next turn sees everything before it. The replayed history reaches the caller as updates, through the same update stream a running turn uses. Loading an id the agent does not know is a fault, never a silent new session.

Each agent registers one handle per exact session ID. IDs are nonempty strings. The library compares them as supplied and cannot detect aliases that an agent resolves internally. A load registers its handle before sending the request so replay reaches that handle. A new session registers its handle after receiving a valid ID and before configuration. The first registration owns the ID. An invalid or already registered ID causes a local `StartRefused` without displacing an existing owner.

From registration onward, the handle receives updates and supplies the [permission policy](given-context.md#enforcing-a-deny-list), including during configuration. The caller receives the handle after configuration succeeds. An ordinary load or configuration failure removes only the registration made by that attempt. For an interrupted call, follow [Starting](#starting).

For a missing, invalid or unknown ID the library drops updates and grants no permission. It prefers a one-time rejection, then a standing rejection, then a cancelled answer if neither is offered. A cancelled answer gives no assurance that the remote tool stopped.

## Cancelling

`session.cancel()` takes no arguments. On an open connection it captures the outstanding prompt started through that handle when it first checks for a target. If there is none, it returns `None` without sending anything. This includes a prompt still being prepared and a prompt whose reply the connection already accepted, even if the prompting thread has yet to wake up.

The library keeps that original target while preparing the cancellation. If the prompt is still current, the library queues the cancellation behind earlier messages. The call returns `None` without waiting for pipe space, delivery or a reply.

If the captured prompt ends before the first cancellation byte is written, the library drops the cancellation. Once a byte goes out, the writer finishes that message before sending a successor prompt unless the connection fails. This ordering governs what the client writes. The notification carries only the session ID, so the library cannot control when the agent handles it.

`CancelNotSent` means the connection has already failed or closed when the library checks for a target or tries to queue the cancellation. That failure takes precedence even on an idle handle. A later connection failure reaches outstanding prompts through [the usual failure path](#ending). Only the prompting call tells how the turn ended. Its stop reason can be `cancelled` or another reason, or the call can raise a [fault](faults.md).

Cancellation never closes the agent. If the agent ignores the request, the caller may [close the agent](#ending), ending all its sessions, then [load the session](#continuing-and-loading) by ID on another agent.

How long to let a turn run before cancelling it is the caller's policy, as retries are. A caller usually wants such a bound, because an agent may never return: Codex, for one, keeps a turn open indefinitely across a network cut and announces only that it is reconnecting.

## Unsolicited turns

An agent may start a turn that no prompt asked for. A Claude session does this when another Claude session messages it. The library reports such a turn to the caller through the session's update stream, attributed to its session. It arrives there, not as a turn result.

## Ending

Ending the agent ends the one agent process the library started, and with it every session that process holds, in this order:

1. **Close the agent's input,** then wait. A healthy agent usually ends its own tools and exits.
2. **Terminate the started process,** then wait. When a [run-as prefix](another-user.md#getting-the-prefix-right) leaves a waiting wrapper, that wrapper relays the termination signal to the agent.
3. **Kill the agent process itself** if it still runs. A hung agent can survive its wrapper. The library sends the kill to the recorded agent alone, through the same prefix when one was used, and checks the result.

A blocked write cannot delay input closure or prevent termination. Closing input, losing the connection or encountering a fatal write error releases callers waiting for replies. A reply already accepted by the reader stands. Other outstanding requests fail.

The library records the process id and start time together. It checks that identity before signaling and during each wait. A missing process or a different start time proves the original process is gone. The wrapper’s exit alone proves nothing about a surviving child.

Two limits apply. On Linux the start time has the resolution of a clock tick, so two uses of the same id within one tick can look identical. On either system an id can be reused between the last check and the signal, which can then reach the new process. The library uses the same checks on both systems.

A failed signal, an unreadable record or a final wait without proof raises `AgentNotEnded`. The agent’s `ended` remains false and calling `close()` again retries against the original identity. Concurrent calls wait for the current attempt to finish. After a successful close, further calls do nothing.

### What ending does not reach

The agent's own process is all that ending ends and proves. The processes the agent started can outlive it:

- **Each tool runs in a process group of its own.** Both Codex and Claude start every shell command in a new group, so a signal to the agent's group misses them.
- **A process can detach from the agent** while it runs or while it ends, as a hung agent detaches from its wrapper.

On macOS no program can follow all of them from the outside. The system offers no way to follow a process's children as they are created, and no way for a program to adopt the orphans of its own children: an orphan passes to the system's first process, and its link to the agent is lost. A process tree read at the end therefore misses whatever started or detached around the reading. The library reads none and promises nothing about the agent's descendants, on Linux as on macOS, so that it behaves the same on both.

A [dedicated account](integration.md#why) can contain an agent’s tools even after they detach. Only the caller knows whether that account is dedicated. Closing an agent never requests a user-wide end.

### Ending a dedicated user’s processes

Call `end_user(run_as, reader)` explicitly to end the processes of the dedicated account named by the [trusted prefix](another-user.md#verifying-a-dedicated-account). Supply a process reader with [visibility into that account](integration.md#setting-up-a-sandbox-user). This synchronous call can block while the prefix or helper is unresponsive. The library sets no deadline. It takes the cutoff from that reader immediately before writing the confirmation line and uses the same reader to list the account’s processes afterward.

The operating system decides which processes the helper can signal. The library cannot guarantee delivery to every process or complete disappearance of the account’s processes.

A failure before the library tries to write the line raises `UserEndRefused`. From the first write attempt onward, a communication, wait or observation failure raises `UserEndUncertain` with the report if available. A failed listing leaves the report unavailable. An interrupt propagates to the caller and can leave the outcome unknown without a report. The library never retries automatically. A second request can affect work that began after the first.

The report gives the account UID, the cutoff and the observed processes with that real UID, including their command names and start times. `survivors()` selects those whose recorded start precedes the cutoff. A start equal to the cutoff is indeterminate at the clock’s resolution. Later starts can still precede signal delivery. Both groups remain in the full listing. An empty listing means the reader observed no matching processes at that time. Neither the listing nor a helper exit status proves which processes received a signal. See [what else is at risk](integration.md#what-a-user-wide-end-also-ends).
