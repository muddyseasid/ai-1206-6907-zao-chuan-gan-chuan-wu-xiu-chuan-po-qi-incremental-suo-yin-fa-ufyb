from __future__ import annotations

import math
from typing import Mapping, Sequence

from drydock_bay_index.keel_block_inv_idx.contracts import IndexedBaySlot
from drydock_bay_index.keel_block_inv_idx.service import KeelBlockInvertedIndex
from drydock_bay_index.typhoon_delay_revoker.service import TyphoonDelayRevoker

from .contracts import (
    BerthRecallCandidate,
    BerthRecallResult,
    CapacityBasis,
    GateClearanceBasis,
    VesselQuerySpec,
)


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    return dot / (norm_a * norm_b)


def fuse_rrf_with_ips(
    rule_scores: Mapping[str, float],
    condition_scores: Mapping[str, float],
    propensities: Mapping[str, float] | None = None,
    rrf_k: float = 60.0,
    w_rule: float = 0.62,
    w_condition: float = 0.38,
    min_propensity: float = 0.15,
) -> dict[str, tuple[float, int, int, float]]:
    """对异构召回分数执行 RRF 秩融合与 IPS 逆倾向纠偏，放大单路常数倍不改变排序。"""
    all_ids = sorted(set(rule_scores) | set(condition_scores))
    rule_ranked = sorted(all_ids, key=lambda sid: (-rule_scores.get(sid, float("-inf")), sid))
    cond_ranked = sorted(all_ids, key=lambda sid: (-condition_scores.get(sid, float("-inf")), sid))

    rule_rank_map = {sid: idx for idx, sid in enumerate(rule_ranked, 1)}
    cond_rank_map = {sid: idx for idx, sid in enumerate(cond_ranked, 1)}

    fused: dict[str, tuple[float, int, int, float]] = {}
    for sid in all_ids:
        r_rank = rule_rank_map[sid]
        c_rank = cond_rank_map[sid]
        raw_prop = propensities.get(sid, 1.0) if propensities else 1.0
        ips_w = 1.0 / max(float(raw_prop), float(min_propensity))
        rrf_base = (w_rule / (rrf_k + float(r_rank))) + (w_condition / (rrf_k + float(c_rank)))
        fused_score = rrf_base * (0.75 + 0.25 * min(ips_w, 4.0))
        fused[sid] = (fused_score, r_rank, c_rank, ips_w)
    return fused


