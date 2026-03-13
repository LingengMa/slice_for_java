"""
Stage 3: Extract per-entry backward data-flow slices from the global slice graph.

For each entry in data.json the pipeline:
  1. Finds CPG nodes at (or near) the target line in the target file.
  2. Performs a backward BFS over REACHING_DEF edges to collect the backward slice.
  3. Reads the actual source lines from the .java file and attaches them.

When the CPG-based slice is unavailable (joern-slice timed out or produced no nodes),
a text-based fallback is used:
  - Extracts the target line + surrounding context.
  - Identifies identifiers on the target line.
  - Collects other lines in the file that reference those identifiers.
  slice_status will be 'text_fallback' in this case.
"""
import json
import re
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from utils import get_logger, REPOSITORIES_DIR

log = get_logger("extract_slice")

# How many lines either side to search when the target line has no CPG node
FALLBACK_LINE_WINDOW = 10
# Maximum backward-BFS depth
MAX_SLICE_DEPTH = 20


# ── Graph helpers ─────────────────────────────────────────────────────────────

def build_graph_indices(graph: dict) -> tuple[dict, dict, dict, dict]:
    """
    Build lookup structures from the raw slice graph.

    Returns:
        node_by_id      - {node_id: node_dict}
        backward_adj    - {dst_id: [src_id, ...]}  (follow backward to find influencers)
        forward_adj     - {src_id: [dst_id, ...]}  (follow forward to find influenced nodes)
        file_line_index - {(basename, line_number): [node_id, ...]}
    """
    node_by_id: dict[int, dict] = {n["id"]: n for n in graph["nodes"]}

    backward_adj: dict[int, list[int]] = defaultdict(list)
    forward_adj:  dict[int, list[int]] = defaultdict(list)
    for edge in graph["edges"]:
        if edge.get("label") == "REACHING_DEF":
            backward_adj[edge["dst"]].append(edge["src"])
            forward_adj[edge["src"]].append(edge["dst"])

    file_line_index: dict[tuple, list[int]] = defaultdict(list)
    for n in graph["nodes"]:
        fname = Path(n.get("parentFile") or "").name
        line = n.get("lineNumber")
        if fname and line is not None:
            file_line_index[(fname, int(line))].append(n["id"])

    return node_by_id, backward_adj, forward_adj, file_line_index


def find_target_nodes(
    file_line_index: dict,
    file_path: str,
    target_line: int,
    window: int = FALLBACK_LINE_WINDOW,
) -> tuple[list[int], bool]:
    """
    Return (node_ids, exact_match).

    Tries the exact line first; if empty, expands to ±window lines.
    """
    basename = Path(file_path).name

    exact = file_line_index.get((basename, target_line), [])
    if exact:
        return exact, True

    nearby: list[int] = []
    for delta in range(1, window + 1):
        nearby.extend(file_line_index.get((basename, target_line - delta), []))
        nearby.extend(file_line_index.get((basename, target_line + delta), []))
    return nearby, False


def _slice_bfs(
    start_ids: list[int],
    node_by_id: dict,
    adj: dict,
    max_depth: int = MAX_SLICE_DEPTH,
) -> list[dict]:
    """BFS over REACHING_DEF edges using the provided adjacency dict.

    Pass *backward_adj* for backward slicing (what influences the target) or
    *forward_adj* for forward slicing (what the target influences).
    """
    visited: set[int] = set()
    queue: deque[tuple[int, int]] = deque()

    for nid in start_ids:
        if nid not in visited:
            visited.add(nid)
            queue.append((nid, 0))

    while queue:
        nid, depth = queue.popleft()
        if depth >= max_depth:
            continue
        for neighbour in adj.get(nid, []):
            if neighbour not in visited:
                visited.add(neighbour)
                queue.append((neighbour, depth + 1))

    return [node_by_id[nid] for nid in visited if nid in node_by_id]


def backward_bfs(
    start_ids: list[int],
    node_by_id: dict,
    backward_adj: dict,
    max_depth: int = MAX_SLICE_DEPTH,
) -> list[dict]:
    """Backward BFS — returns nodes that *influence* the start nodes."""
    return _slice_bfs(start_ids, node_by_id, backward_adj, max_depth)


