"""Tests for liaise.schedule: launchd/systemd file generation, with an env snapshot.

`load=False` everywhere here — these tests write files under `tmp_path` and never
call the real `launchctl`/`systemctl`, so they stay offline and leave the real
scheduler state untouched.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from liaise import schedule as schedule_module

from liaise.schedule import (
    DFLT_LAUNCHD_LABEL,
    DFLT_SYSTEMD_UNIT,
    install_schedule,
    job_environment,
    schedule_status,
    uninstall_schedule,
)


@pytest.fixture(autouse=True)
def _no_real_whenthen(monkeypatch):
    """Never the real whenthen or its jobs; the whenthen tests below use a fake."""
    monkeypatch.setattr(schedule_module, "whenthen_available", lambda: False)


def test_job_environment_carries_path_and_home(monkeypatch):
    monkeypatch.delenv("LIAISE_NTFY_TOPIC", raising=False)
    env = job_environment()
    assert "PATH" in env
    assert env["HOME"]
    assert "LIAISE_NTFY_TOPIC" not in env  # unset in this shell -> omitted


def test_job_environment_snapshots_the_ntfy_topic_when_set(monkeypatch):
    monkeypatch.setenv("LIAISE_NTFY_TOPIC", "some-topic")
    env = job_environment()
    assert env["LIAISE_NTFY_TOPIC"] == "some-topic"


def test_job_environment_snapshots_extra_vars(monkeypatch):
    monkeypatch.setenv("SOME_EXTRA_VAR", "value")
    env = job_environment(extra_env_vars=["SOME_EXTRA_VAR"])
    assert env["SOME_EXTRA_VAR"] == "value"


def test_install_launchd_writes_a_plist_with_environment_snapshot(tmp_path):
    launchd_dir = tmp_path / "LaunchAgents"
    log_dir = tmp_path / "Logs"
    path = install_schedule(
        system="Darwin",
        launchd_dir=launchd_dir,
        launchd_log_dir=log_dir,
        load=False,
    )
    content = Path(path).read_text()
    assert "<key>ProgramArguments</key>" in content
    assert "-m</string>" in content
    assert "liaise</string>" in content
    assert "<key>EnvironmentVariables</key>" in content
    assert "<key>PATH</key>" in content
    assert "<key>StartInterval</key>" in content
    # detached processor runs must outlive the tick that started them
    assert "<key>AbandonProcessGroup</key>\n    <true/>" in content


def test_install_systemd_writes_service_and_timer_with_environment_snapshot(tmp_path):
    systemd_dir = tmp_path / "systemd" / "user"
    result = install_schedule(system="Linux", systemd_dir=systemd_dir, load=False)
    service_path, timer_path = [Path(p.strip()) for p in result.split(",")]

    service_text = service_path.read_text()
    assert "ExecStart=" in service_text
    assert 'Environment="PATH=' in service_text
    assert "KillMode=process" in service_text  # same reason as AbandonProcessGroup

    timer_text = timer_path.read_text()
    assert "OnUnitActiveSec=" in timer_text
    assert "[Timer]" in timer_text


def test_install_unknown_platform_raises():
    with pytest.raises(NotImplementedError):
        install_schedule(system="Plan9", load=False)


def test_schedule_status_reports_not_installed_then_installed(tmp_path):
    launchd_dir = tmp_path / "LaunchAgents"
    before = schedule_status(system="Darwin", launchd_dir=launchd_dir)
    assert "not installed" in before

    install_schedule(system="Darwin", launchd_dir=launchd_dir, launchd_log_dir=tmp_path / "Logs", load=False)
    after = schedule_status(system="Darwin", launchd_dir=launchd_dir)
    assert after.startswith("installed:")


def test_uninstall_removes_the_written_files(tmp_path):
    launchd_dir = tmp_path / "LaunchAgents"
    install_schedule(system="Darwin", launchd_dir=launchd_dir, launchd_log_dir=tmp_path / "Logs", load=False)
    assert schedule_status(system="Darwin", launchd_dir=launchd_dir).startswith("installed:")

    uninstall_schedule(system="Darwin", launchd_dir=launchd_dir, load=False)
    assert "not installed" in schedule_status(system="Darwin", launchd_dir=launchd_dir)


def test_uninstall_is_idempotent(tmp_path):
    launchd_dir = tmp_path / "LaunchAgents"
    uninstall_schedule(system="Darwin", launchd_dir=launchd_dir, load=False)  # nothing installed
    uninstall_schedule(system="Darwin", launchd_dir=launchd_dir, load=False)  # still fine


# ---- a job installed before 0.1 (S7 #10) ----

#: A plist as 0.0.x wrote it: no AbandonProcessGroup, so launchd kills the runs a tick detaches.
OLD_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.liaise.run</string>
    <key>StartInterval</key>
    <integer>120</integer>
</dict>
</plist>
"""
OUTDATED = "installed (outdated: re-run liaise schedule install): "


