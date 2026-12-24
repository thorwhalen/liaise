"""What a read-only run is started with: the tools it has are listed, and there is no shell."""

import json
import tempfile
from datetime import timedelta

import pytest

from liaise.model import Health
from liaise.processor import (
    READ_ONLY_MIN_VERSION,
    ClaudeHeadless,
    EchoProcessor,
    Job,
    cli_version,
    read_only_args,
)
from liaise.review import ReviewPolicy
from liaise.tests._fake_claude import argv_log, fake_claude
from liaise.tests.test_review import LIB, NOW, SLUG, _subject, world  # noqa: F401  (a fixture)
from liaise.tick import status_lines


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


# ---- a claude that is too old for them ----


def _asked(tmp_path, *, read_only=True, **fake):
    """What preflight says of a job, with a claude that answers as ``fake`` says."""
    claude = fake_claude(tmp_path / "claude", **fake)
    processor = ClaudeHeadless(claude_bin=claude, runs_dir=tmp_path / "runs")
    job = Job("r", "c", "s", "p", str(tmp_path), "auto", 5, {}, read_only=read_only)
    return processor.preflight(job)


@pytest.mark.parametrize(
    "said, version",
    [
        ("2.1.247 (Claude Code)", "2.1.247"),
        ("v2.1.99 (Claude Code)", "2.1.99"),
        ("2.0.999", "2.0.999"),
        ("1.9", "1.9"),
        ("v2.1.99", "2.1.99"),
        ("Claude Code 2.1.200", "2.1.200"),
        ("\x1b[1m2.1.200\x1b[0m (Claude Code)", "2.1.200"),
        ("A new version is there: 2.1.300\n2.1.200 (Claude Code)", "2.1.200"),
    ],
)
def test_a_read_only_run_needs_a_claude_that_knows_its_flags(tmp_path, said, version):
    health = _asked(tmp_path, version=said)
    assert (health.ok, health.error) == (False, "outdated_cli")
    assert "2.1.248 or later" in health.detail and f"this is {version}:" in health.detail
    assert not (tmp_path / "runs").exists(), "nothing is started"


@pytest.mark.parametrize(
    "said",
    ["2.1.248 (Claude Code)", "v2.1.300 (Claude Code)", "2.1.300-beta.1.2 (Claude Code)", "2.1.300+build.1.0 (Claude Code)",
     "\x1b[?25l2.1.300 (Claude Code)", "Updated from 2.1.200 (Claude Code) to 2.1.300 (Claude Code)", "2.1.1000", "2.2",
     "3.0.0-beta.1", "", "a build of mine", "9" * 6000 + ".1", "x" * 9_996 + "\n2.1.300 (Claude Code)", "\n" * 9_990],
)  # fmt: skip
def test_one_that_is_new_enough_or_does_not_say_passes(tmp_path, said):
    assert _asked(tmp_path, version=said) == Health(ok=True)


def test_any_other_run_is_not_asked_the_version(tmp_path):
    assert _asked(tmp_path, read_only=False, version="1.0.0") == Health(ok=True)
    assert json.loads(argv_log(tmp_path / "claude").read_text()) == ["auth", "status"]


def test_an_expired_login_is_still_seen(tmp_path):
    assert _asked(tmp_path, auth="auth_expired").error == "auth_expired"


@pytest.mark.parametrize("read_only", [True, False])
def test_without_a_folder_for_temporary_files_the_login_is_asked_all_the_same(tmp_path, monkeypatch, read_only):
    def none(*args, **kwargs):
        raise FileNotFoundError("no usable temporary folder")

    monkeypatch.setattr(tempfile, "TemporaryFile", none)
    assert _asked(tmp_path, read_only=read_only) == Health(ok=True)
    assert _asked(tmp_path, read_only=read_only, auth="auth_expired").error == "auth_expired"


def test_the_version_needed_is_a_version():
    assert cli_version(".".join(map(str, READ_ONLY_MIN_VERSION))) == READ_ONLY_MIN_VERSION


def test_a_claude_that_is_too_old_holds_nothing_and_is_told_once_a_day(world):  # noqa: F811
    old = Health(ok=False, error="outdated_cli", detail="it needs 2.1.248, and this is 2.0.0")
    world.processor = EchoProcessor(health=old)
    world.pull(7)
    world.pull(8)
    report = world.tick()
    assert not world.processor.jobs and not list(world.ledger.holds())
    assert any(old.detail in line for line in report.plan_lines)
    told = lambda: [t for t, _, _ in world.notes if "outdated_cli" in t]  # noqa: E731
    assert len(told()) == 1, "one for all the reviews that wait"
    notes = lambda: [e.text for c in world.ledger.cases() for e in c.entries if e.kind == "note"]  # noqa: E731
    assert notes() == [old.detail] * 2, "each has the version needed"
    status = status_lines({SLUG: world.subject}, world.store, global_config=world.config, now=NOW)
    assert "digest notes: 0" in status, "they are no run's notes"

    world.tick(NOW + timedelta(minutes=30))
    assert len(world.processor.preflights) == 2, "asked again after an hour, not at each tick"
    world.tick(NOW + timedelta(hours=2))
    assert len(world.processor.preflights) == 4 and len(told()) == 1
    world.tick(NOW + timedelta(hours=26))
    assert len(told()) == 2

    assert len(notes()) == 2
    world.processor = EchoProcessor()
    for hours in (28, 29, 30):  # one run at a time
        world.tick(NOW + timedelta(hours=hours))
    assert len(world.processor.jobs) == 2, "nothing was used up while they waited"


def test_an_error_that_holds_the_processor_is_told_for_each_new_hold(world):  # noqa: F811
    from liaise.holds import unhold

    gone = Health(ok=False, error="auth_expired", detail="log in again")
    world.processor = EchoProcessor(health=gone)
    world.pull(7)
    told = lambda: [t for t, _, _ in world.notes if "auth_expired" in t]  # noqa: E731
    world.tick()
    assert len(told()) == 1 and [h.scope for h in world.ledger.holds()] == ["processor"]
    assert unhold(world.ledger, "processor")
    world.tick(NOW + timedelta(hours=3))
    assert len(told()) == 2


def test_an_error_of_one_case_is_told_for_each_case(world):  # noqa: F811
    world.processor = EchoProcessor(health=Health(ok=False, error="needs_human", detail="do this"))
    world.pull(7)
    world.pull(8)
    world.tick()
    assert len([t for t, _, _ in world.notes if "needs_human" in t]) == 2
