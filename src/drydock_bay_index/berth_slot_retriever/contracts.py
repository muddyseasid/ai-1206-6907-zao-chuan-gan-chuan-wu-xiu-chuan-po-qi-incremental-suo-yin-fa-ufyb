from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class VesselQuerySpec:
    query_id: str
    vessel_length_m: float
    vessel_beam_m: float
    draft_m: float
    keel_load_tpm: float
    required_crane_t: float
    required_shore_kv: float
    coating_humidity_limit: float
    tugs_needed: int
    desired_start_ts: int
    desired_end_ts: int
    work_tags: tuple[str, ...] = ()
    top_k: int = 10


@dataclass(frozen=True)
class CapacityBasis:
    """泊位可排的物理/工况依据：逐项给出需求、能力与余量，便于调度核对。"""

    vessel_length_m: float
    bay_max_length_m: float
    length_margin_m: float
    vessel_beam_m: float
    bay_max_beam_m: float
    beam_margin_m: float
    vessel_draft_m: float
    bay_max_draft_m: float
    draft_margin_m: float
    vessel_keel_tpm: float
    bay_keel_capacity_tpm: float
    keel_margin_tpm: float
    required_crane_t: float
    bay_crane_tonnage: float
    crane_margin_t: float
    required_shore_kv: float
    bay_shore_power_kv: float
    shore_margin_kv: float
    tugs_needed: int
    bay_tug_slots: int
    tug_margin: int
    humidity_limit: float
    bay_humidity_max: float
    humidity_margin: float

    def all_satisfied(self) -> bool:
        return (
            self.length_margin_m >= 0.0
            and self.beam_margin_m >= 0.0
            and self.draft_margin_m >= 0.0
            and self.keel_margin_tpm >= 0.0
            and self.crane_margin_t >= 0.0
            and self.shore_margin_kv >= -1e-6
            and self.tug_margin >= 0
            and self.humidity_margin >= 0.0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "all_satisfied": self.all_satisfied(),
            "length_m": {"required": self.vessel_length_m, "capacity": self.bay_max_length_m, "margin": round(self.length_margin_m, 4)},
            "beam_m": {"required": self.vessel_beam_m, "capacity": self.bay_max_beam_m, "margin": round(self.beam_margin_m, 4)},
            "draft_m": {"required": self.vessel_draft_m, "capacity": self.bay_max_draft_m, "margin": round(self.draft_margin_m, 4)},
            "keel_tpm": {"required": self.vessel_keel_tpm, "capacity": self.bay_keel_capacity_tpm, "margin": round(self.keel_margin_tpm, 4)},
            "crane_t": {"required": self.required_crane_t, "capacity": self.bay_crane_tonnage, "margin": round(self.crane_margin_t, 4)},
            "shore_kv": {"required": self.required_shore_kv, "capacity": self.bay_shore_power_kv, "margin": round(self.shore_margin_kv, 4)},
            "tug_slots": {"required": self.tugs_needed, "capacity": self.bay_tug_slots, "margin": self.tug_margin},
            "humidity": {"required_limit": self.humidity_limit, "capacity_max": self.bay_humidity_max, "margin": round(self.humidity_margin, 4)},
        }


@dataclass(frozen=True)
class GateClearanceBasis:
    """出入坞放行依据：查询窗内服务该泊位的坞门没有任何检修/台风封门冲突。"""

    gate_id: str
    gate_name: str
    shared_gate: bool
    served_bay_ids: tuple[str, ...]
    query_start_ts: int
    query_end_ts: int
    clear: bool
    checked_notice_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "gate_name": self.gate_name,
            "shared_gate": self.shared_gate,
            "served_bay_ids": list(self.served_bay_ids),
            "query_window": [self.query_start_ts, self.query_end_ts],
            "clear": self.clear,
            "checked_notice_ids": list(self.checked_notice_ids),
        }


@dataclass(frozen=True)
class BerthRecallCandidate:
    slot_id: str
    bay_id: str
    canonical_vessel_id: str
    start_ts: int
    end_ts: int
    rule_raw_score: float
    condition_raw_score: float
    rule_rank: int
    condition_rank: int
    ips_weight: float
    rrf_fused_score: float
    draft_margin_m: float
    keel_margin_tpm: float
    crane_margin_t: float
    humidity_headroom: float
    tag_overlap_ratio: float
    typhoon_blocked: bool = False
    blocking_reasons: tuple[str, ...] = ()
    capacity_basis: CapacityBasis | None = None
    gate_basis: GateClearanceBasis | None = None
    gate_evidence: tuple[dict[str, Any], ...] = ()
    eligible: bool = True
    eligibility_basis: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "bay_id": self.bay_id,
            "canonical_vessel_id": self.canonical_vessel_id,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "eligible": self.eligible,
            "eligibility_basis": list(self.eligibility_basis),
            "rule_raw_score": round(self.rule_raw_score, 6),
            "condition_raw_score": round(self.condition_raw_score, 6),
            "rule_rank": self.rule_rank,
            "condition_rank": self.condition_rank,
            "ips_weight": round(self.ips_weight, 6),
            "rrf_fused_score": round(self.rrf_fused_score, 6),
            "typhoon_blocked": self.typhoon_blocked,
            "blocking_reasons": list(self.blocking_reasons),
            "capacity_basis": self.capacity_basis.to_dict() if self.capacity_basis else None,
            "gate_clearance_basis": self.gate_basis.to_dict() if self.gate_basis else None,
            "gate_conflict_evidence": list(self.gate_evidence),
        }


@dataclass
class BerthRecallResult:
    query_id: str
    config_hash: str
    candidates: list[BerthRecallCandidate] = field(default_factory=list)
    blocked_slots: dict[str, list[str]] = field(default_factory=dict)
    cache_hit: bool = False
    rule_fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "config_hash": self.config_hash,
            "rule_fingerprint": self.rule_fingerprint,
            "cache_hit": self.cache_hit,
            "candidate_count": len(self.candidates),
            "blocked_count": len(self.blocked_slots),
            "eligible_count": sum(1 for c in self.candidates if c.eligible),
            "candidates": [c.to_dict() for c in self.candidates],
            "blocked_slots": dict(self.blocked_slots),
        }
