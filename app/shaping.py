"""Egress shaping replay.

This module implements an offline, discrete-event simulation of one directed
link's egress port.  Given

* a directed link from the topology (its capacity is in Mbps),
* for every referenced leased line (circuit) a token-bucket capacity in bytes
  and a queue limit in bytes,
* and a frame arrival record (arrival time in microseconds, circuit id and
  frame length in bytes),

it replays the record on a virtual clock and reports, for every frame, either
the absolute transmission start/end times or the fact that it was dropped
because its circuit's queue was full.

Rules implemented
-----------------
* The replay uses the *snapshot* of effective plans taken when the request is
  handled (primary path + approved bandwidth).  Reconfiguring or withdrawing a
  circuit while the replay runs therefore cannot change the result.
* Every circuit appearing in the record must be approved at snapshot time and
  its primary path must traverse the replayed link, otherwise the whole replay
  is rejected.
* Every token bucket starts full.  Tokens are refilled at the approved
  bandwidth and are debited by the frame length only when a frame *starts*
  transmission.
* The egress port is serialised at the link capacity: one frame at a time.
* Whenever the port is idle, it immediately starts the earliest-arrived frame
  among the heads of the circuits whose token bucket currently has enough
  tokens.  Frames with the same arrival time are ordered by input position.
* A circuit's queue only counts the bytes of that circuit's frames waiting to
  be transmitted (the frame currently in service is not counted).  An arriving
  frame that does not fit is dropped.
* All arrivals at one timestamp are processed (in input order) before the next
  frame is selected.  After the last arrival the replay keeps draining the
  queues, so every frame eventually has a result.

The implementation uses :class:`fractions.Fraction` for all times and byte
counts, so no floating-point drift can change a scheduling decision.
"""

from __future__ import annotations

import math
import re
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .engine import CircuitPlan
from .topology import Link, Topology

_MISSING = object()


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class ShapingError(Exception):
    """Base class for replay failures."""


