"""test-agent: runs a Lustre test hub's jobs on ltvm VMs on this host."""

from importlib import metadata

try:
    __version__ = metadata.version("test-agent")
except metadata.PackageNotFoundError:  # running from a checkout
    __version__ = "0.6.0"
