"""FastAPI application for approving leased-line (专线) protection plans."""

from __future__ import annotations

import os
from pathlib import Path
from typing import List, Optional

from fastapi import Body, FastAPI, HTTPException, Response, status
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from . import __version__
from .engine import CircuitPlan, Evaluation, evaluate
from .shaping import (
    ReplayRejected,
    ShapingValidationError,
    UnknownLinkError,
    build_replay,
)
from .storage import CircuitRepository
from .topology import Topology, TopologyError, load_topology
from .util import display_number

DEFAULT_TOPOLOGY_PATH = Path(__file__).resolve().parent.parent / "topology.json"
DEFAULT_DATABASE_PATH = Path("data") / "circuits.sqlite3"


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    circuit_id: str = Field(
        validation_alias=AliasChoices(
            "circuit_id", "circuit_no", "circuitId", "id", "circuit"
        )
    )
    bandwidth: float = Field(
        gt=0,
        validation_alias=AliasChoices(
            "bandwidth", "bandwidth_mbps", "capacity", "bandwidthMbps"
        ),
    )
    primary_path: List[str] = Field(
        min_length=2,
        validation_alias=AliasChoices(
            "primary_path", "primary", "main_path", "primaryPath"
        ),
    )
    backup_path: List[str] = Field(
        min_length=2,
        validation_alias=AliasChoices(
            "backup_path", "backup", "protect_path", "backupPath"
        ),
    )

    @field_validator("circuit_id")
    @classmethod
    def _clean_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("circuit_id must not be blank")
        return cleaned

    @field_validator("primary_path", "backup_path")
    @classmethod
    def _clean_path(cls, value: List[str]) -> List[str]:
        cleaned = [node.strip() if isinstance(node, str) else node for node in value]
        for node in cleaned:
            if not isinstance(node, str) or not node:
                raise ValueError("path nodes must be non-empty strings")
        return cleaned

    def to_plan(self) -> CircuitPlan:
        return CircuitPlan(
            circuit_id=self.circuit_id,
            bandwidth=float(self.bandwidth),
            primary_path=tuple(self.primary_path),
            backup_path=tuple(self.backup_path),
        )


