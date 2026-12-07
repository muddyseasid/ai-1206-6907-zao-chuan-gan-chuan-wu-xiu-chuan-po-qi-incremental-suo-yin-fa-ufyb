from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.request

from drydock_bay_index.api_gateway import DrydockAPIServer
from drydock_bay_index.dispatcher import DrydockDispatcher


GATE_RULE_UPDATE_PAYLOAD = {
    "operator": "gate-rule-engineer",
    "gate_topology": [
        {"gate_id": "GATE-D1", "gate_name": "1号坞门", "bay_ids": ["DOCK-1A"]},
        {"gate_id": "GATE-D1B-NEW", "gate_name": "1B独立门", "bay_ids": ["DOCK-1B"]},
        {"gate_id": "GATE-D2", "gate_name": "2号坞共用门", "bay_ids": ["DOCK-2A", "DOCK-2B"]},
        {"gate_id": "GATE-D3", "gate_name": "3号坞共用门", "bay_ids": ["DOCK-3A", "DOCK-3B"]},
    ],
}


class TestSharedGateEndToEnd(unittest.TestCase):
    def _dispatcher(self, td: str) -> DrydockDispatcher:
        return DrydockDispatcher(
            db_path=Path(td) / "gate.sqlite",
            ledger_path=Path(td) / "gate_ledger.json",
        )

    def test_shared_gate_overhaul_blocks_sibling_and_basis_is_emitted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            disp = self._dispatcher(td)
            try:
                disp.run_demo()
                query = {
                    "query_id": "Q-GATE-E2E",
                    "vessel_length_m": 200.0,
                    "vessel_beam_m": 32.0,
                    "draft_m": 8.0,
                    "keel_load_tpm": 110.0,
                    "required_crane_t": 120.0,
                    "required_shore_kv": 3.3,
                    "coating_humidity_limit": 70.0,
                    "tugs_needed": 2,
                    "desired_start_ts": 1765100000,
                    "desired_end_ts": 1765160000,
                    "work_tags": [],
                    "top_k": 10,
                }
                # 应用一张落在 DOCK-2B 的共用门检修单（样本中 REV-GATE-ADJACENT 已覆盖 GATE-D2）
                before = disp.search_and_rank(query, include_blocked=True)
                blocked = before["recall"]["blocked_slots"]
                # DOCK-2A 与 DOCK-2B 共用 GATE-D2，两者都应被封
                self.assertIn("SLOT-2B-W49", blocked)
                self.assertIn("SLOT-2A-W49", blocked)
                tokens = blocked["SLOT-2A-W49"] + blocked["SLOT-2B-W49"]
                self.assertTrue(any("GATE_SHARED" in t or "GATE_DIRECT" in t for t in tokens))

                # 入榜候选均带可排依据
                for cand in before["recall"]["candidates"]:
                    if cand["eligible"]:
                        self.assertIn("CAPACITY_SATISFIED", cand["eligibility_basis"])
                        self.assertTrue(cand["gate_clearance_basis"]["clear"])
                        self.assertIsNotNone(cand["capacity_basis"])
            finally:
                disp.close()

    def test_batch_rollback_does_not_touch_other_batch_gate_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            disp = self._dispatcher(td)
            try:
                disp.run_demo()
                # 第二批：封 GATE-D1（影响 1A/1B）
                disp.apply_typhoon_revocation(
                    notices=[
                        {
                            "notice_id": "REV-GATE-D1-EXTRA",
                            "reason": "gate_overhaul",
                            "gate_id": "GATE-D1",
                            "bay_id": "DOCK-1A",
                            "start_ts": 1765100000,
                            "end_ts": 1765160000,
                        }
                    ],
                    batch_id="BATCH-GATE-D1-EXTRA",
                )
                query = {
                    "query_id": "Q-ISOLATION",
                    "vessel_length_m": 200.0,
                    "vessel_beam_m": 32.0,
                    "draft_m": 8.0,
                    "keel_load_tpm": 110.0,
                    "required_crane_t": 120.0,
                    "required_shore_kv": 3.3,
                    "coating_humidity_limit": 70.0,
                    "tugs_needed": 2,
                    "desired_start_ts": 1765100000,
                    "desired_end_ts": 1765160000,
                    "work_tags": [],
                    "top_k": 10,
                }
                blocked_before = disp.search_and_rank(query, include_blocked=True)["recall"]["blocked_slots"]
                self.assertIn("SLOT-1A-W49", blocked_before)
                self.assertIn("SLOT-1B-W49", blocked_before)
                self.assertIn("SLOT-2A-W49", blocked_before)

                # 撤回样本批次（含 GATE-D2 检修），不得误删 BATCH-GATE-D1-EXTRA 的 GATE-D1 封港
                ptr = disp.gen_controller.current_pointer()
                rb = disp.rollback_generation(
                    target_gen_id="gen-20261206-0002",
                    expected_version=int(ptr["version"]),
                    typhoon_batch_id="TYPHOON-MANGKHUT-REV-20261206",
                )
                self.assertTrue(rb["ok"])
                self.assertIn("REV-GATE-ADJACENT", rb["reverted_tombstones"])
                self.assertNotIn("REV-GATE-D1-EXTRA", rb["reverted_tombstones"])

                blocked_after = disp.search_and_rank(query, include_blocked=True)["recall"]["blocked_slots"]
                # GATE-D2 限制随批次撤回而解除
                self.assertNotIn("SLOT-2A-W49", blocked_after)
                self.assertNotIn("SLOT-2B-W49", blocked_after)
                # GATE-D1 另一批次限制仍然保留
                self.assertIn("SLOT-1A-W49", blocked_after)
                self.assertIn("SLOT-1B-W49", blocked_after)
                active_notices = [t.notice_id for t in disp.revoker.active_tombstones()]
                self.assertIn("REV-GATE-D1-EXTRA", active_notices)
            finally:
                disp.close()

    def test_gate_rule_update_invalidates_and_reopens_sibling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            disp = self._dispatcher(td)
            try:
                disp.run_demo()
                query = {
                    "query_id": "Q-RULE-UPDATE",
                    "vessel_length_m": 200.0,
                    "vessel_beam_m": 32.0,
                    "draft_m": 8.0,
                    "keel_load_tpm": 110.0,
                    "required_crane_t": 120.0,
                    "required_shore_kv": 3.3,
                    "coating_humidity_limit": 70.0,
                    "tugs_needed": 2,
                    "desired_start_ts": 1765100000,
                    "desired_end_ts": 1765160000,
                    "work_tags": [],
                    "top_k": 10,
                }
                # 先下一张 GATE-D1 检修单，建立 1A/1B 共用门封港
                disp.apply_typhoon_revocation(
                    notices=[
                        {
                            "notice_id": "REV-GATE-D1-RULE",
                            "reason": "gate_overhaul",
                            "gate_id": "GATE-D1",
                            "bay_id": "DOCK-1A",
                            "start_ts": 1765100000,
                            "end_ts": 1765160000,
                        }
                    ],
                    batch_id="BATCH-GATE-D1-RULE",
                )
                before = disp.search_and_rank(query, include_blocked=True)
                # 共用门规则下，1B 作为姊妹泊位被传播封港
                self.assertIn("SLOT-1B-W49", before["recall"]["blocked_slots"])
                self.assertIn("SLOT-1A-W49", before["recall"]["blocked_slots"])

                update = disp.update_gate_topology(GATE_RULE_UPDATE_PAYLOAD["gate_topology"])
                self.assertTrue(update["recall_cache_invalidated"])
                self.assertNotEqual(update["previous_rule_fingerprint"], update["rule_fingerprint"])

                after = disp.search_and_rank(query, include_blocked=True)
                # DOCK-1B 改为独立门，GATE-D1 检修不再传播，1B 恢复可排（其自身窗内无其它封港）
                self.assertNotIn("SLOT-1B-W49", after["recall"]["blocked_slots"])
                # 直接检修的 1A 仍被封
                self.assertIn("SLOT-1A-W49", after["recall"]["blocked_slots"])
                self.assertFalse(after["recall"]["cache_hit"])
            finally:
                disp.close()

    def test_gate_topology_update_http_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            disp = self._dispatcher(td)
            server = DrydockAPIServer(("127.0.0.1", 0), disp)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/gate-topology/update",
                    data=json.dumps(GATE_RULE_UPDATE_PAYLOAD).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertEqual(body["gate_count"], 4)
                self.assertTrue(body["recall_cache_invalidated"])

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                    routes = json.loads(resp.read().decode("utf-8"))
                paths = {r["path"] for r in routes["routes"]}
                self.assertIn("/api/v1/gate-topology/update", paths)
            finally:
                server.shutdown()
                server.server_close()
                disp.close()


if __name__ == "__main__":
    unittest.main()
