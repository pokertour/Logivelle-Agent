# Logivelle Agent

Collect Docker logs, Linux journal entries, rotating files and UDP syslog for [Logivelle](https://github.com/pokertour/Logivelle). Managed mode requires Logivelle 0.3.0 or later. One agent can forward multiple sources to different applications. Legacy single-source commands still use stream keys.

## Managed installation

1. Open **Administration → Agents** in Logivelle. Register the machine and save its one-time key in a private file named agent.key. Use one agent per host and a separate data directory for each. Never commit keys.
2. Copy config.example.yml to config.yml. Set server.url to your HTTPS origin, with no trailing path. Keep the token_file path for the installers below. Enable only the inputs you trust on this host.
3. Choose systemd or Compose below. The agent reports local aliases every 15 seconds. The configured host name is the one you registered on the server.
4. Refresh **Agents**, select a detected alias, select its destination application and stream, then click **Allow source**. You can also enter the alias before startup. Collection begins after authorization. A reported alias does not grant access. Each agent can write to all of its approved routes. Separate agents across trust boundaries.

### Linux service

On Debian or Ubuntu with Python 3.10+ and systemd, run from a checkout.

    sudo apt-get install python3 python3-yaml
    cp config.example.yml config.yml
    # Edit config.yml and save the agent key in agent.key with mode 0600.
    sudo ./install.sh
    systemctl is-enabled logivelle-agent
    sudo journalctl -u logivelle-agent -f

The installer creates a dedicated user, copies the scripts into /opt/logivelle-agent, installs configuration under /etc/logivelle-agent and enables the unit at boot. It restarts failed or exited processes after ten seconds. An explicit systemctl stop keeps it stopped until started or rebooted. Rerun the installer for updates. Local config.yml and agent.key replace the installed files if present. Protect or remove the original copies after installation.

Grant only necessary file or group access. Journal collection typically requires membership in systemd-journal. Docker discovery requires docker CLI and access to a trusted Docker endpoint. Membership in the docker group can grant root-equivalent privileges. Restart the service after any permission or local configuration change.

### Docker Compose

Download compose.yaml and config.example.yml, or build from a checkout. Save config.yml and agent.key as above. For the included loopback UDP mapping change the syslog bind address in config.yml to 0.0.0.0 inside the container. Host files must be mounted read-only and readable by the agent. Prefer systemd for host journal collection.

    sudo chown 10001:10001 config.yml agent.key
    sudo chmod 0400 config.yml agent.key
    docker compose pull
    docker compose up -d
    docker compose logs -f agent

On rootless Docker, use the mapped host IDs for container UID 10001. The image is published on [GHCR](https://github.com/users/pokertour/packages/container/package/logivelle-agent) as v0.3.0, latest and sha-<commit>. Private packages require docker login ghcr.io with read:packages. Compose uses restart: unless-stopped and a persistent queue volume. Docker itself must start at boot. Avoid docker compose down -v if pending logs matter.

### Docker discovery

Enable the docker discovery entry under sources. When running inside Docker, opt in to socket access using the override below. A read-only socket mount does **not** prevent privileged Docker API calls. Only use it on a trusted host. A restricted Docker endpoint with list, inspect and logs permissions is preferable.

    export DOCKER_GID=$(stat -c '%g' /var/run/docker.sock)
    docker compose -f compose.yaml -f compose.docker.yaml up -d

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

### Local inputs and remote control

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

- A single process uses one reader per active input. It polls for changes every 15 seconds. The admin snapshot marks an agent offline after 90 seconds. Detected sources are advertised aliases, not a guarantee of successful delivery. Up to 200 aliases are reported. Check service logs for input errors.
- Each line is saved in local SQLite before delivery. Backlogged logs are sent in groups of up to 50. Accepted or intentionally filtered data leaves the queue. Lost acknowledgements may cause duplicates. The local queue contains raw data before server redaction. Restrict its permissions and use encrypted storage as appropriate.
- After an initial sync, cached routes work during outages and across restarts. A full buffer rejects new lines. The configured size bounds estimated queued data, not SQLite file overhead. Oversized lines above 64 KiB, permanently rejected individual entries (413/422) and removed routes increment the discarded counter. Check this counter and free disk space.
- Each reader starts with new data. The queue protects data already committed to disk. Lines produced while readers are down, before discovery or during a pause may be missed. UDP has no delivery guarantee. Use a protected network. HTTPS is required outside loopback and redirects are refused.

## Signed collector updates

Install 0.3.0 once with install.sh or the new Compose image. Older agents cannot bootstrap themselves. For remote control use Logivelle 0.4.0 or later. The supervisor starts an unprivileged Python worker. An update replaces the Python collector, not the supervisor, Docker base, Python interpreter or system packages. Continue patching those through normal host maintenance.

### Publisher setup

Only the release maintainer performs this step. Protect release tags and review the workflow before provisioning its signing key. Generate a dedicated key once on a trusted machine outside the checkout. Do not reuse a TLS or license key. The following example requires OpenSSL and an authenticated GitHub CLI with repository secret management permission.

    umask 077
    openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out agent-signing.pem
    openssl pkey -in agent-signing.pem -pubout -out release.pub
    gh secret set AGENT_SIGNING_KEY -R pokertour/Logivelle-Agent < agent-signing.pem

Keep the private key in secure offline storage. Never put it in the Logivelle server, container or collector configuration. The release workflow signs the zipapp containing agent.py and managed.py and embeds it in a hidden release-note marker. Without this secret only bootstrap images are published. To sign offline instead, check out the exact trusted release tag, run python3 publish.py /secure/agent-signing.pem and append the resulting single HTML comment to the matching release notes. Do not edit the existing signed marker. Only one bundle should be present. The supervisor supports bundles up to 40,000 bytes compressed.

### Host setup

Distribute only the verified public key to the hosts over a trusted channel. Confirm its fingerprint out of band. On Linux install OpenSSL, place release.pub beside install.sh and rerun the installer. In Compose make release.pub readable by UID 10001 and apply the update override:

    docker compose -f compose.yaml -f compose.updates.yaml up -d

Include compose.docker.yaml as another -f option if needed. The public key defaults to /etc/logivelle-agent/release.pub. The optional update_public_key YAML field selects a different local path. Keep the queue volume and host configuration across deployments. Use a persistent local filesystem that permits code execution by the Python interpreter.

### Operation

Logivelle checks the latest stable GitHub release hourly. Its LOGIVELLE_GITHUB_TOKEN needs read-only Contents access to the agent repository when private. Administration → Agents configures manual batches, automatic installation or a weekly one-hour UTC window. The host pulls jobs through authenticated outbound sync. Manual updates override scheduling. A failed automatic version requires a manual retry or newer version.

The supervisor checks the local public key, signature and increasing version before starting the candidate. A trial requires two successful control syncs within 90 seconds. A crash, timeout or interrupted trial returns to the previous version. A failed signature never activates. Health checks verify control connectivity, not all downstream log sources. Check source health separately. A full restart restarts the worker and all readers, leaving the supervisor, host and durable queue intact. No shell commands or arbitrary download URLs are accepted from the control plane.

## Legacy mode

Use Python 3.10+ with a stream key and one input. These commands do not use managed routing, the persistent queue or remote supervision.

    export LOGIVELLE_URL=https://logs.example.org
    export LOGIVELLE_KEY_FILE=/etc/logivelle/stream.key
    printf 'Connection test\n' | python3 agent.py --stdin
    python3 agent.py --file /var/log/nginx/error.log
    python3 agent.py --unit nginx.service
    python3 agent.py --docker my-container
    python3 agent.py --syslog 5514

Install PyYAML for managed mode or tests. Run python3 -m unittest.
