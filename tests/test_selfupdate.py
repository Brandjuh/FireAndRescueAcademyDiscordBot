"""Self-update: a failed dependency install must not leave the bot on code
it cannot run, nor hide the retry behind "Already up to date"."""

import subprocess

import pytest

import fra_bot.selfupdate as selfupdate

pytestmark = pytest.mark.asyncio


def _git(*args, cwd):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """An 'origin' one commit ahead of the bot's clone."""
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    _git("init", "-b", "main", cwd=origin)
    (origin / "requirements.txt").write_text("")
    (origin / "local.txt").write_text("shipped\n")
    _git("add", ".", cwd=origin)
    _git("commit", "-m", "old", cwd=origin)
    _git("clone", "-q", str(origin), str(clone), cwd=tmp_path)
    (origin / "new.txt").write_text("new\n")
    _git("add", ".", cwd=origin)
    _git("commit", "-m", "new", cwd=origin)
    monkeypatch.setattr(selfupdate, "REPO_ROOT", clone)
    return clone


@pytest.fixture
def pip(monkeypatch):
    """Fake pip: ``pip["code"]`` is its exit code. Git runs for real."""
    state = {"code": 0}
    real = selfupdate._run

    async def fake(*args, **kwargs):
        if "pip" in args:
            return state["code"], "ERROR: no matching distribution"
        return await real(*args, **kwargs)

    monkeypatch.setattr(selfupdate, "_run", fake)
    return state


async def test_failed_install_goes_back_and_can_be_retried(checkout, pip):
    old = _git("rev-parse", "HEAD", cwd=checkout)
    (checkout / "local.txt").write_text("edited on the Pi\n")

    pip["code"] = 1
    result = await selfupdate.perform_update()
    assert not result.ok and not result.changed
    assert "no matching distribution" in result.detail
    assert _git("rev-parse", "HEAD", cwd=checkout) == old
    assert not (checkout / "new.txt").exists()
    assert (checkout / "local.txt").read_text() == "edited on the Pi\n"

    pip["code"] = 0
    result = await selfupdate.perform_update()
    assert result.ok and result.changed
    assert (checkout / "new.txt").exists()


async def test_successful_update_then_up_to_date(checkout, pip):
    result = await selfupdate.perform_update()
    assert result.ok and result.changed and "new" in result.detail
    result = await selfupdate.perform_update()
    assert result.ok and not result.changed