class BerthSlotRetriever:
    """干船坞泊位多路召回、RRF 秩融合与台风/坞门检修冲突阻断器。"""

    def __init__(
        self,
        index: KeelBlockInvertedIndex,
        revoker: TyphoonDelayRevoker,
        rrf_k: float = 60.0,
        w_rule: float = 0.62,
        w_condition: float = 0.38,
        min_propensity: float = 0.15,
        config_hash: str = "init-cfg",
    ) -> None:
        self._index = index
        self._revoker = revoker
        self.rrf_k = float(rrf_k)
        self.w_rule = float(w_rule)
        self.w_condition = float(w_condition)
        self.min_propensity = float(min_propensity)
        self._config_hash = config_hash
        self._cache_valid = True
        self._recall_cache: dict[str, BerthRecallResult] = {}

    @property
    def config_hash(self) -> str:
        return self._config_hash

    @property
    def cache_valid(self) -> bool:
        return self._cache_valid

    def invalidate_by_config_hash(
        self,
        new_config_hash: str,
        rrf_k: float | None = None,
        w_rule: float | None = None,
        w_condition: float | None = None,
    ) -> bool:
        if (
            new_config_hash == self._config_hash
            and rrf_k is None
            and w_rule is None
            and w_condition is None
        ):
            return False
        self._config_hash = new_config_hash
        if rrf_k is not None:
            self.rrf_k = float(rrf_k)
        if w_rule is not None:
            self.w_rule = float(w_rule)
        if w_condition is not None:
            self.w_condition = float(w_condition)
        self._cache_valid = False
        self._recall_cache.clear()
        return True

    def invalidate_recall_cache(self) -> None:
        """检修规则/墓碑状态变化时主动使召回缓存失效（规则更新后旧结果立即失效）。"""
        self._cache_valid = False
        self._recall_cache.clear()

    def _build_capacity_basis(self, query: VesselQuerySpec, slot: IndexedBaySlot) -> CapacityBasis:
        bay = slot.bay_spec
        return CapacityBasis(
            vessel_length_m=query.vessel_length_m,
            bay_max_length_m=bay.max_length_m,
            length_margin_m=bay.max_length_m - query.vessel_length_m,
            vessel_beam_m=query.vessel_beam_m,
            bay_max_beam_m=bay.max_beam_m,
            beam_margin_m=bay.max_beam_m - query.vessel_beam_m,
            vessel_draft_m=query.draft_m,
            bay_max_draft_m=bay.max_draft_m,
            draft_margin_m=bay.max_draft_m - query.draft_m,
            vessel_keel_tpm=query.keel_load_tpm,
            bay_keel_capacity_tpm=bay.keel_capacity_tpm,
            keel_margin_tpm=bay.keel_capacity_tpm - query.keel_load_tpm,
            required_crane_t=query.required_crane_t,
            bay_crane_tonnage=bay.crane_tonnage,
            crane_margin_t=bay.crane_tonnage - query.required_crane_t,
            required_shore_kv=query.required_shore_kv,
            bay_shore_power_kv=bay.shore_power_kv,
            shore_margin_kv=bay.shore_power_kv - query.required_shore_kv,
            tugs_needed=query.tugs_needed,
            bay_tug_slots=bay.tug_slots,
            tug_margin=bay.tug_slots - query.tugs_needed,
            humidity_limit=query.coating_humidity_limit,
            bay_humidity_max=bay.coating_humidity_max,
            humidity_margin=bay.coating_humidity_max - query.coating_humidity_limit,
        )

    def _build_gate_basis(
        self,
        query: VesselQuerySpec,
        slot: IndexedBaySlot,
        gate_evidence: list,
    ) -> GateClearanceBasis:
        topology = self._revoker.gate_registry.gate_for_bay(slot.bay_id)
        checked_notices = tuple(
            sorted({ev.notice_id for ev in gate_evidence})
        )
        if topology is None:
            return GateClearanceBasis(
                gate_id="",
                gate_name="",
                shared_gate=False,
                served_bay_ids=(slot.bay_id,),
                query_start_ts=query.desired_start_ts,
                query_end_ts=query.desired_end_ts,
                clear=not gate_evidence,
                checked_notice_ids=checked_notices,
            )
        return GateClearanceBasis(
            gate_id=topology.gate_id,
            gate_name=topology.gate_name,
            shared_gate=topology.shared,
            served_bay_ids=topology.bay_ids,
            query_start_ts=query.desired_start_ts,
            query_end_ts=query.desired_end_ts,
            clear=not gate_evidence,
            checked_notice_ids=checked_notices,
        )

    def _compute_rule_score(self, query: VesselQuerySpec, slot: IndexedBaySlot) -> float:
        bay = slot.bay_spec
        draft_margin = max(0.0, bay.max_draft_m - query.draft_m)
        keel_margin = max(0.0, bay.keel_capacity_tpm - query.keel_load_tpm)
        len_margin = max(0.0, bay.max_length_m - query.vessel_length_m)
        q_tags = {t.strip().lower() for t in query.work_tags if t.strip()}
        s_tags = set(slot.work_tags)
        tag_hits = len(q_tags & s_tags)
        return (
            2.2 * float(tag_hits)
            + 0.45 * min(draft_margin, 8.0)
            + 0.03 * min(keel_margin, 120.0)
            + 0.015 * min(len_margin, 120.0)
        )

    def _compute_condition_score(self, query: VesselQuerySpec, slot: IndexedBaySlot) -> float:
        bay = slot.bay_spec
        q_vec = [
            query.required_crane_t / 600.0,
            query.required_shore_kv / 10.0,
            query.coating_humidity_limit / 100.0,
            query.tugs_needed / 6.0,
            query.draft_m / 24.0,
        ]
        s_vec = [
            bay.crane_tonnage / 600.0,
            bay.shore_power_kv / 10.0,
            bay.coating_humidity_max / 100.0,
            bay.tug_slots / 6.0,
            bay.max_draft_m / 24.0,
        ]
        cos_sim = _cosine_similarity(q_vec, s_vec)
        q_tags = {t.strip().lower() for t in query.work_tags if t.strip()}
        s_tags = set(slot.work_tags)
        union_tags = q_tags | s_tags
        jaccard = (len(q_tags & s_tags) / len(union_tags)) if union_tags else 0.5
        return 0.65 * cos_sim + 0.35 * jaccard

    def retrieve(self, query: VesselQuerySpec, include_blocked: bool = False) -> BerthRecallResult:
        # 缓存键纳入检修规则指纹：坞门拓扑或墓碑批次任何变化都会令旧缓存失效
        rule_fp = self._revoker.rule_fingerprint()
        cache_key = (
            f"{self._config_hash}|{rule_fp}|{query.query_id}|{query.desired_start_ts}|"
            f"{query.desired_end_ts}|{include_blocked}"
        )
        if self._cache_valid and cache_key in self._recall_cache:
            cached = self._recall_cache[cache_key]
            return BerthRecallResult(
                query_id=cached.query_id,
                config_hash=cached.config_hash,
                candidates=list(cached.candidates),
                blocked_slots=dict(cached.blocked_slots),
                cache_hit=True,
                rule_fingerprint=cached.rule_fingerprint,
            )

        postings = self._index.query_postings(
            required_length_m=query.vessel_length_m,
            required_beam_m=query.vessel_beam_m,
            required_draft_m=query.draft_m,
            required_keel_tpm=query.keel_load_tpm,
            work_tags=query.work_tags,
            shore_kv=query.required_shore_kv,
        )
        if not postings:
            postings = self._index.active_slots()

        eligible_slots: list[IndexedBaySlot] = []
        blocked_slots: dict[str, list[str]] = {}
        basis_by_slot: dict[str, tuple[CapacityBasis, GateClearanceBasis, tuple[dict, ...]]] = {}

        for slot in postings:
            bay = slot.bay_spec
            capacity_reasons: list[str] = []
            if (
                query.vessel_length_m > bay.max_length_m
                or query.vessel_beam_m > bay.max_beam_m
                or query.draft_m > bay.max_draft_m
                or query.keel_load_tpm > bay.keel_capacity_tpm
            ):
                capacity_reasons.append("PHYSICAL_CAPACITY_EXCEEDED")
            if query.required_crane_t > bay.crane_tonnage:
                capacity_reasons.append("CRANE_CAPACITY_INSUFFICIENT")
            if query.tugs_needed > bay.tug_slots:
                capacity_reasons.append("TUG_SLOTS_INSUFFICIENT")

            # 台风滞港等非坞门类墓碑：仅作用于通知单上的具体 bay/slot
            tombstones = self._revoker.check_slot_conflicts(
                bay_id=slot.bay_id,
                slot_id=slot.slot_id,
                start_ts=query.desired_start_ts,
                end_ts=query.desired_end_ts,
            )
            schedule_reasons = [
                f"REVOKED:{stone.notice_id}:{stone.reason}" for stone in tombstones
            ]

            # 坞门检修证据：本泊位直接检修 + 共用门的内外坞姊妹泊位传播
            gate_evidence = self._revoker.gate_conflicts(
                bay_id=slot.bay_id,
                start_ts=query.desired_start_ts,
                end_ts=query.desired_end_ts,
            )
            for ev in gate_evidence:
                schedule_reasons.append(ev.reason_token())

            capacity_basis = self._build_capacity_basis(query, slot)
            gate_basis = self._build_gate_basis(query, slot, gate_evidence)
            gate_evidence_dicts = tuple(ev.to_dict() for ev in gate_evidence)
            basis_by_slot[slot.slot_id] = (capacity_basis, gate_basis, gate_evidence_dicts)

            reasons = capacity_reasons + schedule_reasons
            if reasons:
                blocked_slots[slot.slot_id] = reasons
                if include_blocked:
                    eligible_slots.append(slot)
            else:
                eligible_slots.append(slot)

        rule_scores = {slot.slot_id: self._compute_rule_score(query, slot) for slot in eligible_slots}
        cond_scores = {slot.slot_id: self._compute_condition_score(query, slot) for slot in eligible_slots}
        propensities = {slot.slot_id: slot.propensity for slot in eligible_slots}

        fused_map = fuse_rrf_with_ips(
            rule_scores=rule_scores,
            condition_scores=cond_scores,
            propensities=propensities,
            rrf_k=self.rrf_k,
            w_rule=self.w_rule,
            w_condition=self.w_condition,
            min_propensity=self.min_propensity,
        )

        candidates: list[BerthRecallCandidate] = []
        q_tags = {t.strip().lower() for t in query.work_tags if t.strip()}
        for slot in eligible_slots:
            bay = slot.bay_spec
            rrf_score, r_rank, c_rank, ips_w = fused_map[slot.slot_id]
            s_tags = set(slot.work_tags)
            union_tags = q_tags | s_tags
            tag_ratio = (len(q_tags & s_tags) / len(union_tags)) if union_tags else 0.0
            reasons = tuple(blocked_slots.get(slot.slot_id, ()))
            capacity_basis, gate_basis, gate_evidence_dicts = basis_by_slot[slot.slot_id]
            is_blocked = bool(reasons)

            eligibility_basis: list[str] = []
            if not is_blocked:
                eligibility_basis.append("CAPACITY_SATISFIED")
                if gate_basis.clear:
                    eligibility_basis.append(
                        f"GATE_CLEAR:{gate_basis.gate_id or 'UNREGISTERED'}"
                    )
                eligibility_basis.append(
                    f"WINDOW_FREE:[{query.desired_start_ts},{query.desired_end_ts})"
                )

            candidates.append(
                BerthRecallCandidate(
                    slot_id=slot.slot_id,
                    bay_id=slot.bay_id,
                    canonical_vessel_id=slot.canonical_vessel_id,
                    start_ts=slot.start_ts,
                    end_ts=slot.end_ts,
                    rule_raw_score=rule_scores[slot.slot_id],
                    condition_raw_score=cond_scores[slot.slot_id],
                    rule_rank=r_rank,
                    condition_rank=c_rank,
                    ips_weight=ips_w,
                    rrf_fused_score=rrf_score,
                    draft_margin_m=bay.max_draft_m - query.draft_m,
                    keel_margin_tpm=bay.keel_capacity_tpm - query.keel_load_tpm,
                    crane_margin_t=bay.crane_tonnage - query.required_crane_t,
                    humidity_headroom=bay.coating_humidity_max - query.coating_humidity_limit,
                    tag_overlap_ratio=tag_ratio,
                    typhoon_blocked=is_blocked,
                    blocking_reasons=reasons,
                    capacity_basis=capacity_basis,
                    gate_basis=gate_basis,
                    gate_evidence=gate_evidence_dicts,
                    eligible=not is_blocked,
                    eligibility_basis=tuple(eligibility_basis),
                )
            )

        candidates.sort(key=lambda c: (-c.rrf_fused_score, c.slot_id))
        limited = candidates[: max(1, query.top_k)]
        result = BerthRecallResult(
            query_id=query.query_id,
            config_hash=self._config_hash,
            candidates=limited,
            blocked_slots=blocked_slots,
            cache_hit=False,
            rule_fingerprint=rule_fp,
        )
        self._recall_cache[cache_key] = result
        self._cache_valid = True
        return result
