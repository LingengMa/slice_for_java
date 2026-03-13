"""
Main pipeline orchestrator for the Java slice analysis project.

Usage:
    conda activate slice_java
    python src/main.py                          # full pipeline
    python src/main.py --stage build            # only build per-file CPGs (parallel)
    python src/main.py --stage slice            # only run joern-slice on per-file CPGs
    python src/main.py --stage extract          # only extraction (slice graphs must exist)
    python src/main.py --force                  # rebuild everything, re-process all chunks
    python src/main.py --project systemds-3.1.0-rc1   # single project
    python src/main.py --workers 4              # parallel workers (default: 4)
    python src/main.py --joern-timeout 900      # per-file joern-slice timeout in seconds
                                                #   (default: 900; raise when workers > 2)
    python src/main.py --chunk-size 500         # entries per output chunk (default: 500)

Checkpoint / resume
-------------------
  Stages 1 & 2 cache per-file artifacts in workspace/file_cpgs/ and
  workspace/file_slices/.  Re-running skips files whose artifact already
  exists (use --force to override).

  Stage 3 writes results in chunks to output/chunks/chunk_NNNN.json.
  Re-running skips chunks that already exist, then merges all chunks into
  output/results.json + output/results_summary.json.

slice_status values
-------------------
  success           — target line hit, backward slice extracted
  no_nodes_fallback — exact line had no CPG nodes; ±5-line window used
  no_nodes          — no CPG nodes found within ±5 lines (comment, import…)
  text_fallback     — joern-slice unavailable or no CPG nodes; text-based
                      identifier-tracking used as approximation
  slice_timeout     — joern-slice timed out or failed for this file (legacy,
                      no longer emitted when source is available)
  no_source         — project has no Java source / CPG build failed
"""
import argparse
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from utils import (
    get_logger, DATA_JSON, OUTPUT_DIR, WORKSPACE_DIR, REPOSITORIES_DIR,
    file_cpg_path, file_slice_path, CHUNKS_DIR,
)
from build_cpg import build_file_cpg
from run_slice import run_file_dataflow_slice, load_project_graphs_from_files, run_combined_slice
from extract_slice import build_graph_indices, extract_entry_slice, text_based_slice

log = get_logger("main")

DEFAULT_CHUNK_SIZE = 500
DEFAULT_JOERN_TIMEOUT = 150   # seconds per file; combined approach handles multiple files more efficiently


# ── Data loading ─────────────────────────────────────────────────────────────

def load_data() -> list[dict]:
    log.info("Loading data from %s", DATA_JSON)
    with open(DATA_JSON) as f:
        data = json.load(f)
    log.info("Loaded %d entries (%d projects)", len(data),
             len({e["project"] for e in data}))
    return data


# ── Worker functions ──────────────────────────────────────────────────────────

def _build_and_slice(args: tuple) -> tuple[str, str, bool]:
    """Worker: build per-file CPG then run joern-slice on it."""
    project, rel_file, force, joern_timeout = args
    cpg = build_file_cpg(project, rel_file, force=force)
    if cpg is None:
        return project, rel_file, False
    out = run_file_dataflow_slice(project, rel_file, force=force, timeout=joern_timeout)
    return project, rel_file, out is not None


def _build_only(args: tuple) -> tuple[str, str, bool]:
    project, rel_file, force, _timeout = args
    cpg = build_file_cpg(project, rel_file, force=force)
    return project, rel_file, cpg is not None


def _slice_only(args: tuple) -> tuple[str, str, bool]:
    project, rel_file, force, joern_timeout = args
    out = run_file_dataflow_slice(project, rel_file, force=force, timeout=joern_timeout)
    return project, rel_file, out is not None


# ── Helpers ──────────────────────────────────────────────────────────────────

def _unique_files(data: list[dict], projects: list[str]) -> dict[str, list[str]]:
    """Return {project: sorted_unique_file_list} for projects with Java source."""
    out: dict[str, list[str]] = {}
    for proj in projects:
        if not (REPOSITORIES_DIR / proj / "src" / "main" / "java").exists():
            log.warning("Project %s: no Java source directory, entries will be marked no_source", proj)
            continue
        out[proj] = sorted({e["file"] for e in data if e["project"] == proj})
    return out


def _run_parallel(
    tasks: list[tuple],
    worker_fn,
    workers: int,
    label: str,
) -> dict[str, list[str]]:
    """Run worker_fn on each task in parallel. Returns {project: [successful rel_files]}."""
    if not tasks:
        log.info("%s: nothing to do (all cached).", label)
        return {}

    results: dict[str, list[str]] = {}
    completed = 0
    total = len(tasks)
    log.info("%s: %d files queued (%d workers)", label, total, workers)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(worker_fn, t): t for t in tasks}
        for future in as_completed(futures):
            proj, rel_file, ok = future.result()
            completed += 1
            if ok:
                results.setdefault(proj, []).append(rel_file)
            if completed % 10 == 0 or completed == total:
                n_ok = sum(len(v) for v in results.values())
                log.info("  %s: %d/%d done, %d succeeded", label, completed, total, n_ok)

    return results