class ShapingValidationError(ShapingError):
    """The request itself is malformed or refers to something invalid."""

    def __init__(
        self,
        message: str,
        *,
        field: Optional[str] = None,
        details: Any = None,
        error: str = "invalid_request",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.details = details
        self.error = error

    def to_dict(self) -> dict:
        body = {
            "status": "error",
            "replayed": False,
            "error": self.error,
            "message": self.message,
            "detail": self.details if self.details is not None else self.message,
        }
        if self.field is not None:
            body["field"] = self.field
        return body


class UnknownLinkError(ShapingValidationError):
    def __init__(self, message: str, *, details: Any = None) -> None:
        super().__init__(message, field="link", details=details, error="link_not_found")


class ReplayRejected(ShapingError):
    """The record names circuits that cannot be served on the replayed link."""

    def __init__(self, rejections: List[dict], message: Optional[str] = None) -> None:
        self.rejections = rejections
        if message is None:
            names = ", ".join(item["circuit_id"] for item in rejections)
            message = (
                "replay rejected: the record references circuits that are not "
                "approved or whose effective primary path does not traverse the "
                f"replayed link ({names})"
            )
        self.message = message
        super().__init__(message)

    def to_dict(self) -> dict:
        return {
            "status": "rejected",
            "replayed": False,
            "rejected": True,
            "message": self.message,
            "rejections": self.rejections,
            "invalid_circuits": [item["circuit_id"] for item in self.rejections],
            "detail": self.rejections,
        }


# --------------------------------------------------------------------------- #
# Parsed request pieces
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class CircuitSetting:
    circuit_id: str
    bucket_capacity: Fraction
    queue_limit: Fraction


@dataclass(frozen=True)
class FrameSpec:
    index: int
    arrival_time: Fraction
    circuit_id: str
    length: Fraction


# --------------------------------------------------------------------------- #
# Small parsing helpers
# --------------------------------------------------------------------------- #
def _normalise_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _lookup(mapping: Mapping, names: Sequence[str]) -> Any:
    """Look a key up, accepting snake_case / camelCase / kebab-case variants."""

    for name in names:
        if name in mapping and mapping[name] is not None:
            return mapping[name]
    normalised = {
        _normalise_key(key): key
        for key in mapping
        if isinstance(key, str)
    }
    for name in names:
        key = normalised.get(_normalise_key(name))
        if key is not None and mapping.get(key) is not None:
            return mapping[key]
    return _MISSING


def _as_text(value: Any, label: str) -> str:
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    elif isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    raise ShapingValidationError(f"{label} must be a non-empty string", field=label)


def _as_fraction(value: Any, label: str) -> Fraction:
    if value is None or isinstance(value, bool):
        raise ShapingValidationError(f"{label} must be a number", field=label)
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ShapingValidationError(f"{label} must be finite", field=label)
        # str() gives the shortest decimal representation of the float, which
        # is what the operator wrote in JSON in virtually all cases.
        return Fraction(str(value))
    if isinstance(value, Decimal):
        return Fraction(value)
    if isinstance(value, str):
        try:
            return Fraction(value.strip())
        except (ValueError, ZeroDivisionError):
            raise ShapingValidationError(
                f"{label} must be a number", field=label
            ) from None
    raise ShapingValidationError(f"{label} must be a number", field=label)


def _as_positive(value: Any, label: str) -> Fraction:
    number = _as_fraction(value, label)
    if number <= 0:
        raise ShapingValidationError(f"{label} must be greater than zero", field=label)
    return number


def _as_non_negative(value: Any, label: str) -> Fraction:
    number = _as_fraction(value, label)
    if number < 0:
        raise ShapingValidationError(f"{label} must not be negative", field=label)
    return number


def _fraction(value: Any) -> Fraction:
    """Exact fraction for a value already validated as numeric."""

    if isinstance(value, float):
        return Fraction(str(value))
    if isinstance(value, Decimal):
        return Fraction(value)
    return Fraction(value)


def _json_number(value: Optional[Fraction]):
    """Serialise a Fraction as int when integral, otherwise as a float."""

    if value is None:
        return None
    if value.denominator == 1:
        return int(value)
    return float(value)


_ARROW = re.compile(r"^\s*(.+?)\s*(?:->|=>|→|⇒)\s*(.+?)\s*$")


def _parse_link(payload: Mapping, topology: Topology) -> Link:
    raw = _lookup(
        payload,
        (
            "link",
            "directed_link",
            "link_edge",
            "edge",
            "link_info",
            "target_link",
        ),
    )
    source: Any = _MISSING
    target: Any = _MISSING

    if raw is not _MISSING:
        if isinstance(raw, str):
            match = _ARROW.match(raw)
            if match is None:
                raise ShapingValidationError(
                    "link string must look like 'FROM->TO'", field="link"
                )
            source, target = match.group(1), match.group(2)
        elif isinstance(raw, Mapping):
            source = _lookup(
                raw,
                ("from", "from_node", "source", "src", "start", "tail", "link_from"),
            )
            target = _lookup(
                raw,
                (
                    "to",
                    "to_node",
                    "destination",
                    "dst",
                    "target",
                    "end",
                    "head",
                    "link_to",
                ),
            )
        elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            if len(raw) >= 2:
                source, target = raw[0], raw[1]

    if source is _MISSING:
        source = _lookup(
            payload,
            ("from", "from_node", "source", "src", "link_from", "tail"),
        )
    if target is _MISSING:
        target = _lookup(
            payload,
            ("to", "to_node", "destination", "dst", "link_to", "head"),
        )

    if source is _MISSING or target is _MISSING:
        raise ShapingValidationError(
            "request must identify one directed link with 'from' and 'to'",
            field="link",
        )

    from_node = _as_text(source, "link.from")
    to_node = _as_text(target, "link.to")
    known = topology.link_by_edge().get((from_node, to_node))
    if known is None:
        raise UnknownLinkError(
            f"directed link {from_node}->{to_node} does not exist in topology "
            f"{topology.name!r}",
            details={"from": from_node, "to": to_node},
        )

    # An explicit capacity in the request overrides the topology value.  This
    # is convenient for what-if studies ("what if this port ran at 40 Mbps?").
    capacity_raw = _MISSING
    if isinstance(raw, Mapping):
        capacity_raw = _lookup(
            raw,
            (
                "capacity",
                "capacity_mbps",
                "link_capacity",
                "link_capacity_mbps",
                "rate",
                "rate_mbps",
            ),
        )
        if isinstance(capacity_raw, Mapping):
            capacity_raw = _lookup(capacity_raw, ("mbps", "value", "capacity"))
    if capacity_raw is _MISSING:
        capacity_raw = _lookup(
            payload,
            ("link_capacity", "link_capacity_mbps", "capacity_mbps"),
        )

    if capacity_raw is not _MISSING:
        capacity = _as_positive(capacity_raw, "link.capacity_mbps")
        return Link(
            from_node=known.from_node,
            to_node=known.to_node,
            capacity=capacity,
            cable=known.cable,
        )
    return known


_FRAME_KEYS = (
    "frames",
    "records",
    "frame_records",
    "frame_record",
    "arrivals",
    "frame_arrivals",
    "frame_list",
    "frame_log",
    "traffic",
    "trace",
)
_ARRIVAL_KEYS = (
    "arrival_time_us",
    "arrival_us",
    "arrival_time",
    "arrival",
    "time_us",
    "timestamp_us",
    "timestamp",
    "time",
    "t",
    "at",
)
_CIRCUIT_KEYS = (
    "circuit_id",
    "circuit_no",
    "circuit_number",
    "circuit",
    "line_id",
    "line",
    "cid",
)
_LENGTH_KEYS = (
    "frame_length",
    "frame_length_bytes",
    "frame_bytes",
    "length_bytes",
    "length",
    "frame_size",
    "size",
    "bytes",
    "len",
)


def _looks_numeric(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float, Decimal)):
        return True
    if isinstance(value, str):
        try:
            Fraction(value.strip())
        except (ValueError, ZeroDivisionError):
            return False
        return True
    return False


