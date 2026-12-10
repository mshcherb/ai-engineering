"""scripts/ci_clean_checkout.sh (HW4 C7, clean-checkout check): offline checks only, no Docker, no network.

The script itself clones the committed HEAD, runs the tests in a fresh python:3.12-slim container and brings the
stack up under its own compose project; here we check what can be checked without Docker: the syntax, that it
refuses a dirty working tree, that every run gets its own project name / image tag / host port (never the main
stack's), that it never reads the repo's own .env, that the cleanup takes the test project down with its volumes,
and that `make clean-checkout` runs it.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "ci_clean_checkout.sh"

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                           "-c", "commit.gpgsign=false", *args],
                          capture_output=True, text=True, check=True).stdout


@pytest.fixture()
def tiny_repo(tmp_path: Path) -> Path:
    """A throwaway git repo holding a copy of the script (the script works on the repo it lives in)."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, repo / "scripts" / SCRIPT.name)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(repo.parent)}
    return subprocess.run(["bash", str(repo / "scripts" / SCRIPT.name), *args], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=60)


def test_script_exists_and_is_executable():
    assert SCRIPT.is_file()
    assert SCRIPT.stat().st_mode & 0o111, "scripts/ci_clean_checkout.sh must be executable"


def test_bash_syntax_ok():
    proc = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_strict_mode():
    assert re.search(r"^set -[a-z]*e[a-z]*u[a-z]* -o pipefail|^set -euo pipefail", _text(), re.M)


@needs_git
def test_refuses_dirty_tree(tiny_repo: Path):
    (tiny_repo / "README.md").write_text("changed\n", encoding="utf-8")
    proc = _run(tiny_repo, "--dry-run")
    assert proc.returncode == 2, proc.stdout + proc.stderr
    assert "dirty" in proc.stderr.lower()


@needs_git
def test_refuses_untracked_files(tiny_repo: Path):
    (tiny_repo / "new.txt").write_text("x\n", encoding="utf-8")
    proc = _run(tiny_repo, "--dry-run")
    assert proc.returncode == 2
    assert "dirty" in proc.stderr.lower()


@needs_git
def test_allow_dirty_still_tests_the_committed_sha(tiny_repo: Path):
    (tiny_repo / "README.md").write_text("changed\n", encoding="utf-8")
    sha = _git(tiny_repo, "rev-parse", "HEAD").strip()
    proc = _run(tiny_repo, "--allow-dirty", "--dry-run")
    assert proc.returncode == 0, proc.stderr
    assert f"sha={sha}" in proc.stdout


@needs_git
def test_dry_run_prints_sha_and_unique_isolated_names(tiny_repo: Path):
    sha = _git(tiny_repo, "rev-parse", "HEAD").strip()
    a, b = _run(tiny_repo, "--dry-run"), _run(tiny_repo, "--dry-run")
    assert a.returncode == 0 and b.returncode == 0, a.stderr + b.stderr
    for proc in (a, b):
        assert f"sha={sha}" in proc.stdout

    def field(proc, name):
        m = re.search(rf"^{name}=(\S+)$", proc.stdout, re.M)
        assert m, f"{name}= missing in --dry-run output:\n{proc.stdout}"
        return m.group(1)

    assert field(a, "project") != field(b, "project"), "every run needs its own compose project"
    for proc in (a, b):
        assert field(proc, "project") != "ai-engineering"
        assert field(proc, "image") != "ai-engineering-app"
        assert field(proc, "port") != "8000"


@needs_git
def test_unknown_ref_fails(tiny_repo: Path):
    proc = _run(tiny_repo, "--dry-run", "no-such-ref")
    assert proc.returncode != 0


def test_never_reads_the_repos_own_env():
    """Only the clone's .env is written; the repo's .env is never read, copied or mounted."""
    for n, line in enumerate(_text().splitlines(), 1):
        code = line.split("#", 1)[0]
        for m in re.finditer(r"\.env\b(?!\.example)", code):
            assert "$CLONE" in code or "${CLONE}" in code, f"line {n} touches a .env outside the clone: {line}"
    assert "--env-file" not in _text()


def test_cleanup_takes_the_test_project_down_with_volumes():
    text = _text()
    assert re.search(r"trap\s+\S*cleanup\S*\s+EXIT", text), "cleanup must run on every exit"
    assert re.search(r'docker compose[^\n]*-p "\$PROJECT"[^\n]*down -v', text)
    assert re.search(r'rm -rf "\$TMP"', text)


def test_makefile_target():
    mk = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert re.search(r"^clean-checkout:", mk, re.M)
    assert "scripts/ci_clean_checkout.sh" in mk
    assert re.search(r"^\.PHONY:.*\bclean-checkout\b", mk, re.M)
