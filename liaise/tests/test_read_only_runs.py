"""What a read-only run is started with: the tools it has are listed, and there is no shell."""

import pytest

from liaise.processor import ClaudeHeadless, Job, read_only_args
from liaise.review import ReviewPolicy
from liaise.tests.test_review import LIB, _subject, world  # noqa: F401  (a fixture)


def _argv(job, tmp_path, mode="fresh"):
    run_dir = tmp_path / "runs" / "r"
    return ClaudeHeadless(runs_dir=tmp_path / "runs")._argv(
        job, prompt_path=run_dir / "prompt.md", mode=mode, session_id="s"
    )


def _values(argv, flag):
    """Every value given to ``flag``, up to the next flag, over all its uses."""
    found = []
    for at, item in enumerate(argv):
        if item == flag:
            for value in argv[at + 1 :]:
                if value.startswith("--"):
                    break
                found.append(value)
    return found


@pytest.mark.parametrize("mode", ["auto", "acceptEdits", "bypassPermissions"])
def test_a_read_only_job_ignores_the_permission_mode(tmp_path, mode):
    job = Job("r", "c", "s", "p", str(tmp_path), mode, 5, {}, read_only=True)
    argv = _argv(job, tmp_path)
    assert _values(argv, "--permission-mode") == ["dontAsk"]
    assert _values(argv, "--tools") == ["Read,Grep,Glob"]
    assert _values(argv, "--add-dir") == [str(tmp_path / "runs" / "r")]
    assert {"--restricted", "--safe-mode", "--strict-mcp-config"} <= set(argv)
    assert argv[-2:] == ["--session-id", "s"]


def test_a_resumed_read_only_job_has_the_same_limits(tmp_path):
    job = Job("r", "c", "s", "p", str(tmp_path), "auto", 5, {}, read_only=True)
    first, again = (_argv(job, tmp_path, mode) for mode in ("fresh", "resume"))
    assert again[:-2] == first[:-2] and again[-2:] == ["--resume", "s"]


def test_any_other_job_keeps_its_permission_mode_and_tools(tmp_path):
    argv = _argv(Job("r", "c", "s", "p", str(tmp_path), "auto", 5, {}), tmp_path)
    assert _values(argv, "--permission-mode") == ["auto"]
    assert not set(argv) & {"--tools", "--add-dir", "--restricted", "--safe-mode"}


def test_a_review_is_read_only(world, tmp_path):  # noqa: F811
    world.pull()
    world.tick()
    (job,) = world.processor.jobs
    assert job.read_only
    argv = _argv(job, tmp_path)
    at = argv.index("--restricted")
    assert argv[at : at + len(read_only_args())] == read_only_args()


def test_a_review_that_runs_the_tests_keeps_a_shell_without_the_posting_commands(
    world, tmp_path
):  # noqa: F811
    world.subject = _subject(
        world.workspace, review=ReviewPolicy(authors=("pat",), run_tests=True)
    )
    world.pull()
    world.tick()
    (job,) = world.processor.jobs
    assert not job.read_only
    denied = _values(_argv(job, tmp_path), "--disallowedTools")
    assert {
        "Bash(gh:*)",
        "Bash(git push:*)",
        "Bash(git * push)",
        "Bash(git * push *)",
        "Bash(correspond:*)",
    } <= set(denied)


def test_without_a_checkout_a_review_is_read_only_and_works_from_the_diff(world):  # noqa: F811
    policy = ReviewPolicy(authors=("pat",), repos=(LIB,), run_tests=True)
    world.subject = _subject(world.workspace, review=policy)
    world.pull(3, repo=LIB)
    world.tick()
    (job,) = world.processor.jobs
    assert job.read_only
    assert "Do not approve what the diff alone cannot settle" in job.prompt
    assert "`gh`" not in job.prompt.split("## The pull request")[1]
