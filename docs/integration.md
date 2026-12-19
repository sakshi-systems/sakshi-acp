# Integration: a sandbox user for what you contain

A program that drives agents through this library runs them under an operating-system user dedicated to what it contains: one agent, or a team of agents that work together and are stopped together. That user is a sandbox: nothing else runs under it. This page says why, and how to set one up. The prefix that runs an agent as another user, and its traps, is [Another user](another-user.md).

## Why

An agent starts processes of its own: shell commands, test runs, servers, each tool in a process group of its own. Ending the agent ends the agent process and proves it ([Ending](session.md#ending)). Its descendants are beyond what the library follows, which is told under [What ending does not reach](session.md#what-ending-does-not-reach).

A dedicated user closes what the library cannot:

- **Tools that outlive the agent.** A tool started late, or detached from the agent, still runs as the agent's user, which it cannot shed. Ending every process of that user reaches it, without any process tree.
- **A process id reused by another process.** A user-wide end selects processes by their user at the moment the signal is sent, not by a process id read earlier, so it never reaches a process of another user that has taken over an old id.
- **Evidence that the work stopped.** A user-wide end reports what of that user still runs, which the caller reads to tell a process the end failed to kill from one started after it ([What ending does not reach](session.md#what-ending-does-not-reach)).
- **What the agents can reach.** The agents and their tools read and write only what that user may. Files and credentials of the program that drives them stay out of reach.

The library offers the user-wide end on the caller's request and never by itself, because only the caller knows whether a user is dedicated. It refuses a user-wide end of the caller's own user ([What ending does not reach](session.md#what-ending-does-not-reach)).

## What a user-wide end also ends

A user-wide end ends every process of that user, whatever started it:

- **The operating system's own per-user services.** macOS runs services of its own under any user that runs programs: preferences, trust, keychain and notification services among them. On Linux, a user's own service manager and its services may run under that user. A user-wide end ends them too. On macOS some start again on their own at once, the notification service among them, so they may be among the processes reported after it.
- **Every agent of that user.** Under a user dedicated to a team, a user-wide end ends the whole team, its other agents mid-turn included, and so stops what the user contains as one.
- **Any other program of that user.** A login session or a long-running service under the same user ends with it.

A user-wide end is therefore only safe for a user that runs nothing but what it contains.

## Hermes

Hermes runs its tools inside its gateway, a long-running process of its own, and not inside the `hermes acp` process the library starts ([Given context](given-context.md#hermes-agent)). Hermes's tools therefore run as the gateway's user, and that user is what contains them. A user-wide end of the gateway's user ends the gateway too, and every Hermes session needs the gateway running. The library does not start it, so it is started again before the next Hermes session.

## Setting up a sandbox user

- **The user.** Create one user for each agent or each team you contain, with no administrator rights and no right to run anything as another user. A user that can change its identity can leave the boundary.
- **The sudo rule.** The program that drives the agent runs commands as that user, and as no other, without a password, for example `<caller> ALL=(<agent-user>) NOPASSWD: ALL`. The library uses that one rule to start the agent, to end it, and for a user-wide end, all through the same prefix (`sudo -n -u <agent-user> -H --`).
- **A shared work folder.** The sessions' working directories lie in a folder both users can read and write, outside the caller's home, which the sandbox user cannot enter. The agent process also starts in a directory that user can enter ([Another user](another-user.md#getting-the-prefix-right)).
- **PATH.** The agents and their runtimes, Node.js for the npm adapters and Python for Hermes, are installed where that user can run them, and the prefix's PATH names those places ([Another user](another-user.md#getting-the-prefix-right)).
- **Logins.** Each agent is signed in under that user: its subscription or API key lives in that user's own configuration. The library performs no login.
