from __future__ import annotations

import unittest

from drydock_bay_index.typhoon_delay_revoker import (
    GateTopology,
    GateTopologyRegistry,
    REASON_GATE_OVERHAUL_BLOCKED,
    REASON_SHARED_GATE_BLOCKED,
    TyphoonDelayRevoker,
    windows_overlap,
)


def _shared_gate_revoker() -> TyphoonDelayRevoker:
    """DOCK-2A（内坞）与 DOCK-2B（外坞）共用 GATE-D2 一道门。"""
    registry = GateTopologyRegistry(
        [
            GateTopology("GATE-D1", ("DOCK-1A", "DOCK-1B"), "1号坞门"),
            GateTopology("GATE-D2", ("DOCK-2A", "DOCK-2B"), "2号坞共用门"),
            GateTopology("GATE-D3", ("DOCK-3A",), "3号坞独立门"),
        ]
    )
    return TyphoonDelayRevoker(gate_registry=registry)


class TestGateTopologyRegistry(unittest.TestCase):
    def test_shared_gate_flag_derived_from_bay_count(self) -> None:
        shared = GateTopology("GATE-D2", ("DOCK-2A", "DOCK-2B"))
        self.assertTrue(shared.shared)
        single = GateTopology("GATE-D3", ("DOCK-3A",))
        self.assertFalse(single.shared)
        # 构造期去重 + 大写归一 + 排序
        messy = GateTopology("GATE-X", ("dock-2b", "DOCK-2B", "DOCK-2A"))
        self.assertEqual(messy.bay_ids, ("DOCK-2A", "DOCK-2B"))

    def test_bay_cannot_bind_two_gates(self) -> None:
        registry = GateTopologyRegistry()
        registry.register_gate(GateTopology("G1", ("DOCK-1A",)))
        with self.assertRaises(ValueError):
            registry.register_gate(GateTopology("G2", ("DOCK-1A", "DOCK-1B")))

    def test_shared_bays_lists_siblings_only(self) -> None:
        registry = GateTopologyRegistry([GateTopology("GATE-D2", ("DOCK-2A", "DOCK-2B"))])
        self.assertEqual(registry.shared_bays("DOCK-2A"), ("DOCK-2B",))
        self.assertEqual(registry.shared_bays("DOCK-9X"), ())

    def test_fingerprint_changes_when_topology_changes(self) -> None:
        registry = GateTopologyRegistry([GateTopology("G1", ("DOCK-1A", "DOCK-1B"))])
        before = registry.fingerprint()
        registry.register_gate(GateTopology("G2", ("DOCK-2A", "DOCK-2B")))
        self.assertNotEqual(before, registry.fingerprint())


