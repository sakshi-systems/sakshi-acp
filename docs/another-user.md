# Running as another OS user

An agent can run as a different operating-system user than the program that drives it, a sandbox user dedicated to it or to its team for instance ([Integration](integration.md)). The caller supplies a trusted **run-as prefix**. A common example is

```
sudo -n -u <user> -H --
```

**Starting the agent.** Under the prefix, the launch shell receives the PATH and agent environment supplied for the target user. It changes into a directory that user can enter, writes its process ID on one line and waits for the library to reply with a line containing `go`. Only after confirmation does the shell replace itself with the agent, keeping the same process id and start time. This exchange finishes before ACP begins.

**Ending the agent.** If the agent needs a kill, the library runs `kill` as that user through the same prefix and checks the result ([Ending](session.md#ending)). The prefix must allow that command. A [user-wide request](session.md#ending-a-dedicated-users-processes) requires additional checks.

## Getting the prefix right

**Process and pipe requirements.** The prefix must either replace itself with the launch shell or wait for that shell as its sole direct child and relay termination to it. It must preserve the private text pipes for standard input and output, leaving stdout free of banners. The library alone writes the confirmation line. The library refuses a launch that inserts an intermediate monitor or substitutes a pseudo-terminal for the pipes. Check the local policy even when using the example above.

**Verification.** The library allows a short, bounded time to match the reported id to the system’s process record. If the exchange stalls, the reply is malformed or the process cannot be identified unambiguously, the library withholds confirmation, closes the input and cleans up the launch. The shell exits without running the agent on EOF or a different text line. [Starting](session.md#starting) explains how to retry failed cleanup. The caller must trust the prefix to run the requested command and respect this exchange.

**No password prompt.** `-n` makes `sudo` fail instead of waiting for a password the library cannot type.

**The PATH and the environment.** `sudo` resets the environment, and a non-login command does not read the other user's shell profile. The agents and their runtimes must be on the PATH the wrapper sets. Any other variable the agent process needs, such as an agent's per-process configuration, reaches it only because the wrapper sets it after the PATH. The library passes the values through and never logs them. They stand in the wrapper's arguments, which the machine's process list shows, so a secret does not belong there.

**The working directory of the process.** The agent process inherits the caller's current directory. If the other user cannot enter it, the Claude adapter fails on `process.cwd` with `EACCES` before it does anything. The wrapper therefore changes into a directory the other user can enter before it starts the agent.

## Verifying a dedicated account

The prefix in `RunAs(prefix, path, start_dir)` chooses the account. Use a trusted, responsive prefix that runs the requested command as the intended unprivileged user without prompting or adding output. It must preserve the private text pipes unchanged. The library alone writes the confirmation line. Deploy the helper without ambient capabilities on Linux. Use trusted system executables that gain no privileges across `exec`. These conditions are the caller’s responsibility. The library cannot tell whether the chosen account is dedicated. See [Integration](integration.md#why) for the limits of this boundary.

For a user-wide end the library invokes the prefix once. One shell checks that its real and effective user IDs agree and exclude root and the caller’s real, effective and available saved IDs. On Linux it also requires an empty effective capability set. The shell reports its user ID and waits. The library independently refuses root and the caller’s IDs before writing the confirmation line. The shell reads one text line. EOF or any answer other than `go` stops the exchange. On confirmation that same shell runs the [user-wide command](session.md#ending-a-dedicated-users-processes).

## The session's working directory

The working directory named when a session starts must be one the other user can read and write. The agents check it differently:

- **Claude** refuses a directory it cannot see, when the session starts.
- **Hermes** refuses it with `invalid_params`, when the session starts.
- **Codex** accepts it, and fails only when a tool touches it.

The library leaves access checks for the session’s working directory to the agent and reports its answer.
