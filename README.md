# Logivelle Agent

[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Collect Docker logs, Linux journal entries, rotating files and UDP syslog for [Logivelle](https://github.com/pokertour/Logivelle). Managed mode requires Logivelle 0.9.0 or later for signed enrollment. One agent can forward multiple sources to different applications. Legacy single-source commands still use stream keys.

## Managed installation

**New installations require Logivelle 0.15+ for central mode.** Register a host in Administration → Agents and copy the systemd or Compose command. The only required local information is the server address and enrollment credential. The generated bootstrap file has no collection rules. Enable inputs in Logivelle, then map discovered sources to streams. Existing sources-based installations retain their configuration on upgrade. To migrate, back up config.yml, keep connection and buffer settings, replace sources with `mode: central`, restart and review mappings. Legacy aliases can differ from inventory IDs. Allow queued events to drain first.

1. In **Administration → Agents**, register one agent per host and keep its one-time key private.
2. Install the service below or use Compose. Enable only trusted local inputs.
3. Refresh **Agents**, expand the host, select a detected alias and its destination stream, then choose **Allow source**. Agents sync every 15 seconds. No stream key is needed. Separate agents across trust boundaries.

### Linux service

On Debian or Ubuntu with Python 3.10+ and systemd, use a private directory. Download only the installer. Inspect it before running it with sudo. It fetches the pinned scripts, service unit and template over HTTPS and checks their SHA-256 digests.

    sudo apt-get install wget python3 python3-yaml python3-cryptography
    mkdir -m 700 logivelle-install && cd logivelle-install
    wget -O install.sh https://raw.githubusercontent.com/pokertour/Logivelle-Agent/v0.16.0/install.sh
    sh install.sh --prepare https://logs.example.org
    # In Bash, paste the agent key at the hidden prompt.
    (umask 077; read -rsp 'Agent key: ' key && printf '%s\n' "$key" > agent.key)
    sudo sh install.sh
    systemctl is-enabled logivelle-agent
    sudo journalctl -u logivelle-agent -f

Installation creates the logivelle-agent service account, installs scripts in /opt/logivelle-agent and configuration in /etc/logivelle-agent, then enables automatic startup and restart. Remove the staging copy of agent.key after installation. To upgrade, run the new installer in a fresh directory without --prepare. Existing configuration and keys are retained unless replacements are supplied. The persistent queue lives in /var/lib/logivelle-agent.

#### Reading SSH logs from journald

Enable Journald in Collector settings, then map ssh.service or sshd.service to a stream after discovery.

The service user needs journal read access. The systemd-journal group allows reading other system logs as well. If authorized, grant this permission **after installation**, restart the service and test using its account.

    sudo usermod -aG systemd-journal logivelle-agent
    sudo systemctl restart logivelle-agent
    sudo -u logivelle-agent journalctl -u ssh.service -n 3 --no-pager
    sudo journalctl -u logivelle-agent -n 50 --no-pager

After mapping the unit, generate a new SSH event. The collector follows new lines only. A restricted journal can look empty even when journalctl exits successfully. Check the agent log for denied, missing, unavailable or delayed routes. File sources need read access and directory traversal permission. ProtectHome restricts home directories. Docker needs the CLI and socket access. Docker group membership can grant root-equivalent privileges.

### Clean up a previous Linux installation

Download the current installer into an empty private directory as above. Inspect it, then run:

    sudo sh install.sh --cleanup

This stops collection immediately, disables the systemd service and removes its unit and the installed scripts and verifier. It can run twice. It leaves the service account and its group memberships, /etc/logivelle-agent, /var/lib/logivelle-agent, custom buffers, managed runtime, local installer files and server registration intact. It does not touch Docker or unrelated files. For permanent retirement, revoke the agent in Logivelle and review retained credentials and permissions.

To reinstall with existing settings, run sudo sh install.sh from that directory without local config.yml or agent.key overrides. Skip --prepare. Verify with systemctl is-active logivelle-agent.

### Docker Compose

Download compose.yaml and config.example.yml, or build from a checkout. Save config.yml and agent.key as above. The included Compose file publishes UDP 5514 on host loopback. Syslog remains inactive until enabled and mapped. Host files must be mounted read-only and readable by the agent. Prefer systemd for host journal collection.

    sudo chown 10001:10001 config.yml agent.key
    sudo chmod 0400 config.yml agent.key
    docker compose pull
    docker compose up -d
    docker compose logs -f agent

On rootless Docker, use the mapped host IDs for container UID 10001. The image is published on [GHCR](https://github.com/users/pokertour/packages/container/package/logivelle-agent) as v0.16.0, latest and sha-<commit>. Private packages require docker login ghcr.io with read:packages. Compose uses restart: unless-stopped and a persistent queue volume. Docker itself must start at boot. Avoid docker compose down -v if pending logs matter.

### Docker discovery

With [Logivelle 0.15+](https://github.com/pokertour/Logivelle#managed-source-inventory), use the Docker override below alongside compose.yaml and docker-read.cfg. Enable Docker in the admin panel after starting the proxy. For an existing label-based installation, replace the Docker discovery entry with the inventory entry below to switch modes. Keep the previous aliases until their queues are empty.

    export DOCKER_GID=$(stat -c '%g' /var/run/docker.sock)
    docker compose -f compose.yaml -f compose.docker.yaml up -d

The agent connects to a private HAProxy endpoint. Only the proxy mounts the Docker socket. It permits GET and HEAD for version, ping, container listing, inspection and logs. A read-only socket mount by itself does not restrict Docker API operations. Inspection can expose environment variables to the agent. Treat the proxy and agent as trusted, keep this network isolated and never publish port 2375.

For a native installation see [Docker with systemd](#docker-with-systemd). The following example is for legacy installations without central mode only.

    sources:
      - type: docker
        inventory: true
      - type: journald
        inventory: true
      - type: file
        inventory: true
        path: /var/log/nginx/*.log

Journald inventory requires systemctl and permission to read the journal (usually the systemd-journal group). Files require directory traversal and read permissions. Use a separate trusted glob for Apache or Laravel logs. Never point a glob at a directory writable by untrusted users. Avoid overlapping globs and Docker entries.

Every 15 seconds by default, the agent reports up to 1000 source aliases and selected metadata. Docker includes stopped containers, image names, state and Compose projects. No new reader starts before the instance administrator associates a source under **Administration → Agents**. Previously approved routes continue during server outages. Compose identities use the project, service and replica number, with container name as fallback. Reusing an identity reuses its authorization. Missing sources retain their mappings. Ignored sources remain hidden until restored.

The default reads new lines only. Docker routes can request 5 minutes, 1 hour or 24 hours once per route and container ID, with stdout, stderr or both. Docker merges output for TTY containers. The initial window is best effort, not a durable cursor. Recreating a route may replay data. Select a logging driver supported by docker logs.

### Legacy label-based discovery

Use `discovery: true` instead of `inventory: true` for explicitly labeled containers.

Example service labels on a monitored application:

    services:
      redis:
        image: redis:alpine
        labels:
          logivelle.enable: "true"
          logivelle.application: "Infrastructure"
          logivelle.stream: "redis"
          logivelle.environment: "production"

Authorize the alias Infrastructure/redis in Logivelle. Names are case-sensitive. An optional logivelle.source label overrides that alias. The environment label overrides the parsed environment. Container names are recorded in event context under _agent.origin. Only running, opted-in containers are discovered. A static docker source can name a single container without labels. Use one discovery entry and avoid overlapping static inputs.

### Central collector settings

Upgrade [Logivelle](https://github.com/pokertour/Logivelle) to 0.15.0 first, then upgrade the managed agent to 0.9.0 or later. Open **Administration → Agents**, expand a host and open **Collector settings**. Only instance administrators can change these settings. Save and wait for the agent to acknowledge the revision. Offline agents catch up on their next sync. You can restore the previous revision or restore any of the last 20 saved revisions as a new version.

- Set the sync interval (10–30 seconds), batch size (1–50 events), default environment for sources without an explicit value and queue budget (10–100% of local capacity).
- Disable collection by type (Docker, journald, files or syslog). Queued events continue to drain. Reducing the budget preserves queued events but new entries may be dropped while full.
- Docker and Journald are offered when available. Syslog uses loopback UDP 5514 on Linux. See File discovery below for central patterns. Enabling a type activates all its standby entries. Only locally approved paths and permitted services are accessible. Associate discovered sources with streams separately.

Remote settings apply live and persist in the queue database without editing config.yml. Credentials, TLS, directory grants, units, permissions and listening ports stay local. Invalid changes are rejected and the last valid settings remain in effect.

### Docker access

#### Docker with systemd

For a native Linux installation, check that the Docker CLI is installed on the agent host. Prefer a private, restricted Docker API proxy. If you already have one, set `DOCKER_HOST` to its actual endpoint and grant access to that endpoint only.

For direct access to a **rootful Docker daemon**, verify the socket and its group first:

```bash
command -v docker
stat -c '%A %U:%G %n' /var/run/docker.sock
sudo systemctl edit logivelle-agent.service
```

Only use the following override on a trusted host where the socket belongs to the docker group. This grants the service root-equivalent Docker access. It does not add the account to the group for other sessions. Paste the block above the editor's discard marker, replacing any previous Docker endpoint:

```ini
[Service]
Environment=DOCKER_HOST=unix:///var/run/docker.sock
SupplementaryGroups=docker
```

Save the override and reload the service:

```bash
sudo systemctl daemon-reload
sudo systemctl restart logivelle-agent
sudo systemctl is-active logivelle-agent
sudo journalctl -u logivelle-agent -n 30 --no-pager
```

In **Administration → Agents → Collector settings**, enable Docker, apply the revision and wait for sync. Associate each required container with a stream. Only running containers start readers. If Docker remains unavailable, check the CLI, socket ownership and service logs. For rootless Docker use the actual user socket and its permissions. Compose installations use the private proxy override instead of this systemd configuration.

### File discovery

With Logivelle 0.22+ and central mode, enable Files and enter up to 16 absolute patterns, one per line. Examples:

    /var/log/*.log
    /var/log/nginx/access.log
    /var/log/syslog

The wildcard applies to the filename only. Use plain ASCII filenames ending in .log or the exact names syslog, messages or secure. Hidden entries, links and archives such as app.log.1 and app.log.gz are excluded. The scan inspects at most 10,000 entries per pattern and shares a 1,000-source catalog. Check the match counts before associating a source.

The default local boundary is /var/log. Existing allowed_files installations keep their old grants. To override the boundary, set a top-level `file_roots: ["/var/log", "/srv/site/logs"]` in config.yml and restart once. Use dedicated log directories only. An empty list disables remote patterns. Existing local allowed_files entries remain independent. Grant folder listing, traversal and file read access to logivelle-agent, including after rotation. In Compose mount only required folders read-only, e.g. `/var/log/nginx:/var/log/nginx:ro` under agent volumes, readable by UID 10001. Without a mount /var/log refers to the container.


### Legacy local inputs and remote control (without central mode)

    server:
      url: https://logs.example.org
      token_file: /etc/logivelle-agent/agent.key
    buffer:
      directory: /var/lib/logivelle-agent
      max_size: 500MB
    sources:
      - type: docker
        discovery: true
      - type: file
        name: web-errors
        path: /var/log/nginx/*.log
      - type: journald
        units: [nginx.service, ssh.service]
      - type: syslog
        name: local-syslog
        port: 5514

Allow the exact aliases web-errors, nginx.service, ssh.service and local-syslog on the server. File globs share their source alias. UDP defaults to loopback. A remote administrator can authorize, pause, resume or remove routes and rotate or revoke the agent key. Remote rules cannot specify commands, local files or new listeners. Pausing stops readers and holds queued data. Removing a route discards its pending data at the next successful sync. Recreating it gives it a new ID. Rotation requires replacing agent.key and restarting. Use the same registered agent and server URL to reuse its queue. Revocation stops server acceptance immediately. Retire the local spool securely when decommissioning.

### Delivery semantics

- A single process uses one reader per active input. It polls for changes every 15 seconds. The admin snapshot marks an agent offline after 90 seconds. Detected sources are advertised aliases, not a guarantee of successful delivery. Up to 1000 aliases and 200 route health reports are sent. Check service logs for input errors.
- Each line is saved in local SQLite before delivery. Backlogged logs are sent in groups of up to 50. Accepted or intentionally filtered data leaves the queue. With Logivelle 0.20+ and managed agent 0.12+, retries reuse a persistent batch ID and body across restarts. The server remembers receipts for seven days per route. Older servers, longer outages and upstream replays can still produce duplicates. The local queue contains raw data before server redaction. Restrict its permissions and use encrypted storage as appropriate.
- After an initial sync, cached routes work during outages and across restarts. A full buffer rejects new lines. The configured size bounds estimated queued data, not SQLite file overhead. Oversized lines above 64 KiB, permanently rejected individual entries (413/422) and removed routes increment the discarded counter. Check this counter and free disk space.
- New routes start live unless Docker history is configured. Managed readers resume from local checkpoints. The queue protects data already committed to disk. Data removed upstream before replay, produced before discovery or written during an intentional pause may be missed. UDP has no delivery guarantee. Use a protected network. HTTPS is required outside loopback and redirects are refused.

## Signed collector updates

### Host setup

Use Logivelle 0.9.0+ and bootstrap Agent 0.5.0+ once on Linux x86-64 or ARM64. Existing systemd hosts can download the installer above in a new private directory and run sudo sh install.sh without --prepare. This reuses the installed key, configuration and buffer. Docker users should pull the new image and recreate the container with its existing queue volume. Remove the old compose.updates.yaml override. No release key or GitHub login is needed. The agent authentication key remains necessary.

### Publisher setup

Protect release tags and review changes to .github/workflows/image.yml. GitHub Actions uses OIDC and GitHub Artifact Attestations on this public repository. The release includes the worker and its Sigstore bundle. CI verifies the real artifact and rejects a modified copy before publishing the release.

The installer fetches a SHA-256 pinned GitHub CLI into the private application directory. The image includes it too. Verification uses the packaged trusted-root.jsonl offline. Maintainers should periodically refresh it with gh attestation trusted-root, update pinned installer hashes and ship a new supervisor before trust roots rotate. Update the supervisor and verifier separately from the worker.

### Operation

Logivelle checks the latest stable GitHub release hourly. Its LOGIVELLE_GITHUB_TOKEN needs read-only Contents access to the agent repository when private. Administration → Agents configures manual batches, automatic installation or a weekly one-hour UTC window. The host pulls jobs through authenticated outbound sync. Manual updates override scheduling. A failed automatic version requires a manual retry or newer version.

The supervisor checks the artifact digest, Sigstore proof, exact workflow identity, GitHub-hosted runner, tag and increasing version before starting the candidate. A trial requires two successful control syncs within 90 seconds. A crash, timeout or interrupted trial returns to the previous version. A failed signature never activates. Health checks verify control connectivity, not all downstream log sources. Check source health separately. A full restart restarts the worker and all readers, leaving the supervisor, host and durable queue intact. No shell commands or arbitrary download URLs are accepted from the control plane.

## Legacy mode

Use Python 3.10+ with a stream key and one input. These commands do not use managed routing, the persistent queue or remote supervision.

    export LOGIVELLE_URL=https://logs.example.org
    export LOGIVELLE_KEY_FILE=/etc/logivelle/stream.key
    printf 'Connection test\n' | python3 agent.py --stdin
    python3 agent.py --file /var/log/nginx/error.log
    python3 agent.py --unit nginx.service
    python3 agent.py --docker my-container
    python3 agent.py --syslog 5514

Install PyYAML cryptography for managed mode or tests. Run python3 -m unittest.

## Signed enrollment and migration

Upgrade Logivelle to 0.20.0 first. Install the 0.6.0 supervisor manually once with python3-cryptography, or recreate the Docker container using v0.16.0 and the same persistent data volume. Keep the existing configuration and queue. Older supervisors cannot install this generation remotely.

Existing lv_agent_ credentials continue in legacy bearer mode only on standard streams. To migrate, rotate the key of the **same host** in Administration → Agents, replace agent.key with the new lv_enroll_ token and restart within one hour. For systemd use sudoedit /etc/logivelle-agent/agent.key then sudo systemctl restart logivelle-agent. Preserve the file permissions. Rotation immediately invalidates the previous credential. For a fresh install use the enrollment token directly. Keep agent.key in place after enrollment as a stable local identifier.

The agent creates a private Ed25519 key (0600) inside the buffer directory. Only its public key is registered. Protect that volume and never copy it across hosts. A compromised enrollment token can be claimed before first use. Compare the SHA-256 fingerprint shown in the admin panel with the fingerprint printed by the local service at startup before granting sources. If the private key is lost or compromised, rotate again. Retired private keys are no longer accepted by the server.

Keep the clock synchronized within two minutes. Sync and delivery requests use fresh signed nonces, without unsigned fallback. A 401 can indicate an expired token, invalid identity or clock skew. A 403 can indicate a disallowed network, route or certificate. For strict streams configure server.client_cert and server.client_key as readable PEM file paths, mount them read-only and use HTTPS. See [server policy and proxy setup](https://github.com/pokertour/Logivelle/blob/main/docs/ingestion-security.md). Single-source legacy commands still require a standard stream.

## Hybrid enrollment

Hybrid signing is optional. Upgrade [Logivelle to 0.10.0](https://github.com/pokertour/Logivelle/blob/main/docs/ingestion-security.md#hybrid-signatures) first. Use Agent 0.6.0 or later. Both hosts need /usr/bin/openssl 3.5+ with ML-DSA-65 support. The current Docker images include it. A remote collector update alone does not install system dependencies.

1. Check that the command below prints ML-DSA-65 on each host. If unavailable, keep Ed25519 or deploy the new Docker images before rotating.
2. In Administration → Agents choose Hybrid during registration or key rotation. Rotation revokes the existing credential immediately. Save the single-use lv_hybrid_ token in agent.key and restart within one hour. Retain the same protected queue volume.
3. Compare both SHA-256 fingerprints printed at startup against the agent panel. Confirm hybrid status on a new log before requiring Hybrid or Hybrid + mTLS on the stream. All routes of this agent now carry both signatures, even on standard streams.

~~~sh
/usr/bin/openssl list -signature-algorithms | grep ML-DSA-65
~~~

The agent generates both private keys locally inside the buffer directory (0600). Protect the entire directory. Never share or clone a volume between hosts. Each sync and batch has one Ed25519 and one ML-DSA-65 signature, even when multiple events are sent. There is no automatic fallback. If requests fail, check gateway header limits (allow at least 8 KiB per header), time synchronization, OpenSSL and key permissions. To revert, relax hybrid-only stream policies first and rotate with Hybrid unchecked.


### Rotation and container replacement

Managed Agent 0.10+ saves the read position and queued record in one SQLite transaction. Preserve the queue volume across upgrades. The first run after upgrading has no earlier cursor. Legacy CLI readers and UDP syslog have no replay.

- Files resume by device, inode, byte position and a fingerprint of the preceding bytes. The reader waits for a newline, drains the open file on rename and starts a replacement at zero. Prefer rename and reopen with unchanged permissions. Truncation and rapid rewrites can lose lines. Unread bytes in an archive rotated while offline cannot be recovered. Avoid globs that include archives.
- Journald uses the last journal cursor for each unit. Keep persistent journal storage long enough to cover outages. Vacuumed entries cannot be recovered.
- Docker uses timestamps with per-message counts at the inclusive boundary. The same container can keep emitting identical messages. Stable route and origin names allow replay across container replacements. An explicit history window applies to each new container ID. Old container logs must still exist to read them.

Pausing a route clears its checkpoint on synchronization. Replay depends on upstream retention, stable timestamps and available queue capacity. A full queue pauses checkpointed readers until a later sync. Keep enough history upstream for recovery. Oversized lines, lines larger than the entire buffer and UDP overflow can still be dropped. These checkpoints prevent replay duplicates at the reader. A lost HTTP acknowledgement can still cause delivery duplicates.

### Offline diagnostics and recovery

Managed agent 0.14 shares a retry timer across routes when a network operation fails. Retries use randomized exponential delays capped at 60 seconds. A successful sync clears the delay. HTTP delivery rejections retain per-route retries. Collection continues within the configured disk buffer. Keep the queue volume across upgrades.

Upgrade [Logivelle](https://github.com/pokertour/Logivelle) to 0.20.0 and the managed agent to 0.13.0. A previously enrolled agent uses cached settings, stream bindings and reader positions after a disconnected restart. A first installation needs a successful sync. A 401 or 403 stops collection and clears cached bindings until access is restored.

The local queue retains the last 500 unacknowledged diagnostic transitions across restarts. Up to 40 are sent per sync, with event IDs to handle retries. Reports use fixed codes and counts without raw errors, credentials or command output. Route checks rotate through up to 200 mappings per report. Permission checks are best effort. A file hidden by directory permissions can appear missing. The first successful sync after an outage is followed by a connection recovery record on the next sync.

In **Administration → Agents** expand the host and inspect its history. Run a diagnostic on a mapped source for access checks. Use the suggested commands on the host after reviewing the permissions they grant. The buffer panel includes the oldest queued timestamp when known, losses since the previous acknowledgement and a rough forecast based on recent net growth. Entries queued before this upgrade have no timestamp.

**Upgrading from 0.10.0**. A cursor could overwrite the in-memory sync credential and cause authentication failures. If remote updates are unavailable, rerun the new Linux installer in a fresh directory without --prepare, or recreate the Compose service with the new image. Keep the existing identity, bootstrap file and data volume. No key rotation is required for this fix.

## Windows Event Log

Standalone Windows 10/11 or Windows Server sender for **Application** or **System**. Use Python 3.10+, HTTPS and one standard API stream with the JSON parser per channel. This mode does not enroll as a Linux managed host or run remote updates. Download both files from the same release.

```powershell
$base = 'https://raw.githubusercontent.com/pokertour/Logivelle-Agent/v0.16.0'
Invoke-WebRequest "$base/agent.py" -OutFile agent.py
Invoke-WebRequest "$base/windows_events.py" -OutFile windows_events.py
$env:LOGIVELLE_URL = 'https://logs.example.org'
$env:LOGIVELLE_KEY_FILE = 'C:\Logivelle\secrets\application.key'
python C:\Logivelle\agent.py --windows-channel Application --state-dir C:\Logivelle\state
```

Save the files in C:\Logivelle. Use a dedicated account with Event Log Readers access, read-only access to the scripts and token, and write access only to the private state directory. Keep the stream key in the ACL-protected file. For startup, configure Task Scheduler to run the command at boot with the same environment variables set for that account, restart on failure and disallow overlapping instances. Use distinct state directories for different destinations. First launch starts at the end. On restart the sender reads after the last acknowledged record. The local Windows log provides retention during outages. Clearing or overwriting records can lose events and a crash before checkpointing can duplicate one. Only the provider, event metadata and up to twelve bounded data fields are forwarded. Review sensitive fields before enabling.

## License

The original code and documentation are available under the [MIT License](LICENSE). Keep the copyright and permission notice with copies or substantial portions of the software. Third-party components retain their own licenses. See the [Logivelle name and logo policy](https://github.com/pokertour/Logivelle/blob/main/TRADEMARKS.md).

## Source check before association

Use Logivelle 0.47 or newer and managed agent 0.16 or newer. In **Administration → Agents**, expand the host, select **Associate**, then **Check source and preview**. Only an instance administrator can request a check. Allow one normal sync plus a short return sync. A pending request expires after two minutes. One check per host can be outstanding.

The host resolves an exact local inventory alias, checks readability and samples up to three lines within a 16 KiB limit from a regular file, a Docker container or a systemd unit. No arbitrary path or command is accepted. Only format, severity, byte counts and diagnostic flags are returned. This does not move a cursor, enroll a source or send message text. A duplicate warning identifies another configured route to the same local input specification. It cannot recognize a second host or a copy of the same log in another file.

File discovery checks approved patterns each sync. A new matching readable file appears without a restart. Check the service account's read and directory traversal permissions, Docker endpoint and journal group if a source is missing. Image and filename suggestions are hints. Confirm the application, parser and destination before enabling collection.