def _is_frame_mapping(mapping: Mapping) -> bool:
    arrival = _lookup(mapping, _ARRIVAL_KEYS)
    length = _lookup(mapping, _LENGTH_KEYS)
    if arrival is _MISSING or length is _MISSING:
        return False
    # Grouped records keyed by circuit id hold lists/objects as values; a real
    # frame record holds scalar arrival/length values.
    for value in (arrival, length):
        if isinstance(value, Mapping) or (
            isinstance(value, Sequence) and not isinstance(value, (str, bytes))
        ):
            return False
    return True


def _frame_entries(raw: Any) -> List[Any]:
    """Expand grouped frame collections into a flat list of entries."""

    if isinstance(raw, Mapping):
        if _is_frame_mapping(raw):
            return [raw]
        entries: List[Any] = []
        for circuit_id, value in raw.items():
            if isinstance(value, Mapping):
                if _is_frame_mapping(value):
                    entries.append(value)
                else:
                    # Also accept a mapping of arrival -> length.
                    for arrival, length in value.items():
                        entries.append({"arrival": arrival, "length": length})
            elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                entries.extend(value)
            else:
                entries.append(value)
        return entries
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return list(raw)
    raise ShapingValidationError(
        "frames must be a list of frame records or a mapping keyed by circuit",
        field="frames",
    )


def _parse_frame_item(
    item: Any,
    default_circuit: Any,
    *,
    position: int,
) -> Tuple[Any, Any, Any]:
    """Return ``(circuit_id, arrival_raw, length_raw)`` for one entry."""

    if isinstance(item, Mapping):
        # Allow a nested {"frame": {...}} wrapper.
        nested = item.get("frame") if isinstance(item.get("frame"), Mapping) else None
        source = {**item, **nested} if nested is not None else item
        circuit = _lookup(source, _CIRCUIT_KEYS)
        if circuit is _MISSING:
            circuit = default_circuit
        arrival = _lookup(source, _ARRIVAL_KEYS)
        length = _lookup(source, _LENGTH_KEYS)
        if circuit is _MISSING:
            raise ShapingValidationError(
                f"frame #{position} has no circuit_id", field=f"frames[{position}]"
            )
        if arrival is _MISSING:
            raise ShapingValidationError(
                f"frame #{position} has no arrival time",
                field=f"frames[{position}]",
            )
        if length is _MISSING:
            raise ShapingValidationError(
                f"frame #{position} has no frame length",
                field=f"frames[{position}]",
            )
        return circuit, arrival, length

    if isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
        values = list(item)
        if len(values) >= 3:
            first, second, third = values[0], values[1], values[2]
            first_is_text = isinstance(first, str)
            second_is_text = isinstance(second, str)
            if first_is_text and not second_is_text:
                return first, second, third
            if second_is_text and not first_is_text:
                return second, first, third
            if first_is_text and second_is_text:
                first_numeric = _looks_numeric(first)
                second_numeric = _looks_numeric(second)
                if not first_numeric and second_numeric:
                    return first, second, third
                if first_numeric and not second_numeric:
                    return second, first, third
                if not first_numeric and not second_numeric:
                    return first, second, third
                # Both look numeric: treat the first as the arrival time.
                return second, first, third
            return default_circuit, first, third
        if len(values) == 2 and default_circuit is not _MISSING:
            return default_circuit, values[0], values[1]
        raise ShapingValidationError(
            f"frame #{position} must contain arrival time, circuit id and length",
            field=f"frames[{position}]",
        )

    raise ShapingValidationError(
        f"frame #{position} must be an object or a tuple",
        field=f"frames[{position}]",
    )


def _parse_frames(payload: Mapping) -> Tuple[List[FrameSpec], Dict[str, dict]]:
    raw = _lookup(payload, _FRAME_KEYS)
    if raw is _MISSING:
        raise ShapingValidationError(
            "request must contain a frame record under 'frames'", field="frames"
        )

    # Grouped collections need the key as the circuit id.  _frame_entries
    # flattens them, so remember the key by wrapping entries.
    grouped: List[Tuple[Any, Any]] = []
    if isinstance(raw, Mapping) and not _is_frame_mapping(raw):
        for circuit_id, value in raw.items():
            if isinstance(value, Mapping) and _is_frame_mapping(value):
                grouped.append((circuit_id, value))
            elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                grouped.extend((circuit_id, entry) for entry in value)
            elif isinstance(value, Mapping):
                for arrival, length in value.items():
                    grouped.append(
                        (circuit_id, {"arrival": arrival, "length": length})
                    )
            else:
                grouped.append((circuit_id, value))
    else:
        grouped.extend((_MISSING, entry) for entry in _frame_entries(raw))

    frames: List[FrameSpec] = []
    derived: Dict[str, dict] = {}
    for position, (default_circuit, item) in enumerate(grouped):
        circuit_raw, arrival_raw, length_raw = _parse_frame_item(
            item, default_circuit, position=position
        )
        circuit_id = _as_text(circuit_raw, f"frames[{position}].circuit_id")
        arrival = _as_non_negative(
            arrival_raw, f"frames[{position}].arrival_time_us"
        )
        length = _as_positive(length_raw, f"frames[{position}].frame_length")
        frames.append(
            FrameSpec(
                index=len(frames),
                arrival_time=arrival,
                circuit_id=circuit_id,
                length=length,
            )
        )
        if isinstance(item, Mapping):
            bucket_raw = _extract_bucket(item)
            queue_raw = _extract_queue(item)
            if bucket_raw is not _MISSING and queue_raw is not _MISSING:
                derived.setdefault(
                    circuit_id, {"bucket": bucket_raw, "queue": queue_raw}
                )

    return frames, derived


