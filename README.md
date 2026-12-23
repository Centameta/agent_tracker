# Centameta agent platform

This repository holds the internal coding-agent setup, its Git-backed control
plane, and future customer agent services. Customer services deploy separately
and do not depend on the internal tracker at runtime.

- [Hermes Docker deployment](docker/hermes/README.md): build, configure,
  migrate, and operate the gateway on a Docker host.
- [Roadmap](ROADMAP.md): phases and acceptance criteria for both tracks.
- [Ubuntu pilot runbook](docs/runbooks/ubuntu-pilot.md): supervised Copilot and
  private T3 Code setup.
- [Architecture and security design](docs/architecture/platform-and-security.md):
  design decisions and options for later phases.
- [Master index](docs/INDEX.md): map of the Centameta repos, Hermes container,
  Drive folders, role protocols, and operational workflows.
- [Release protocol](docs/RELEASE_PROTOCOL.md): version sources, SemVer and
  changelog rules, tag naming, and the cross-repo release order for
  `agent_tracker`, `nixy-edge`, `labwired`, and `centameta.com`.
- [Control-plane operator guide](agent-control-plane/README.txt): node
  registration, task coordination, and recovery.

Add the first customer service under `services/<service-name>/` when
implementation begins. Keep credentials, customer data, and runtime logs out of
Git.
