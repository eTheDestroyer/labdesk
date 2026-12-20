"""Draw a host-VM <-> CML cable as the one direct cable it is.

A host-KVM device (vJunos R6) reaches a CML node (R5) through a CML external connector bridged onto a private
libvirt network: R6 ge-0/0/0 -> libvirt network -> CML VM NIC -> connector -> CML link -> R5 Gi0/3.  When that
path is a private wire - the connector carries only this one VM link and one CML link, the network is not the
shared ``default`` (virbr0) and no other running LabDesk VM sits on it - the canvas shows one cable R6 - R5
(``find`` + ``apply``): the connector node and the CML half disappear, the host-VM link's far end becomes R5's
interface, so the link status, addressing and protocol facts are worked out from the two real ends.

The connector stays visible (no collapse) while the lab runs and the CML half is not started or the connector
is not up: then the break is shown where it is.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass

SHARED_NETS = frozenset({"default"})          # virbr0: every bridged device shares it - never a private wire
_RUNNING = ("STARTED", "BOOTED", "QUEUED")
_UP = ("BOOTED", "STARTED")


@dataclass(frozen=True)
class Passthrough:
    kvm_index: int          # index into the lab's kvm_links
    connector: str          # CML node id of the external connector
    cml_link: str           # CML link id connector <-> far node
    node: str               # CML node id of the far end (R5)
    iface: str              # its CML interface label (GigabitEthernet0/3)


def _connector_of(kl: dict) -> str | None:
    if kl.get("connector"):
        return kl["connector"]
    b = kl.get("b") or ""
    return b[4:] if b.startswith("cml:") else None


def find(nodes: list[dict], links: list[dict], interfaces: list[dict], kvm_links: list[dict],
         lab_state: str, shared_nets: set[str] | frozenset = frozenset()) -> list[Passthrough]:
    """The host-VM links that are private wires to one CML node.  ``shared_nets``: libvirt networks another
    running LabDesk VM also uses (worked out by the caller)."""
    by_id = {n.get("id"): n for n in nodes}
    if_by_id = {i.get("id"): i for i in interfaces}
    per_conn: dict[str, int] = {}
    for kl in kvm_links:
        c = _connector_of(kl)
        if c:
            per_conn[c] = per_conn.get(c, 0) + 1
    running = lab_state in _RUNNING
    out = []
    for i, kl in enumerate(kvm_links):
        conn = _connector_of(kl)
        net = kl.get("net") or "default"
        if not conn or not str(kl.get("a", "")).startswith("kvm:") or net in SHARED_NETS or net in shared_nets:
            continue
        cn = by_id.get(conn)
        if cn is None or cn.get("node_definition") != "external_connector" or per_conn.get(conn) != 1:
            continue
        cl = []
        for l in links:
            ia, ib = if_by_id.get(l.get("interface_a"), {}), if_by_id.get(l.get("interface_b"), {})
            na, nb = l.get("node_a") or ia.get("node"), l.get("node_b") or ib.get("node")
            if conn in (na, nb):
                cl.append((l, na, nb, ia, ib))
        if len(cl) != 1:
            continue
        l, na, nb, ia, ib = cl[0]
        far, fif = (nb, ib) if na == conn else (na, ia)
        if far == conn or far not in by_id or not fif.get("label"):
            continue
        if running and (l.get("state") != "STARTED" or cn.get("state") not in _UP):
            continue
        out.append(Passthrough(i, conn, l["id"], far, fif["label"]))
    return out


def apply(found: list[Passthrough], nodes: list[dict], links: list[dict], kvm_links: list[dict]
          ) -> tuple[list[dict], list[dict], list[dict]]:
    """(nodes, links, kvm_links) without the collapsed connectors and CML halves; the host-VM link of each
    passthrough ends on the far CML node's interface.  The inputs are not changed (kvm_links are copied)."""
    if not found:
        return nodes, links, kvm_links
    gone_nodes = {p.connector for p in found}
    gone_links = {p.cml_link for p in found}
    by_index = {p.kvm_index: p for p in found}
    kl_out = []
    for i, kl in enumerate(kvm_links):
        p = by_index.get(i)
        if p is None:
            kl_out.append(kl)
            continue
        k = copy.deepcopy(kl)
        k.update(b=f"cml:{p.node}", label_b=p.iface, mac_b="", passthrough=p.connector)
        kl_out.append(k)
    return ([n for n in nodes if n.get("id") not in gone_nodes],
            [l for l in links if l.get("id") not in gone_links], kl_out)