_CONFIG_KEYS = (
    "circuits",
    "lines",
    "circuit_configs",
    "line_configs",
    "configs",
    "settings",
    "shaping",
    "circuit_settings",
    "line_settings",
    "queue_configs",
    "bucket_configs",
    "traffic_profiles",
)
_BUCKET_KEYS = (
    "bucket_capacity",
    "bucket_capacity_bytes",
    "bucket_bytes",
    "bucket_size",
    "bucket_size_bytes",
    "bucket_limit",
    "token_bucket_capacity",
    "token_bucket_capacity_bytes",
    "token_bucket_size",
    "token_bucket_bytes",
    "token_bucket",
    "bucket",
    "tokens",
    "capacity_bytes",
    "capacity",
    "b",
)
_QUEUE_KEYS = (
    "queue_limit",
    "queue_limit_bytes",
    "queue_bytes",
    "queue_capacity",
    "queue_capacity_bytes",
    "queue_size",
    "queue_size_bytes",
    "max_queue",
    "max_queue_bytes",
    "queue",
    "limit",
    "q",
)


def _extract_bucket(item: Mapping) -> Any:
    raw = _lookup(item, _BUCKET_KEYS)
    if isinstance(raw, Mapping):
        return _lookup(raw, ("capacity", "size", "bytes", "tokens", "value", "limit"))
    return raw


def _extract_queue(item: Mapping) -> Any:
    raw = _lookup(item, _QUEUE_KEYS)
    if isinstance(raw, Mapping):
        return _lookup(raw, ("limit", "size", "bytes", "capacity", "value", "max"))
    return raw


def _setting_from_item(item: Any, fallback_id: Any) -> CircuitSetting:
    if isinstance(item, Mapping):
        circuit_raw = _lookup(item, _CIRCUIT_KEYS)
        if circuit_raw is _MISSING:
            circuit_raw = fallback_id
        bucket_raw = _extract_bucket(item)
        queue_raw = _extract_queue(item)
    elif isinstance(item, Sequence) and not isinstance(item, (str, bytes)):
        values = list(item)
        if len(values) < 3:
            raise ShapingValidationError(
                "a circuit setting tuple must be (circuit_id, bucket_capacity, "
                "queue_limit)"
            )
        circuit_raw, bucket_raw, queue_raw = values[0], values[1], values[2]
    else:
        raise ShapingValidationError("circuit settings must be objects")

    if circuit_raw is _MISSING:
        raise ShapingValidationError("circuit setting has no circuit_id")
    circuit_id = _as_text(circuit_raw, "circuits.circuit_id")
    if bucket_raw is _MISSING:
        raise ShapingValidationError(
            f"circuit {circuit_id!r} has no bucket capacity",
            field=f"circuits.{circuit_id}.bucket_capacity",
        )
    if queue_raw is _MISSING:
        raise ShapingValidationError(
            f"circuit {circuit_id!r} has no queue limit",
            field=f"circuits.{circuit_id}.queue_limit",
        )
    bucket = _as_positive(
        bucket_raw, f"circuits.{circuit_id}.bucket_capacity"
    )
    queue = _as_non_negative(queue_raw, f"circuits.{circuit_id}.queue_limit")
    return CircuitSetting(
        circuit_id=circuit_id, bucket_capacity=bucket, queue_limit=queue
    )


