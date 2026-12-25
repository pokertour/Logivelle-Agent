#!/usr/bin/env python3
"""Forward one selected source to one Logivelle stream."""
import argparse
import http.client
import json
import os
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit


def endpoint(origin, context=None):
    url = urlsplit(origin)
    if not url.hostname or url.username or url.password or url.path.strip("/") or url.query or url.fragment:
        raise ValueError("Set LOGIVELLE_URL to the instance origin")
    if url.scheme == "https":
        return http.client.HTTPSConnection(url.hostname, url.port, timeout=10, context=context)
    if url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1"):
        return http.client.HTTPConnection(url.hostname, url.port, timeout=10)
    raise ValueError("HTTPS required outside loopback")


def send(client, key, line):
    body = json.dumps({"logs": [line]}, ensure_ascii=False).encode()
    for attempt in range(6):
        try:
            client.request("POST", "/api/v1/logs/batch", body, {
                "Content-Type": "application/json", "Accept": "application/json",
                "Authorization": "Bearer " + key})
            response = client.getresponse()
            data = response.read(4096)
            if response.status == 201:
                result = json.loads(data)
                if result.get("accepted", 0) + result.get("excluded", 0) == 1:
                    return
                raise RuntimeError("Unexpected ingestion response")
            if response.status != 429 and response.status < 500:
                raise RuntimeError("Ingestion rejected: HTTP %d" % response.status)
            delay = 60 if response.status == 429 else 2 ** attempt
        except (OSError, http.client.HTTPException):
            delay = 2 ** attempt
        client.close()
        if attempt < 5:
            print("Delivery delayed, retrying in %ds" % delay, file=sys.stderr)
            time.sleep(delay)
    raise RuntimeError("Delivery failed after six attempts")


def source(args):
    if args.syslog:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((args.bind, args.syslog))
            while True:
                yield sock.recv(65536)
    elif args.stdin:
        yield from sys.stdin.buffer
    else:
        if args.file:
            cmd = ["tail", "-n", "0", "-F", "--", args.file]
        elif args.docker:
            cmd = ["docker", "logs", "--tail", "0", "--follow", "--", args.docker]
        else:
            cmd = ["journalctl", "--follow", "--lines=0", "--output=short-iso", "--unit", args.unit]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT if args.docker else None,
                              env={k: v for k, v in os.environ.items() if k != "LOGIVELLE_KEY"}) as proc:
            try:
                yield from proc.stdout
                if proc.wait():
                    raise RuntimeError("Source command failed")
            finally:
                if proc.poll() is None:
                    proc.terminate()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--windows-channel", choices=["Application", "System"])
    parser.add_argument("--state-dir")
    group.add_argument("--stdin", action="store_true")
    group.add_argument("--config", help="Managed YAML configuration")
    for option in ("file", "docker", "unit"):
        group.add_argument("--" + option)
    group.add_argument("--syslog", type=int)
    parser.add_argument("--bind", default="127.0.0.1")
    args = parser.parse_args()
    if args.config:
        if "LV_RUNTIME" not in os.environ:
            from launcher import supervise
            sys.exit(supervise(["--config", args.config]))
        from managed import run
        return run(args.config, endpoint)
    if args.syslog is not None and not 1 <= args.syslog <= 65535:
        parser.error("Invalid port")
    client = endpoint(os.getenv("LOGIVELLE_URL", ""))
    key = os.environ.pop("LOGIVELLE_KEY", "")
    if os.getenv("LOGIVELLE_KEY_FILE"):
        with open(os.environ["LOGIVELLE_KEY_FILE"]) as file:
            key = file.read().strip()
    if not key or not key.isascii() or not key.isprintable():
        parser.error("Set LOGIVELLE_KEY_FILE or LOGIVELLE_KEY")
    if args.windows_channel:
        if os.name != "nt" or not args.state_dir:
            parser.error("Windows Event Log requires Windows and --state-dir")
        from windows_events import follow
        return follow(args.windows_channel, args.state_dir, lambda line: send(client, key, line))
    for raw in source(args):
        line = raw.decode(errors="replace").rstrip("\r\n")
        if not line.strip():
            continue
        if len(line.encode()) > 65536:
            print("Skipped oversized log", file=sys.stderr)
            continue
        send(client, key, line)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, AttributeError) as error:
        sys.exit(str(error) if isinstance(error, RuntimeError) else "Check source, URL and server response")
