# Logivelle Agent

Forward logs to [Logivelle](https://github.com/pokertour/Logivelle) with Python 3.10+ and no pip dependencies. Run one process per source and stream. Save the stream key in a file readable only by the agent.

    export LOGIVELLE_URL=https://logs.example.org
    export LOGIVELLE_KEY_FILE=/etc/logivelle/stream.key
    printf 'Connection test\n' | python3 agent.py --stdin

Choose one command on the sending host.

    python3 agent.py --file /var/log/nginx/error.log
    python3 agent.py --unit nginx.service
    python3 agent.py --docker my-container
    python3 agent.py --syslog 5514

File mode follows rotations using tail -F. Journal and Docker modes use the host CLI and start with new lines only. Docker includes stderr. Use a trusted Docker operator account. Avoid mounting the Docker socket inside containers. Syslog receives raw UDP datagrams on 127.0.0.1 by default. Only override --bind on a protected network. Configure parsing in the Logivelle stream.

For containerized stdin, run docker build -t logivelle-agent . then pipe logs into the following command. The key must be readable by UID 65534.

    docker run --rm -i -e LOGIVELLE_URL -e LOGIVELLE_KEY_FILE=/key -v "$LOGIVELLE_KEY_FILE:/key:ro" logivelle-agent

HTTPS is mandatory outside loopback. Redirects are rejected. LOGIVELLE_KEY is an alternative to the key file. The agent sends one request per line, skips blanks and reports lines exceeding 64 KiB. It retries network failures, 429 and 5xx up to five times, then exits. Use a service supervisor. There is no disk spool or replay. Lost acknowledgements may cause duplicates and UDP or restarts may lose logs. Size traffic for the server rate limit. Run python3 -m unittest for tests.