def _parse_settings(
    payload: Mapping, derived: Dict[str, dict]
) -> Dict[str, CircuitSetting]:
    raw = _lookup(payload, _CONFIG_KEYS)
    settings: Dict[str, CircuitSetting] = {}

    if raw is not _MISSING:
        if isinstance(raw, Mapping) and not (
            _extract_bucket(raw) is not _MISSING
            or _extract_queue(raw) is not _MISSING
        ):
            # Mapping keyed by circuit id.
            for circuit_id, value in raw.items():
                if isinstance(value, Mapping):
                    setting = _setting_from_item(value, circuit_id)
                elif isinstance(value, Sequence) and not isinstance(
                    value, (str, bytes)
                ):
                    setting = _setting_from_item(
                        [circuit_id, *list(value)], _MISSING
                    )
                else:
                    # (bucket, queue) values are ambiguous, reject clearly.
                    raise ShapingValidationError(
                        f"circuit {circuit_id!r} settings must be an object",
                        field=f"circuits.{circuit_id}",
                    )
                if setting.circuit_id in settings:
                    raise ShapingValidationError(
                        f"duplicate settings for circuit {setting.circuit_id!r}",
                        field="circuits",
                    )
                settings[setting.circuit_id] = setting
        elif isinstance(raw, Mapping):
            setting = _setting_from_item(raw, _MISSING)
            settings[setting.circuit_id] = setting
        elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            for item in raw:
                setting = _setting_from_item(item, _MISSING)
                if setting.circuit_id in settings:
                    raise ShapingValidationError(
                        f"duplicate settings for circuit {setting.circuit_id!r}",
                        field="circuits",
                    )
                settings[setting.circuit_id] = setting
        else:
            raise ShapingValidationError(
                "circuits must be a list or a mapping keyed by circuit id",
                field="circuits",
            )

    # Support parallel maps such as
    #   "bucket_capacities": {"C-1": 1000}, "queue_limits": {"C-1": 5000}
    if not settings:
        buckets = _lookup(
            payload,
            (
                "bucket_capacities",
                "bucket_capacity",
                "buckets",
                "token_buckets",
                "bucket_capacity_bytes",
            ),
        )
        queues = _lookup(
            payload,
            (
                "queue_limits",
                "queue_limit",
                "queue_capacities",
                "queues",
                "queue_sizes",
                "queue_limit_bytes",
            ),
        )
        if isinstance(buckets, Mapping) and isinstance(queues, Mapping):
            for circuit_id, bucket in buckets.items():
                queue = queues.get(circuit_id)
                settings[_as_text(circuit_id, "circuits")] = _setting_from_item(
                    {
                        "circuit_id": circuit_id,
                        "bucket_capacity": bucket,
                        "queue_limit": queue,
                    },
                    _MISSING,
                )

    # Fill in circuits whose settings were embedded in their frame records.
    for circuit_id, values in derived.items():
        if circuit_id in settings:
            continue
        settings[circuit_id] = _setting_from_item(
            {
                "circuit_id": circuit_id,
                "bucket_capacity": values["bucket"],
                "queue_limit": values["queue"],
            },
            _MISSING,
        )

    return settings


# --------------------------------------------------------------------------- #
# Validation against effective plans
# --------------------------------------------------------------------------- #
def _snapshot_plans(plans: Iterable[CircuitPlan]) -> Dict[str, CircuitPlan]:
    return {plan.circuit_id: plan for plan in plans}


def _check_circuits(
    link: Link,
    frames: Sequence[FrameSpec],
    plans: Mapping[str, CircuitPlan],
    topology: Topology,
) -> None:
    edge = (link.from_node, link.to_node)
    rejections: List[dict] = []
    seen = set()
    for frame in frames:
        circuit_id = frame.circuit_id
        if circuit_id in seen:
            continue
        seen.add(circuit_id)
        plan = plans.get(circuit_id)
        if plan is None:
            rejections.append(
                {
                    "circuit_id": circuit_id,
                    "reason": "circuit_not_approved",
                    "message": (
                        f"circuit {circuit_id!r} has no effective approved plan"
                    ),
                }
            )
            continue
        if edge not in topology.path_edges(plan.primary_path):
            rejections.append(
                {
                    "circuit_id": circuit_id,
                    "reason": "link_not_on_primary_path",
                    "message": (
                        f"circuit {circuit_id!r} primary path does not traverse "
                        f"{link.from_node}->{link.to_node}"
                    ),
                    "primary_path": list(plan.primary_path),
                    "link": {
                        "from": link.from_node,
                        "to": link.to_node,
                    },
                }
            )
    if rejections:
        raise ReplayRejected(rejections)


def _check_settings_and_frames(
    frames: Sequence[FrameSpec],
    settings: Mapping[str, CircuitSetting],
) -> None:
    missing: List[str] = []
    for frame in frames:
        if frame.circuit_id not in settings and frame.circuit_id not in missing:
            missing.append(frame.circuit_id)
    if missing:
        raise ShapingValidationError(
            "missing bucket/queue settings for circuit(s): " + ", ".join(missing),
            field="circuits",
            details=[
                {
                    "circuit_id": circuit_id,
                    "reason": "missing_settings",
                    "message": (
                        f"circuit {circuit_id!r} has no bucket capacity and "
                        "queue limit"
                    ),
                }
                for circuit_id in missing
            ],
        )

    too_large: List[dict] = []
    for frame in frames:
        setting = settings[frame.circuit_id]
        if frame.length > setting.bucket_capacity:
            too_large.append(
                {
                    "index": frame.index,
                    "frame_index": frame.index,
                    "circuit_id": frame.circuit_id,
                    "frame_length": _json_number(frame.length),
                    "bucket_capacity": _json_number(setting.bucket_capacity),
                    "reason": "frame_exceeds_bucket_capacity",
                    "message": (
                        f"frame #{frame.index} length "
                        f"{_json_number(frame.length)} exceeds circuit "
                        f"{frame.circuit_id!r} bucket capacity "
                        f"{_json_number(setting.bucket_capacity)} bytes"
                    ),
                }
            )
    if too_large:
        raise ShapingValidationError(
            "one or more frames are larger than their circuit's token bucket",
            field="frames",
            details=too_large,
            error="frame_exceeds_bucket_capacity",
        )


