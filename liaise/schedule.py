"""Scheduling `liaise run --once` (A.7): a launchd agent on macOS, a systemd
user timer on Linux.

launchd and systemd both hand a job a nearly-empty environment, so the
installed job needs an environment **snapshot** taken from the installing
shell — `PATH` (so it can find `gh` and the dispatch command, e.g. `claude`),
plus the ntfy topic variable and anything else a partner's dispatch command
needs. Re-run install after moving any of those.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional, Sequence

from liaise.config import DFLT_CONFIG_ROOT, DFLT_NTFY_TOPIC_ENV

DFLT_LAUNCHD_LABEL = "com.liaise.run"
DFLT_SYSTEMD_UNIT = "liaise-run"
DFLT_INTERVAL_MINUTES = 2
WHENTHEN_JOB = "liaise-run"
WHENTHEN_INTENT_FILE = Path(__file__).parent / "data" / "intents" / "liaise-run.json"
#: A tick starts detached runs and exits within seconds; this only stops a hung tick.
WHENTHEN_TIMEOUT = "10m"
#: Where the secrets a whenthen job needs live (the ntfy topic): a file only the owner can read.
DFLT_JOB_ENV_FILE = DFLT_CONFIG_ROOT / "job.env"

DFLT_LAUNCHD_DIR = Path.home() / "Library" / "LaunchAgents"
DFLT_LAUNCHD_LOG_DIR = Path.home() / "Library" / "Logs"
DFLT_SYSTEMD_DIR = Path.home() / ".config" / "systemd" / "user"

#: What a job file carries so the detached runs a tick starts outlive that tick. A job
#: installed by 0.0.x has neither, and must be installed again.
LAUNCHD_DETACH_SETTING = re.compile(r"<key>AbandonProcessGroup</key>\s*<true/>")
SYSTEMD_DETACH_SETTING = re.compile(r"^\s*KillMode\s*=\s*process\s*$", re.MULTILINE)
#: How :func:`schedule_status` says the installed job is such a job.
OUTDATED_SCHEDULE_NOTE = "outdated: re-run liaise schedule install"


def job_environment(
    *, extra_env_vars: Sequence[str] = (), ntfy_topic_env: str = DFLT_NTFY_TOPIC_ENV
) -> dict[str, str]:
    """The environment to pin into the installed job.

    `PATH` carries every directory a dispatch command is likely to need `gh`
    or `claude` from, plus the standard system locations. `HOME` is included
    because both schedulers otherwise omit it. The ntfy topic variable and any
    `extra_env_vars` are copied over from *this* shell if set — silently
    omitted otherwise, since a job that can't notify still runs.
    """
    path_parts = [
        str(Path(sys.executable).parent),
        *([str(Path(shutil.which("gh")).parent)] if shutil.which("gh") else []),
        *([str(Path(shutil.which("claude")).parent)] if shutil.which("claude") else []),
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    env = {
        "PATH": ":".join(dict.fromkeys(path_parts)),
        "HOME": str(Path.home()),
    }
    for var in (ntfy_topic_env, *extra_env_vars):
        value = os.environ.get(var)
        if value:
            env[var] = value
    return env


def _liaise_command(*, root: Optional[str] = None) -> list[str]:
    args = [sys.executable, "-m", "liaise", "run", "--once"]
    if root:
        args += ["--root", root]
    return args


def _plist_xml(
    *,
    label: str,
    program_args: list[str],
    env: dict[str, str],
    interval_seconds: int,
    log_path: Path,
) -> str:
    esc = lambda s: (
        str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )
    args_xml = "\n".join(f"        <string>{esc(a)}</string>" for a in program_args)
    env_xml = "\n".join(
        f"        <key>{esc(k)}</key>\n        <string>{esc(v)}</string>"
        for k, v in env.items()
    )
    # AbandonProcessGroup: the tick starts processor runs detached and exits at once;
    # without it launchd kills those runs along with the job's process group (§3.5).
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{esc(label)}</string>
    <key>ProgramArguments</key>
    <array>
{args_xml}
    </array>
    <key>EnvironmentVariables</key>
    <dict>
{env_xml}
    </dict>
    <key>StartInterval</key>
    <integer>{interval_seconds}</integer>
    <key>RunAtLoad</key>
    <false/>
    <key>AbandonProcessGroup</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{esc(log_path)}</string>
    <key>StandardErrorPath</key>
    <string>{esc(log_path)}</string>
</dict>
</plist>
"""


