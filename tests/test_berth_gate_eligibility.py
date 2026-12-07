from __future__ import annotations

import unittest

from drydock_bay_index.berth_slot_retriever import BerthSlotRetriever, VesselQuerySpec
from drydock_bay_index.dock_delta_ingestor import BerthDeltaRecord
from drydock_bay_index.keel_block_inv_idx import BaySpec, KeelBlockInvertedIndex
from drydock_bay_index.typhoon_delay_revoker import (
    GateTopology,
    GateTopologyRegistry,
    TyphoonDelayRevoker,
)


def _bays() -> list[BaySpec]:
    return [
        BaySpec("DOCK-1A", "DOCK-1", 320.0, 54.0, 13.5, 195.0, 350.0, 10.0, 75.0, 4, 1),
        BaySpec("DOCK-1B", "DOCK-1", 280.0, 46.0, 11.8, 160.0, 240.0, 6.6, 70.0, 3, 2),
        BaySpec("DOCK-2A", "DOCK-2", 395.0, 66.0, 18.2, 255.0, 600.0, 10.0, 68.0, 6, 3),
        BaySpec("DOCK-2B", "DOCK-2", 240.0, 40.0, 9.4, 130.0, 180.0, 6.6, 78.0, 2, 4),
    ]


def _records() -> list[BerthDeltaRecord]:
    common = dict(
        vessel_beam_m=40.0,
        required_crane_t=200.0,
        required_shore_kv=6.6,
        coating_humidity_limit=65.0,
        tugs_needed=3,
        start_ts=1000,
        end_ts=4000,
        work_tags=("hull_blasting",),
        exposure_pos=1,
        propensity=0.8,
    )
    return [
        BerthDeltaRecord(
            delta_id="D1", event_seq=1, op="UPSERT", bay_id="DOCK-1A", slot_id="SLOT-1A",
            canonical_vessel_id="IMO-1", raw_vessel_alias="V1",
            vessel_length_m=290.0, draft_m=12.0, keel_load_tpm=165.0, **common,
        ),
        BerthDeltaRecord(
            delta_id="D2", event_seq=2, op="UPSERT", bay_id="DOCK-1B", slot_id="SLOT-1B",
            canonical_vessel_id="IMO-2", raw_vessel_alias="V2",
            vessel_length_m=250.0, draft_m=10.0, keel_load_tpm=140.0, **common,
        ),
        BerthDeltaRecord(
            delta_id="D3", event_seq=3, op="UPSERT", bay_id="DOCK-2A", slot_id="SLOT-2A",
            canonical_vessel_id="IMO-3", raw_vessel_alias="V3",
            vessel_length_m=340.0, draft_m=16.0, keel_load_tpm=220.0, **common,
        ),
        BerthDeltaRecord(
            delta_id="D4", event_seq=4, op="UPSERT", bay_id="DOCK-2B", slot_id="SLOT-2B",
            canonical_vessel_id="IMO-4", raw_vessel_alias="V4",
            vessel_length_m=215.0, draft_m=8.6, keel_load_tpm=115.0, **common,
        ),
    ]


def _fixture() -> tuple[KeelBlockInvertedIndex, TyphoonDelayRevoker, BerthSlotRetriever]:
    registry = GateTopologyRegistry(
        [
            GateTopology("GATE-D1", ("DOCK-1A", "DOCK-1B"), "1号坞共用门"),
            GateTopology("GATE-D2", ("DOCK-2A", "DOCK-2B"), "2号坞共用门"),
        ]
    )
    index = KeelBlockInvertedIndex(_bays(), config_hash="cfg-g1")
    index.build_segment(_records(), segment_id="seg-main", generation_id="gen-1")
    index.merge_segments("gen-1")
    revoker = TyphoonDelayRevoker(gate_registry=registry)
    retriever = BerthSlotRetriever(index=index, revoker=revoker, config_hash="cfg-g1")
    return index, revoker, retriever


