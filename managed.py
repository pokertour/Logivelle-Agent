"""Managed collector. Only locally selected inputs can be opened."""
import datetime
import stat
import glob
import base64
import tempfile
import hashlib
import secrets
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import yaml

VERSION = "0.16.0"


def capacity(value):
    match = re.fullmatch(r"([1-9]\d*)(KB|MB|GB)", str(value).upper())
    if not match:
        raise ValueError("Use a size such as 500MB")
    return int(match[1]) * 1024 ** {"KB": 1, "MB": 2, "GB": 3}[match[2]]


class Spool:
    def __init__(self, path, limit, owner):
        self.lock = threading.Lock()
        self.limit = limit
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS queue(id INTEGER PRIMARY KEY, route INTEGER,
                origin TEXT, env TEXT, line TEXT, size INTEGER);
            CREATE INDEX IF NOT EXISTS route_idx ON queue(route,id);
            CREATE TABLE IF NOT EXISTS diagnostics(uid TEXT PRIMARY KEY, at INTEGER,
                route INTEGER, kind TEXT, code TEXT, count INTEGER);
            CREATE TABLE IF NOT EXISTS state(name TEXT PRIMARY KEY, value TEXT);
        """)
        if "queued_at" not in {col[1] for col in self.db.execute("PRAGMA table_info(queue)")}:
            self.db.execute("ALTER TABLE queue ADD COLUMN queued_at INTEGER")
        if self.get("owner", owner) != owner:
            raise ValueError("Use a separate spool for each server and agent")
        self.set("owner", owner)
        self.used = self.db.execute("SELECT coalesce(sum(size),0) FROM queue").fetchone()[0]

    def get(self, name, default):
        with self.lock:
            row = self.db.execute("SELECT value FROM state WHERE name=?", (name,)).fetchone()
            return json.loads(row[0]) if row else default

    def set(self, name, value):
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (name, json.dumps(value)))

    def drop(self, count=1):
        self.db.execute("""INSERT INTO state VALUES('dropped',?)
            ON CONFLICT(name) DO UPDATE SET value=value+excluded.value""", (count,))

    def put(self, route, origin, env, raw, checkpoint=None):
        line = raw.decode(errors="replace").rstrip("\r\n")
        size = len(line.encode()) + len(origin.encode()) + len(env.encode()) + 64
        with self.lock:
            with self.db:
                if (checkpoint and line.strip() and len(line.encode()) <= 65536
                        and size <= self.limit < self.used + size):
                    # Restart the reader at the last committed cursor on the next sync.
                    raise BufferError("Spool at capacity")
                if checkpoint:
                    self.db.execute("INSERT OR REPLACE INTO state VALUES(?,?)",
                                    (checkpoint[0], json.dumps(checkpoint[1])))
                if not line.strip():
                    return
                if len(line.encode()) > 65536 or self.used + size > self.limit:
                    self.drop()
                    return
                self.db.execute("INSERT INTO queue(route,origin,env,line,size,queued_at) VALUES(?,?,?,?,?,?)",
                                (route, origin, env, line, size, int(time.time())))
            self.used += size

    def transition(self, topic, status, route=0, kind="agent", count=0):
        """Only persist state changes. Never forward a command, exception or log line."""
        name = f"diagnostic:{topic}:{route}"
        with self.lock, self.db:
            row = self.db.execute("SELECT value FROM state WHERE name=?", (name,)).fetchone()
            if row and json.loads(row[0]) == status:
                return
            self.db.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (name, json.dumps(status)))
            if topic == "connection" and status == "online" and row:
                high = self.db.execute("SELECT max(id) FROM queue").fetchone()[0]
                if high:
                    self.db.execute("INSERT OR REPLACE INTO state VALUES('backlog',?)", (json.dumps([high,0]),))
            if not row and status in ("online", "normal", "running", "drained"):
                return
            self.db.execute("INSERT INTO diagnostics VALUES(?,?,?,?,?,?)",
                            (secrets.token_hex(16), int(time.time()), route, kind, status, count))
            self.db.execute("DELETE FROM diagnostics WHERE rowid <= (SELECT rowid FROM diagnostics ORDER BY rowid DESC LIMIT 1 OFFSET 500)")

    def snapshot(self):
        now = int(time.time())
        with self.lock:
            rows = self.db.execute("SELECT * FROM diagnostics ORDER BY rowid LIMIT 40").fetchall()
            oldest = self.db.execute("SELECT queued_at FROM queue ORDER BY id LIMIT 1").fetchone()
            used, limit = self.used, self.limit
        previous = self.get("buffer_sample", [now, used])
        elapsed = now - previous[0]
        if elapsed >= 60 or elapsed < 0 or not self.get("buffer_sample", None):
            self.set("buffer_sample", [now, used])
        growth = used - previous[1]
        eta = (max(0, limit-used)*elapsed//growth if growth > 0 and elapsed >= 5 else None)
        dropped = self.get("dropped", 0)
        return dict(events=[dict(zip(("uid","at","route","kind","code","count"), row)) for row in rows],
                    oldest=oldest[0] if oldest else None, eta=min(eta, 2147483647) if eta is not None else None,
                    lost=max(0,dropped-self.get("reported_drops",0)), total=dropped)

    def acknowledge(self, report, receipt):
        expected = report["events"][-1]["uid"] if report["events"] else "empty"
        if receipt != expected:
            return
        with self.lock, self.db:
            self.db.executemany("DELETE FROM diagnostics WHERE uid=?", [(e["uid"],) for e in report["events"]])
            self.db.execute("INSERT OR REPLACE INTO state VALUES('reported_drops',?)",(report["total"],))

    def count(self):
        with self.lock:
            return self.db.execute("SELECT count(*) FROM queue").fetchone()[0]

    def batch(self, route, limit=50):
        with self.lock:
            rows = self.db.execute("SELECT id,origin,env,line,size FROM queue WHERE route=? ORDER BY id LIMIT ?",
                                   (route, limit)).fetchall()
        group = []
        total = 0
        for row in rows:
            total += len(json.dumps(row[3], ensure_ascii=False).encode()) + 2
            if row[1:3] != rows[0][1:3] or total > 510000:
                break
            group.append(row)
        return group

    def remove(self, rows, rejected=False, route=None):
        with self.lock:
            with self.db:
                if route is not None:
                    self.db.execute("DELETE FROM state WHERE name=?", ("delivery:"+str(route),))
                if rejected:
                    self.drop(len(rows))
                self.db.executemany("DELETE FROM queue WHERE id=?", [(r[0],) for r in rows])
                replay = self.db.execute("SELECT value FROM state WHERE name='backlog'").fetchone()
                if replay:
                    high, sent = json.loads(replay[0])
                    if not rejected:
                        sent += sum(r[0] <= high for r in rows)
                    if self.db.execute("SELECT 1 FROM queue WHERE id<=? LIMIT 1", (high,)).fetchone():
                        self.db.execute("UPDATE state SET value=? WHERE name='backlog'", (json.dumps([high,sent]),))
                    else:
                        self.db.execute("DELETE FROM state WHERE name='backlog'")
                        if sent:
                            self.db.execute("INSERT INTO diagnostics VALUES(?,?,?,?,?,?)",
                                            (secrets.token_hex(16), int(time.time()), 0, "agent", "drained", sent))
            self.used -= sum(r[4] for r in rows)

    def retire(self, valid):
        with self.lock:
            removed = 0
            with self.db:
                for route, count, size in self.db.execute("SELECT route,count(*),sum(size) FROM queue GROUP BY route").fetchall():
                    if route not in valid:
                        self.db.execute("DELETE FROM queue WHERE route=?", (route,))
                        self.db.execute("DELETE FROM state WHERE name=?", ("delivery:"+str(route),))
                        self.drop(count)
                        removed += size
            self.used -= removed


def discovered():
    data = subprocess.check_output(
        ["docker", "ps", "--no-trunc", "--filter", "label=logivelle.enable=true",
         "--format", '{{json .ID}}'], timeout=8, stderr=subprocess.DEVNULL)
    for line in data.splitlines():
        ident = json.loads(line)
        if not re.fullmatch("[0-9a-f]{64}", ident):
            continue
        value = subprocess.check_output(["docker", "inspect", "--format",
            '{{json .Name}} {{json .Config.Labels}}', ident], timeout=6, stderr=subprocess.DEVNULL)
        name, labels = value.decode().split(" ", 1)
        yield ident, json.loads(name).lstrip("/"), json.loads(labels)


def source_id(prefix, name):
    key = prefix + ":" + name
    if len(key) <= 120:
        return key
    return key[:85] + "-" + hashlib.sha256(key.encode()).hexdigest()[:32]


def inventory(item, catalog):
    """Report metadata only. Only use locally configured inventory entries here."""
    kind = item["type"]
    env = str(item.get("environment", ""))
    if kind == "docker":
        fmt = ('{{.ID}}\t{{.Names}}\t{{.Image}}\t{{.State}}\t'
               '{{.Label "com.docker.compose.project"}}\t'
               '{{.Label "com.docker.compose.service"}}\t'
               '{{.Label "com.docker.compose.container-number"}}\t'
               '{{.Label "com.docker.compose.oneoff"}}')
        data = subprocess.check_output(["docker", "ps", "--all", "--no-trunc", "--format", fmt],
                                       timeout=8, stderr=subprocess.DEVNULL)
        for row in data.decode(errors="replace").splitlines():
            parts = row.split("\t")
            if len(parts) != 8:
                continue
            ident, name, image, state, project, service, number, once = parts
            if not re.fullmatch("[0-9a-f]{64}", ident):
                continue
            if project and service and once.lower() != "true" and all(
                    re.fullmatch(r"[a-zA-Z0-9_.-]+", x) for x in [project, service, number]):
                alias = source_id("compose", f"{project}/{service}/{number}")
            else:
                alias = source_id("docker", name)
            catalog.append(dict(source=alias, kind=kind, name=name[:128], image=image[:160],
                                project=project[:100], state=state[:32]))
            if state == "running":
                yield alias, name, env, (kind, ident)
    elif kind == "journald":
        data = subprocess.check_output(["systemctl", "list-units", "--type=service", "--all",
                                        "--no-legend", "--plain", "--no-pager"], timeout=8)
        for row in data.decode(errors="replace").splitlines():
            if row and row.split()[0].endswith(".service"):
                unit = row.split()[0]
                if unit.startswith("logivelle-agent"):
                    continue
                alias = source_id("unit", unit)
                catalog.append(dict(source=alias, kind=kind, name=unit[:128]))
                yield alias, unit, env, (kind, unit)
    elif kind == "file":
        for path in sorted(glob.glob(item["path"])):
            if os.path.isfile(path) and not os.path.islink(path):
                path = os.path.abspath(path)
                alias = source_id("file", path)
                catalog.append(dict(source=alias, kind=kind, name=path[-128:]))
                yield alias, Path(path).name, env, (kind, path)
    else:
        raise ValueError("Invalid inventory source")


def desired_inputs(sources, routes, rules):
    settings = {r["id"]: r for r in rules}
    result = set()
    for name, label, env, spec in sources:
        if name not in routes:
            continue
        rid = routes[name]
        if spec[0] == "docker":
            rule = settings.get(rid, {})
            spec = (*spec, rule.get("channel", "both"), rule.get("history", 0))
        result.add((rid, label[:128], env, spec))
    return result


DEFAULTS = dict(interval=15, batch=50, buffer_percent=100, environment="", disabled=[],
                inventories=[])
KINDS = {"docker", "file", "journald", "syslog"}


def file_roots(config):
    if config.get("mode") != "central":
        return []
    roots = config.get("file_roots", [] if config.get("allowed_files") else ["/var/log"])
    if not isinstance(roots, list) or len(roots) > 16 or any(
            not isinstance(r, str) or len(r) > 110 or not re.fullmatch(r"(/[\w-][\w.-]*)+", r, re.ASCII)
            or r.split("/")[1] in {"etc", "proc", "dev", "sys", "run"} for r in roots):
        raise ValueError("Invalid local file_roots")
    return roots


def permitted(pattern, roots):
    return (isinstance(pattern, str) and len(pattern) <= 128
            and re.fullmatch(r"(/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*)+/([a-zA-Z0-9_*-][a-zA-Z0-9_.*-]*\.log|syslog|messages|secure)", pattern)
            and any(pattern.startswith(root + "/") for root in roots))


def directory_fd(path):
    fd = os.open("/", os.O_DIRECTORY)
    try:
        for part in Path(path).parts[1:]:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def log_fd(path):
    parent = directory_fd(os.path.dirname(os.path.abspath(path)))
    try:
        name = os.path.basename(path)
        if not stat.S_ISREG(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
            raise PermissionError("Regular log required")
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            os.close(fd)
            raise PermissionError("Unsafe log file")
        return fd
    finally:
        os.close(parent)


def scan_logs(pattern, sources, catalog, seen):
    import fnmatch
    directory, mask = os.path.split(pattern)
    result = dict(path=pattern, count=0, status="empty")
    try:
        parent = directory_fd(directory)
        try:
            with os.scandir(parent) as entries:
                for index, entry in enumerate(entries):
                    if index >= 10000 or len(catalog) >= 1000:
                        result["status"] = "limited"
                        break
                    name = entry.name
                    if not fnmatch.fnmatchcase(name, mask) or name.startswith(".") or not entry.is_file(follow_symlinks=False):
                        continue
                    path = os.path.join(directory, name)
                    if len(path) > 128 or not re.fullmatch("[a-zA-Z0-9_.-]+", name):
                        continue
                    try:
                        os.close(log_fd(path))
                    except OSError:
                        result["status"] = "denied"
                        continue
                    result["count"] += 1
                    if result["status"] == "empty":
                        result["status"] = "ok"
                    alias = source_id("file", path)
                    if alias not in seen:
                        seen.add(alias)
                        catalog.append(dict(source=alias, kind="file", name=path))
                        sources.append((alias, name, "", ("file", path)))
        finally:
            os.close(parent)
    except FileNotFoundError:
        result["status"] = "missing"
    except OSError:
        result["status"] = "denied"
    return result


def validate_settings(value, config):
    """Only accept bounded values and locally declared source types."""
    if not isinstance(value, dict) or set(value) - {"paths"} != set(DEFAULTS):
        raise ValueError("Invalid settings")
    paths = value.get("paths", [])
    if not isinstance(paths, list) or len(paths) > 16 or any(not permitted(p, file_roots(config)) for p in paths):
        raise ValueError("Invalid or unauthorized log pattern")
    for field, low, high in (("interval", 10, 30), ("batch", 1, 50), ("buffer_percent", 10, 100)):
        if type(value[field]) is not int or not low <= value[field] <= high:
            raise ValueError(field)
    env = value["environment"]
    if not isinstance(env, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{0,80}", env):
        raise ValueError("environment")
    for field in ("disabled", "inventories"):
        items = value[field]
        if not isinstance(items, list) or not all(isinstance(s, str) and s in KINDS for s in items):
            raise ValueError(field)
    if not set(value["inventories"]) <= set(standby(config)):
        raise ValueError("Unavailable inventory")
    return value


def central_sources(config):
    """Offer host capabilities. No reader starts until the server opts in."""
    if config.get("mode") != "central":
        return config
    sources = [{"type": "syslog", "name": "local-syslog", "bind": "0.0.0.0" if os.getenv("LV_SYSLOG_CONTAINER") == "1" else "127.0.0.1",
                "port": 5514, "inventory": "standby"}]
    if shutil.which("journalctl"):
        sources.append({"type": "journald", "inventory": "standby"})
    if shutil.which("docker") and (os.getenv("DOCKER_HOST") or os.access("/var/run/docker.sock", os.R_OK | os.W_OK)):
        sources.append({"type": "docker", "inventory": "standby"})
    for path in config.get("allowed_files", []):
        sources.append({"type": "file", "inventory": "standby", "path": path})
    return dict(config, sources=sources)


def standby(config):
    return sorted(({"file"} if file_roots(config) else set()) | {s["type"] for s in config.get("sources") or []
                   if s.get("inventory") == "standby" and s["type"] in KINDS})


class RuntimeSettings:
    def __init__(self, config, spool):
        self.config = config
        self.spool = spool
        self.ceiling = spool.limit
        self.current = {"revision": 0, "values": DEFAULTS}
        self.rejected = None
        self.apply(spool.get("settings", self.current), restore=True)

    def apply(self, candidate, restore=False):
        if not isinstance(candidate, dict) or type(candidate.get("revision")) is not int:
            return False
        rev = candidate["revision"]
        if rev < 0:
            return False
        try:
            values = candidate.get("values")
            # Removing a local grant must not reset unrelated collection restrictions.
            if restore and isinstance(values, dict) and isinstance(values.get("inventories"), list):
                allowed = standby(self.config)
                values = dict(values, inventories=[k for k in values["inventories"] if k in allowed])
                if "paths" in values:
                    values["paths"] = [p for p in values["paths"] if permitted(p, file_roots(self.config))]
            values = validate_settings(values, self.config)
        except ValueError as exc:
            self.rejected = rev
            print("Configuration rejected", rev, str(exc), file=sys.stderr)
            return False
        updated = {"revision": rev, "values": values}
        if updated == self.current:
            self.rejected = None
            return False
        if not restore:
            self.spool.set("settings", updated)
        with self.spool.lock:
            self.spool.limit = self.ceiling * values["buffer_percent"] // 100
        self.current, self.rejected = updated, None
        print("Configuration applied", rev, file=sys.stderr)
        return True

    def report(self):
        return {**self.current, **({"central": True} if self.config.get("mode") == "central" else {}), "rejected": self.rejected, "standby": standby(self.config),
                "ceiling": self.ceiling, "used": self.spool.used}

    def discover(self):
        sources, catalog = [], []
        roots = file_roots(self.config)
        docker = "ready" if "docker" in standby(self.config) else (
            "local" if self.config.get("mode") != "central" else
            "socket" if shutil.which("docker") else "cli")
        self.discovery = dict(roots=roots, docker=docker, checks=[])
        try:
            sources.extend(inputs(self.config, catalog, self.current["values"], self.discovery))
        except (OSError, subprocess.SubprocessError) as error:
            print("Discovery failed", type(error).__name__, "Check Docker CLI and socket permissions.", file=sys.stderr)
        values = self.current["values"]
        if "file" in values["inventories"] and "file" not in values["disabled"]:
            seen = {c["source"] for c in catalog}
            for pattern in values.get("paths", []):
                if permitted(pattern, roots):
                    self.discovery["checks"].append(scan_logs(pattern, sources, catalog, seen))
        if len({s[0] for s in sources} | {c["source"] for c in catalog}) > 1000:
            print("Inventory exceeds 1000 aliases. Narrow the local discovery scope.", file=sys.stderr)
        return [s for s in sources if 0 < len(s[0]) <= 120 and len(s[2]) <= 80], catalog


def inputs(config, catalog=None, settings=DEFAULTS, discovery=None):
    if catalog is None:
        catalog = []
    entries = list(config.get("sources") or [])
    if config.get("mode") != "central" and os.getenv("LV_DOCKER_INVENTORY") == "1" and not any(i["type"]=="docker" for i in entries):
        entries.insert(0, {"type":"docker", "inventory":True})
    for item in entries:
        if item["type"] in settings["disabled"]:
            continue
        if item.get("inventory") == "standby" and item["type"] not in settings["inventories"]:
            continue
        name = item.get("name", "")
        env = str(item.get("environment", ""))
        kind = item["type"]
        if item.get("inventory") and kind != "syslog":
            try:
                yield from inventory(item, catalog)
            except (OSError, subprocess.SubprocessError) as error:
                if discovery is not None and kind == "docker":
                    discovery["docker"] = "failed"
                print("Inventory unavailable", kind, type(error).__name__, "Check local permissions.", file=sys.stderr)
        elif kind == "docker" and item.get("discovery"):
            for ident, container, labels in discovered():
                alias = labels.get("logivelle.source") or "/".join(
                    labels.get("logivelle." + key, "") for key in ("application", "stream"))
                if not alias.strip("/") or alias.startswith("/") or alias.endswith("/"):
                    continue
                yield alias, container, labels.get("logivelle.environment", env), ("docker", ident)
        elif kind == "docker":
            yield name, item["container"], env, ("docker", item["container"])
        elif kind == "file":
            for path in glob.glob(item["path"]):
                if os.path.isfile(path) and not os.path.islink(path):
                    yield name, Path(path).name, env, ("file", os.path.abspath(path))
        elif kind == "journald":
            for unit in item["units"]:
                yield name or unit, unit, env, ("journald", unit)
        elif kind == "syslog":
            port = int(item["port"])
            yield name, "udp:"+str(port), env, ("syslog", item.get("bind", "127.0.0.1"), port)
        else:
            raise ValueError("Unsupported source")


class Reader(threading.Thread):
    def __init__(self, spool, identity):
        super().__init__(daemon=True)
        self.spool, self.identity = spool, identity
        self.stop = threading.Event()
        self.proc = None

    def close(self):
        self.stop.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def follow_file(self, key, saved, path):
        route, origin, env, _ = self.identity
        while not self.stop.is_set():
            fd = log_fd(path)
            with os.fdopen(fd, 'rb', buffering=65536) as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("Not a regular file")
                inode = [info.st_dev, info.st_ino]
                offset = info.st_size if saved is None else 0
                if saved and saved["inode"] == inode:
                    offset = saved["offset"]

                def anchor(pos):
                    return hashlib.sha256(os.pread(fd, min(pos, 64), max(0, pos-64))).hexdigest()

                if offset > info.st_size or (offset and saved and anchor(offset) != saved["anchor"]):
                    offset = 0
                tail = os.pread(fd, min(offset, 64), max(0, offset-64))
                marker = hashlib.sha256(tail).hexdigest()
                saved = dict(inode=inode, offset=offset, anchor=marker)
                self.spool.set(key, saved)
                stream.seek(offset)
                while not self.stop.is_set():
                    line = stream.readline(65539)
                    if line.endswith(b"\n") or len(line) == 65539:
                        offset = stream.tell()
                        tail = (tail + line)[-64:]
                        marker = hashlib.sha256(tail).hexdigest()
                        saved = dict(inode=inode, offset=offset, anchor=marker)
                        self.spool.put(route, origin, env, line, (key, saved))
                        continue
                    # Keep incomplete lines uncommitted. Drain the old descriptor before switching.
                    try:
                        current = os.stat(path, follow_symlinks=False)
                    except FileNotFoundError:
                        current = None
                    if current and [current.st_dev, current.st_ino] != inode:
                        break
                    if os.fstat(fd).st_size < offset or anchor(offset) != marker:
                        saved = {}
                        break
                    self.stop.wait(.2)
                    if anchor(offset) != marker:
                        saved = {}
                        break
                    stream.seek(offset)

    def follow_command(self, cmd, channel):
        out = subprocess.DEVNULL if channel == "stderr" else subprocess.PIPE
        err = {"both": subprocess.STDOUT, "stderr": subprocess.PIPE, "stdout": None}[channel]
        self.proc = subprocess.Popen(cmd, stdout=out, stderr=err)
        if self.stop.is_set():
            self.close()
        with self.proc.stdout or self.proc.stderr as pipe:
            for line in pipe:
                if self.stop.is_set():
                    break
                yield line

    def follow_docker(self, key, saved, container, channel, history):
        route, origin, env, _ = self.identity
        # A configured initial history applies independently to each replacement.
        if not saved or (history and saved.get("container") != container):
            old = "history:" + str(route) + ":" + container
            lookback = history if history in (300, 3600, 86400) and not self.spool.get(old, False) else 0
            saved = dict(time=datetime.datetime.fromtimestamp(time.time()-lookback, datetime.timezone.utc)
                         .strftime("%Y-%m-%dT%H:%M:%S.%f000Z"), counts={})
            saved["container"] = container
            self.spool.set(key, saved)
            if lookback:
                self.spool.set(old, True)
        # Docker --since includes the boundary. Preserve multiplicity even for identical messages.
        boundary = saved["time"]
        skip = saved["counts"].copy() if saved.get("container") == container else {}
        cmd = ["docker", "logs", "--timestamps", "--follow", "--since", boundary, "--", container]
        for line in self.follow_command(cmd, channel):
            stamp, _, raw = line.partition(b" ")
            if not re.fullmatch(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{9}Z", stamp):
                print("Docker returned an untimestamped record, route", route, file=sys.stderr)
                continue
            stamp = stamp.decode()
            digest = hashlib.sha256(raw).hexdigest()
            if stamp == boundary and skip.get(digest, 0):
                skip[digest] -= 1
                continue
            if stamp > saved["time"]:
                saved = dict(time=stamp, counts={}, container=container)
            if stamp == saved["time"]:
                counts = saved["counts"]
                counts[digest] = counts.get(digest, 0) + 1
            self.spool.put(route, origin, env, raw, (key, saved))

    def follow_journal(self, key, saved, unit):
        route, origin, env, _ = self.identity
        if not saved:
            saved = {"since": time.time_ns() // 1000}
            self.spool.set(key, saved)
        position = ("--after-cursor=" + saved["cursor"] if "cursor" in saved
                    else "--since=@%d.%06d" % divmod(saved["since"], 1000000))
        cmd = ["journalctl", "--follow", "--no-tail", "--output=json", "--all", "--unit", unit, position]
        for line in self.follow_command(cmd, "stdout"):
            if not line.startswith(b"{"):
                continue
            item = json.loads(line)
            cursor = item["__CURSOR"]
            if cursor == saved.get("cursor"):
                continue
            message = item.get("MESSAGE", "")
            if isinstance(message, list):
                message = (bytes(message).decode(errors="replace") if all(isinstance(v,int) for v in message)
                           else " ".join(map(str,message)))
            stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(int(item["__REALTIME_TIMESTAMP"])//1000000))
            tag = item.get("SYSLOG_IDENTIFIER") or item.get("_COMM") or unit
            pid = "[" + item["_PID"] + "]" if "_PID" in item else ""
            raw = f"{stamp} {item.get('_HOSTNAME','localhost')} {tag}{pid}: {message}"
            saved = {"cursor": cursor}
            self.spool.put(route, origin, env, raw.encode(), (key, saved))

    def run(self):
        route, origin, env, spec = self.identity
        kind, arg = spec[:2]
        try:
            if kind == "syslog":
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    sock.bind((arg, spec[2]))
                    sock.settimeout(1)
                    while not self.stop.is_set():
                        try:
                            self.spool.put(route, origin, env, sock.recv(65536))
                        except socket.timeout:
                            continue
                return
            scope = [arg] if kind != "docker" else [origin, spec[2]]
            key = f"cursor:{route}:{kind}:" + hashlib.sha256(json.dumps(scope).encode()).hexdigest()
            saved = self.spool.get(key, None)
            if kind == "file":
                self.follow_file(key, saved, arg)
            elif kind == "docker":
                self.follow_docker(key, saved, arg, *spec[2:])
            elif kind == "journald":
                self.follow_journal(key, saved, arg)
        except (BufferError, OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
            print("Source unavailable", kind, "route", route, type(error).__name__, file=sys.stderr)
        finally:
            self.close()
            if self.proc:
                self.proc.wait()


def probe(spec):
    """Check only the local input already selected for this reader."""
    kind, arg = spec[:2]
    try:
        if kind == "file":
            with os.fdopen(log_fd(arg), "rb") as stream:
                stream.read(1)
        elif kind in ("docker", "journald"):
            cmd = (["docker", "logs", "--tail", "0", "--", arg] if kind == "docker" else
                   ["journalctl", "--no-pager", "--lines=0", "--unit", arg])
            check = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=4, env={**os.environ, "LC_ALL": "C"})
            if any(marker in check.stderr.lower() for marker in (
                    b"permission denied", b"insufficient permissions",
                    b"not seeing messages from other users", b"not permitted")):
                return "denied"
            if check.returncode:
                return "unavailable"
    except PermissionError:
        return "denied"
    except (OSError, subprocess.SubprocessError):
        return "unavailable"
    return None


def line_shape(line):
    """Classify locally. Never include a substring from an unassigned input."""
    text = line.decode("utf8", errors="replace").strip()
    fmt = "text"
    if text.startswith(("{", "[")):
        try:
            event = json.loads(text)
            if isinstance(event, dict):
                fmt = "docker" if {"log", "stream", "time"} <= event.keys() else "json"
        except (ValueError, RecursionError):
            if re.match(r"^\[[^]]+\] [\w-]+\.\w+:", text):
                fmt = "laravel"
    elif re.match(r'^\S+ \S+ \S+ \[[^]]+\] "[^"]+" \d{3} ', text):
        fmt = "nginx"
    elif re.match(r"^(DEBUG|INFO|WARNING|ERROR|CRITICAL):[^:]+:", text):
        fmt = "python"
    elif re.match(r"^\w{3} +\d+ \d\d:\d\d:\d\d ", text):
        fmt = "syslog"
    level = re.search(r"\b(debug|info|notice|warn|warning|error|critical|fatal)\b", text, re.I | re.ASCII)
    return dict(format=fmt, level=level.group(1).lower() if level else "unknown", bytes=len(line))


def sample_lines(spec):
    kind, arg = spec[:2]
    if kind == "file":
        with os.fdopen(log_fd(arg), "rb") as stream:
            start = max(0, stream.seek(0, 2)-16384)
            stream.seek(start)
            lines = stream.read(16384).splitlines()
            return (lines[1:] if start else lines)[-3:]
    cmd = (["docker", "logs", "--tail", "3", "--", arg] if kind == "docker" else
           ["journalctl", "--no-pager", "-q", "--lines=3", "-o", "short", "--unit", arg])
    import selectors
    with subprocess.Popen(cmd, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT if kind == "docker" else subprocess.DEVNULL) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                end = time.monotonic()+4
                buf = bytearray()
                while selector.select(max(0, end-time.monotonic())):
                    chunk = os.read(proc.stdout.fileno(), 4096)
                    if not chunk:
                        if proc.wait(timeout=1):
                            raise OSError("source unavailable")
                        return buf.splitlines()[-3:]
                    buf.extend(chunk)
                    if len(buf) > 16384 or time.monotonic() >= end:
                        break
                raise OSError("preview limit")
        finally:
            if proc.poll() is None:
                proc.kill()


def preview(request, sources, catalog, rules):
    if not isinstance(request, dict) or not re.fullmatch("[a-f0-9]{32}", str(request.get("id", ""))):
        return None
    alias = request.get("source")
    result = dict(id=request["id"], status="missing", duplicate=False, lines=[])
    if not any(row["source"] == alias for row in catalog):
        return result
    matches = [item[3] for item in sources if item[0] == alias]
    if len(matches) != 1 or matches[0][0] not in ("file", "docker", "journald"):
        return result
    spec = matches[0]
    routed = {r["source"] for r in rules}
    result["duplicate"] = any(item[0] in routed and item[3] == spec for item in sources)
    result["status"] = probe(spec) or "ok"
    if result["status"] == "ok":
        try:
            result["lines"] = [line_shape(line) for line in sample_lines(spec)]
        except (OSError, subprocess.SubprocessError):
            result["status"] = "unavailable"
    return result


class Identity:
    def __init__(self, token, directory):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        self.token = token
        self.identifier = "lv_id_" + hashlib.sha256(token.encode()).hexdigest()
        path = directory / (self.identifier + ".key")
        self.marker = path.with_suffix(".bound")
        self.pending = not self.marker.exists()
        if self.pending and not path.exists():
            with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
                f.write(secrets.token_bytes(32))
                f.flush()
                os.fsync(f.fileno())
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
            if os.fstat(f.fileno()).st_mode & 0o077:
                raise ValueError("Private signing key must be mode 0600")
            self.private = Ed25519PrivateKey.from_private_bytes(f.read())
        self.public = self.private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()

        self.pq = None
        if token.startswith("lv_hybrid_"):
            self.pq_path = path.with_suffix(".ml65.pem")
            if self.pending and not self.pq_path.exists():
                pem = self.openssl("genpkey", "-algorithm", "ML-DSA-65")
                with os.fdopen(os.open(self.pq_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as f:
                    f.write(pem)
                    f.flush()
                    os.fsync(f.fileno())
            if self.pq_path.is_symlink() or self.pq_path.stat().st_mode & 0o077:
                raise ValueError("ML-DSA-65 private key must be mode 0600")
            der = self.openssl("pkey", "-in", self.pq_path, "-pubout", "-outform", "DER")
            if len(der) != 1974 or der[:22].hex() != "308207b2300b0609608648016503040312038207a100":
                raise ValueError("Invalid ML-DSA-65 key")
            self.pq = der[22:]
            print("ML-DSA-65 public key SHA-256:", hashlib.sha256(self.pq).hexdigest(), file=sys.stderr)

    @staticmethod
    def openssl(*args):
        try:
            return subprocess.check_output(["/usr/bin/openssl", *args], timeout=5, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeError("Hybrid signing failed. Check OpenSSL 3.5+ and key permissions.") from error

    def headers(self, token, path, body):
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        message = "\n".join(("logivelle-v1", "POST", path, "application/json",
                             hashlib.sha256(token.encode()).hexdigest(), timestamp, nonce,
                             hashlib.sha256(body).hexdigest()))
        headers = {"X-Logivelle-Time": timestamp, "X-Logivelle-Nonce": nonce}
        if self.pq:
            message = "\n".join(("logivelle-hybrid-v1", self.public, hashlib.sha256(self.pq).hexdigest(), message))
            with tempfile.NamedTemporaryFile() as document:
                document.write(message.encode())
                document.flush()
                signature = self.openssl("pkeyutl", "-sign", "-rawin", "-inkey", self.pq_path, "-in", document.name)
            headers["X-Logivelle-MLDSA65"] = base64.b64encode(signature).decode()
        headers["X-Logivelle-Signature"] = self.private.sign(message.encode()).hex()
        return headers


def post(client, key, path, payload):
    if not isinstance(key, Identity):
        return send_request(client, key, path, payload)
    if key.pending:
        if path != "agents/sync":
            return 503, {}
        enrollment = {"public_key": key.public}
        if key.pq:
            enrollment["ml_dsa_65"] = base64.b64encode(key.pq).decode()
        status, _ = send_request(client, key.token, "agents/enroll", enrollment, key)
        # A lost response can leave the token consumed. Prove possession on sync.
        if status not in (204, 200, 201, 401, 409):
            return status, {}
    status, data = send_request(client, key.identifier, path, payload, key)
    if key.pending and status == 200:
        key.marker.touch(mode=0o600)
        key.pending = False
    return status, data


def send_request(client, token, path, payload, identity=None):
    try:
        path = "/api/v1/" + path
        body = json.dumps(payload, ensure_ascii=False).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "Authorization": "Bearer " + token}
        if identity:
            headers.update(identity.headers(token, path, body))
        client.request("POST", path, body, headers)
        response = client.getresponse()
        data = response.read(524288)
        if response.status == 429:
            return 429, {"split": response.getheader("X-Logivelle-Split") == "1"}
        return response.status, json.loads(data) if response.status in (200, 201) else {}
    finally:
        client.close()


def deliver(client, key, spool, route, limit=50):
    name = "delivery:"+str(route)
    pending = spool.get(name, None)
    rows = spool.batch(route, pending["count"] if pending else limit)
    while rows:
        if not pending:
            pending = {"id": secrets.token_hex(16), "count": len(rows)}
            spool.set(name, pending)
        if len(rows) != pending["count"]:
            raise RuntimeError("Incomplete pending delivery")
        status, result = post(client, key, "agents/%d/logs/batch" % route, {
            "delivery_id": pending["id"], "logs": [r[3] for r in rows], "origin": rows[0][1], "environment": rows[0][2] or None})
        if status == 201 and result.get("accepted", 0) + result.get("excluded", 0) == len(rows):
            spool.remove(rows, route=route)
            spool.set("sent:"+str(route), int(time.time()))
            return
        if (status in (413, 422) or (status == 429 and result.get("split"))) and len(rows) > 1:
            pending = None
            rows = rows[:len(rows)//2]
            continue
        if status in (413, 422):
            spool.remove(rows, rejected=True, route=route)
            print("Invalid entry discarded", status, file=sys.stderr)
            return
        raise RuntimeError("Delivery delayed: HTTP %s" % status)


class DeliveryGate:
    """Share transport failures across routes. Keep HTTP rejections route-local."""
    def __init__(self):
        self.until = 0
        self.failures = 0

    def failed(self):
        self.failures = min(6, self.failures + 1)
        ceiling = min(60, 2 ** self.failures)
        delay = ceiling // 2 + secrets.randbelow(ceiling // 2 + 1)
        self.until = time.monotonic() + delay
        return delay

    def ready(self):
        return time.monotonic() >= self.until

    def connected(self):
        self.until = self.failures = 0


def run(path, endpoint):
    os.umask(0o077)
    config = central_sources(yaml.safe_load(Path(path).read_text()))
    server = config["server"]
    key = Path(server["token_file"]).read_text().strip()
    if not re.fullmatch(r"lv_(?:agent|enroll|hybrid)_[0-9a-f]{64}", key):
        raise ValueError("Invalid agent key")
    origin = server["url"]
    client = endpoint(origin)
    if server.get("client_cert") or server.get("client_key"):
        if not origin.startswith("https://") or not server.get("client_cert") or not server.get("client_key"):
            raise ValueError("Client authentication requires HTTPS, client_cert and client_key")
        import ssl
        context = ssl.create_default_context()
        context.load_cert_chain(server["client_cert"], server["client_key"])
        client = endpoint(origin, context=context)
    buffer = config.get("buffer", {})
    directory = Path(buffer.get("directory", "/var/lib/logivelle-agent"))
    directory.mkdir(parents=True, exist_ok=True)
    import fcntl
    lock = (directory/"lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if key.startswith(("lv_enroll_", "lv_hybrid_")):
        key = Identity(key, directory)
        print("Ed25519 public key SHA-256:", hashlib.sha256(bytes.fromhex(key.public)).hexdigest(), file=sys.stderr)
    else:
        print("Legacy bearer authentication. Rotate the agent key to enable signatures.", file=sys.stderr)
    spool = Spool(directory/"queue.sqlite", capacity(buffer.get("max_size", "500MB")),
                  origin)
    settings = RuntimeSettings(config, spool)
    routes = spool.get("routes", {})
    readers, retry, generations, rules = {}, {}, {}, spool.get("last_rules", [])
    runtime = Path(os.environ["LV_RUNTIME"]) if os.getenv("LV_RUNTIME") else None
    trial = int(os.getenv("LV_TRIAL", "0"))
    pending_preview = None
    probes = {}
    diagnostics = {}
    last_status = {}
    first_sync = True
    print("Logivelle Agent", VERSION, "starting managed collection", file=sys.stderr)
    healthy_syncs = 0
    known_result = None
    gate = DeliveryGate()
    next_sync = 0
    stopped = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stopped.set())
    try:
        while not stopped.is_set():
            if time.monotonic() >= next_sync:
                next_sync = time.monotonic() + settings.current["values"]["interval"]
                sources, catalog = settings.discover()
                try:
                    with spool.lock:
                        sizes = dict(spool.db.execute("SELECT route,count(*) FROM queue GROUP BY route"))
                    health = []
                    # Rotate coverage on hosts with more than 200 routes per report.
                    start = spool.get("health_offset", 0) % max(len(rules),1)
                    for rule in (rules[start:]+rules[:start])[:200]:
                        rid = rule["id"]
                        matches = [s for s in sources if s[0] == rule["source"]]
                        workers = [r for k, r in readers.items() if k[0] == rid and r.is_alive()]
                        status = "running"
                        source_type = {"file":"file","unit":"journald","compose":"docker","docker":"docker"}.get(rule["source"].split(":")[0],"unknown")
                        values = settings.current["values"]
                        if (not rule["enabled"] or source_type in values["disabled"] or
                            (config.get("mode")=="central" and source_type!="unknown" and source_type not in values["inventories"])):
                            status = "paused"
                        elif not matches:
                            status = "missing"
                        elif any(s[3][0]=="file" and not os.access(s[3][1],os.R_OK) for s in matches):
                            status = "denied"
                        elif first_sync or not any(k[0] == rid for k in readers):
                            # This source was just discovered. Readers start after the sync.
                            continue
                        elif len(workers) < len(matches):
                            status = "unavailable"
                        elif rid in retry:
                            status = "delayed"
                        revision = rule.get("probe", 0)
                        if revision and rule["enabled"] and probes.get(rid, (0,))[0] != revision:
                            for match in matches:
                                diagnostics.pop(match[3], None)
                            problem = next((error for match in matches if (error := probe(match[3]))), None)
                            probes[rid] = (revision, problem)
                        if revision and rid in probes and probes[rid][1] and status == "running" and probes[rid][0] == revision:
                            status = probes[rid][1]
                            probes[rid] = (revision, None)
                        # A running journalctl can silently see only its own user.
                        if rule["enabled"] and matches:
                            first = matches[0][3]
                            if first[0] == "journald" or (first[0] == "docker" and status == "unavailable"):
                                cached = diagnostics.get(first)
                                if not cached or cached[0] < time.monotonic():
                                    cached = diagnostics[first] = (time.monotonic()+60, probe(first))
                                if cached[1]:
                                    status = cached[1]
                        kind = matches[0][3][0] if matches else source_type
                        spool.transition("source", status, rid, kind)
                        if last_status.get(rid) != status:
                            last_status[rid] = status
                            hint = ""
                            if status == "denied":
                                hint = {"journald": "Check systemd-journal group membership and restart the service.",
                                        "file": "Check file read and parent directory traversal permissions.",
                                        "docker": "Check Docker endpoint access."}.get(matches[0][3][0], "")
                            elif status == "missing":
                                hint = "Check source alias, file glob and directory permissions."
                            print("Route", rid, repr(rule["source"]), status, hint, file=sys.stderr)
                        health.append({"id":rid, "status":status, "queued":sizes.get(rid,0),
                            "sent":spool.get("sent:"+str(rid), None), "probe":rule.get("probe",0)})
                    if runtime:
                        current = json.loads((runtime/"state.json").read_text()) if (runtime/"state.json").exists() else {}
                        known_result = current.get("result")
                    percent = spool.used * 100 // max(1, spool.limit)
                    spool.transition("buffer", "critical" if percent >= 90 else "warning" if percent >= 75 else "normal")
                    report = spool.snapshot()
                    status, result = post(client, key, "agents/sync", {
                        "diagnostics": report, **({"preview": pending_preview} if pending_preview else {}),
                        "runtime_settings": settings.report(), "discovery": settings.discovery, "health":health, "result":known_result, "updater":os.getenv("LV_UPDATER")=="1",
                        "version": VERSION, "catalog": catalog[:1000],
                        "sources": sorted({s[0] for s in sources} | {c["source"] for c in catalog})[:1000],
                        "queued": spool.count(), "dropped": spool.get("dropped", 0)})
                    if status == 200:
                        gate.connected()
                        if spool.get("agent", result["agent"]) != result["agent"]:
                            sys.exit("This spool belongs to another agent")
                        if len(rules)>200:
                            spool.set("health_offset",(start+200)%len(rules))
                        spool.acknowledge(report, result.get("diagnostic_receipt"))
                        spool.transition("connection", "online")
                        spool.set("agent", result["agent"])
                        if settings.apply(result.get("runtime_settings")):
                            sources, catalog = settings.discover()
                            next_sync = time.monotonic() + 2
                        if not rules and result["routes"]:
                            print("Connected, received", len(result["routes"]), "routes", file=sys.stderr)
                        rules = result["routes"]
                        pending_preview = preview(result.get("preview"), sources, catalog, rules)
                        if pending_preview:
                            next_sync = time.monotonic() + 1
                        job = result.get("job")
                        if runtime and job and job["id"] != (known_result or {}).get("id") and job["id"] != trial:
                            (runtime/"request.json").write_text(json.dumps(job))
                            return
                        if runtime and trial:
                            healthy_syncs += 1
                            if healthy_syncs >= 2:
                                (runtime/"healthy").write_text(VERSION)
                        routes = {r["source"]: r["id"] for r in rules if r["enabled"]}
                        spool.retire({r["id"] for r in rules})
                        spool.set("last_rules", rules)
                        spool.set("routes", routes)
                    elif status in (401, 403):
                        spool.transition("connection", "unauthorized")
                        routes = {}
                        spool.set("routes", routes)
                        print("Agent authentication rejected. Check clock, enrollment expiry, key and stream policy.", file=sys.stderr)
                    else:
                        spool.transition("connection", "offline")
                        print("Sync HTTP", status, file=sys.stderr)
                except Exception as error:
                    spool.transition("connection", "offline")
                    if isinstance(error, OSError):
                        gate.failed()
                    print("Sync delayed", type(error).__name__, file=sys.stderr)
                first_sync = False
                fallback = settings.current["values"]["environment"]
                desired = desired_inputs([(a,b,c or fallback,d) for a,b,c,d in sources], routes, rules)
                changes = {r["id"]:r.get("generation",0) for r in rules}
                for identity, reader in list(readers.items()):
                    if identity not in desired or not reader.is_alive() or changes.get(identity[0]) != generations.get(identity[0]):
                        reader.close()
                        reader.join(2)
                        del readers[identity]
                generations = changes
                # Paused or removed routes must not replay intentionally excluded data.
                inactive = set(settings.current["values"]["disabled"])
                if config.get("mode") == "central":
                    inactive.update(KINDS - set(settings.current["values"]["inventories"]))
                active_ids = set(routes.values())
                with spool.lock, spool.db:
                    for (cursor_key,) in spool.db.execute("SELECT name FROM state WHERE name LIKE 'cursor:%'").fetchall():
                        _, rid, kind, _ = cursor_key.split(":")
                        if int(rid) not in active_ids or kind in inactive:
                            spool.db.execute("DELETE FROM state WHERE name=?", (cursor_key,))
                for identity in desired - readers.keys():
                    readers[identity] = Reader(spool, identity)
                    readers[identity].start()
            for route in routes.values():
                if not gate.ready():
                    break
                if stopped.is_set() or time.monotonic() < retry.get(route, 0):
                    continue
                try:
                    deliver(client, key, spool, route, settings.current["values"]["batch"])
                    retry.pop(route, None)
                except OSError as error:
                    delay = gate.failed()
                    print("Transport unavailable, retrying delivery in", delay, "s", type(error).__name__, file=sys.stderr)
                    break
                except Exception as error:
                    print("Retrying route", route, type(error).__name__, file=sys.stderr)
                    retry[route] = time.monotonic()+30
            stopped.wait(0.5)
    finally:
        for reader in readers.values():
            reader.close()
        for reader in readers.values():
            reader.join(2)
        spool.db.close()