def forward_bfs(
    start_ids: list[int],
    node_by_id: dict,
    forward_adj: dict,
    max_depth: int = MAX_SLICE_DEPTH,
) -> list[dict]:
    """Forward BFS — returns nodes that the start nodes *influence*."""
    return _slice_bfs(start_ids, node_by_id, forward_adj, max_depth)


# ── Source code reader ────────────────────────────────────────────────────────

def _load_source_lines(project: str, file_path: str) -> list[str] | None:
    """Read the Java source file and return its lines (1-indexed via list[0] == line 1)."""
    full_path = REPOSITORIES_DIR / project / file_path
    if not full_path.exists():
        return None
    with open(full_path, errors="replace") as f:
        return f.readlines()


def extract_source_for_lines(
    project: str,
    file_path: str,
    line_numbers: list[int],
    context: int = 0,
) -> str:
    """Return the source text for the given line numbers (1-based), with optional context."""
    lines = _load_source_lines(project, file_path)
    if lines is None:
        return ""

    relevant: set[int] = set()
    for ln in line_numbers:
        for delta in range(-context, context + 1):
            idx = ln + delta
            if 1 <= idx <= len(lines):
                relevant.add(idx)

    return "".join(
        f"{ln:4d}: {lines[ln - 1]}"
        for ln in sorted(relevant)
    )


# ── Text-based fallback (used when joern-slice is unavailable) ────────────────

# Java identifiers: start with letter/_/$, followed by alphanumerics/_/$
_JAVA_IDENT = re.compile(r'\b([A-Za-z_$][A-Za-z0-9_$]{1,})\b')
# Java keywords and noise tokens to skip when collecting identifiers
_JAVA_KEYWORDS = frozenset({
    "abstract", "assert", "boolean", "break", "byte", "case", "catch", "char",
    "class", "const", "continue", "default", "do", "double", "else", "enum",
    "extends", "final", "finally", "float", "for", "goto", "if", "implements",
    "import", "instanceof", "int", "interface", "long", "native", "new",
    "package", "private", "protected", "public", "return", "short", "static",
    "strictfp", "super", "switch", "synchronized", "this", "throw", "throws",
    "transient", "try", "void", "volatile", "while", "true", "false", "null",
    # Common Java stdlib noise
    "String", "Object", "Integer", "Long", "Double", "Float", "Boolean",
    "List", "Map", "Set", "Array", "ArrayList", "HashMap", "HashSet",
    "System", "Math", "Exception", "RuntimeException", "Override",
    "out", "err", "println", "print", "printf", "format",
    "length", "size", "get", "set", "add", "remove", "contains",
    "equals", "hashCode", "toString", "valueOf",
    "log", "info", "debug", "warn", "error",
})

# Minimum identifier length to be considered meaningful
_MIN_IDENT_LEN = 3

# If an identifier appears in more than this fraction of file lines, it is
# too common (method name, class name, etc.) to be useful for slicing.
_MAX_IDENT_FREQ = 0.05

# Maximum number of lines to include in a text-based slice result
_MAX_SLICE_LINES = 50

_INLINE_COMMENT = re.compile(r'//.*$')


def _strip_comment(line: str) -> str:
    """Remove single-line // comments before parsing identifiers."""
    return _INLINE_COMMENT.sub("", line)


def _extract_identifiers(line: str) -> set[str]:
    """Extract meaningful Java identifiers from a line of code (comments stripped)."""
    clean = _strip_comment(line)
    return {
        m.group(1)
        for m in _JAVA_IDENT.finditer(clean)
        if m.group(1) not in _JAVA_KEYWORDS
        and len(m.group(1)) >= _MIN_IDENT_LEN
    }


def _filter_by_frequency(identifiers: set[str], all_lines: list[str]) -> set[str]:
    """
    Remove identifiers that are too common across the file.

    If an identifier appears in more than _MAX_IDENT_FREQ * len(all_lines) lines
    it is treated as a structural/noise token and dropped.
    """
    if not identifiers or not all_lines:
        return identifiers
    threshold = max(2, int(_MAX_IDENT_FREQ * len(all_lines)))
    filtered = set()
    for ident in identifiers:
        pattern = re.compile(r'\b' + re.escape(ident) + r'\b')
        count = sum(1 for ln in all_lines if pattern.search(ln))
        if count <= threshold:
            filtered.add(ident)
    return filtered