def _log_artifact_summary(proj_files, label, path_fn):
    for proj, files in proj_files.items():
        done = sum(1 for f in files if path_fn(proj, f).exists())
        log.info("  %s: %d/%d %s artifacts available", proj, done, len(files), label)


# ── Stages 1 & 2 ─────────────────────────────────────────────────────────────

def stage_build_and_slice(
    data: list[dict], projects: list[str],
    force: bool, workers: int, joern_timeout: int,
) -> None:
    """Combined Stage 1+2: build per-file CPG then joern-slice, in one parallel pass."""
    proj_files = _unique_files(data, projects)
    tasks = [
        (proj, f, force, joern_timeout)
        for proj, files in proj_files.items()
        for f in files
        if force or not file_slice_path(proj, f).exists()
    ]
    _run_parallel(tasks, _build_and_slice, workers, "build+slice")
    _log_artifact_summary(proj_files, "slice", file_slice_path)


def stage_combined_slice(
    data: list[dict], projects: list[str],
    force: bool,
    max_lines: int = 500,
    timeout: int = 300,
) -> None:
    """
    Stage 2b: Combined fallback slice.

    For each project, collects source files that still have no slice JSON
    (whether or not they have a per-file .failed marker) and whose source is
    small enough (≤ max_lines) to be worth attempting.  Stages them together
    into one temporary CPG and runs joern-slice once.

    Key performance benefit: pays the ~35 s JVM startup cost only ONCE for
    all remaining files instead of once per file.
    """
    for proj in projects:
        if not (REPOSITORIES_DIR / proj / "src" / "main" / "java").exists():
            continue

        all_files = sorted({e["file"] for e in data if e["project"] == proj})

        # Files still missing a slice JSON
        still_missing = [f for f in all_files if not file_slice_path(proj, f).exists()]
        if not still_missing:
            log.info("Combined slice: nothing to do for %s", proj)
            continue

        # Filter out files that are too large for a realistic combined analysis
        candidates = []
        for rel_file in still_missing:
            src = REPOSITORIES_DIR / proj / rel_file
            if not src.exists():
                continue
            try:
                line_count = sum(1 for _ in open(src, errors="replace"))
            except Exception:
                continue
            if line_count <= max_lines:
                candidates.append(rel_file)
            else:
                log.info("  %s (%d lines) exceeds max_lines=%d — skipping in combined stage",
                         Path(rel_file).name, line_count, max_lines)

        if not candidates:
            log.info("Combined slice: no eligible files for %s", proj)
            continue

        log.info("=== Combined slice: %s — %d file(s): %s",
                 proj, len(candidates), [Path(f).name for f in candidates])
        run_combined_slice(proj, candidates, force=force, timeout=timeout)


def stage_build(
    data: list[dict], projects: list[str], force: bool, workers: int,
) -> None:
    proj_files = _unique_files(data, projects)
    tasks = [
        (proj, f, force, 0)
        for proj, files in proj_files.items()
        for f in files
        if force or not file_cpg_path(proj, f).exists()
    ]
    _run_parallel(tasks, _build_only, workers, "CPG build")
    _log_artifact_summary(proj_files, "CPG", file_cpg_path)


def stage_slice(
    data: list[dict], projects: list[str],
    force: bool, workers: int, joern_timeout: int,
) -> None:
    proj_files = _unique_files(data, projects)
    tasks = [
        (proj, f, force, joern_timeout)
        for proj, files in proj_files.items()
        for f in files
        if file_cpg_path(proj, f).exists()
        and (force or not file_slice_path(proj, f).exists())
    ]
    _run_parallel(tasks, _slice_only, workers, "joern-slice")
    _log_artifact_summary(proj_files, "slice", file_slice_path)


# ── Stage 3: chunked extraction with checkpoint / resume ─────────────────────