class TestSharedGateOverhaulPropagation(unittest.TestCase):
    def test_gate_overhaul_on_inner_bay_blocks_outer_sibling(self) -> None:
        """内外坞共用一道门：内坞 2A 的坞门检修必须把外坞 2B 同窗口泊位一并封掉。"""
        revoker = _shared_gate_revoker()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-2A-MAINT",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D2",
                    "bay_id": "DOCK-2A",
                    "slot_id": "",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="B-GATE-D2",
        )
        # 外坞姊妹泊位 2B 在重叠窗内必须被阻断（漏封回归点）
        conflicts = revoker.check_slot_conflicts("DOCK-2B", "SLOT-2B-01", 1200, 1800)
        self.assertEqual([s.notice_id for s in conflicts], ["GATE-2A-MAINT"])

        evidence = revoker.gate_conflicts("DOCK-2B", 1200, 1800)
        self.assertEqual(len(evidence), 1)
        ev = evidence[0]
        self.assertFalse(ev.direct)
        self.assertTrue(ev.shared_gate)
        self.assertEqual(ev.gate_id, "GATE-D2")
        self.assertEqual(ev.blocking_bay_id, "DOCK-2A")
        self.assertEqual(ev.conflict_bay_id, "DOCK-2B")
        self.assertEqual(ev.reason_code(), REASON_SHARED_GATE_BLOCKED)

    def test_direct_gate_overhaul_evidence_marked_direct(self) -> None:
        revoker = _shared_gate_revoker()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-2B-MAINT",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D2",
                    "bay_id": "DOCK-2B",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="B-GATE-D2",
        )
        evidence = revoker.gate_conflicts("DOCK-2B", 1100, 1900)
        self.assertEqual(len(evidence), 1)
        self.assertTrue(evidence[0].direct)
        self.assertEqual(evidence[0].reason_code(), REASON_GATE_OVERHAUL_BLOCKED)

    def test_shared_gate_does_not_leak_across_different_gates(self) -> None:
        """GATE-D2 检修不得波及 GATE-D1 / GATE-D3 的泊位。"""
        revoker = _shared_gate_revoker()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-2A-MAINT",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D2",
                    "bay_id": "DOCK-2A",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="B-GATE-D2",
        )
        self.assertEqual(revoker.check_slot_conflicts("DOCK-1A", "S1", 1200, 1800), [])
        self.assertEqual(revoker.check_slot_conflicts("DOCK-1B", "S2", 1200, 1800), [])
        self.assertEqual(revoker.check_slot_conflicts("DOCK-3A", "S3", 1200, 1800), [])
        self.assertEqual(revoker.gate_conflicts("DOCK-3A", 1200, 1800), [])

    def test_half_open_boundary_shared_gate_adjacent_window_passes(self) -> None:
        """共用门检修窗 [1000,2000) 与 [2000,3000) 半开相邻，端点不重叠，不得误封。"""
        revoker = _shared_gate_revoker()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-ADJ",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D2",
                    "bay_id": "DOCK-2A",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="B-ADJ",
        )
        self.assertFalse(windows_overlap(1000, 2000, 2000, 3000))
        self.assertEqual(revoker.gate_conflicts("DOCK-2B", 2000, 3000), [])
        self.assertEqual(revoker.check_slot_conflicts("DOCK-2B", "S", 2000, 3000), [])

    def test_filter_candidates_blocks_shared_sibling_with_evidence(self) -> None:
        revoker = _shared_gate_revoker()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-2A-MAINT",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D2",
                    "bay_id": "DOCK-2A",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="B-GATE-D2",
        )
        candidates = [
            {"slot_id": "SLOT-2B", "bay_id": "DOCK-2B", "start_ts": 1200, "end_ts": 1800},
            {"slot_id": "SLOT-1A", "bay_id": "DOCK-1A", "start_ts": 1200, "end_ts": 1800},
        ]
        report = revoker.filter_candidates(candidates)
        self.assertEqual(report.passed_ids, ["SLOT-1A"])
        self.assertIn("SLOT-2B", report.blocked)
        self.assertTrue(any("GATE_SHARED" in tok for tok in report.blocked["SLOT-2B"]))
        self.assertIn("SLOT-2B", report.gate_evidence)
        self.assertEqual(report.gate_evidence["SLOT-2B"][0].gate_id, "GATE-D2")

    def test_typhoon_notice_does_not_propagate_through_shared_gate(self) -> None:
        """台风滞港是针对具体泊位的，不应借共用门扩散到姊妹泊位。"""
        revoker = _shared_gate_revoker()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "TYPHOON-2A",
                    "reason": "typhoon_delay",
                    "bay_id": "DOCK-2A",
                    "slot_id": "SLOT-2A",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="B-TYPHOON",
        )
        # 姊妹泊位 2B 不受台风单影响
        self.assertEqual(revoker.check_slot_conflicts("DOCK-2B", "SLOT-2B", 1200, 1800), [])
        # 本泊位不同 slot 也不受带 slot_id 的台风单影响
        self.assertEqual(revoker.check_slot_conflicts("DOCK-2A", "SLOT-OTHER", 1200, 1800), [])
        # 同 slot 仍然命中
        self.assertEqual(
            [s.notice_id for s in revoker.check_slot_conflicts("DOCK-2A", "SLOT-2A", 1200, 1800)],
            ["TYPHOON-2A"],
        )

    def test_gate_id_auto_resolved_from_topology_when_omitted(self) -> None:
        revoker = _shared_gate_revoker()
        res = revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-NOID",
                    "reason": "gate_overhaul",
                    "bay_id": "DOCK-2B",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="B-AUTO",
        )
        self.assertEqual(res.applied_tombstones[0].gate_id, "GATE-D2")
        # 自动补全 gate_id 后仍能正确传播到姊妹泊位
        self.assertEqual(
            [s.notice_id for s in revoker.check_slot_conflicts("DOCK-2A", "S", 1200, 1800)],
            ["GATE-NOID"],
        )


