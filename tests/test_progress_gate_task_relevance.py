"""Regression for the 2026-12-30 progress-gate false block.

A kanban worker edited real files inside its task workspace while
requested_paths() extracted measurement tokens ("14.8s", "10.9s") from
prose instead of file targets. The completion gate then reported
"no task-relevant mutation was attempted" (relevant_mutation_attempts=0
despite 13 mutation attempts) and blocked the worker's turn repeatedly.

Fix: measurement tokens are not requested paths, and mutations inside the
task's own kanban workspace count as task-relevant.
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes_nerve import nervous
from hermes_nerve.progress_integrity import (
    changed_paths_relevant,
    mutation_is_relevant,
    requested_paths,
)

try:
    from tests.test_nervous import ScriptedEngine
except ModuleNotFoundError:  # `unittest discover -s tests` imports top-level module names
    from test_nervous import ScriptedEngine


class RequestedPathsMeasurementTokenTests(unittest.TestCase):
    def test_measurement_tokens_are_not_requested_paths(self):
        msg = (
            "Fix the report. Build took 14.8s, deploy 10.9s.\n"
            "Rewrite docs/guide.md local-first.\n"
        )
        paths = requested_paths(msg)
        self.assertNotIn("14.8s", paths)
        self.assertNotIn("10.9s", paths)
        self.assertIn("docs/guide.md", paths)

    def test_file_like_tokens_survive_the_filter(self):
        paths = requested_paths("Update 2fa.txt, v2.py and 2024-report.md now")
        self.assertIn("2fa.txt", paths)
        self.assertIn("v2.py", paths)
        self.assertIn("2024-report.md", paths)


class WorkspaceRelevanceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = str(Path(self._tmp.name) / "workspaces" / "t_abc123")
        Path(self.ws).mkdir(parents=True)
        (Path(self.ws) / "report.md").write_text("x", encoding="utf-8")
        self.addCleanup(self._tmp.cleanup)

    def test_workspace_mutation_is_relevant_despite_garbage_requested(self):
        target = str(Path(self.ws) / "report.md")
        self.assertTrue(mutation_is_relevant(
            "write_file", {"path": target, "content": "y"},
            ("14.8s", ".kube/cluster.kubeconfig"), workspace=self.ws))

    def test_mutation_outside_workspace_still_needs_a_requested_match(self):
        self.assertFalse(mutation_is_relevant(
            "write_file", {"path": "/var/tmp/elsewhere/report.md", "content": "y"},
            (".kube/cluster.kubeconfig",), workspace=self.ws))

    def test_changed_paths_in_workspace_are_relevant(self):
        target = str(Path(self.ws) / "report.md")
        self.assertTrue(changed_paths_relevant([target], ("14.8s",), workspace=self.ws))
        self.assertFalse(
            changed_paths_relevant(["/var/tmp/elsewhere/report.md"], ("14.8s",), workspace=self.ws))

    def test_without_workspace_behavior_is_unchanged(self):
        self.assertFalse(mutation_is_relevant(
            "write_file", {"path": "/var/tmp/elsewhere/report.md", "content": "y"},
            (".kube/cluster.kubeconfig",)))


class CompletionGateWorkspaceTests(unittest.TestCase):
    def _system(self, td):
        env = patch.dict(os.environ, {
            "HERMES_NERVE_NERVOUS_EVENTS": str(Path(td) / "n.jsonl"),
        }, clear=False)
        env.start()
        self.addCleanup(env.stop)
        system = nervous.NervousSystem(engine_factory=ScriptedEngine)
        system.configure(enabled=True, admission_enabled=False, mode="correct_next")
        return system

    def test_workspace_edits_with_garbage_requested_paths_do_not_block(self):
        with tempfile.TemporaryDirectory() as td:
            ws = str(Path(td) / "workspaces" / "t_abc")
            Path(ws).mkdir(parents=True)
            report = str(Path(ws) / "deliverable.md")
            Path(report).write_text("x", encoding="utf-8")
            with patch.dict(os.environ, {"HERMES_KANBAN_WORKSPACE": ws}, clear=False):
                system = self._system(td)
                system.start_turn(
                    user_message="Fix the deliverable. Measurements: 14.8s, 10.9s.",
                    session_id="s1", turn_id="t1",
                )
                system.observe_tool_call(
                    tool_name="write_file", args={"path": report, "content": "y"},
                    status="ok", turn_id="t1", session_id="s1",
                )
                out = system.completion_gate(
                    turn_id="t1", coding=True, changed_paths=[report])
            self.assertIsNone(out)


if __name__ == "__main__":
    unittest.main()