def _extract_enclosing_method(lines: list[str], target_line: int) -> set[int]:
    """
    Return the line numbers of the Java method that contains target_line.

    Uses a simple brace-counting heuristic: scan backwards for the method
    signature (a `{` preceded by a method-like header), then forward to the
    matching `}`.  Falls back to an empty set if the structure cannot be found.
    """
    n = len(lines)
    # Scan backwards to find the opening brace of the enclosing block
    depth = 0
    open_line = None
    for i in range(target_line - 1, -1, -1):  # 0-indexed
        for ch in reversed(lines[i]):
            if ch == '}':
                depth += 1
            elif ch == '{':
                if depth == 0:
                    open_line = i  # 0-indexed
                    break
                depth -= 1
        if open_line is not None:
            break

    if open_line is None:
        return set()

    # Scan forward from open_line to find the matching closing brace
    depth = 0
    close_line = None
    for i in range(open_line, n):
        for ch in lines[i]:
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    close_line = i  # 0-indexed
                    break
        if close_line is not None:
            break

    if close_line is None:
        return set()

    # Include the method signature line(s) just above the opening brace
    sig_start = max(0, open_line - 3)
    return set(range(sig_start + 1, close_line + 2))  # convert to 1-indexed line numbers


def text_based_slice(
    project: str,
    file_path: str,
    target_line: int,
    context_lines: int = 5,
) -> dict[str, Any]:
    """
    Text-based backward slice approximation.

    Used as fallback when joern-slice is unavailable or produced no nodes.
    Strategy:
      1. Extract ±context_lines around the target (immediate context).
      2. Collect identifiers from the target line (comments stripped; rare
         identifiers only — common ones are filtered out by frequency).
      3. Find all other lines that reference those identifiers.
      4. Cap total results at _MAX_SLICE_LINES, keeping the lines closest
         to the target line (most likely to be related).

    slice_status will be 'text_fallback'.
    """
    lines = _load_source_lines(project, file_path)
    if lines is None:
        return {
            "slice_status": "no_source",
            "target_nodes": [],
            "backward_slice_nodes": [],
            "slice_line_numbers": [],
            "slice_source_code": "",
            "slice_note": f"Source file not found for text fallback: {file_path}",
        }

    n = len(lines)
    target_text = lines[target_line - 1] if 1 <= target_line <= n else ""

    # Extract identifiers, filter out comments first, then remove high-frequency tokens
    raw_identifiers = _extract_identifiers(target_text)
    identifiers = _filter_by_frequency(raw_identifiers, lines)

    # Start with immediate context window (always included)
    context_set: set[int] = set()
    for delta in range(-context_lines, context_lines + 1):
        idx = target_line + delta
        if 1 <= idx <= n:
            context_set.add(idx)

    if identifiers:
        # Collect additional lines referencing the filtered identifiers
        extra: set[int] = set()
        ident_pattern = re.compile(
            r'\b(?:' + '|'.join(re.escape(i) for i in identifiers) + r')\b'
        )
        for ln, text in enumerate(lines, start=1):
            if ln not in context_set and ident_pattern.search(_strip_comment(text)):
                extra.add(ln)

        combined = context_set | extra
        id_note = f"Identifiers tracked: {sorted(identifiers)}"
    else:
        # Line is a comment or bare constant — extract the enclosing method body
        # so the reader can see the full context of the vulnerability location.
        method_lines = _extract_enclosing_method(lines, target_line)
        combined = context_set | method_lines
        id_note = "(none — line is a comment or constant; enclosing method extracted)"

    # Apply line cap, keeping lines closest to target
    if len(combined) > _MAX_SLICE_LINES:
        combined = set(sorted(combined, key=lambda x: abs(x - target_line))[:_MAX_SLICE_LINES])

    line_numbers = sorted(combined)
    source_code = "".join(f"{ln:4d}: {lines[ln - 1]}" for ln in line_numbers)
    note = (
        f"joern-slice unavailable; text-based fallback used for {Path(file_path).name} "
        f"line {target_line}. {id_note}"
    )
    return {
        "slice_status": "text_fallback",
        "target_nodes": [],
        "backward_slice_nodes": [],
        "slice_line_numbers": line_numbers,
        "slice_source_code": source_code,
        "slice_note": note,
    }


# ── Per-entry extraction ──────────────────────────────────────────────────────