# --------------------------------------------------------------------------- #
# Simulation
# --------------------------------------------------------------------------- #
@dataclass
class _CircuitState:
    plan: CircuitPlan
    setting: CircuitSetting
    rate: Fraction  # bytes per microsecond
    tokens: Fraction
    last_refill: Fraction
    queue: deque = field(default_factory=deque)
    pending: Fraction = Fraction(0)
    peak_pending: Fraction = Fraction(0)
    frames_arrived: int = 0
    frames_sent: int = 0
    frames_dropped: int = 0
    bytes_arrived: Fraction = Fraction(0)
    bytes_sent: Fraction = Fraction(0)
    bytes_dropped: Fraction = Fraction(0)
    max_delay: Fraction = Fraction(0)
    queued_frames: int = 0


@dataclass
class ReplayResult:
    link: Link
    circuits: List[dict]
    frame_results: List[dict]
    transmissions: List[dict]
    end_time: Fraction
    last_send_end: Fraction
    last_arrival: Fraction
    frames_sent: int
    frames_dropped: int
    max_queue_bytes: Fraction
    max_queue_delay: Fraction

    def to_dict(self) -> dict:
        frames_payload = list(self.frame_results)
        return {
            "status": "completed",
            "completed": True,
            "ok": True,
            "replayed": True,
            "link": {
                "from": self.link.from_node,
                "to": self.link.to_node,
                "cable": self.link.cable,
                "capacity": _json_number(_fraction(self.link.capacity)),
                "capacity_mbps": _json_number(_fraction(self.link.capacity)),
            },
            "link_capacity": _json_number(_fraction(self.link.capacity)),
            "link_capacity_mbps": _json_number(_fraction(self.link.capacity)),
            "units": {
                "time": "microseconds",
                "frame_length": "bytes",
                "bucket_capacity": "bytes",
                "queue_limit": "bytes",
                "link_capacity": "Mbps",
                "bandwidth": "Mbps",
            },
            "frame_count": len(frames_payload),
            "frames_sent": self.frames_sent,
            "frames_dropped": self.frames_dropped,
            "sent": self.frames_sent,
            "dropped": self.frames_dropped,
            "max_queue_bytes": _json_number(self.max_queue_bytes),
            "max_queue_delay_us": _json_number(self.max_queue_delay),
            "duration_us": _json_number(self.end_time),
            "last_send_end_us": _json_number(self.last_send_end),
            "last_arrival_us": _json_number(self.last_arrival),
            "clock": {
                "unit": "us",
                "start_us": 0,
                "end_us": _json_number(self.end_time),
            },
            "circuits": self.circuits,
            "frames": frames_payload,
            "results": frames_payload,
            "transmissions": self.transmissions,
            "summary": {
                "frames": len(frames_payload),
                "sent": self.frames_sent,
                "dropped": self.frames_dropped,
                "max_queue_bytes": _json_number(self.max_queue_bytes),
                "max_queue_delay_us": _json_number(self.max_queue_delay),
                "duration_us": _json_number(self.end_time),
            },
        }


def _format_frame_result(
    frame: FrameSpec,
    queue_bytes_at_arrival: Fraction,
    *,
    start: Optional[Fraction] = None,
    end: Optional[Fraction] = None,
) -> dict:
    sent = start is not None
    delay = start - frame.arrival_time if start is not None else None
    result = {
        "index": frame.index,
        "frame_index": frame.index,
        "arrival_time_us": _json_number(frame.arrival_time),
        "arrival_us": _json_number(frame.arrival_time),
        "circuit_id": frame.circuit_id,
        "frame_length": _json_number(frame.length),
        "frame_length_bytes": _json_number(frame.length),
        "status": "sent" if sent else "dropped",
        "action": "sent" if sent else "dropped",
        "outcome": "sent" if sent else "dropped",
        "result": "sent" if sent else "dropped",
        "sent": sent,
        "dropped": not sent,
        "send_start_us": _json_number(start),
        "send_end_us": _json_number(end),
        "send_start_time_us": _json_number(start),
        "send_end_time_us": _json_number(end),
        "start": _json_number(start),
        "end": _json_number(end),
        "start_us": _json_number(start),
        "end_us": _json_number(end),
        "start_time_us": _json_number(start),
        "end_time_us": _json_number(end),
        "tx_start_us": _json_number(start),
        "tx_end_us": _json_number(end),
        "duration_us": _json_number(end - start) if sent else None,
        "queue_delay_us": _json_number(delay),
        "wait_us": _json_number(delay),
        "queue_bytes_at_arrival": _json_number(queue_bytes_at_arrival),
        "drop_reason": None if sent else "queue_full",
        "dropped_reason": None if sent else "queue_full",
        "reason": None if sent else "queue_full",
    }
    if not sent:
        result["dropped_at_us"] = _json_number(frame.arrival_time)
    return result


