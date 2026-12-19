"""Reference network topology for the simulator, the feature pipeline and the agent.

A two-tier data centre fabric with an internet edge, the shape most regional operators and
enterprises run in a Singapore colocation site:

    isp-a       isp-b          (external eBGP peers, not managed)
      |           |
    edge1       edge2          internet edge routers
      |  \\     /  |
    core1 ---- core2           core routers (OSPF area 0, iBGP route reflectors)
     | \\ \\   / / |
    agg1 agg2 agg3 agg4        aggregation pairs A (agg1, agg2) and B (agg3, agg4)
     |    |    |    |
    leaf1..4   leaf5..8        each leaf dual-homed to its aggregation pair

Every internal link runs OSPF. The topology is deliberately small enough to read and large enough
that one fault raises alarms on several devices, which is the problem correlation has to solve.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property


@dataclass(frozen=True)
class Interface:
    device: str
    name: str
    peer_device: str
    peer_interface: str
    external: bool = False

    @property
    def key(self) -> str:
        return f"{self.device}:{self.name}"


@dataclass(frozen=True)
class Link:
    a: Interface
    b: Interface | None  # None for an external link whose far end we do not manage

    @property
    def link_id(self) -> str:
        if self.b is None:
            return f"{self.a.key}<->{self.a.peer_device}"
        ends = sorted([self.a.key, self.b.key])
        return f"{ends[0]}<->{ends[1]}"


DEVICE_ROLES: dict[str, str] = {
    "edge1": "edge",
    "edge2": "edge",
    "core1": "core",
    "core2": "core",
    "agg1": "aggregation",
    "agg2": "aggregation",
    "agg3": "aggregation",
    "agg4": "aggregation",
    **{f"leaf{i}": "leaf" for i in range(1, 9)},
}

ROLE_TIER = {"edge": 0, "core": 1, "aggregation": 2, "leaf": 3}


@dataclass
class Topology:
    devices: dict[str, str] = field(default_factory=dict)  # device -> role
    links: list[Link] = field(default_factory=list)

    @cached_property
    def interfaces(self) -> list[Interface]:
        out: list[Interface] = []
        for link in self.links:
            out.append(link.a)
            if link.b is not None:
                out.append(link.b)
        return out

    @cached_property
    def interface_index(self) -> dict[str, int]:
        return {intf.key: i for i, intf in enumerate(self.interfaces)}

    @cached_property
    def device_list(self) -> list[str]:
        return list(self.devices)

    @cached_property
    def device_index(self) -> dict[str, int]:
        return {d: i for i, d in enumerate(self.device_list)}

    def interface(self, key: str) -> Interface:
        return self.interfaces[self.interface_index[key]]

    def link_of(self, interface_key: str) -> Link:
        for link in self.links:
            if link.a.key == interface_key or (link.b is not None and link.b.key == interface_key):
                return link
        raise KeyError(interface_key)

    def peer_interface(self, interface_key: str) -> Interface | None:
        link = self.link_of(interface_key)
        if link.b is None:
            return None
        return link.b if link.a.key == interface_key else link.a

    def interfaces_of(self, device: str) -> list[Interface]:
        return [i for i in self.interfaces if i.device == device]

    def neighbors(self, device: str) -> set[str]:
        return {i.peer_device for i in self.interfaces_of(device) if not i.external}

    def siblings(self, device: str) -> set[str]:
        """Redundant peers: same role and the same neighbours (edge1/edge2, agg1/agg2, ...)."""
        mine = self.neighbors(device)
        return {
            d
            for d, role in self.devices.items()
            if d != device and role == self.devices[device] and self.neighbors(d) - {device} == mine - {d}
        }

    def related(self, a: str, b: str, max_hops: int = 1) -> bool:
        return b in self.siblings(a) or self.hops(a, b, max_hops) is not None

    def tier(self, device: str) -> int:
        return ROLE_TIER[self.devices[device]]

    def hops(self, src: str, dst: str, limit: int = 6) -> int | None:
        """Shortest hop count between two managed devices, or None if further than ``limit``."""
        if src == dst:
            return 0
        frontier, seen = {src}, {src}
        for depth in range(1, limit + 1):
            nxt: set[str] = set()
            for d in frontier:
                nxt |= self.neighbors(d)
            nxt -= seen
            if dst in nxt:
                return depth
            seen |= nxt
            frontier = nxt
        return None

    def parallel_links(self, interface_key: str) -> list[Link]:
        """Links that take over this link's traffic if it fails.

        The downstream end of the link (the lower tier, e.g. the leaf) keeps its other uplinks to
        the redundant peers of the upstream device: a leaf's second uplink, an aggregation
        switch's link to the other core, a core's link to the other edge.
        """
        intf = self.interface(interface_key)
        if intf.external:
            return []
        a, b = intf.device, intf.peer_device
        if self.tier(a) == self.tier(b):
            return []
        down, up = (a, b) if self.tier(a) > self.tier(b) else (b, a)
        own = self.link_of(interface_key).link_id
        out = []
        for link in self.links:
            if link.b is None or link.link_id == own:
                continue
            ends = {link.a.device, link.b.device}
            if down in ends and next(iter(ends - {down})) in self.siblings(up):
                out.append(link)
        return out


def _link(dev_a: str, if_a: str, dev_b: str, if_b: str) -> Link:
    return Link(
        a=Interface(dev_a, if_a, dev_b, if_b),
        b=Interface(dev_b, if_b, dev_a, if_a),
    )


def build_reference_topology() -> Topology:
    topo = Topology(devices=dict(DEVICE_ROLES))
    links: list[Link] = []
    # Internet edge: one external peer each, dual-homed into the core.
    links.append(Link(a=Interface("edge1", "Hu0/0/0/0", "isp-a", "peer", external=True), b=None))
    links.append(Link(a=Interface("edge2", "Hu0/0/0/0", "isp-b", "peer", external=True), b=None))
    for e in ("edge1", "edge2"):
        for c_idx, c in enumerate(("core1", "core2"), start=1):
            e_port = f"Hu0/0/0/{c_idx}"
            c_port = f"Hu0/0/1/{1 if e == 'edge1' else 2}"
            links.append(_link(e, e_port, c, c_port))
    links.append(_link("core1", "Hu0/0/0/0", "core2", "Hu0/0/0/0"))
    for a_idx in range(1, 5):
        agg = f"agg{a_idx}"
        for c_idx, c in enumerate(("core1", "core2"), start=1):
            links.append(_link(c, f"Hu0/0/2/{a_idx}", agg, f"Hu1/0/{c_idx}"))
    for leaf_idx in range(1, 9):
        leaf = f"leaf{leaf_idx}"
        pair = ("agg1", "agg2") if leaf_idx <= 4 else ("agg3", "agg4")
        for up_idx, agg in enumerate(pair, start=1):
            links.append(_link(agg, f"Eth1/{leaf_idx}", leaf, f"Eth1/{48 + up_idx}"))
    topo.links = links
    return topo
