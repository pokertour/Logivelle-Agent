"""Unprivileged local supervisor for the managed collector."""
import base64
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import yaml
from managed import VERSION

BASE = Path(__file__).resolve().parent


def version(value):
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError("Invalid version")
    return tuple(map(int, value.split(".")))


VERIFIER = BASE/"gh"
ROOTS = BASE/"trusted-root.jsonl"
REPO = "pokertour/Logivelle-Agent"


def unpack(job, current):
    if version(job["target"]) <= version(current):
        raise ValueError("Expected newer collector")
    data = base64.b64decode(job["bundle"], validate=True)
    proof = base64.b64decode(job["attestation"], validate=True)
    if not 0 < len(data) <= 40000 or not 0 < len(proof) <= 32000:
        raise ValueError("Invalid package size")
    ref = "refs/tags/v"+job["target"]
    identity = "https://github.com/"+REPO+"/.github/workflows/image.yml@"+ref
    with tempfile.TemporaryDirectory() as directory:
        artifact = Path(directory)/"collector.pyz"
        bundle = Path(directory)/"proof.json"
        artifact.write_bytes(data)
        bundle.write_bytes(proof)
        subprocess.run([str(VERIFIER), "attestation", "verify", str(artifact),
                        "--repo", REPO, "--cert-identity", identity, "--source-ref", ref,
                        "--deny-self-hosted-runners", "--bundle", str(bundle),
                        "--custom-trusted-root", str(ROOTS)],
                       env={"HOME": directory, "GH_NO_UPDATE_NOTIFIER": "1"},
                       check=True, timeout=30, stdout=subprocess.DEVNULL)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if archive.read("VERSION").decode() != job["target"]:
            raise ValueError("Wrong target version")
    return data


def write(path, data):
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as fd:
        fd.write(data)
        fd.flush()
        os.fsync(fd.fileno())
    tmp.replace(path)


def supervise(args):
    import fcntl
    os.umask(0o077)
    config = yaml.safe_load(Path(args[1]).read_text())
    root = Path(config.get("buffer", {}).get("directory", "/var/lib/logivelle-agent")).resolve()/"runtime"
    root.mkdir(parents=True, exist_ok=True)
    lock = (root/"lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    statefile = root/"state.json"
    request = root/"request.json"
    healthy = root/"healthy"
    state = json.loads(statefile.read_text()) if statefile.exists() else {}
    stopping = False
    child = None

    def stop(*_):
        nonlocal stopping
        stopping = True
        if child and child.poll() is None:
            child.terminate()

    def save():
        write(statefile, json.dumps(state).encode())

    def finish(job, result):
        state["result"] = {"id": job["id"], "state": result}
        state.pop("trial", None)
        save()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if "trial" in state:
        finish(state["trial"], "rollback")
    while not stopping:
        request.unlink(missing_ok=True)
        healthy.unlink(missing_ok=True)
        trial = state.get("trial")
        release = trial if trial and trial["kind"] == "update" else state.get("active")
        program = BASE/"agent.py"
        running = VERSION
        if release and release["kind"] == "update":
            try:
                payload = unpack(release, VERSION)
                program = root/"collector.pyz"
                write(program, payload)
                running = release["target"]
            except Exception:
                if trial:
                    finish(trial, "rejected")
                    continue
                state.pop("active", None)
                save()
                program = BASE/"agent.py"
        env = dict(os.environ, LV_RUNTIME=str(root), LV_UPDATER=str(int(ROOTS.is_file() and os.access(VERIFIER, os.X_OK))),
                   LV_TRIAL=str(trial["id"] if trial else 0))
        child = subprocess.Popen([sys.executable, "-u", str(program), *args], env=env)
        deadline = time.monotonic()+90
        while child.poll() is None:
            if trial and not stopping:
                if healthy.exists() and healthy.read_text() == running:
                    if trial["kind"] == "update":
                        state["active"] = trial
                    finish(trial, "success")
                    trial = None
                elif time.monotonic() > deadline:
                    child.terminate()
                    try:
                        child.wait(10)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                    break
            time.sleep(.25)
        if stopping:
            return 0
        if trial:
            finish(trial, "rollback" if trial["kind"] == "update" else "failed")
            continue
        if not request.exists() or child.returncode:
            return child.returncode or 1
        job = json.loads(request.read_text())
        if job["kind"] == "update":
            try:
                unpack(job, running)
            except Exception as error:
                print("Update verification failed:", type(error).__name__, file=sys.stderr)
                finish(job, "rejected")
                continue
        elif job["kind"] != "restart":
            finish(job, "rejected")
            continue
        state["trial"] = job
        save()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--config":
        sys.exit(supervise(sys.argv[1:]))
    os.execv(sys.executable, [sys.executable, str(BASE/"agent.py"), *sys.argv[1:]])