def create_app(
    topology: Optional[Topology] = None,
    database_path: Optional[str] = None,
) -> FastAPI:
    if topology is None:
        topology_path = os.environ.get("TOPOLOGY_FILE")
        path = Path(topology_path) if topology_path else DEFAULT_TOPOLOGY_PATH
        try:
            topology = load_topology(str(path))
        except TopologyError as exc:  # pragma: no cover - startup failure
            raise RuntimeError(f"failed to load topology: {exc}") from exc

    if database_path is None:
        database_path = os.environ.get("DATABASE_PATH", str(DEFAULT_DATABASE_PATH))
    repository = CircuitRepository(database_path)

    app = FastAPI(
        title="Leased Line Protection Approval API",
        description=(
            "Admission control for leased lines: every approval is checked "
            "against normal operation and every single-cable failure, with "
            "primary-to-backup rerouting and per-link capacity limits."
        ),
        version=__version__,
    )
    app.state.topology = topology
    app.state.repository = repository

    # ------------------------------------------------------------------ meta
    @app.get("/", tags=["meta"])
    def index() -> dict:
        return {
            "service": "leased-line-protection-approval",
            "version": __version__,
            "docs": "/docs",
            "endpoints": [
                "POST /circuits/approve",
                "POST /circuits/check",
                "POST /egress/replay",
                "GET /circuits",
                "GET /circuits/{circuit_id}",
                "DELETE /circuits/{circuit_id}",
                "GET /circuits/{circuit_id}/decisions",
                "GET /topology",
                "GET /scenarios",
                "GET /network/state",
                "GET /health",
            ],
        }

    @app.get("/health", tags=["meta"])
    def health() -> dict:
        return {
            "status": "ok",
            "topology": topology.name,
            "cables": len(topology.cables),
            "links": len(topology.links),
            "effective_circuits": len(repository.load_plans()),
        }

    @app.get("/topology", tags=["meta"])
    def get_topology() -> dict:
        return topology.to_dict()

    @app.get("/scenarios", tags=["meta"])
    def list_scenarios() -> dict:
        return {
            "scenarios": [
                {
                    "scenario": "normal",
                    "scenario_id": "normal",
                    "cable": None,
                    "failed_links": [],
                }
            ]
            + [
                {
                    "scenario": "cable_cut",
                    "scenario_id": f"cable_cut:{cable}",
                    "cable": cable,
                    "failed_links": [
                        {
                            "from": link.from_node,
                            "to": link.to_node,
                            "capacity": display_number(link.capacity),
                        }
                        for link in topology.links
                        if link.cable == cable
                    ],
                }
                for cable in topology.cables
            ]
        }

    # --------------------------------------------------------------- circuits
    @app.get("/circuits", tags=["circuits"])
    def list_circuits() -> dict:
        plans = repository.load_plans()
        return {
            "count": len(plans),
            "circuits": [plan.to_dict() for plan in plans],
        }

    @app.get("/circuits/{circuit_id:path}/decisions", tags=["circuits"])
    def circuit_decisions(circuit_id: str) -> dict:
        decisions = repository.list_decisions(circuit_id)
        return {
            "circuit_id": circuit_id,
            "count": len(decisions),
            "decisions": decisions,
        }

    @app.get("/circuits/{circuit_id:path}", tags=["circuits"])
    def get_circuit(circuit_id: str) -> dict:
        plan = repository.get(circuit_id)
        if plan is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"circuit {circuit_id!r} is not approved",
            )
        return plan.to_dict()

    @app.delete("/circuits/{circuit_id:path}", tags=["circuits"])
    def delete_circuit(circuit_id: str) -> dict:
        deleted = repository.delete(circuit_id)
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"circuit {circuit_id!r} is not approved",
            )
        return {"status": "deleted", "circuit_id": circuit_id}

    def _validate_pair(plan: CircuitPlan) -> None:
        if (
            plan.primary_path[0] != plan.backup_path[0]
            or plan.primary_path[-1] != plan.backup_path[-1]
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "primary_path and backup_path must start at the same node "
                    "and end at the same node"
                ),
            )

    def _decision_body(
        plan: CircuitPlan,
        evaluation: Evaluation,
        previous: Optional[CircuitPlan],
        committed: bool,
    ) -> dict:
        previous_dict = previous.to_dict() if previous else None
        if evaluation.approved:
            return {
                "status": "approved",
                "approved": True,
                "circuit_id": plan.circuit_id,
                "committed": committed,
                "replaced": previous is not None,
                "previous_plan": previous_dict,
                "plan": plan.to_dict(),
                "scenarios_checked": evaluation.scenarios_checked,
                "message": (
                    "feasible in normal operation and under every single-cable "
                    "failure"
                ),
            }

        scenario_labels = ", ".join(
            rejection.scenario_id for rejection in evaluation.rejections
        )
        return {
            "status": "rejected",
            "approved": False,
            "circuit_id": plan.circuit_id,
            "committed": False,
            "plan": plan.to_dict(),
            "previous_plan": previous_dict,
            "previous_plan_retained": previous is not None,
            "scenarios_checked": evaluation.scenarios_checked,
            "rejections": [
                rejection.to_dict() for rejection in evaluation.rejections
            ],
            "message": (
                "plan rejected; no change was made and the previously approved "
                "plan (if any) remains effective. Failed scenarios: "
                f"{scenario_labels}"
            ),
        }

    def _approve(payload: ApprovalRequest, response: Response) -> dict:
        plan = payload.to_plan()
        _validate_pair(plan)

        evaluation, previous = repository.decide_and_store(
            plan, lambda effective: evaluate(topology, effective)
        )
        if not evaluation.approved:
            response.status_code = status.HTTP_409_CONFLICT

        body = _decision_body(plan, evaluation, previous, committed=evaluation.approved)
        if evaluation.approved:
            body["effective_circuits"] = len(repository.load_plans())
        return body

    @app.post("/circuits/approve", tags=["circuits"])
    def approve_circuit(payload: ApprovalRequest, response: Response) -> dict:
        return _approve(payload, response)

    @app.post("/circuits/check", tags=["circuits"])
    def check_circuit(payload: ApprovalRequest, response: Response) -> dict:
        """Dry-run: evaluate against current plans without writing anything."""

        plan = payload.to_plan()
        _validate_pair(plan)
        evaluation, previous = repository.preview(
            plan, lambda effective: evaluate(topology, effective)
        )
        if not evaluation.approved:
            response.status_code = status.HTTP_409_CONFLICT
        return _decision_body(plan, evaluation, previous, committed=False)

    @app.post("/circuits", tags=["circuits"])
    def submit_circuit(payload: ApprovalRequest, response: Response) -> dict:
        return _approve(payload, response)

    # --------------------------------------------------------- egress replay
    def _replay(payload: dict) -> Response:
        # Snapshot the effective plans exactly once, at the moment the replay
        # is initiated.  The simulation itself is pure and does not hold any
        # lock, so circuits may still be reconfigured or withdrawn while it
        # runs; those changes do not affect this replay.
        plans = repository.load_plans()
        try:
            result = build_replay(payload, topology, plans)
        except ReplayRejected as exc:
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT, content=exc.to_dict()
            )
        except UnknownLinkError as exc:
            return JSONResponse(
                status_code=status.HTTP_404_NOT_FOUND, content=exc.to_dict()
            )
        except ShapingValidationError as exc:
            return JSONResponse(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                content=exc.to_dict(),
            )
        return JSONResponse(status_code=status.HTTP_200_OK, content=result.to_dict())

    # The canonical route is /egress/replay.  The aliases make the API easier
    # to discover and keep older clients working.
    replay_paths = (
        "/egress/replay",
        "/egress/shaping/replay",
        "/egress/queue-replay",
        "/egress/queue/replay",
        "/replay/egress",
        "/egress-shaping/replay",
        "/egress-shaping-replay",
        "/shaping/replay",
        "/shaper/replay",
        "/egress-replay",
        "/queue/replay",
        "/links/replay",
        "/link/replay",
        "/traffic/replay",
        "/frames/replay",
        "/circuits/replay",
        "/replay",
    )

    def egress_replay(payload: dict = Body(...)) -> Response:
        """Replay a frame arrival record through one link's egress shaper."""

        return _replay(payload)

    for index, replay_path in enumerate(replay_paths):
        operation_id = "replay_egress"
        if replay_path != "/egress/replay":
            operation_id = f"replay_egress_variant_{index}"
        app.add_api_route(
            replay_path,
            egress_replay,
            methods=["POST"],
            tags=["replay"],
            summary="Replay an egress shaping record on one directed link",
            operation_id=operation_id,
            status_code=status.HTTP_200_OK,
        )

    def replay_link(
        from_node: str, to_node: str, payload: dict = Body(...)
    ) -> Response:
        """Link-in-path variant: the path names the directed link."""

        body = dict(payload) if isinstance(payload, dict) else {}
        body["link"] = {"from": from_node, "to": to_node}
        return _replay(body)

    for index, replay_path in enumerate(
        (
            "/links/{from_node}/{to_node}/replay",
            "/egress/{from_node}/{to_node}/replay",
        )
    ):
        app.add_api_route(
            replay_path,
            replay_link,
            methods=["POST"],
            tags=["replay"],
            summary="Replay an egress shaping record on one directed link",
            operation_id=f"replay_egress_link_{index}",
            status_code=status.HTTP_200_OK,
        )

    # ------------------------------------------------------------ network view
    @app.get("/network/state", tags=["meta"])
    def network_state() -> dict:
        """Effective plans evaluated under every scenario, with link loads."""

        plans = repository.load_plans()
        scenarios = [_simulate(topology, plans, cable) for cable in topology.cables]
        normal = _simulate(topology, plans, None)
        evaluation = evaluate(topology, plans)
        return {
            "topology": topology.name,
            "effective_circuits": len(plans),
            "feasible": evaluation.approved,
            "scenarios": [normal] + scenarios,
            "violations": [item.to_dict() for item in evaluation.rejections],
        }

    return app


