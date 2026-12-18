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

## A turn

The caller sends a prompt. When the turn ends, it receives:

- **the answer text** the agent streamed;
- **the stop reason**: the turn ended, was cancelled, or was refused;
- **the token usage** of the turn as the agent reports it: input, output and cached tokens, and reasoning tokens and cost where the agent reports them;
- **the subscription quota**, where the agent sends it. Claude and Codex announce each window's used percentage and its reset time on the stream. Hermes sends none, so its quota is absent, never zero.

While a turn runs, the caller can watch its progress as it streams: tool calls, partial text and usage updates.

A turn the agent fails is reported as a fault ([Faults](faults.md)).

## Continuing and loading

The same process continues a session turn after turn. Another process, later, loads the session by its id and the same working directory, and continues where it stopped. The agent replays its history, and the next turn sees everything before it. The replayed history reaches the caller as updates, through the same update stream a running turn uses. Loading an id the agent does not know is a fault, never a silent new session.

## Cancelling

A running turn can be cancelled at any moment. The agent stops the turn, the turn ends as cancelled, and the session stays usable for the next turn.

The caller may give the cancel a grace, the time the agent has to acknowledge it; it is 10 seconds unless the caller gives another. A cancel the agent does not acknowledge within its grace ends the agent, in the order given under [Ending](#ending). The session is then loaded anew by its id before another turn. This is the library's only guarantee about time.

How long to let a turn run before cancelling it is the caller's policy, as retries are. A caller usually wants such a bound, because an agent may never return: Codex, for one, keeps a turn open indefinitely across a network cut and announces only that it is reconnecting.

## Unsolicited turns

An agent may start a turn that no prompt asked for. A Claude session does this when another Claude session messages it. The library reports such a turn to the caller through the session's update stream, attributed to its session. It arrives there, not as a turn result.

## Ending

Ending a session ends every process the agent started, in this order:

1. **Close the agent's input,** then wait. A healthy agent usually ends its own tools and exits.
2. **Terminate the started process,** then wait. Under a [run-as prefix](another-user.md), `sudo` relays the signal to the agent.
3. **Kill, as the agent's own user, every process the agent started.** The library finds them as the process tree under the started process and by the process group of each process in that tree.
4. **Only then end the started process.**

The order follows from two facts about agent processes:

- **A hung agent survives the death of its wrapper.** Killing the `sudo` that started it leaves the agent and all its tools running, orphaned, and no longer reachable through the wrapper. Its processes must therefore be found while the wrapper still stands.
- **Each tool runs in a process group of its own.** Both Codex and Claude start every shell command in a new group, so a signal to the agent's group misses them. Under a run-as prefix the caller cannot signal another user's group at all.

Before it kills anything in step 3, the library reads the processes again. It kills only a process whose process group, or whose chain of parents, still matches what it found, so a process id the system has since given to another process is left alone.

A healthy agent leaves nothing for step 3. On input close it usually ends its running tools itself within a few seconds and exits. Codex may outlast the wait, and then the terminate step ends it, again with its tools.