class TestRuleFingerprintAndBatchIsolation(unittest.TestCase):
    def test_rule_fingerprint_changes_on_apply_and_rollback(self) -> None:
        revoker = _shared_gate_revoker()
        baseline = revoker.rule_fingerprint()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "N1",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D2",
                    "bay_id": "DOCK-2A",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="B1",
        )
        applied_fp = revoker.rule_fingerprint()
        self.assertNotEqual(baseline, applied_fp)

        revoker.rollback_batch("B1")
        rolled_back_fp = revoker.rule_fingerprint()
        self.assertNotEqual(applied_fp, rolled_back_fp)
        # 回滚后墓碑失活，冲突消失，指纹相对基线仅因保留失活墓碑记录而不同，但冲突检查为空
        self.assertEqual(revoker.check_slot_conflicts("DOCK-2B", "S", 1200, 1800), [])

    def test_rollback_one_batch_keeps_other_batch_restrictions(self) -> None:
        """撤回一批检修单时，绝不能误删其他批次的封坞限制。"""
        revoker = _shared_gate_revoker()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "BATCH-A-1",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D1",
                    "bay_id": "DOCK-1A",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="BATCH-A",
        )
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "BATCH-B-1",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D2",
                    "bay_id": "DOCK-2A",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="BATCH-B",
        )
        # 两个门都在封
        self.assertTrue(revoker.check_slot_conflicts("DOCK-1B", "S", 1200, 1800))
        self.assertTrue(revoker.check_slot_conflicts("DOCK-2B", "S", 1200, 1800))

        reverted = revoker.rollback_batch("BATCH-A")
        self.assertEqual(reverted, ["BATCH-A-1"])

        # A 批次解封：DOCK-1 系列恢复
        self.assertEqual(revoker.check_slot_conflicts("DOCK-1A", "S", 1200, 1800), [])
        self.assertEqual(revoker.check_slot_conflicts("DOCK-1B", "S", 1200, 1800), [])
        # B 批次限制必须原样保留
        still_blocked = revoker.check_slot_conflicts("DOCK-2B", "S", 1200, 1800)
        self.assertEqual([s.notice_id for s in still_blocked], ["BATCH-B-1"])
        self.assertEqual(revoker.active_tombstones()[0].notice_id, "BATCH-B-1")

    def test_rollback_unknown_batch_is_noop(self) -> None:
        revoker = _shared_gate_revoker()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "N1",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D2",
                    "bay_id": "DOCK-2A",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="B1",
        )
        self.assertEqual(revoker.rollback_batch("DOES-NOT-EXIST"), [])
        # 既有封坞限制不受影响
        self.assertTrue(revoker.check_slot_conflicts("DOCK-2B", "S", 1200, 1800))

    def test_replace_topology_changes_fingerprint_and_re_evaluates_blocks(self) -> None:
        revoker = _shared_gate_revoker()
        revoker.apply_revocation_batch(
            [
                {
                    "notice_id": "GATE-M",
                    "reason": "gate_overhaul",
                    "gate_id": "GATE-D2",
                    "bay_id": "DOCK-2A",
                    "start_ts": 1000,
                    "end_ts": 2000,
                }
            ],
            batch_id="B1",
        )
        self.assertTrue(revoker.check_slot_conflicts("DOCK-2B", "S", 1200, 1800))
        before = revoker.rule_fingerprint()

        # 规则更新：DOCK-2B 改挂独立门，共用关系解除，旧封港对其失效
        revoker.replace_gate_topology(
            [
                GateTopology("GATE-D1", ("DOCK-1A", "DOCK-1B")),
                GateTopology("GATE-D2", ("DOCK-2A",)),
                GateTopology("GATE-D2B-NEW", ("DOCK-2B",)),
                GateTopology("GATE-D3", ("DOCK-3A",)),
            ]
        )
        self.assertNotEqual(before, revoker.rule_fingerprint())
        self.assertEqual(revoker.check_slot_conflicts("DOCK-2B", "S", 1200, 1800), [])
        # 直接受检泊位 2A 仍然被封
        self.assertTrue(revoker.check_slot_conflicts("DOCK-2A", "S", 1200, 1800))


if __name__ == "__main__":
    unittest.main()
