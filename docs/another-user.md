# Running as another OS user

An agent can run as a different operating-system user than the program that drives it, a sandbox user dedicated to it or to its team for instance ([Integration](integration.md)). The caller gives the session one **run-as prefix**, such as:

```
sudo -n -u <user> -H --
```

The library uses that one prefix twice:

- **To start the agent.** The agent's command is run under the prefix, inside a small wrapper that sets the PATH and the agent-process environment the caller gives, and changes into a directory the user can enter:

  ```
  sudo -n -u <user> -H -- env PATH=<that user's tool paths> KEY=VALUE … /bin/sh -c 'cd <a directory that user can enter> && exec <agent command>'
  ```

- **To end the agent.** The caller itself cannot signal another user's processes, so the library kills the agent process as that user, through the same prefix, and checks the kill's result instead of assuming it ([Ending](session.md#ending)). A user-wide end, on the caller's request, goes through the prefix as well. The prefix's user must therefore be able to run `kill` through it.

## Getting the prefix right

**No password prompt.** `-n` makes `sudo` fail instead of waiting for a password the library cannot type.

**The PATH and the environment.** `sudo` resets the environment, and a non-login command does not read the other user's shell profile. The agents and their runtimes must be on the PATH the wrapper sets. Any other variable the agent process needs, such as an agent's per-process configuration, reaches it only because the wrapper sets it after the PATH. The library passes the values through and never logs them. They stand in the wrapper's arguments, which the machine's process list shows, so a secret does not belong there.

**The working directory of the process.** The agent process inherits the caller's current directory. If the other user cannot enter it, the Claude adapter fails on `process.cwd` with `EACCES` before it does anything. The wrapper therefore changes into a directory the other user can enter before it starts the agent.

## The session's working directory

The working directory named when a session starts must be one the other user can read and write. The agents check it differently:

- **Claude** refuses a directory it cannot see, when the session starts.
- **Hermes** refuses it with `invalid_params`, when the session starts.
- **Codex** accepts it, and fails only when a tool touches it.

The library checks nothing on the agent's side of the prefix. It reports what the agent reports.
