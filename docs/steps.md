# Steps and their sources

Each step of a shutdown and a start, in order, with the Broadcom document or KB it follows. Where the tool departs
from the documented procedure, the reason is given. KB links use the form
`https://knowledge.broadcom.com/external/article?articleNumber=<number>`.

Main reference: VCF 9.1 documentation, *Shutdown and Startup of VMware Cloud Foundation* (the pages "Shut Down a
Workload Domain", "Shut Down the Management Domain", "Start the Management Domain", "Start a Workload Domain",
"Shut Down VCF Management Services" and "Start VCF Management Services", and their child pages for vSAN, the
Supervisor, VCF Automation, VCF Operations and the NSX Edges). Checked against the 9.1 pages on 2026-12-01.

## Shutdown

| # | Step | Source | Notes |
|---|---|---|---|
| 0 | Re-check the inventory, vSAN quiet gate, on-demand NSX and SDDC Manager backups | Tool | The vSAN gate waits up to 30 min for resync 0, no congestion, no inaccessible objects and a cache backlog under 4 GB, else refuses. Backups go to the targets the appliances already have. |
| 1 | Per domain with a Supervisor: cordon every VKS node | VCF 9.1 "Prepare the VKS clusters"; KB 446899 | kubectl on a Supervisor control plane VM instead of the vcf CLI. |
| 2 | Stop the Workload Control Plane service (`vmon-cli -k wcp`) | KB 446899 | While wcp runs it restarts what is stopped below it. |
| 3 | Pause every VKS cluster (`spec.paused: true`) | VCF 9.1 "Prepare the VKS clusters" | Only clusters this shutdown paused are unpaused later. |
| 4 | vSphere HA off, only on clusters that use `reboot_helper.py` | VCF 9.1 "Shut Down vSAN and the ESX Hosts in a Workload Domain with vSphere Supervisor" | The vSAN Shutdown Cluster wizard handles HA itself and puts it back at restart. |
| 5 | vSAN object repair timer raised to 1440 min | KB 327031 | Restored at the end of the start. Needs pyVmomi. |
| 6 | Workload domain: Supervisor control plane, VKS workers, VKS control planes, vSphere Pods, other VMs | VCF 9.1 "Shut Down a Workload Domain"; KB 446899 | Pods are forced off: they have no guest OS. |
| 7 | Workload domain: NSX Edges / VNAs | VCF 9.1 "Shut Down a Workload Domain" | Edges without VMware Tools: OS shutdown through the NSX API. |
| 8 | Workload domain: its NSX Manager (runs in the management domain) | VCF 9.1 "Shut Down a Workload Domain" | |
| 9 | Workload domain hosts. With vSphere Supervisor: resync 0, member updates ignored, `reboot_helper.py prepare`, maintenance mode (no data migration), cache destaged, hosts off. Without: vSAN Shutdown Cluster | VCF 9.1 "Shut Down vSAN and the ESX Hosts in a Workload Domain with vSphere Supervisor"; "Shut Down vSAN and the ESX Hosts in a Workload Domain" | The wizard is called through its API (`VsanClusterPowerSystem.PerformClusterPowerAction`). The cache-destage wait is the tool's own (see lessons learned). |
| 10 | Workload domain: its vCenter (runs in the management domain) | VCF 9.1 "Shut Down a Workload Domain" | |
| 11 | Management domain: VCF Automation powered off in VCF Operations (Build > Lifecycle > VCF Management Components > Components > Actions > State management) | VCF 9.1 "Shut Down VCF Automation"; KB 444635 | No API is documented: at a terminal the tool asks you to do it and checks the VMs are off. Without a terminal (web page) or if you type `tool`: the runtime API (KB 440874), then the nodes. |
| 12 | VCF Operations for networks (VCF Operations UI, as above), cloud proxy / collector, Operations for logs, license server | VCF 9.1 "Shut Down the Management Domain" | Only those present. Cloud proxy and license server: guest shutdown. |
| 13 | VCF services runtime through its API, then its nodes; stop nodes that come back | KB 440874 | The runtime's Cluster API controller can power nodes back on. |
| 14 | VCF Operations: cluster taken OFFLINE, then the node | VCF Operations admin documentation | Brought back ONLINE at start. |
| 15 | Management NSX Edges / VNAs (guest shutdown), NSX Manager, SDDC Manager | VCF 9.1 "Shut Down the Management Domain", "Shut Down the NSX Edge Nodes" | NSX without VMware Tools: NSX API shutdown. |
| 16 | Management domain: resync 0, then vSAN Shutdown Cluster with the management vCenter as infrastructure VM: the wizard shuts down the vCenter and the hosts | VCF 9.1 "Shut Down vSAN and the ESX Hosts in a Management Domain" | Through the API the wizard uses. `behaviour.vsan_method = "manual"` uses `reboot_helper.py` instead (vCenter shut down first). |
| 17 | Other Holodeck VMs (installer), then the holorouter | Tool | |
| 18 | Check every nested host and Holodeck VM is off | Tool | |

