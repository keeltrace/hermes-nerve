"""Completion-verification scoping: kanban transitions only (plan #4180, D1-D3).

Pre-patch, ``_worker_completion_intent`` content-scanned every tool call's
serialized args for bare ``"kanban_complete"`` and friends, so any tool body
that merely MENTIONED completion machinery (write_file content, execute_code
code, kanban_comment bodies, ...) entered ``verify_completion``; a stale
run_binding then raised ``ValueError: stale run cannot mutate current
supervision state`` and surfaced as a "Nerve controller could not verify
completion" block (64 occurrences on 2026-12-06).

This file pins the post-fix contract:
(a) content mentions never trigger completion verification;
(b) a stale kanban_complete gets the dedicated self-terminating block and
    the stale-run guard still refuses the completion;
(c) a current kanban_complete still verifies through the controller;
(d) execute_code that INVOKES completion machinery is authority-blocked;
(e) execute_code that merely mentions the tool name passes.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_nerve.work import hooks, runtime
from hermes_nerve.work.models import CompletionVerdict, RunIdentity
from hermes_nerve.work.supervisor import CardSupervisor


class Accept:
    value = "ACCEPT"
    confidence = 1.0
    receipt_id = "local"


def _deny_spy(calls):
    def spy(identity, proposal=None, **kwargs):
        calls.append((identity, proposal))
        return CompletionVerdict(
            allow=False,
            value="RETRY",
            confidence=1.0,
            reason="spy: verify_completion must not run for this call",
        )

    return spy


class CompletionScopingTests(unittest.TestCase):
    def setUp(self):
        runtime.set_tool_dispatcher(None)
        runtime.set_supervisor_for_tests(None, enabled_value=False)
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        runtime.configure(
            enabled=True, mode="advisory", store_path=str(root / "work.db")
        )
        self.sup = CardSupervisor(store_path=root / "work.db", mode="advisory")
        bound = self.sup.bind_contract(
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
        self.ident = RunIdentity(
            "t", 1, bound["contract"]["contract_hash"], "claim", "worker"
        )
        self.sup.bind_run(self.ident)
        runtime.set_supervisor_for_tests(self.sup, enabled_value=True)
        self.dispatcher_calls: list[tuple[str, dict]] = []
        runtime.set_tool_dispatcher(
            lambda name, args: (
                self.dispatcher_calls.append((name, args))
                or {"ok": True, "status": "done"}
            )
        )
        self.env = {
            "HERMES_KANBAN_TASK": "t",
            "HERMES_KANBAN_TASK_ID": "t",
            "HERMES_KANBAN_RUN_ID": "1",
            "HERMES_KANBAN_CLAIM_LOCK": "claim",
            # Neutralize real-env claim/worker markers that would take
            # precedence over the fixture values under patch.dict(clear=False).
            "HERMES_KANBAN_CLAIM_IDENTITY": "",
            "HERMES_KANBAN_CLAIM_TOKEN": "",
            "HERMES_KANBAN_WORKER_ID": "worker",
            "HERMES_NERVE_DOD_HASH": self.ident.contract_hash,
            "HERMES_DELEGATED_CHILD_CONTEXT": "",
        }

    def tearDown(self):
        runtime.set_tool_dispatcher(None)
        runtime.set_supervisor_for_tests(None, enabled_value=False)
        self.tmp.cleanup()

    def _lifecycle_state(self):
        control = self.sup.control_for_run(self.ident) or {}
        return (control.get("payload") or {}).get("lifecycle_state")

    # (a) content mentions are ordinary work --------------------------------
    def test_content_mentions_never_trigger_completion_verification(self):
        cases = (
            (
                "write_file",
                {
                    "path": "notes.md",
                    "content": "remember to call kanban_complete at the end",
                },
            ),
            (
                "patch",
                {
                    "path": "notes.md",
                    "old_string": "kanban_complete",
                    "new_string": "kanban_complete_now",
                },
            ),
            (
                "skill_manage",
                {
                    "action": "create",
                    "name": "x",
                    "content": "finish with kanban_complete",
                },
            ),
            (
                "delegate_task",
                {"goal": "wrap up", "context": "the native tool is kanban_complete"},
            ),
            (
                "kanban_comment",
                {
                    "task_id": "t",
                    "body": "will call kanban_complete after verification",
                },
            ),
            (
                "kanban_block",
                {
                    "task_id": "t",
                    "reason": "blocked pending kanban_complete verification",
                },
            ),
            ("kanban_heartbeat", {"note": "next step: kanban_complete"}),
        )
        for name, args in cases:
            with self.subTest(tool=name):
                calls: list = []
                with (
                    patch.object(
                        self.sup, "verify_completion", side_effect=_deny_spy(calls)
                    ),
                    patch.dict(os.environ, self.env, clear=False),
                ):
                    response = hooks.pre_tool_call(
                        name, args, task_id="t", session_id="s"
                    )
                self.assertEqual(
                    calls,
                    [],
                    f"{name}: completion verification ran for a content mention",
                )
                self.assertIsNone(response, f"{name}: hook blocked a content mention")

    # (b) stale run: dedicated block, guard survives -------------------------
    def test_stale_kanban_complete_gets_dedicated_block_and_guard_survives(self):
        stale = RunIdentity("t", 2, self.ident.contract_hash, "claim-2", "worker-2")
        self.sup.bind_run(stale)  # dispatcher re-claim moves the binding off run 1
        with patch.dict(os.environ, self.env, clear=False):
            response = hooks.pre_tool_call(
                "kanban_complete", {"summary": "done"}, task_id="t", session_id="s"
            )
        self.assertIsInstance(response, dict)
        self.assertEqual(response.get("action"), "block")
        self.assertEqual(response.get("rule_key"), "jev:work-completion-stale-run")
        message = str(response.get("message") or "")
        self.assertNotIn("could not verify completion", message)
        with sqlite3.connect(str(self.sup.store.path)) as con:
            rows = con.execute(
                "SELECT payload_json FROM supervision_diagnostics "
                "WHERE task_id='t' AND run_id=1 AND kind='completion_stale_run_blocked'"
            ).fetchall()
        self.assertEqual(
            len(rows), 1, "completion_stale_run_blocked diagnostic missing"
        )
        # The stale-run guard survives: nothing was verified, armed, or completed.
        control = self.sup.control_for_run(self.ident) or {}
        self.assertNotEqual(control.get("control"), "COMPLETE_READY")
        self.assertIsNone(self._lifecycle_state())
        self.assertEqual(self.dispatcher_calls, [])

    # (c) current run: verification still runs -------------------------------
    def test_current_kanban_complete_still_verifies_through_controller(self):
        calls: list = []
        verdict = CompletionVerdict(
            allow=True,
            value="PASS",
            confidence=1.0,
            reason="verified",
            receipt_id="deterministic",
        )
        with (
            patch.object(
                self.sup,
                "verify_completion",
                side_effect=lambda identity, proposal=None, **kw: (
                    calls.append(identity) or verdict
                ),
            ),
            patch.dict(os.environ, self.env, clear=False),
        ):
            response = hooks.pre_tool_call(
                "kanban_complete", {"summary": "done"}, task_id="t", session_id="s"
            )
        self.assertEqual(
            len(calls), 1, "completion verification must still run for the native tool"
        )
        self.assertIsInstance(response, dict)
        self.assertEqual(response.get("rule_key"), "jev:work-controller-completion")
        self.assertEqual(
            [name for name, _ in self.dispatcher_calls], ["kanban_complete"]
        )
        self.assertEqual(self._lifecycle_state(), "COMPLETED")

    # (d) execute_code invoking completion machinery: authority block ---------
    def test_execute_code_invoking_completion_machinery_is_authority_blocked(self):
        calls: list = []
        args = {
            "code": "from hermes_nerve.work.kanban_adapter import complete_task\ncomplete_task()\n"
        }
        with (
            patch.object(self.sup, "verify_completion", side_effect=_deny_spy(calls)),
            patch.dict(os.environ, self.env, clear=False),
        ):
            response = hooks.pre_tool_call(
                "execute_code", args, task_id="t", session_id="s"
            )
        self.assertEqual(
            calls, [], "authority block must precede completion verification"
        )
        self.assertIsInstance(response, dict)
        self.assertEqual(response.get("action"), "block")
        self.assertEqual(response.get("rule_key"), "jev:work-kanban-authority")
        self.assertIn("kanban_complete", str(response.get("message") or ""))

    # (e) execute_code mentioning the tool name: passes -----------------------
    def test_execute_code_mentioning_tool_name_passes(self):
        calls: list = []
        args = {
            "code": "# note: the native completion tool is kanban_complete\nprint('working')\n"
        }
        with (
            patch.object(self.sup, "verify_completion", side_effect=_deny_spy(calls)),
            patch.dict(os.environ, self.env, clear=False),
        ):
            response = hooks.pre_tool_call(
                "execute_code", args, task_id="t", session_id="s"
            )
        self.assertEqual(calls, [])
        self.assertIsNone(response)


if __name__ == "__main__":
    unittest.main()
