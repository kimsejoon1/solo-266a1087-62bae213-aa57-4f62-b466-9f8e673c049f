"""Admission-control engine.

The engine is deliberately pure: given a topology and the full set of
circuits that would be effective after an application, it decides whether all
of them can be served.

Operating rules
---------------
* Normally every circuit uses its primary path.
* When a cable is cut, every directed link carried by that cable fails.
  Circuits whose primary path traverses the cut cable switch to their backup
  path; all other circuits keep using their primary path.
* For every scenario (normal operation and each single-cable cut) all chosen
  paths must exist in the topology, must not use a failed link, and the
  aggregate load of every directed link must not exceed its capacity.

A single violated scenario rejects the whole application: admission is
all-or-nothing so that the set of committed circuits always satisfies the
guarantees above.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .topology import Link, Topology
from .util import display_number

EPSILON = 1e-9


@dataclass(frozen=True)
class CircuitPlan:
    """A circuit that is (or would become) effective."""

    circuit_id: str
    bandwidth: float
    primary_path: Tuple[str, ...]
    backup_path: Tuple[str, ...]

    @property
    def source(self) -> str:
        return self.primary_path[0]

    @property
    def destination(self) -> str:
        return self.primary_path[-1]

    def to_dict(self) -> dict:
        return {
            "circuit_id": self.circuit_id,
            "bandwidth": display_number(self.bandwidth),
            "primary_path": list(self.primary_path),
            "backup_path": list(self.backup_path),
            "source": self.source,
            "destination": self.destination,
        }


@dataclass
class PathFailure:
    circuit_id: str
    route: str  # "primary" or "backup"
    path: Tuple[str, ...]
    blocked_links: List[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "circuit_id": self.circuit_id,
            "route": self.route,
            "path": list(self.path),
            "problem": "path_blocked",
            "blocked_links": self.blocked_links,
        }


@dataclass
class Overload:
    link: Link
    load: float
    circuits: List[str]

    def to_dict(self) -> dict:
        return {
            "from": self.link.from_node,
            "to": self.link.to_node,
            "cable": self.link.cable,
            "capacity": display_number(self.link.capacity),
            "load": display_number(self.load),
            "reason": "overloaded",
            "circuits": list(self.circuits),
        }


@dataclass
class ScenarioRejection:
    scenario: str
    scenario_id: str
    cable: Optional[str]
    failed_links: List[dict]
    path_failures: List[PathFailure] = field(default_factory=list)
    overloads: List[Overload] = field(default_factory=list)

    @property
    def blocked_links(self) -> List[dict]:
        seen = set()
        result: List[dict] = []
        for failure in self.path_failures:
            for link in failure.blocked_links:
                key = (link.get("from"), link.get("to"), link.get("reason"))
                if key not in seen:
                    seen.add(key)
                    result.append(link)
        for overload in self.overloads:
            item = overload.to_dict()
            key = (item["from"], item["to"], item["reason"])
            if key not in seen:
                seen.add(key)
                result.append(item)
        return result

    @property
    def summary(self) -> str:
        if self.scenario == "normal":
            parts: List[str] = []
            if self.path_failures:
                parts.append(
                    "primary path blocked for "
                    + ", ".join(f.circuit_id for f in self.path_failures)
                )
            if self.overloads:
                parts.append(
                    "overloaded links: "
                    + ", ".join(
                        f"{o.link.key} ({display_number(o.load)}/"
                        f"{display_number(o.link.capacity)})"
                        for o in self.overloads
                    )
                )
            return "normal operation: " + "; ".join(parts)

        parts = []
        for failure in self.path_failures:
            locations = "、".join(
                f"{link.get('from')}->{link.get('to')}"
                for link in failure.blocked_links
            )
            reason = (
                "uses the failed cable"
                if any(
                    link.get("reason") == "cable_down"
                    for link in failure.blocked_links
                )
                else "is disconnected"
            )
            parts.append(
                f"circuit {failure.circuit_id} {failure.route} path {reason}"
                + (f" at {locations}" if locations else "")
            )
        if self.overloads:
            parts.append(
                "overloaded links: "
                + ", ".join(
                    f"{o.link.key} ({display_number(o.load)}/"
                    f"{display_number(o.link.capacity)})"
                    for o in self.overloads
                )
            )
        return f"cable {self.cable} cut: " + "; ".join(parts)

    def to_dict(self) -> dict:
        return {
            "scenario": self.scenario,
            "scenario_id": self.scenario_id,
            "cable": self.cable,
            "failed_links": self.failed_links,
            "path_failures": [failure.to_dict() for failure in self.path_failures],
            "overloaded_links": [overload.to_dict() for overload in self.overloads],
            "blocked_links": self.blocked_links,
            "summary": self.summary,
        }


@dataclass
class Evaluation:
    approved: bool
    scenarios_checked: int
    rejections: List[ScenarioRejection] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "approved": self.approved,
            "status": "approved" if self.approved else "rejected",
            "scenarios_checked": self.scenarios_checked,
            "rejections": [rejection.to_dict() for rejection in self.rejections],
        }


def _validate_selected_path(
    circuit: CircuitPlan,
    topology: Topology,
    route: str,
    path: Sequence[str],
    failed_cable: Optional[str],
) -> Optional[PathFailure]:
    """Check that ``path`` is usable in the current scenario."""

    links = topology.link_by_edge()
    blocked: List[dict] = []
    for edge in topology.path_edges(path):
        source, target = edge
        link = links.get(edge)
        if link is not None and link.cable == failed_cable:
            blocked.append(
                {
                    "from": source,
                    "to": target,
                    "known": True,
                    "reason": "cable_down",
                    "cable": link.cable,
                    "capacity": display_number(link.capacity),
                }
            )
            continue
        if link is None:
            blocked.append(
                {
                    "from": source,
                    "to": target,
                    "known": False,
                    "reason": "link_missing",
                    "cable": None,
                    "capacity": None,
                }
            )
    if not blocked:
        return None
    return PathFailure(
        circuit_id=circuit.circuit_id,
        route=route,
        path=tuple(path),
        blocked_links=blocked,
    )


def evaluate(topology: Topology, circuits: Iterable[CircuitPlan]) -> Evaluation:
    """Evaluate the complete effective circuit set.

    ``circuits`` must already include the candidate circuit and exclude any
    plan that the candidate replaces.
    """

    plans = list(circuits)
    links = topology.link_by_edge()
    primary_cables: Dict[str, set] = {
        plan.circuit_id: set(topology.cables_for_path(plan.primary_path))
        for plan in plans
    }

    scenarios: List[Optional[str]] = [None] + list(topology.cables)
    rejections: List[ScenarioRejection] = []

    for cable in scenarios:
        failed_links: List[dict] = []
        if cable is not None:
            for link in topology.links:
                if link.cable == cable:
                    failed_links.append(
                        {
                            "from": link.from_node,
                            "to": link.to_node,
                            "capacity": display_number(link.capacity),
                        }
                    )

        loads: Dict[Tuple[str, str], float] = {}
        users: Dict[Tuple[str, str], List[str]] = {}
        path_failures: List[PathFailure] = []

        for plan in plans:
            uses_primary = cable is None or cable not in primary_cables[plan.circuit_id]
            if uses_primary:
                route = "primary"
                path = plan.primary_path
            else:
                route = "backup"
                path = plan.backup_path

            failure = _validate_selected_path(
                plan, topology, route, path, cable
            )
            if failure is not None:
                path_failures.append(failure)
                # An unusable route carries no traffic; do not account for it.
                continue

            for edge in topology.path_edges(path):
                loads[edge] = loads.get(edge, 0.0) + plan.bandwidth
                users.setdefault(edge, []).append(plan.circuit_id)

        overloads: List[Overload] = []
        for edge, load in loads.items():
            link = links[edge]
            if load - link.capacity > EPSILON:
                overloads.append(
                    Overload(link=link, load=load, circuits=sorted(users[edge]))
                )
        overloads.sort(key=lambda item: (item.link.from_node, item.link.to_node))

        if path_failures or overloads:
            scenario = "normal" if cable is None else "cable_cut"
            scenario_id = "normal" if cable is None else f"cable_cut:{cable}"
            rejections.append(
                ScenarioRejection(
                    scenario=scenario,
                    scenario_id=scenario_id,
                    cable=cable,
                    failed_links=failed_links,
                    path_failures=path_failures,
                    overloads=overloads,
                )
            )

    return Evaluation(
        approved=not rejections,
        scenarios_checked=len(scenarios),
        rejections=rejections,
    )
