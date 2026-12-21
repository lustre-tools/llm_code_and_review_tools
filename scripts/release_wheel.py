#!/usr/bin/env python3
"""Build a single wheel from the Git index, including staged release versions."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from release import git, numbers, projects

NAME = "llm-code-and-review-tools"


def dependencies(packages):
    """Keep all external constraints. Internal imports are satisfied by the wheel."""
    bundled = {canonicalize_name(p["name"]): p["version"] for p in packages}
    minimums, required, drgn = {}, set(), set()
    for package in packages:
        for spec in package.get("dependencies", []):
            req = Requirement(spec)
            name = canonicalize_name(req.name)
            if name in bundled:
                if bundled[name] not in req.specifier:
                    raise ValueError(f"{package['name']} requires {spec}, bundling {bundled[name]}")
                continue
            if name == "drgn":
                drgn.add(spec)
                continue
            # Keep the strongest simple lower bound for shared dependencies.
            # Leave more complex constraints intact for pip's resolver.
            if not (req.extras or req.marker) and len(req.specifier) == 1:
                bound, = req.specifier
                if bound.operator == ">=":
                    floor = Version(bound.version)
                    minimums[name] = max(floor, minimums.get(name, floor))
                    continue
            required.add(spec)
    required.update(f"{name}>={floor}" for name, floor in minimums.items())
    return sorted(required), {"drgn": sorted(drgn)}


def stage(root, version):
    """Collect the tracked sources and their own setuptools package data."""
    checkout = root / "checkout"
    src = root / "src"
    src.mkdir()
    subprocess.run(["git", "checkout-index", "--all", f"--prefix={checkout}/"], check=True)
    packages, scripts, data, versions = [], {}, {}, {}
    for path in projects("HEAD"):
        config = tomllib.loads((checkout / path).read_text())
        project = config["project"]
        packages.append(project)
        name = project["name"]
        module = canonicalize_name(name).replace("-", "_")
        if (src / module).exists():
            raise ValueError(f"duplicate package: {name}")
        versions[name] = project["version"]
        for command, entry in project.get("scripts", {}).items():
            if command in scripts:
                raise ValueError(f"duplicate command: {command}")
            scripts[command] = entry

        # Most packages live in <project>/<module>. Also handle the common
        # library's src layout and lustre-drgn-tools' explicit package-dir.
        settings = config["tool"]["setuptools"]
        directory = checkout / path.parent
        if module in settings.get("package-dir", {}):
            source = directory / settings["package-dir"][module]
        else:
            where, = settings["packages"]["find"].get("where", ["."])
            source = directory / where / module
        if not (source / "__init__.py").is_file():
            raise ValueError(f"cannot find package {module} for {path}")
        source.rename(src / module)
        data.update(settings.get("package-data", {}))

    shutil.copyfile(checkout / "LICENSE", root / "LICENSE")
    shutil.copyfile(checkout / "skills/gerrit-patch-workflow/deconflicting.md",
                    src / "lreview/deconflicting.md")
    manifest = json.dumps({"release": version, "tools": versions}, indent=2, sort_keys=True) + "\n"
    (src / "llm_tool_common/versions.json").write_text(manifest)
    data.setdefault("llm_tool_common", []).extend(["versions.json", "py.typed"])
    required, extras = dependencies(packages)
    config = {
        "build-system": {"requires": ["setuptools>=77"], "build-backend": "setuptools.build_meta"},
        "project": {
            "name": NAME, "version": version,
            "description": "LLM code and review tools for Lustre development",
            "license": "BSD-2-Clause AND MIT",
            "license-files": ["LICENSE", "src/lustre_drgn_tools/LICENSE"],
            "requires-python": ">=3.11",
            "dependencies": required, "optional-dependencies": extras, "scripts": scripts,
        },
        "tool": {"setuptools": {
            "include-package-data": False,
            "packages": {"find": {"where": ["src"], "namespaces": False,
                                  "exclude": ["*.tests", "*.tests.*"]}},
            "package-data": data,
        }},
    }
    return config, manifest


def build(version, dist):
    import tomli_w

    numbers(version)
    if any(dist.glob("*.whl")):
        sys.exit("dist already contains wheels")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, manifest = stage(root, version)
        (root / "pyproject.toml").write_text(tomli_w.dumps(config))
        env = dict(os.environ, SOURCE_DATE_EPOCH=git("log", "-1", "--format=%ct"))
        subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps",
                        "--no-build-isolation", "--wheel-dir", dist, root], env=env, check=True)
        (dist / "versions.json").write_text(manifest)


def verify(version, dist):
    """Exercise the installed commands away from the source checkout."""
    wheel = metadata.distribution(NAME)
    if wheel.version != version:
        sys.exit(f"expected {NAME} {version}, got {wheel.version}")
    embedded = wheel.locate_file("llm_tool_common/versions.json")
    if embedded.read_bytes() != (dist / "versions.json").read_bytes():
        sys.exit("installed version inventory differs from release asset")
    inventory = json.loads(embedded.read_text())
    packages = [tomllib.loads(p.read_text())["project"] for p in projects("HEAD")]
    versions = {p["name"]: p["version"] for p in packages}
    if inventory != {"release": version, "tools": versions}:
        sys.exit("version inventory differs from the prepared projects")
    entries = {e.name: e.value for e in wheel.entry_points if e.group == "console_scripts"}
    if entries != {k: v for p in packages for k, v in p.get("scripts", {}).items()}:
        sys.exit("installed commands differ from the prepared projects")
    for resource in ("gerrit_cli/graph/templates/graph.html",
                     "gerrit_dashboard/templates/classic/dashboard.html",
                     "gerrit_dashboard/static/tlc/css/base.css",
                     "lreview/benchmark/cases.json", "lreview/deconflicting.md",
                     "lustre_drgn_tools/lustre_triage.py"):
        if not wheel.locate_file(resource).is_file():
            sys.exit(f"missing wheel resource: {resource}")
    env = dict(os.environ, LLM_TOOLS_NO_UPDATE_CHECK="1", LLM_TOOLS_TELEMETRY="0")
    env.pop("PYTHONPATH", None)
    with tempfile.TemporaryDirectory() as tmp:
        for project in packages:
            expected = project["version"]
            for command in project.get("scripts", {}):
                output = subprocess.check_output([command, "--version"], env=env, cwd=tmp, text=True)
                if not output.strip().endswith(" " + expected):
                    sys.exit(f"{command} expected {expected}, got {output!r}")
                print(output.strip())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version")
    parser.add_argument("--verify", action="store_true", help="check the installed wheel instead")
    args = parser.parse_args()
    (verify if args.verify else build)(args.version, Path("dist"))