## Start

| # | Step | Source | Notes |
|---|---|---|---|
| 1 | Holorouter, wait for its DNS | Tool | |
| 2 | Management hosts on; on a vCenter outer target, moved back to their previous physical host | Tool | `vm.migrate -pool` keeps the vApp. |
| 3 | Management vSAN: the management vCenter starts on its own on its host; then vSAN Restart Cluster; hosts out of maintenance mode if any are left in it. (`reboot_helper.py` path: maintenance mode off, `recover`, member updates back on.) | VCF 9.1 "Start vSAN and the ESX Hosts in the Management Domain" | The vCenter is powered on by the tool if it has not started after 20 min. A failed Restart Cluster is retried once after an HA check. |
| 4 | Wait for vSAN congestion to clear | Tool | |
| 5 | wcp held until NSX and edges are up | Tool | See "NSX ports" in lessons learned. |
| 6 | License server before HA | Tool | vCenter needs it for the HA change. |
| 7 | Hanging maintenance-mode tasks cleared, HA on, HA agents checked | VCF 9.1 startup pages | vpxd restart only with `--allow-repairs`. |
| 8 | SDDC Manager, NSX Manager (wait for cluster STABLE), edges, VCF Operations (ONLINE), runtime | VCF 9.1 "Start the Management Domain" | Each tier waits for VMware Tools; NSX waits for STABLE. |
| 9 | VCF services runtime: control plane nodes, up to 5 min, then workers | KB 440862; VCF 9.1 "Start VCF Management Services" | Control plane = the nodes with the least CPU and memory. |
| 10 | VCF Operations for networks and VCF Automation (only with `--with-automation`) powered on in the VCF Operations UI | VCF 9.1 "Start the Management Domain"; KB 444635 | At a terminal the tool asks you and checks; otherwise it powers the nodes on. |
| 11 | NSX ports for powered-off VMs on NSX segments (`vim-cmd vmsvc/reload`), then wcp | Tool | |
| 12 | Supervisor control plane VMs powered on from their ESX host, RUNNING / READY | VCF 9.1 "Start the Supervisor Control Plane Nodes" | wcp is started first; EAM would also power them on. |
| 13 | Each workload domain: its vCenter, hosts, vSAN (with vSphere Supervisor: maintenance mode off, `reboot_helper.py recover`, HA on, member updates on; without: Restart Cluster), its NSX Manager, edges, Supervisor | VCF 9.1 "Start a Workload Domain", "Start vSAN and the ESX Hosts in a Workload Domain with vSphere Supervisor", "Restart the vSAN Clusters in a Virtual Infrastructure Workload Domain" | |
| 14 | VKS clusters unpaused, nodes uncordoned | VCF 9.1 "Reactivate the VKS clusters" | |
| 15 | Clocks, vSAN after start, repair timer restored, appliance check, runtime recovery check | KB 440862 / KB 454795 (runtime), KB 327031 | The runtime repair (`cluster-manual-recovery.sh`) is reported, never run. |
