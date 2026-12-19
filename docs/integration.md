# Integration: a sandbox user for what you contain

A program that drives agents through this library runs them under an operating-system user dedicated to what it contains: one agent, or a team of agents that work together and are stopped together. Reserve that account for the intended workload. This page says why, and how to set one up. The prefix that runs an agent as another user, and its traps, is [Another user](another-user.md).

## Why

An agent starts processes of its own: shell commands, test runs, servers, each tool in a process group of its own. Ending the agent ends the agent process and proves it ([Ending](session.md#ending)). Its descendants are beyond what the library follows, which is told under [What ending does not reach](session.md#what-ending-does-not-reach).

Tools that detach or start late ordinarily retain their account. A user-wide request can reach them without following a process tree or relying on a previously sampled PID. The operating system decides which processes the helper may signal at delivery time. [Linux](https://man7.org/linux/man-pages/man2/kill.2.html) and [macOS](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/kill.2.html) can grant that authority through credentials other than a process’s real UID. Mixed credentials or elevated privileges can therefore put processes outside the [reported listing](session.md#ending-a-dedicated-users-processes) at risk.

Use this operation only where the helper has no authority over unrelated workloads. The library checks the [helper’s identity](another-user.md#verifying-a-dedicated-account). It cannot determine whether an account is dedicated or correct a prefix and expected UID that both point to the wrong account.

## What a user-wide end also ends

Plan for the loss of all of the following, whoever started them.

- **The operating system's own per-user services.** macOS runs services of its own under any user that runs programs: preferences, trust, keychain and notification services among them. On Linux, a user's own service manager and its services may run under that user. They can stop too. On macOS some start again on their own at once, the notification service among them, so they may be among the processes reported after it.
- **Every agent of that user.** Under a user dedicated to a team, every agent can stop, including agents in the middle of a turn.
- **Any other program of that user.** A login session or a long-running service under the same user can stop too.

## Hermes

Hermes runs its tools inside its gateway, a long-running process of its own, and not inside the `hermes acp` process the library starts ([Given context](given-context.md#hermes-agent)). Hermes's tools therefore run as the gateway's user, and that user is what contains them. A user-wide end of the gateway's user can stop the gateway too, and every Hermes session needs the gateway running. If it stops, restart it before the next Hermes session. The library does not start it.

## Setting up a sandbox user

- **The user.** Create one user for each agent or each team you contain, with no administrator rights and no right to run anything as another user. A user that can change its identity can leave the boundary.
- **Identity and visibility.** Record the dedicated account’s numeric UID independently when provisioning it. The caller, helper and process reader must share the relevant PID and user namespaces. The reader must be able to observe the helper and the account’s processes. A restricted process view can conceal survivors.
- **The sudo rule.** The program that drives the agent runs commands as that user, and as no other, without a password, for example `<caller> ALL=(<agent-user>) NOPASSWD: ALL`. The library uses that one rule to start the agent, to end it, and for a user-wide end, all through the same prefix (`sudo -n -u <agent-user> -H --`).
- **A shared work folder.** The sessions' working directories lie in a folder both users can read and write, outside the caller's home, which the sandbox user cannot enter. The agent process also starts in a directory that user can enter ([Another user](another-user.md#getting-the-prefix-right)).
- **PATH.** The agents and their runtimes, Node.js for the npm adapters and Python for Hermes, are installed where that user can run them, and the prefix's PATH names those places ([Another user](another-user.md#getting-the-prefix-right)).
- **Logins.** Each agent is signed in under that user: its subscription or API key lives in that user's own configuration. The library performs no login.