def _query() -> VesselQuerySpec:
    return VesselQuerySpec(
        query_id="Q-GATE",
        vessel_length_m=230.0,
        vessel_beam_m=36.0,
        draft_m=9.0,
        keel_load_tpm=120.0,
        required_crane_t=150.0,
        required_shore_kv=6.6,
        coating_humidity_limit=60.0,
        tugs_needed=2,
        desired_start_ts=1500,
        desired_end_ts=2500,
        work_tags=("hull_blasting",),
        top_k=10,
    )


class TestEligibilityBasis(unittest.TestCase):
    def test_eligible_candidate_carries_capacity_and_gate_basis(self) -> None:
        _, _, retriever = _fixture()
        res = retriever.retrieve(_query())
        by_slot = {c.slot_id: c for c in res.candidates}
        self.assertIn("SLOT-1B", by_slot)
        cand = by_slot["SLOT-1B"]
        self.assertTrue(cand.eligible)
        self.assertIn("CAPACITY_SATISFIED", cand.eligibility_basis)
        self.assertTrue(any(b.startswith("GATE_CLEAR:GATE-D1") for b in cand.eligibility_basis))
        self.assertIsNotNone(cand.capacity_basis)
        self.assertTrue(cand.capacity_basis.all_satisfied())
        self.assertGreater(cand.capacity_basis.draft_margin_m, 0.0)
        self.assertIsNotNone(cand.gate_basis)
        self.assertTrue(cand.gate_basis.clear)
        self.assertTrue(cand.gate_basis.shared_gate)
        self.assertEqual(cand.gate_basis.served_bay_ids, ("DOCK-1A", "DOCK-1B"))
        self.assertEqual(cand.gate_evidence, ())

    def test_blocked_shared_gate_sibling_excluded_and_documented(self) -> None:
        """出入坞与共用坞门检修撞期的泊位不得入榜，且阻断依据可追溯到具体检修单。"""
        _, revoker, retriever = _fixture()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-D1-MAINT",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D1",
                    "bay_id": "DOCK-1A",
                    "start_ts": 1200,
                    "end_ts": 2200,
                }
            ],
            batch_id="B-G1",
        )
        res = retriever.retrieve(_query())
        returned = {c.slot_id for c in res.candidates}
        # 内坞 1A 与外坞 1B 共用 GATE-D1，撞期双双不得入榜
        self.assertNotIn("SLOT-1A", returned)
        self.assertNotIn("SLOT-1B", returned)
        self.assertIn("SLOT-1A", res.blocked_slots)
        self.assertIn("SLOT-1B", res.blocked_slots)

        # include_blocked 下给出结构化依据
        diag = retriever.retrieve(_query(), include_blocked=True)
        slot_1b = next(c for c in diag.candidates if c.slot_id == "SLOT-1B")
        self.assertFalse(slot_1b.eligible)
        self.assertTrue(any("GATE_SHARED:GATE-D1-MAINT" in r for r in slot_1b.blocking_reasons))
        self.assertEqual(len(slot_1b.gate_evidence), 1)
        ev = slot_1b.gate_evidence[0]
        self.assertEqual(ev["notice_id"], "GATE-D1-MAINT")
        self.assertEqual(ev["gate_id"], "GATE-D1")
        self.assertFalse(ev["direct"])
        self.assertTrue(ev["shared_gate"])
        self.assertEqual(ev["blocking_bay_id"], "DOCK-1A")
        self.assertEqual(ev["conflict_bay_id"], "DOCK-1B")
        self.assertFalse(slot_1b.gate_basis.clear)

    def test_other_gate_berths_remain_ranked_when_one_gate_overhauled(self) -> None:
        _, revoker, retriever = _fixture()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-D1-MAINT",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D1",
                    "bay_id": "DOCK-1A",
                    "start_ts": 1200,
                    "end_ts": 2200,
                }
            ],
            batch_id="B-G1",
        )
        res = retriever.retrieve(_query())
        returned = {c.slot_id for c in res.candidates}
        # GATE-D2 的泊位不受 GATE-D1 检修影响，正常入榜
        self.assertIn("SLOT-2A", returned)
        self.assertIn("SLOT-2B", returned)
        for cand in res.candidates:
            self.assertTrue(cand.eligible)
            self.assertTrue(cand.gate_basis.clear)


