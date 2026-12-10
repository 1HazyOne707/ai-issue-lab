"""Versioned multi-language adapter contract.

This release adds a narrowly scoped GitHub Actions workflow YAML adapter because
the repository contains real workflow YAML. It is not a general-purpose YAML
parser and does not analyze shell commands as a programming language.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Protocol

from scripts.repository_index import SCHEMA_VERSION as PYTHON_INDEX_SCHEMA, index_repository

ADAPTER_CONTRACT_VERSION = "1.0"
WORKFLOW_ADAPTER_VERSION = "1.0"
DEFAULT_MAX_WORKFLOW_BYTES = 250_000
DEFAULT_MAX_WORKFLOW_FILES = 500


class LanguageAdapter(Protocol):
    language_id: str
    adapter_version: str

    def index(self, repository_root: Path, repository_id: str, revision: str) -> dict[str, Any]:
        """Return language-specific evidence with independent coverage."""


class PythonAstAdapter:
    language_id = "python"
    adapter_version = PYTHON_INDEX_SCHEMA

    def index(self, repository_root: Path, repository_id: str, revision: str) -> dict[str, Any]:
        return index_repository(
            repository_root, repository_id=repository_id, revision=revision
        )


def _strip_comment(line: str) -> str:
    quote = None
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quote == '"':
            escaped = True
            continue
        if quote:
            if char == quote:
                quote = None
            continue
        if char in {"'", '"'}:
            quote = char
        elif char == "#" and (index == 0 or line[index - 1].isspace()):
            return line[:index].rstrip()
    return line.rstrip()


def _scalar(value: str) -> Any:
    value = value.strip()
    if not value:
        return ""
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        return [_scalar(part) for part in inner.split(",") if part.strip()]
    if value.startswith('"') and value.endswith('"'):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value[1:-1]
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    if value in {"true", "false"}:
        return value == "true"
    if value in {"null", "~"}:
        return None
    return value


def _field(text: str) -> tuple[str, str] | None:
    if ":" not in text:
        return None
    key, value = text.split(":", 1)
    key = key.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", key):
        return None
    return key, value.strip()


def _needs(value: str) -> list[str]:
    parsed = _scalar(value)
    if isinstance(parsed, list):
        return [str(item) for item in parsed]
    if parsed in ("", None):
        return []
    return [str(parsed)]


def _parse_workflow(path: str, text: str) -> dict[str, Any]:
    lines = text.splitlines()
    workflow: dict[str, Any] = {
        "path": path, "name": None, "triggers": [],
        "jobs": [], "unsupported": [], "opaque_top_level": {},
        "parser": "github-actions-yaml-subset-1",
    }
    jobs: list[dict[str, Any]] = []
    current_job: dict[str, Any] | None = None
    current_step: dict[str, Any] | None = None
    in_jobs = False
    in_on = False
    in_steps = False
    needs_pending = False
    i = 0

    def flush_step() -> None:
        nonlocal current_step
        if current_job is not None and current_step is not None:
            current_step["ordinal"] = len(current_job["steps"]) + 1
            current_job["steps"].append(current_step)
        current_step = None

    def flush_job() -> None:
        nonlocal current_job, in_steps, needs_pending
        flush_step()
        if current_job is not None:
            jobs.append(current_job)
        current_job = None
        in_steps = False
        needs_pending = False

    while i < len(lines):
        raw = lines[i]
        clean = _strip_comment(raw)
        i += 1
        if not clean.strip():
            continue
        indent = len(clean) - len(clean.lstrip(" "))
        body = clean.lstrip(" ")

        if re.search(r"(^|\s)(?:&[A-Za-z0-9_-]+|\*[A-Za-z0-9_-]+|![A-Za-z0-9_-]+)", body) or body.startswith("<<:"):
            workflow["unsupported"].append({"line": i, "construct": "yaml_anchor_alias_tag_or_merge"})
            continue

        if indent == 0:
            in_on = False
            if body.startswith("name:"):
                workflow["name"] = _scalar(body.split(":", 1)[1])
                in_jobs = False
                continue
            if body == "on:":
                in_on = True
                in_jobs = False
                continue
            if body == "jobs:":
                in_jobs = True
                continue
            top_key = body.split(":", 1)[0].strip()
            if top_key in {"permissions", "concurrency", "defaults", "env"} and body.endswith(":"):
                workflow["opaque_top_level"][top_key] = {"line": i, "status": "opaque"}
            elif top_key not in {"permissions", "concurrency", "defaults", "env"}:
                workflow["unsupported"].append({"line": i, "construct": f"unsupported_top_level_field:{top_key}"})
            in_jobs = False
            continue

        if in_on and indent == 2:
            event = body.split(":", 1)[0].strip()
            if event:
                workflow["triggers"].append(event)
            continue

        if not in_jobs:
            continue

        if indent == 2 and body.endswith(":") and not body.startswith("-"):
            flush_job()
            job_id = body[:-1].strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
                workflow["unsupported"].append({"line": i, "construct": "unsupported_job_key"})
                continue
            current_job = {
                "id": job_id, "name": None, "runs_on": None, "needs": [],
                "needs_line": None, "steps": [], "path": path, "line": i, "opaque_fields": {},
            }
            continue

        if current_job is None:
            workflow["unsupported"].append({"line": i, "construct": "content_outside_job"})
            continue

        if indent == 4:
            parsed = _field(body)
            if not parsed:
                workflow["unsupported"].append({"line": i, "construct": "unsupported_job_field"})
                continue
            key, value = parsed
            if key == "steps":
                in_steps = True
                needs_pending = False
            elif key == "needs":
                current_job["needs"] = _needs(value)
                current_job["needs_line"] = i
                needs_pending = not value
                in_steps = False
            else:
                in_steps = False
                needs_pending = False
                if key == "name":
                    current_job["name"] = _scalar(value)
                elif key == "runs-on":
                    current_job["runs_on"] = _scalar(value)
                elif key in {"if", "timeout-minutes", "continue-on-error"}:
                    current_job[key.replace("-", "_")] = _scalar(value)
                elif key in {"permissions", "env", "defaults", "container", "services", "environment", "concurrency", "strategy"}:
                    current_job["opaque_fields"][key] = {"line": i, "status": "opaque"}
                else:
                    workflow["unsupported"].append({"line": i, "construct": f"unsupported_job_field:{key}"})
            continue

        if not in_steps and not needs_pending and current_job["opaque_fields"] and indent >= 6:
            continue

        if needs_pending and indent == 6 and body.startswith("- "):
            current_job["needs"].append(str(_scalar(body[2:])))
            continue

        if in_steps and indent == 6 and body.startswith("-"):
            flush_step()
            current_step = {
                "id": None, "name": None, "uses": None, "run": None,
                "if": None, "path": path, "line": i, "uses_line": None,
                "run_line": None, "opaque_fields": {},
            }
            first = body[1:].strip()
            parsed = _field(first) if first else None
            if parsed:
                key, value = parsed
                if key in {"id", "name", "uses", "run", "if", "shell", "working-directory", "continue-on-error"}:
                    current_step[key.replace("-", "_")] = _scalar(value)
                    if key == "uses":
                        current_step["uses_line"] = i
                    if key == "run":
                        current_step["run_line"] = i
                    if key == "run" and value in {"|", "|-", "|+", ">", ">-", ">+"}:
                        block_indent = indent
                        block_lines = []
                        while i < len(lines):
                            block_line = lines[i]
                            if not block_line.strip():
                                block_lines.append("")
                                i += 1
                                continue
                            block_level = len(block_line) - len(block_line.lstrip(" "))
                            if block_level <= block_indent:
                                break
                            block_lines.append(block_line[block_indent + 2:] if len(block_line) > block_indent + 2 else "")
                            i += 1
                        current_step["run"] = "\n".join(block_lines)
                elif key in {"with", "env"}:
                    current_step["opaque_fields"][key] = {"line": i, "status": "opaque"}
                else:
                    workflow["unsupported"].append({"line": i, "construct": f"unsupported_step_field:{key}"})
            continue

        if in_steps and current_step is not None and indent >= 8:
            if indent >= 10 and current_step["opaque_fields"]:
                continue
            parsed = _field(body)
            if not parsed:
                # Nested with/env maps are intentionally opaque, not misparsed as steps.
                continue
            key, value = parsed
            if key in {"id", "name", "uses", "run", "if", "shell", "working-directory", "continue-on-error"}:
                current_step[key.replace("-", "_")] = _scalar(value)
                if key == "uses":
                    current_step["uses_line"] = i
                if key == "run":
                    current_step["run_line"] = i
                if key == "run" and value in {"|", "|-", "|+", ">", ">-", ">+"}:
                    block_indent = indent
                    block_lines = []
                    while i < len(lines):
                        block_line = lines[i]
                        if not block_line.strip():
                            block_lines.append("")
                            i += 1
                            continue
                        block_level = len(block_line) - len(block_line.lstrip(" "))
                        if block_level <= block_indent:
                            break
                        block_lines.append(block_line[block_indent + 2:] if len(block_line) > block_indent + 2 else "")
                        i += 1
                    current_step["run"] = "\n".join(block_lines)
            elif key in {"with", "env"}:
                current_step["opaque_fields"][key] = {"line": i, "status": "opaque"}
            else:
                workflow["unsupported"].append({"line": i, "construct": f"unsupported_step_field:{key}"})
            # Other nested mappings below with/env are intentionally opaque.
            continue

        if indent >= 8 and in_steps:
            continue
        workflow["unsupported"].append({"line": i, "construct": "unsupported_indentation_or_yaml_node"})

    flush_job()
    workflow["jobs"] = jobs

    seen_jobs: set[str] = set()
    for job in jobs:
        if job["id"] in seen_jobs:
            workflow["unsupported"].append({"line": job["line"], "construct": "duplicate_job_id", "job": job["id"]})
        seen_jobs.add(job["id"])
        seen_steps: set[str] = set()
        for step in job["steps"]:
            step_id = step.get("id") or step.get("name") or f"step-{step['ordinal']}"
            if step_id in seen_steps:
                workflow["unsupported"].append({"line": step["line"], "construct": "duplicate_step_identity", "step": step_id})
            seen_steps.add(step_id)
            step["symbol_id"] = _stable_id("workflow_step", path, step["line"], f"{job['id']}:{step_id}")
        job["symbol_id"] = _stable_id("workflow_job", path, job["line"], job["id"])
    workflow["symbol_id"] = _stable_id("workflow", path, 1, workflow["name"] or path)
    workflow["triggers"] = sorted(set(workflow["triggers"]))
    return workflow


def _stable_id(kind: str, path: str, line: int, name: str) -> str:
    import hashlib
    return hashlib.sha256(f"{kind}\0{path}\0{line}\0{name}".encode("utf-8")).hexdigest()[:24]


class GitHubActionsWorkflowAdapter:
    language_id = "github_actions_workflow_yaml"
    adapter_version = WORKFLOW_ADAPTER_VERSION
    supported_paths = (".github/workflows/*.yml", ".github/workflows/*.yaml")

    def index(self, repository_root: Path, repository_id: str, revision: str,
              python_index: dict[str, Any] | None = None,
              *, max_files: int = DEFAULT_MAX_WORKFLOW_FILES,
              max_file_bytes: int = DEFAULT_MAX_WORKFLOW_BYTES) -> dict[str, Any]:
        directory = repository_root / ".github" / "workflows"
        paths = sorted(
            [*directory.glob("*.yml"), *directory.glob("*.yaml")]
            if directory.exists() else []
        )
        omitted = max(0, len(paths) - max_files)
        paths = paths[:max_files]
        workflows = []
        errors = []
        for path in paths:
            relative = path.relative_to(repository_root).as_posix()
            try:
                if path.is_symlink():
                    errors.append({"path": relative, "reason": "symlink_skipped"})
                    continue
                size = path.stat().st_size
                if size > max_file_bytes:
                    errors.append({"path": relative, "reason": "size_limit"})
                    continue
                text = path.read_text(encoding="utf-8")
                workflows.append(_parse_workflow(relative, text))
            except (OSError, UnicodeDecodeError) as exc:
                errors.append({"path": relative, "reason": type(exc).__name__})

        jobs = [job for workflow in workflows for job in workflow["jobs"]]
        job_by_workflow = {
            workflow["path"]: {job["id"] for job in workflow["jobs"]}
            for workflow in workflows
        }
        dependencies = []
        action_references = []
        local_scripts = []
        unsupported = [
            {"path": workflow["path"], **item}
            for workflow in workflows for item in workflow["unsupported"]
        ]
        python_paths = {item["path"] for item in (python_index or {}).get("files", [])}
        for workflow in workflows:
            available = job_by_workflow[workflow["path"]]
            for job in workflow["jobs"]:
                for dependency in job["needs"]:
                    dependencies.append({
                        "workflow_path": workflow["path"],
                        "source_job_id": job["id"], "target_job_id": dependency,
                        "source_symbol_id": job["symbol_id"],
                        "resolution": "resolved" if dependency in available else "unresolved",
                        "source_location": {"path": workflow["path"], "line": job.get("needs_line") or job["line"]},
                    })
                    if dependency not in available:
                        unsupported.append({
                            "path": workflow["path"], "line": job["line"],
                            "construct": "unresolved_job_dependency", "target": dependency,
                        })
                for step in job["steps"]:
                    if step.get("uses"):
                        uses = str(step["uses"])
                        local = uses.startswith("./")
                        resolved = (repository_root / uses[2:]).exists() if local else None
                        action_references.append({
                            "workflow_path": workflow["path"], "job_id": job["id"],
                            "step_symbol_id": step["symbol_id"], "uses": uses,
                            "kind": "local_action" if local else "external_action",
                            "resolution": "resolved" if resolved else "unresolved" if local else "external_reference",
                            "source_location": {"path": workflow["path"], "line": step.get("uses_line") or step["line"]},
                        })
                        if local and not resolved:
                            unsupported.append({
                                "path": workflow["path"], "line": step["line"],
                                "construct": "unresolved_local_action", "target": uses,
                            })
                    run_text = step.get("run")
                    if isinstance(run_text, str):
                        for match in re.finditer(
                            r"(?m)^\s*python(?:[0-9]+(?:\.[0-9]+)*)?\s+(?:([A-Za-z0-9_./-]+\.py)|-m\s+([A-Za-z_][A-Za-z0-9_.]*))",
                            run_text,
                        ):
                            script = match.group(1)
                            module = match.group(2)
                            if script:
                                target_path = Path(script).as_posix()
                            elif module and module.startswith("scripts."):
                                target_path = module.replace(".", "/") + ".py"
                            else:
                                continue
                            resolved = target_path in python_paths
                            local_scripts.append({
                                "workflow_path": workflow["path"], "job_id": job["id"],
                                "step_symbol_id": step["symbol_id"], "target_path": target_path,
                                "resolution": "resolved" if resolved else "unresolved",
                                "certainty": "literal_command_reference",
                                "source_location": {"path": workflow["path"], "line": step.get("run_line") or step["line"]},
                            })
                            if not resolved:
                                unsupported.append({
                                    "path": workflow["path"], "line": step["line"],
                                    "construct": "unresolved_python_script_reference", "target": target_path,
                                })

        coverage_status = "partial" if omitted or errors or unsupported else "complete"
        return {
            "language": self.language_id,
            "adapter_version": self.adapter_version,
            "supported_paths": list(self.supported_paths),
            "parser_contract": {
                "name": "github-actions-yaml-subset",
                "version": "1",
                "supported_structures": [
                    "workflow name and trigger event names",
                    "jobs, runs-on, needs, and steps",
                    "step name/id/uses/run/if/shell/working-directory",
                    "literal block scalars for run commands",
                    "literal local Python script invocations inside run blocks",
                ],
                "unsupported": [
                    "general YAML semantics, anchors, aliases, tags, merge keys",
                    "arbitrary flow maps, custom tags, shell parsing, expression evaluation",
                    "dynamic action or script paths",
                ],
            },
            "workflows": workflows,
            "jobs": jobs,
            "job_dependencies": sorted(dependencies, key=lambda item: (item["workflow_path"], item["source_job_id"], item["target_job_id"])),
            "action_references": sorted(action_references, key=lambda item: (item["workflow_path"], item["job_id"], item["source_location"]["line"])),
            "local_python_script_references": sorted(local_scripts, key=lambda item: (item["workflow_path"], item["source_location"]["line"], item["target_path"])),
            "unsupported": sorted(unsupported, key=lambda item: (item["path"], item["line"], item["construct"])),
            "errors": sorted(errors, key=lambda item: item["path"]),
            "coverage": {
                "status": coverage_status,
                "files_discovered": len(paths) + omitted,
                "files_analyzed": len(workflows),
                "files_omitted_by_limit": omitted,
                "max_files": max_files,
                "max_file_bytes": max_file_bytes,
                "no_yaml_dependency_downloaded": True,
                "run_commands_executed": False,
            },
            "repository": {"id": repository_id, "revision": revision},
        }


def build_multilanguage_index(
    repository_root: str | Path,
    *,
    repository_id: str,
    revision: str,
) -> dict[str, Any]:
    if not repository_id.strip() or not revision.strip():
        raise ValueError("repository_id and revision are required")
    root = Path(repository_root).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("repository_root must be a directory")
    python_result = PythonAstAdapter().index(root, repository_id, revision)
    workflow_result = GitHubActionsWorkflowAdapter().index(
        root, repository_id, revision, python_result
    )
    language_status = {
        "python": python_result["coverage"]["status"],
        "github_actions_workflow_yaml": workflow_result["coverage"]["status"],
    }
    return {
        "schema_version": ADAPTER_CONTRACT_VERSION,
        "repository": {"id": repository_id, "revision": revision, "name": root.name},
        "adapter_contract": {
            "version": ADAPTER_CONTRACT_VERSION,
            "required_evidence": [
                "language_id", "adapter_version", "file_discovery",
                "symbols_or_language_specific_nodes", "dependencies",
                "source_locations", "unsupported_constructs", "coverage",
            ],
            "no_target_execution": True,
        },
        "languages": {
            "python": python_result,
            "github_actions_workflow_yaml": workflow_result,
        },
        "cross_language_edges": [
            {
                "kind": "workflow_step_invokes_python_file",
                "workflow_path": item["workflow_path"],
                "step_symbol_id": item["step_symbol_id"],
                "target_path": item["target_path"],
                "resolution": item["resolution"],
                "certainty": item["certainty"],
                "source_location": item["source_location"],
            }
            for item in workflow_result["local_python_script_references"]
        ],
        "coverage": {
            "status": "partial" if "partial" in language_status.values() else "complete",
            "language_status": language_status,
            "adapters_are_isolated": True,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a deterministic multi-language repository index.")
    parser.add_argument("repository_root", type=Path)
    parser.add_argument("--repository-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    result = build_multilanguage_index(
        args.repository_root, repository_id=args.repository_id, revision=args.revision
    )
    rendered = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
