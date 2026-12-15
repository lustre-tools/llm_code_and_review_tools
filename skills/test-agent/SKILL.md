---
name: test-agent
description: This skill should be used to set up, check or troubleshoot test-agent, which runs a Lustre test hub's baseline jobs on ltvm VMs on this host in its spare capacity - "add this host to the test hub", "set up the test agent", "lend this machine to dyntest", "is the test agent running", "what is the agent doing", "why is the agent not taking jobs", "pause the test agent", "the agent's job failed", "where are the agent's logs", "stop the agent using my memory". Covers setup with the hub's token, the service, the room and reserve rules, pausing, reading a job's logs and the common failures.
version: 0.1.0
---

# test-agent: running a test hub's jobs on this host

`test-agent` asks a Lustre test hub for baseline jobs and runs each as an
ltvm cluster on this host: create the VMs, build and install Lustre at the
job's commit, run the suites as autotest does, send every subtest result
back, destroy the VMs.  It takes a job only when the whole cluster fits in
ltvm's memory budget less a **reserve** for the host's owner (one VM, 2560
MB, unless `--dedicated`) and the VM disk has room.  Output is JSON.

## Setting a host up

1. ltvm must work first: `ltvm list` and `ltvm target list` run, podman is
   installed (`ltvm build lustre` needs it).  Fix ltvm before the agent.
2. The hub's operator creates the host and gives a token (`dta_...`),
   shown once.  Never paste it into a commit, an issue or a chat log.
3. ```bash
   read -rs TEST_AGENT_TOKEN && export TEST_AGENT_TOKEN   # paste it; not echoed, not in ps
   test-agent setup --hub https://HUB                       # checks ltvm + token
   test-agent service install
   test-agent status
   ```
   `setup` fails with `AUTH_FAILED` for a wrong or revoked token and
   `CONFIG_ERROR` when ltvm does not run.  On Linux, if `service install`
   warns that lingering is off, the user needs
   `sudo loginctl enable-linger $USER` (ask them; it needs root).

Ask the user before `--dedicated` (it gives away all memory ltvm will
grant) and before raising `--max-jobs`.

### Hosts joined by InfiniBand (clusters across hosts)

A user with two or more machines whose HCAs share an InfiniBand fabric
can run each job's cluster across them: the servers on the peers, the
clients on this host, over real o2ib.  Such an agent also takes the
hub's `o2ib` jobs.

- Needs: the same ltvm (with `cluster create --node-host`) on every
  machine; this user reaching each peer with a key (`ssh -o
  BatchMode=yes PEER ltvm --version` works) and `sudo -n` on every
  machine (a VF needs a root QEMU); SR-IOV VFs bound to vfio-pci on
  each HCA; a subnet manager on the fabric.
- ```bash
  test-agent setup --hub https://HUB \
      --peer cluster1.local=0000:02:00.1,0000:02:00.2 \
      --vf 0000:02:00.1 --vf 0000:02:00.2
  ```
  `--peer HOST=VF[,VF...]` lists the VFs the agent may give that host's
  server nodes, `--vf` this host's for the clients, `--ib-subnet` the
  IPoIB addresses (default 10.199.0.0/24).  `setup` prints each peer's
  ltvm version, or a warning when it cannot reach it.  `--no-peers`
  turns it off.
- A VF a stopped VM holds is still taken: give the agent VFs no other
  VM uses.  A job waits (and goes back to the hub) when its nodes need
  more free VFs than there are.
- Ask the user which VFs and hosts the agent may use: other people's
  VMs on those hosts are not the agent's.

## Is it working?

`test-agent status` shows:
- `service`: `active`/`running` -- else see the logs below.
- `hub`: the host name the hub knows it by, and `claimed`/`queued` counts.
  `queued: 0` means there is simply nothing to do.
- `host.targets`: ltvm images built here; the hub hands these
  configurations out first.
- `jobs`: recent jobs with `progress` (stage, tests done/failed) or
  `result`.
- `unsent`: results the hub has not accepted yet (retried every minute).

It takes no job when: `paused` is true (`test-agent resume`); `max_jobs`
are running; memory (with the reserve) or disk is short -- it gives the
job back and asks again in 3 minutes; or three jobs failed within minutes
(a host problem; it waits 30 minutes).

## Logs

- The agent: `journalctl --user -u test-agent` (Linux) or
  `~/.local/share/test-agent/logs/agent.log` (macOS).
- One job: `~/.local/share/test-agent/jobs/<id>/` -- `agent-job.log`
  (the job's own log), `ltvm-create.log`, `ltvm-build.log`,
  `ltvm-deploy.log`, `ltvm-mount.log`, `<suite>.log` (test-framework
  output), `result.json`.

A job that fails in `ltvm-create`/`build`/`deploy` is a host or ltvm
problem: the hub gives it to another host and does not offer it here
again.  Check `ltvm-*.log`, fix ltvm, then `test-agent resume` if paused.
Subtest failures are results, not agent problems.

## Stopping

`test-agent pause` stops taking jobs; running ones finish.  Stopping the
service (`systemctl --user stop test-agent`) interrupts running jobs:
each destroys its VMs (up to a few minutes) and the hub gives it to
another host.  Do not `ltvm cluster destroy` a `ta<N>` cluster while the
agent runs it; the agent destroys leftovers itself when it starts.