def _systemd_unit_text(*, program_args: list[str], env: dict[str, str]) -> str:
    exec_start = " ".join(program_args)
    env_lines = "\n".join(f'Environment="{k}={v}"' for k, v in env.items())
    # KillMode=process: like launchd's AbandonProcessGroup, so detached runs outlive the tick.
    return f"""[Unit]
Description=liaise run --once

[Service]
Type=oneshot
KillMode=process
{env_lines}
ExecStart={exec_start}
"""


def _systemd_timer_text(*, unit: str, interval_minutes: int) -> str:
    return f"""[Unit]
Description=Run {unit}.service on a schedule

[Timer]
OnBootSec={interval_minutes}min
OnUnitActiveSec={interval_minutes}min
Persistent=true

[Install]
WantedBy=timers.target
"""


# ---- whenthen: the fleet's scheduler, preferred when it is installed ----


def _whenthen(*args: str) -> tuple[int, object]:
    """``python -m whenthen <args>`` under this interpreter: ``(exit code, parsed JSON or text)``."""
    done = subprocess.run(
        [sys.executable, "-m", "whenthen", *args], capture_output=True, text=True
    )
    out = (done.stdout or "").strip() or (done.stderr or "").strip()
    try:
        return done.returncode, json.loads(out)
    except ValueError:
        return done.returncode, out


