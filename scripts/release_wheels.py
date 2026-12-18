#!/usr/bin/env python3
"""Build and smoke-test every distribution in a disposable CI environment."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from importlib import metadata
from pathlib import Path

from release import previous_release, projects


def pip(*args):
    subprocess.run([sys.executable, "-m", "pip", *args], check=True)


def copy_wheels(packages, source, dist):
    """Keep the original bytes and checksums for previously released versions."""
    sums = (source / "SHA256SUMS").read_text().splitlines()
    for package in packages:
        name = re.sub(r"[-_.]+", "_", package["name"]).lower()
        pattern = f"{name}-{package['version']}-*.whl"
        wheels = list(source.glob(pattern))
        if len(wheels) != 1:
            sys.exit(f"expected exactly one previous wheel matching {pattern}")
        wheel = wheels[0]
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        if f"{digest}  {wheel.name}" not in sums:
            sys.exit(f"bad or missing checksum for {wheel.name}")
        shutil.copyfile(wheel, dist / wheel.name)


def main():
    if not os.environ.get("CI"):
        sys.exit("Run in a disposable CI environment. This installs the wheels.")
    dist = Path("dist")
    if list(dist.glob("*.whl")):
        sys.exit("dist already contains wheels")
    # A first release needs a wheel even when its declared version stays the same.
    previous = previous_release(os.environ["GITHUB_REF_NAME"].removeprefix("release/"))
    original = projects(previous) if previous else {}
    packages = {p: tomllib.loads(p.read_text())["project"] for p in projects("HEAD")}
    changed = [p for p in packages if p not in original or
               packages[p]["version"] != original[p]["version"]]
    unchanged = [packages[p] for p in packages if p not in changed]
    token = os.environ.pop("GH_TOKEN", "")
    if unchanged:
        with tempfile.TemporaryDirectory() as source:
            subprocess.run(["gh", "release", "download", previous, "--dir", source,
                            "--pattern", "*.whl", "--pattern", "SHA256SUMS"],
                           env=dict(os.environ, GH_TOKEN=token), check=True)
            copy_wheels(unchanged, Path(source), dist)
    # Supply the local gerrit-cli explicitly. An unrelated PyPI package shares the name.
    pip("wheel", "--no-deps", "--no-build-isolation", "--wheel-dir", dist,
        *(p.parent.resolve() for p in changed))
    wheels = sorted(dist.glob("*.whl"))
    if len(wheels) != len(packages):
        sys.exit("expected one wheel per distribution")
    # drgn needs a suitable kernel environment. Its CLI can report a version without it.
    pip("install", *(w for w in wheels if not w.name.startswith("lustre_drgn_tools-")))
    drgn = list(dist.glob("lustre_drgn_tools-*.whl"))
    if drgn:
        pip("install", "--no-deps", *drgn)

    env = dict(os.environ, LLM_TOOLS_NO_UPDATE_CHECK="1", LLM_TOOLS_TELEMETRY="0")
    versions = {}
    for package in packages.values():
        name, version = package["name"], package["version"]
        if metadata.version(name) != version:
            sys.exit(f"{name} wheel version differs from {version}")
        versions[name] = version
        for command in package.get("scripts", {}):
            output = subprocess.check_output([command, "--version"], env=env, text=True)
            if not output.strip().endswith(" " + version):
                sys.exit(f"{command} expected {version}, got {output!r}")
            print(output.strip())
    (dist / "versions.json").write_text(json.dumps(versions, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
