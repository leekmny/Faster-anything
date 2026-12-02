"""Profile a copy of a registered Python command and derive a portable source contract."""

import hashlib
import tempfile
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fasteranything.contracts import IntegrityError, ProjectManifest, compute_request_sha256
from fasteranything.contracts.models import FileDigest
from fasteranything.execution.service import effective_environment
from .adapter import CProfileAdapter, ProfileWorkload, ProfilerAdapter, amdahl_bound
from .project import ProfileSpec, command_for, inventory, snapshot_of, verify_analysis
from .recommend import LanguageRecommender
from .sources import SourceIndex

__all__ = [
    "analyze_project",
    "verify_analysis",
    "amdahl_bound",
    "ProfilerAdapter",
    "CProfileAdapter",
    "ProfileWorkload",
    "LanguageRecommender",
]


def analyze_project(
    spec: Mapping[str, Any],
    *,
    tool_capabilities: Mapping[str, str] | None = None,
    profiler: ProfilerAdapter | None = None,
) -> dict[str, Any]:
    settings = ProfileSpec.model_validate(spec)
    root = settings.project_path.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("project_path must be a directory")
    command = command_for(settings, root)
    with tempfile.TemporaryDirectory(prefix="fa-profile-") as temporary:
        # The child executes in a resolved cwd. Windows TEMP may use a short
        # name or junction, so bind profiler filenames to that same physical tree.
        control = Path(temporary).resolve(strict=True)
        staged = control / "workspace" / root.name
        if staged.is_relative_to(root):
            raise ValueError("temporary profile workspace must be outside the project")
        before = inventory(root, staged)
        snapshot = snapshot_of(before)
        source_hash = compute_request_sha256(snapshot.model_dump(mode="json"))
        if (
            settings.expected_source_manifest_sha256
            and source_hash != settings.expected_source_manifest_sha256
        ):
            raise IntegrityError("original source changed; invalidate analysis and validation")
        resources = [
            FileDigest(path=path, sha256=digest)
            for path, digest in before.items()
            if not path.endswith(".py")
        ]
        representative = []
        for name in settings.representative_inputs:
            if name not in before:
                raise ValueError("representative input is not a registered project file")
            representative.append(FileDigest(path=name, sha256=before[name]))
        index = SourceIndex(staged, [item.path for item in snapshot.files])
        if settings.targets:
            selections = [
                index.select(target)
                for target in dict.fromkeys(index.resolve(t) for t in settings.targets)
            ]
        else:
            candidates = [
                index.select(target)
                for target in index.functions
                if "." not in target.split(":")[1]
            ]
            selections = [s for s in candidates if s.supported] or candidates[:1]
        targets = [s.target for s in selections]
        overrides = {
            index.resolve(name): lang.lower() for name, lang in settings.language_overrides.items()
        }
        if not overrides.keys() <= set(targets):
            raise ValueError("language override refers to a target outside the selected scope")
        manifest = ProjectManifest(
            project_id=root.name,
            entrypoint=command.file,
            snapshot=snapshot,
            interpreter=Path(command.interpreter).name,
            argv=command.argv,
            cwd=settings.cwd,
            absolute_argv_indices=command.absolute_indices,
            environment_keys=sorted(settings.env),
            representative_inputs=representative,
            modules=index.module_names,
            imports=index.imports,
            calls=index.calls,
            external_packages=index.external_packages,
            resources=resources,
            selected_targets=targets,
            retained_python=sorted(set(index.calls) - set(targets)),
        )
        with Path(command.interpreter).open("rb") as binary:
            interpreter_hash = hashlib.file_digest(binary, "sha256").hexdigest()
        workload_hash = compute_request_sha256(
            {
                "files": before,
                "argv": command.argv,
                "interpreter_sha256": interpreter_hash,
                "cwd": settings.cwd,
                "env": effective_environment(settings.env),
                "stdin_sha256": hashlib.sha256(settings.stdin.encode()).hexdigest(),
                "representative_inputs": settings.representative_inputs,
                "absolute_argv_indices": command.absolute_indices,
            }
        )
        workload = ProfileWorkload(
            staged,
            control,
            settings,
            command,
            targets,
            {target: node.end_lineno or node.lineno for target, node in index.functions.items()},
            workload_hash,
            index.external_packages,
        )
        measured = (profiler or CProfileAdapter()).profile(workload)
        after = inventory(staged)
        measured["changed_resources"] = sorted(
            name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
        )
    report = LanguageRecommender().recommend(
        settings.job_id, selections, measured, tool_capabilities or {}, overrides
    )
    selected = [
        {
            **asdict(s),
            "semantic_contract": s.semantic_contract.model_dump(mode="json"),
            "semantic_contract_sha256": compute_request_sha256(
                s.semantic_contract.model_dump(mode="json")
            ),
        }
        for s in selections
    ]
    result = {
        "project_manifest": manifest.model_dump(mode="json"),
        "source_manifest_sha256": source_hash,
        "analysis_key": compute_request_sha256(
            {
                "workload": workload_hash,
                "targets": targets,
                "policy": report.policy_version,
                "overrides": overrides,
                "capabilities": dict(tool_capabilities or {}),
            }
        ),
        "selections": selected,
        "profile": measured,
        "diagnostics": index.diagnostics,
        "language_recommendation_report": report.model_dump(mode="json"),
    }
    verify_analysis(root, result)
    return result
