from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

REASON_TYPHOON_BLOCKED = "TYPHOON_WINDOW_BLOCKED"
REASON_GATE_OVERHAUL_BLOCKED = "GATE_OVERHAUL_BLOCKED"
REASON_SHARED_GATE_BLOCKED = "SHARED_GATE_OVERHAUL_BLOCKED"
REASON_GATE_TOPOLOGY_UNKNOWN = "GATE_TOPOLOGY_UNKNOWN"


@dataclass(frozen=True)
class HalfOpenRepairWindow:
    """严格半开修期窗口 [start_ts, end_ts)。"""

    start_ts: int
    end_ts: int

    def __post_init__(self) -> None:
        if self.end_ts <= self.start_ts:
            raise ValueError(
                f"half-open window requires start_ts < end_ts, got [{self.start_ts}, {self.end_ts})"
            )

    def contains_ts(self, ts: int) -> bool:
        return self.start_ts <= ts < self.end_ts

    def overlaps(self, other: HalfOpenRepairWindow) -> bool:
        return max(self.start_ts, other.start_ts) < min(self.end_ts, other.end_ts)

    def duration_seconds(self) -> int:
        return self.end_ts - self.start_ts


@dataclass(frozen=True)
class GateTopology:
    """坞门拓扑节点：一座坞门服务的内坞/外坞泊位集合（共用一道门的多个 bay）。"""

    gate_id: str
    bay_ids: tuple[str, ...]
    gate_name: str = ""
    shared: bool = False

    def __post_init__(self) -> None:
        if not self.gate_id:
            raise ValueError("gate_id is required for GateTopology")
        norm_bays = tuple(sorted({str(b).strip().upper() for b in self.bay_ids if str(b).strip()}))
        if not norm_bays:
            raise ValueError(f"gate {self.gate_id!r} must serve at least one bay")
        object.__setattr__(self, "bay_ids", norm_bays)
        object.__setattr__(self, "shared", len(norm_bays) > 1)

    def serves(self, bay_id: str) -> bool:
        return bay_id.strip().upper() in self.bay_ids

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "gate_name": self.gate_name,
            "bay_ids": list(self.bay_ids),
            "shared": self.shared,
        }


@dataclass(frozen=True)
class GateConflictEvidence:
    """坞门检修冲突依据：描述某泊位因哪座门、哪张检修单、在哪个半开窗内被阻断。"""

    gate_id: str
    notice_id: str
    batch_id: str
    reason: str
    blocking_bay_id: str
    conflict_bay_id: str
    start_ts: int
    end_ts: int
    shared_gate: bool
    direct: bool

    def reason_code(self) -> str:
        return REASON_GATE_OVERHAUL_BLOCKED if self.direct else REASON_SHARED_GATE_BLOCKED

    def reason_token(self) -> str:
        kind = "GATE_DIRECT" if self.direct else "GATE_SHARED"
        return (
            f"{kind}:{self.notice_id}:{self.gate_id}:{self.reason}:"
            f"[{self.start_ts},{self.end_ts}):via_bay={self.blocking_bay_id}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "notice_id": self.notice_id,
            "batch_id": self.batch_id,
            "reason": self.reason,
            "reason_code": self.reason_code(),
            "blocking_bay_id": self.blocking_bay_id,
            "conflict_bay_id": self.conflict_bay_id,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "shared_gate": self.shared_gate,
            "direct": self.direct,
        }


@dataclass(frozen=True)
class RevocationTombstone:
    notice_id: str
    batch_id: str
    reason: str
    bay_id: str
    slot_id: str
    window: HalfOpenRepairWindow
    typhoon_name: str = ""
    severity: str = "AMBER"
    active: bool = True
    gate_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "notice_id": self.notice_id,
            "batch_id": self.batch_id,
            "reason": self.reason,
            "bay_id": self.bay_id,
            "slot_id": self.slot_id,
            "gate_id": self.gate_id,
            "start_ts": self.window.start_ts,
            "end_ts": self.window.end_ts,
            "typhoon_name": self.typhoon_name,
            "severity": self.severity,
            "active": self.active,
        }


@dataclass
class RevocationBatchResult:
    batch_id: str
    applied_tombstones: list[RevocationTombstone] = field(default_factory=list)
    rejected_notices: list[dict[str, str]] = field(default_factory=list)


@dataclass
class WindowFilterReport:
    passed_ids: list[str] = field(default_factory=list)
    blocked: dict[str, list[str]] = field(default_factory=dict)
    reason_code: str = ""
    gate_evidence: dict[str, list[GateConflictEvidence]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed_ids": list(self.passed_ids),
            "blocked": dict(self.blocked),
            "reason_code": self.reason_code if self.reason_code else "",
            "gate_evidence": {
                sid: [ev.to_dict() for ev in evs] for sid, evs in self.gate_evidence.items()
            },
        }
