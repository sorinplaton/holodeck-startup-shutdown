# Lessons learned

The tool was ported from scripts that shut down and started one VCF 9.1 Holodeck lab dozens of times in
November 2026. Each item below is a failure seen on that lab and the step that now prevents or reports it.

## vSphere Supervisor and VKS

- **Supervisor control plane power-on.** VCF 9.1 documents powering the control plane VMs on from their ESX host
  ("Start the Supervisor Control Plane Nodes"), and the tool does that right after it starts wcp. On one lab a control
  plane VM started that way waited forever for its key; the cause turned out to be a Supervisor version missing from
  the vCenter catalog after a vCenter upgrade (wcp aborted every sync before it delivered the key), not the power-on
  itself. Upgrade the Supervisor after a vCenter upgrade, before any cold shutdown. vCenter refuses administrator
  vMotion and NIC connect on that VM. It happened again on the management domain after its vCenter went to 9.1.2 with
  the Supervisor still on `vsc9.1.1.0`: in the VM, `hypercrypt` logs "Keys not present in /dev/shm/secret, will wait
  indefinitely", kubelet and etcd stay inactive, the Supervisor VIP does not answer, and wcpsvc.log repeats "supervisor
  version ... not found in catalog". A wcp restart with a guest shutdown of the control plane changed nothing.
  `supervisor-fix` and the start report it as "control plane key" (blocking, no automatic fix).
- **vSAN Restart Cluster and the Supervisor.** A Restart Cluster on a workload domain with vSphere Supervisor ended
  "Wait for HA enable failed" and left the cluster disabled (EAM and DRS refused every action). VCF 9.1 documents
  `reboot_helper.py` for such domains, which the tool follows; for the wizard path it checks the HA agents and runs the
  restart once more.
