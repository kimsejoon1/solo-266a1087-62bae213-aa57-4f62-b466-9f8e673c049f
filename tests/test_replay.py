import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.main import create_app  # noqa: E402
from app.topology import parse_topology  # noqa: E402

# 800 Mbps = 100 bytes per microsecond, so a 100-byte frame takes exactly 1 us.
# An 8 Mbps circuit refills its token bucket at 1 byte per microsecond.
TOPOLOGY = {
    "name": "replay-test",
    "nodes": ["A", "B", "C", "D"],
    "links": [
        {"from": "A", "to": "B", "capacity": 800, "cable": "X"},
        {"from": "B", "to": "A", "capacity": 800, "cable": "X"},
        {"from": "B", "to": "C", "capacity": 800, "cable": "Y"},
        {"from": "C", "to": "B", "capacity": 800, "cable": "Y"},
        {"from": "A", "to": "D", "capacity": 800, "cable": "Z"},
        {"from": "D", "to": "A", "capacity": 800, "cable": "Z"},
        {"from": "D", "to": "C", "capacity": 800, "cable": "W"},
        {"from": "C", "to": "D", "capacity": 800, "cable": "W"},
    ],
}


@pytest.fixture()
def topology():
    return parse_topology(TOPOLOGY)


@pytest.fixture()
def client(topology, tmp_path):
    app = create_app(topology=topology, database_path=str(tmp_path / "replay.sqlite3"))
    with TestClient(app) as test_client:
        yield test_client


def approve(client, circuit_id, primary, backup, bandwidth=8):
    response = client.post(
        "/circuits/approve",
        json={
            "circuit_id": circuit_id,
            "bandwidth": bandwidth,
            "primary_path": primary,
            "backup_path": backup,
        },
    )
    assert response.status_code == 200, response.json()
    return response


@pytest.fixture()
def circuits(client):
    approve(client, "P", ["A", "B", "C"], ["A", "D", "C"])
    approve(client, "Q", ["A", "B"], ["A", "D", "C", "B"])
    approve(client, "R", ["A", "D", "C"], ["A", "B", "C"])
    return client


def replay(client, link, circuits, frames, path="/egress/replay"):
    return client.post(
        path,
        json={"link": link, "circuits": circuits, "frames": frames},
    )


def settings(**values):
    return {
        circuit_id: {"bucket_capacity": bucket, "queue_limit": queue}
        for circuit_id, (bucket, queue) in values.items()
    }


def frame(arrival, circuit_id, length):
    return {
        "arrival_time_us": arrival,
        "circuit_id": circuit_id,
        "frame_length": length,
    }


def by_index(body):
    return {item["index"]: item for item in body["frames"]}


# --------------------------------------------------------------------------- #
# Basic replay / token bucket
# --------------------------------------------------------------------------- #
def test_replay_returns_start_and_end_times(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000)),
        [frame(0, "P", 100), frame(10, "P", 100), frame(20, "P", 100)],
    )
    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["status"] == "completed"
    assert body["frame_count"] == 3
    assert body["sent"] == 3
    assert body["dropped"] == 0
    assert body["link"]["capacity_mbps"] == 800
    assert body["duration_us"] == 201

    results = by_index(body)
    assert (results[0]["start_us"], results[0]["end_us"]) == (0, 1)
    # Bucket is empty after the first frame; at 8 Mbps it refills 1 byte/us,
    # so the next 100-byte frame can only start at t=100.
    assert (results[1]["start_us"], results[1]["end_us"]) == (100, 101)
    assert (results[2]["start_us"], results[2]["end_us"]) == (200, 201)
    assert results[1]["status"] == "sent"
    assert results[1]["queue_delay_us"] == 90
    assert results[2]["queue_delay_us"] == 180

    circuit = body["circuits"][0]
    assert circuit["circuit_id"] == "P"
    assert circuit["bandwidth_mbps"] == 8
    assert circuit["frames_sent"] == 3
    assert circuit["frames_dropped"] == 0
    assert circuit["peak_queue_bytes"] == 200


