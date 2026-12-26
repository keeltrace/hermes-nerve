"""t_4f68f461: verifier-unavailable fail-open on the completion path.

When the Jev/Reflex verifier is unreachable (e.g. OpenRouter HTTP 402
billing), ``verify_completion`` must fail open with a recorded caveat
instead of ESCALATE-locking terminal transitions. Deterministic FAIL and
missing-evidence refusals stay fail-closed; a live verifier's RETRY still
refuses.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from hermes_nerve.client import JevError
from hermes_nerve.work.models import EvidenceRecord, RunIdentity
from hermes_nerve.work.supervisor import CardSupervisor


class Accept:
    value = "ACCEPT"
    confidence = 1.0
    receipt_id = "local"


class _VerifierDown:
    def verify(self, **kwargs):
        raise JevError("Jev API returned HTTP 402 Insufficient credits")


class _Result:
    def __init__(self, value: str, receipt_id: str):
        self.value = value
        self.confidence = 1.0
        self.receipt_id = receipt_id
        self.usage = {}
        self.request_id = "stub"
        self.latency_ms = 0.0


class _VerifierUpPass:
    def verify(self, **kwargs):
        return _Result("PASS", "r-up")


class _VerifierUpRetry:
    def verify(self, **kwargs):
        return _Result("RETRY", "r-deny")


class VerifierFailOpenTests(unittest.TestCase):
    def _make(self, engine):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        sup = CardSupervisor(
            store_path=root / "work.db",
            mode="advisory",
            engine_factory=lambda: engine,
        )
        bound = sup.bind_contract(
            task_id="t",
            goal="finish safely",
            criteria=[
                {
                    "id": "DOD-01",
                    "description": "task is complete",
                    "estimated_tokens": 1000,
                }
            ],
            reserve_tokens=1000,
            preflight_result=Accept(),
        )
        ident = RunIdentity(
            "t", 1, bound["contract"]["contract_hash"], "claim", "worker"
        )
        sup.bind_run(ident)
        return sup, ident

    def _attach_evidence(self, sup, ident):
        sup.store.append_evidence(
            ident,
            EvidenceRecord(
                evidence_id="ev-1",
                task_id=ident.task_id,
                run_id=ident.run_id,
                contract_hash=ident.contract_hash,
                source="test",
                kind="command",
                criterion_id=None,
                sha256="0" * 64,
                preview="gates green",
            ),
        )

    def test_verifier_down_fails_open_with_recorded_caveat(self):
        sup, ident = self._make(_VerifierDown())
        self._attach_evidence(sup, ident)
        verdict = sup.verify_completion(ident, proposal={"summary": "done"})
        self.assertTrue(verdict.allow)
        self.assertEqual(verdict.value, "PASS")
        self.assertIn("fail-open", verdict.reason)
        self.assertIn("402", verdict.reason)
        self.assertEqual(verdict.receipt_id, "fail-open-verifier-unavailable")
        self.assertEqual(tuple(verdict.missing_criteria), ("DOD-01",))
        latest = sup.store.latest_contract_verdicts("t", ident.contract_hash)
        self.assertEqual(latest["DOD-01"]["state"], "VERIFIED_PASS")
        self.assertEqual(
            latest["DOD-01"]["receipt_id"], "fail-open-verifier-unavailable"
        )

    def test_verifier_up_pass_still_passes_without_caveat(self):
        sup, ident = self._make(_VerifierUpPass())
        self._attach_evidence(sup, ident)
        verdict = sup.verify_completion(ident, proposal={"summary": "done"})
        self.assertTrue(verdict.allow)
        self.assertNotIn("fail-open", verdict.reason)

    def test_verifier_up_retry_still_refuses(self):
        sup, ident = self._make(_VerifierUpRetry())
        self._attach_evidence(sup, ident)
        verdict = sup.verify_completion(ident, proposal={"summary": "done"})
        self.assertFalse(verdict.allow)
        self.assertEqual(verdict.value, "RETRY")

    def test_missing_evidence_stays_fail_closed(self):
        sup, ident = self._make(_VerifierDown())
        verdict = sup.verify_completion(ident, proposal={"summary": "done"})
        self.assertFalse(verdict.allow)
        self.assertEqual(verdict.value, "NEEDS_EVIDENCE")


if __name__ == "__main__":
    unittest.main()
