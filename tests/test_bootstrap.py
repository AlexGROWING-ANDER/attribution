"""Offline tests for the two-path attribution bootstrap layer."""
from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]


def load_bootstrap():
    spec = importlib.util.spec_from_file_location(
        "test_bootstrap_module", ROOT / "data/bootstrap_attribution.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bootstrap = load_bootstrap()
        self.adapters = self.bootstrap.load_adapter_config()

    def tearDown(self):
        self.temp.cleanup()

    def package(self, group: str, package: str, cases: str, annotation: str,
                *, write_annotation: bool = True) -> Path:
        root = self.root / "benchmark" / group / package
        (root / cases / "case_001").mkdir(parents=True)
        (root / cases / "case_002").mkdir(parents=True)
        if write_annotation:
            annotation_path = root / annotation
            annotation_path.parent.mkdir(parents=True, exist_ok=True)
            annotation_path.write_text("{}", encoding="utf-8")
        return root

    def test_detects_layouts_without_annotation_files(self):
        packages = [
            ("Agent_S2", "gpt5.6-sol", "cases/agents",
             "annotations/Agent-S2_完整标注.json", "agent_s2"),
            ("Mobile_Agent_v3", "gpt5.6", "cases/converted_121cases",
             "annotations/mobileagent_121/映射表.csv", "mobile_agent_v3"),
            ("uipath", "gpt5.6", "cases/unipath_130",
             "annotations/UniPath_完整标注.json", "uipath"),
        ]
        for group, package, cases, annotation, framework in packages:
            with self.subTest(framework=framework):
                actual = self.package(
                    group, package, cases, annotation, write_annotation=False,
                )
                layout = self.bootstrap.detect_layout(actual / cases, self.adapters)
                self.assertEqual(layout["framework"], framework)
                self.assertFalse(Path(layout["annotation"]).exists())

    def test_detects_registered_layout_from_cases_and_dataset_root(self):
        mobile = self.package(
            "mobile_Agent_v3", "gpt5.6", "cases/converted_121cases",
            "annotations/mobileagent_121/映射表.csv",
        )
        cases_root = mobile / "cases/converted_121cases"
        direct = self.bootstrap.detect_layout(cases_root, self.adapters)
        self.assertEqual(direct["framework"], "mobile_agent_v3")
        self.assertEqual(direct["case_directories"], 2)

        dataset_base = self.root / "benchmark"
        parent = self.bootstrap.detect_layout(dataset_base, self.adapters)
        self.assertEqual(parent["framework"], "mobile_agent_v3")
        self.assertEqual(Path(parent["dataset_base"]), dataset_base.resolve())

    def test_detects_agent_and_uipath_layouts(self):
        agent = self.package(
            "agent_s2", "gpt5.6-sol", "cases/agents",
            "annotations/Agent-S2_完整标注.json",
        )
        uipath = self.package(
            "ui_path", "gpt5.6", "cases/unipath_130",
            "annotations/UniPath_完整标注.json",
        )
        self.assertEqual(
            self.bootstrap.detect_layout(agent / "cases/agents", self.adapters)["framework"],
            "agent_s2",
        )
        self.assertEqual(
            self.bootstrap.detect_layout(uipath / "cases/unipath_130", self.adapters)["framework"],
            "uipath",
        )

    def test_unknown_and_ambiguous_layouts_are_rejected(self):
        unknown = self.root / "unknown/cases"
        unknown.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "No supported dataset layout"):
            self.bootstrap.detect_layout(unknown, self.adapters)

        self.package("mobile_Agent_v3", "gpt5.6", "cases/converted_121cases", "annotations/mobileagent_121/映射表.csv")
        self.package("ui_path", "gpt5.6", "cases/unipath_130", "annotations/UniPath_完整标注.json")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.bootstrap.detect_layout(self.root / "benchmark", self.adapters)

    def test_detects_agent_s4_package_by_manifest_with_any_name(self):
        root = self.root / "benchmark" / "anything" / "renamed_agent_s4_package"
        attempt = root / "cases" / "001" / "attempt_1"
        attempt.mkdir(parents=True)
        (root / "manifest.json").write_text(json.dumps({
            "schema_version": 1, "framework": "agent_s4", "cases": [],
        }), encoding="utf-8")
        layout = self.bootstrap.detect_layout(
            root / "cases", self.adapters, framework="agent_s4",
        )
        self.assertEqual(layout["framework"], "agent_s4")
        self.assertEqual(Path(layout["package_root"]), root.resolve())
        self.assertEqual(layout["case_directories"], 1)
        self.assertEqual(layout["attribution_mode"], "multi_cause")

    def test_detects_osworld_attempt_layout_without_annotations(self):
        package = (
            self.root / "benchmark/OSWorld1.0/Mobile_Agent_v3/qwen3.7-plus"
        )
        for app, task in (("chrome", "030eeff7-b492-4218-b312-701ec99ee0cc"),
                          ("os", "37887e8c-da15-4192-923c-08fa390a176d")):
            (package / "cases" / app / task / "attempt_1").mkdir(parents=True)
        layout = self.bootstrap.detect_layout(package / "cases", self.adapters)
        self.assertEqual(layout["adapter"], "osworld_qwen37_mobile")
        self.assertEqual(layout["framework"], "mobile_agent_v3")
        self.assertEqual(layout["builder"], "osworld_mobile")
        self.assertEqual(layout["case_directories"], 2)
        self.assertIsNone(layout["annotation"])

    def test_osworld_builder_mirrors_only_selected_attempts(self):
        base = self.root / "benchmark/OSWorld1.0"
        package = base / "Mobile_Agent_v3/qwen3.7-plus"
        cases_root = package / "cases"

        def attempt(app: str, task: str) -> Path:
            root = cases_root / app / task / "attempt_1"
            (root / "raw/images").mkdir(parents=True)
            (root / "raw/modules/step_001").mkdir(parents=True)
            (root / "raw/modules/step_002").mkdir(parents=True)
            for name, color in (("a", "red"), ("b", "green"), ("c", "blue")):
                Image.new("RGB", (8, 6), color).save(root / f"raw/images/{name}.png")
            relative = f"{app}/{task}"
            (root / "instruction.json").write_text(json.dumps({
                "task_id": relative, "instruction": "Do the synthetic task",
            }), encoding="utf-8")
            def image(name: str, step: int | None, phase: str) -> dict:
                return {
                    "path": f"raw/images/{name}.png", "source": f"{name}.png",
                    "step": step, "phase": phase,
                }
            module_names = {
                1: ("manager", "operator", "grounding", "reflector"),
                2: ("manager", "operator"),
            }
            def modules(step: int) -> dict:
                return {
                    name: [{
                        "path": f"raw/modules/step_{step:03d}/{name}.json",
                        "source": f"step_{step}/{name}.json",
                    }]
                    for name in module_names[step]
                }
            (root / "step_index.json").write_text(json.dumps({
                "steps": [
                    {"step": 1, "modules": modules(1),
                     "images": [image("a", 1, "observation"),
                                image("b", 1, "after")]},
                    {"step": 2, "modules": modules(2),
                     "images": [image("a", 2, "observation")]},
                ],
                "other_images": [image("c", 0, "initial")],
            }), encoding="utf-8")
            for step, names in module_names.items():
                for name in names:
                    (root / f"raw/modules/step_{step:03d}/{name}.json").write_text(
                        json.dumps({"step": step, "module": name}), encoding="utf-8",
                    )
            for name in ("traj.jsonl", "action_events.jsonl", "module_events.jsonl",
                         "runtime_events.jsonl", "api_events.jsonl"):
                (root / name).write_text('{"synthetic": true}\n', encoding="utf-8")
            return root

        selected = attempt("chrome", "030eeff7-b492-4218-b312-701ec99ee0cc")
        other = attempt("os", "37887e8c-da15-4192-923c-08fa390a176d")
        (package / "manifest.json").write_text(json.dumps({
            "cases": [
                {
                    "task_id": "chrome/030eeff7-b492-4218-b312-701ec99ee0cc",
                    "attempt": "attempt_1",
                    "path": selected.relative_to(package).as_posix(),
                    "state": "ready",
                },
                {
                    "task_id": "os/37887e8c-da15-4192-923c-08fa390a176d",
                    "attempt": "attempt_1",
                    "path": other.relative_to(package).as_posix(),
                    "state": "ready",
                },
            ],
        }), encoding="utf-8")
        builder = self.bootstrap.load_manifest_builder()
        registry = self.bootstrap.read_json(
            ROOT / "stepwise/skills/v3/gui-trajectory-attribution/references/template-registry.json"
        )
        evidence = self.root / "prepared/evidence"
        manifest = builder.build_osworld_mobile(
            base, self.root / "cache", registry, package_root=package,
            case_ids=["chrome_030eeff7-b492-4218-b312-701ec99ee0cc"],
            evidence_root=evidence,
        )
        self.assertEqual(len(manifest["cases"]), 1)
        case = manifest["cases"][0]
        self.assertEqual(case["available_steps"], [1, 2])
        self.assertEqual(case["image_count"], 3)
        self.assertEqual(case["identity"]["task_id"],
                         "chrome/030eeff7-b492-4218-b312-701ec99ee0cc")
        self.assertTrue(case["identity"]["dataset"].endswith(
            "OSWorld1.0/Mobile_Agent_v3/qwen3.7-plus"
        ), case["identity"]["dataset"])
        sources = {entry["source"]: entry for entry in case["inventory"]}
        self.assertNotIn("step_index.json", sources)
        self.assertNotIn("input_index.json", sources)
        self.assertEqual(sources["raw/images/a.png"]["steps"], [1, 2])
        self.assertIsNone(sources["raw/images/a.png"]["step"])
        self.assertEqual(sources["raw/modules/step_001/manager.json"]["step"], 1)
        self.assertFalse((selected / "metadata/image_role_map.json").exists())
        self.assertTrue((evidence / case["case_id"] / "metadata/image_role_map.json").is_file())
        self.assertEqual([path.name for path in evidence.iterdir()], [case["case_id"]])

    def test_osworld_builder_excludes_task_outcome_and_score_files(self):
        base = self.root / "benchmark/OSWorld1.0"
        package = base / "Mobile_Agent_v3/gpt-5.6-sol"
        root = package / "cases/chrome/task_a/attempt_1"
        (root / "raw/images").mkdir(parents=True)
        (root / "raw/modules/step_001").mkdir(parents=True)
        Image.new("RGB", (8, 6), "red").save(root / "raw/images/a.png")
        (root / "instruction.json").write_text(json.dumps({
            "task_id": "chrome/task_a", "instruction": "Do the task",
        }), encoding="utf-8")
        (root / "step_index.json").write_text(json.dumps({
            "task_id": "chrome/task_a", "attempt": "attempt_1",
            "steps": [{
                "step": 1,
                "modules": {"manager": [{
                    "path": "raw/modules/step_001/manager.json",
                    "source": "step_1/manager.json",
                }]},
                "images": [{"path": "raw/images/a.png", "source": "a.png",
                            "step": 1, "phase": "observation"}],
            }],
        }), encoding="utf-8")
        (root / "raw/modules/step_001/manager.json").write_text(
            json.dumps({"step": 1, "module": "manager"}), encoding="utf-8",
        )
        (root / "traj.jsonl").write_text('{"synthetic": true}\n', encoding="utf-8")
        (root / "task_result.json").write_text(json.dumps({
            "success": True, "score": 1.0, "human_verified": False,
            "agent_done": True, "termination_reason": None,
        }), encoding="utf-8")
        (root / "score.json").write_text('{"score": 1.0}\n', encoding="utf-8")
        (root / "result.txt").write_text("1.0\n", encoding="utf-8")
        (package / "manifest.json").write_text(json.dumps({
            "cases": [{
                "task_id": "chrome/task_a", "attempt": "attempt_1",
                "path": root.relative_to(package).as_posix(), "state": "ready",
            }],
        }), encoding="utf-8")
        builder = self.bootstrap.load_manifest_builder()
        registry = self.bootstrap.read_json(
            ROOT / "stepwise/skills/v3/gui-trajectory-attribution/references/template-registry.json"
        )
        evidence = self.root / "prepared/evidence"
        manifest = builder.build_osworld_mobile(
            base, self.root / "cache", registry, package_root=package,
            evidence_root=evidence,
        )
        self.assertEqual(len(manifest["cases"]), 1)
        case = manifest["cases"][0]
        sources = {entry["source"] for entry in case["inventory"]}
        for name in ("task_result.json", "score.json", "result.txt"):
            self.assertNotIn(name, sources)
            self.assertFalse((evidence / case["case_id"] / name).exists())

    def test_osworld_manifest_accepts_mixed_attempt_names(self):
        base = self.root / "benchmark/OSWorld1.0"
        package = base / "Mobile_Agent_v3/gpt-5.6-sol"
        cases_root = package / "cases"
        entries = [
            ("multi_apps", "task_a", "attempt_1", "ready"),
            ("multi_apps", "task_b", "attempt-03", "ready"),
            ("os", "task_c", "preflight_20261009_012657", "ready"),
            ("os", "task_d", "attempt_2", "missing"),
        ]
        rows = []
        for app, task, attempt_name, state in entries:
            attempt = cases_root / app / task / attempt_name
            attempt.mkdir(parents=True)
            rows.append({
                "task_id": f"{app}/{task}",
                "attempt": attempt_name,
                "path": attempt.relative_to(package).as_posix(),
                "state": state,
            })

        unlisted = cases_root / "multi_apps/task_a/attempt_9"
        unlisted.mkdir(parents=True)
        (package / "manifest.json").write_text(
            json.dumps({"cases": rows}), encoding="utf-8",
        )

        layout = self.bootstrap.detect_layout(cases_root, self.adapters)
        self.assertEqual(layout["adapter"], "osworld_gpt56sol_mobile")
        builder = self.bootstrap.load_manifest_builder()
        attempts = builder.osworld_attempts(package)
        self.assertEqual([case_id for case_id, _ in attempts], [
            "multi_apps_task_a",
            "multi_apps_task_b_attempt-03",
            "os_task_c_preflight_20261009_012657",
        ])
        self.assertNotIn(unlisted, [attempt for _, attempt in attempts])

    def test_osworld_steps_support_root_step_directories(self):
        attempt = self.root / "cases/multi_apps/task/attempt_1"
        for step in (1, 2):
            step_dir = attempt / f"step_{step}"
            step_dir.mkdir(parents=True)
            (step_dir / "manager.json").write_text(
                json.dumps({"step": step, "module": "manager"}), encoding="utf-8",
            )
        (attempt / "step_index.json").write_text(json.dumps({
            "steps": [
                {
                    "step": step,
                    "modules": {
                        "manager": [{
                            "path": f"step_{step}/manager.json",
                            "source": f"step_{step}/manager.json",
                        }],
                    },
                    "images": [],
                }
                for step in (1, 2)
            ],
        }), encoding="utf-8")
        builder = self.bootstrap.load_manifest_builder()
        self.assertEqual(builder.osworld_steps(attempt, "case_001")[0], [1, 2])
        self.assertEqual(builder.osworld_log_step("step_2/manager.json"), 2)

    def test_actual_directory_names_and_package_case_are_preserved(self):
        packages = [
            ("Agent_S2", "GPT5.6-SOL", "cases/agents",
             "annotations/Agent-S2_完整标注.json", "agent_s2"),
            ("Mobile_Agent_v3", "gpt5.6", "cases/converted_121cases",
             "annotations/mobileagent_121/映射表.csv", "mobile_agent_v3"),
            ("uipath", "gpt5.6", "cases/unipath_130",
             "annotations/UniPath_完整标注.json", "uipath"),
        ]
        builder = self.bootstrap.load_manifest_builder()
        for group, package, cases, annotation, framework in packages:
            with self.subTest(framework=framework):
                actual = self.package(group, package, cases, annotation)
                direct = self.bootstrap.detect_layout(actual / cases, self.adapters)
                dataset = self.bootstrap.detect_layout(
                    self.root / "benchmark", self.adapters, framework,
                )
                self.assertEqual(direct["framework"], framework)
                self.assertEqual(Path(dataset["package_root"]), actual.resolve())
                self.assertEqual(
                    builder.dataset_package(self.root / "benchmark", framework, None),
                    actual.resolve(),
                )

    def test_directory_alias_collision_is_rejected(self):
        self.package("uipath", "gpt5.6", "cases/unipath_130",
                     "annotations/UniPath_完整标注.json")
        self.package("ui_path", "gpt5.6", "cases/unipath_130",
                     "annotations/UniPath_完整标注.json")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.bootstrap.detect_layout(self.root / "benchmark", self.adapters, "uipath")
        builder = self.bootstrap.load_manifest_builder()
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            builder.dataset_package(self.root / "benchmark", "uipath", None)

    def test_manifest_builder_receives_the_discovered_package_path(self):
        actual = self.package(
            "Agent_S2", "gpt5.6-sol", "cases/agents",
            "annotations/Agent-S2_完整标注.json",
        )
        layout = self.bootstrap.detect_layout(actual, self.adapters)
        builder = self.bootstrap.load_manifest_builder()
        manifest = {"cases": [{"case_id": "case_001"}]}
        cache = self.root / "cache"
        with patch.object(self.bootstrap, "load_manifest_builder", return_value=builder), patch.object(
            builder, "build_agent_s2", return_value=manifest,
        ) as build:
            self.assertEqual(self.bootstrap.build_manifest(layout, cache), manifest)
        self.assertEqual(build.call_args.kwargs["package_root"], actual.resolve())

    def test_manifest_builder_includes_success_but_skips_explicit_exclusions(self):
        builder = self.bootstrap.load_manifest_builder()
        rows = [
            {"case_id": "failed", "status": "fail"},
            {"case_id": "successful", "status": "success"},
            {"case_id": "blocked", "status": "precondition_blocked"},
            {"case_id": "excluded", "status": "excluded", "excluded": True},
        ]
        self.assertEqual(
            [row["case_id"] for row in builder.select_benchmark_rows(rows)],
            ["failed", "successful", "blocked"],
        )

    def test_manifest_builder_derives_instructions_without_annotations(self):
        builder = self.bootstrap.load_manifest_builder()
        agent = self.root / "agent/com.example_test_1"
        agent.mkdir(parents=True)
        (agent / "original_console.log").write_text(
            "[2026-01-01 00:00:00,000 INFO] Intent: 打开应用并完成任务\n",
            encoding="utf-8",
        )
        descriptor = builder.agent_case_descriptor(agent)
        self.assertEqual(descriptor["case_key"], "com.example::test_1")
        self.assertEqual(descriptor["intent"], "打开应用并完成任务")

        mobile = self.root / "mobile/case_001"
        (mobile / "step_1").mkdir(parents=True)
        (mobile / "step_1/manager.json").write_text(json.dumps({
            "messages": [{"content": [{
                "type": "text",
                "text": "### User Request ###\n搜索并打开目标页面\n\n---\nFollow the plan.",
            }]}],
        }, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(builder.mobile_instruction(mobile), "搜索并打开目标页面")

    def test_code_path_disambiguates_multi_framework_dataset_root(self):
        self.package("mobile_Agent_v3", "gpt5.6", "cases/converted_121cases", "annotations/mobileagent_121/映射表.csv")
        self.package("ui_path", "gpt5.6", "cases/unipath_130", "annotations/UniPath_完整标注.json")
        repository = self.root / "codes/Mobile-Agent-v3"
        (repository / "mobile_v3").mkdir(parents=True)
        layout = self.bootstrap.resolve_layout(
            self.root / "benchmark", self.adapters, None, self.root / "codes",
        )
        self.assertEqual(layout["framework"], "mobile_agent_v3")

    def test_manifest_case_selection_is_strict(self):
        manifest = {"cases": [{"case_id": "case_001"}, {"case_id": "case_002"}]}
        selected = self.bootstrap.select_manifest_cases(manifest, ["case_002"])
        self.assertEqual([case["case_id"] for case in selected["cases"]], ["case_002"])
        with self.assertRaisesRegex(ValueError, "absent"):
            self.bootstrap.select_manifest_cases(manifest, ["missing"])
        with self.assertRaisesRegex(ValueError, "duplicates"):
            self.bootstrap.select_manifest_cases(manifest, ["case_001", "case_001"])


    def test_resolves_repository_inside_wrapper_without_framework_names(self):
        wrapper = self.root / "codes"
        repository = wrapper / "wrapped-repository"
        (repository / "mobile_v3").mkdir(parents=True)
        self.assertEqual(
            self.bootstrap.resolve_source_repo(wrapper, ["mobile_v3"]),
            repository.resolve(),
        )

    def test_prepare_builds_bound_manifest_and_record(self):
        mobile = self.package(
            "mobile_Agent_v3", "gpt5.6", "cases/converted_121cases",
            "annotations/mobileagent_121/映射表.csv",
        )
        repository = self.root / "codes/Mobile-Agent-v3"
        (repository / "mobile_v3").mkdir(parents=True)
        output = self.root / "prepared"
        manifest = {
            "cases": [
                {"case_id": "case_001", "identity": {"framework": "mobile_agent_v3"}},
                {"case_id": "case_002", "identity": {"framework": "mobile_agent_v3"}},
            ],
            "image_delivery": {"mode": "synthetic", "cache_root": str(self.root / "cache")},
        }

        def fake_architecture(manifest_path, manifest_out, architecture_out, framework, **kwargs):
            value = self.bootstrap.read_json(manifest_path)
            value["framework_architecture"] = {"framework": framework, "artifact_root": "../architecture"}
            self.bootstrap.write_json(manifest_out, value)
            return {
                "bindings": value["framework_architecture"],
                "mode": "generated",
                "repo_revision": "synthetic",
            }

        args = SimpleNamespace(
            cases=mobile / "cases/converted_121cases",
            code=self.root / "codes",
            out=output,
            framework=None,
            adapters=None,
            cache_root=self.root / "cache",
            case_ids=["case_001"],
            mode=None,
            pack=None,
            manual_overview=None,
            revision=None,
            source_roots=None,
            preflight=False,
            env_file=None,
            jobs=8,
            wall=3600,
        )
        def fake_manifest(layout, cache_root, case_ids=None):
            return self.bootstrap.select_manifest_cases(manifest, case_ids)

        with patch.object(self.bootstrap, "build_manifest", side_effect=fake_manifest), patch.object(
            self.bootstrap, "build_architecture", side_effect=fake_architecture
        ):
            record = self.bootstrap.prepare(args)

        bound = output / "inputs/run_manifest.json"
        self.assertEqual(record["status"], "prepared")
        self.assertEqual(record["manifest"]["cases"], 1)
        self.assertEqual(record["manifest"]["sha256"], hashlib.sha256(bound.read_bytes()).hexdigest())
        self.assertEqual(
            [case["case_id"] for case in self.bootstrap.read_json(bound)["cases"]],
            ["case_001"],
        )
        self.assertTrue((output / "bootstrap.json").is_file())

    def test_run_checks_manifest_digest_and_dispatches_batch(self):
        prepared = self.root / "prepared"
        manifest = prepared / "inputs/run_manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"cases": []}\n', encoding="utf-8")
        record = {
            "schema": self.bootstrap.SCHEMA,
            "status": "prepared",
            "manifest": {
                "path": str(manifest),
                "sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            },
            "options": {"env_file": None},
        }
        self.bootstrap.atomic_json(prepared / "bootstrap.json", record)
        args = SimpleNamespace(
            prepared=prepared,
            batch_out=self.root / "batch",
            env_file=None,
            case_ids=["case_001"],
            jobs=2,
            wall=60,
            resume=False,
            stop_on_invalid=False,
        )
        completed = SimpleNamespace(returncode=0)
        with patch.object(self.bootstrap.subprocess, "run", return_value=completed) as run:
            self.assertEqual(self.bootstrap.run_prepared(args), 0)
        command = run.call_args.args[0]
        self.assertIn(str(self.bootstrap.RUN_BATCH), command)
        self.assertIn(str(manifest.resolve()), command)
        self.assertIn("--cases", command)

        manifest.write_text('{"cases": [1]}\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.bootstrap.run_prepared(args)

    def test_oracle_matching_uses_task_id_then_unique_intent_then_ordinal(self):
        entries = [
            {"task_id": "com.a::test_1", "intent": "same intent"},
            {"task_id": "com.b::test_1", "intent": "same intent"},
            {"task_id": "com.c::test_1", "intent": "same intent"},
            {"task_id": "com.x::test_9", "intent": "搜索公园，查看3篇相关的笔记并点赞收藏，给其中一篇发表内容为好看的评论"},
        ]
        cases = [
            {"case_id": "case_001", "identity": {"id": "case_001", "task_id": "com.b::test_1", "instruction": "same intent"}},
            {"case_id": "case_003", "identity": {"id": "case_003", "task_id": "case_003", "instruction": "same intent"}},
            {"case_id": "case_104", "identity": {"id": "case_104", "task_id": "case_104", "instruction": "搜索公园，查看3篇相关的笔记并点赞收藏，为其中一篇评论好“好看”"}},
        ]
        summary = self.bootstrap.bind_oracle_to_cases(
            cases, entries, self.root / "oracle.json", "0" * 64,
        )
        self.assertEqual(cases[0]["oracle"]["task_id"], "com.b::test_1")
        self.assertEqual(cases[1]["oracle"]["task_id"], "com.c::test_1")
        self.assertEqual(cases[2]["oracle"]["task_id"], "com.x::test_9")
        self.assertEqual(summary["matched_cases"], 3)
        self.assertEqual(summary["unmatched_tasks"][0]["task_id"], "com.a::test_1")

    def test_oracle_case_ordinal_uses_case_or_unipath_prefix(self):
        self.assertEqual(self.bootstrap._case_ordinal({
            "case_id": "unipath_059_com.baidu.BaiduMap_test_3_e0a67a48e0a0",
            "identity": {},
        }), 59)
        self.assertEqual(self.bootstrap._case_ordinal({"case_id": "case_007", "identity": {}}), 7)
        self.assertEqual(self.bootstrap._case_ordinal({
            "case_id": "synthetic", "identity": {"task_id": "com.a::test_10"},
        }), 10)

    def test_oracle_unmatched_instruction_is_recorded_without_ordinal_fallback(self):
        entries = [{"task_id": "com.a::test_1", "intent": "one instruction"}]
        cases = [{"case_id": "case_009", "identity": {
            "id": "case_009", "task_id": "case_009",
            "instruction": "a completely different instruction",
        }}]
        summary = self.bootstrap.bind_oracle_to_cases(
            cases, entries, self.root / "oracle.json", "0" * 64,
        )
        self.assertNotIn("oracle", cases[0])
        self.assertEqual(summary["unmatched_case_count"], 1)
        self.assertEqual(summary["unmatched_cases"][0]["case_id"], "case_009")
        self.assertEqual(summary["unmatched_cases"][0]["status"], "case_only")
        self.assertEqual(summary["unmatched_tasks"][0]["status"], "oracle_only")

    def test_oracle_missing_explicit_task_id_does_not_steal_duplicate_intent(self):
        entries = [{"task_id": "com.b::test_1", "intent": "same intent"}]
        cases = [
            {"case_id": "case_a", "identity": {
                "id": "case_a", "task_id": "com.a::test_1", "instruction": "same intent",
            }},
            {"case_id": "case_b", "identity": {
                "id": "case_b", "task_id": "com.b::test_1", "instruction": "same intent",
            }},
        ]
        summary = self.bootstrap.bind_oracle_to_cases(
            cases, entries, self.root / "oracle.json", "0" * 64,
        )
        self.assertNotIn("oracle", cases[0])
        self.assertEqual(cases[1]["oracle"]["task_id"], "com.b::test_1")
        self.assertEqual(summary["unmatched_cases"][0]["case_id"], "case_a")

    def test_oracle_duplicate_assignment_is_rejected(self):
        entries = [{"task_id": "com.a::test_1", "intent": "same"}]
        cases = [
            {"case_id": "case_001", "identity": {"id": "case_001", "task_id": "com.a::test_1", "instruction": "same"}},
            {"case_id": "case_002", "identity": {"id": "case_002", "task_id": "com.a::test_1", "instruction": "same"}},
        ]
        with self.assertRaisesRegex(ValueError, "matched multiple cases"):
            self.bootstrap.bind_oracle_to_cases(
                cases, entries, self.root / "oracle.json", "0" * 64,
            )

    def test_oracle_directory_binds_each_case_to_its_own_json(self):
        oracle_root = self.root / "oracles"
        entries = {
            "003": {
                "dataset": "osworld_2.1",
                "task_id": "003",
                "oracle_final": "Task 003 complete",
                "checkpoints": [{"id": "C1", "point": "task 003", "expected": "done"}],
            },
            "004": {
                "dataset": "osworld_2.1",
                "task_id": "004",
                "oracle_final": "Task 004 complete",
                "checkpoints": [{"id": "C1", "point": "task 004", "expected": "done"}],
            },
            "032": {
                "dataset": "osworld_2.1",
                "task_id": "032",
                "oracle_final": "Task 032 complete",
                "checkpoints": [{"id": "C1", "point": "task 032", "expected": "done"}],
            },
        }
        for task_id, entry in entries.items():
            path = oracle_root / "osworld_2.1" / task_id / "oracle.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(entry), encoding="utf-8")

        loaded, oracle_input = self.bootstrap.load_oracle(oracle_root)
        self.assertEqual(oracle_input["kind"], "directory")
        self.assertEqual(len(oracle_input["files"]), 3)
        self.assertEqual(
            [item["relative"] for item in oracle_input["files"]],
            [
                "osworld_2.1/003/oracle.json",
                "osworld_2.1/004/oracle.json",
                "osworld_2.1/032/oracle.json",
            ],
        )
        cases = [
            {
                "case_id": f"case_{task_id}",
                "identity": {
                    "id": f"case_{task_id}",
                    "task_id": task_id,
                    "instruction": f"Task {task_id}",
                },
            }
            for task_id in ("003", "004", "032")
        ]
        summary = self.bootstrap.bind_oracle_to_cases(
            cases, loaded, oracle_root, oracle_input["sha256"],
            entry_sources=oracle_input["entry_sources"],
        )

        self.assertEqual(summary["matched_cases"], 3)
        self.assertEqual(summary["unmatched_cases"], [])
        for case, task_id in zip(cases, ("003", "004", "032")):
            self.assertEqual(case["oracle"]["task_id"], task_id)
            self.assertEqual(
                case["oracle"]["source_set"], str(oracle_root.resolve()),
            )
            self.assertEqual(
                Path(case["oracle"]["source"]),
                (oracle_root / "osworld_2.1" / task_id / "oracle.json").resolve(),
            )

    def test_oracle_directory_rejects_duplicate_task_ids(self):
        oracle_root = self.root / "oracles"
        for directory in ("first", "second"):
            path = oracle_root / directory / "oracle.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "dataset": "osworld_2.1",
                "task_id": "003",
                "oracle_final": "duplicate",
                "checkpoints": [],
            }), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "duplicate task_id 003"):
            self.bootstrap.load_oracle(oracle_root)

    def test_oracle_directory_requires_json_files(self):
        oracle_root = self.root / "empty-oracles"
        oracle_root.mkdir()
        with self.assertRaisesRegex(ValueError, "contains no JSON files"):
            self.bootstrap.load_oracle(oracle_root)

    def test_prepare_binds_optional_oracle_into_manifest(self):
        mobile = self.package(
            "mobile_Agent_v3", "gpt5.6", "cases/converted_121cases",
            "annotations/mobileagent_121/映射表.csv",
        )
        repository = self.root / "codes/Mobile-Agent-v3"
        (repository / "mobile_v3").mkdir(parents=True)
        output = self.root / "prepared-oracle"
        oracle = self.root / "oracle.json"
        oracle.write_text(json.dumps({"tasks": [{
            "task_id": "task::1", "intent": "Inspect synthetic case",
            "oracle_final": "Fixture inspected", "checkpoints": [{"id": "C1"}],
        }]}), encoding="utf-8")
        manifest = {
            "cases": [{"case_id": "case_001", "identity": {
                "id": "case_001", "framework": "mobile_agent_v3",
                "task_id": "task::1", "instruction": "Inspect synthetic case",
            }}],
            "image_delivery": {"mode": "synthetic", "cache_root": str(self.root / "cache")},
        }

        def fake_architecture(manifest_path, manifest_out, architecture_out, framework, **kwargs):
            value = self.bootstrap.read_json(manifest_path)
            value["framework_architecture"] = {"framework": framework, "artifact_root": "../architecture"}
            self.bootstrap.write_json(manifest_out, value)
            return {"bindings": value["framework_architecture"], "mode": "generated", "repo_revision": "synthetic"}

        args = SimpleNamespace(
            cases=mobile / "cases/converted_121cases", code=self.root / "codes",
            out=output, framework=None, adapters=None, cache_root=self.root / "cache",
            case_ids=["case_001"], mode=None, pack=None, manual_overview=None,
            revision=None, source_roots=None, preflight=False, env_file=None,
            jobs=1, wall=3600, oracle=oracle,
        )

        def fake_manifest(layout, cache_root, case_ids=None):
            return self.bootstrap.select_manifest_cases(manifest, case_ids)

        with patch.object(self.bootstrap, "build_manifest", side_effect=fake_manifest), \
                patch.object(self.bootstrap, "build_architecture", side_effect=fake_architecture):
            record = self.bootstrap.prepare(args)

        bound = self.bootstrap.read_json(output / "inputs/run_manifest.json")
        self.assertEqual(bound["cases"][0]["oracle"]["task_id"], "task::1")
        self.assertEqual(bound["cases"][0]["oracle"]["entry"]["oracle_final"], "Fixture inspected")
        self.assertEqual(bound["cases"][0]["oracle"]["match_method"], "task_id")
        self.assertTrue((output / "inputs/oracle_binding.json").is_file())
        mapping = output / "inputs/oracle_mapping.csv"
        self.assertTrue(mapping.is_file())
        with mapping.open(encoding="utf-8-sig") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(rows[0]["case"], "case_001")
        self.assertEqual(rows[0]["task_id"], "task::1")
        self.assertEqual(rows[0]["match_method"], "task_id")
        self.assertEqual(rows[0]["status"], "matched")
        self.assertEqual(record["oracle"]["matched_cases"], 1)


if __name__ == "__main__":
    unittest.main()