def test_token_bucket_starts_full_and_is_capped(circuits):
    # First arrival is late, but the bucket is still full (not overfull), and
    # an idle bucket never grows past its capacity.
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000)),
        [frame(10_000, "P", 100)],
    )
    body = response.json()
    result = body["frames"][0]
    assert (result["start_us"], result["end_us"]) == (10_000, 10_001)
    assert body["circuits"][0]["peak_queue_bytes"] == 100


# --------------------------------------------------------------------------- #
# Queue admission
# --------------------------------------------------------------------------- #
def test_queue_full_drops_arriving_frame(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 150)),
        [frame(0, "P", 100), frame(0, "P", 100)],
    )
    assert response.status_code == 200
    body = response.json()
    results = by_index(body)
    assert results[0]["status"] == "sent"
    assert results[0]["send_start_us"] == 0
    assert results[1]["status"] == "dropped"
    assert results[1]["dropped"] is True
    assert results[1]["drop_reason"] == "queue_full"
    assert results[1]["send_start_us"] is None
    assert results[1]["send_end_us"] is None
    assert body["dropped"] == 1
    assert body["circuits"][0]["frames_dropped"] == 1
    assert body["circuits"][0]["bytes_dropped"] == 100


def test_queue_limit_is_per_circuit_and_excludes_frame_in_service(circuits):
    # P0 (200 bytes) is selected at t=0 and is no longer counted as "waiting
    # to send".  Three 100-byte arrivals at t=1 fill P's 200-byte queue with
    # the first two; the third is dropped.
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(200, 200)),
        [
            frame(0, "P", 200),
            frame(1, "P", 100),
            frame(1, "P", 100),
            frame(1, "P", 100),
        ],
    )
    assert response.status_code == 200
    body = response.json()
    results = by_index(body)
    assert results[0]["status"] == "sent"
    assert results[0]["send_end_us"] == 2
    assert results[1]["status"] == "sent"
    assert results[2]["status"] == "sent"
    assert results[3]["status"] == "dropped"
    assert body["circuits"][0]["final_queue_bytes"] == 0


def test_zero_queue_limit_drops_all_arrivals(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 0)),
        [frame(0, "P", 100)],
    )
    body = response.json()
    assert body["frames"][0]["status"] == "dropped"
    assert body["frames"][0]["drop_reason"] == "queue_full"


# --------------------------------------------------------------------------- #
# Scheduling and ordering
# --------------------------------------------------------------------------- #
def test_earliest_arrival_is_sent_first(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000), Q=(100, 1000)),
        [frame(0, "P", 100), frame(100, "Q", 100)],
    )
    body = response.json()
    results = by_index(body)
    assert results[0]["send_start_us"] == 0
    assert results[1]["send_start_us"] == 100


def test_same_time_frames_follow_input_order(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000), Q=(100, 1000)),
        [frame(0, "Q", 100), frame(0, "P", 100)],
    )
    body = response.json()
    results = by_index(body)
    assert results[0]["send_start_us"] == 0
    assert results[1]["send_start_us"] == 1


def test_head_of_line_token_wait_does_not_block_other_circuit(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000), Q=(100, 1000)),
        [
            frame(0, "P", 100),
            frame(0, "P", 100),
            frame(0, "Q", 100),
        ],
    )
    body = response.json()
    results = by_index(body)
    # P0 is sent at 0.  P1 must wait for tokens until 100 us, but Q is eligible
    # as soon as the port becomes idle at t=1, so it goes first.
    assert results[0]["send_start_us"] == 0
    assert results[2]["send_start_us"] == 1
    assert results[1]["send_start_us"] == 100


def test_idle_port_waits_for_token_refill_then_sends(circuits):
    # 100-byte bucket, 100-byte frame.  After the first transmission the
    # second frame arrives while tokens are still short; the port idles until
    # the bucket is full again.
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000)),
        [frame(0, "P", 100), frame(2, "P", 100)],
    )
    body = response.json()
    results = by_index(body)
    assert results[0]["send_start_us"] == 0
    assert results[1]["send_start_us"] == 100


