# First Ubuntu pilot: setup and verification

This runbook covers the first remote milestone in [ROADMAP.md](../../ROADMAP.md): one supervised worker on Ubuntu, with VS Code + GitHub Copilot for coding and a separate T3 Code trial for remote sessions and diff review. Use a disposable repository and synthetic data. No company source, production credentials, automatic pushes, or public ports.

## 1. Prepare Ubuntu and the pilot workspace

1. Pick a unique device name, such as `centameta-ubuntu-pilot`. Use an unprivileged account for the pilot and keep the Ubuntu machine awake while testing.
2. Set aside a directory such as `~/centameta-pilot/`. Keep the tracker checkout and disposable project checkouts separate. Use separate disposable checkouts or worktrees for the VS Code and T3 Code runs; open only the project's folder to the worker, not the parent directory. Keep credentials outside the pilot directory in the appropriate credential store.
3. Install or verify Git, an SSH server for VS Code Remote - SSH, and Tailscale on Ubuntu. Join Ubuntu, the MacBook, and the phone to the same approved tailnet. Limit access to the intended users and devices. Use the tailnet for SSH and T3 Code; do not forward router ports, expose a public cloud firewall rule, or enable Tailscale Funnel.

**Checkpoint:** The MacBook can SSH to Ubuntu over Tailscale. Verify the SSH host identity on first connection. An unauthorized user or device cannot connect. Tailnet membership alone does not grant pilot access.

## 2. Run the supervised VS Code task

1. From the MacBook, connect using [VS Code Remote - SSH](https://code.visualstudio.com/docs/remote/ssh) and open the disposable Ubuntu checkout. Confirm the integrated terminal's hostname and working directory before running anything.
2. Give Copilot one small task with a clear test, such as correcting an edge case in a toy function and adding a regression test. Keep approvals enabled and review each requested action. Run the tests and inspect `git diff` and `git status --short` on Ubuntu. Do not push.
3. If relying on sandboxing, use harmless read and write checks from the worker's actual execution context: a known dummy file outside the allowed folder should be unreadable, and a write to a sibling directory should fail. A workspace folder or approval dialog alone does not enforce those boundaries.

**Checkpoint:** The task produces a reviewable diff and passing tests on Ubuntu. Record the isolation results separately. If confinement is absent or not verified, keep the setup supervised and limited to disposable data.

## 3. Pilot T3 Code separately over Tailscale

1. Choose a T3 Code release for Ubuntu and verify its supported providers, MacBook and phone clients, and approval settings. [T3 Code](https://t3.codes/docs) controls a supported, authenticated worker; do not assume it can attach to an existing VS Code Copilot session. If the chosen release needs a separate CLI, install it only for this trial. Stop the VS Code agent session before starting the T3 worker.
2. Use the release's supervised or approval-required mode, not full access. Start with the foreground server so it is easy to stop. If supported by the installed version, [the T3 Code remote-access guide](https://t3.codes/docs/remote-access) documents these Ubuntu-side commands. Check their flags with `t3 serve --help` and `t3 pair --help` first:

   ```sh
   # On Ubuntu, in one terminal:
   t3 serve --tailscale-serve
   # In a second terminal:
   t3 pair --tailscale
   ```

3. Follow the release instructions if Tailscale HTTPS or Serve needs setup. Pair the MacBook and phone on the direct Tailscale route. Treat the pairing link or QR code like a secret. Do not enable a public route or a relay as a workaround if pairing fails.
4. With both devices on Tailscale, take the phone off home Wi-Fi and verify it can reach the same test session over cellular. Review the diff on both devices. Deny a harmless test action and verify it does not run. Disconnect while another action is awaiting approval and verify it is not approved automatically.
5. Revoke a test device's T3 Code session and tailnet access, then verify it cannot reconnect. Stop the worker and server from Ubuntu and confirm that no pilot worker still runs. If Tailscale Serve retains a pilot route, remove that route using the release's documented cleanup steps.

**Checkpoint:** Both authorized devices can review the remote diff, access and approval checks pass, and the operator can stop the run and revoke access. If T3 Code fails a check, keep using VS Code Remote - SSH and leave remote agent actions disabled until resolved.

## 4. Add Docker only if the pilot needs it

Docker is optional for running the project's tests in a reproducible environment. It is not a requirement for Git, Tailscale, VS Code Remote - SSH, or the first T3 Code trial.

- Use a non-root container user. Mount only the disposable project checkout and make the mount read-only unless writes are needed. Do not mount the home directory, SSH agent, host credential stores, or Docker socket. **Do not use `--privileged`**, host networking, or unnecessary Linux capabilities.
- Set CPU and memory limits. If tests need no network, disable container networking. If they need network access, verify that an external egress policy enforces both allowed and denied destinations; a default Docker bridge is not a domain allowlist.
- If only the test command runs in Docker, the agent itself may still be running on the host. Do not count this as agent isolation. Keep unattended work and untrusted code out of the pilot.

## 5. Record results before automating

Record Ubuntu, VS Code, T3 Code and worker versions, the test commit, pass/fail results, and stop/revoke steps. Do not save tokens, pairing links, or raw logs with secrets.

Write an idempotent bootstrap script **after** the manual setup works. Start with repeatable prerequisites and non-secret configuration; keep tailnet enrollment and authentication explicit. A rerun must not overwrite checkouts, rotate credentials, or start a duplicate worker. Have it report failures and exit nonzero when a check fails. Defer the credential proxy, automatic container startup, and multiple workers until a later phase calls for them.