def whenthen_available() -> bool:
    """Whether ``python -m whenthen --help`` works under this interpreter (never required)."""
    try:
        done = subprocess.run(
            [sys.executable, "-m", "whenthen", "--help"],
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def write_job_env_file(
    names: Sequence[str], *, path: Optional[Path] = None, environ=None
) -> Optional[Path]:
    """Write ``NAME=value`` for each of ``names`` set in the shell to a file only the owner can read.

    Secrets (the ntfy topic) never go on a whenthen command line: they would be stored in
    the job record. An existing file is left as it is when the shell has none of the names.
    Returns the file, or ``None`` when there is nothing to carry.
    """
    environ = os.environ if environ is None else environ
    path = Path(path) if path else DFLT_JOB_ENV_FILE
    pairs = [(n, environ[n]) for n in dict.fromkeys(names) if environ.get(n)]
    if not pairs:
        return path if path.exists() else None
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write("".join(f"{n}={v}\n" for n, v in pairs))
    os.chmod(path, 0o600)
    return path


def _whenthen_add_args(
    *, root, interval_minutes, env_file, source, quote, dry_run
) -> list[str]:
    what = (
        ["--command", " ".join(shlex.quote(a) for a in _liaise_command(root=root))]
        if root
        else ["--intent", WHENTHEN_JOB]
    )
    args = [
        "add", WHENTHEN_JOB, *what,
        "--every", f"{interval_minutes}m",
        "--timeout", WHENTHEN_TIMEOUT,
        "--source", source,
        "--quote", quote or "run liaise on a schedule",
        "--replace",
    ]  # fmt: skip
    if env_file:
        args += ["--env-file", str(env_file)]
    return args + (["--dry-run"] if dry_run else [])


def install_whenthen_schedule(
    *,
    root: Optional[str] = None,
    interval_minutes: int = DFLT_INTERVAL_MINUTES,
    system: Optional[str] = None,
    launchd_dir: Optional[Path] = None,
    systemd_dir: Optional[Path] = None,
    label: str = DFLT_LAUNCHD_LABEL,
    unit: str = DFLT_SYSTEMD_UNIT,
    ntfy_topic_env: str = DFLT_NTFY_TOPIC_ENV,
    extra_env_vars: Sequence[str] = (),
    env_file: Optional[Path] = None,
    source: str = "liaise schedule install",
    quote: str = "",
    dry_run: bool = False,
    load: bool = True,
) -> str:
    """Register the whenthen job ``liaise-run`` and take over from the launchd agent or systemd timer.

    Order: vocabulary entry, dry run, remove the old agent, add the job; when the add
    fails the old agent is installed again. Returns the job's echo line.
    """
    _whenthen("intent-add", "--from", str(WHENTHEN_INTENT_FILE), "--replace")
    env_path = (
        None
        if dry_run
        else write_job_env_file([ntfy_topic_env, *extra_env_vars], path=env_file)
    )
    if dry_run:
        env_path = env_file or (
            DFLT_JOB_ENV_FILE if DFLT_JOB_ENV_FILE.exists() else None
        )
    args = dict(
        root=root, interval_minutes=interval_minutes, env_file=env_path,
        source=source, quote=quote,
    )  # fmt: skip
    code, dry = _whenthen(*_whenthen_add_args(**args, dry_run=True))
    if code != 0:
        raise RuntimeError(f"whenthen refused the job: {dry}")
    echo = dry.get("echo", "") if isinstance(dry, dict) else str(dry)
    if dry_run:
        return f"(dry run, nothing installed) {echo}"
    had_old = _old_scheduler_present(
        system=system,
        launchd_dir=launchd_dir,
        systemd_dir=systemd_dir,
        label=label,
        unit=unit,
    )
    uninstall_schedule(
        system=system, launchd_dir=launchd_dir, systemd_dir=systemd_dir,
        label=label, unit=unit, load=load, whenthen=False,
    )  # fmt: skip
    code, added = _whenthen(*_whenthen_add_args(**args, dry_run=False))
    if code != 0:
        if had_old:
            install_schedule(
                root=root, interval_minutes=interval_minutes, system=system,
                launchd_dir=launchd_dir, systemd_dir=systemd_dir, label=label,
                unit=unit, load=load, ntfy_topic_env=ntfy_topic_env,
                extra_env_vars=extra_env_vars, use_whenthen=False,
            )  # fmt: skip
        raise RuntimeError(f"whenthen could not add the job: {added}")
    return added.get("echo", echo) if isinstance(added, dict) else echo


def _old_scheduler_present(*, system, launchd_dir, systemd_dir, label, unit) -> bool:
    system = system or platform.system()
    if system == "Darwin":
        return (
            (Path(launchd_dir) if launchd_dir else DFLT_LAUNCHD_DIR) / f"{label}.plist"
        ).exists()
    d = Path(systemd_dir) if systemd_dir else DFLT_SYSTEMD_DIR
    return (d / f"{unit}.timer").exists()


def whenthen_status() -> Optional[str]:
    """The whenthen job's state in one line, or ``None`` when there is no such job."""
    if not whenthen_available():
        return None
    code, shown = _whenthen("show", WHENTHEN_JOB)
    if code != 0 or not isinstance(shown, dict):
        return None
    return (
        f"scheduled by whenthen: job {WHENTHEN_JOB}, {shown.get('state')}, "
        f"{shown.get('when')}; next {shown.get('next')}; last {shown.get('last')}"
    )


def install_schedule(
    *,
    root: Optional[str] = None,
    interval_minutes: int = DFLT_INTERVAL_MINUTES,
    system: Optional[str] = None,
    launchd_dir: Optional[Path] = None,
    launchd_log_dir: Optional[Path] = None,
    systemd_dir: Optional[Path] = None,
    label: str = DFLT_LAUNCHD_LABEL,
    unit: str = DFLT_SYSTEMD_UNIT,
    load: bool = True,
    ntfy_topic_env: str = DFLT_NTFY_TOPIC_ENV,
    extra_env_vars: Sequence[str] = (),
    use_whenthen: Optional[bool] = None,
    source: str = "liaise schedule install",
    quote: str = "",
    dry_run: bool = False,
) -> str:
    """Install (or replace) the scheduled job. Returns the path(s) written.

    With whenthen installed (``use_whenthen=None`` asks; ``False`` forces launchd or
    systemd) the job is the whenthen job ``liaise-run`` and the launchd agent or systemd
    timer is removed; returns its echo line. ``source`` and ``quote`` are recorded with it.

    `system` overrides `platform.system()` (a seam for tests); `launchd_dir`
    / `launchd_log_dir` / `systemd_dir` override the real locations under
    `$HOME` (also for tests); `load=False` writes the files without calling
    `launchctl`/`systemctl` — the actual scheduler state is left untouched.
    `ntfy_topic_env` should be this installation's actual configured
    `notify.ntfy_topic_env` (M-4) — a custom variable name that never reaches
    here means every scheduled-run notification silently disappears.
    """
    if use_whenthen is None:
        use_whenthen = load and interval_minutes >= 1 and whenthen_available()
    if use_whenthen:
        return install_whenthen_schedule(
            root=root, interval_minutes=interval_minutes, system=system,
            launchd_dir=launchd_dir, systemd_dir=systemd_dir, label=label, unit=unit,
            ntfy_topic_env=ntfy_topic_env, extra_env_vars=extra_env_vars,
            source=source, quote=quote, dry_run=dry_run, load=load,
        )  # fmt: skip
    system = system or platform.system()
    program_args = _liaise_command(root=root)
    env = job_environment(extra_env_vars=extra_env_vars, ntfy_topic_env=ntfy_topic_env)

    if system == "Darwin":
        return _install_launchd(
            program_args,
            env,
            interval_minutes,
            launchd_dir,
            launchd_log_dir,
            label,
            load,
        )
    if system == "Linux":
        return _install_systemd(
            program_args, env, interval_minutes, systemd_dir, unit, load
        )
    raise NotImplementedError(
        f"no scheduler support for {system!r} — liaise supports macOS (launchd) "
        f"and Linux (systemd user timers)."
    )


def _install_launchd(
    program_args: list[str],
    env: dict[str, str],
    interval_minutes: int,
    launchd_dir: Optional[Path],
    log_dir: Optional[Path],
    label: str,
    load: bool,
) -> str:
    launchd_dir = Path(launchd_dir) if launchd_dir else DFLT_LAUNCHD_DIR
    log_dir = Path(log_dir) if log_dir else DFLT_LAUNCHD_LOG_DIR
    log_path = log_dir / f"{label}.log"

    plist = _plist_xml(
        label=label,
        program_args=program_args,
        env=env,
        interval_seconds=interval_minutes * 60,
        log_path=log_path,
    )
    plist_path = launchd_dir / f"{label}.plist"
    launchd_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    plist_path.write_text(plist)

    if load:
        uid = os.getuid()
        subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True
        )
        loaded = subprocess.run(
            ["launchctl", "bootstrap", f"gui/{uid}", str(plist_path)],
            capture_output=True,
            text=True,
        )
        if loaded.returncode != 0:
            raise RuntimeError(
                f"wrote {plist_path} but launchctl bootstrap failed: "
                f"{(loaded.stderr or loaded.stdout).strip()}"
            )
    return str(plist_path)


