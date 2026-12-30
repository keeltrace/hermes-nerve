"""Regression: stale supervision rows after a task disappears from the board.

2026-12-30 incident: a kanban task moved to another run and completed,
but the original worker profile's supervision store kept its
run_bindings/active_contracts/run_context rows. The lingering session
kept emitting autobind_task_missing diagnostics and challenge_stale
events long after completion; only manual row deletion stopped it.

Fix: after a second consecutive miss of the canonical task, the live
rows are released (contracts/evidence/events stay for audit) and a
single autobind_stale_state_released diagnostic is recorded.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_nerve.work import autobind, runtime
from hermes_nerve.work.autobind import _LocalAccept, ensure_kanban_binding
from hermes_nerve.work.models import RunIdentity

KEYS = ("HERMES_KANBAN_TASK_ID", "HERMES_KANBAN_TASK")


class AutobindStaleReleaseTests(unittest.TestCase):
    def _sup(self, td):
        runtime.configure(
            enabled=True,
            store_path=str(Path(td) / "work.db"),
            provider_decisions_enabled=False,
        )
        return runtime.supervisor()

    def _bind_live_rows(self, sup, tid="t_stale"):
        criteria, reserve = autobind.build_criteria(
            "## Acceptance Criteria\n- first criterion\n- second criterion\n",
            total_budget=100000,
        )
        out = sup.bind_contract(
            task_id=tid, goal="stale task", criteria=criteria,
            reserve_tokens=reserve, actor="orchestrator",
            preflight_result=_LocalAccept(),
        )
        self.assertTrue(out.get("accepted"))
        active = sup.active_contract(tid)
        self.assertIsNotNone(active)
        ident = RunIdentity(tid, 641, active.contract_hash, "claim-1", "worker-a")
        sup.bind_run(ident)
        self.assertIsNotNone(sup.store.current_identity(tid))
        sup.store.save_run_context(
            ident, workspace_path="", base_revision="",
            session_id="s-fixture", bound_at="2026-12-30T08:27:45+00:00",
        )

    def _clean_env(self):
        return {k: v for k, v in os.environ.items() if k not in KEYS}

    def test_second_consecutive_miss_releases_live_rows(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            self._bind_live_rows(sup)
            autobind._MISSING_TASK_HITS.clear()
            self.addCleanup(autobind._MISSING_TASK_HITS.clear)
            with patch.dict(os.environ, self._clean_env(), clear=True), \
                    patch.object(autobind, "_load_canonical_task", return_value=None):
                ensure_kanban_binding(sup, task_id="t_stale", session_id="s1")
                # First miss: diagnostic only; live rows must survive.
                self.assertIsNotNone(sup.store.current_identity("t_stale"))
                ensure_kanban_binding(sup, task_id="t_stale", session_id="s1")
                # Second miss: live rows released.
                self.assertIsNone(sup.store.current_identity("t_stale"))
            with sup.store.read() as con:
                for table in ("run_bindings", "active_contracts", "run_context"):
                    n = con.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE task_id=?", ("t_stale",)
                    ).fetchone()[0]
                    self.assertEqual(n, 0, f"{table} must be empty after release")
                contracts = con.execute(
                    "SELECT COUNT(*) FROM contracts WHERE task_id=?", ("t_stale",)
                ).fetchone()[0]
                kinds = [r["kind"] for r in con.execute(
                    "SELECT kind FROM supervision_diagnostics WHERE task_id=?", ("t_stale",)
                ).fetchall()]
            self.assertGreaterEqual(contracts, 1)  # audit trail kept
            self.assertIn("autobind_task_missing", kinds)
            self.assertIn("autobind_stale_state_released", kinds)

    def test_misses_stay_quiet_after_release(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            self._bind_live_rows(sup)
            autobind._MISSING_TASK_HITS.clear()
            self.addCleanup(autobind._MISSING_TASK_HITS.clear)
            with patch.dict(os.environ, self._clean_env(), clear=True), \
                    patch.object(autobind, "_load_canonical_task", return_value=None):
                ensure_kanban_binding(sup, task_id="t_stale", session_id="s1")
                ensure_kanban_binding(sup, task_id="t_stale", session_id="s1")  # release
                with sup.store.read() as con:
                    before = con.execute(
                        "SELECT COUNT(*) FROM supervision_diagnostics"
                        " WHERE task_id=? AND kind='autobind_task_missing'",
                        ("t_stale",)).fetchone()[0]
                ensure_kanban_binding(sup, task_id="t_stale", session_id="s1")
                ensure_kanban_binding(sup, task_id="t_stale", session_id="s1")
                with sup.store.read() as con:
                    after = con.execute(
                        "SELECT COUNT(*) FROM supervision_diagnostics"
                        " WHERE task_id=? AND kind='autobind_task_missing'",
                        ("t_stale",)).fetchone()[0]
            self.assertEqual(before, 1)
            self.assertEqual(after, before)  # no diagnostic flood after release

    def test_single_miss_keeps_live_rows(self):
        with tempfile.TemporaryDirectory() as td:
            sup = self._sup(td)
            self._bind_live_rows(sup)
            autobind._MISSING_TASK_HITS.clear()
            self.addCleanup(autobind._MISSING_TASK_HITS.clear)
            with patch.dict(os.environ, self._clean_env(), clear=True), \
                    patch.object(autobind, "_load_canonical_task", return_value=None):
                ensure_kanban_binding(sup, task_id="t_stale", session_id="s1")
            self.assertIsNotNone(sup.store.current_identity("t_stale"))


if __name__ == "__main__":
    unittest.main()