def extract_entry_slice(
    entry: dict[str, Any],
    node_by_id: dict,
    backward_adj: dict,
    forward_adj: dict,
    file_line_index: dict,
) -> dict[str, Any]:
    """
    Extract the bidirectional (backward + forward) slice for a single data.json entry.

    - Backward slice: statements that *define* values used at the target line.
    - Forward slice:  statements that the target line's definitions *flow into*.

    Returns a dict that is merged into the entry's output record.
    """
    target_line = int(entry["line"])
    file_path = entry["file"]
    project = entry["project"]

    target_ids, exact_match = find_target_nodes(
        file_line_index, file_path, target_line
    )

    if not target_ids:
        return {
            "slice_status": "no_nodes",
            "target_nodes": [],
            "backward_slice_nodes": [],
            "forward_slice_nodes": [],
            "slice_line_numbers": [],
            "slice_source_code": "",
            "slice_note": (
                f"No CPG nodes found at or within ±{FALLBACK_LINE_WINDOW} lines "
                f"of line {target_line} in {Path(file_path).name}. "
                "The target may be a comment, import, or annotation."
            ),
        }

    # Serialize only the fields we want to keep in output (drop large/redundant fields)
    def _slim(node: dict) -> dict:
        return {k: node.get(k) for k in
                ("id", "code", "lineNumber", "columnNumber", "label",
                 "name", "parentFile", "parentMethod", "typeFullName")}

    target_nodes_out = [_slim(node_by_id[nid]) for nid in target_ids if nid in node_by_id]

    bwd_nodes = backward_bfs(target_ids, node_by_id, backward_adj)
    fwd_nodes  = forward_bfs(target_ids, node_by_id, forward_adj)

    # Combined line set for source reconstruction (union of both directions)
    all_lines = sorted({
        n["lineNumber"]
        for n in (*bwd_nodes, *fwd_nodes)
        if n.get("lineNumber")
    })
    source_code = extract_source_for_lines(project, file_path, all_lines)

    return {
        "slice_status": "success" if exact_match else "no_nodes_fallback",
        "target_nodes": target_nodes_out,
        "backward_slice_nodes": [_slim(n) for n in bwd_nodes],
        "forward_slice_nodes":  [_slim(n) for n in fwd_nodes],
        "slice_line_numbers": all_lines,
        "slice_source_code": source_code,
        "slice_note": (
            "" if exact_match
            else f"Exact line {target_line} had no CPG nodes; "
                 f"using ±{FALLBACK_LINE_WINDOW}-line fallback."
        ),
    }


# ── Batch extraction ──────────────────────────────────────────────────────────

def extract_all_slices(
    data: list[dict],
    graphs: dict[str, dict],
) -> list[dict]:
    """
    Extract slices for all data.json entries.

    Args:
        data:   list of raw data.json entries
        graphs: {project: graph_dict}  (only projects with a built slice graph)

    Returns:
        list of output records (one per input entry)
    """
    # Pre-build index per project
    indices: dict[str, tuple] = {}
    for project, graph in graphs.items():
        indices[project] = build_graph_indices(graph)

    results: list[dict] = []
    stats = {"success": 0, "no_nodes": 0, "no_nodes_fallback": 0, "no_source": 0}

    for entry in data:
        project = entry["project"]
        out = dict(entry)  # keep all original fields

        if project not in indices:
            out["slice_status"] = "no_source"
            out["target_nodes"] = []
            out["backward_slice_nodes"] = []
            out["forward_slice_nodes"] = []
            out["slice_line_numbers"] = []
            out["slice_source_code"] = ""
            out["slice_note"] = (
                f"No CPG available for {project}. "
                "Source code is required (javasrc2cpg) but not present in "
                "input/repositories. See docs/design.md §6.1."
            )
            stats["no_source"] += 1
        else:
            node_by_id, backward_adj, forward_adj, file_line_index = indices[project]
            slice_info = extract_entry_slice(entry, node_by_id, backward_adj, forward_adj, file_line_index)
            out.update(slice_info)
            status = slice_info["slice_status"]
            if status == "success":
                stats["success"] += 1
            elif status == "no_nodes_fallback":
                stats["no_nodes_fallback"] += 1
            else:
                stats["no_nodes"] += 1

        results.append(out)

    log.info(
        "Slice extraction complete — success: %d, fallback: %d, no_nodes: %d, no_source: %d",
        stats["success"], stats["no_nodes_fallback"], stats["no_nodes"], stats["no_source"],
    )
    return results
