"""Produce a detached signature over a self-contained collector zipapp."""
import base64
import io
import subprocess
import sys
import zipfile
from pathlib import Path
from managed import VERSION


def package(key, version=VERSION):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write("agent.py", "__main__.py")
        archive.write("managed.py")
        archive.writestr("VERSION", version)
    data = output.getvalue()
    signature = subprocess.check_output(
        ["openssl", "dgst", "-sha256", "-sign", str(key)], input=data)
    return {"target": version, "bundle": base64.b64encode(data).decode(),
            "signature": base64.b64encode(signature).decode()}


if __name__ == "__main__":
    signed = package(Path(sys.argv[1]))
    print("<!-- logivelle-bundle:{bundle}.{signature} -->".format(**signed))
