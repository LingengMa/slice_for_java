"""
Stage 2: Run joern-slice data-flow.

Per-file mode (default): each source file gets its own tiny CPG (built by
build_file_cpg), and joern-slice runs on that small CPG.

Combined mode (fallback): when per-file slices fail for multiple files in the
same project, all remaining source files are staged into ONE directory, a single
CPG is built, and joern-slice runs ONCE.  This amortises the ~35 s JVM startup
cost across all files, making it 2-3× faster than N separate JVM invocations.
"""
import json
import shutil
from collections import defaultdict
from pathlib import Path

from utils import (
    get_logger, run_cmd, jvm_env,
    JAVASRC2CPG, JOERN_SLICE, WORKSPACE_DIR, REPOSITORIES_DIR,
    cpg_path, slice_path, file_cpg_path, file_slice_path,
    JVM_MAX_HEAP,
)

log = get_logger("run_slice")


def run_dataflow_slice(project: str, force: bool = False) -> Path:
    """
    Execute `joern-slice data-flow` on the project CPG and return the output JSON path.

    joern-slice writes to <out_stem>.json (it appends .json automatically), so we
    pass a stem (without extension) as the -o argument.
    """
    cpg = cpg_path(project)
    if not cpg.exists():
        raise FileNotFoundError(f"CPG not found for {project}: {cpg}")

    out = slice_path(project)

    if out.exists() and not force:
        log.info("Slice graph already exists, skipping: %s", out)
        return out

    if out.exists():
        out.unlink()

    # joern-slice appends .json itself, so pass the stem
    out_stem = WORKSPACE_DIR / f"slice_{project}"
    log.info("Running joern-slice data-flow for %s …", project)
    run_cmd(
        [JOERN_SLICE, f"-J-Xmx{JVM_MAX_HEAP}", "data-flow", "--slice-depth", "5", str(cpg), "-o", str(out_stem)],
        timeout=1200,
    )

    if not out.exists():
        raise FileNotFoundError(
            f"joern-slice finished but output not found: {out}"
        )

    size_mb = out.stat().st_size / 1024 / 1024
    log.info("Slice graph written: %s (%.1f MB)", out, size_mb)
    return out


def load_slice_graph(project: str) -> dict:
    """
    Load the raw slice graph JSON for a project.

    Returns a dict with keys:
        nodes   - list of node dicts
        edges   - list of edge dicts  (label == 'REACHING_DEF')
    """
    path = slice_path(project)
    if not path.exists():
        raise FileNotFoundError(f"Slice graph not found: {path}")

    with open(path) as f:
        raw = json.load(f)

    return {
        "nodes": raw.get("nodes", []),
        "edges": raw.get("edges", []),
    }


# ── Per-file slice (uses per-file CPG, no --file-filter needed) ───────────────

def _failed_marker(slice_path: Path) -> Path:
    """Path of the sentinel file written when joern-slice permanently fails."""
    return slice_path.with_suffix(".failed")


def run_file_dataflow_slice(
    project: str, rel_file: str, force: bool = False, timeout: int = 900
) -> Path | None:
    """
    Run joern-slice data-flow on the per-file CPG built by build_file_cpg().

    Because the CPG contains only one source file, joern-slice is fast and
    produces meaningful output without needing --file-filter.
    Returns the slice JSON path, or None if the CPG is missing or slice fails.

    After a timeout or non-zero exit a `.failed` sentinel file is written next
    to the slice output path.  Subsequent runs skip the file without retrying,
    avoiding the 60-second hang on every pipeline run for files that are known
    to be too large/complex for the current machine.  Use --force to clear the
    sentinel and retry.

    `timeout` (seconds) controls how long joern-slice is allowed to run.
    """
    cpg = file_cpg_path(project, rel_file)
    if not cpg.exists():
        log.warning("Per-file CPG not found for %s [%s]", project, rel_file)
        return None

    out = file_slice_path(project, rel_file)
    marker = _failed_marker(out)

    if force:
        # Clear previous failure marker so the run is attempted fresh.
        marker.unlink(missing_ok=True)
    elif marker.exists():
        log.info("Skipping known-failing file %s [%s] (delete %s to retry)",
                 project, rel_file, marker.name)
        return None
    elif out.exists():
        return out

    if out.exists():
        out.unlink()
    out.parent.mkdir(parents=True, exist_ok=True)

    # joern-slice appends .json to the stem; e.g. stem = …/Foo.java → …/Foo.java.json
    out_stem = out.with_suffix("")
    try:
        run_cmd(
            [JOERN_SLICE, f"-J-Xmx{JVM_MAX_HEAP}", "data-flow", "--slice-depth", "5", str(cpg), "-o", str(out_stem)],
            timeout=timeout,
        )
        if out.exists():
            return out
        # Finished without error but produced no output — treat as failure.
        log.warning("joern-slice exited cleanly but produced no output for %s [%s]",
                    project, rel_file)
        marker.touch()
        return None
    except Exception as exc:
        log.error("joern-slice failed for %s [%s]: %s", project, rel_file, exc)
        marker.touch()
        return None