# --------------------------------------------------------------------------- #
# Rejections
# --------------------------------------------------------------------------- #
def test_unapproved_circuit_rejects_whole_replay(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000)),
        [frame(0, "P", 100), frame(0, "NOPE", 100)],
    )
    assert response.status_code == 409
    body = response.json()
    assert body["status"] == "rejected"
    assert body["replayed"] is False
    assert body["invalid_circuits"] == ["NOPE"]
    assert body["rejections"][0]["reason"] == "circuit_not_approved"


def test_off_link_circuit_rejects_whole_replay(circuits):
    # P's primary path is A->B->C, so it does traverse A->B; Q's primary is
    # A->B too.  R's primary A->D->C does not traverse A->B.
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000), R=(100, 1000)),
        [frame(0, "P", 100), frame(0, "R", 100)],
    )
    assert response.status_code == 409
    body = response.json()
    assert body["invalid_circuits"] == ["R"]
    rejection = body["rejections"][0]
    assert rejection["reason"] == "link_not_on_primary_path"
    assert rejection["primary_path"] == ["A", "D", "C"]


def test_withdrawn_circuit_rejects_replay(circuits):
    assert replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000)),
        [frame(0, "P", 100)],
    ).status_code == 200

    assert circuits.delete("/circuits/P").status_code == 200
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000)),
        [frame(0, "P", 100)],
    )
    assert response.status_code == 409
    assert response.json()["rejections"][0]["reason"] == "circuit_not_approved"


def test_frame_longer_than_bucket_is_rejected(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(99, 1000)),
        [frame(0, "P", 100)],
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "frame_exceeds_bucket_capacity"
    assert body["detail"][0]["index"] == 0
    assert body["detail"][0]["frame_length"] == 100
    assert body["detail"][0]["bucket_capacity"] == 99


def test_unknown_link_is_rejected(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "NOPE"},
        settings(P=(100, 1000)),
        [frame(0, "P", 100)],
    )
    assert response.status_code == 404
    assert response.json()["error"] == "link_not_found"


def test_missing_settings_is_rejected(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        {},
        [frame(0, "P", 100)],
    )
    assert response.status_code == 422
    assert "missing bucket/queue settings" in response.json()["message"]


def test_no_frames_is_rejected(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000)),
        [],
    )
    assert response.status_code == 422


# --------------------------------------------------------------------------- #
# Snapshot semantics
# --------------------------------------------------------------------------- #
def test_replay_uses_approved_bandwidth_at_request_time(circuits):
    # With 8 Mbps, a 100-byte frame needs 100 us of refill.
    first = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000)),
        [frame(0, "P", 100), frame(1, "P", 100)],
    ).json()
    assert first["frames"][1]["send_start_us"] == 100

    # Reconfigure P to 4 Mbps; a new replay must use the new approved rate.
    approve(circuits, "P", ["A", "B", "C"], ["A", "D", "C"], bandwidth=4)
    second = replay(
        circuits,
        {"from": "A", "to": "B"},
        settings(P=(100, 1000)),
        [frame(0, "P", 100), frame(1, "P", 100)],
    ).json()
    assert second["circuits"][0]["bandwidth_mbps"] == 4
    assert second["frames"][1]["send_start_us"] == 200


# --------------------------------------------------------------------------- #
# Flexible request shapes / aliases
# --------------------------------------------------------------------------- #
def test_aliases_and_compact_frame_tuples(circuits):
    response = circuits.post(
        "/egress/replay",
        json={
            "link": "A->B",
            "lines": {"P": {"bucket": 100, "queue": 1000}},
            "frames": [[0, "P", 100], [1, "P", 100]],
        },
    )
    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["sent"] == 2