def _simulate(
    topology: Topology, plans: List[CircuitPlan], cable: Optional[str]
) -> dict:
    """Report which route each circuit uses and the resulting link loads."""

    links = topology.link_by_edge()
    loads: dict = {}
    users: dict = {}
    routed = []
    blocked = []
    for plan in plans:
        primary_cables = set(topology.cables_for_path(plan.primary_path))
        uses_primary = cable is None or cable not in primary_cables
        route = "primary" if uses_primary else "backup"
        path = plan.primary_path if uses_primary else plan.backup_path
        blocked_links = []
        usable_edges = []
        for edge in topology.path_edges(path):
            link = links.get(edge)
            if link is None:
                blocked_links.append(
                    {"from": edge[0], "to": edge[1], "reason": "link_missing"}
                )
                continue
            if cable is not None and link.cable == cable:
                blocked_links.append(
                    {
                        "from": edge[0],
                        "to": edge[1],
                        "reason": "cable_down",
                        "cable": link.cable,
                    }
                )
                continue
            usable_edges.append(edge)
        if blocked_links:
            blocked.append(
                {
                    "circuit_id": plan.circuit_id,
                    "route": route,
                    "path": list(path),
                    "blocked_links": blocked_links,
                }
            )
            continue
        for edge in usable_edges:
            loads[edge] = loads.get(edge, 0.0) + plan.bandwidth
            users.setdefault(edge, []).append(plan.circuit_id)
        routed.append(
            {
                "circuit_id": plan.circuit_id,
                "route": route,
                "path": list(path),
            }
        )

    link_loads = []
    for edge in sorted(loads):
        link = links[edge]
        load = loads[edge]
        link_loads.append(
            {
                "from": edge[0],
                "to": edge[1],
                "cable": link.cable,
                "capacity": display_number(link.capacity),
                "load": display_number(load),
                "utilization": round(load / link.capacity, 6),
                "overloaded": load - link.capacity > 1e-9,
                "circuits": sorted(users[edge]),
            }
        )
    return {
        "scenario": "normal" if cable is None else "cable_cut",
        "scenario_id": "normal" if cable is None else f"cable_cut:{cable}",
        "cable": cable,
        "routes": routed,
        "link_loads": link_loads,
        "blocked": blocked,
        "feasible": not blocked
        and not any(link["overloaded"] for link in link_loads),
    }


app = create_app()
