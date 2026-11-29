"""Local network topologies used by the approval service.

A topology is a directed graph.  Every directed link (``from_node`` ->
``to_node``) is carried by exactly one cable.  A cable is a physical fibre
bundle: when it is cut, *all* directed links belonging to it fail at once.
Capacities are expressed in the same unit as circuit bandwidth (Mbps in the
bundled topologies).

The file format is a small JSON document::

    {
      "name": "sample",
      "nodes": ["A", "B"],
      "links": [
        {"from": "A", "to": "B", "capacity": 100, "cable": "cable-1"}
      ]
    }
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Tuple


class TopologyError(ValueError):
    """Raised when a topology document is malformed."""


@dataclass(frozen=True)
class Link:
    from_node: str
    to_node: str
    capacity: float
    cable: str

    @property
    def key(self) -> str:
        return f"{self.from_node}->{self.to_node}"

    @property
    def edge(self) -> Tuple[str, str]:
        return (self.from_node, self.to_node)


@dataclass(frozen=True)
class Topology:
    name: str
    nodes: Tuple[str, ...]
    links: Tuple[Link, ...]
    cables: Tuple[str, ...]

    def link_by_edge(self) -> Dict[Tuple[str, str], Link]:
        return {link.edge: link for link in self.links}

    def cables_for_path(self, path: Iterable[str]) -> List[str]:
        """Return the distinct cables traversed by ``path``."""

        edges = self.link_by_edge()
        seen: List[str] = []
        steps = list(path)
        for source, target in zip(steps, steps[1:]):
            link = edges.get((source, target))
            if link is None:
                continue
            if link.cable not in seen:
                seen.append(link.cable)
        return seen

    def path_edges(self, path: Iterable[str]) -> List[Tuple[str, str]]:
        steps = list(path)
        return list(zip(steps, steps[1:]))

    def describe_edges(self, edges: Iterable[Tuple[str, str]]) -> List[dict]:
        """Serialise edges, marking ones that do not exist in the topology."""

        links = self.link_by_edge()
        described = []
        for source, target in edges:
            link = links.get((source, target))
            if link is None:
                described.append(
                    {
                        "from": source,
                        "to": target,
                        "known": False,
                        "cable": None,
                        "capacity": None,
                    }
                )
            else:
                described.append(
                    {
                        "from": source,
                        "to": target,
                        "known": True,
                        "cable": link.cable,
                        "capacity": link.capacity,
                    }
                )
        return described

    def describe_cables(self, cables: Iterable[str]) -> List[dict]:
        """Serialise cables, including every directed link they carry."""

        wanted = set(cables)
        result = []
        for cable in self.cables:
            if cable not in wanted:
                continue
            members = [
                {
                    "from": link.from_node,
                    "to": link.to_node,
                    "capacity": link.capacity,
                }
                for link in self.links
                if link.cable == cable
            ]
            result.append({"cable": cable, "links": members})
        return result

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "nodes": list(self.nodes),
            "cables": list(self.cables),
            "links": [
                {
                    "from": link.from_node,
                    "to": link.to_node,
                    "capacity": link.capacity,
                    "cable": link.cable,
                }
                for link in self.links
            ],
        }


def _number(raw: object, what: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise TopologyError(f"{what} must be a number")
    value = float(raw)
    if value <= 0:
        raise TopologyError(f"{what} must be greater than zero")
    return value


def parse_topology(document: Mapping) -> Topology:
    if not isinstance(document, Mapping):
        raise TopologyError("topology must be a JSON object")

    name = document.get("name", "topology")
    if not isinstance(name, str) or not name:
        raise TopologyError("topology name must be a non-empty string")

    raw_nodes = document.get("nodes", [])
    if not isinstance(raw_nodes, list):
        raise TopologyError("nodes must be a list")
    nodes: List[str] = []
    for node in raw_nodes:
        if not isinstance(node, str) or not node:
            raise TopologyError("every node must be a non-empty string")
        if node in nodes:
            raise TopologyError(f"duplicate node {node!r}")
        nodes.append(node)

    raw_links = document.get("links", [])
    if not isinstance(raw_links, list) or not raw_links:
        raise TopologyError("links must be a non-empty list")

    links: List[Link] = []
    known_edges = set()
    cables: List[str] = []
    for index, raw in enumerate(raw_links):
        if not isinstance(raw, Mapping):
            raise TopologyError(f"link #{index} must be an object")
        source = raw.get("from")
        target = raw.get("to")
        cable = raw.get("cable")
        for value, label in ((source, "from"), (target, "to"), (cable, "cable")):
            if not isinstance(value, str) or not value:
                raise TopologyError(f"link #{index} {label} must be a non-empty string")
        if source == target:
            raise TopologyError(f"link #{index} is a self loop at {source!r}")
        for node in (source, target):
            if node not in nodes:
                nodes.append(node)
        if (source, target) in known_edges:
            raise TopologyError(f"duplicate directed link {source}->{target}")
        known_edges.add((source, target))
        capacity = _number(raw.get("capacity"), f"link #{index} capacity")
        links.append(Link(source, target, capacity, cable))
        if cable not in cables:
            cables.append(cable)

    return Topology(
        name=name,
        nodes=tuple(nodes),
        links=tuple(links),
        cables=tuple(cables),
    )


def load_topology(path: str) -> Topology:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            document = json.load(handle)
    except OSError as exc:
        raise TopologyError(f"cannot read topology {path!r}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise TopologyError(f"topology {path!r} is not valid JSON: {exc}") from exc
    return parse_topology(document)


def load_topology_from_env(default_path: Optional[str] = None) -> Topology:
    path = os.environ.get("TOPOLOGY_FILE") or default_path
    if not path:
        raise TopologyError(
            "no topology configured; set TOPOLOGY_FILE or pass a topology path"
        )
    return load_topology(path)
