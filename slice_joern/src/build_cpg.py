"""
Stage 1: Build Joern CPGs.

Supports two modes:
  - Per-project CPG: all referenced files in one CPG (legacy, kept for reference).
  - Per-file CPG: one tiny CPG per source file (recommended; fast + parallel-friendly).
"""
import json
import shutil
from pathlib import Path

from utils import (
    get_logger, run_cmd, jvm_env,
    JAVASRC2CPG, REPOSITORIES_DIR, WORKSPACE_DIR,
    cpg_path, src_copy_dir, file_cpg_path,
)

log = get_logger("build_cpg")


def collect_referenced_files(data: list[dict], project: str) -> list[str]:
    """Return the unique file paths referenced in data.json for the given project."""
    return list({e["file"] for e in data if e["project"] == project})


def copy_source_files(project: str, file_paths: list[str]) -> Path:
    """
    Copy the referenced Java source files into a workspace staging directory,
    preserving the relative directory structure.

    Returns the staging directory path.
    """
    repo_base = REPOSITORIES_DIR / project
    staging = src_copy_dir(project)

    if staging.exists():
        log.info("Staging dir already exists, skipping copy: %s", staging)
        return staging

    staging.mkdir(parents=True, exist_ok=True)
    copied = 0
    missing = 0
    for rel_path in file_paths:
        src = repo_base / rel_path
        dst = staging / rel_path
        if src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1
        else:
            log.warning("Source file not found: %s", src)
            missing += 1

    log.info("Copied %d files to staging dir (%d missing): %s", copied, missing, staging)
    return staging


def build_cpg(project: str, staging_dir: Path, force: bool = False) -> Path:
    """
    Run javasrc2cpg on the staging directory to produce a CPG binary.

    Returns the path to the generated CPG file.
    """
    out = cpg_path(project)

    if out.exists() and not force:
        log.info("CPG already exists, skipping build: %s", out)
        return out

    if out.exists():
        out.unlink()

    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)

    log.info("Building CPG for %s → %s", project, out)
    run_cmd([JAVASRC2CPG, str(staging_dir), "-o", str(out)], timeout=1200, env=jvm_env())
    log.info("CPG built: %s (%.1f MB)", out, out.stat().st_size / 1024 / 1024)
    return out


def build_project_cpg(data: list[dict], project: str, force: bool = False) -> Path | None:
    """
    Full CPG build pipeline for one project.

    Returns the CPG path, or None if the project has no source code.
    """
    repo_src = REPOSITORIES_DIR / project / "src" / "main" / "java"
    if not repo_src.exists():
        log.warning(
            "Project %s has no Java source directory (%s). "
            "Cannot build CPG with javasrc2cpg. "
            "Entries for this project will be marked 'no_source'.",
            project, repo_src,
        )
        return None

    files = collect_referenced_files(data, project)
    log.info("Project %s: %d unique referenced files", project, len(files))

    staging = copy_source_files(project, files)
    return build_cpg(project, staging, force=force)


# ── Per-file CPG ─────────────────────────────────────────────────────────────

def build_file_cpg(project: str, rel_file: str, force: bool = False) -> Path | None:
    """
    Build a Joern CPG for a single Java source file.

    Creates a temporary staging directory containing only this file (preserving
    the relative path structure so javasrc2cpg sets parentFile correctly), runs
    javasrc2cpg, then removes the staging directory.

    Returns the CPG path on success, or None if the source file is missing or
    javasrc2cpg fails.
    """
    src = REPOSITORIES_DIR / project / rel_file
    if not src.exists():
        log.warning("Source file not found: %s", src)
        return None

    out = file_cpg_path(project, rel_file)
    if out.exists() and not force:
        return out

    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()

    # Staging dir lives beside the CPG output; cleaned up after build.
    staging = out.parent / (out.name + ".staging")
    staged_file = staging / rel_file
    staged_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, staged_file)

    try:
        run_cmd([JAVASRC2CPG, str(staging), "-o", str(out)], timeout=300, env=jvm_env())
        return out
    except Exception as exc:
        log.error("javasrc2cpg failed for %s [%s]: %s", project, rel_file, exc)
        return None
    finally:
        shutil.rmtree(staging, ignore_errors=True)

if __name__ == "__main__":
    import argparse
    from utils import DATA_JSON

    parser = argparse.ArgumentParser(description="Build Joern CPGs for all projects")
    parser.add_argument("--force", action="store_true", help="Rebuild CPG even if it exists")
    parser.add_argument("--project", help="Only build CPG for this project")
    args = parser.parse_args()

    with open(DATA_JSON) as f:
        data = json.load(f)

    projects = (
        [args.project] if args.project
        else sorted({e["project"] for e in data})
    )

    for proj in projects:
        result = build_project_cpg(data, proj, force=args.force)
        if result:
            print(f"[OK] {proj}: {result}")
        else:
            print(f"[SKIP] {proj}: no source code available")
