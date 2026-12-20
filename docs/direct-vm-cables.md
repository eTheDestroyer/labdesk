# Direct cables between a host VM and a CML node (Juniper Lab: R5 <-> R6)

R6 (vJunos, host KVM) cannot be cabled to R5 (IOSv, CML) by CML itself: CML only links its own nodes. The wire
is R5 Gi0/3 -> CML link -> external connector `PE-R2-R6` (CML bridge `bridge3`) -> CML VM NIC `enp9s0`
-> host libvirt network `labdesk-pe-r2` (`virbr3`) -> R6 ge-0/0/0. Both bridges have exactly two ports, no IP,
no DHCP and no NAT: a private wire.

## What LabDesk draws (labdesk_app/passthrough.py)

When a host-VM link ends on an external connector that carries only that link and one CML link, on a private
libvirt network (not `default`, and no other running LabDesk VM on it), the canvas shows ONE solid cable
R6 ge-0/0/0 - R5 Gi0/3 and hides the connector. The cable's colour comes from both real ends (R6 over SSH, R5
over its console). While the lab runs and the CML half is stopped or the connector is down, the connector is
drawn again so the break shows where it is. Nothing is saved differently: state.json keeps the real links.

## LLDP over the wire (2026-12-20)

* R5: `lldp run`; `no lldp transmit` / `no lldp receive` on Gi0/0-0/2 (LLDP only towards R6). Saved.
* R6: `set protocols lldp interface ge-0/0/0`, `set protocols lldp port-id-subtype interface-name`. Committed.
* Host `virbr3`: `group_fwd_mask 0x4000` (LLDP only). Persistent through the marked `labdesk-lldp` block in
  `/etc/libvirt/hooks/network` (copy in `host/libvirt/labdesk-lldp.block`; backup of the old hook:
  `/etc/libvirt/hooks/network.pre-labdesk-lldp`).
* CML `bridge3`: `group_fwd_mask 0x4000` (sysfs now, NetworkManager profile `bridge.group-forward-mask 16384`
  for the next activation - do NOT `nmcli con up bridge3` while the lab runs, it cuts the link).
* CML's own filter `table bridge cml_protection` drops every non-IP frame on its external bridges. One
  exception, LLDP on `bridge3` only, tagged `labdesk-lldp-bridge3`: `tools/cml_lldp_allow.py --apply`.
  CML rebuilds the table when its services restart: run `--status`, and `--apply` again after a CML restart.

Undo: `tools/cml_lldp_allow.py --remove`; on CML `nmcli con modify bridge3 bridge.group-forward-mask 0` and
`echo 0 > /sys/class/net/bridge3/bridge/group_fwd_mask`; on the host restore
`/etc/libvirt/hooks/network.pre-labdesk-lldp` and `echo 0 > /sys/class/net/virbr3/bridge/group_fwd_mask`;
`no lldp run` on R5; `delete protocols lldp` on R6.

## VRRP between R5 and R6 (2026-12-20)

The /30 had no free address for a virtual gateway, so the link is now 10.0.56.0/29 (R5 .1, R6 .2 unchanged;
R5's static route to 6.6.6.6 via .2 unchanged). VRRP v2 group 56, virtual address 10.0.56.3:

* R5 Gi0/3: `vrrp 56 ip 10.0.56.3`, `vrrp 56 priority 110` (preempt is the IOS default) - Master.
* R6 ge-0/0/0.0: `address 10.0.56.2/29 vrrp-group 56 virtual-address 10.0.56.3 priority 100 accept-data` - Backup.

LabDesk shows both as FHRP (VRRP) badges (IOS `show vrrp brief`, Junos `show vrrp summary | display json`).
Junos' summary does not include the priority, so R6's badge has none.

Known, not changed: R5 has `neighbor 6.6.6.6 remote-as 65000` but R6 runs no BGP, so that session never comes up.
