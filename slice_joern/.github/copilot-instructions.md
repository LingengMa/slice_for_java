# Copilot instructions for `slice_joern`

## Run commands

Always activate the Conda environment first:

```bash
conda activate slice_java   # Python 3.11
```

Run from the repo root (not from inside `src/`):

```bash
# Full pipeline (build CPG → per-file joern-slice in parallel → extract slices)
python src/main.py

# Individual stages
python src/main.py --stage build    # Stage 1: build project CPG with javasrc2cpg
python src/main.py --stage slice    # Stage 2: run joern-slice per file (parallel)
python src/main.py --stage extract  # Stage 3: merge file slice graphs + extract

# Useful flags
python src/main.py --force                              # force rebuild of cached artifacts
python src/main.py --project systemds-3.1.0-rc1        # single project only
python src/main.py --workers 8                         # parallel workers for Stage 2 (default: 4)

# Each stage module is also directly executable
python src/build_cpg.py --project systemds-3.1.0-rc1
python src/run_slice.py  --project systemds-3.1.0-rc1
```

Joern CLI is installed at `/opt/joern-cli/`. Key binaries:
- `/opt/joern-cli/frontends/javasrc2cpg/bin/javasrc2cpg` — Java source dir → CPG (requires a directory, not a single file)
- `/opt/joern-cli/joern-slice` — CPG → data-flow slice graph

## High-level architecture

Three-stage data-driven pipeline orchestrated by `src/main.py`:

```
input/data.json  +  input/repositories/<project>/
        │
        ▼ src/build_cpg.py  (once per project)
  workspace/src_<project>/          ← filtered source file staging dir (335 files, not all 1383)
  workspace/cpg_<project>.bin       ← Joern CPG binary
        │
        ▼ src/run_slice.py  (per unique file, in parallel)
  workspace/file_slices/<project>/<rel_file>.json   ← per-file slice graph
        │
        ▼ src/extract_slice.py
  output/results.json               ← per-entry backward slices
  output/results_summary.json       ← aggregate stats
```

**Stage 1 — CPG build (`build_cpg.py`):** Only the Java files referenced in `data.json` are staged into `workspace/src_<project>/` before calling `javasrc2cpg`. This reduces the CPG to 335 files instead of 1383.

**Stage 2 — Per-file slice graphs (`run_slice.py`):** For each unique referenced file, calls `joern-slice data-flow <project_cpg> --file-filter <basename>`. This is much faster than one global run because each invocation only generates slices for that file's nodes. Runs in parallel via `ThreadPoolExecutor(max_workers=N)`. Results are cached as `workspace/file_slices/<project>/<rel_path>.json`.

**Stage 3 — Extraction (`extract_slice.py`):** Merges per-file slice graphs back into a project-level graph (`load_project_graphs_from_files`), then for each `data.json` entry finds CPG nodes at `(basename(file), line)`, performs backward BFS over `REACHING_DEF` edges (max depth 20), and reads actual `.java` source lines to populate `slice_source_code`.

`input/data.json` has 1652 vulnerability records across two projects:
- `systemds-3.1.0-rc1` — Java source available, fully processable (335 unique files)
- `systemds-2.1.0-rc3` — **JAR only, no source**; all 726 entries get `slice_status: no_source`

## Key conventions

- **Paths via `utils.py`**: All path constants and helpers (`cpg_path(project)`, `slice_path(project)`, `file_slice_path(project, rel_file)`, `src_copy_dir(project)`, etc.) are defined in `src/utils.py`. Never hardcode paths.
- **Idempotency via caching**: All stages skip work if their output artifact already exists. Use `--force` to override. The per-file granularity of Stage 2 means partial runs restart cleanly.
- **Target file resolution**: `project` + `file` fields from `data.json` map to `input/repositories/<project>/<file>` (full relative path including `src/main/java/...`). The slice graph index uses only the **basename** of `file` for node lookup.
- **`slice_status` values**: `success` (exact line hit), `no_nodes_fallback` (±5-line window used), `no_nodes` (nothing found in window), `no_source` (no CPG for this project).
- **Logging**: Use `get_logger(name)` from `utils.py`. Each module declares `log = get_logger("<module_name>")` at module level. Python `logging` is thread-safe; it works correctly under `ThreadPoolExecutor`.
- **Non-README docs** go in `docs/`. `docs/design.md` is the authoritative reference for data formats, output schema, architecture rationale, and known limitations (including the `systemds-2.1.0-rc3` no-source issue).
