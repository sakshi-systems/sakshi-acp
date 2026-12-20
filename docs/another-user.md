# Running as another OS user

An agent can run as a different operating-system user than the program that drives it, a sandbox user dedicated to it or to its team for instance ([Integration](integration.md)). The caller supplies a trusted **run-as prefix**. A common example is

```
sudo -n -u <user> -H --
```

**Starting the agent.** Under the prefix, the launch shell receives the PATH and agent environment supplied for the target user. It checks the pipes, changes into a directory that user can enter and replaces itself with the agent. ACP uses the agent’s standard input and output directly.

**Ending the agent.** If the library needs to escalate to KILL, it runs `/bin/kill` through the same prefix against the started child’s process group. The prefix must permit that command and wait for it. The library waits for a recorded signal helper before reaping the group leader, including on retry. [Ending](session.md#ending) explains what happens if the helper’s handle is lost and what the child’s exit proves. A [user-wide request](session.md#ending-a-dedicated-users-processes) is a separate operation.

## Getting the prefix right

**Process group and waiting.** Use a trusted, synchronous prefix. It must run the command in the process group the library created. A launcher that stays present must relay TERM and wait for the command to exit before exiting itself. The agent must stay in the group. The library cannot detect every violation. A launcher that exits early can leave the agent running.

**Pipes.** The prefix must preserve standard input and output as pipes, leaving stdout free of banners. The launch shell refuses a terminal or a non-pipe on either stream. Check the local policy even when using the example above.

**No password prompt.** `-n` makes `sudo` fail instead of waiting for a password the library cannot type.

**The PATH and the environment.** The prefix starts with the caller’s environment and controls what reaches the target user. For example, `sudo` can reset the environment. The wrapper sets `PATH` for the agent and its runtimes, then applies the supplied `agent_env` values. An empty mapping adds no assignments and leaves the prefix’s environment and the wrapper’s `PATH` in place. [Direct launches](given-context.md#the-agent-process-environment) use different inheritance rules.

**Secrets.** The wrapper’s arguments include the supplied values and can appear in the process list. Keep secrets out of those arguments. For example, supply a `command` that reads a secret from a protected file owned by the target user after the prefix takes effect, then replaces itself with the agent.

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