def simulate(
    link: Link,
    settings: Mapping[str, CircuitSetting],
    frames: Sequence[FrameSpec],
    plans: Mapping[str, CircuitPlan],
) -> ReplayResult:
    """Run the replay on a virtual clock (all values are Fractions)."""

    link_rate = _fraction(link.capacity) / 8  # bytes per microsecond
    if link_rate <= 0:  # pragma: no cover - topology validation prevents this
        raise ShapingValidationError("link capacity must be positive", field="link")

    states: Dict[str, _CircuitState] = {}
    for circuit_id, setting in settings.items():
        plan = plans.get(circuit_id)
        if plan is None:  # already rejected earlier
            continue
        states[circuit_id] = _CircuitState(
            plan=plan,
            setting=setting,
            rate=_fraction(plan.bandwidth) / 8,
            tokens=setting.bucket_capacity,
            last_refill=Fraction(0),
        )

    def refill(state: _CircuitState, now: Fraction) -> None:
        if now > state.last_refill:
            elapsed = now - state.last_refill
            state.tokens = min(
                state.setting.bucket_capacity, state.tokens + state.rate * elapsed
            )
            state.last_refill = now

    # Process arrivals in clock order; equal times keep input order.
    ordered = sorted(
        enumerate(frames), key=lambda item: (item[1].arrival_time, item[0])
    )
    arrival_pos = 0
    # Exact, internal outcome per input frame.  Serialisation happens at the
    # end so that no precision is lost while scheduling.
    frame_meta: Dict[int, dict] = {}

    def process_arrivals(upto: Fraction) -> None:
        nonlocal arrival_pos
        while (
            arrival_pos < len(ordered)
            and ordered[arrival_pos][1].arrival_time <= upto
        ):
            _, frame = ordered[arrival_pos]
            arrival_pos += 1
            state = states[frame.circuit_id]
            before = state.pending
            state.frames_arrived += 1
            state.bytes_arrived += frame.length
            if before + frame.length > state.setting.queue_limit:
                state.frames_dropped += 1
                state.bytes_dropped += frame.length
                frame_meta[frame.index] = {
                    "queue_bytes": before,
                    "start": None,
                    "end": None,
                }
            else:
                state.queue.append(frame)
                state.pending = before + frame.length
                if state.pending > state.peak_pending:
                    state.peak_pending = state.pending
                frame_meta[frame.index] = {
                    "queue_bytes": before,
                    "start": None,
                    "end": None,
                }

    now = Fraction(0)
    egress_free_at = Fraction(0)
    exact_transmissions: List[dict] = []
    sequence = 0
    max_queue_bytes = Fraction(0)
    max_queue_delay = Fraction(0)

    while arrival_pos < len(ordered) or any(state.queue for state in states.values()):
        process_arrivals(now)

        if egress_free_at > now:
            if arrival_pos < len(ordered):
                next_arrival = ordered[arrival_pos][1].arrival_time
                if next_arrival < egress_free_at:
                    now = next_arrival
                    continue
            now = egress_free_at
            continue

        # Egress is idle: refill and look for an eligible queue head.
        chosen: Optional[_CircuitState] = None
        chosen_key: Optional[Tuple[Fraction, int]] = None
        for state in states.values():
            if not state.queue:
                continue
            refill(state, now)
            head = state.queue[0]
            if state.tokens < head.length:
                continue
            key = (head.arrival_time, head.index)
            if chosen is None or key < chosen_key:  # type: ignore[operator]
                chosen = state
                chosen_key = key

        if chosen is not None:
            frame = chosen.queue.popleft()
            chosen.pending -= frame.length
            chosen.tokens -= frame.length
            start = now
            duration = frame.length / link_rate
            end = start + duration
            delay = start - frame.arrival_time
            chosen.frames_sent += 1
            chosen.bytes_sent += frame.length
            if delay > 0:
                chosen.queued_frames += 1
                if delay > chosen.max_delay:
                    chosen.max_delay = delay
            if delay > max_queue_delay:
                max_queue_delay = delay
            frame_meta[frame.index]["start"] = start
            frame_meta[frame.index]["end"] = end
            frame_meta[frame.index]["duration"] = duration
            exact_transmissions.append(
                {
                    "sequence": sequence,
                    "index": frame.index,
                    "frame_index": frame.index,
                    "arrival": frame.arrival_time,
                    "circuit_id": frame.circuit_id,
                    "length": frame.length,
                    "start": start,
                    "end": end,
                    "duration": duration,
                }
            )
            sequence += 1
            egress_free_at = end
            continue

        # Nothing can be sent now.  Advance to the next arrival or to the
        # earliest moment a queued head gets enough tokens.
        candidates: List[Fraction] = []
        if arrival_pos < len(ordered):
            candidates.append(ordered[arrival_pos][1].arrival_time)
        for state in states.values():
            if not state.queue:
                continue
            refill(state, now)
            head = state.queue[0]
            if state.tokens < head.length and state.rate > 0:
                candidates.append(
                    now + (head.length - state.tokens) / state.rate
                )
        if not candidates:  # pragma: no cover - defensive
            break
        next_time = min(candidates)
        if next_time < now:  # pragma: no cover - defensive
            next_time = now
        now = next_time
        process_arrivals(now)

    # Assemble circuit summaries in the order the circuits first appear in the
    # record; this mirrors the input record, not an alphabetical sort.
    order: List[str] = []
    for frame in frames:
        if frame.circuit_id not in order:
            order.append(frame.circuit_id)

    circuit_payload: List[dict] = []
    for circuit_id in order:
        state = states[circuit_id]
        if state.peak_pending > max_queue_bytes:
            max_queue_bytes = state.peak_pending
        circuit_payload.append(
            {
                "circuit_id": circuit_id,
                "bandwidth": _json_number(_fraction(state.plan.bandwidth)),
                "bandwidth_mbps": _json_number(_fraction(state.plan.bandwidth)),
                "primary_path": list(state.plan.primary_path),
                "bucket_capacity": _json_number(state.setting.bucket_capacity),
                "bucket_capacity_bytes": _json_number(
                    state.setting.bucket_capacity
                ),
                "queue_limit": _json_number(state.setting.queue_limit),
                "queue_limit_bytes": _json_number(state.setting.queue_limit),
                "frames": state.frames_arrived,
                "frames_arrived": state.frames_arrived,
                "frames_sent": state.frames_sent,
                "frames_dropped": state.frames_dropped,
                "sent": state.frames_sent,
                "dropped": state.frames_dropped,
                "bytes": _json_number(state.bytes_arrived),
                "bytes_arrived": _json_number(state.bytes_arrived),
                "bytes_sent": _json_number(state.bytes_sent),
                "bytes_dropped": _json_number(state.bytes_dropped),
                "queued_frames": state.queued_frames,
                "peak_queue_bytes": _json_number(state.peak_pending),
                "max_queue_bytes": _json_number(state.peak_pending),
                "max_queue_delay_us": _json_number(state.max_delay),
                "final_queue_bytes": 0,
            }
        )

    transmissions: List[dict] = [
        {
            "sequence": item["sequence"],
            "index": item["index"],
            "frame_index": item["frame_index"],
            "arrival_time_us": _json_number(item["arrival"]),
            "circuit_id": item["circuit_id"],
            "frame_length": _json_number(item["length"]),
            "start_us": _json_number(item["start"]),
            "end_us": _json_number(item["end"]),
            "send_start_us": _json_number(item["start"]),
            "send_end_us": _json_number(item["end"]),
            "duration_us": _json_number(item["duration"]),
        }
        for item in exact_transmissions
    ]

    last_send_end = (
        exact_transmissions[-1]["end"] if exact_transmissions else Fraction(0)
    )
    last_arrival = max((frame.arrival_time for frame in frames), default=Fraction(0))
    end_time = max(last_send_end, last_arrival)
    results = [
        _format_frame_result(
            frame,
            frame_meta[frame.index]["queue_bytes"],
            start=frame_meta[frame.index]["start"],
            end=frame_meta[frame.index]["end"],
        )
        for frame in frames
    ]
    return ReplayResult(
        link=link,
        circuits=circuit_payload,
        frame_results=results,
        transmissions=transmissions,
        end_time=end_time,
        last_send_end=last_send_end,
        last_arrival=last_arrival,
        frames_sent=sum(1 for item in results if item["status"] == "sent"),
        frames_dropped=sum(1 for item in results if item["status"] == "dropped"),
        max_queue_bytes=max_queue_bytes,
        max_queue_delay=max_queue_delay,
    )


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #
def build_replay(
    payload: Mapping,
    topology: Topology,
    plans: Iterable[CircuitPlan],
) -> ReplayResult:
    """Parse, validate and simulate one replay request.

    ``plans`` is the snapshot of effective plans taken by the caller at the
    moment the replay was initiated.
    """

    if not isinstance(payload, Mapping):
        raise ShapingValidationError("request body must be a JSON object")

    link = _parse_link(payload, topology)
    frames, derived = _parse_frames(payload)
    if not frames:
        raise ShapingValidationError(
            "frame record must contain at least one frame", field="frames"
        )
    settings = _parse_settings(payload, derived)
    plan_snapshot = _snapshot_plans(plans)

    # The record may only reference circuits that are effective and use the
    # replayed link on their primary path.  This check runs before per-frame
    # size checks so that an ineligible circuit always rejects the replay.
    _check_circuits(link, frames, plan_snapshot, topology)
    _check_settings_and_frames(frames, settings)

    return simulate(link, settings, frames, plan_snapshot)