def test_grouped_frame_records(circuits):
    response = circuits.post(
        "/egress/replay",
        json={
            "link": {"from": "A", "to": "B"},
            "circuits": {
                "P": {"bucket_capacity": 100, "queue_limit": 1000},
                "Q": {"bucket_capacity": 100, "queue_limit": 1000},
            },
            "frames": {
                "P": [{"arrival_time_us": 0, "frame_length": 100}],
                "Q": [{"arrival_time_us": 0, "frame_length": 100}],
            },
        },
    )
    assert response.status_code == 200, response.json()
    body = response.json()
    assert [item["circuit_id"] for item in body["frames"]] == ["P", "Q"]
    assert body["frames"][0]["send_start_us"] == 0
    assert body["frames"][1]["send_start_us"] == 1


def test_settings_embedded_in_frames(circuits):
    response = circuits.post(
        "/egress/replay",
        json={
            "link": {"from": "A", "to": "B"},
            "frames": [
                {
                    "arrival_time_us": 0,
                    "circuit_id": "P",
                    "frame_length": 100,
                    "bucket_capacity": 100,
                    "queue_limit": 1000,
                }
            ],
        },
    )
    assert response.status_code == 200, response.json()
    assert response.json()["frames"][0]["status"] == "sent"


def test_link_in_path_route(circuits):
    response = circuits.post(
        "/links/A/B/replay",
        json={
            "circuits": settings(P=(100, 1000)),
            "frames": [frame(0, "P", 100)],
        },
    )
    assert response.status_code == 200, response.json()
    assert response.json()["frames"][0]["status"] == "sent"


def test_alternate_top_level_link_fields(circuits):
    response = circuits.post(
        "/replay",
        json={
            "from": "A",
            "to": "B",
            "circuit_configs": [
                {"circuit_no": "P", "bucket_capacity_bytes": 100, "queue_limit_bytes": 1000}
            ],
            "frames": [
                {"time_us": 0, "line": "P", "length_bytes": 100},
            ],
        },
    )
    assert response.status_code == 200, response.json()
    assert response.json()["frames"][0]["status"] == "sent"


def test_all_replay_route_aliases(circuits):
    body = {
        "link": {"from": "A", "to": "B"},
        "circuits": settings(P=(100, 1000)),
        "frames": [frame(0, "P", 100)],
    }
    for route in (
        "/egress/replay",
        "/egress/shaping/replay",
        "/replay/egress",
        "/egress-shaping/replay",
        "/shaping/replay",
        "/egress-replay",
        "/queue/replay",
        "/links/replay",
        "/replay",
    ):
        response = circuits.post(route, json=body)
        assert response.status_code == 200, (route, response.json())
        assert response.json()["replayed"] is True


def test_fractional_link_rate(circuits):
    # A 10 Mbps link carries 1.25 bytes/us, so 5 bytes take 4 us.
    topology = parse_topology(
        {
            "name": "fractional",
            "nodes": ["A", "B", "C"],
            "links": [
                {"from": "A", "to": "B", "capacity": 10, "cable": "X"},
                {"from": "B", "to": "C", "capacity": 10, "cable": "Y"},
                {"from": "A", "to": "C", "capacity": 10, "cable": "Z"},
            ],
        }
    )
    app = create_app(topology=topology, database_path=str(Path("/tmp") / "fractional.sqlite3"))
    with TestClient(app) as test_client:
        approve(test_client, "P", ["A", "B", "C"], ["A", "C"], bandwidth=8)
        response = replay(
            test_client,
            {"from": "A", "to": "B"},
            settings(P=(5, 10)),
            [frame(0, "P", 5)],
        )
        assert response.status_code == 200, response.json()
        body = response.json()
        assert body["frames"][0]["start_us"] == 0
        assert body["frames"][0]["end_us"] == 4


def test_request_may_override_link_capacity(circuits):
    response = replay(
        circuits,
        {"from": "A", "to": "B", "capacity": 80},
        settings(P=(100, 1000)),
        [frame(0, "P", 100)],
    )
    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["link_capacity_mbps"] == 80
    # 80 Mbps = 10 bytes/us, so 100 bytes take 10 us.
    assert (body["frames"][0]["start_us"], body["frames"][0]["end_us"]) == (0, 10)
