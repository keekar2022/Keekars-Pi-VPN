# Concept: Mukesh Kesharwani
# Contact: mukesh.kesharwani@adobe.com

import hashlib
import json
import re
from pathlib import Path

import pytest


VENDOR = Path(__file__).resolve().parents[1] / "app" / "static" / "vendor"


@pytest.mark.parametrize(
    "package,filename,pattern,sha256",
    [
        (
            "chart.js",
            "chart.umd.min.js",
            r"Chart\.js v([0-9.]+)",
            "aa7281a46b2bee72d57d87f710ff7d4e085b6c44681b0eb79556dd2513c96ea8",
        ),
        (
            "htmx.org",
            "htmx.min.js",
            r'version:"([0-9.]+)"',
            "d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717",
        ),
    ],
)
def test_vendored_bundle_matches_audited_release(package, filename, pattern, sha256):
    manifest = json.loads((VENDOR / "package.json").read_text())
    lock = json.loads((VENDOR / "package-lock.json").read_text())
    bundle = (VENDOR / filename).read_bytes()
    match = re.search(pattern, bundle.decode())

    assert match is not None
    assert match.group(1) == manifest["dependencies"][package]
    assert lock["packages"][f"node_modules/{package}"]["version"] == match.group(1)
    assert hashlib.sha256(bundle).hexdigest() == sha256
