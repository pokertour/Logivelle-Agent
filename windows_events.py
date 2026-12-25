"""Read one Windows Event Log channel with a persistent delivery checkpoint."""
import json
import os
from pathlib import Path
import subprocess
import time
from xml.etree import ElementTree


def query(channel, after=None):
    if channel not in ("Application", "System"):
        raise ValueError("Unsupported channel")
    args = [str(Path(os.environ["SystemRoot"]) / "System32" / "wevtutil.exe"),
            "qe", channel, "/f:xml", "/e:Events", "/uni:true"]
    if after is None:
        args += ["/rd:true", "/c:1"]
    else:
        args += ["/rd:false", "/c:25", "/q:*[System[EventRecordID > %d]]" % int(after)]
    raw = subprocess.check_output(args, timeout=30)
    text = raw.decode("utf-16-le").lstrip("\ufeff").strip()
    if not text:
        return []
    root = ElementTree.fromstring(text)
    result = []
    for event in root.findall("{*}Event"):
        system = event.find("{*}System")
        code = system.findtext("{*}Level")
        level = {"1": "critical", "2": "error", "3": "warning"}.get(code, "info")
        record = int(system.findtext("{*}EventRecordID"))
        provider = system.find("{*}Provider").get("Name", "Windows")
        result.append((record, json.dumps(dict(
            message=provider + " event " + system.findtext("{*}EventID"),
            level=level, channel=channel, record=record,
            computer=system.findtext("{*}Computer"),
            timestamp=system.find("{*}TimeCreated").get("SystemTime"),
            data=[(item.text or "")[:512] for item in event.findall("{*}EventData/{*}Data")[:12]]
        ), ensure_ascii=False)))
    return result


def follow(channel, state, deliver):
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    file = state / (channel + ".cursor")
    def save(number):
        tmp = file.with_suffix(".tmp")
        tmp.write_text(str(number), encoding="ascii")
        tmp.replace(file)
    cursor = int(file.read_text(encoding="ascii")) if file.exists() else None
    while True:
        if cursor is None:
            latest = query(channel)
            cursor = latest[0][0] if latest else 0
            save(cursor)
        rows = query(channel, cursor)
        if not rows:
            latest = query(channel)
            if latest and latest[0][0] < cursor:
                cursor = 0
                save(cursor)
            time.sleep(5)
        for record, line in rows:
            deliver(line)
            save(record)
            cursor = record
