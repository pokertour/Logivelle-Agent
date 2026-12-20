import base64
import io
import subprocess
import unittest
from unittest.mock import patch
from launcher import unpack
from publish import package, VERSION


class Verification(unittest.TestCase):
    @patch("launcher.subprocess.run")
    def test_pinned_workflow_and_version(self, run):
        output = io.BytesIO()
        package(output)
        data = output.getvalue()
        job = dict(target=VERSION, bundle=base64.b64encode(data), attestation="e30=")
        self.assertEqual(unpack(job, "0.1.0"), data)
        args = run.call_args.args[0]
        self.assertIn("https://github.com/pokertour/Logivelle-Agent/.github/workflows/image.yml@refs/tags/v"+VERSION, args)
        self.assertIn("--deny-self-hosted-runners", args)
        with self.assertRaises(ValueError):
            unpack(job, VERSION)
        with self.assertRaises(ValueError):
            unpack(dict(job, target="8.0.0"), "0.1.0")
        with self.assertRaises(KeyError):
            unpack(dict(target=VERSION, bundle=job["bundle"]), "0.1.0")
        run.side_effect = subprocess.CalledProcessError(1, ["gh"])
        with self.assertRaises(subprocess.CalledProcessError):
            unpack(job, "0.1.0")