def _install_systemd(
    program_args: list[str],
    env: dict[str, str],
    interval_minutes: int,
    systemd_dir: Optional[Path],
    unit: str,
    load: bool,
) -> str:
    systemd_dir = Path(systemd_dir) if systemd_dir else DFLT_SYSTEMD_DIR
    systemd_dir.mkdir(parents=True, exist_ok=True)

    service_path = systemd_dir / f"{unit}.service"
    timer_path = systemd_dir / f"{unit}.timer"
    service_path.write_text(_systemd_unit_text(program_args=program_args, env=env))
    timer_path.write_text(
        _systemd_timer_text(unit=unit, interval_minutes=interval_minutes)
    )

    if load:
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        enabled = subprocess.run(
            ["systemctl", "--user", "enable", "--now", f"{unit}.timer"],
            capture_output=True,
            text=True,
        )
        if enabled.returncode != 0:
            raise RuntimeError(
                f"wrote {service_path} and {timer_path} but systemctl enable failed: "
                f"{(enabled.stderr or enabled.stdout).strip()}"
            )
    return f"{service_path}, {timer_path}"


def uninstall_schedule(
    *,
    system: Optional[str] = None,
    launchd_dir: Optional[Path] = None,
    systemd_dir: Optional[Path] = None,
    label: str = DFLT_LAUNCHD_LABEL,
    unit: str = DFLT_SYSTEMD_UNIT,
    load: bool = True,
    whenthen: bool = True,
) -> str:
    """Remove the scheduled job (the whenthen job too, unless ``whenthen=False``). Idempotent."""
    if whenthen and whenthen_status() is not None:
        _whenthen("rm", WHENTHEN_JOB)
    system = system or platform.system()
    if system == "Darwin":
        launchd_dir = Path(launchd_dir) if launchd_dir else DFLT_LAUNCHD_DIR
        plist_path = launchd_dir / f"{label}.plist"
        if load:
            subprocess.run(
                ["launchctl", "bootout", f"gui/{os.getuid()}/{label}"],
                capture_output=True,
            )
        plist_path.unlink(missing_ok=True)
        return f"removed {plist_path}"
    if system == "Linux":
        systemd_dir = Path(systemd_dir) if systemd_dir else DFLT_SYSTEMD_DIR
        service_path = systemd_dir / f"{unit}.service"
        timer_path = systemd_dir / f"{unit}.timer"
        if load:
            subprocess.run(
                ["systemctl", "--user", "disable", "--now", f"{unit}.timer"],
                capture_output=True,
            )
        service_path.unlink(missing_ok=True)
        timer_path.unlink(missing_ok=True)
        return f"removed {service_path}, {timer_path}"
    raise NotImplementedError(f"no scheduler support for {system!r}")


