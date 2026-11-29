import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import create_app  # noqa: E402
from app.topology import load_topology  # noqa: E402

TOPOLOGY_PATH = Path(__file__).resolve().parent.parent / "topology.json"


@pytest.fixture()
def topology():
    return load_topology(str(TOPOLOGY_PATH))


@pytest.fixture()
def client(topology, tmp_path):
    app = create_app(topology=topology, database_path=str(tmp_path / "test.sqlite3"))
    with TestClient(app) as test_client:
        yield test_client


def post(client, circuit_id, bandwidth, primary, backup):
    return client.post(
        "/circuits/approve",
        json={
            "circuit_id": circuit_id,
            "bandwidth": bandwidth,
            "primary_path": primary,
            "backup_path": backup,
        },
    )


# --------------------------------------------------------------------------- #
# Basic approval
# --------------------------------------------------------------------------- #
def test_approve_happy_path(client):
    response = post(
        client,
        "C-100",
        40,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-1", "PE-5", "PE-4", "PE-3"],
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "approved"
    assert body["approved"] is True
    assert body["replaced"] is False
    assert body["previous_plan"] is None
    assert body["scenarios_checked"] == 7  # normal + 6 cables
    assert body["effective_circuits"] == 1

    listing = client.get("/circuits").json()
    assert listing["count"] == 1
    assert listing["circuits"][0]["circuit_id"] == "C-100"
    assert listing["circuits"][0]["source"] == "PE-1"
    assert listing["circuits"][0]["destination"] == "PE-3"


def test_health_and_topology_endpoints(client):
    health = client.get("/health").json()
    assert health["status"] == "ok"
    assert health["cables"] == 6

    topology = client.get("/topology").json()
    assert len(topology["links"]) == 12
    assert sorted(topology["cables"]) == ["C1", "C2", "C3", "C4", "C5", "C6"]

    scenarios = client.get("/scenarios").json()["scenarios"]
    assert scenarios[0]["scenario_id"] == "normal"
    assert [item["cable"] for item in scenarios[1:]] == sorted(topology["cables"])


# --------------------------------------------------------------------------- #
# Rejections: path availability
# --------------------------------------------------------------------------- #
def test_reject_backup_blocked_by_cut_cable(client):
    # Primary and backup both use cable C1 (PE-1 -> PE-2).
    response = post(
        client,
        "C-101",
        10,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-1", "PE-2", "PE-4", "PE-3"],
    )
    assert response.status_code == 409
    body = response.json()
    assert body["approved"] is False
    assert body["previous_plan_retained"] is False

    rejection = body["rejections"][0]
    assert rejection["scenario"] == "cable_cut"
    assert rejection["scenario_id"] == "cable_cut:C1"
    assert rejection["cable"] == "C1"
    blocked = {(link["from"], link["to"]) for link in rejection["blocked_links"]}
    assert ("PE-1", "PE-2") in blocked
    assert rejection["summary"]

    # Nothing stored.
    assert client.get("/circuits").json()["count"] == 0


def test_reject_unknown_link_in_primary(client):
    response = post(
        client,
        "C-102",
        10,
        ["PE-1", "PE-2", "PE-9"],
        ["PE-1", "PE-5", "PE-9"],
    )
    assert response.status_code == 409
    rejection = response.json()["rejections"][0]
    assert rejection["scenario_id"] == "normal"
    reasons = {link["reason"] for link in rejection["blocked_links"]}
    assert "link_missing" in reasons
    assert client.get("/circuits").json()["count"] == 0


def test_reject_backup_with_unknown_link(client):
    response = post(
        client,
        "C-103",
        10,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-1", "PE-5", "PE-9", "PE-3"],
    )
    assert response.status_code == 409
    labels = {item["scenario_id"] for item in response.json()["rejections"]}
    # The backup is only used for cuts that hit the primary; a missing link
    # makes every such scenario (including C1 and C2 cuts) fail.
    assert "cable_cut:C1" in labels


# --------------------------------------------------------------------------- #
# Rejections: capacity
# --------------------------------------------------------------------------- #
def test_reject_when_primary_corridor_overloaded(client):
    # PE-2 -> PE-4 has only 80 Mbps.  Two circuits routed over it in normal
    # operation (50 + 40 Mbps) exceed that.
    assert post(
        client,
        "C-300",
        50,
        ["PE-1", "PE-2", "PE-4"],
        ["PE-1", "PE-5", "PE-4"],
    ).status_code == 200

    response = post(
        client,
        "C-301",
        40,
        ["PE-2", "PE-4"],
        ["PE-2", "PE-3", "PE-4"],
    )
    assert response.status_code == 409
    body = response.json()
    labels = {item["scenario_id"] for item in body["rejections"]}
    assert "normal" in labels
    overloaded = [
        link for item in body["rejections"] for link in item["overloaded_links"]
    ]
    assert any(
        link["from"] == "PE-2"
        and link["to"] == "PE-4"
        and link["load"] == 90
        and link["capacity"] == 80
        for link in overloaded
    )
    assert client.get("/circuits").json()["count"] == 1


def test_reject_when_shared_backup_detour_overloaded(client):
    # A: primary PE-1->PE-5 (C5), backup PE-1->PE-2->PE-4->PE-5 (C1,C6,C4).
    # B: primary PE-1->PE-5->PE-4 (C5,C4), backup PE-1->PE-2->PE-4 (C1,C6).
    # Normal operation is fine, but cutting C5 sends both onto C6 with
    # 50 + 40 = 90 Mbps against an 80 Mbps link.
    assert post(
        client,
        "C-310",
        50,
        ["PE-1", "PE-5"],
        ["PE-1", "PE-2", "PE-4", "PE-5"],
    ).status_code == 200

    response = post(
        client,
        "C-311",
        40,
        ["PE-1", "PE-5", "PE-4"],
        ["PE-1", "PE-2", "PE-4"],
    )
    assert response.status_code == 409
    body = response.json()
    labels = {item["scenario_id"] for item in body["rejections"]}
    assert "cable_cut:C5" in labels
    overloaded = [
        link for item in body["rejections"] for link in item["overloaded_links"]
    ]
    assert any(
        link["from"] == "PE-2"
        and link["to"] == "PE-4"
        and link["load"] == 90
        and link["capacity"] == 80
        for link in overloaded
    )

    # The rejected circuit changed nothing.
    assert client.get("/circuits").json()["count"] == 1


# --------------------------------------------------------------------------- #
# Replacement semantics
# --------------------------------------------------------------------------- #
def test_replacement_swaps_plan_and_keeps_old_on_rejection(client):
    assert post(
        client,
        "C-400",
        10,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-1", "PE-5", "PE-4", "PE-3"],
    ).status_code == 200

    replaced = post(
        client,
        "C-400",
        20,
        ["PE-1", "PE-5", "PE-4", "PE-3"],
        ["PE-1", "PE-2", "PE-3"],
    )
    assert replaced.status_code == 200
    body = replaced.json()
    assert body["replaced"] is True
    assert body["previous_plan"]["bandwidth"] == 10
    current = client.get("/circuits/C-400").json()
    assert current["bandwidth"] == 20
    assert current["primary_path"] == ["PE-1", "PE-5", "PE-4", "PE-3"]
    assert client.get("/circuits").json()["count"] == 1

    rejected = post(
        client,
        "C-400",
        999,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-1", "PE-5", "PE-4", "PE-3"],
    )
    assert rejected.status_code == 409
    assert rejected.json()["previous_plan_retained"] is True
    current = client.get("/circuits/C-400").json()
    assert current["bandwidth"] == 20
    assert current["primary_path"] == ["PE-1", "PE-5", "PE-4", "PE-3"]

    decisions = client.get("/circuits/C-400/decisions").json()
    assert decisions["count"] == 3
    assert [item["approved"] for item in decisions["decisions"]] == [
        True,
        True,
        False,
    ]


def test_delete_circuit_frees_capacity(client):
    assert post(
        client,
        "C-410",
        60,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-1", "PE-5", "PE-4", "PE-3"],
    ).status_code == 200
    assert post(
        client,
        "C-411",
        60,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-1", "PE-5", "PE-4", "PE-3"],
    ).status_code == 409

    assert client.delete("/circuits/C-410").status_code == 200
    assert post(
        client,
        "C-411",
        60,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-1", "PE-5", "PE-4", "PE-3"],
    ).status_code == 200
    assert client.delete("/circuits/C-411").status_code == 200
    assert client.delete("/circuits/C-411").status_code == 404


# --------------------------------------------------------------------------- #
# Global invariants / network view / concurrency
# --------------------------------------------------------------------------- #
def test_approved_plans_remain_consistent_under_every_scenario(client):
    payloads = [
        ("A", 10, ["PE-1", "PE-2", "PE-3"], ["PE-1", "PE-5", "PE-4", "PE-3"]),
        ("B", 20, ["PE-1", "PE-2", "PE-4"], ["PE-1", "PE-5", "PE-4"]),
        ("C", 15, ["PE-2", "PE-3", "PE-4"], ["PE-2", "PE-1", "PE-5", "PE-4"]),
        ("D", 30, ["PE-3", "PE-4", "PE-5"], ["PE-3", "PE-2", "PE-1", "PE-5"]),
    ]
    for payload in payloads:
        assert post(client, *payload).status_code == 200

    state = client.get("/network/state").json()
    assert state["feasible"] is True
    assert state["violations"] == []
    assert len(state["scenarios"]) == 7
    for scenario in state["scenarios"]:
        assert scenario["feasible"], scenario
        assert scenario["blocked"] == []
        for link in scenario["link_loads"]:
            assert link["load"] <= link["capacity"] + 1e-9

    # Routes: normal uses primaries, a cut reroutes exactly the circuits
    # whose primary traverses the cut cable.
    normal = state["scenarios"][0]
    assert {route["circuit_id"]: route["route"] for route in normal["routes"]} == {
        "A": "primary",
        "B": "primary",
        "C": "primary",
        "D": "primary",
    }
    cut_c1 = next(
        item for item in state["scenarios"] if item["scenario_id"] == "cable_cut:C1"
    )
    routed = {route["circuit_id"]: route["route"] for route in cut_c1["routes"]}
    # A and B have PE-1 -> PE-2 (cable C1) on their primary path; C starts at
    # PE-2 and D never touches C1, so only A and B switch to backup.
    assert routed == {"A": "backup", "B": "backup", "C": "primary", "D": "primary"}
    cut_c5 = next(
        item for item in state["scenarios"] if item["scenario_id"] == "cable_cut:C5"
    )
    routed = {route["circuit_id"]: route["route"] for route in cut_c5["routes"]}
    # C5 only appears in backups here, so a C5 cut reroutes nobody.
    assert routed == {"A": "primary", "B": "primary", "C": "primary", "D": "primary"}


def test_concurrent_applications_keep_invariants(topology, tmp_path):
    app = create_app(topology=topology, database_path=str(tmp_path / "race.sqlite3"))
    with TestClient(app) as test_client:
        results = []
        barrier = threading.Barrier(8)

        def submit(index):
            barrier.wait()
            response = post(
                test_client,
                f"R-{index}",
                60,
                ["PE-1", "PE-2", "PE-4"],
                ["PE-1", "PE-5", "PE-4"],
            )
            results.append((index, response.status_code))

        threads = [threading.Thread(target=submit, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(results) == 8
        state = test_client.get("/network/state").json()
        assert state["feasible"] is True
        # 60 Mbps on PE-2->PE-4 (80 Mbps) and on both backup detour links
        # (100 Mbps each) means at most one such circuit can be effective.
        assert state["effective_circuits"] == 1
        assert [status for _, status in results].count(200) == 1
        assert [status for _, status in results].count(409) == 7

        approved = [i for i, status in results if status == 200][0]
        assert test_client.get("/circuits").json()["circuits"][0][
            "circuit_id"
        ] == f"R-{approved}"


def test_other_requests_still_approved_around_a_rejection(client):
    assert post(
        client,
        "C-600",
        10,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-1", "PE-5", "PE-4", "PE-3"],
    ).status_code == 200

    bad = post(
        client,
        "C-601",
        10,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-1", "PE-2", "PE-4", "PE-3"],  # backup rides the primary's cable
    )
    assert bad.status_code == 409

    assert post(
        client,
        "C-602",
        25,
        ["PE-2", "PE-3", "PE-4"],
        ["PE-2", "PE-1", "PE-5", "PE-4"],
    ).status_code == 200
    assert client.get("/circuits").json()["count"] == 2


# --------------------------------------------------------------------------- #
# Request validation
# --------------------------------------------------------------------------- #
def test_primary_backup_endpoints_must_match(client):
    response = post(
        client,
        "C-500",
        10,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-2", "PE-3", "PE-4"],
    )
    assert response.status_code == 422
    assert client.get("/circuits").json()["count"] == 0


def test_bandwidth_must_be_positive(client):
    response = post(
        client,
        "C-501",
        0,
        ["PE-1", "PE-2", "PE-3"],
        ["PE-1", "PE-5", "PE-4", "PE-3"],
    )
    assert response.status_code == 422


def test_single_node_paths_rejected(client):
    response = post(client, "C-502", 10, ["PE-1"], ["PE-1"])
    assert response.status_code == 422


def test_alternate_field_aliases_accepted(client):
    response = client.post(
        "/circuits",
        json={
            "circuit_no": "C-503",
            "bandwidth_mbps": 5,
            "primary": ["PE-1", "PE-2", "PE-3"],
            "backup": ["PE-1", "PE-5", "PE-4", "PE-3"],
        },
    )
    assert response.status_code == 200
    assert response.json()["circuit_id"] == "C-503"


def test_persistence_across_app_instances(topology, tmp_path):
    database = str(tmp_path / "persist.sqlite3")
    first = create_app(topology=topology, database_path=database)
    with TestClient(first) as test_client:
        assert post(
            test_client,
            "C-700",
            10,
            ["PE-1", "PE-2", "PE-3"],
            ["PE-1", "PE-5", "PE-4", "PE-3"],
        ).status_code == 200

    second = create_app(topology=topology, database_path=database)
    with TestClient(second) as test_client:
        listing = test_client.get("/circuits").json()
        assert listing["count"] == 1
        assert listing["circuits"][0]["circuit_id"] == "C-700"
