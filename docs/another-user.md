# Running as another OS user

An agent can run as a different operating-system user than the program that drives it, a sandbox user dedicated to it or to its team for instance ([Integration](integration.md)). The caller supplies a trusted **run-as prefix**. A common example is

```
sudo -n -u <user> -H --
```

**Starting the agent.** Under the prefix, the launch shell receives the PATH and agent environment supplied for the target user. It changes into a directory that user can enter, reports its process id and waits for the library to confirm its identity. Only after confirmation does the shell replace itself with the agent, keeping the same process id and start time. This exchange finishes before ACP begins.

**Ending the agent.** If the agent needs a kill, the library runs `kill` as that user through the same prefix and checks the result ([Ending](session.md#ending)). The prefix must allow that command. The caller’s explicit request to end a dedicated user’s processes also goes through this prefix.

## Getting the prefix right

**Process and pipe requirements.** The prefix must either replace itself with the launch shell or wait for that shell as its sole direct child and relay termination to it. It must pass standard input and output through as pipes, leaving the exchange intact and stdout free of banners. The library refuses a launch that inserts an intermediate monitor or substitutes a pseudo-terminal for the pipes. Check the local policy even when using the example above.

**Verification.** The library allows a short, bounded time to match the reported id to the system’s process record. If the exchange stalls, the reply is malformed or the process cannot be identified unambiguously, the library withholds confirmation, closes the input and cleans up the launch. The shell exits without running the agent if it receives no confirmation. [Starting](session.md#starting) explains how to retry failed cleanup. The caller must trust the prefix to run the requested command and respect this exchange.

**No password prompt.** `-n` makes `sudo` fail instead of waiting for a password the library cannot type.

**The PATH and the environment.** `sudo` resets the environment, and a non-login command does not read the other user's shell profile. The agents and their runtimes must be on the PATH the wrapper sets. Any other variable the agent process needs, such as an agent's per-process configuration, reaches it only because the wrapper sets it after the PATH. The library passes the values through and never logs them. They stand in the wrapper's arguments, which the machine's process list shows, so a secret does not belong there.

**The working directory of the process.** The agent process inherits the caller's current directory. If the other user cannot enter it, the Claude adapter fails on `process.cwd` with `EACCES` before it does anything. The wrapper therefore changes into a directory the other user can enter before it starts the agent.

## The session's working directory

The working directory named when a session starts must be one the other user can read and write. The agents check it differently:

- **Claude** refuses a directory it cannot see, when the session starts.
- **Hermes** refuses it with `invalid_params`, when the session starts.
- **Codex** accepts it, and fails only when a tool touches it.

The library leaves access checks for the session’s working directory to the agent and reports its answer.
