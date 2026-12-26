"""t_a9218ac7: budget-forecast decoupling from Jev availability.

Root cause (observed on t_b90e983d runs 4915-4919): when the forecast
provider is unreachable (OpenRouter HTTP 402 billing outage), the budget
watchdog fabricated a MAYBE forecast, which routed the run straight to
ORCH_REVIEW — verifier unavailability became a reclaim reason.

Ruling: a forecast-provider outage must degrade to a recorded neutral
caveat (value UNAVAILABLE), never to a fabricated judgment. The
deterministic economic fences in evaluate() (emergency spend, extension
exhaustion, runaway loop) are Jev-independent and stay in force.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from hermes_nerve.work import hooks, runtime
from hermes_nerve.work.models import RunIdentity, utc_now
from hermes_nerve.work.nerve import budget_criterion, evaluate


class Accept:
    value = "ACCEPT"
    confidence = 1.0

    def get(self, key):
        return self.value if key == "value" else self.confidence


class _ForecastDown:
    """Provider unreachable: every forecast call fails like the Jev 402 outage."""

    def assess(self, **kwargs):
        from hermes_nerve.client import JevError

        raise JevError("Jev API returned HTTP 402 Insufficient credits")


def _bound(tmp: str, *, target: int = 1_000_000):
    runtime.configure(
        enabled=True,
        mode="advisory",
        store_path=str(Path(tmp) / "work.db"),
        provider_decisions_enabled=False,
        nerve_observer_enabled=True,
        nerve_auto_kill=False,
        nerve_watch_fraction=0.65,
        nerve_forecast_fraction=0.80,
        nerve_extension_fraction=0.25,
        nerve_extension_min_confidence=0.60,
        nerve_no_handoff_fraction=0.90,
        nerve_replan_fraction=0.90,
        nerve_hard_budget_multiplier=1.75,
        nerve_min_calls_before_kill=12,
    )
    sup = runtime.supervisor()
    bound = sup.bind_contract(
        task_id="t",
        goal="ship",
        criteria=[
            {
                "id": "DOD-01",
                "description": "manual criterion",
                "estimated_tokens": target,
            },
            budget_criterion(target),
        ],
        reserve_tokens=0,
        preflight_result=Accept(),
    )
    ident = RunIdentity("t", 1, bound["contract"]["contract_hash"], "claim", "worker")
    sup.bind_run(ident)
    workspace = Path(tmp) / "repo"
    workspace.mkdir()
    sup.store.save_run_context(
        ident,
        workspace_path=str(workspace),
        base_revision="",
        session_id="s",
        bound_at="now",
    )
    return sup, ident


def _env(ident: RunIdentity):
    return {
        "HERMES_KANBAN_TASK": ident.task_id,
        "HERMES_KANBAN_TASK_ID": ident.task_id,
        "HERMES_KANBAN_RUN_ID": str(ident.run_id),
        "HERMES_KANBAN_CLAIM_LOCK": ident.claim_identity,
        "HERMES_KANBAN_WORKER_ID": ident.worker_id or "worker",
        "HERMES_NERVE_DOD_HASH": ident.contract_hash,
    }


def test_forecast_provider_down_degrades_neutral_not_orch_review():
    with tempfile.TemporaryDirectory() as td:
        sup, ident = _bound(td)
        sup.engine_factory = lambda: _ForecastDown()
        calls = []
        runtime.set_tool_dispatcher(
            lambda name, args: (
                calls.append((name, args)) or '{"ok": true, "status": "review"}'
            )
        )
        try:
            with patch.dict(os.environ, _env(ident), clear=False):
                # Cross the 80% forecast fraction with the provider down.
                hooks.post_api_request(
                    task_id="t",
                    session_id="s",
                    api_request_id="api-forecast-down",
                    usage={"input_tokens": 810_000, "output_tokens": 0},
                )
            # The outage must not dispatch review/block/kill — no reclaim.
            assert calls == [], f"provider outage must not dispatch: {calls}"
            # The outage is recorded as a neutral caveat.
            fc = sup.store.latest_diagnostic(
                task_id="t", run_id=1, kind="nerve_budget_forecast"
            )
            payload = fc["payload"] or {}
            assert payload.get("value") == "UNAVAILABLE"
            assert payload.get("provider_unavailable") is True
            assert "402" in str(payload.get("reason"))
            # No extension granted off the back of the outage.
            assert (
                sup.store.latest_diagnostic(
                    task_id="t", run_id=1, kind="nerve_budget_extension"
                )
                is None
            )
            # The persisted caveat stays neutral on later evaluations.
            d = evaluate(sup, ident, cfg=runtime.settings())
            assert d.level != "ORCH_REVIEW"
            assert d.requires_orchestrator_review is False
            assert d.should_kill is False
        finally:
            runtime.set_tool_dispatcher(None)


def test_legacy_fabricated_maybe_row_cannot_reclaim_on_resume():
    # Rows fabricated by the old code (value MAYBE + 'forecast unavailable'
    # reason, confidence 0.0) must be treated as unknown, not as a real MAYBE
    # verdict — t_b90e983d runs 4915-4919 shape.
    with tempfile.TemporaryDirectory() as td:
        sup, ident = _bound(td)
        sup.engine_factory = lambda: _ForecastDown()
        sup.store.add_diagnostic(
            task_id="t",
            run_id=1,
            kind="nerve_budget_forecast",
            payload={
                "value": "MAYBE",
                "confidence": 0.0,
                "reason": "forecast unavailable: JevError: Jev API returned HTTP 402 Insufficient credits",
                "created_at": utc_now(),
            },
            created_at=utc_now(),
        )
        with patch.dict(os.environ, _env(ident), clear=False):
            sup.record_api_usage(
                ident,
                api_request_id="a1",
                usage={"input_tokens": 810_000, "output_tokens": 0},
            )
            d = evaluate(sup, ident, cfg=runtime.settings())
        assert d.level != "ORCH_REVIEW"
        assert d.requires_orchestrator_review is False
        assert d.should_kill is False


def test_real_maybe_verdict_still_reclaims():
    # Safety floor: a REAL verifier MAYBE forecast (no outage marker) still
    # routes to orchestrator review — decoupling must not disarm the watchdog.
    with tempfile.TemporaryDirectory() as td:
        sup, ident = _bound(td)

        class _RealMaybe:
            def assess(self, **kwargs):
                return {"value": "MAYBE", "confidence": 0.7}

        sup.engine_factory = lambda: _RealMaybe()
        calls = []
        runtime.set_tool_dispatcher(
            lambda name, args: (
                calls.append((name, args)) or '{"ok": true, "status": "review"}'
            )
        )
        try:
            with patch.dict(os.environ, _env(ident), clear=False):
                hooks.post_api_request(
                    task_id="t",
                    session_id="s",
                    api_request_id="api-real-maybe",
                    usage={"input_tokens": 810_000, "output_tokens": 0},
                )
            assert calls and calls[-1][0] == "kanban_request_review"
            assert all(name != "kanban_block" for name, _ in calls)
        finally:
            runtime.set_tool_dispatcher(None)


def test_economic_fence_still_fires_with_provider_down():
    # Deterministic safety floor: the emergency spend fence is
    # Jev-independent arithmetic and must still return authority to the
    # orchestrator with the provider down (11 x 170k = 1.87x >= 1.75x).
    with tempfile.TemporaryDirectory() as td:
        sup, ident = _bound(td)
        sup.engine_factory = lambda: _ForecastDown()
        for i in range(11):
            sup.record_api_usage(
                ident,
                api_request_id=f"a{i}",
                usage={"input_tokens": 170_000, "output_tokens": 0},
            )
        with patch.dict(os.environ, _env(ident), clear=False):
            d = evaluate(sup, ident, cfg=runtime.settings())
        assert d.level == "ORCH_REVIEW"
        assert d.requires_orchestrator_review is True
        assert d.should_kill is False


if __name__ == "__main__":
    raise SystemExit(0)
