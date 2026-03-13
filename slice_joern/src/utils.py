"""Shared utilities for the slice pipeline."""
import logging
import os
import signal
import subprocess
from pathlib import Path

# JVM heap limits for javasrc2cpg / joern-slice.
# 512m was far too small — it caused constant GC pressure that made even
# small CPGs (~70 KB) time out.  The host has ≥17 GB free; 4 g gives the
# JVM room to breathe while leaving plenty of RAM for the OS.
JVM_MAX_HEAP = "4g"
JVM_MIN_HEAP = "256m"

def jvm_env() -> dict:
    """Return an environment dict that caps the JVM heap for javasrc2cpg."""
    env = os.environ.copy()
    env["JAVA_OPTS"] = f"-Xmx{JVM_MAX_HEAP} -Xms{JVM_MIN_HEAP}"
    return env

# Project root is one level above src/
PROJECT_ROOT = Path(__file__).parent.parent

INPUT_DIR = PROJECT_ROOT / "input"
WORKSPACE_DIR = PROJECT_ROOT / "workspace"
OUTPUT_DIR = PROJECT_ROOT / "output"
REPOSITORIES_DIR = INPUT_DIR / "repositories"
DATA_JSON = INPUT_DIR / "data.json"

JOERN_CLI = Path("/opt/joern-cli")
JAVASRC2CPG = JOERN_CLI / "frontends" / "javasrc2cpg" / "bin" / "javasrc2cpg"
JOERN_SLICE = JOERN_CLI / "joern-slice"


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                                datefmt="%H:%M:%S")
        handler.setFormatter(fmt)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
    return logger


def run_cmd(
    cmd: list,
    timeout: int = 900,
    cwd: Path | None = None,
    env: dict | None = None,
) -> subprocess.CompletedProcess:
    """
    Run a command, raising on non-zero exit.

    Uses start_new_session=True so the subprocess gets its own process group.
    On timeout the *entire* process group (shell wrapper + JVM children) is
    killed with SIGKILL, preventing orphaned JVM processes from consuming
    system resources on subsequent calls.

    Pass `env` to override environment variables (e.g. JAVA_OPTS for JVM heap limits).
    If `env` is None, the current process environment is inherited unchanged.
    """
    log = get_logger("utils.run_cmd")
    log.info("$ %s", " ".join(str(c) for c in cmd))

    proc = subprocess.Popen(
        [str(c) for c in cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(cwd) if cwd else None,
        env=env,
        start_new_session=True,  # new session → new process group
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Kill entire process group (shell script + any JVM children)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        raise

    if proc.returncode != 0:
        log.error("Command failed (exit %d):\n%s", proc.returncode, stderr[-3000:])
        raise RuntimeError(
            f"Command failed with exit {proc.returncode}: {' '.join(str(c) for c in cmd)}"
        )
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def cpg_path(project: str) -> Path:
    return WORKSPACE_DIR / f"cpg_{project}.bin"


def slice_path(project: str) -> Path:
    return WORKSPACE_DIR / f"slice_{project}.json"


def src_copy_dir(project: str) -> Path:
    return WORKSPACE_DIR / f"src_{project}"


def file_cpg_path(project: str, rel_file: str) -> Path:
    """Per-file CPG binary built by javasrc2cpg from a single-file staging dir."""
    return WORKSPACE_DIR / "file_cpgs" / project / (rel_file + ".bin")


def file_slice_path(project: str, rel_file: str) -> Path:
    """Per-file data-flow slice JSON produced by joern-slice on a per-file CPG."""
    return WORKSPACE_DIR / "file_slices" / project / (rel_file + ".json")


CHUNKS_DIR = OUTPUT_DIR / "chunks"