def _detaches_runs(path: Path, setting: re.Pattern) -> bool:
    """Whether the job file at ``path`` carries ``setting``; False for a file that cannot be read."""
    try:
        return setting.search(path.read_text(encoding="utf-8")) is not None
    except (OSError, UnicodeDecodeError):
        return False


def schedule_status(
    *,
    system: Optional[str] = None,
    launchd_dir: Optional[Path] = None,
    systemd_dir: Optional[Path] = None,
    label: str = DFLT_LAUNCHD_LABEL,
    unit: str = DFLT_SYSTEMD_UNIT,
) -> str:
    """Whether the scheduled job is installed, where, and whether it is outdated.

    ``installed (outdated: re-run liaise schedule install)`` for a job that would kill the
    detached runs its tick starts: a plist without ``AbandonProcessGroup``, or a service
    unit without ``KillMode=process``, as a job installed by 0.0.x is. The files are only
    read; the scheduler itself is never asked, except that a whenthen job is reported first.
    """
    job = whenthen_status()
    if job:
        return job
    system = system or platform.system()
    if system == "Darwin":
        path = (
            Path(launchd_dir) if launchd_dir else DFLT_LAUNCHD_DIR
        ) / f"{label}.plist"
        job_file, setting = path, LAUNCHD_DETACH_SETTING
    elif system == "Linux":
        systemd_dir = Path(systemd_dir) if systemd_dir else DFLT_SYSTEMD_DIR
        path = systemd_dir / f"{unit}.timer"
        job_file, setting = systemd_dir / f"{unit}.service", SYSTEMD_DETACH_SETTING
    else:
        raise NotImplementedError(f"no scheduler support for {system!r}")
    if not path.exists():
        return f"not installed (expected at {path})"
    if not _detaches_runs(job_file, setting):
        return f"installed ({OUTDATED_SCHEDULE_NOTE}): {path}"
    return f"installed: {path}"