- **Restart Cluster on the management domain.** After a vSAN Shutdown Cluster, the host that orchestrates the restart
  brings the hosts out of maintenance mode, turns vSAN member updates back on and starts the management vCenter by
  itself, but it recorded only `vsanMemberShipUpdateEnabled`. Restart Cluster then failed at once ("General vSAN
  error", last error "Invalid toAchievePowerStatus"), also after the status was set back to `clusterPoweredOff`. With
  the vCenter answering, recording `vcVMPoweredOn` (`UpdateClusterPowerStatus`) and running Restart Cluster again
  finished it (HA on, `clusterPoweredOn`). The tool now does that, and first waits for the vCenter's vSAN health
  service: a restart sent right after the vCenter API answered got 503.
- **Edges that were off at shutdown.** The start powers on a domain's edges that were off only when none of its edges
  was running at shutdown (they had crashed). Edges kept off on purpose, such as NSX Federation edges, stay off.
- **NSX ports at start.** A VM adapter on an NSX segment needs a host port tied to its VIF. hostd asks the NSX agent
  for it when the VM is registered, moved to the host or reloaded, and when hostd starts, but not at a plain power-on.
  At a lab start the hosts boot before any NSX Manager runs: the request fails after about 46 s and is dropped for
  good. Every later power-on on that host starts the adapter disconnected ("Failed to connect port to opaque network:
  Not found"), and the Supervisor ends in config ERROR ("Failed to reconcile ifaces"). A `vim-cmd vmsvc/reload` with
  the NSX Manager up creates the port in under a second, so the start reloads every powered-off VM on an NSX segment
  just before wcp starts.
- **Hold wcp in the management domain.** Its own vCenter starts wcp at boot, and wcp powers the control plane VM on
  about two minutes later, before NSX runs. The start stops wcp as soon as vmon has started it (a stop sent earlier
  does not hold) and starts it again after the NSX ports.
- **HA can block EAM.** HA that tried a failover while hosts and vSAN were still coming back keeps the control plane
  VM "HA protected", and EAM then refuses its power-on. HA off and on clears it.
- **Spherelet after a control plane change.** The hosts' spherelet can keep talking to the old control plane
  ("Kubelet stopped posting node status"); a restart fixes it (a repair, behind `--allow-repairs`).
- **VKS cordon and pause** are recorded per cluster and per node, so a start only undoes what the shutdown did.

- **Supervisor control plane on an overloaded host.** A workload domain's only control plane VM sat on the slowest
  nested host at 98% host CPU and about 11% CPU ready. Its Cluster API controllers lost their leases and crash-looped,
  so the VKS admission webhook had no endpoints and no VKS machine could be replaced. vCenter refuses to move a
  Supervisor VM, so the start ends with a warning naming the host and its CPU figures, and `supervisor-fix` shows the
  same as "control plane placement".

## Power cut

- **A start without a shutdown record.** After a power cut there is no record, and powering the hosts on leaves HA to
  restart the VMs in no particular order: the Supervisor control plane can come up before NSX with its adapter
  disconnected, and none of the Supervisor checks run. `start --cold` now replays the record of the last start
  (`power-record.last.json`) in the normal order and runs every check; VMs HA already restarted are left running.

## vCenter and HA

- **Services left stopped after a slow vCenter boot.** A workload vCenter that came up under load left four services
  that start automatically stopped (`vmware-certificateauthority`, `vmware-certificatemanagement`,
  `vmware-infraprofile`, `vmware-topologysvc`). wcp then stayed CONFIGURING with "Unable to get TLS certificate for
  vCenter HTTP Reverse Proxy ... code: 503". Before wcp starts, the start now lists the stopped services, starts every
  one whose start type is AUTOMATIC (in the background on the vCenter: one start took over two minutes) and waits.
- **DRS VM-to-host rules beat "where it ran".** Placing nested hosts back on the physical host they ran on at
  shutdown undid the lab's "should run on" rules, because DRS had moved two hosts to the wrong server that day. An
  enabled VM-to-host rule now decides; the recorded host is used only for a nested host no rule covers.

- **Maintenance-mode tasks after every host boot.** On this lab the workload hosts start a `HostPowerMode::maintenance`
  task at boot that cannot be cancelled; HA agents then do not start on those hosts until vpxd restarts. Expect to
  run the start with `--allow-repairs` (the menu asks).

- **Maintenance-mode tasks that never end.** Hosts powered off in maintenance mode start a
  `HostPowerMode::maintenance` task at boot that can hang. It blocks the exit from maintenance mode and the HA agent
  install. The start cancels it; only a vpxd restart clears one that cannot be cancelled.
- **HA enabled with no agents.** Admission control then counts no failover capacity and refuses every power-on. HA
  off and on, then "Reconfigure for vSphere HA" per host.
- **License service.** Right after a vCenter boots the HA change can fail with "License not available"; the license
  server starts before HA and the change is retried.
- **Exit maintenance mode through vCenter** when it answers. esxcli behind vCenter's back left wcp's own maintenance
  tasks hanging on every host.

## vSAN

- **A cache that was never destaged.** A host powered off with a 6.9 GB cache write log came back congested, stalled
  I/O, made its components stale, hung the vCenter on top and started a 1.4 TB rebuild. "Resync 0" did not show it.
  The shutdown now waits for every cache disk to destage below 4 GB before power-off, and refuses to start a
  shutdown while vSAN is not quiet. `Stuck elevator detection triggered` in vmkernel.log was the earliest sign.
- **reboot_helper.py recover** needs every object healthy within about 30 s; objects still resyncing make it end
  "Recovery is not ready". A rerun is safe, so the start waits for the resync and runs it again.
- **Pacing at start.** Booting a whole tier at once pushed a cache write log over its limit; each tier now waits for
  the backlog to drop first, and heavy tiers start a few VMs at a time.
- **The vSAN Shutdown Cluster wizard** left HA broken and the Supervisor disabled after "Restart Cluster" twice, and
  it needs vCenter on the way back up. `reboot_helper.py` does not.

## NSX

- **No hard stop for NSX appliances.** A manager forced off without VMware Tools came back with a root filesystem
  that needed a manual fsck and a torn last record in its Corfu database; Corfu then refused to start while the VM
  looked powered on. Appliances and edges without Tools are shut down through the NSX API, and `nsx-corfu` checks the
  newest log segments.
- **NSX STABLE, not Tools running.** A manager can run VMware Tools with Corfu down; the start waits for cluster
  STABLE and records why when it does not come.
- **Start the edges even if they were off.** Edges that crashed before a shutdown were not recorded, and the domain's
  Supervisor never came back.

## VCF services runtime and VCF Automation

- **A power cut can corrupt the runtime's etcd.** After a hard power-off, the VCF services runtime (one control plane
  node) answered the API login and 404 on everything else, and the start's recovery check never passed. On the
  control plane node etcd crash-looped with a bbolt panic (`freepages: failed to get all reachable pages`), so
  kube-apiserver could not start and Broadcom's KB 440862 script (which needs kubectl) could not run. The runtime keeps
  automatic etcd snapshots in `/var/lib/vmsp/etcd-snapshots/` on the control plane node. The repair that worked:
  move `etcd.yaml` and `kube-apiserver.yaml` out of `/etc/kubernetes/manifests`, keep `/var/lib/etcd` aside, `zstd -d`
  the newest snapshot from before the damage, `etcdutl snapshot status` it, `etcdutl snapshot restore` it as a single
  member with the node's name and peer URL, put `etcd.yaml` back, `systemctl restart kubelet` (it is in crash-loop
  back-off), then `kube-apiserver.yaml`. The runtime's own `service-startup.service` then uncordoned the nodes and ran
  its startup task. `holodeck-startup-shutdown health` shows such a runtime as down. Do not test sudo wrappers against
  `vmware-system-user`: three failed sudo attempts lock the account for about 15 minutes.

