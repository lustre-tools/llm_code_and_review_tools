"""Gerrit attention dashboard for the Lustre CI."""

import re
from pathlib import Path


def _version() -> str:
    # In a checkout, the commits since the release count as patch steps.
    try:
        from llm_tool_common.version import checkout_version
        found = checkout_version("gerrit-dashboard", __file__)
        if found:
            return found
    except Exception:  # noqa: BLE001 - optional, never fail an import
        pass
    # pyproject.toml is the single source of the release number, so a
    # checkout or editable install reads it directly: installed metadata
    # would keep the version from the last `pip install`.
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    try:
        text = pyproject.read_text()
        if re.search(r'^name = "gerrit-dashboard"$', text, re.M):
            m = re.search(r'^version = "([^"]+)"$', text, re.M)
            if m:
                return m.group(1)
    except OSError:
        pass
    try:
        from importlib.metadata import PackageNotFoundError, version
        try:
            return version("gerrit-dashboard")
        except PackageNotFoundError:
            from llm_tool_common.version import bundled_version
            return bundled_version("gerrit-dashboard")
    except Exception:  # noqa: BLE001 - never fail an import over a label
        return "unknown"


__version__ = _version()
