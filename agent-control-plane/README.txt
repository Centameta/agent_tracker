Agent control plane
===================

This directory is a Git-backed coordination scaffold. Text files carry shared
knowledge, JSONL files are append-only event streams, and a disposable SQLite
index supports queries. Git's union merge driver avoids many append conflicts;
it does not make claims atomic. All clocks must be synchronized to UTC. The
coordinator validates candidate merges and refuses concurrent claims. A worker
must wait for its exact claim to appear uncontested on main before doing work;
do not use this as a safety interlock for physical equipment.

Requirements: Git, Python 3 (standard library only), and a POSIX shell. Run
commands below from this directory. The repository must have an origin remote
and a main branch. Agents need permission to push their own node branch, but
should not have permission to push main. Restrict changes to coordinator
workflow and main with branch protection and review. Restrict workflow token
permissions and protect the main branch against pushes from worker credentials;
a worker branch's workflow definition is not itself a trusted security boundary.

Register a node
---------------
1. Copy a nodes/*.spec.yaml file to nodes/<node_id>.spec.yaml. These files are
   JSON syntax, a subset of YAML, so Python can read them without PyYAML. Use a
   unique lowercase node_id containing letters, digits and hyphens; keep it
   identical to the filename and branch suffix. List only actually installed
   capabilities, select local-free or cloud-paid, and set min_free_disk_gb.
2. Review and merge the static specification into main. Create a dedicated
   nodes/<node_id> branch from main; provision Git credentials with the least
   privileges available. Never put credentials or private keys in the checkout.
3. Configure the node's target repositories and required toolchains separately.
   Edit project manifests to point to real repositories, replace the example
   placeholders, and add project-specific guidelines and skills.
4. On the node, clone this repository and check out its node branch. Run
   python3 scripts/validate_repo.py
   python3 scripts/node_probe.py --node <node_id>
   python3 scripts/index_state.py check-dag
   Review the heartbeat: absent interfaces and low storage must not advertise
   capabilities that depend on them.
5. Run the sync script using the node ID. It fetches main, probes and publishes
   provisional work on the node branch. Inspect reconciliation and then run
   python3 scripts/index_state.py dump-brief --task <task_id>
   before executing an accepted task. Treat approval gates independently from
   claim acceptance. Follow AGENTS.txt on every pull.

Services
--------
Use an exclusive checkout per node, a service account with access to the
hardware, and a configured Git credential helper. Services need access to Git,
Python, the network, and any target toolchain. Replace every placeholder below
with local values, and check the sync script's usage for its node argument.
Avoid running a second poller against the same checkout.

Linux systemd: create /etc/systemd/system/agent-control-plane.service:

  [Unit]
  Description=Agent control plane poller
  After=network-online.target
  Wants=network-online.target
  [Service]
  Type=oneshot
  User=agent
  WorkingDirectory=/path/to/tracker/agent-control-plane
  ExecStart=/bin/bash /path/to/tracker/agent-control-plane/scripts/sync_and_claim.sh NODE_ID

Create /etc/systemd/system/agent-control-plane.timer:

  [Unit]
  Description=Poll the agent control plane
  [Timer]
  OnBootSec=1min
  OnUnitActiveSec=5min
  Persistent=true
  [Install]
  WantedBy=timers.target

Run sudo systemctl daemon-reload, then sudo systemctl enable --now
agent-control-plane.timer. Inspect journalctl -u agent-control-plane.service.

macOS launchd: create ~/Library/LaunchAgents/org.example.agent-control-plane.plist
with the following content, replacing paths, NODE_ID, and the label as needed:

  <?xml version="1.0" encoding="UTF-8"?>
  <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
  <plist version="1.0"><dict>
    <key>Label</key><string>org.example.agent-control-plane</string>
    <key>ProgramArguments</key><array>
      <string>/bin/bash</string>
      <string>/path/to/tracker/agent-control-plane/scripts/sync_and_claim.sh</string>
      <string>NODE_ID</string>
    </array>
    <key>WorkingDirectory</key><string>/path/to/tracker/agent-control-plane</string>
    <key>StartInterval</key><integer>300</integer>
    <key>RunAtLoad</key><true/>
  </dict></plist>

Load with launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/org.example.agent-control-plane.plist
and inspect launchctl print gui/$(id -u)/org.example.agent-control-plane.
Unload using launchctl bootout with the same domain and plist path.

Operations and limitations
--------------------------
Events in state/ and logs/ are one JSON object per line. Never rewrite, remove,
or truncate an event; record new transitions instead. Leases need renewal
before expiry and workers must stop at expiry. Keep individual files at or
below 200 KiB; rotate logs through an operator-reviewed archival process rather
than rewriting history. Put large outputs in external storage and include their
URI and SHA-256 in an event. Do not commit credentials, secrets, or private keys.

The index is rebuilt locally and is not shared. A heartbeat is a snapshot, not
proof that hardware is still attached: recheck safety at execution time.
Network partitions and racing branches can produce conflicting provisional
claims. The coordinator must refuse such merges and alert an operator; Git
alone cannot fence a previously running agent. Human approval and hardware
safety controls remain mandatory. Review service logs and stale leases.

If a lease expires while a task is blocked or awaiting approval, an operator
can review the history and append a claim_resolved event with resolution
"released" on main. This abandons the old claim and any approval; a new claim
and, if needed, a new approval are required before execution resumes.