def test_schedule_status_says_a_plist_without_abandon_process_group_is_outdated(tmp_path):
    launchd_dir = tmp_path / "LaunchAgents"
    launchd_dir.mkdir()
    (launchd_dir / f"{DFLT_LAUNCHD_LABEL}.plist").write_text(OLD_PLIST)
    assert schedule_status(system="Darwin", launchd_dir=launchd_dir).startswith(OUTDATED)

    install_schedule(system="Darwin", launchd_dir=launchd_dir, launchd_log_dir=tmp_path / "Logs", load=False)
    assert schedule_status(system="Darwin", launchd_dir=launchd_dir).startswith("installed: ")


def test_schedule_status_says_a_unit_without_kill_mode_process_is_outdated(tmp_path):
    systemd_dir = tmp_path / "systemd" / "user"
    install_schedule(system="Linux", systemd_dir=systemd_dir, load=False)
    assert schedule_status(system="Linux", systemd_dir=systemd_dir).startswith("installed: ")

    service = systemd_dir / f"{DFLT_SYSTEMD_UNIT}.service"
    service.write_text(service.read_text().replace("KillMode=process\n", ""))
    assert schedule_status(system="Linux", systemd_dir=systemd_dir).startswith(OUTDATED)


# ---- whenthen ----


class FakeWhenthen:
    def __init__(self, fail_add=False):
        self.calls, self.fail_add, self.job = [], fail_add, False

    def __call__(self, *args):
        self.calls.append(args)
        if args[0] == "add" and "--dry-run" in args:
            return 0, {"echo": "liaise-run: runs x every 2m"}
        if args[0] == "add":
            if self.fail_add:
                return 1, "boom"
            self.job = True
            return 0, {"echo": "liaise-run: runs x every 2m"}
        if args[0] == "show":
            if not self.job:
                return 1, "no such job"
            return 0, {"state": "active", "when": "every 2m", "next": "n", "last": "ok"}
        if args[0] == "rm":
            self.job = False
        return 0, {}

    def adds(self):
        return [c for c in self.calls if c[0] == "add" and "--dry-run" not in c]


@pytest.fixture
def fake_whenthen(monkeypatch):
    fake = FakeWhenthen()
    monkeypatch.setattr(schedule_module, "_whenthen", fake)
    monkeypatch.setattr(schedule_module, "whenthen_available", lambda: True)
    return fake


def _dirs(tmp_path):
    return dict(
        system="Darwin",
        launchd_dir=tmp_path / "LaunchAgents",
        launchd_log_dir=tmp_path / "Logs",
    )


def test_whenthen_job_replaces_the_launchd_agent(tmp_path, fake_whenthen, monkeypatch):
    monkeypatch.setenv("LIAISE_NTFY_TOPIC", "a-secret-topic")
    monkeypatch.setattr(schedule_module, "DFLT_JOB_ENV_FILE", tmp_path / "job.env")
    old = Path(install_schedule(load=False, use_whenthen=False, **_dirs(tmp_path)))
    assert old.exists()
    echo = schedule_module.install_whenthen_schedule(
        **{k: v for k, v in _dirs(tmp_path).items() if k != "launchd_log_dir"},
        env_file=tmp_path / "job.env", source="s", quote="q", load=False,
    )
    assert "liaise-run" in echo and not old.exists()
    (add,) = fake_whenthen.adds()
    assert add[add.index("--intent") + 1] == "liaise-run"
    assert add[add.index("--env-file") + 1] == str(tmp_path / "job.env")
    assert "a-secret-topic" not in " ".join(add)  # the secret is in the file, not on the line
    env_file = tmp_path / "job.env"
    assert env_file.read_text() == "LIAISE_NTFY_TOPIC=a-secret-topic\n"
    if os.name == "posix":  # Windows has no owner-only mode bits
        assert oct(env_file.stat().st_mode & 0o777) == "0o600"


def test_failed_whenthen_add_installs_the_old_agent_again(tmp_path, fake_whenthen):
    fake_whenthen.fail_add = True
    old = Path(install_schedule(load=False, use_whenthen=False, **_dirs(tmp_path)))
    with pytest.raises(RuntimeError):
        schedule_module.install_whenthen_schedule(
            **{k: v for k, v in _dirs(tmp_path).items() if k != "launchd_log_dir"},
            env_file=tmp_path / "job.env", load=False,
        )
    assert old.exists()


def test_status_reads_the_whenthen_job_first(fake_whenthen, tmp_path):
    fake_whenthen.job = True
    assert schedule_status(system="Darwin", launchd_dir=tmp_path).startswith(
        "scheduled by whenthen"
    )


def test_uninstall_removes_the_whenthen_job(fake_whenthen, tmp_path):
    fake_whenthen.job = True
    uninstall_schedule(system="Darwin", launchd_dir=tmp_path, load=False)
    assert fake_whenthen.job is False


def test_job_env_file_is_left_alone_when_the_shell_has_nothing(tmp_path):
    path = tmp_path / "job.env"
    path.write_text("X=1\n")
    assert schedule_module.write_job_env_file(["NOPE"], path=path, environ={}) == path
    assert path.read_text() == "X=1\n"


def test_intent_file_is_valid():
    import json

    d = json.loads(schedule_module.WHENTHEN_INTENT_FILE.read_text())
    assert d["key"] == "liaise-run" and "{python}" in d["command"]
