"""Build model-facing manifests for the GPT-5.6 benchmark cases."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys

REPO = Path(__file__).resolve().parents[1]
ENGINE = REPO / "stepwise" / "engine"
sys.path.insert(0, str(ENGINE))

from harness.protocol import SourceCatalog, digest  # noqa: E402
from study.materials import EvidenceStore  # noqa: E402
from dataset_paths import resolve_dataset_package  # noqa: E402

DEFAULT_BASE = Path("/Users/xudonglai/Desktop/projects/failure_attribution_benchmark")
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
STEP_IMAGE = re.compile(r"(?P<after>after_)?step_(?P<step>\d+)\.png$")
AGENT_IMAGE = re.compile(r"(?:screenshot_)?step_(?P<step>\d+)\.png$")
AGENT_CASE = re.compile(r"^(?P<app>.+)_(?P<test_id>test_\d+)$")
USER_REQUEST = re.compile(r"### User Request ###\s*(.+?)(?:\n\s*---|\Z)", re.S)
OSWORLD_TEXT_SUFFIXES = {".json", ".jsonl", ".txt", ".log"}
OSWORLD_EXCLUDED = {
    "step_index.json", "input_index.json", "identity.json",
    "task_result.json", "score.json", "result.txt",
}
AGENT_S4_INSTRUCTION_SUFFIX = (
    "\n\nThis instruction is in the context of whatever is currently open or "
    "running on the computer. You may need to investigate that for yourself. "
    "Do not ask user any follow-up questions."
)
AGENT_S4_SCORE_FILES = {"result.txt", "result.json", "score.json", "failure.json", "phase_results.json"}
AGENT_S4_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
OSWORLD_STEP_DIR = re.compile(r"step_(?P<step>\d+)$")
OSWORLD_MODULE_LOG = re.compile(r"step_(?P<step>\d+)_.+\.json$")


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def select_benchmark_rows(rows: list[dict]) -> list[dict]:
    """Include successful cases while still honoring explicit exclusions."""
    return [row for row in rows if not row.get("excluded", False)]


def case_directories(root: Path) -> list[Path]:
    return sorted(
        path for path in root.iterdir() if path.is_dir() and not path.name.startswith(".")
    )


def agent_log_path(case_root: Path, test_id: str) -> Path:
    names = ["original_console.log", f"{test_id}.log"]
    for name in names:
        path = case_root / name
        if path.is_file():
            return path
    logs = sorted(case_root.glob("*.log"))
    if logs:
        return logs[0]
    raise ValueError(f"{case_root.name}: no raw console log")


def agent_instruction(case_root: Path, test_id: str) -> str:
    runner_result = case_root / "runner_result.json"
    if runner_result.is_file():
        value = read_json(runner_result).get("instruction", "")
        if isinstance(value, str) and value.strip():
            return value.strip()
    log_path = agent_log_path(case_root, test_id)
    for line in log_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        if " Intent: " in line:
            value = line.split(" Intent: ", 1)[1].strip()
            if value:
                return value
    raise ValueError(f"{case_root.name}: cannot derive task instruction from its console log")


def agent_case_descriptor(case_root: Path) -> dict:
    match = AGENT_CASE.fullmatch(case_root.name)
    if match is None:
        raise ValueError(f"{case_root.name}: expected <app>_<test_id> directory name")
    app, test_id = match.group("app"), match.group("test_id")
    return {
        "app": app,
        "test_id": test_id,
        "case_key": f"{app}::{test_id}",
        "intent": agent_instruction(case_root, test_id),
    }


def mobile_instruction(case_root: Path) -> str:
    step_dirs = sorted(
        (path for path in case_root.glob("step_*") if path.is_dir()),
        key=lambda path: int(path.name.split("_", 1)[1]),
    )
    if not step_dirs:
        raise ValueError(f"{case_root.name}: no step logs")
    manager = step_dirs[0] / "manager.json"
    if not manager.is_file():
        raise ValueError(f"{case_root.name}: first step has no manager.json")
    value = read_json(manager)
    for message in value.get("messages", []):
        for item in message.get("content", []):
            if item.get("type") != "text":
                continue
            match = USER_REQUEST.search(item.get("text", ""))
            if match:
                return match.group(1).strip()
    raise ValueError(f"{case_root.name}: cannot derive task instruction from manager.json")


def dataset_package(base: Path, framework: str, package_root: Path | None) -> Path:
    if package_root is not None:
        return package_root.resolve()
    adapters = read_json(REPO / "config/datasets/failure_attribution_benchmark.json")["adapters"]
    matches = [adapter for adapter in adapters if adapter["framework"] == framework]
    if not matches:
        raise ValueError("Dataset adapter is missing or ambiguous: " + framework)
    if len(matches) == 1:
        return resolve_dataset_package(base, matches[0])
    available = []
    for adapter in matches:
        try:
            package = resolve_dataset_package(base, adapter)
        except ValueError:
            continue
        if (package / adapter["cases"]).is_dir():
            available.append(package)
    if len(available) == 1:
        return available[0]
    raise ValueError("Dataset adapter is missing or ambiguous: " + framework)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def relative_file(root: Path, path: Path) -> str:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError(f"Evidence escapes case root: {path}")
    return resolved.relative_to(root.resolve()).as_posix()


def contiguous(values: list[int], label: str) -> list[int]:
    values = sorted(values)
    if not values or values != list(range(1, values[-1] + 1)):
        raise ValueError(f"{label}: steps are not contiguous from 1: {values[:20]}")
    return values


def image_entry(root: Path, path: Path, step: int | None, steps: list[int] | None = None) -> dict:
    entry = {
        "source": relative_file(root, path),
        "kind": "image",
        "sha256": sha256(path),
    }
    if steps:
        entry["step"] = None
        entry["steps"] = sorted(steps)
    else:
        entry["step"] = step
    return entry


def finalize_case(
    case_id: str,
    identity: dict,
    evidence_root: Path,
    inventory: list[dict],
    available_steps: list[int],
    ordered_image_sources: list[str],
    cache_root: Path,
    delivery_config: dict,
) -> dict:
    catalog = SourceCatalog(inventory)
    ordered = []
    for index, source in enumerate(ordered_image_sources):
        entry = catalog.by_path.get(source)
        if entry is None or entry["kind"] != "image":
            raise ValueError(f"{case_id}: ordered image is not in the catalog: {source}")
        ordered.append({
            "display_index": index,
            "source": entry["source"],
            "sha256": entry["sha256"],
        })
    if catalog.image_paths != sorted(item["source"] for item in ordered):
        raise ValueError(f"{case_id}: image scope does not equal the complete image catalog")
    scope = {
        "mode": "human_visible_images",
        "ordered_images": ordered,
        "sha256": digest(ordered),
    }
    store = EvidenceStore(
        evidence_root, catalog.entries, identity["attempt"], delivery_config, scope,
    )
    deliveries = []
    for image in ordered:
        entry = catalog.by_path[image["source"]]
        source_path = evidence_root / entry["source"]
        _, _, encoded = store._cas_image(entry, source_path.read_bytes())
        delivery_path = (
            cache_root / f"{entry['sha256']}.webp"
            if encoded["format"] == "webp"
            else source_path
        )
        if sha256(delivery_path) != encoded["delivery_sha256"]:
            raise ValueError(f"{case_id}: delivery cache mismatch: {entry['source']}")
        deliveries.append({
            **entry,
            "delivery_path": str(delivery_path.resolve()),
            "delivery_sha256": encoded["delivery_sha256"],
        })
    return {
        "case_id": case_id,
        "identity": identity,
        "evidence_root": str(evidence_root.resolve()),
        "inventory": catalog.entries,
        "available_steps": available_steps,
        "images": deliveries,
        "image_count": len(deliveries),
        "image_scope": scope,
    }


def template_identity(
    registry: dict, template_id: str, case_id: str, framework: str, dataset: str,
    task_id: str, instruction: str, attempt: str, adapter_version: str,
    attribution_mode: str = "single_cause",
) -> dict:
    template = registry["templates"][template_id]
    if template["framework"] != framework:
        raise ValueError(f"{case_id}: template framework mismatch")
    return {
        "id": case_id,
        "framework": framework,
        "dataset": dataset,
        "task_id": task_id,
        "instruction": instruction,
        "attempt": attempt,
        "template_id": template_id,
        "template_sha256": template["sha256"],
        "policy_id": registry["policy_id"],
        "adapter_version": adapter_version,
        "attribution_mode": attribution_mode,
    }


def build_mobile(base: Path, cache_root: Path, registry: dict,
                 *, package_root: Path | None = None) -> dict:
    package = dataset_package(base, "mobile_agent_v3", package_root)
    cases_root = package / "cases" / "converted_121cases"
    annotation_root = package / "annotations" / "mobileagent_121"
    mapping_path = annotation_root / "映射表.csv"
    rows = {}
    if mapping_path.is_file():
        with mapping_path.open(encoding="utf-8-sig", newline="") as handle:
            rows = {row["case_id"]: row for row in csv.DictReader(handle)}
    cases = []
    for case_root in case_directories(cases_root):
        case_id = case_root.name
        row = rows.get(case_id)
        annotation_path = (
            annotation_root / "annotations" / "mobile_agent_v3" / row["站点文件名"]
            if row and row.get("站点文件名") else None
        )
        annotation = read_json(annotation_path) if annotation_path and annotation_path.is_file() else {}
        instruction = annotation.get("intent", "").strip() or mobile_instruction(case_root)
        if not instruction:
            raise ValueError(f"{case_id}: empty mobile instruction")
        step_dirs = sorted(
            (path for path in case_root.glob("step_*") if path.is_dir()),
            key=lambda path: int(path.name.split("_", 1)[1]),
        )
        steps = contiguous([int(path.name.split("_", 1)[1]) for path in step_dirs], case_id)
        inventory = []
        refs: dict[str, set[int]] = {}
        for step, step_dir in zip(steps, step_dirs):
            for log_path in sorted(step_dir.glob("*.json")):
                inventory.append({
                    "source": relative_file(case_root, log_path),
                    "kind": "log",
                    "step": step,
                    "sha256": sha256(log_path),
                })
                value = read_json(log_path)
                for message in value.get("messages", []):
                    for item in message.get("content", []):
                        if item.get("type") != "image_url":
                            continue
                        url = item.get("image_url", {}).get("url")
                        if not isinstance(url, str) or not url or url.startswith("data:"):
                            continue
                        image_path = (log_path.parent / url).resolve()
                        if image_path.suffix.lower() not in IMAGE_SUFFIXES:
                            continue
                        source = relative_file(case_root, image_path)
                        refs.setdefault(source, set()).add(step)
        for source, image_steps in refs.items():
            # A module-input reference identifies which step saw the image, not its
            # before/after timing. Mobile modules reuse one screenshot across roles
            # and steps, so do not bind it to one decision step.
            inventory.append(image_entry(case_root, case_root / source, None))
        extras = sorted(
            relative_file(case_root, path)
            for path in (case_root / "images" / "embedded").glob("*")
            if path.is_file() and relative_file(case_root, path) not in refs
        )
        if extras:
            raise ValueError(f"{case_id}: unreferenced embedded images: {extras[:3]}")
        ordered_sources = sorted(
            refs,
            key=lambda source: (min(refs[source]), source),
        )
        identity = template_identity(
            registry, "mobile_agent_v3", case_id, "mobile_agent_v3",
            "failure_attribution_benchmark/mobile_Agent_v3/gpt5.6",
            annotation.get("case_id", case_id), instruction,
            f"converted_121cases/{case_id}", "gpt56-lean-modules-v1",
        )
        cases.append(finalize_case(
            case_id, identity, case_root, inventory, steps, ordered_sources,
            cache_root, {"mode": "q85_webp_cas", "cache_root": str(cache_root.resolve())},
        ))
    return {"cases": cases, "image_delivery": {
        "mode": "q85_webp_cas", "cache_root": str(cache_root.resolve()),
    }}


def agent_case_dir(cases_root: Path, annotation: dict) -> Path:
    return cases_root / f"{annotation['app']}_{annotation['test_id']}"


def build_agent_s2(base: Path, cache_root: Path, registry: dict,
                   *, package_root: Path | None = None) -> dict:
    package = dataset_package(base, "agent_s2", package_root)
    cases_root = package / "cases" / "agents"
    annotation_path = package / "annotations" / "Agent-S2_完整标注.json"
    selected = (
        select_benchmark_rows(read_json(annotation_path))
        if annotation_path.is_file() else None
    )
    if selected is None:
        selected = [agent_case_descriptor(case_root) for case_root in case_directories(cases_root)]
    cases = []
    for annotation in selected:
        case_root = agent_case_dir(cases_root, annotation)
        case_id = case_root.name
        traj = read_json(case_root / "traj.json")
        steps = contiguous(
            [item["step_number"] for item in traj.get("trajectory", [])], case_id,
        )
        inventory = [{
            "source": "traj.json",
            "kind": "log",
            "step": None,
            "steps": steps,
            "sha256": sha256(case_root / "traj.json"),
        }]
        log_path = agent_log_path(case_root, annotation["test_id"])
        inventory.append({
            "source": log_path.name,
            "kind": "log",
            "step": None,
            "steps": steps,
            "sha256": sha256(log_path),
        })
        images: dict[int, Path] = {}
        unnamed: list[Path] = []
        for path in sorted((case_root / "images").glob("*.png")):
            match = AGENT_IMAGE.fullmatch(path.name)
            if match is None:
                continue
            index = int(match.group("step"))
            if index <= len(steps):
                images[index] = path
            else:
                unnamed.append(path)
        missing = sorted(set(steps) - set(images))
        if missing:
            raise ValueError(f"{case_id}: missing step screenshots: {missing[:10]}")
        ordered_sources = []
        for step in steps:
            entry = image_entry(case_root, images[step], step)
            inventory.append(entry)
            ordered_sources.append(entry["source"])
        for path in unnamed:
            entry = image_entry(case_root, path, None)
            inventory.append(entry)
            ordered_sources.append(entry["source"])
        identity = template_identity(
            registry, "agent_s2_initial_recovery", case_id, "agent_s2",
            "failure_attribution_benchmark/agent_s2/gpt5.6-sol",
            annotation["case_key"], annotation["intent"].strip(),
            case_id, "agent-s2-traj-v1",
        )
        cases.append(finalize_case(
            case_id, identity, case_root, inventory, steps, ordered_sources,
            cache_root, {"mode": "q85_webp_cas", "cache_root": str(cache_root.resolve())},
        ))
    return {"cases": cases, "image_delivery": {
        "mode": "q85_webp_cas", "cache_root": str(cache_root.resolve()),
    }}


def build_uipath(base: Path, cache_root: Path, registry: dict,
                 *, package_root: Path | None = None) -> dict:
    package = dataset_package(base, "uipath", package_root)
    cases_root = package / "cases" / "unipath_130"
    annotation_path = package / "annotations" / "UniPath_完整标注.json"
    selected = (
        select_benchmark_rows(read_json(annotation_path))
        if annotation_path.is_file() else None
    )
    by_key = {}
    for case_root in sorted(path for path in cases_root.iterdir() if path.is_dir()):
        meta_path = case_root / "task_meta.json"
        if not meta_path.is_file():
            continue
        meta = read_json(meta_path)
        key = f"{meta['package']}::{meta['test_id']}"
        if key in by_key:
            raise ValueError(f"Duplicate UI Path task key: {key}")
        by_key[key] = (case_root, meta)
    cases = []
    entries = (
        [(annotation, by_key[annotation["case_key"]]) for annotation in selected]
        if selected is not None else [(None, value) for value in by_key.values()]
    )
    for annotation, (case_root, meta) in entries:
        case_id = case_root.name
        trajectory_path = case_root / "trajectory.jsonl"
        trajectory = [
            json.loads(line) for line in trajectory_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        steps = contiguous([item["step"] for item in trajectory], case_id)
        inventory = [{
            "source": "trajectory.jsonl",
            "kind": "log",
            "step": None,
            "steps": steps,
            "sha256": sha256(trajectory_path),
        }]
        images_by_step: dict[int, list[Path]] = {step: [] for step in steps}
        unnamed: list[Path] = []
        for path in sorted((case_root / "screenshots").glob("*.png")):
            match = STEP_IMAGE.fullmatch(path.name)
            if match is None:
                continue
            step = int(match.group("step"))
            if step not in images_by_step:
                unnamed.append(path)
            else:
                images_by_step[step].append(path)
        missing = sorted(step for step, paths in images_by_step.items() if not paths)
        if missing:
            raise ValueError(f"{case_id}: missing step screenshots: {missing[:10]}")
        ordered_sources = []
        for step in steps:
            for path in sorted(images_by_step[step], key=lambda item: (item.name.startswith("after_"), item.name)):
                entry = image_entry(case_root, path, step)
                inventory.append(entry)
                ordered_sources.append(entry["source"])
        for path in unnamed:
            entry = image_entry(case_root, path, None)
            inventory.append(entry)
            ordered_sources.append(entry["source"])
        identity = template_identity(
            registry, "uipath", case_id, "uipath",
            "failure_attribution_benchmark/ui_path/gpt5.6",
            annotation["case_key"] if annotation else f"{meta['package']}::{meta['test_id']}",
            meta["intent"].strip(),
            case_id, "uipath-trajectory-jsonl-v1",
        )
        cases.append(finalize_case(
            case_id, identity, case_root, inventory, steps, ordered_sources,
            cache_root, {"mode": "q85_webp_cas", "cache_root": str(cache_root.resolve())},
        ))
    return {"cases": cases, "image_delivery": {
        "mode": "q85_webp_cas", "cache_root": str(cache_root.resolve()),
    }}


def osworld_image_roles(attempt: Path) -> dict[str, dict]:
    """Map each gallery path to all capture aliases declared by step_index.json."""
    index = read_json(attempt / "step_index.json")
    grouped: dict[str, dict] = {}

    def add(image: dict, step: int | None) -> None:
        raw_path = image.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"{attempt.name}: step_index image has no path")
        relative = raw_path.replace("\\", "/")
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"{attempt.name}: non-local image path: {relative}")
        item = grouped.setdefault(relative, {"path": relative, "roles": []})
        item["roles"].append({
            "source": image.get("source"),
            "step": step if type(step) is int and step > 0 else None,
            "phase": image.get("phase"),
        })

    for step_entry in index.get("steps", []):
        step = step_entry.get("step")
        if type(step) is not int or step < 1:
            raise ValueError(f"{attempt.name}: invalid step_index step")
        for image in step_entry.get("images", []):
            add(image, step)
    for image in index.get("other_images", []):
        step = image.get("step")
        add(image, step if type(step) is int and step > 0 else None)

    for path in sorted((attempt / "raw/images").glob("*")):
        if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        relative = path.relative_to(attempt).as_posix()
        item = grouped.setdefault(relative, {"path": relative, "roles": []})
        if not item["roles"]:
            item["roles"].append({"source": None, "step": None, "phase": "unknown"})

    for relative, item in grouped.items():
        if not (attempt / relative).is_file():
            raise ValueError(f"{attempt.name}: step_index references a missing image: {relative}")
        item["sha256"] = sha256(attempt / relative)
        item["steps"] = sorted({
            role["step"] for role in item["roles"] if role.get("step") is not None
        })
    return grouped


def osworld_case_id(app: str, task_name: str, attempt_name: str) -> str:
    value = f"{app}_{task_name}"
    if attempt_name != "attempt_1":
        value += "_" + attempt_name
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value) is None:
        raise ValueError(f"OSWorld case ID is not portable: {value}")
    return value


def osworld_attempts(package: Path) -> list[tuple[str, Path]]:
    package = Path(package).resolve()
    cases_root = (package / "cases").resolve()
    manifest_path = package / "manifest.json"
    record = read_json(manifest_path)
    rows = record.get("cases") if isinstance(record, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{manifest_path}: OSWorld manifest contains no cases")
    attempts = []
    seen_paths = set()
    seen_case_ids = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{manifest_path}: OSWorld case entry is not an object")
        if row.get("state") != "ready":
            continue
        raw_path = row.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError(f"{manifest_path}: OSWorld case has no path")
        relative = Path(raw_path.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"{manifest_path}: OSWorld case path is not local: {raw_path}")
        attempt = (package / relative).resolve()
        if not attempt.is_relative_to(cases_root) or not attempt.is_dir():
            raise ValueError(f"{manifest_path}: OSWorld case directory is missing: {raw_path}")
        local = attempt.relative_to(cases_root)
        if len(local.parts) != 3:
            raise ValueError(
                f"{manifest_path}: OSWorld case path must be <app>/<task>/<attempt>: {raw_path}"
            )
        app, task_name, attempt_name = local.parts
        expected_task_id = f"{app}/{task_name}"
        if row.get("task_id") not in (None, expected_task_id):
            raise ValueError(f"{manifest_path}: OSWorld task_id differs from its path: {raw_path}")
        if row.get("attempt") not in (None, attempt_name):
            raise ValueError(f"{manifest_path}: OSWorld attempt differs from its path: {raw_path}")
        case_id = osworld_case_id(app, task_name, attempt_name)
        path_key = local.as_posix()
        if path_key in seen_paths:
            raise ValueError(f"{manifest_path}: duplicate OSWorld case path: {raw_path}")
        if case_id in seen_case_ids:
            raise ValueError(f"{manifest_path}: duplicate OSWorld case ID: {case_id}")
        seen_paths.add(path_key)
        seen_case_ids.add(case_id)
        attempts.append((case_id, attempt))
    if not attempts:
        raise ValueError(f"{manifest_path}: OSWorld manifest contains no ready cases")
    attempts.sort(key=lambda item: item[1].relative_to(cases_root).as_posix())
    return attempts


def osworld_module_directories(attempt: Path) -> list[Path]:
    raw_root = attempt / "raw/modules"
    roots = [raw_root] if raw_root.is_dir() else []
    roots.append(attempt)
    for root in roots:
        directories = sorted(
            path for path in root.iterdir()
            if path.is_dir() and OSWORLD_STEP_DIR.fullmatch(path.name)
        )
        if directories:
            return directories
    return []


def osworld_steps(attempt: Path, case_id: str) -> tuple[list[int], dict]:
    index = read_json(attempt / "step_index.json")
    entries = index.get("steps") if isinstance(index, dict) else None
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{case_id}: step_index.json contains no steps")
    steps = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"{case_id}: step_index entry is not an object")
        step = entry.get("step")
        if type(step) is not int or step < 1:
            raise ValueError(f"{case_id}: invalid step_index step")
        steps.append(step)
        modules = entry.get("modules")
        if not isinstance(modules, dict) or not modules:
            raise ValueError(f"{case_id}: step {step} has no module logs")
        for refs in modules.values():
            if not isinstance(refs, list) or not refs:
                raise ValueError(f"{case_id}: step {step} has an empty module log list")
            for ref in refs:
                raw_path = ref.get("path") if isinstance(ref, dict) else None
                if not isinstance(raw_path, str) or not raw_path.strip():
                    raise ValueError(f"{case_id}: step {step} module log has no path")
                relative = Path(raw_path.replace("\\", "/"))
                if relative.is_absolute() or ".." in relative.parts:
                    raise ValueError(f"{case_id}: module log path is not local: {raw_path}")
                path = (attempt / relative).resolve()
                if not path.is_relative_to(attempt.resolve()) or not path.is_file():
                    raise ValueError(f"{case_id}: module log is missing: {raw_path}")
    steps = contiguous(steps, case_id)
    directories = osworld_module_directories(attempt)
    if not directories:
        raise ValueError(f"{case_id}: no module step directories")
    directory_steps = contiguous([
        int(OSWORLD_STEP_DIR.fullmatch(path.name).group("step")) for path in directories
    ], case_id)
    if directory_steps != steps:
        raise ValueError(f"{case_id}: step_index and module step logs differ")
    return steps, index


def osworld_log_step(relative: str) -> int | None:
    parts = Path(relative).parts
    if len(parts) >= 3 and parts[:2] == ("raw", "modules"):
        match = OSWORLD_STEP_DIR.fullmatch(parts[2])
        if match:
            return int(match.group("step"))
    if len(parts) >= 2:
        match = OSWORLD_STEP_DIR.fullmatch(parts[0])
        if match:
            return int(match.group("step"))
        if parts[0] == "module_logs":
            match = OSWORLD_MODULE_LOG.fullmatch(parts[1])
            if match:
                return int(match.group("step"))
    return None


def stage_osworld_attempt(attempt: Path, destination: Path) -> None:
    if destination.exists() and any(destination.iterdir()):
        raise ValueError(f"OSWorld evidence destination is not empty: {destination}")
    destination.mkdir(parents=True, exist_ok=True)
    for source in sorted(attempt.rglob("*")):
        if not source.is_file():
            continue
        relative = source.relative_to(attempt).as_posix()
        if relative in OSWORLD_EXCLUDED:
            continue
        if source.suffix.lower() not in IMAGE_SUFFIXES | OSWORLD_TEXT_SUFFIXES:
            continue
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def build_osworld_mobile(base: Path, cache_root: Path, registry: dict,
                         *, package_root: Path | None = None,
                         case_ids: list[str] | None = None,
                         evidence_root: Path | None = None) -> dict:
    base = Path(base).resolve()
    package = dataset_package(base, "mobile_agent_v3", package_root)
    cases_root = package / "cases"
    if evidence_root is None:
        raise ValueError("OSWorld builds require an evidence staging directory")
    evidence_root = Path(evidence_root).resolve()
    requested = set(case_ids) if case_ids is not None else None
    cases = []
    for case_id, attempt in osworld_attempts(package):
        if requested is not None and case_id not in requested:
            continue
        task_id = attempt.parent.relative_to(cases_root).as_posix()
        instruction = read_json(attempt / "instruction.json")
        if instruction.get("task_id") != task_id:
            raise ValueError(f"{case_id}: instruction task_id differs from its path")
        text = instruction.get("instruction")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{case_id}: empty instruction")

        roles = osworld_image_roles(attempt)
        destination = evidence_root / case_id
        stage_osworld_attempt(attempt, destination)
        role_record = {
            "schema": "osworld-image-role-map-v1",
            "meaning": (
                "Rows are supplied capture aliases from step_index.json. Open the gallery source at "
                "`path`; `source`, `step`, and `phase` record the original capture semantics and do "
                "not establish task success."
            ),
            "images": [roles[path] for path in sorted(roles)],
        }
        role_path = destination / "metadata" / "image_role_map.json"
        role_path.parent.mkdir(parents=True, exist_ok=True)
        role_path.write_text(
            json.dumps(role_record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )

        steps, index = osworld_steps(attempt, case_id)
        if index.get("task_id") not in (None, task_id):
            raise ValueError(f"{case_id}: step_index task_id differs from its path")
        if index.get("attempt") not in (None, attempt.name):
            raise ValueError(f"{case_id}: step_index attempt differs from its path")

        inventory = []
        for path, item in sorted(roles.items()):
            entry = {
                "source": path,
                "kind": "image",
                "sha256": item["sha256"],
                "step": item["steps"][0] if len(item["steps"]) == 1 else None,
                "phases": sorted({
                    role.get("phase") for role in item["roles"] if role.get("phase")
                }),
            }
            if len(item["steps"]) > 1:
                entry["steps"] = item["steps"]
            phases = entry["phases"]
            if len(phases) == 1:
                entry["phase"] = phases[0]
            inventory.append(entry)
        inventory.append({
            "source": "metadata/image_role_map.json",
            "kind": "metadata",
            "sha256": sha256(role_path),
            "step": None,
        })

        for path in sorted(destination.rglob("*")):
            if not path.is_file() or path == role_path:
                continue
            relative = path.relative_to(destination).as_posix()
            if relative in roles or relative in OSWORLD_EXCLUDED:
                continue
            if path.suffix.lower() not in OSWORLD_TEXT_SUFFIXES:
                continue
            inventory.append({
                "source": relative,
                "kind": "metadata" if relative == "instruction.json" else "log",
                "sha256": sha256(path),
                "step": osworld_log_step(relative),
            })

        ordered_images = sorted(
            roles,
            key=lambda path: (
                min(roles[path]["steps"]) if roles[path]["steps"] else -1,
                sorted({(role.get("phase") or "") for role in roles[path]["roles"]}),
                path,
            ),
        )
        try:
            dataset_suffix = (
                f"{base.parent.name}/{base.name}/{package.relative_to(base).as_posix()}"
            )
        except ValueError:
            dataset_suffix = package.name
        adapter_version = "osworld-" + re.sub(
            r"[^a-z0-9]+", "-", package.name.lower(),
        ).strip("-") + "-cases-v1"
        identity = template_identity(
            registry, "mobile_agent_v3", case_id, "mobile_agent_v3",
            dataset_suffix,
            task_id, text.strip(), attempt.name, adapter_version,
        )
        cases.append(finalize_case(
            case_id, identity, destination, inventory, steps, ordered_images,
            cache_root, {"mode": "q85_webp_cas", "cache_root": str(cache_root.resolve())},
        ))
    if not cases:
        raise ValueError("Requested OSWorld cases are absent: " + ", ".join(sorted(requested or [])))
    return {"cases": cases, "image_delivery": {
        "mode": "q85_webp_cas", "cache_root": str(cache_root.resolve()),
    }}


def _agent_s4_truncate(value: str, limit: int = 16000) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + f"\n...[truncated {len(value) - limit} characters]"


def agent_s4_instruction(case_dir: Path, case: dict) -> str:
    path = case_dir / "instruction.json"
    if path.is_file():
        value = read_json(path).get("instruction", "")
    else:
        raw_dir = (case_dir / case["raw_trajectory"]).parent
        path = raw_dir / "instruction.txt"
        value = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{case_dir}: empty Agent-S4 instruction")
    value = value.replace("\r\n", "\n")
    suffix = AGENT_S4_INSTRUCTION_SUFFIX.replace("\r\n", "\n")
    if value.endswith(suffix):
        value = value[:-len(suffix)]
    else:
        marker = "This instruction is in the context of whatever is currently open or running on the computer."
        index = value.find(marker)
        if index != -1:
            value = value[:index]
    return value.strip()


def agent_s4_parse_events(case_dir: Path, raw_relative: str) -> tuple[list[tuple[int, dict]], list[int]]:
    path = case_dir / raw_relative
    if not path.is_file():
        raise ValueError(f"{case_dir}: raw trajectory is missing: {raw_relative}")
    events = []
    invalid = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            invalid.append(line_number)
            continue
        if isinstance(event, dict):
            events.append((line_number, event))
        else:
            invalid.append(line_number)
    return events, invalid


def _agent_s4_content_lines(content) -> list[str]:
    if isinstance(content, str):
        return ["TEXT:\n" + _agent_s4_truncate(content)]
    if not isinstance(content, list):
        return []
    lines = []
    for item in content:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            lines.append("TEXT:\n" + _agent_s4_truncate(item.get("text", "")))
        elif kind == "thinking":
            lines.append("THINKING:\n" + _agent_s4_truncate(item.get("thinking", "")))
        elif kind == "toolCall":
            arguments = json.dumps(item.get("arguments", {}), ensure_ascii=False, indent=2)
            lines.append(
                f"TOOL_CALL {item.get('name')} id={item.get('id')}\nARGUMENTS:\n"
                + _agent_s4_truncate(arguments)
            )
        elif kind == "image":
            lines.append(f"[IMAGE mimeType={item.get('mimeType')} bytes={len(item.get('data', ''))}]")
    return lines


def _agent_s4_sanitize_details(value):
    if isinstance(value, dict):
        return {
            key: (f"[base64 {len(item)} bytes]" if key == "data" and isinstance(item, str) and len(item) > 256
                  else _agent_s4_sanitize_details(item))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_agent_s4_sanitize_details(item) for item in value]
    return value


def _agent_s4_event_text(line_number: int, event: dict) -> str:
    kind = event.get("type")
    lines = [f"[trajectory line {line_number}] {kind}"]
    if kind == "message_end":
        message = event.get("message") or {}
        lines.append(f"role={message.get('role')} stopReason={message.get('stopReason')}")
        lines.extend(_agent_s4_content_lines(message.get("content")))
        if message.get("errorMessage"):
            lines.append("ERROR:\n" + _agent_s4_truncate(str(message["errorMessage"])))
    elif kind == "tool_execution_start":
        lines.append(f"tool={event.get('toolName')} id={event.get('toolCallId')}")
        if event.get("args") is not None:
            arguments = json.dumps(event["args"], ensure_ascii=False, indent=2)
            lines.append("ARGS:\n" + _agent_s4_truncate(arguments))
    elif kind == "tool_execution_end":
        lines.append(
            f"tool={event.get('toolName')} id={event.get('toolCallId')} isError={event.get('isError')}"
        )
        result = event.get("result")
        if isinstance(result, dict):
            lines.extend(_agent_s4_content_lines(result.get("content")))
            if result.get("details") is not None:
                details = json.dumps(_agent_s4_sanitize_details(result["details"]), ensure_ascii=False, indent=2)
                lines.append("DETAILS:\n" + _agent_s4_truncate(details))
    elif kind in {"auto_retry_start", "auto_retry_end", "compaction_start", "compaction_end"}:
        payload = {key: value for key, value in event.items() if key != "type"}
        lines.append(_agent_s4_truncate(json.dumps(payload, ensure_ascii=False)))
    elif kind == "agent_end":
        lines.append("agent_end")
    return "\n".join(lines)


def _agent_s4_step_bounds(events: list[tuple[int, dict]], entry: dict) -> tuple[int, int]:
    assistant_by_id = {}
    result_by_id = {}
    for line_number, event in events:
        if event.get("type") != "message_end":
            continue
        message = event.get("message") or {}
        if message.get("role") == "assistant":
            for item in message.get("content", []):
                if isinstance(item, dict) and item.get("type") == "toolCall":
                    assistant_by_id[item.get("id")] = line_number
        elif message.get("role") == "toolResult":
            tool_call_id = message.get("toolCallId")
            if tool_call_id:
                result_by_id[tool_call_id] = line_number
    tool_call_id = entry.get("tool_call_id")
    start_line = int(entry.get("start_line") or 1)
    end_line = int(entry.get("end_line") or start_line)
    assistant_line = assistant_by_id.get(tool_call_id)
    if assistant_line is None:
        assistant_line = start_line
        for line_number, event in reversed(events):
            if line_number >= start_line:
                continue
            message = (event.get("message") or {}) if event.get("type") == "message_end" else {}
            if message.get("role") == "assistant":
                assistant_line = line_number
                break
    result_line = result_by_id.get(tool_call_id)
    if result_line is None:
        result_line = end_line
        for line_number, event in events:
            if line_number <= end_line:
                continue
            if event.get("type") == "message_end" and (event.get("message") or {}).get("role") == "toolResult":
                result_line = line_number
                break
            if event.get("type") in ("turn_end", "agent_end"):
                result_line = line_number
                break
    return assistant_line, result_line


def agent_s4_step_log(step: int, entry: dict, events: list[tuple[int, dict]]) -> tuple[str, int]:
    assistant_line, result_line = _agent_s4_step_bounds(events, entry)
    lines = [
        f"STEP {step}",
        "tool={} tool_call_id={} raw_lines={}-{} is_error={}".format(
            entry.get("tool"), entry.get("tool_call_id"),
            entry.get("start_line"), entry.get("end_line"), entry.get("is_error"),
        ),
        "",
    ]
    for line_number, event in events:
        if assistant_line <= line_number <= result_line and event.get("type") not in {
            "message_start", "message_update", "tool_execution_update",
        }:
            lines.append(_agent_s4_event_text(line_number, event))
            lines.append("")
    images = entry.get("images") or []
    if images:
        lines.append("STEP IMAGES:")
        for image in images:
            lines.append(
                f"- {image.get('path')} locator={image.get('locator')} phase={image.get('phase')}"
            )
    return "\n".join(lines).rstrip() + "\n", result_line


def agent_s4_tail_log(events: list[tuple[int, dict]], start_line: int) -> str:
    lines = ["RUNTIME TAIL", f"after_line={start_line}", ""]
    for line_number, event in events:
        if line_number <= start_line:
            continue
        if event.get("type") in {"message_start", "message_update", "tool_execution_update"}:
            continue
        lines.append(_agent_s4_event_text(line_number, event))
        lines.append("")
    text = "\n".join(lines).rstrip() + "\n"
    return text if len(text.splitlines()) > 3 else ""


def agent_s4_stage_case(case_dir: Path, destination: Path, case: dict,
                        step_index: dict, events: list[tuple[int, dict]],
                        invalid_lines: list[int]) -> tuple[list[dict], list[int], list[str]]:
    case_dir = Path(case_dir)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    raw_relative = case["raw_trajectory"]
    raw_path = case_dir / raw_relative
    raw_dir = raw_path.parent
    metadata = destination / "metadata"
    logs = destination / "logs"
    metadata.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)

    copies = [
        (case_dir / "instruction.json", metadata / "instruction.json"),
        (case_dir / "step_index.json", metadata / "step_index.json"),
        (case_dir / "action_events.jsonl", metadata / "action_events.jsonl"),
        (case_dir / "traj.jsonl", metadata / "traj.jsonl"),
        (case_dir / "raw/run_identity.json", metadata / "run_identity.json"),
        (raw_dir / "instruction.txt", metadata / "instruction.txt"),
        (raw_dir / "env_spec.json", metadata / "env_spec.json"),
        (raw_dir / "exit_code.txt", metadata / "exit_code.txt"),
        (raw_dir / "claude_stderr.log", metadata / "claude_stderr.log"),
    ]
    for source, target in copies:
        if source.is_file() and source.stat().st_size:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)

    image_steps: dict[str, set[int]] = {}
    for entry in step_index.get("steps", []):
        for image in entry.get("images", []):
            relative = image["path"]
            source = case_dir / relative
            if not source.is_file():
                raise ValueError(f"{case_dir}: step image is missing: {relative}")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            image_steps.setdefault(relative, set()).add(int(entry["step"]))

    other_images = []
    for image in step_index.get("other_images", []):
        relative = image["path"]
        source = case_dir / relative
        if not source.is_file():
            continue
        target_name = "step_0.png" if source.name == "step_0.png" else f"initial/{source.name}"
        target = destination / target_name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        other_images.append(target_name)

    expected_files = step_index.get("files") or {}
    for relative in list(image_steps) + other_images:
        source_rel = relative if relative in expected_files else None
        if source_rel and expected_files[source_rel].get("sha256"):
            actual = sha256(destination / relative)
            if actual != expected_files[source_rel]["sha256"]:
                raise ValueError(f"{case_dir}: staged image hash mismatch: {relative}")

    steps = [int(item["step"]) for item in step_index.get("steps", [])]
    inventory = []
    result_lines = []
    for entry in step_index.get("steps", []):
        step = int(entry["step"])
        text, result_line = agent_s4_step_log(step, entry, events)
        result_lines.append(result_line)
        relative = f"logs/step_{step:03d}.txt"
        (destination / relative).write_text(text, encoding="utf-8")
        inventory.append({"source": relative, "kind": "log", "step": step,
                          "sha256": sha256(destination / relative)})

    if result_lines:
        tail = agent_s4_tail_log(events, max(result_lines))
        if tail:
            relative = "logs/runtime_tail.txt"
            (destination / relative).write_text(tail, encoding="utf-8")
            inventory.append({"source": relative, "kind": "log", "step": None,
                              "sha256": sha256(destination / relative)})

    ordered_images = []
    for relative in other_images:
        inventory.append({"source": relative, "kind": "image", "step": None,
                          "sha256": sha256(destination / relative)})
        ordered_images.append(relative)
    for relative in sorted(image_steps, key=lambda item: (min(image_steps[item]), item)):
        steps_for_image = sorted(image_steps[relative])
        entry = {"source": relative, "kind": "image", "sha256": sha256(destination / relative)}
        if len(steps_for_image) == 1:
            entry["step"] = steps_for_image[0]
        else:
            entry["step"] = None
            entry["steps"] = steps_for_image
        inventory.append(entry)
        ordered_images.append(relative)

    for target in sorted(metadata.rglob("*")):
        if not target.is_file():
            continue
        relative = target.relative_to(destination).as_posix()
        kind = "log" if relative.endswith(".log") else "metadata"
        inventory.append({"source": relative, "kind": kind, "step": None,
                          "sha256": sha256(target)})

    normalization = {
        "schema": "agent-s4-normalization-v1",
        "source_case": str(case_dir),
        "raw_trajectory": raw_relative,
        "raw_trajectory_sha256": sha256(raw_path),
        "raw_trajectory_bytes": raw_path.stat().st_size,
        "invalid_trajectory_lines": invalid_lines,
        "excluded_evidence_files": sorted(AGENT_S4_SCORE_FILES),
        "step_count": len(steps),
        "image_count": len(ordered_images),
    }
    normalization_path = metadata / "normalization.json"
    normalization_path.write_text(
        json.dumps(normalization, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    inventory.append({"source": "metadata/normalization.json", "kind": "metadata", "step": None,
                      "sha256": sha256(normalization_path)})

    return inventory, steps, ordered_images


def build_agent_s4(base: Path, cache_root: Path, registry: dict,
                   *, package_root: Path | None = None, case_ids: list[str] | None = None,
                   evidence_root: Path | None = None,
                   attribution_mode: str = "multi_cause") -> dict:
    package = dataset_package(base, "agent_s4", package_root)
    manifest_path = package / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("Agent-S4 package has no manifest.json: " + str(package))
    manifest = read_json(manifest_path)
    if manifest.get("schema_version") != 1 or manifest.get("framework") != "agent_s4":
        raise ValueError("Agent-S4 package manifest identity mismatch")
    if evidence_root is None:
        raise ValueError("Agent-S4 builds require an evidence staging directory")
    evidence_root = Path(evidence_root).resolve()
    requested = None
    if case_ids is not None:
        requested = set(case_ids)
    cases = []
    skipped = []
    for case in manifest.get("cases", []):
        task_id = str(case.get("task_id", ""))
        case_id = f"case_{task_id}"
        if requested is not None and case_id not in requested and task_id not in requested:
            continue
        if int(case.get("steps", 0)) <= 0:
            message = f"Agent-S4 case {task_id} has no tool actions"
            if requested is not None:
                raise ValueError(message)
            skipped.append({"task_id": task_id, "case_id": case_id, "reason": message})
            continue
        case_dir = (package / case["path"]).resolve()
        if not case_dir.is_relative_to(package):
            raise ValueError(f"Agent-S4 case escapes package: {case['path']}")
        step_index = read_json(case_dir / "step_index.json")
        steps = contiguous([int(item["step"]) for item in step_index.get("steps", [])], case_id)
        instruction = agent_s4_instruction(case_dir, case)
        events, invalid_lines = agent_s4_parse_events(case_dir, case["raw_trajectory"])
        destination = evidence_root / case_id
        inventory, steps, ordered_images = agent_s4_stage_case(
            case_dir, destination, case, step_index, events, invalid_lines,
        )
        dataset = "OSWorld 2.1/Agent-S4/" + str(manifest.get("trajectory_model") or "unknown")
        identity = template_identity(
            registry, "agent_s4", case_id, "agent_s4", dataset,
            task_id, instruction, str(case.get("attempt") or "unknown"),
            "osworld-v2.1-agent-s4-cases-v1",
            attribution_mode=attribution_mode,
        )
        cases.append(finalize_case(
            case_id, identity, destination, inventory, steps, ordered_images,
            cache_root, {"mode": "q85_webp_cas", "cache_root": str(cache_root.resolve())},
        ))
    if requested is not None and not cases:
        raise ValueError("Requested Agent-S4 cases are absent: " + ", ".join(sorted(requested)))
    result = {"cases": cases, "image_delivery": {
        "mode": "q85_webp_cas", "cache_root": str(cache_root.resolve()),
    }}
    if skipped:
        result["skipped_cases"] = skipped
    return result


def write_manifest(path: Path, manifest: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=DEFAULT_BASE)
    parser.add_argument("--cache-root", type=Path, default=REPO / "data/gpt56_image_cache")
    parser.add_argument("--framework", choices=("mobile", "agent_s2", "uipath", "all"), default="all")
    parser.add_argument("--out-root", type=Path, default=REPO / "data")
    args = parser.parse_args()
    registry = read_json(
        REPO / "stepwise/skills/v3/gui-trajectory-attribution/references/template-registry.json"
    )
    args.cache_root.mkdir(parents=True, exist_ok=True)
    builders = {
        "mobile": (build_mobile, "gpt56_mobile_manifest.json"),
        "agent_s2": (build_agent_s2, "gpt56_agents2_manifest.json"),
        "uipath": (build_uipath, "gpt56_uipath_manifest.json"),
    }
    names = list(builders) if args.framework == "all" else [args.framework]
    summary = {}
    for name in names:
        builder, filename = builders[name]
        manifest = builder(args.base.resolve(), args.cache_root.resolve(), registry)
        output = args.out_root / filename
        write_manifest(output, manifest)
        summary[name] = {
            "manifest": str(output.resolve()),
            "cases": len(manifest["cases"]),
            "images": sum(case["image_count"] for case in manifest["cases"]),
            "steps": sum(len(case["available_steps"]) for case in manifest["cases"]),
        }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
