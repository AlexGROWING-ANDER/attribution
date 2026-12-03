"""Offline state, integrity and delivery checks for native Flux execution."""
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "stepwise"))
import run_case
import flux_execution as flux
import test_stepwise as fixtures


class FluxExecutionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.InputTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.loaded = self.fixture.load()
        self.out = self.fixture.path.parent / "flux"
        self.binding = {
            "manifest_path": str(self.fixture.path),
            "manifest_sha256": run_case.sha256(self.fixture.path),
            "runtime_manifest_sha256": run_case.sha256(ROOT / "RELEASE_MANIFEST.json"),
            "skill_manifest_sha256": run_case.sha256(ROOT / "stepwise/skills/v3/manifest.json"),
        }
        flux.prepare_case(self.loaded, self.out, self.binding)

    def checkpoint(self):
        helper = flux.load_helper(self.out / "workspace")
        index = flux.read_json(self.out / "workspace/input_index.json")
        helper.submit_checkpoint(index, {
            "schema": "case-checkpoint-plan-v1", "case_id": "synthetic",
            "basis": ["instruction"], "checkpoints": [{
                "id": "CP1", "type": "goal", "object": "fixture",
                "requirement": "Inspect synthetic fixture", "required": True,
                "depends_on": [], "acceptance": "Visible fixture observed",
                "evidence_expectation": ["screenshot"],
            }],
        })

    def test_staging_does_not_run_inference_or_count_delivery(self):
        session, loaded = flux.validate_session(self.out)
        receipt = flux.delivery_receipt(self.out, session, loaded)
        self.assertEqual(receipt["events"], [])
        self.assertEqual(receipt["producer"], "harness")
        self.assertEqual(receipt["confirmation_producer"], "flux_agent")
        self.assertEqual(flux.read_json(self.out / "status.json")["state"], "ready_for_flux")
        self.assertNotIn("model_provider", flux.read_json(self.out / "input_binding.json"))
        self.assertFalse((self.out / "pid.json").exists())

    def test_optional_oracle_is_staged_as_reference_not_evidence(self):
        entry = {
            "task_id": "synthetic::1", "intent": "Inspect synthetic fixture",
            "oracle_final": "Fixture inspected",
            "checkpoints": [{"id": "C1", "point": "inspect", "expected": "observed"}],
        }
        self.loaded[0]["oracle"] = {
            "schema": flux.engine.ORACLE_SCHEMA,
            "source": "/tmp/synthetic-oracle.json",
            "source_sha256": "0" * 64,
            "task_id": "synthetic::1",
            "entry_sha256": flux.engine.oracle_entry_sha256(entry),
            "entry": entry,
        }
        out = self.fixture.path.parent / "flux-oracle"
        flux.prepare_case(self.loaded, out, self.binding)
        index = flux.read_json(out / "workspace/input_index.json")
        self.assertEqual(index["oracle"]["path"], "oracle.json")
        self.assertEqual(index["oracle"]["task_id"], "synthetic::1")
        self.assertTrue((out / "workspace/oracle.json").is_file())
        self.assertTrue((out / "oracle_binding.json").is_file())
        session, loaded = flux.validate_session(out)
        self.assertEqual(flux.delivery_receipt(out, session, loaded)["events"], [])

    def test_staged_inventory_matches_the_bytes_delivered_in_the_workspace(self):
        workspace = self.out / "workspace"
        index = flux.read_json(workspace / "input_index.json")
        for entry in index["sources"]:
            target = workspace / entry["source"]
            self.assertTrue(target.is_file(), entry["source"])
            self.assertEqual(flux.sha(target), entry["sha256"], entry["source"])

    def test_retry_context_is_frozen_and_rendered_without_previous_prediction(self):
        out = self.fixture.path.parent / "retry-flux"
        context = {
            "schema": "flux-retry-context-v1", "case_id": "synthetic",
            "previous_attempt": "attempt_01", "previous_state": "invalid",
            "attempt_index": 2, "max_attempts": 3,
            "errors": ["Step assembly: Undelivered evidence source S0002"],
            "schema_errors": [], "validation_errors": [],
            "repair_hints": ["read and confirm the missing source"],
            "instructions": ["reanalyze from original evidence"],
        }
        flux.prepare_case(self.loaded, out, self.binding, context)
        binding = flux.read_json(out / "input_binding.json")
        self.assertEqual(binding["retry_of"], "attempt_01")
        self.assertEqual(binding["attempt_index"], 2)
        self.assertEqual(flux.read_json(out / "retry_context.json"), context)
        task = (out / "flux_task.md").read_text(encoding="utf-8")
        self.assertIn("自动重试上下文", task)
        self.assertIn("retry_context.json", task)
        self.assertIn("不要读取或复制", task)
        flux.validate_session(out)
        (out / "retry_context.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Retry context changed"):
            flux.validate_session(out)

    def test_read_is_gated_by_checkpoint(self):
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            flux.offer_delivery(self.out, "logs/page_001.txt")

    def test_offer_is_not_a_delivery_confirmation(self):
        self.checkpoint()
        offer = flux.offer_delivery(self.out, "logs/page_001.txt")
        self.assertIn("Synthetic module output", offer["text"])
        session, loaded = flux.validate_session(self.out)
        self.assertEqual(flux.delivery_receipt(self.out, session, loaded)["events"], [])

    def test_confirmation_requires_the_correct_native_tool(self):
        self.checkpoint()
        offer = flux.offer_delivery(self.out, "logs/page_001.txt")
        with self.assertRaisesRegex(ValueError, "confirmation differs"):
            flux.acknowledge_delivery(self.out, offer["ticket"], "view_image", "unit-test")
        flux.acknowledge_delivery(self.out, offer["ticket"], "exec_command", "unit-test-text-completion")
        session, loaded = flux.validate_session(self.out)
        event = flux.delivery_receipt(self.out, session, loaded)["events"][0]
        self.assertTrue(event["content_complete"])
        self.assertEqual(event["operation"], "read_text")

    def test_image_path_offer_does_not_count_as_viewed(self):
        self.checkpoint()
        source = next(e["source_id"] for e in self.loaded[0]["inventory"] if e["kind"] == "image")
        offer = flux.offer_delivery(self.out, source)
        self.assertEqual(Path(offer["path"]).read_bytes(), Path(self.loaded[0]["images"][0]["delivery_path"]).read_bytes())
        session, loaded = flux.validate_session(self.out)
        self.assertEqual(flux.delivery_receipt(self.out, session, loaded)["events"], [])
        with self.assertRaisesRegex(ValueError, "confirmation differs"):
            flux.acknowledge_delivery(self.out, offer["ticket"], "exec_command", "unit-test")

    def test_duplicate_confirmation_is_idempotent_and_bound(self):
        self.checkpoint()
        offer = flux.offer_delivery(self.out, "logs/page_001.txt")
        flux.acknowledge_delivery(self.out, offer["ticket"], "exec_command", "unit-test")
        self.assertTrue(flux.acknowledge_delivery(self.out, offer["ticket"], "exec_command", "unit-test")["preserved_existing"])
        with self.assertRaisesRegex(ValueError, "different completion"):
            flux.acknowledge_delivery(self.out, offer["ticket"], "exec_command", "other")

    def test_unregistered_resource_and_ticket_traversal_are_rejected(self):
        self.checkpoint()
        with self.assertRaisesRegex(ValueError, "registered"):
            flux.offer_delivery(self.out, "../../outside")
        with self.assertRaisesRegex(ValueError, "Invalid delivery ticket"):
            flux.acknowledge_delivery(self.out, "../../outside", "exec_command", "unit-test")

    def test_staged_input_tampering_is_rejected(self):
        (self.out / "workspace/logs/page_001.txt").write_text("altered", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Frozen Flux input changed"):
            flux.validate_session(self.out)

    def test_finalize_does_not_validate_an_unfinished_task(self):
        with patch.object(flux.engine, "finish", side_effect=AssertionError("must not validate")), \
                patch.object(flux, "write_reasoning_chain",
                             side_effect=AssertionError("must not capture a partial transcript")):
            self.assertEqual(flux.finalize_case(self.out)["state"], "ready_for_flux")
        self.assertFalse((self.out / "result.json").exists())

    def test_finalize_validates_against_the_staged_workspace(self):
        self.checkpoint()
        events = self.out / "workspace/io_events.jsonl"
        with events.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"mode": "check", "accepted": True}) + "\n")
        with patch.object(flux.engine, "assemble", return_value={}), \
                patch.object(flux.engine, "finish", return_value={"state": "validated"}) as finish:
            flux.finalize_case(self.out)
        self.assertEqual(finish.call_args.kwargs["evidence_root"], (self.out / "workspace").resolve())

    def test_assembly_failure_still_persists_the_attribution_result(self):
        self.checkpoint()
        events = self.out / "workspace/io_events.jsonl"
        with events.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"mode": "check", "accepted": True}) + "\n")
        (self.out / "workspace/global_summary.json").write_text(json.dumps({
            "outcome": {"decision": "fail", "completion": "partial",
                        "basis": "Synthetic failure", "evidence_ids": ["E01_1"]},
            "contamination": {"status": "not_observed", "evidence_ids": [],
                              "impact": "none", "provenance": "synthetic",
                              "reset_requirements": []},
            "preconditions": [],
            "error_candidates": [],
            "goals": [{"id": "CP1", "object": "fixture", "requirement": "Inspect fixture",
                       "status": "unsatisfied", "first_seen_step": 1,
                       "baseline_state": "Synthetic fixture present",
                       "this_attempt_actions": ["Inspect fixture"],
                       "evidence_ids": ["E01_1"]}],
            "attribution": {
                "initial": {"cause_id": "C1", "step": 1, "responsible_actor": "worker",
                            "stage": "verification",
                            "labels": {"l1": "framework", "l2": "worker",
                                       "l3": "no_goal_state_verification",
                                       "module": None, "function": None,
                                       "mechanism": None, "object": None},
                            "mapping_status": "exact",
                            "explanation": "Synthetic retained cause.",
                            "evidence_ids": ["E01_1"], "alternatives": []},
                "recovery": None, "primary_selection": "C1", "secondary_causes": [],
                "absence_reason": None, "recovery_independence": None,
            },
            "synthesis": {"summary": "Synthetic invalid result retained."},
            "recovery_opportunity": {"exists": "no", "step": None, "evidence_ids": [],
                                     "attempted": "not_applicable",
                                     "outcome": "not_applicable",
                                     "reason": "Synthetic fixture"},
            "template_gaps": [], "limitations": [],
        }), encoding="utf-8")
        with patch.object(flux.engine, "assemble", side_effect=ValueError("Undelivered evidence source")):
            status = flux.finalize_case(self.out)
        self.assertEqual(status["state"], "invalid")
        output = flux.read_json(self.out / "attribution_result.json")
        self.assertEqual(output["result_source"], "result")
        self.assertEqual(output["outcome"]["decision"], "fail")
        self.assertEqual(output["attribution"]["initial"]["labels"]["l3"], "no_goal_state_verification")
        self.assertFalse(output["validation_passed"])
        result = flux.read_json(self.out / "result.json")
        self.assertEqual(result["outcome"]["decision"], "fail")
        self.assertEqual(result["attribution"]["initial"]["labels"]["l1"], "framework")
        self.assertEqual(result["attribution"]["initial"]["labels"]["l2"], "worker")
        self.assertEqual(result["attribution"]["initial"]["labels"]["l3"], "no_goal_state_verification")
        provenance = flux.read_json(self.out / "result_provenance.json")
        self.assertFalse(provenance["validation_passed"])

    def test_new_entry_never_resolves_a_model_or_launches_a_model_process(self):
        args = ["run_case.py", "--manifest", str(self.fixture.path), "--case", "synthetic",
                "--out", str(self.fixture.path.parent / "second")]
        with patch.object(sys, "argv", args), patch("subprocess.Popen", side_effect=AssertionError("model process")):
            self.assertEqual(run_case.main(), 0)

    def test_flux_receipt_passes_the_unchanged_access_validator(self):
        self.checkpoint()
        session, loaded = flux.validate_session(self.out)
        for resource, item in session["resources"].items():
            offered = flux.offer_delivery(self.out, resource)
            tool = "view_image" if item["kind"] == "image" else "exec_command"
            flux.acknowledge_delivery(self.out, offered["ticket"], tool, "unit-test-completion")
        receipt = flux.delivery_receipt(self.out, session, loaded)
        path = self.out / "access_receipt.json"
        flux.atomic_json(path, receipt)
        images = [e["source"] for e in loaded[0]["inventory"] if e["kind"] == "image"]
        result = {"case": loaded[0]["identity"], "evidence": [], "coverage": {
            "screenshots_viewed": images, "screenshot_sources_available": images,
            "log_steps_read": [1], "available_steps": [1], "scan_complete": True,
        }}
        validator = flux.engine.validator(loaded[2])
        self.assertEqual(validator.validate_access_receipt(result, path, loaded[0]["evidence_root"]), [])
        receipt["producer"] = "unsupported-producer"
        flux.atomic_json(path, receipt)
        self.assertIn("access receipt producer/attempt mismatch",
                      validator.validate_access_receipt(result, path, loaded[0]["evidence_root"]))

    def test_local_preflight_validates_receipt_coverage_and_cleans_its_temp_file(self):
        import importlib.util
        workspace = self.out / "workspace"
        spec = importlib.util.spec_from_file_location(
            "flux_local_preflight", workspace / ".preflight/preflight.py"
        )
        preflight = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(preflight)
        index = flux.read_json(workspace / "input_index.json")
        seen = {}
        def validate(result, **kwargs):
            path = kwargs["access_receipt"]
            self.assertTrue(path.is_file())
            seen["receipt"] = json.loads(path.read_text(encoding="utf-8"))
            seen["path"] = path
            seen["evidence_root"] = kwargs["evidence_root"]
            return []
        with patch.object(preflight.assembler, "assemble", return_value={}), \
                patch.object(preflight.canonical_normalization, "normalize_prediction"), \
                patch.object(preflight.OutputProtocol, "compile",
                             return_value={"evidence": [], "error_candidates": [],
                                           "outcome": {}}), \
                patch.object(preflight.final_validator, "validate_result", side_effect=validate):
            preflight.strict_preflight(workspace, index)
        self.assertEqual(seen["receipt"]["producer"], "harness")
        self.assertEqual(seen["evidence_root"], workspace.resolve())
        self.assertFalse(seen["path"].exists())


if __name__ == "__main__":
    unittest.main()
