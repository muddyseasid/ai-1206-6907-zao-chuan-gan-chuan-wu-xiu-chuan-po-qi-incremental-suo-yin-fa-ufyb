from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Sequence

from .contracts import (
    GateConflictEvidence,
    GateTopology,
    HalfOpenRepairWindow,
    REASON_GATE_OVERHAUL_BLOCKED,
    REASON_SHARED_GATE_BLOCKED,
    REASON_TYPHOON_BLOCKED,
    RevocationBatchResult,
    RevocationTombstone,
    WindowFilterReport,
)

GATE_OVERHAUL_REASON = "gate_overhaul"


def windows_overlap(
    start_a: int,
    end_a: int,
    start_b: int,
    end_b: int,
) -> bool:
    """严格半开区间 [start_a, end_a) 与 [start_b, end_b) 重叠判定。"""
    win_a = HalfOpenRepairWindow(start_a, end_a)
    win_b = HalfOpenRepairWindow(start_b, end_b)
    return win_a.overlaps(win_b)


class GateTopologyRegistry:
    """坞门拓扑注册表：维护 bay -> gate 映射，支撑内外坞共用一道门的冲突传播。"""

    def __init__(self, gates: Sequence[GateTopology | dict[str, Any]] = ()) -> None:
        self._gates: dict[str, GateTopology] = {}
        self._bay_to_gate: dict[str, str] = {}
        for raw in gates:
            self.register_gate(raw)

    def register_gate(self, gate: GateTopology | dict[str, Any]) -> GateTopology:
        topology = gate if isinstance(gate, GateTopology) else GateTopology(
            gate_id=str(gate["gate_id"]).strip().upper(),
            bay_ids=tuple(gate.get("bay_ids", ())),
            gate_name=str(gate.get("gate_name", "")).strip(),
        )
        for bay_id in topology.bay_ids:
            existing = self._bay_to_gate.get(bay_id)
            if existing is not None and existing != topology.gate_id:
                raise ValueError(
                    f"bay {bay_id} cannot be bound to both gate {existing!r} and {topology.gate_id!r}"
                )
            self._bay_to_gate[bay_id] = topology.gate_id
        self._gates[topology.gate_id] = topology
        return topology

    def gate_for_bay(self, bay_id: str) -> GateTopology | None:
        gate_id = self._bay_to_gate.get(bay_id.strip().upper())
        return self._gates.get(gate_id) if gate_id else None

    def shared_bays(self, bay_id: str) -> tuple[str, ...]:
        gate = self.gate_for_bay(bay_id)
        if gate is None:
            return ()
        target = bay_id.strip().upper()
        return tuple(b for b in gate.bay_ids if b != target)

    @property
    def gates(self) -> tuple[GateTopology, ...]:
        return tuple(self._gates[k] for k in sorted(self._gates))

    def fingerprint(self) -> str:
        payload = [g.to_dict() for g in self.gates]
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class TyphoonDelayRevoker:
    """台风滞港与坞门检修撤单墓碑管理器，支持共用坞门冲突传播与批次隔离回滚。"""

    def __init__(self, gate_registry: GateTopologyRegistry | None = None) -> None:
        self._tombstones: dict[str, RevocationTombstone] = {}
        self._batch_index: dict[str, list[str]] = {}
        self._gate_registry = gate_registry or GateTopologyRegistry()

    @property
    def gate_registry(self) -> GateTopologyRegistry:
        return self._gate_registry

    def replace_gate_topology(self, gates: Sequence[GateTopology | dict[str, Any]]) -> GateTopologyRegistry:
        """整体替换坞门拓扑规则，供检修规则更新后重建注册表并触发下游缓存失效。"""
        self._gate_registry = GateTopologyRegistry(gates)
        return self._gate_registry

    def rule_fingerprint(self) -> str:
        """检修规则指纹：拓扑 + 全部墓碑状态，任一变更都会改变指纹使旧检索结果失效。"""
        stone_payload = [
            {
                "notice_id": s.notice_id,
                "batch_id": s.batch_id,
                "reason": s.reason,
                "bay_id": s.bay_id,
                "slot_id": s.slot_id,
                "gate_id": s.gate_id,
                "start_ts": s.window.start_ts,
                "end_ts": s.window.end_ts,
                "active": s.active,
            }
            for s in (self._tombstones[k] for k in sorted(self._tombstones))
        ]
        canonical = json.dumps(
            {"gates": self._gate_registry.fingerprint(), "tombstones": stone_payload},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def apply_revocation_batch(
        self,
        notices: Sequence[dict[str, Any]],
        batch_id: str = "rev-batch-default",
    ) -> RevocationBatchResult:
        result = RevocationBatchResult(batch_id=batch_id)
        for item in notices:
            notice_id = str(item.get("notice_id", "")).strip()
            bay_id = str(item.get("bay_id", "")).strip().upper()
            slot_id = str(item.get("slot_id", "")).strip().upper()
            reason = str(item.get("reason", "typhoon_delay")).strip().lower()
            if not notice_id or not bay_id:
                result.rejected_notices.append(
                    {"notice_id": notice_id or "UNKNOWN", "error": "notice_id and bay_id required"}
                )
                continue
            try:
                start_ts = int(item["start_ts"])
                end_ts = int(item["end_ts"])
                window = HalfOpenRepairWindow(start_ts, end_ts)
            except (KeyError, TypeError, ValueError) as exc:
                result.rejected_notices.append({"notice_id": notice_id, "error": str(exc)})
                continue

            gate_id = str(item.get("gate_id", "")).strip().upper()
            if not gate_id and reason == GATE_OVERHAUL_REASON:
                topology = self._gate_registry.gate_for_bay(bay_id)
                if topology is not None:
                    gate_id = topology.gate_id

            tombstone = RevocationTombstone(
                notice_id=notice_id,
                batch_id=batch_id,
                reason=reason,
                bay_id=bay_id,
                slot_id=slot_id,
                window=window,
                typhoon_name=str(item.get("typhoon_name", "")).strip().upper(),
                severity=str(item.get("severity", "AMBER")).strip().upper(),
                active=True,
                gate_id=gate_id,
            )
            self._tombstones[notice_id] = tombstone
            self._batch_index.setdefault(batch_id, [])
            if notice_id not in self._batch_index[batch_id]:
                self._batch_index[batch_id].append(notice_id)
            result.applied_tombstones.append(tombstone)
        return result

    def rollback_batch(self, batch_id: str) -> list[str]:
        """撤回指定撤单批次的所有墓碑标记（严格批次隔离，不触碰其他批次的封坞限制）。"""
        reverted: list[str] = []
        for notice_id in self._batch_index.get(batch_id, []):
            stone = self._tombstones.get(notice_id)
            if stone is None or stone.batch_id != batch_id:
                continue
            if stone.active:
                self._tombstones[notice_id] = RevocationTombstone(
                    notice_id=stone.notice_id,
                    batch_id=stone.batch_id,
                    reason=stone.reason,
                    bay_id=stone.bay_id,
                    slot_id=stone.slot_id,
                    window=stone.window,
                    typhoon_name=stone.typhoon_name,
                    severity=stone.severity,
                    active=False,
                    gate_id=stone.gate_id,
                )
                reverted.append(notice_id)
        return reverted

    def active_tombstones(self) -> list[RevocationTombstone]:
        return [
            stone
            for stone in sorted(self._tombstones.values(), key=lambda s: (s.window.start_ts, s.notice_id))
            if stone.active
        ]

    def _gate_evidence_for(
        self,
        bay_id: str,
        start_ts: int,
        end_ts: int,
    ) -> list[GateConflictEvidence]:
        """收集某泊位在给定半开窗内命中的全部坞门检修证据（含共用门跨泊位传播）。"""
        candidate_win = HalfOpenRepairWindow(start_ts, end_ts)
        bay_norm = bay_id.strip().upper()
        candidate_gate = self._gate_registry.gate_for_bay(bay_norm)
        evidence: list[GateConflictEvidence] = []
        for stone in self.active_tombstones():
            if stone.reason != GATE_OVERHAUL_REASON:
                continue
            if not stone.window.overlaps(candidate_win):
                continue
            direct = stone.bay_id == bay_norm
            shared = False
            if not direct:
                stone_gate = self._gate_registry.gate_for_bay(stone.bay_id)
                if stone_gate is None or candidate_gate is None:
                    continue
                shared = stone_gate.gate_id == candidate_gate.gate_id
                if not shared:
                    continue
            gate_id = stone.gate_id or (candidate_gate.gate_id if candidate_gate else "")
            evidence.append(
                GateConflictEvidence(
                    gate_id=gate_id,
                    notice_id=stone.notice_id,
                    batch_id=stone.batch_id,
                    reason=stone.reason,
                    blocking_bay_id=stone.bay_id,
                    conflict_bay_id=bay_norm,
                    start_ts=stone.window.start_ts,
                    end_ts=stone.window.end_ts,
                    shared_gate=bool(candidate_gate.shared if candidate_gate else False),
                    direct=direct,
                )
            )
        evidence.sort(key=lambda ev: (ev.start_ts, ev.notice_id))
        return evidence

    def gate_conflicts(
        self,
        bay_id: str,
        start_ts: int,
        end_ts: int,
    ) -> list[GateConflictEvidence]:
        return self._gate_evidence_for(bay_id, start_ts, end_ts)

    def check_slot_conflicts(
        self,
        bay_id: str,
        slot_id: str,
        start_ts: int,
        end_ts: int,
    ) -> list[RevocationTombstone]:
        candidate_win = HalfOpenRepairWindow(start_ts, end_ts)
        bay_norm = bay_id.strip().upper()
        slot_norm = slot_id.strip().upper()
        hits: list[RevocationTombstone] = []
        for stone in self.active_tombstones():
            if stone.reason == GATE_OVERHAUL_REASON:
                # 坞门检修：本泊位直接命中，或经共用坞门拓扑传播到本泊位
                if self._stone_blocks_bay(stone, bay_norm) and stone.window.overlaps(candidate_win):
                    hits.append(stone)
                continue
            if stone.bay_id != bay_norm:
                continue
            if stone.slot_id and stone.slot_id != slot_norm:
                continue
            if stone.window.overlaps(candidate_win):
                hits.append(stone)
        return hits

    def _stone_blocks_bay(self, stone: RevocationTombstone, bay_norm: str) -> bool:
        if stone.bay_id == bay_norm:
            return True
        stone_gate = self._gate_registry.gate_for_bay(stone.bay_id)
        target_gate = self._gate_registry.gate_for_bay(bay_norm)
        if stone_gate is None or target_gate is None:
            return False
        return stone_gate.gate_id == target_gate.gate_id

    def filter_candidates(
        self,
        candidates: Iterable[dict[str, Any]],
        query_window: tuple[int, int] | None = None,
    ) -> WindowFilterReport:
        report = WindowFilterReport()
        q_win = HalfOpenRepairWindow(query_window[0], query_window[1]) if query_window else None
        for cand in candidates:
            cid = str(cand["slot_id"]).strip().upper()
            bay_id = str(cand["bay_id"]).strip().upper()
            start_ts = int(cand["start_ts"])
            end_ts = int(cand["end_ts"])
            cand_win = HalfOpenRepairWindow(start_ts, end_ts)

            blocking_notices: list[str] = []
            if q_win is not None and not cand_win.overlaps(q_win):
                blocking_notices.append("OUTSIDE_QUERY_WINDOW")

            for stone in self.check_slot_conflicts(bay_id, cid, start_ts, end_ts):
                blocking_notices.append(stone.notice_id)

            gate_evidence = self._gate_evidence_for(bay_id, start_ts, end_ts)
            for ev in gate_evidence:
                token = ev.reason_token()
                if token not in blocking_notices:
                    blocking_notices.append(token)
            if gate_evidence:
                report.gate_evidence[cid] = gate_evidence
                if report.reason_code in ("", REASON_TYPHOON_BLOCKED):
                    report.reason_code = (
                        REASON_SHARED_GATE_BLOCKED
                        if any(not ev.direct for ev in gate_evidence)
                        else REASON_GATE_OVERHAUL_BLOCKED
                    )

            if blocking_notices:
                report.blocked[cid] = blocking_notices
                if not report.reason_code:
                    report.reason_code = REASON_TYPHOON_BLOCKED
            else:
                report.passed_ids.append(cid)
        return report

    def partition_timeline_load(
        self,
        intervals: Sequence[tuple[int, int]],
        probe_timestamps: Sequence[int],
    ) -> dict[int, int]:
        """按半开区间 [start, end) 统计每个时刻点落入的在修占用数，绝不在右端点重复计数。"""
        parsed = [HalfOpenRepairWindow(s, e) for s, e in intervals]
        counts: dict[int, int] = {}
        for ts in probe_timestamps:
            counts[ts] = sum(1 for win in parsed if win.contains_ts(ts))
        return counts