class TestRuleFingerprintCacheInvalidation(unittest.TestCase):
    def test_cache_served_then_invalidated_after_new_revocation(self) -> None:
        _, revoker, retriever = _fixture()
        q = _query()
        first = retriever.retrieve(q)
        self.assertFalse(first.cache_hit)
        second = retriever.retrieve(q)
        self.assertTrue(second.cache_hit)
        fp_before = first.rule_fingerprint

        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-D2-MAINT",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D2",
                    "bay_id": "DOCK-2A",
                    "start_ts": 1500,
                    "end_ts": 2400,
                }
            ],
            batch_id="B-G2",
        )
        # 指纹变化后，同一查询不得再命中旧缓存（旧结果须失效）
        third = retriever.retrieve(q)
        self.assertFalse(third.cache_hit)
        self.assertNotEqual(third.rule_fingerprint, fp_before)
        returned = {c.slot_id for c in third.candidates}
        self.assertNotIn("SLOT-2A", returned)
        self.assertNotIn("SLOT-2B", returned)

    def test_rollback_restores_conflict_free_berth_on_same_query(self) -> None:
        """同一查询在批次回滚后恢复已无冲突的泊位。"""
        _, revoker, retriever = _fixture()
        q = _query()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-D1-MAINT",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D1",
                    "bay_id": "DOCK-1A",
                    "start_ts": 1200,
                    "end_ts": 2200,
                }
            ],
            batch_id="B-G1",
        )
        blocked_res = retriever.retrieve(q)
        self.assertNotIn("SLOT-1B", {c.slot_id for c in blocked_res.candidates})

        revoker.rollback_batch("B-G1")
        restored = retriever.retrieve(q)
        self.assertFalse(restored.cache_hit)
        self.assertIn("SLOT-1B", {c.slot_id for c in restored.candidates})
        slot_1b = next(c for c in restored.candidates if c.slot_id == "SLOT-1B")
        self.assertTrue(slot_1b.gate_basis.clear)

    def test_topology_rule_update_invalidates_stale_results(self) -> None:
        _, revoker, retriever = _fixture()
        q = _query()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-D1-MAINT",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D1",
                    "bay_id": "DOCK-1A",
                    "start_ts": 1200,
                    "end_ts": 2200,
                }
            ],
            batch_id="B-G1",
        )
        blocked_res = retriever.retrieve(q)
        self.assertNotIn("SLOT-1B", {c.slot_id for c in blocked_res.candidates})

        # 检修规则更新：DOCK-1B 改用独立门，共用封港不再适用
        revoker.replace_gate_topology(
            [
                GateTopology("GATE-D1", ("DOCK-1A",)),
                GateTopology("GATE-D1B-NEW", ("DOCK-1B",)),
                GateTopology("GATE-D2", ("DOCK-2A", "DOCK-2B")),
            ]
        )
        retriever.invalidate_recall_cache()
        updated = retriever.retrieve(q)
        self.assertFalse(updated.cache_hit)
        self.assertIn("SLOT-1B", {c.slot_id for c in updated.candidates})
        # 直接检修的 1A 仍被封
        self.assertNotIn("SLOT-1A", {c.slot_id for c in updated.candidates})

    def test_manual_cache_invalidation_clears_entries(self) -> None:
        _, _, retriever = _fixture()
        retriever.retrieve(_query())
        self.assertTrue(retriever.cache_valid)
        retriever.invalidate_recall_cache()
        self.assertFalse(retriever.cache_valid)
        res = retriever.retrieve(_query())
        self.assertFalse(res.cache_hit)


if __name__ == "__main__":
    unittest.main()