def load_project_graphs_from_files(project: str, rel_files: list[str]) -> dict:
    """
    Merge per-file slice graphs into a single project-level graph dict
    compatible with what load_slice_graph() returns.
    """
    all_nodes: list[dict] = []
    all_edges: list[dict] = []
    loaded = 0

    for rel_file in rel_files:
        path = file_slice_path(project, rel_file)
        if not path.exists():
            continue
        try:
            with open(path) as f:
                raw = json.load(f)
            all_nodes.extend(raw.get("nodes", []))
            all_edges.extend(raw.get("edges", []))
            loaded += 1
        except Exception as exc:
            log.warning("Failed to load slice graph %s: %s", path, exc)

    log.info(
        "Merged %d/%d file slice graphs for %s (%d nodes, %d edges)",
        loaded, len(rel_files), project, len(all_nodes), len(all_edges),
    )
    return {"nodes": all_nodes, "edges": all_edges}


# ── Combined multi-file slice ─────────────────────────────────────────────────

def combined_marker_path(project: str) -> Path:
    """Sentinel written when the combined-slice attempt has already been tried."""
    return WORKSPACE_DIR / "file_slices" / project / "_combined.failed"


def run_combined_slice(
    project: str,
    rel_files: list[str],
    force: bool = False,
    timeout: int = 300,
) -> bool:
    """
    Build a temporary staging CPG from multiple source files and run joern-slice
    once, then split the output into individual per-file slice JSONs.

    Advantage over per-file mode: pays the ~35 s JVM startup cost only once
    instead of once per file.  Effective when 2+ files need slices in the same
    project.

    Returns True if at least one per-file slice JSON was written.
    Writes a `_combined.failed` project sentinel on total failure so the
    combined approach is not retried unnecessarily.  --force clears it.
    """
    marker = combined_marker_path(project)
    if force:
        marker.unlink(missing_ok=True)
    elif marker.exists():
        log.info("Combined slice already attempted for %s — skipping (delete _combined.failed to retry)", project)
        return False

    if not rel_files:
        return False

    log.info("Combined slice for %s: %d file(s): %s",
             project, len(rel_files), [Path(f).name for f in rel_files])

    combined_dir = WORKSPACE_DIR / f"_combined_staging_{project}"
    combined_cpg = WORKSPACE_DIR / f"_combined_{project}.bin"
    combined_json = WORKSPACE_DIR / f"_combined_{project}.json"

    # Always start fresh for the staging dir / temp CPG
    shutil.rmtree(combined_dir, ignore_errors=True)
    combined_cpg.unlink(missing_ok=True)
    combined_json.unlink(missing_ok=True)
    combined_dir.mkdir(parents=True)

    # Copy source files into staging dir (preserve relative structure)
    staged = []
    for rel_file in rel_files:
        src = REPOSITORIES_DIR / project / rel_file
        if not src.exists():
            log.warning("Source not found, skipping: %s", src)
            continue
        dst = combined_dir / rel_file
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        staged.append(rel_file)

    if not staged:
        log.error("No source files staged for combined slice in %s", project)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        shutil.rmtree(combined_dir, ignore_errors=True)
        return False

    try:
        # Build combined CPG (one JVM start)
        log.info("Building combined CPG for %s (%d files)…", project, len(staged))
        run_cmd(
            [JAVASRC2CPG, str(combined_dir), "-o", str(combined_cpg)],
            timeout=300, env=jvm_env(),
        )
        if not combined_cpg.exists():
            raise RuntimeError("javasrc2cpg produced no output")

        log.info("Combined CPG built: %.1f KB", combined_cpg.stat().st_size / 1024)

        # Run joern-slice on combined CPG (one JVM start)
        log.info("Running joern-slice on combined CPG for %s…", project)
        out_stem = combined_json.with_suffix("")
        run_cmd(
            [JOERN_SLICE, f"-J-Xmx{JVM_MAX_HEAP}", "data-flow", "--slice-depth", "5",
             str(combined_cpg), "-o", str(out_stem)],
            timeout=timeout,
        )
        if not combined_json.exists():
            raise RuntimeError("joern-slice produced no output")

        # Split combined slice by source file basename
        with open(combined_json, encoding="utf-8") as f:
            raw = json.load(f)

        nodes_by_base: dict[str, list] = defaultdict(list)
        for node in raw.get("nodes", []):
            base = Path(node.get("parentFile") or "").name
            if base:
                nodes_by_base[base].append(node)

        all_edges = raw.get("edges", [])

        saved = 0
        for rel_file in staged:
            base = Path(rel_file).name
            file_nodes = nodes_by_base.get(base, [])
            out = file_slice_path(project, rel_file)
            out.parent.mkdir(parents=True, exist_ok=True)
            with open(out, "w", encoding="utf-8") as f:
                json.dump({"nodes": file_nodes, "edges": all_edges},
                          f, ensure_ascii=False, indent=2)
            # Clear any per-file .failed marker now that we have a result
            _failed_marker(out).unlink(missing_ok=True)
            log.info("  saved %s: %d nodes", base, len(file_nodes))
            saved += 1

        log.info("Combined slice complete for %s: %d/%d files saved",
                 project, saved, len(staged))
        return saved > 0

    except Exception as exc:
        log.error("Combined slice failed for %s: %s", project, exc)
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        return False
    finally:
        shutil.rmtree(combined_dir, ignore_errors=True)
        combined_cpg.unlink(missing_ok=True)
        combined_json.unlink(missing_ok=True)
    """
    Merge per-file slice graphs into a single project-level graph dict
    compatible with what load_slice_graph() returns.
    """
    all_nodes: list[dict] = []
    all_edges: list[dict] = []
    loaded = 0

    for rel_file in rel_files:
        path = file_slice_path(project, rel_file)
        if not path.exists():
            continue
        try:
            with open(path) as f:
                raw = json.load(f)
            all_nodes.extend(raw.get("nodes", []))
            all_edges.extend(raw.get("edges", []))
            loaded += 1
        except Exception as exc:
            log.warning("Failed to load slice graph %s: %s", path, exc)

    log.info(
        "Merged %d/%d file slice graphs for %s (%d nodes, %d edges)",
        loaded, len(rel_files), project, len(all_nodes), len(all_edges),
    )
    return {"nodes": all_nodes, "edges": all_edges}


# ── CLI entry point ──────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse, json
    from utils import DATA_JSON

    parser = argparse.ArgumentParser(description="Run joern-slice data-flow on project CPGs")
    parser.add_argument("--force", action="store_true", help="Re-run even if output exists")
    parser.add_argument("--project", help="Only slice this project")
    args = parser.parse_args()

    with open(DATA_JSON) as f:
        data = json.load(f)

    projects = (
        [args.project] if args.project
        else sorted({e["project"] for e in data})
    )

    for proj in projects:
        if not cpg_path(proj).exists():
            print(f"[SKIP] {proj}: CPG not found, run build_cpg.py first")
            continue
        out = run_dataflow_slice(proj, force=args.force)
        print(f"[OK] {proj}: {out}")