- **Shut the runtime down through its API.** Guest-shutting the nodes under a running runtime let its Cluster API
  controller power workers back on two seconds later; they ended forced off. The runtime API scales services down
  first, and the tool keeps stopping nodes that come back.
- **Control plane nodes first at start**, then the workers; otherwise the nodes can stay cordoned with the
  power-off marker left behind (KB 440862) and the services never scale back up. The tool reports that state.

## Appliances and clocks

- **Powered on is not working.** A vCenter ran for hours with read-only filesystems (UI 200, API 503). The start ends
  with a functional check of every appliance.
- **Clocks.** chrony runtime nodes only step right after chronyd starts, and ntpd refuses to step more than 1000 s.
  Only appliances whose HTTPS Date header is off by more than 30 s are fixed.

## Operations

- **Resume, do not restart.** Most failed runs were one-off glitches (an API timeout, a 503 during a service restart).
  The record makes a second run continue where the first stopped, and one automatic retry covers transient errors.
- **DRS and nested hosts.** DRS ignored "should" rules at power-on and placed nested hosts on the wrong physical host;
  the start moves them back, keeping their vApp.
- **Hundreds of leftover vSphere Pod VMs** on one host made a single `vm.info` call time out; VM lists are read in
  batches.
- **vCenter root locks after three failed logins, and on VCF 9.1 it stays locked.** `/etc/security/faillock.conf`
  ends with `unlock_time = 0` and `root_unlock_time = 0`, and the failures are kept in `/var/log/faillock`, so neither
  waiting nor a reboot clears them. Trying candidate passwords locked a workload vCenter's root account; every wcp and
  VKS step on that domain then failed for the rest of the day with the correct password. Discovery now tries one root
  password per vCenter, the exact entry for that vCenter first. A password changed after the export belongs in a
  second passwords file. To clear the lock without root: as the SSO administrator, create a temporary local
  superAdmin (`POST /api/appliance/local-accounts`), turn Bash access on for an hour (`PUT /api/appliance/access/shell`),
  log in as that user, run `shell`, then `sudo faillock --user root --reset`; delete the account and turn Bash access
  off again. vCenter 9 does not reset root's password through the API without the old one.
