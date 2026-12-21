# test-agent

Lends a host's spare capacity to a Lustre test hub. The agent asks the hub
for baseline test jobs -- one Lustre configuration (OS targets, kernels,
node counts, backend), the suites to run and a Lustre commit -- and runs
each on [ltvm](https://github.com/lustre-tools/lustre-test-vms) VMs on this
host, the way autotest runs them, then sends every subtest's result back.

- **It only uses what is spare.** A job starts only when ltvm's memory
  budget and the disk where the VMs live have room for its whole cluster,
  less a reserve kept for you: one VM's worth (2.5 GB) by default, none on a
  host marked `--dedicated`. VMs you start yourself count against the same
  budget, so the agent backs off when you use the machine.
- **It prefers what this host already has.** The hub hands out first the
  configurations whose ltvm images are built here, and others only when
  those run out, so fast hosts end up doing more.
- **It runs data, not commands.** A job is a configuration, suite names and
  a commit hash, each checked against a strict pattern before it reaches
  ltvm, git or a shell. The hub cannot make the agent run anything else.
- **Stopping is clean.** `test-agent pause` takes no new jobs; stopping the
  service interrupts running jobs, which destroy their VMs, and gives them
  back to the hub for another host.

## Setup

You need a working ltvm on the host (`ltvm list` runs, and `ltvm build
lustre` works: podman installed) and a token from the hub's operator, who
creates one per host.

```bash
./install.sh                                   # this repository's tools, test-agent included
read -rs TEST_AGENT_TOKEN && export TEST_AGENT_TOKEN   # paste the token (not echoed, not in ps)
test-agent setup --hub https://HUB                  # checks ltvm and the token
test-agent service install                     # systemd --user (Linux) / launchd (macOS)
test-agent status
```

On Linux, `sudo loginctl enable-linger $USER` keeps the service running
when you log out and starts it at boot.

Useful `setup` options (each can be changed later by running `setup` again):

| Option | Meaning |
|---|---|
| `--max-jobs N` | clusters at a time, at most (default 2) |
| `--dedicated` | a test-only machine: keep no memory back |
| `--reserve-mb N` | memory kept for you (default 2560, one VM) |
| `--vm-dir DIR` | where the agent's VM disks go (`LTVM_VM_DIR`), e.g. a big scratch disk or tmpfs |
| `--local-only` | only configurations whose images are already built here |
| `--idle-only-minutes N` | macOS: start jobs only after N minutes without keyboard or mouse input |
| `--min-free-gb N` | disk left free where the VMs live, besides 12 GB per cluster (default 20) |

## What it keeps

Under `~/.local/share/test-agent` (`--data-dir`): a Lustre clone, one build
tree per OS target and kernel, each job's logs (`jobs/<id>/`: the suite logs,
ltvm's create/build/deploy logs, `result.json`) and results not yet sent
(`unsent/`, retried until the hub takes them). The settings, with the token,
are in `~/.config/test-agent/config.json`, mode 0600.

VMs are named `ta<N>-mds1`, `ta<N>-oss1`, `ta<N>-client1`, ... A cluster
left behind by a killed agent is destroyed the next time it starts.

## Commands

All print JSON (`--envelope` for the `{ok, data, meta}` wrapper).

```
test-agent setup ...          save the hub, token and limits; check ltvm and the token
test-agent status             service state, the hub's view, this host, recent jobs
test-agent pause | resume     stop / restart taking new jobs (running ones go on)
test-agent service install    run in the background; uninstall, status
test-agent run [-v]           the agent in the foreground (what the service runs)
```

## Hosts joined by InfiniBand

With ltvm's clusters across hosts (`cluster create --node-host`), an agent
can run each cluster's servers on peer machines and its clients here, all
joined over InfiniBand through SR-IOV VFs. Such an agent takes the hub's
`o2ib` jobs too.

```bash
test-agent setup --hub https://HUB \
    --peer cluster1.local=0000:02:00.1,0000:02:00.2 --vf 0000:02:00.1 --vf 0000:02:00.2
```

Every machine needs the same ltvm, `sudo -n` for this user, and VFs bound to
vfio-pci; this user must reach each peer with an ssh key, and a subnet
manager must run on the fabric. `--ib-subnet` picks the IPoIB addresses
(default 10.199.0.0/24); `--no-peers` turns it off.

## Not yet

- Configurations that need nodes of two architectures (x86_64 servers with
  aarch64 clients): clusters across hosts join them over InfiniBand only,
  and an aarch64 host with an HCA is rare; a TCP route between the hosts'
  VM networks would cover them.