def stage_extract(
    data: list[dict],
    projects: list[str],
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    force: bool = False,
) -> list[dict]:
    """
    Extract per-entry backward slices in chunks.

    - Loads and merges per-file slice graphs once.
    - Splits data into chunks of `chunk_size` entries.
    - Writes each chunk to output/chunks/chunk_NNNN.json; skips existing chunks
      (unless --force).
    - After all chunks are done, merges them into output/results.json.
    """
    # 1. Determine which files have a slice graph vs. which tried but failed.
    #    Used to emit slice_timeout instead of no_nodes for timed-out files.
    has_cpg: dict[str, set[str]] = {}     # files for which CPG was built
    has_slice: dict[str, set[str]] = {}   # files for which slice graph exists
    for proj in projects:
        if not (REPOSITORIES_DIR / proj / "src" / "main" / "java").exists():
            continue
        files = {e["file"] for e in data if e["project"] == proj}
        has_cpg[proj] = {f for f in files if file_cpg_path(proj, f).exists()}
        has_slice[proj] = {f for f in files if file_slice_path(proj, f).exists()}

    # 2. Load and merge per-file slice graphs.
    graphs: dict[str, dict] = {}
    for proj in projects:
        sliced = sorted(has_slice.get(proj, set()))
        if sliced:
            log.info("Loading %d file slice graphs for %s …", len(sliced), proj)
            graphs[proj] = load_project_graphs_from_files(proj, sliced)
        else:
            log.warning("No slice graphs for %s — entries will be marked no_source/slice_timeout", proj)

    # 3. Pre-build per-project graph indices.
    indices: dict[str, tuple] = {
        proj: build_graph_indices(graph)
        for proj, graph in graphs.items()
    }

    # 4. Process entries in chunks.
    CHUNKS_DIR.mkdir(parents=True, exist_ok=True)
    n_chunks = max(1, (len(data) + chunk_size - 1) // chunk_size)
    log.info("Extracting %d entries in %d chunk(s) of ≤%d", len(data), n_chunks, chunk_size)

    for i in range(n_chunks):
        chunk_path = CHUNKS_DIR / f"chunk_{i:04d}.json"
        if chunk_path.exists() and not force:
            log.info("  Chunk %d/%d already exists, skipping", i + 1, n_chunks)
            continue

        chunk_results = []
        for entry in data[i * chunk_size : (i + 1) * chunk_size]:
            proj = entry["project"]
            out = dict(entry)

            if proj not in has_cpg:
                # Project has no source at all.
                out.update(_no_source_result(proj))
            elif entry["file"] not in has_cpg.get(proj, set()):
                # Source file missing in repository.
                out.update(_no_source_result(proj, detail="Source file not found in repository."))
            elif entry["file"] not in has_slice.get(proj, set()):
                # CPG was built but joern-slice failed / timed out.
                # Use text-based fallback so the entry still has useful content.
                log.debug("Using text fallback for %s [%s] (joern-slice unavailable)",
                          proj, entry["file"])
                out.update(text_based_slice(proj, entry["file"], int(entry["line"])))
            else:
                node_by_id, backward_adj, forward_adj, file_line_index = indices[proj]
                slice_result = extract_entry_slice(entry, node_by_id, backward_adj, forward_adj, file_line_index)
                # If CPG-based extraction found no nodes at all, use text fallback.
                if slice_result["slice_status"] == "no_nodes":
                    log.debug("CPG no_nodes at %s L%s, applying text fallback",
                              entry["file"], entry["line"])
                    out.update(text_based_slice(proj, entry["file"], int(entry["line"])))
                else:
                    out.update(slice_result)

            chunk_results.append(out)

        with open(chunk_path, "w", encoding="utf-8") as f:
            json.dump(chunk_results, f, ensure_ascii=False, indent=2, default=str)
        log.info("  Chunk %d/%d written (%d entries): %s",
                 i + 1, n_chunks, len(chunk_results), chunk_path)

    return _merge_chunks(n_chunks)


def _no_source_result(proj: str, detail: str = "") -> dict:
    note = (
        f"No CPG available for {proj}. "
        + (detail or "Source code is required (javasrc2cpg). See docs/design.md §6.1.")
    )
    return {
        "slice_status": "no_source",
        "target_nodes": [],
        "backward_slice_nodes": [],
        "forward_slice_nodes": [],
        "slice_line_numbers": [],
        "slice_source_code": "",
        "slice_note": note,
    }


def _merge_chunks(n_chunks: int) -> list[dict]:
    all_results: list[dict] = []
    for i in range(n_chunks):
        chunk_path = CHUNKS_DIR / f"chunk_{i:04d}.json"
        if not chunk_path.exists():
            log.error("Chunk %d missing at merge time: %s", i, chunk_path)
            continue
        with open(chunk_path, encoding="utf-8") as f:
            all_results.extend(json.load(f))
    log.info("Merged %d chunks → %d total entries", n_chunks, len(all_results))
    return all_results


# ── Results writing ──────────────────────────────────────────────────────────

def write_results(results: list[dict]) -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    results_path = OUTPUT_DIR / "results.json"
    with open(results_path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2, default=str)
    log.info("Results written: %s", results_path)

    # Simplified output: original entry fields + slice_source_code + slice_note
    _ORIGINAL_FIELDS = {
        "project", "file", "line", "column", "severity", "confidence",
        "extracted_cwe", "details", "type", "securityTool", "language",
        "rule_id", "code", "vulnerabilityID", "commitAuthor", "commitEmail",
        "commitHash", "commitMessage", "commitDate", "vulnHash",
        "deprecatedHashes", "securityToolVersion", "securityToolInfoUri",
        "outer_vulnerabilityID", "outer_analysisID", "outer_createdAt",
    }
    simple_results = [
        {**{k: v for k, v in r.items() if k in _ORIGINAL_FIELDS},
         "slice_status":      r.get("slice_status", ""),
         "slice_source_code": r.get("slice_source_code", ""),
         "slice_note":        r.get("slice_note", "")}
        for r in results
    ]
    simple_path = OUTPUT_DIR / "results_simple.json"
    with open(simple_path, "w", encoding="utf-8") as f:
        json.dump(simple_results, f, ensure_ascii=False, indent=2, default=str)
    log.info("Simple results written: %s", simple_path)

    status_counts = Counter(r["slice_status"] for r in results)
    cwe_counts = Counter(r.get("extracted_cwe") for r in results)
    project_counts = Counter(r["project"] for r in results)

    summary = {
        "total": len(results),
        "by_status": dict(status_counts),
        "by_project": dict(project_counts),
        "by_cwe": {k or "unknown": v for k, v in cwe_counts.most_common()},
    }
    summary_path = OUTPUT_DIR / "results_summary.json"
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    log.info("Summary written: %s", summary_path)

    print("\n── Slice Extraction Summary ─────────────────────────────")
    print(f"  Total entries : {summary['total']}")
    for status, count in sorted(status_counts.items()):
        pct = count / summary["total"] * 100
        print(f"  {status:<22}: {count:5d}  ({pct:.1f}%)")
    print()
    for proj, count in sorted(project_counts.items()):
        print(f"  {proj}: {count}")
    print("─────────────────────────────────────────────────────────\n")


# ── Entry point ──────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Java program slicing pipeline using Joern",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--stage",
        choices=["build", "slice", "all", "extract"],
        default="all",
        help=(
            "'build' = per-file CPGs only; "
            "'slice' = joern-slice only (CPGs must exist); "
            "'all' = combined build+slice then extract (default); "
            "'extract' = extraction only (slice graphs must exist)"
        ),
    )
    parser.add_argument("--force", action="store_true",
                        help="Rebuild existing artifacts and re-process existing chunks")
    parser.add_argument("--project", help="Only process this project (default: all)")
    parser.add_argument("--workers", type=int, default=1,
                        help="Parallel workers for build/slice stages (default: 1, max: 1)")
    parser.add_argument(
        "--joern-timeout", type=int, default=DEFAULT_JOERN_TIMEOUT,
        dest="joern_timeout",
        help=(
            f"Per-file joern-slice timeout in seconds (default: {DEFAULT_JOERN_TIMEOUT}). "
            "Increase when using many workers (CPU contention multiplies run time)."
        ),
    )
    parser.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK_SIZE,
                        dest="chunk_size",
                        help=f"Entries per output chunk (default: {DEFAULT_CHUNK_SIZE})")
    args = parser.parse_args()

    # Hard cap at 1 worker to avoid resource exhaustion
    workers = min(args.workers, 1)
    if workers != args.workers:
        log.warning("--workers capped at 1 to prevent resource exhaustion")

    data = load_data()
    all_projects = sorted({e["project"] for e in data})
    projects = [args.project] if args.project else all_projects

    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)

    if args.stage == "build":
        log.info("=== Stage 1: Build per-file CPGs ===")
        stage_build(data, projects, force=args.force, workers=workers)

    elif args.stage == "slice":
        log.info("=== Stage 2: Run joern-slice (per-file CPG) ===")
        stage_slice(data, projects, force=args.force,
                    workers=workers, joern_timeout=args.joern_timeout)

    elif args.stage == "all":
        log.info("=== Stage 1+2a: Build CPGs + per-file joern-slice (1 worker) ===")
        stage_build_and_slice(data, projects, force=args.force,
                              workers=workers, joern_timeout=args.joern_timeout)
        log.info("=== Stage 2b: Combined slice fallback (≤500-line files, single JVM) ===")
        stage_combined_slice(data, projects, force=args.force)
        log.info("=== Stage 3: Extract slices (force=True after build+slice) ===")
        # Always force extraction so the output reflects the current slice state
        # (extraction is pure Python — no JVM overhead, so this is fast).
        results = stage_extract(data, projects, chunk_size=args.chunk_size, force=True)
        write_results(results)

    elif args.stage == "extract":
        log.info("=== Stage 3: Extract slices (chunked, chunk_size=%d) ===", args.chunk_size)
        results = stage_extract(data, projects, chunk_size=args.chunk_size, force=args.force)
        write_results(results)

    log.info("Pipeline complete.")


if __name__ == "__main__":
    main()
