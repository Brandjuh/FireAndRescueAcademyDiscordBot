"""In-place self-update: git pull + dependency install + re-exec.

Triggered from Discord (``!fra update``). The restart uses
``os.execv`` to replace the running process with a fresh interpreter,
so it works regardless of the systemd ``Restart=`` policy and needs no
sudo. The database is closed cleanly first; SQLite's WAL makes an
abrupt stop safe anyway.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

# Repo root = parent of the fra_bot package directory.
REPO_ROOT = Path(__file__).resolve().parent.parent

# After an update the process re-execs, losing the command context. We
# leave a small marker on disk so the freshly started bot knows to post
# a "restarted" confirmation in the channel the update was run from.
_MARKER_NAME = "restart_marker.json"
_MARKER_MAX_AGE_SECONDS = 600  # ignore a stale marker from a failed start


def _marker_path(db_path: Path) -> Path:
    return Path(db_path).parent / _MARKER_NAME


def write_restart_marker(
    db_path: Path,
    *,
    channel_id: int,
    old_rev: str,
    new_rev: str,
    reason: str = "update",
) -> None:
    path = _marker_path(db_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "channel_id": int(channel_id),
                    "old_rev": old_rev,
                    "new_rev": new_rev,
                    "reason": reason,
                    "written_at": time.time(),
                }
            ),
            encoding="utf-8",
        )
    except OSError as exc:
        log.warning("Could not write restart marker: %s", exc)


async def current_rev() -> str:
    """Short HEAD revision of the running checkout (or 'unknown')."""
    return await _git_rev(REPO_ROOT)


def read_and_clear_restart_marker(db_path: Path) -> dict | None:
    """Return the marker (once) and delete it. None if absent/stale."""
    path = _marker_path(db_path)
    if not path.exists():
        return None
    data: dict | None = None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    try:
        path.unlink()
    except OSError:
        pass
    if not data:
        return None
    if time.time() - float(data.get("written_at", 0)) > _MARKER_MAX_AGE_SECONDS:
        return None  # a much older restart; don't post a confusing message
    return data


@dataclass
class UpdateResult:
    ok: bool
    changed: bool
    old_rev: str
    new_rev: str
    summary: str
    detail: str


async def _run(*args: str, cwd: Path | None = None, timeout: float = 300.0) -> tuple[int, str]:
    """Run a command, returning (exit_code, combined_output)."""
    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return 124, f"command timed out after {timeout:.0f}s: {' '.join(args)}"
    return proc.returncode, (out or b"").decode("utf-8", "replace").strip()


async def _git_rev(cwd: Path) -> str:
    code, out = await _run("git", "rev-parse", "--short", "HEAD", cwd=cwd, timeout=30)
    return out if code == 0 else "unknown"


async def perform_update() -> UpdateResult:
    """Fetch and fast-forward the current branch, install deps.

    Does NOT restart — the caller triggers the re-exec after messaging.

    When the dependency install fails, the checkout goes back to the old
    revision and the update counts as failed. Otherwise the bot would
    restart on code whose packages are missing, and the next update would
    see no new commits and never retry the install.
    """
    repo = REPO_ROOT
    if not (repo / ".git").exists():
        return UpdateResult(
            False, False, "", "", "Not a git checkout",
            f"{repo} has no .git directory; can't self-update.",
        )

    old_rev = await _git_rev(repo)

    code, branch = await _run(
        "git", "rev-parse", "--abbrev-ref", "HEAD", cwd=repo, timeout=30
    )
    if code != 0:
        return UpdateResult(False, False, old_rev, old_rev, "git error", branch)

    code, pull_out = await _run(
        "git", "pull", "--ff-only", "origin", branch, cwd=repo, timeout=180
    )
    if code != 0:
        return UpdateResult(
            False, False, old_rev, old_rev, "git pull failed", pull_out[:1500]
        )

    new_rev = await _git_rev(repo)
    if new_rev == old_rev:
        return UpdateResult(
            True, False, old_rev, new_rev, "Already up to date",
            f"No new commits on {branch} ({new_rev}).",
        )

    # Changelog for the update.
    _, log_out = await _run(
        "git", "log", "--oneline", f"{old_rev}..{new_rev}", cwd=repo, timeout=30
    )

    # Install any new/updated dependencies into the running venv.
    code, pip_out = await _run(
        sys.executable, "-m", "pip", "install", "-q", "-r",
        str(repo / "requirements.txt"), cwd=repo, timeout=300,
    )
    if code != 0:
        # --keep (not --hard) leaves local edits on the Pi alone; it refuses
        # rather than overwrite them.
        back, back_out = await _run(
            "git", "reset", "--keep", old_rev, cwd=repo, timeout=60
        )
        # The tail holds pip's actual error; the head is progress noise.
        if back == 0:
            return UpdateResult(
                False, False, old_rev, old_rev,
                f"Dependency install failed — still on {old_rev}, nothing "
                "restarted. Run the update again to retry.",
                pip_out[-1400:],
            )
        return UpdateResult(
            False, False, old_rev, new_rev,
            f"Dependency install failed and going back to {old_rev} failed "
            "too — do NOT restart; fix the checkout over SSH first",
            f"{back_out[-500:]}\n\n{pip_out[-900:]}",
        )

    return UpdateResult(
        True,
        True,
        old_rev,
        new_rev,
        f"Updated {old_rev} → {new_rev} on {branch}",
        f"{log_out}\n\ndependencies up to date",
    )


def reexec() -> None:
    """Replace this process with a fresh `python -m fra_bot`.

    Never returns on success. Argv is rebuilt to re-run the module with
    the same config-path argument this process was started with.
    """
    args = [sys.executable, "-m", "fra_bot", *sys.argv[1:]]
    log.info("Re-executing for self-update: %s", " ".join(args))
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execv(sys.executable, args)
    except OSError:
        # execv failed — do NOT leave a half-torn-down zombie. Exit
        # non-zero so systemd (Restart=on-failure) starts a fresh process.
        log.exception("os.execv failed; exiting so the supervisor restarts us")
        os._exit(1)
