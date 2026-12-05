"""Prepare and launch a GUI attribution batch from two input roots.

The bootstrap layer only orchestrates existing adapters, architecture
compilation, preflight, and the bounded batch runner. It never modifies source
cases or guesses missing dataset metadata.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "stepwise/engine"))
from dataset_paths import group_names, matching_directories, nested_directories  # noqa: E402

DEFAULT_ADAPTERS = REPO / "config/datasets/failure_attribution_benchmark.json"
DEFAULT_CACHE = REPO / "data/gpt56_image_cache"
ARCHITECTURE_BUILDER = REPO / "data/build_framework_architecture.py"
MANIFEST_BUILDER = REPO / "data/build_benchmark_manifests.py"
RUN_CASE = REPO / "stepwise/run_case.py"
RUN_BATCH = REPO / "stepwise/run_batch.py"
SCHEMA = "attribution-bootstrap-v1"
ORACLE_SCHEMA = "attribution-oracle-binding-v1"
ORACLE_FUZZY_THRESHOLD = 0.75


def read_json(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run_capture(command: list[str]) -> subprocess.CompletedProcess:
    environment = os.environ.copy()
    environment["PYTHONIOENCODING"] = "utf-8"
    environment["PYTHONUTF8"] = "1"
    return subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=environment,
    )


def atomic_json(path: Path, value: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_adapter_config(path: Path | None = None) -> list[dict]:
    config = read_json(path or DEFAULT_ADAPTERS)
    if config.get("schema") != "attribution-dataset-adapters-v1":
        raise ValueError("Unsupported dataset adapter configuration schema")
    adapters = config.get("adapters")
    if not isinstance(adapters, list) or not adapters:
        raise ValueError("Dataset adapter configuration contains no adapters")
    required = {"id", "framework", "group", "package", "cases", "builder"}
    seen = set()
    for adapter in adapters:
        if not isinstance(adapter, dict) or not required.issubset(adapter):
            raise ValueError("Dataset adapter entry is incomplete")
        if adapter["id"] in seen:
            raise ValueError("Duplicate dataset adapter id: " + str(adapter["id"]))
        annotation = adapter.get("annotation")
        if annotation is not None and (not isinstance(annotation, str) or not annotation):
            raise ValueError("Dataset adapter annotation must be a path or null")
        depth = adapter.get("case_depth", 1)
        if type(depth) is not int or depth < 1:
            raise ValueError("Dataset adapter case_depth must be a positive integer")
        mode = adapter.get("attribution_mode", "single_cause")
        if mode not in {"single_cause", "multi_cause"}:
            raise ValueError("Dataset adapter attribution_mode must be single_cause or multi_cause")
        if adapter["package"] == "*":
            manifest_name = adapter.get("package_manifest", "manifest.json")
            if not isinstance(manifest_name, str) or not manifest_name:
                raise ValueError("Wildcard dataset adapter needs a package_manifest filename")
        group_names(adapter)
        seen.add(adapter["id"])
    return adapters


def _manifest_package_matches(package: Path, adapter: dict) -> bool:
    manifest_name = adapter.get("package_manifest", "manifest.json")
    manifest_path = package / manifest_name
    try:
        if not manifest_path.is_file() or not (package / adapter["cases"]).is_dir():
            return False
        manifest = read_json(manifest_path)
    except (OSError, ValueError):
        return False
    return isinstance(manifest, dict) and manifest.get("framework") == adapter["framework"]


def _package_candidates(cases: Path, adapters: list[dict], framework: str | None):
    resolved = Path(cases).expanduser().resolve()
    candidates = []
    search = [resolved, *resolved.parents]
    for base in search:
        for adapter in adapters:
            if framework and adapter["framework"] != framework:
                continue
            if adapter["package"] == "*":
                found = []
                for base in search:
                    if _manifest_package_matches(base, adapter):
                        found.append(base)
                if resolved.is_dir():
                    try:
                        children = list(resolved.iterdir())
                    except OSError:
                        children = []
                    for child in children:
                        if not child.is_dir():
                            continue
                        if _manifest_package_matches(child, adapter):
                            found.append(child)
                        try:
                            grandchildren = list(child.iterdir())
                        except OSError:
                            grandchildren = []
                        for grandchild in grandchildren:
                            if grandchild.is_dir() and _manifest_package_matches(grandchild, adapter):
                                found.append(grandchild)
                for package in found:
                    annotation = package / adapter["annotation"] if adapter.get("annotation") else None
                    case_root = package / adapter["cases"]
                    candidates.append((adapter, package.parent.parent, package, case_root, annotation))
                continue
            packages = (
                [base] if base.name.casefold() == adapter["package"].casefold()
                else matching_directories(base, (adapter["package"],))
            )
            accepted_groups = {name.casefold() for name in group_names(adapter)}
            for package in packages:
                group = package.parent
                annotation = package / adapter["annotation"] if adapter.get("annotation") else None
                case_root = package / adapter["cases"]
                relevant = (
                    resolved == base or resolved == package or resolved == group
                    or resolved == case_root or resolved == case_root.parent
                    or resolved.is_relative_to(case_root)
                )
                if (relevant and group.name.casefold() in accepted_groups
                        and case_root.is_dir()):
                    candidates.append((adapter, group.parent, package, case_root, annotation))
    # Also accept a dataset root containing <group>/<package>.
    for adapter in adapters:
        if framework and adapter["framework"] != framework:
            continue
        if adapter["package"] == "*":
            continue
        for group in matching_directories(resolved, group_names(adapter)):
            for package in matching_directories(group, (adapter["package"],)):
                annotation = package / adapter["annotation"] if adapter.get("annotation") else None
                case_root = package / adapter["cases"]
                if case_root.is_dir():
                    candidates.append((adapter, resolved, package, case_root, annotation))

    unique = []
    seen = set()
    for candidate in candidates:
        key = (candidate[0]["id"], str(candidate[2].resolve()))
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def discover_layouts(cases: Path, adapters: list[dict], framework: str | None = None) -> list[dict]:
    candidates = _package_candidates(cases, adapters, framework)
    if not candidates:
        known = ", ".join(
            f"{item['framework']} ({item['group']}/{item['package']}/{item['cases']})"
            for item in adapters if not framework or item["framework"] == framework
        )
        raise ValueError(
            "No supported dataset layout was recognized. Provide the cases directory "
            "inside a registered layout, or add a dataset adapter. Known layouts: " + known
        )
    layouts = []
    for adapter, dataset_base, package, case_root, annotation in candidates:
        case_dirs = nested_directories(case_root, adapter.get("case_depth", 1))
        layouts.append({
            "adapter": adapter["id"],
            "framework": adapter["framework"],
            "builder": adapter["builder"],
            "attribution_mode": adapter.get("attribution_mode", "single_cause"),
            "cases_root": str(case_root.resolve()),
            "package_root": str(package.resolve()),
            "dataset_base": str(dataset_base.resolve()),
            "annotation": str(annotation.resolve()) if annotation is not None else None,
            "case_directories": len(case_dirs),
        })
    return layouts


def _ambiguous_layout_error(layouts: list[dict]) -> ValueError:
    labels = ", ".join(f"{layout['adapter']}={layout['package_root']}" for layout in layouts)
    return ValueError("Dataset layout is ambiguous: " + labels)


def detect_layout(cases: Path, adapters: list[dict], framework: str | None = None) -> dict:
    layouts = discover_layouts(cases, adapters, framework)
    if len(layouts) > 1:
        raise _ambiguous_layout_error(layouts)
    return layouts[0]


def resolve_layout(cases: Path, adapters: list[dict], framework: str | None,
                   code: Path | None) -> dict:
    """Use the code pack to disambiguate a multi-framework dataset root."""
    layouts = discover_layouts(cases, adapters, framework)
    if len(layouts) == 1:
        return layouts[0]
    if code is None:
        raise _ambiguous_layout_error(layouts)
    matches = []
    failures = []
    for layout in layouts:
        try:
            resolve_architecture_repo(code, layout["framework"])
        except (OSError, ValueError) as exc:
            failures.append(f"{layout['framework']}: {exc}")
        else:
            matches.append(layout)
    if len(matches) == 1:
        return matches[0]
    labels = ", ".join(layout["framework"] for layout in matches or layouts)
    detail = "; ".join(failures[-3:])
    if not matches:
        raise ValueError(
            "Dataset has multiple supported layouts, but the code path matches none of their packs: "
            + ", ".join(layout["framework"] for layout in layouts) + ("; " + detail if detail else "")
        )
    raise ValueError("Dataset layout remains ambiguous after code-path matching: " + labels + ("; " + detail if detail else ""))


def select_manifest_cases(manifest: dict, case_ids: list[str] | None) -> dict:
    cases = manifest.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("Generated manifest contains no cases")
    available = [case.get("case_id") for case in cases]
    if any(not isinstance(case_id, str) or not case_id for case_id in available):
        raise ValueError("Generated manifest contains an invalid case_id")
    if len(set(available)) != len(available):
        raise ValueError("Generated manifest contains duplicate case IDs")
    if case_ids is None:
        return manifest
    requested = list(case_ids)
    if len(set(requested)) != len(requested):
        raise ValueError("Requested case IDs contain duplicates")
    missing = sorted(set(requested) - set(available))
    if missing:
        raise ValueError("Requested cases are absent from the generated manifest: " + ", ".join(missing))
    selected = set(requested)
    result = dict(manifest)
    result["cases"] = [case for case in cases if case["case_id"] in selected]
    return result


def _normalized_oracle_text(value) -> str:
    if not isinstance(value, str):
        return ""
    for character in '“”"「」‘’':
        value = value.replace(character, "")
    return re.sub(r"\s+", "", value)


def _canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _oracle_entries(value) -> list[dict]:
    if isinstance(value, dict) and isinstance(value.get("tasks"), list):
        items = value["tasks"]
    elif isinstance(value, list):
        items = value
    elif isinstance(value, dict) and any(
        key in value for key in ("task_id", "intent", "oracle_final", "checkpoints")
    ):
        items = [value]
    elif isinstance(value, dict) and value and all(isinstance(item, dict) for item in value.values()):
        items = list(value.values())
    else:
        raise ValueError("Oracle JSON must contain a task list, task object, or task mapping")
    entries = []
    for position, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Oracle task {position} is not an object")
        if not any(
            isinstance(item.get(key), str) and item.get(key).strip()
            for key in ("task_id", "intent")
        ):
            raise ValueError(f"Oracle task {position} has neither task_id nor intent")
        entries.append(item)
    if not entries:
        raise ValueError("Oracle JSON contains no tasks")
    identifiers = [
        entry["task_id"] for entry in entries
        if isinstance(entry.get("task_id"), str) and entry["task_id"]
    ]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("Oracle JSON contains duplicate task_id values")
    return entries


def _load_oracle_file(path: Path) -> tuple[list[dict], str]:
    payload = path.read_bytes()
    try:
        value = json.loads(payload.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Oracle JSON is not valid UTF-8 JSON: " + str(path)) from exc
    return _oracle_entries(value), hashlib.sha256(payload).hexdigest()


def _oracle_set_digest(files: list[dict]) -> str:
    digest = hashlib.sha256()
    for item in files:
        digest.update(item["relative"].encode("utf-8"))
        digest.update(b"\0")
        digest.update(item["sha256"].encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def load_oracle(path: Path) -> tuple[list[dict], dict]:
    """Load a task aggregate JSON or a directory of per-task Oracle JSON files."""
    path = Path(path).expanduser().resolve()
    if not path.exists():
        raise ValueError("Oracle input does not exist: " + str(path))
    if path.is_file():
        entries, source_sha256 = _load_oracle_file(path)
        source = {
            "path": str(path),
            "relative": path.name,
            "sha256": source_sha256,
        }
        return entries, {
            "schema": "oracle-input-set-v1",
            "kind": "file",
            "path": str(path),
            "sha256": source_sha256,
            "files": [source],
            "entry_sources": [source for _ in entries],
        }
    if not path.is_dir():
        raise ValueError("Oracle input is neither a file nor a directory: " + str(path))

    files = sorted(
        (candidate for candidate in path.rglob("*.json") if candidate.is_file()),
        key=lambda candidate: candidate.relative_to(path).as_posix().casefold(),
    )
    if not files:
        raise ValueError("Oracle directory contains no JSON files: " + str(path))

    entries = []
    entry_sources = []
    sources = []
    seen_task_ids = {}
    for file_path in files:
        file_entries, source_sha256 = _load_oracle_file(file_path)
        source = {
            "path": str(file_path),
            "relative": file_path.relative_to(path).as_posix(),
            "sha256": source_sha256,
            "tasks": len(file_entries),
        }
        sources.append(source)
        for entry in file_entries:
            task_id = entry.get("task_id")
            if isinstance(task_id, str) and task_id:
                previous = seen_task_ids.get(task_id)
                if previous is not None:
                    raise ValueError(
                        "Oracle directory contains duplicate task_id "
                        f"{task_id}: {previous} and {source['relative']}"
                    )
                seen_task_ids[task_id] = source["relative"]
            entries.append(entry)
            entry_sources.append(source)
    return entries, {
        "schema": "oracle-input-set-v1",
        "kind": "directory",
        "path": str(path),
        "sha256": _oracle_set_digest(sources),
        "files": sources,
        "entry_sources": entry_sources,
    }


def _case_ordinal(case: dict) -> int | None:
    identity = case.get("identity") if isinstance(case.get("identity"), dict) else {}
    for value in (case.get("case_id"), identity.get("task_id"), identity.get("id")):
        if isinstance(value, str):
            match = re.match(r"^(?:case|unipath)_(\d+)(?:_|$)", value)
            if match:
                return int(match.group(1))
            match = re.search(r"(\d+)$", value)
            if match:
                return int(match.group(1))
    return None


def _case_intent(case: dict) -> str:
    identity = case.get("identity") if isinstance(case.get("identity"), dict) else {}
    value = identity.get("instruction")
    return value if isinstance(value, str) else ""


def _oracle_candidates(case: dict, entries: list[dict], entry_texts: list[str],
                       case_text: str) -> tuple[list[int], str]:
    identity = case.get("identity") if isinstance(case.get("identity"), dict) else {}
    task_ids = {
        value for value in (
            case.get("case_id"), identity.get("task_id"), identity.get("id"),
        ) if isinstance(value, str) and value
    }
    candidates = [
        index for index, entry in enumerate(entries)
        if entry.get("task_id") in task_ids
    ]
    if candidates:
        return candidates, "task_id"
    identity_task_id = identity.get("task_id")
    authoritative = (
        isinstance(identity_task_id, str) and bool(identity_task_id.strip())
        and ("::" in identity_task_id or "/" in identity_task_id)
    )
    if authoritative:
        return [], "task_id_missing"
    if not case_text:
        return [], "none"
    candidates = [index for index, text in enumerate(entry_texts) if text == case_text]
    if candidates:
        return candidates, "intent"
    best = 0.0
    best_candidates = []
    for index, text in enumerate(entry_texts):
        if not text:
            continue
        ratio = difflib.SequenceMatcher(None, case_text, text).ratio()
        if ratio > best:
            best, best_candidates = ratio, [index]
        elif ratio == best:
            best_candidates.append(index)
    if best >= ORACLE_FUZZY_THRESHOLD:
        return best_candidates, "fuzzy_intent"
    return [], "none"


def bind_oracle_to_cases(cases: list[dict], entries: list[dict], source: Path,
                         source_sha256: str,
                         entry_sources: list[dict] | None = None) -> dict:
    source = Path(source).expanduser().resolve()
    if entry_sources is not None and len(entry_sources) != len(entries):
        raise ValueError("Oracle entry source count differs from its task count")
    entry_texts = [_normalized_oracle_text(entry.get("intent", "")) for entry in entries]
    case_texts = [_normalized_oracle_text(_case_intent(case)) for case in cases]
    groups: dict[str, list[int]] = {}
    for index, text in enumerate(case_texts):
        if text:
            groups.setdefault(text, []).append(index)
    ranks = {}
    for indexes in groups.values():
        ordered = sorted(indexes, key=lambda index: (_case_ordinal(cases[index]) or 0, index))
        for rank, index in enumerate(ordered, 1):
            ranks[index] = rank
    used: dict[int, str] = {}
    matched = []
    unmatched_cases = []
    for index, case in enumerate(cases):
        candidates, method = _oracle_candidates(case, entries, entry_texts, case_texts[index])
        if len(candidates) > 1:
            ordinal = _case_ordinal(case)
            exact = [item for item in candidates if ordinal is not None and item + 1 == ordinal]
            if len(exact) == 1:
                candidates = exact
                method += "+ordinal"
            else:
                rank = ranks.get(index)
                if rank is not None and 1 <= rank <= len(candidates):
                    candidates = [candidates[rank - 1]]
                    method += "+intent_order"
        if not candidates:
            ordinal = _case_ordinal(case)
            if not case_texts[index] and ordinal is not None and 1 <= ordinal <= len(entries):
                candidates = [ordinal - 1]
                method = "ordinal"
        if not candidates:
            unmatched_cases.append({
                "case_id": case.get("case_id"),
                "case_number": _case_ordinal(case),
                "task_id": "",
                "app": "",
                "match_method": "",
                "status": "case_only",
            })
            continue
        if len(candidates) != 1:
            raise ValueError(
                "Oracle JSON cannot be matched uniquely to case "
                + str(case.get("case_id"))
                + "; provide a task_id or a unique instruction"
            )
        entry_index = candidates[0]
        entry = entries[entry_index]
        task_id = entry.get("task_id") or f"oracle_task_{entry_index + 1}"
        if entry_index in used:
            raise ValueError(
                "Oracle task " + str(task_id) + " matched multiple cases: "
                + used[entry_index] + ", " + str(case.get("case_id"))
            )
        used[entry_index] = str(case.get("case_id"))
        entry_sha256 = _digest_text(_canonical_json(entry))
        entry_source = entry_sources[entry_index] if entry_sources is not None else None
        case_source = Path(entry_source["path"]).resolve() if entry_source else source
        case_source_sha256 = entry_source["sha256"] if entry_source else source_sha256
        case["oracle"] = {
            "schema": ORACLE_SCHEMA,
            "source": str(case_source),
            "source_sha256": case_source_sha256,
            "source_set": str(source),
            "source_set_sha256": source_sha256,
            "task_id": task_id,
            "entry_sha256": entry_sha256,
            "match_method": method,
            "entry": entry,
        }
        matched.append({
            "case_id": case.get("case_id"),
            "case_number": _case_ordinal(case),
            "task_id": task_id,
            "app": entry.get("app", ""),
            "oracle_source": str(case_source),
            "match_method": method,
            "status": "matched",
            "entry_sha256": entry_sha256,
        })
    unmatched = [
        {
            "case_id": "",
            "case_number": "",
            "task_id": entry.get("task_id") or f"oracle_task_{index + 1}",
            "app": entry.get("app", ""),
            "oracle_source": str(Path(entry_sources[index]["path"]).resolve())
            if entry_sources is not None else str(source),
            "match_method": "",
            "status": "oracle_only",
            "ordinal": index + 1,
        }
        for index, entry in enumerate(entries) if index not in used
    ]
    return {
        "schema": "oracle-binding-summary-v1",
        "source": str(source),
        "source_sha256": source_sha256,
        "source_files": entry_sources and sorted({
            item["relative"] for item in entry_sources
        }) or [source.name],
        "tasks": len(entries),
        "matched_cases": len(matched),
        "unmatched_case_count": len(unmatched_cases),
        "matched": matched,
        "unmatched_cases": unmatched_cases,
        "unmatched_tasks": unmatched,
    }


def write_oracle_mapping(path: Path, summary: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = (list(summary.get("matched", [])) + list(summary.get("unmatched_cases", []))
            + list(summary.get("unmatched_tasks", [])))
    fields = [
        "case", "case_number", "task_id", "app", "oracle_source",
        "match_method", "status",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({
                "case": row.get("case_id", ""),
                "case_number": row.get("case_number", ""),
                "task_id": row.get("task_id", ""),
                "app": row.get("app", ""),
                "oracle_source": row.get("oracle_source", ""),
                "match_method": row.get("match_method", ""),
                "status": row.get("status", ""),
            })


def load_manifest_builder():
    spec = importlib.util.spec_from_file_location("bootstrap_manifest_builder", MANIFEST_BUILDER)
    if spec is None or spec.loader is None:
        raise RuntimeError("Cannot load benchmark manifest builder")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_manifest(layout: dict, cache_root: Path, case_ids: list[str] | None = None,
                   evidence_root: Path | None = None) -> dict:
    module = load_manifest_builder()
    registry = read_json(
        REPO / "stepwise/skills/v3/gui-trajectory-attribution/references/template-registry.json"
    )
    builders = {
        "mobile": module.build_mobile,
        "agent_s2": module.build_agent_s2,
        "uipath": module.build_uipath,
        "osworld_mobile": module.build_osworld_mobile,
        "agent_s4": module.build_agent_s4,
    }
    builder = builders.get(layout["builder"])
    if builder is None:
        raise ValueError("Unsupported manifest builder: " + str(layout["builder"]))
    options = {"package_root": Path(layout["package_root"])}
    if layout["builder"] in ("osworld_mobile", "agent_s4"):
        if evidence_root is None:
            raise ValueError("OSWorld manifests require an empty evidence staging directory")
        options.update(case_ids=case_ids, evidence_root=Path(evidence_root).resolve())
    if layout["builder"] == "agent_s4":
        options["attribution_mode"] = layout.get("attribution_mode", "single_cause")
    manifest = builder(Path(layout["dataset_base"]), cache_root.resolve(), registry, **options)
    return select_manifest_cases(manifest, case_ids)


def resolve_source_repo(code: Path, source_roots: list[str]) -> Path:
    """Find the repository root in a wrapper directory without using framework names."""
    code = Path(code).expanduser().resolve()
    if not code.is_dir():
        raise ValueError("Code repository path is not a directory: " + str(code))
    roots = [Path(value) for value in source_roots if value]
    if not roots:
        return code

    def matches(directory: Path) -> bool:
        return any((directory / root).is_dir() for root in roots)

    if matches(code):
        return code
    candidates = []
    for child in sorted(code.iterdir()):
        if not child.is_dir() or child.name.startswith(".") or child.name == "node_modules":
            continue
        if matches(child):
            candidates.append(child)
            continue
        for grandchild in sorted(child.iterdir()):
            if (grandchild.is_dir() and not grandchild.name.startswith(".")
                    and grandchild.name != "node_modules" and matches(grandchild)):
                candidates.append(grandchild)
    if len(candidates) == 1:
        return candidates[0].resolve()
    if not candidates:
        raise ValueError(
            "Cannot find the framework repository root under the supplied code path. "
            "Expected one of these source roots: " + ", ".join(source_roots)
        )
    raise ValueError(
        "Code path contains multiple possible repository roots: "
        + ", ".join(str(path) for path in candidates)
    )


def resolve_architecture_repo(code: Path, framework: str, pack: Path | None = None,
                              source_roots: list[str] | None = None) -> tuple[Path, Path]:
    pack_path = (pack or REPO / "config/frameworks" / framework / "pack.json").resolve()
    configuration = read_json(pack_path)
    architecture = configuration.get("architecture") or {}
    roots = source_roots or architecture.get("source_roots") or []
    return resolve_source_repo(code, roots), pack_path


def build_architecture(manifest: Path, manifest_out: Path, architecture_out: Path,
                       framework: str, *, code: Path | None, pack: Path | None, mode: str | None,
                       manual_overview: Path | None, revision: str | None,
                       source_roots: list[str] | None) -> dict:
    command = [
        sys.executable,
        str(ARCHITECTURE_BUILDER),
        "--framework", framework,
        "--out", str(architecture_out),
        "--manifest", str(manifest),
        "--manifest-out", str(manifest_out),
    ]
    if mode:
        command += ["--mode", mode]
    if pack:
        command += ["--pack", str(pack)]
    if code:
        command += ["--repo", str(code)]
    if manual_overview:
        command += ["--manual-overview", str(manual_overview)]
    if revision:
        command += ["--revision", revision]
    for source_root in source_roots or []:
        command += ["--source-root", source_root]
    completed = run_capture(command)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise RuntimeError("Architecture compilation failed: " + detail[-2000:])
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Architecture compiler returned unexpected output") from exc


def _require_empty_output(path: Path) -> None:
    if path.exists():
        if not path.is_dir():
            raise ValueError("Output path exists and is not a directory: " + str(path))
        if any(path.iterdir()):
            raise ValueError("Output directory is not empty; use a new directory: " + str(path))
    path.mkdir(parents=True, exist_ok=True)


def prepare(args) -> dict:
    adapters = load_adapter_config(args.adapters)
    layout = resolve_layout(args.cases, adapters, args.framework, args.code)
    output = args.out.expanduser().resolve()
    pack = (args.pack or REPO / "config/frameworks" / layout["framework"] / "pack.json").resolve()
    configuration = read_json(pack) if pack.is_file() else {"architecture": {}}
    configured_mode = (configuration.get("architecture") or {}).get("mode", "generated")
    mode = args.mode or configured_mode
    code = None
    if mode == "generated":
        if args.code is None:
            raise ValueError("--code is required unless --mode manual is selected")
        code, pack = resolve_architecture_repo(
            args.code, layout["framework"], pack, args.source_roots,
        )
    elif mode == "manual" and args.code is not None:
        code = args.code.expanduser().resolve()
    if mode == "manual" and args.manual_overview is None:
        default_overview = pack.parent / "manual-overview.md"
        if not default_overview.is_file():
            raise ValueError("--manual-overview is required for manual architecture mode")

    _require_empty_output(output)
    inputs = output / "inputs"
    inputs.mkdir(parents=True, exist_ok=True)
    manifest_options = {}
    if layout["builder"] in ("osworld_mobile", "agent_s4"):
        manifest_options["evidence_root"] = output / "evidence"
    manifest = build_manifest(
        layout, args.cache_root.expanduser().resolve(), args.case_ids, **manifest_options,
    )
    oracle_path = getattr(args, "oracle", None)
    oracle_summary = None
    if oracle_path is not None:
        entries, oracle_input = load_oracle(oracle_path)
        oracle_sha256 = oracle_input["sha256"]
        oracle_summary = bind_oracle_to_cases(
            manifest["cases"], entries, Path(oracle_input["path"]), oracle_sha256,
            entry_sources=oracle_input["entry_sources"],
        )
        write_json(inputs / "oracle_binding.json", oracle_summary)
        write_oracle_mapping(inputs / "oracle_mapping.csv", oracle_summary)
    manifest_path = inputs / "prediction_manifest.json"
    bound_manifest_path = inputs / "run_manifest.json"
    write_json(manifest_path, manifest)

    architecture_dir = output / "architecture" / layout["framework"]
    architecture = build_architecture(
        manifest_path, bound_manifest_path, architecture_dir, layout["framework"],
        code=code, pack=pack, mode=mode,
        manual_overview=args.manual_overview.expanduser().resolve() if args.manual_overview else None,
        revision=args.revision, source_roots=args.source_roots,
    )
    bound_manifest = read_json(bound_manifest_path)
    cases = [case["case_id"] for case in bound_manifest["cases"]]
    binding = bound_manifest.get("framework_architecture")
    if binding is None:
        binding = (bound_manifest.get("framework_architectures") or {}).get(layout["framework"])
    record = {
        "schema": SCHEMA,
        "status": "prepared",
        "framework": layout["framework"],
        "adapter": layout["adapter"],
        "input": {
            "cases": str(args.cases.expanduser().resolve()),
            "code": str(args.code.expanduser().resolve()) if args.code else None,
            "code_root": str(code) if code else None,
            "oracle": str(Path(oracle_path).expanduser().resolve()) if oracle_path else None,
            "oracle_input_set": oracle_input if oracle_path else None,
            "case_scope": cases,
        },
        "layout": layout,
        "manifest": {
            "path": str(bound_manifest_path.resolve()),
            "sha256": sha256(bound_manifest_path),
            "cases": len(cases),
            "prediction_manifest": str(manifest_path.resolve()),
        },
        "architecture": {
            "path": str(architecture_dir.resolve()),
            "binding": binding,
            "mode": architecture.get("mode"),
            "repo_revision": architecture.get("repo_revision"),
        },
        "oracle": oracle_summary,
        "options": {
            "jobs": args.jobs,
            "wall_seconds": args.wall,
            "execution_backend": "flux_native",
        },
        "notes": [
            "The manifest contains evidence, image references, and only an optional caller-supplied oracle task reference; it contains no human scoring GT or prior predictions.",
            "The architecture is a frozen framework-understanding input, not attempt evidence.",
            "A prepared session can be resumed only by using the same manifest digest.",
        ],
    }
    if args.preflight:
        if not cases:
            raise ValueError("Cannot preflight an empty case scope")
        preflight_out = output / "preflight" / cases[0]
        command = [
            sys.executable, str(RUN_CASE), "--manifest", str(bound_manifest_path),
            "--case", cases[0], "--out", str(preflight_out), "--preflight",
        ]
        completed = run_capture(command)
        record["preflight"] = {
            "case_id": cases[0],
            "output": str(preflight_out.resolve()),
            "returncode": completed.returncode,
            "stdout": completed.stdout[-2000:],
            "stderr": completed.stderr[-2000:],
        }
        if completed.returncode != 0:
            record["status"] = "preflight_failed"
            atomic_json(output / "bootstrap.json", record)
            raise RuntimeError("Preflight failed: " + (completed.stderr or completed.stdout).strip()[-2000:])

    atomic_json(output / "bootstrap.json", record)
    return record


def inspect(args) -> dict:
    layout = resolve_layout(
        args.cases, load_adapter_config(args.adapters), args.framework, args.code,
    )
    result = {
        "schema": "attribution-bootstrap-inspection-v1",
        "status": "ready",
        "layout": layout,
        "selection": "The registered adapter determines case scope; generated manifests never receive human GT.",
        "scope_note": "layout.case_directories counts directories; prepare reports the exact adapter-selected manifest scope.",
        "next": "Run the prepare subcommand with --code and --out.",
    }
    if args.code is not None:
        repo, pack = resolve_architecture_repo(args.code, layout["framework"], args.pack)
        result["code"] = {
            "input": str(args.code.expanduser().resolve()),
            "repo_root": str(repo),
            "pack": str(pack),
        }
    return result


def run_prepared(args) -> int:
    prepared = args.prepared.expanduser().resolve()
    record = read_json(prepared / "bootstrap.json")
    if record.get("schema") != SCHEMA or record.get("status") != "prepared":
        raise ValueError("Prepared session is not in a runnable state")
    manifest = Path(record["manifest"]["path"]).resolve()
    if sha256(manifest) != record["manifest"]["sha256"]:
        raise ValueError("Prepared manifest changed after bootstrap")
    batch_out = (args.batch_out or prepared / "batch").expanduser().resolve()
    command = [
        sys.executable, str(RUN_BATCH), "--manifest", str(manifest),
        "--out", str(batch_out), "--jobs", str(args.jobs), "--wall", str(args.wall),
        "--max-attempts", str(getattr(args, "max_attempts", 3)),
    ]
    if args.case_ids:
        command += ["--cases", *args.case_ids]
    if args.resume:
        command += ["--resume"]
    if args.stop_on_invalid:
        command += ["--stop-on-invalid"]
    return subprocess.run(command).returncode


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    subparsers = root.add_subparsers(dest="command", required=True)

    inspect_parser = subparsers.add_parser("inspect", help="Recognize an input layout without writing files")
    inspect_parser.add_argument("--cases", required=True, type=Path)
    inspect_parser.add_argument("--code", type=Path)
    inspect_parser.add_argument("--framework", choices=("mobile_agent_v3", "agent_s2", "uipath", "agent_s4"))
    inspect_parser.add_argument("--adapters", type=Path)
    inspect_parser.add_argument("--pack", type=Path)
    inspect_parser.set_defaults(handler=inspect)

    prepare_parser = subparsers.add_parser("prepare", help="Build a manifest, architecture binding, and optional preflight")
    prepare_parser.add_argument("--cases", required=True, type=Path)
    prepare_parser.add_argument("--code", type=Path)
    prepare_parser.add_argument("--out", required=True, type=Path)
    prepare_parser.add_argument("--framework", choices=("mobile_agent_v3", "agent_s2", "uipath", "agent_s4"))
    prepare_parser.add_argument("--adapters", type=Path)
    prepare_parser.add_argument("--pack", type=Path)
    prepare_parser.add_argument("--mode", choices=("generated", "manual"))
    prepare_parser.add_argument("--manual-overview", type=Path)
    prepare_parser.add_argument("--revision")
    prepare_parser.add_argument("--source-root", dest="source_roots", action="append")
    prepare_parser.add_argument("--cache-root", type=Path, default=DEFAULT_CACHE)
    prepare_parser.add_argument(
        "--oracle", type=Path,
        help="Optional aggregate Oracle JSON or a directory of Oracle JSON files; "
             "each selected case is bound only to its task-level checkpoints",
    )
    prepare_parser.add_argument("--case-id", dest="case_ids", action="append")
    prepare_parser.add_argument("--preflight", action="store_true")
    prepare_parser.add_argument("--jobs", type=int, choices=range(1, 6), default=1)
    prepare_parser.add_argument("--wall", type=int, default=3600)
    prepare_parser.set_defaults(handler=prepare)

    run_parser = subparsers.add_parser("run", help="Run a prepared session with the bounded batch runner")
    run_parser.add_argument("--prepared", required=True, type=Path)
    run_parser.add_argument("--batch-out", type=Path)
    run_parser.add_argument("--case-id", dest="case_ids", action="append")
    run_parser.add_argument("--jobs", type=int, choices=range(1, 6), default=1)
    run_parser.add_argument("--wall", type=int, default=3600)
    run_parser.add_argument("--max-attempts", type=int, choices=range(1, 11), default=3)
    run_parser.add_argument("--resume", action="store_true")
    run_parser.add_argument("--stop-on-invalid", action="store_true")
    run_parser.set_defaults(handler=run_prepared)
    return root


def main() -> int:
    args = parser().parse_args()
    if args.command == "run":
        return args.handler(args)
    print(json.dumps(args.handler(args), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
