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


# ---------------------------------------------------------------- exit codes with a fake docker / curl on PATH
# The script runs for real (clone, .env, override, cleanup) against stubs: FAKE_FAIL names the step that fails
# (pytest | up | readyz | none). Every failed step must end in exit 1 AFTER the cleanup ran.

FAKE_DOCKER = r"""#!/usr/bin/env bash
{ printf "docker %s" "$*" | tr "\n" " "; echo; } >> "$FAKE_LOG"   # one line per call
case " $* " in
  *" run "*) echo "1 passed in 0.01s"; [ "$FAKE_FAIL" = pytest ] && exit 1; exit 0 ;;
  *" up "*) [ "$FAKE_FAIL" = up ] && { echo "failed to solve" >&2; exit 1; }; exit 0 ;;
esac
exit 0
"""

FAKE_CURL = r"""#!/usr/bin/env bash
echo "curl $*" >> "$FAKE_LOG"
[ "$FAKE_FAIL" = readyz ] && { printf 503; exit 0; }
printf 200
"""


def _fake_bin(tmp_path: Path) -> Path:
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    for name, body in (("docker", FAKE_DOCKER), ("curl", FAKE_CURL)):
        (bin_dir / name).write_text(body, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    return bin_dir


@pytest.fixture()
def repo_with_env_example(tiny_repo: Path) -> Path:
    (tiny_repo / ".env.example").write_text("OPENROUTER_API_KEY=\nAPI_KEYS=\n", encoding="utf-8")
    (tiny_repo / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    _git(tiny_repo, "add", "-A")
    _git(tiny_repo, "commit", "-q", "-m", "env example")
    return tiny_repo


def _run_faked(repo: Path, tmp_path: Path, fail: str) -> tuple[subprocess.CompletedProcess, str]:
    log = tmp_path / f"fake-{fail}.log"
    env = {"PATH": f"{_fake_bin(tmp_path)}:/usr/local/bin:/usr/bin:/bin", "HOME": str(repo.parent),
           "FAKE_LOG": str(log), "FAKE_FAIL": fail, "TMPDIR": str(tmp_path)}
    proc = subprocess.run(["bash", str(repo / "scripts" / SCRIPT.name)], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=60)
    return proc, log.read_text(encoding="utf-8") if log.exists() else ""


@needs_git
@pytest.mark.parametrize("fail", ["pytest", "up", "readyz"])
def test_failed_step_exits_1_after_cleanup(repo_with_env_example: Path, tmp_path: Path, fail: str):
    proc, calls = _run_faked(repo_with_env_example, tmp_path, fail)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 1, f"FAKE_FAIL={fail}: exit {proc.returncode}\n{out}"
    if fail != "pytest":        # the stack was started (or tried): the cleanup takes it down
        assert "down -v" in calls, calls
    assert not list(tmp_path.glob("aieng-cc.*")), "the temp dir must be removed"


@needs_git
def test_all_steps_ok_exits_0(repo_with_env_example: Path, tmp_path: Path):
    proc, calls = _run_faked(repo_with_env_example, tmp_path, "none")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "result=PASS" in proc.stdout
    assert "down -v" in calls


@needs_git
def test_stack_is_started_with_the_readme_command(repo_with_env_example: Path, tmp_path: Path):
    """The check runs the quick-start command of the README as is: no separate build that would hide a build race."""
    command = "up -d --build --wait"
    assert f"docker compose {command}" in (ROOT / "README.md").read_text(encoding="utf-8")
    _, calls = _run_faked(repo_with_env_example, tmp_path, "none")
    stack = [c.rstrip() for c in calls.splitlines() if " compose " in c]
    assert [c for c in stack if " up " in c] and all(c.endswith(f" {command}") for c in stack if " up " in c), stack
    assert not [c for c in stack if re.search(r"(?<!-)\bbuild\b", c)], stack
