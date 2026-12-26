"""Build and verify the attested collector."""
import base64
import subprocess
import sys
import zipfile
from pathlib import Path
from managed import VERSION
from launcher import unpack


def package(output):
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write("agent.py", "__main__.py")
        archive.write("managed.py")
        archive.write("LICENSE")
        archive.writestr("VERSION", VERSION)


def verify(proof):
    data = Path("collector.pyz").read_bytes()
    job = {"target": VERSION, "bundle": base64.b64encode(data).decode(),
           "attestation": base64.b64encode(proof.read_bytes()).decode()}
    if unpack(job, "0.0.0") != data:
        raise RuntimeError("Unexpected content")
    try:
        unpack(dict(job, bundle=base64.b64encode(data+b"!").decode()), "0.0.0")
    except subprocess.CalledProcessError:
        pass
    else:
        raise RuntimeError("Modified collector accepted")
    print("<!-- logivelle-sigstore-v2:{bundle}.{attestation} -->".format(**job))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        package("collector.pyz")
    else:
        verify(Path(sys.argv[1]))
