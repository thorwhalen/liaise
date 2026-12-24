"""The ``liaise`` command line (liaise 0.1).

One SSOT command tree, ``_dispatch_funcs``, of plain functions dispatched with ``cw``::

    liaise run [--once] [--dry-run] [--subject SLUG]
    liaise status
    liaise hold SCOPE [--mode MODE] [--reason TEXT]
    liaise unhold SCOPE
    liaise case list [--state STATE]
    liaise case show CASE_ID
    liaise case set-state CASE_ID STATE [--reason TEXT] [--dry-run]
    liaise case send-draft CASE_ID [INDEX] [--edit] [--new-attempt] [--dry-run]
    liaise case reject-draft CASE_ID [INDEX] --reason TEXT [--dry-run]
    liaise case cancel-send CASE_ID [ID|INDEX] [--reason TEXT] [--dry-run]
    liaise message send PERSON --ref REF (--text TEXT | --text-file FILE) [--title TITLE]
        [--purpose PURPOSE] [--dry-run]
    liaise message list [--state STATE]
    liaise message show MESSAGE_ID
    liaise message send-draft MESSAGE_ID [--edit] [--new-attempt] [--dry-run]
    liaise message reject-draft MESSAGE_ID --reason TEXT [--dry-run]
    liaise vet --ref REF [--to PERSON...] [--cc ...] [--bcc ...] [--project P] [--title T]
        [--text TEXT | --text-file FILE] [--tainted | --untainted] [--json]
    liaise vet --hook
    liaise hook install | uninstall | status [--settings FILE]
    liaise review list [--subject SLUG]
    liaise review show REPO NUMBER
    liaise review post REPO NUMBER [--justification TEXT] [--dry-run]
    liaise subject list
    liaise subject show SLUG
    liaise chat run SLUG [--once] [--dry-run]
    liaise chat log SLUG [--last N] [--kind KIND...] [--json]
    liaise chat show SLUG
    liaise setup SUBJECT
    liaise migrate-config [--apply]
    liaise schedule install | uninstall | status

Every command takes ``--root``, the config root (``~/.config/liaise`` by default), and
returns the text it prints. The seams (the channel registry, the processor, the labeler,
the ledger store, the store of sends, the notifier, the sessions directory, the clock and the editor) are keyword
arguments with working defaults, hidden from the command line by ``_dispatch_config``:
tests fill them with fakes, and the command line never shows them.

An expected failure, such as a configuration that does not load, an unknown subject or a
bad hold scope, is one line on stderr and a nonzero exit (``cw.CommandError``), not a
traceback.

**Breaking change from 0.0.x.** ``partner list``, ``partner show`` and ``poll`` are gone.
``subject list``, ``subject show`` and ``run --once --dry-run`` replace them, and
``migrate-config`` derives the subject files from a 0.0.x configuration.
"""

from __future__ import annotations

import dataclasses
import functools
import os
import shlex
import subprocess
import sys
import tempfile
import time
from collections import ChainMap
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple, Optional

import cw

from liaise import cases, holds, messages, migrate, outbox
from liaise.access import Resolver
from liaise.config import (
    DFLT_CONFIG_ROOT,
    ConfigError,
    GlobalConfig,
    load_global_config,
)
from liaise.detect import key_source, link_urls, visible
from liaise.github import GhCli, GitHub, GitHubError
from liaise.ledger import DFLT_LEDGER_SUBDIR, Ledger, default_ledger_store
from liaise.model import HOLD_MODES, require_one_of
from liaise.notify import notify
from liaise.processor import ClaudeHeadless
from liaise.projection import setup_labels
from liaise.review import (
    release_review_draft,
    review_drafts,
    review_list_lines,
    review_show_lines,
)
from liaise.release import UNCONFIRMED_KIND, DraftSentNotRecorded, default_send_store
from liaise.schedule import (
    DFLT_INTERVAL_MINUTES,
    install_schedule,
    schedule_status,
    uninstall_schedule,
)
from liaise.policy import SHADOW
from liaise.subjects import DFLT_SUBJECTS_SUBDIR, Subject, check_bindings, load_subjects
from liaise.tick import (
    DFLT_RUNS_SUBDIR,
    RunLockHeld,
    Triage,
    WorkspaceFactory,
    run_lock,
    run_lock_path,
    run_once,
    status_lines,
)

#: Seconds between two ticks of ``liaise run`` without ``--once``. The scheduled job
#: passes ``--once`` and leaves the interval to the scheduler.
DFLT_LOOP_SECONDS = 60
#: What ``liaise run`` without ``--once`` returns once it is interrupted.
STOPPED = "stopped"
#: How ``liaise subject show`` prints an empty or unset value.
NONE_SHOWN = cases.NONE_SHOWN
#: What a command that writes a case or a message says, changing nothing, while a tick
#: holds the run lock.
TICK_RUNNING = (
    "a liaise tick is running, so {what} was not {done}; try again shortly ({busy})"
)
#: The ``--text-file`` that reads a message's text from standard input.
STDIN_FILE_NAME = "-"
#: How ``--edit`` sets a message's title apart from its text: a first line, then a rule.
TITLE_LINE_PREFIX = "Title: "
TITLE_RULE = "---"
#: The environment variables that name the operator's editor, the first one set winning.
EDITOR_ENV_VARS = ("VISUAL", "EDITOR")
#: The editor ``liaise case send-draft --edit`` opens when no variable names one.
DFLT_EDITOR = "notepad" if sys.platform == "win32" else "vi"
#: The file ``--edit`` puts the draft in, inside a temporary directory of its own.
DRAFT_FILE_NAME = "draft.md"
#: What ``liaise case send-draft`` asks at the terminal, and the answers that send.
CONFIRM_PROMPT = "send it? [y/N] "
CONFIRM_ANSWERS = ("y", "yes")
#: The exit code of a draft command whose message the gate diverted: the message is held
#: for the operator, as ``liaise vet`` is planned to say (discussion 32, §5.8).
DIVERTED_EXIT_CODE = 2
#: What a release says when an earlier attempt had already posted the message.
ALREADY_POSTED = "an earlier attempt had already posted it, so it was not posted again"
#: What the confirmation adds when an earlier attempt at the message may have gone out.
READ_BACK_NOTE = (
    "an earlier attempt at this message may have gone out: sending reads the "
    "conversation back first, where the channel can be read, records the message if it "
    "is there, and posts nothing otherwise (then check it, and use --new-attempt)"
)
#: Why ``send-draft`` sends nothing without a terminal to ask at.
NO_TERMINAL = (
    "a held message is sent only once you confirm it at a terminal, and there is no "
    "terminal here, so nothing was sent: run it in your own shell (--dry-run asks nothing)"
)


def _expected_errors(*kinds: type[Exception]) -> Callable[[Callable], Callable]:
    """Report the ``kinds`` a command raises as ``cw.CommandError``: one line, no traceback."""

    def decorate(command: Callable) -> Callable:
        @functools.wraps(command)
        def reported(*args: Any, **kwargs: Any) -> Any:
            try:
                return command(*args, **kwargs)
            except kinds as error:
                raise cw.CommandError(str(error)) from error

        return reported

    return decorate


def _root(root: Optional[str]) -> Path:
    return Path(root).expanduser() if root else DFLT_CONFIG_ROOT


def _ledger_store(
    global_config: GlobalConfig,
    store: Optional[MutableMapping[str, Any]],
    *,
    create: bool,
) -> MutableMapping[str, Any]:
    """``store`` when given, else the ledger under ``state_dir``.

    A command that writes nothing (``status``, a dry run) creates nothing either: before
    the ledger directory exists there is nothing to read, so it reads an empty store.
    """
    if store is not None:
        return store
    ledger_dir = Path(global_config.state_dir).expanduser() / DFLT_LEDGER_SUBDIR
    if not create and not ledger_dir.is_dir():
        return {}
    return default_ledger_store(global_config.state_dir)


def _send_store(
    global_config: GlobalConfig, sends: Optional[MutableMapping[str, Any]]
) -> MutableMapping[str, Any]:
    """``sends`` when given, else liaise's idempotency records under ``state_dir``.

    A dry run reads them and writes nothing, so it creates nothing either.
    """
    return sends if sends is not None else default_send_store(global_config.state_dir)


def _subject_named(
    subjects: Mapping[str, Subject], slug: str, *, root: Path
) -> Subject:
    """``subjects[slug]``, or a :class:`ConfigError` naming the subjects there are."""
    if slug in subjects:
        return subjects[slug]
    known = ", ".join(sorted(subjects)) or "(none)"
    path = root / DFLT_SUBJECTS_SUBDIR / f"{slug}.toml"
    raise ConfigError(
        f"no subject {slug!r} is configured; the subjects are: {known}. A subject is a "
        f"file such as {path}."
    )


def _hold_run_lock(
    stack: ExitStack, global_config: GlobalConfig, what: str, *, done: str
) -> None:
    """Take the run lock into ``stack``, or refuse in one line while a tick holds it.

    A command that writes a case or a message holds the lock, so a tick cannot start
    meanwhile and write over it. It does not wait: the refusal says ``what`` was not
    ``done``.
    """
    lock_path = run_lock_path(Path(global_config.state_dir).expanduser())
    try:
        stack.enter_context(run_lock(lock_path))
    except RunLockHeld as busy:
        message = TICK_RUNNING.format(what=what, done=done, busy=busy)
        raise cw.CommandError(message) from busy


def edit_in_editor(text: str) -> str:
    """``text`` as the operator leaves it in their editor: ``$VISUAL``, ``$EDITOR``, else vi.

    The text goes in a file in a temporary directory only its owner can read, and the
    directory is removed once the editor exits, with any backup the editor left there. An
    editor that returns before the operator has saved, such as a GUI editor started
    without its wait flag (``code --wait``), hands the text back unchanged, and the
    confirmation says so. On Windows the command runs through the shell, which a ``.cmd``
    editor needs. Raises ``ValueError`` when the editor cannot be started or exits
    nonzero, so nothing is sent.
    """
    command = next(
        (os.environ[name] for name in EDITOR_ENV_VARS if os.environ.get(name)),
        DFLT_EDITOR,
    )
    with tempfile.TemporaryDirectory(prefix="liaise-draft-") as folder:
        path = Path(folder) / DRAFT_FILE_NAME
        path.write_text(text, encoding="utf-8")
        try:
            if os.name == "nt":
                edit = subprocess.run(f'{command} "{path}"', shell=True, check=False)
            else:
                edit = subprocess.run([*shlex.split(command), str(path)], check=False)
        except OSError as error:
            raise ValueError(
                f"the editor {command!r} could not be started ({error}); set $EDITOR"
            ) from error
        if edit.returncode != 0:
            raise ValueError(
                f"the editor {command!r} exited with {edit.returncode}, so nothing was "
                f"sent"
            )
        return path.read_text(encoding="utf-8")


def confirm_at_terminal(preview: str) -> bool:
    """Show ``preview`` and ask, at the operator's terminal, whether to send it; True for yes.

    A draft is released by a person at a terminal, not by whatever can run a command, so
    this raises ``ValueError`` when standard input is not a terminal: a processor run, or
    an agent's shell. It is a check on the ordinary way of running the command, not a
    sandbox: the hook of discussion 32, §5.8, is the defence for commands an agent writes.
    """
    if not sys.stdin.isatty():
        raise ValueError(NO_TERMINAL)
    print(preview, flush=True)
    try:
        answer = input(CONFIRM_PROMPT)
    except EOFError:
        return False
    return answer.strip().casefold() in CONFIRM_ANSWERS


# ---- the loop ----


@_expected_errors(ConfigError, RunLockHeld)
def run(
    *,
    root: Optional[str] = None,
    once: bool = False,
    dry_run: bool = False,
    subject: Optional[str] = None,
    registry: Optional[Mapping[str, Any]] = None,
    processor: Optional[Any] = None,
    labeler: Optional[GitHub] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    notify_fn: Optional[Callable[..., Any]] = None,
    sessions_dir: Optional[str] = None,
    now: Optional[datetime] = None,
    resolver: Optional[Resolver] = None,
    workspace: Optional[WorkspaceFactory] = None,
    triage: Optional[Triage] = None,
    sends: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """One tick: take in what arrived, collect finished runs, start ready cases, deploy, label.

    Prints the tick's plan, a line per event, case, run and decision. ``--dry-run`` prints
    the same plan and changes nothing: nothing is sent, labelled, started, cancelled,
    deployed, locked or written. ``--subject`` ticks one subject alone. Without ``--once``
    or ``--dry-run``, it ticks every minute, printing each plan, until interrupted; the
    scheduled job (``liaise schedule install``) passes ``--once``. An inactive subject
    (``active = false``) is not ticked; ``--subject`` may name one with ``--dry-run``
    alone, to see what a tick would do.

    ``resolver``, ``workspace`` and ``triage`` are the tick's seams of those names (see
    :func:`liaise.tick.run_once`); None keeps the tick's own default.
    """
    seams = {
        name: value
        for name, value in (("resolver", resolver), ("workspace", workspace))
        if value is not None
    }
    config_root = _root(root)
    global_config = load_global_config(config_root)
    subjects = load_subjects(config_root)
    ledger_store = _ledger_store(global_config, store, create=not dry_run)
    if processor is None:
        # One processor for every tick of a loop: it reaps the runs it spawned, which a
        # new instance each tick could not, so a finished run never reads as a live one.
        state_dir = Path(global_config.state_dir).expanduser()
        processor = ClaudeHeadless(runs_dir=state_dir / DFLT_RUNS_SUBDIR)
    hint = (
        ()
        if subjects
        else (
            f"no subjects are configured: add {config_root / DFLT_SUBJECTS_SUBDIR}"
            "/<slug>.toml, or derive them from a 0.0.x configuration with "
            "liaise migrate-config",
        )
    )

    def tick() -> str:
        report = run_once(
            subjects,
            ledger_store,
            global_config=global_config,
            registry=registry,
            processor=processor,
            labeler=labeler,
            notify_fn=notify_fn,
            sessions_dir=sessions_dir,
            now=now,
            dry_run=dry_run,
            only=subject,
            triage=triage,
            sends=_send_store(global_config, sends),
            **seams,
        )
        return "\n".join((*hint, *report.plan_lines))

    if once or dry_run:
        return tick()
    try:
        while True:
            try:
                print(tick(), flush=True)
            except RunLockHeld as busy:  # the scheduled tick is running: try the next
                print(busy, flush=True)
            time.sleep(DFLT_LOOP_SECONDS)
    except KeyboardInterrupt:
        return STOPPED


@_expected_errors(ConfigError)
def status(
    *,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> str:
    """What the ledger says, changing nothing: the last run, holds, runs, cases, what waits on you.

    That is the run stamps (``running``, ``interrupted`` or ``finished``), the holds, the
    runs in flight, each subject's cases by state and dispatches today, the unrouted
    queue, the drafts waiting for the operator, and the latest digest notes.
    """
    config_root = _root(root)
    global_config = load_global_config(config_root)
    lines = status_lines(
        load_subjects(config_root),
        _ledger_store(global_config, store, create=False),
        global_config=global_config,
        now=now,
    )
    return "\n".join(lines)


# ---- holds ----


@_expected_errors(ConfigError, ValueError)
def hold(
    scope: str,
    *,
    mode: str = holds.DFLT_HOLD_MODE,
    reason: str = "",
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """Stop work in SCOPE until ``liaise unhold``.

    SCOPE is ``global``, ``processor``, ``effect:<kind>``, ``subject:<slug>``,
    ``person:<id>``, ``repo:<owner/repo>`` or ``checkout:<path>``. ``--mode block`` (the
    default) starts nothing new and keeps a finished run's messages as drafts; ``drain``
    starts nothing new and lets work already running finish and send; ``cancel`` also
    stops running runs, which stay resumable.
    """
    scope = holds.canonical_scope(scope)
    require_one_of(mode, HOLD_MODES, what="hold mode")
    global_config = load_global_config(_root(root))
    ledger = Ledger(_ledger_store(global_config, store, create=True))
    placed = holds.hold(ledger, scope, mode=mode, reason=reason)
    because = f": {placed.reason}" if placed.reason else ""
    return f"held {placed.scope} ({placed.mode}){because}"


@_expected_errors(ConfigError, ValueError)
def unhold(
    scope: str,
    *,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """Lift the hold on SCOPE, whoever set it."""
    scope = holds.canonical_scope(scope)
    global_config = load_global_config(_root(root))
    ledger = Ledger(_ledger_store(global_config, store, create=False))
    if holds.unhold(ledger, scope):
        return f"lifted the hold on {scope}"
    return f"no hold on {scope}"


# ---- subjects ----


@_expected_errors(ConfigError)
def subject_list(*, root: Optional[str] = None) -> str:
    """Every configured subject with its bindings, flagging an inactive one and any binding that could never match."""
    config_root = _root(root)
    subjects = load_subjects(config_root)
    if not subjects:
        return f"(no subjects under {config_root / DFLT_SUBJECTS_SUBDIR})"
    lines = []
    for slug, subject in subjects.items():
        problems = check_bindings(subject)
        flag = (
            f"  [{len(problems)} binding problem(s): liaise subject show {slug}]"
            if problems
            else ""
        )
        inert = "" if subject.active else "  [inactive: active = false]"
        lines.append(f"{slug}\t{', '.join(subject.bindings)}{inert}{flag}")
    return "\n".join(lines)


@_expected_errors(ConfigError)
def chat_run(
    slug: str,
    *,
    root: Optional[str] = None,
    once: bool = False,
    dry_run: bool = False,
    registry: Optional[Mapping[str, Any]] = None,
    answer: Optional[Callable[..., Any]] = None,
    audit: Optional[Any] = None,
    cursors: Optional[MutableMapping[str, str]] = None,
    sends: Optional[MutableMapping[str, Any]] = None,
    notify_fn: Optional[Callable[..., Any]] = None,
    now: Optional[Callable[[], datetime]] = None,
) -> str:
    """Run the chat subject SLUG: answer its channel at once, logging every event (``liaise.chat``).

    Runs until interrupted; ``--once`` makes one pass and waits for its answers.
    ``--dry-run`` posts nothing and logs what it would post, as ``live = false`` in the
    subject's ``[chat]`` table (the default) does.
    """
    from liaise import chat

    summary = chat.run(
        slug,
        root=root,
        once=once,
        dry_run=dry_run,
        registry=registry,
        answer=answer,
        audit=audit,
        cursors=cursors,
        sends=sends,
        notify_fn=notify_fn,
        now=now,
    )
    return " ".join(f"{key}={value}" for key, value in summary.items())


@_expected_errors(ConfigError)
def chat_log(
    slug: str,
    *,
    root: Optional[str] = None,
    last: int = 50,
    kind: Optional[Sequence[str]] = None,
    json: bool = False,
    audit: Optional[Any] = None,
) -> str:
    """The last records of the chat subject SLUG's audit log: events, edits, decisions, refusals, answers, posts.

    ``--kind`` keeps some kinds only (``event``, ``edit``, ``delete``, ``decision``,
    ``refusal``, ``dispatch``, ``answer``, ``gate``, ``post``, ``limit``, ``error``),
    ``--last 0`` shows them all, ``--json`` prints one JSON record per line.
    """
    import json as json_module

    from liaise import chat

    records = chat.log_lines(
        slug, root=root, last=last, kinds=tuple(kind or ()), audit=audit
    )
    if json:
        return "\n".join(
            json_module.dumps(r, ensure_ascii=False, default=str) for r in records
        )
    return "\n".join(chat.describe(r) for r in records) or "(nothing logged)"


@_expected_errors(ConfigError)
def chat_show(slug: str, *, root: Optional[str] = None) -> str:
    """The chat subject SLUG as liaise reads it: the channel, who is answered, the fence, the limits."""
    from liaise import chat

    subject, config = chat.load_chat(slug, root=root)
    people = ", ".join(
        f"{address} = {person} ({subject.policy.roles.get(person, 'no role')})"
        for address, person in subject.policy.people.items()
    )
    return "\n".join(
        [
            f"chat subject: {slug}",
            f"  channel: {subject.bindings[0]}",
            f"  live: {config.live} (false: nothing is posted)",
            f"  people: {people or NONE_SHOWN}",
            f"  answered always: {', '.join(config.answer_roles)}; after {config.trigger!r}: {', '.join(config.trigger_roles)}",
            f"  context_dir: {config.context_dir or NONE_SHOWN}",
            f"  instructions: {config.instructions or NONE_SHOWN}",
            f"  model: {config.model}, timeout {config.timeout_s} s",
            f"  limits: {config.max_per_person_per_hour}/person/hour, {config.max_per_day}/day",
            f"  audit log: {chat.state_dir_for(slug, config) / 'audit.jsonl'}",
            f"  answer command: {' '.join(chat.answer_argv(config)[:2])} ... {' '.join(chat.answer_argv(config)[7:])}",
        ]
    )


@_expected_errors(ConfigError)
def subject_show(slug: str, *, root: Optional[str] = None) -> str:
    """The subject SLUG as liaise reads it, every default applied, and its binding problems."""

    def field_lines(fields: Mapping[str, Any], *, prefix: str = "") -> list[str]:
        lines = []
        for key, value in fields.items():
            name = f"{prefix}{key}"
            if isinstance(value, Mapping) and value:
                lines += field_lines(value, prefix=f"{name}.")
            elif isinstance(value, (list, tuple)):
                lines.append(f"  {name}: {', '.join(map(str, value)) or NONE_SHOWN}")
            else:
                shown = NONE_SHOWN if value is None or value in ("", {}) else value
                lines.append(f"  {name}: {shown}")
        return lines

    config_root = _root(root)
    subject = _subject_named(load_subjects(config_root), slug, root=config_root)
    fields = dataclasses.asdict(subject)
    del fields["slug"]
    problems = check_bindings(subject)
    return "\n".join(
        [
            f"subject: {slug}",
            *field_lines(fields),
            f"binding problems: {len(problems) or 'none'}",
            *(f"  {problem}" for problem in problems),
        ]
    )


@_expected_errors(ConfigError, GitHubError)
def setup(
    subject: str, *, root: Optional[str] = None, labeler: Optional[GitHub] = None
) -> str:
    """Create SUBJECT's labels in each GitHub repository it binds. Idempotent.

    Those are its claim labels and one ``<label_prefix><state>`` label per case state. An
    inactive subject (``active = false``) is refused, since creating labels changes its
    repositories.
    """
    config_root = _root(root)
    found = _subject_named(load_subjects(config_root), subject, root=config_root)
    if not found.active:
        raise ConfigError(
            f"subject {subject!r} is inactive (active = false), so liaise setup creates "
            f"no labels in its repositories; set active = true in its file first"
        )
    return "\n".join(setup_labels(labeler if labeler is not None else GhCli(), found))


@_expected_errors(ConfigError)
def migrate_config(*, root: Optional[str] = None, apply: bool = False) -> str:
    """Derive 0.1 subject files from a 0.0.x configuration, and print the plan.

    Writes nothing without ``--apply``, which creates each missing
    ``subjects/<slug>.toml`` and never overwrites one. Nothing else under the config root
    is touched.
    """
    return "\n".join(migrate.migrate_config(_root(root), apply=apply).lines())


# ---- the scheduled job ----


@_expected_errors(ConfigError)
def schedule_install(
    *,
    root: Optional[str] = None,
    interval_minutes: int = DFLT_INTERVAL_MINUTES,
    extra_env_vars: Optional[Sequence[str]] = None,
    use_whenthen: Optional[bool] = None,
    source: str = "liaise schedule install",
    quote: str = "",
    dry_run: bool = False,
) -> str:
    """Install the scheduled `liaise run --once` job: a whenthen job when whenthen is installed
    (the launchd agent or systemd timer is then removed), else launchd on macOS or systemd on Linux.

    `source` and `quote`: whenthen: who asked, and the request in the words it was made.
    `dry_run`: whenthen: show what would be scheduled and change nothing.

    `extra_env_vars`: names of additional environment variables (beyond `PATH`, `HOME`,
    and the configured ntfy topic variable) the job needs snapshotted into its
    environment, such as one a deploy command reads.
    """
    global_config = load_global_config(_root(root))
    path = install_schedule(
        root=root,
        interval_minutes=interval_minutes,
        ntfy_topic_env=global_config.notify.ntfy_topic_env,
        extra_env_vars=extra_env_vars or (),
        use_whenthen=use_whenthen,
        source=source,
        quote=quote,
        dry_run=dry_run,
    )
    return f"installed: {path}"


def schedule_uninstall() -> str:
    """Remove the scheduled job. Idempotent."""
    return uninstall_schedule()


def schedule_status_cmd() -> str:
    """Whether the scheduled job is installed."""
    return schedule_status()


# ---- cases ----


@_expected_errors(ConfigError, ValueError)
def case_list(
    *,
    state: Optional[str] = None,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """Every case in the ledger, a line each: its id, its state and its conversations.

    ``--state`` lists only the cases in that state, such as ``needs-owner``, what waits
    on you. It changes nothing.
    """
    global_config = load_global_config(_root(root))
    ledger_store = _ledger_store(global_config, store, create=False)
    return "\n".join(cases.case_lines(ledger_store, state=state))


@_expected_errors(ConfigError, ValueError)
def case_show(
    case_id: str,
    *,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """CASE_ID as the ledger holds it: what a notification from liaise leaves out.

    Its state, the reason of its last escalation, its last failed deploy with the command's
    output, each draft waiting for you with its text, and its latest entries. A
    notification names the case and points here: nothing a case holds goes to the
    notification service. It changes nothing.
    """
    global_config = load_global_config(_root(root))
    ledger_store = _ledger_store(global_config, store, create=False)
    return "\n".join(cases.case_show_lines(ledger_store, case_id))


@_expected_errors(ConfigError, ValueError)
def case_set_state(
    case_id: str,
    state: str,
    *,
    reason: str = "",
    dry_run: bool = False,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> str:
    """Move CASE_ID to STATE, as you: how a case in needs-owner, or deployed, moves on.

    STATE is a case state other than ``working``, which only a run makes true. ``intake``
    has the tick start the case again once it is ready, resuming its session. The move is
    recorded on the case, with ``--reason``. The case's GitHub label follows on the next
    tick: a label is a projection of the ledger, so relabelling the issue by hand is
    overwritten. ``--dry-run`` says what would change, and changes nothing.

    The move holds the run lock, so a tick cannot start meanwhile and overwrite it. It does
    not wait for one: while a tick is running, it refuses in one line and changes nothing.
    A dry run takes no lock.
    """
    global_config = load_global_config(_root(root))
    ledger_store = _ledger_store(global_config, store, create=not dry_run)
    ledger = Ledger(ChainMap({}, ledger_store) if dry_run else ledger_store)
    with ExitStack() as between_ticks:
        if not dry_run:
            _hold_run_lock(between_ticks, global_config, case_id, done="moved")
        before = ledger.get_case(case_id)
        moved = cases.set_case_state(ledger, case_id, state, reason=reason, now=now)
    if before is not None and before.state == moved.state:
        return f"{case_id} is already {moved.state}"
    verb = "would move" if dry_run else "moved"
    return (
        f"{verb} {case_id} from {before.state} to {moved.state}; its labels follow on "
        f"the next tick"
    )


def _one_index(
    case_id: str, index: Sequence[Any], *, what: str = "draft"
) -> Optional[Any]:
    """The one INDEX (or id) a command was given, or None without one. Raises ``ValueError`` for more.

    INDEX is ``*index`` in the signature, since cw makes a parameter with a default an
    option, and the command line spells it ``[INDEX]``. ``what`` is what it names.
    """
    if len(index) > 1:
        given = ", ".join(map(str, index))
        raise ValueError(f"name one {what} of {case_id} at a time, not {given}")
    return index[0] if index else None


class _Held(NamedTuple):
    """A held message as a release command names it."""

    #: How its lines and refusals name it: ``draft [0] of example-app-1``.
    label: str
    #: Where it stays when it is not sent: ``on the case``, ``held``.
    stays: str
    #: The command that edits and sends it again.
    command: str
    #: What a refusal for a running tick names.
    owner: str


def _not_sent(held: _Held, release: Any, *, dry_run: bool) -> cw.CommandError:
    """The refusal for a held message the gate diverted or its channel refused.

    A divert exits :data:`DIVERTED_EXIT_CODE`, and a refusal cw's usual error code.
    """
    attempt = release.attempt
    decision = attempt.decision
    diverted = decision.send is None
    why = (
        f"diverted by {decision.diverted_by} ({decision.flow}): {decision.diverted}"
        if diverted
        else f"send failed: {attempt.failure}"
    )
    kept = (
        ""
        if dry_run
        else f". It stays {held.stays} with that reason; edit it with {held.command} --edit"
    )
    if attempt.unconfirmed and dry_run:
        why = (
            f"an earlier attempt may have gone out ({attempt.failure}). Without "
            f"--dry-run it reads {attempt.outbound.ref} back first, where the channel can "
            f"be read, and posts nothing it cannot confirm"
        )
    elif attempt.unconfirmed:
        why = (
            f"an earlier attempt may have gone out ({attempt.failure}). Check "
            f"{attempt.outbound.ref}; if it is not there, send it with {held.command} "
            f"--new-attempt"
        )
        kept = "" if dry_run else f". It stays {held.stays}"
    verb = "would not be sent" if dry_run else "was not sent"
    notes = [f"  note: {note}" for note in decision.notes]
    message = "\n".join([f"{held.label} {verb}: {why}{kept}", *notes])
    return cw.CommandError(
        message, **({"code": DIVERTED_EXIT_CODE} if diverted else {})
    )


def _key_for(global_config: GlobalConfig, *, dry_run: bool) -> Callable[[], bytes]:
    """The fingerprint key in ``global_config``'s state directory; a dry run creates none.

    One key for the whole command (:func:`liaise.detect.key_source`): releasing a draft
    judges it, shows the operator and judges it again, and a dry run that made a new key
    each time would flag the same message differently twice, voiding their approval.
    """
    return key_source(global_config.state_dir, create=not dry_run)


def _preview(held: _Held, release: Any, *, edit: bool, then: Sequence[str]) -> str:
    """What the operator reads before confirming (discussion §5.7).

    Where it goes and who can read it there; what the gate holds it back for, which the
    operator's answer releases it past; the exact text, invisible characters made visible;
    and every link in full.
    """
    outbound = release.attempt.outbound
    decision = release.attempt.decision
    lines = [
        f"{held.label}: {outbound.purpose} to {outbound.recipient} on {outbound.ref}",
        f"audience: {decision.audience_words or cases.AUDIENCE_UNKNOWN}",
    ]
    if decision.settled:
        lines.append(
            f"gate: sends once you release it past {len(decision.settled)} concern(s):"
        )
        lines += [f"  [{c.flow}] {c.rule}: {c.text}" for c in decision.settled]
    else:
        lines.append(f"gate: passed ({release.filters} filters)")
    lines += [f"  note: {note}" for note in decision.notes]
    if edit and not release.edited:
        lines.append("your edit changed nothing: this is the draft as it was")
    lines += then
    if outbound.title:
        lines.append(f"title: {visible(outbound.title)}")
    lines += [
        "--- the message, as it would be sent (invisible characters as <U+XXXX>) ---",
        visible(outbound.text),
        "---",
    ]
    urls = link_urls(outbound.text)
    if urls:
        lines += ["links, in full:", *(f"  {visible(url)}" for url in urls)]
    return "\n".join(lines)


def _release_after_confirmation(
    release: Callable[..., Any],
    *,
    first: Mapping[str, Any],
    bind: Callable[[Any], Mapping[str, Any]],
    held: Callable[[Any], _Held],
    then: Callable[[Any], Sequence[str]],
    ledger_store: MutableMapping[str, Any],
    global_config: GlobalConfig,
    dry_run: bool,
    edit: bool,
    confirm: Callable[[str], bool],
) -> tuple[Any, bool]:
    """Judge a held message, show the operator the verdict and the text, send it once confirmed.

    ``release(ledger, **kwargs)`` is :func:`liaise.cases.send_draft` or
    :func:`liaise.messages.send_held_message`, with all but the ledger bound. It is judged
    first, as a dry run on an overlay of the ledger, with ``first`` — which carries
    ``approve_shown``, so that judgement is what the operator is asked about, and its
    approval is what ``bind`` then sends with. A message the gate
    diverts, or its channel refuses, is never shown: outside a dry run its reason is
    recorded, sending nothing, and the command fails. One the gate passes is shown to
    ``confirm`` and, once confirmed, sent under the run lock, bound by ``bind`` to what the
    operator was shown. This is the one path both ``send-draft`` commands take. A message
    whose earlier attempt may have gone out (``unconfirmed`` in the dry run) is shown too:
    the real send reads the conversation back, records the message it finds as sent, and
    posts nothing when it finds none.

    Returns ``(release, True)`` for the release made, or the judgement in a dry run, and
    ``(judgement, False)`` when the operator declined.
    """
    judged = release(Ledger(ChainMap({}, ledger_store)), dry_run=True, **first)
    names = held(judged)
    # An earlier attempt whose outcome is unknown: only a real send reads the conversation
    # back, and it posts nothing either way, so the operator may confirm it.
    reads_back = (
        judged.attempt.failure_kind == UNCONFIRMED_KIND
        and judged.attempt.outbound is not None
        and not dry_run
    )
    if not judged.attempt.sent and not reads_back:
        if dry_run:
            raise _not_sent(names, judged, dry_run=True)
        with ExitStack() as between_ticks:  # record why, sending nothing
            _hold_run_lock(between_ticks, global_config, names.owner, done="changed")
            recorded = release(Ledger(ledger_store), send=False, **bind(judged))
        if recorded.attempt.sent:
            raise cw.CommandError(
                f"the gate's verdict on {names.label} changed while it was judged, so "
                f"nothing was sent; run the command again"
            )
        raise _not_sent(names, recorded, dry_run=False)
    if dry_run:
        return judged, True
    preview = _preview(names, judged, edit=edit, then=then(judged))
    if reads_back:
        preview += "\n" + READ_BACK_NOTE
    if not confirm(preview):
        return judged, False
    with ExitStack() as between_ticks:
        _hold_run_lock(between_ticks, global_config, names.owner, done="sent")
        released = release(Ledger(ledger_store), **bind(judged))
    if not released.attempt.sent:
        raise _not_sent(names, released, dry_run=False)
    return released, True


@_expected_errors(ConfigError, ValueError, DraftSentNotRecorded)
def case_send_draft(
    case_id: str,
    *index: int,
    edit: bool = False,
    new_attempt: bool = False,
    justification: str = "",
    dry_run: bool = False,
    root: Optional[str] = None,
    registry: Optional[Mapping[str, Any]] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    now: Optional[datetime] = None,
    editor: Optional[Callable[[str], str]] = None,
    confirm: Optional[Callable[[str], bool]] = None,
    sends: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """Send a draft you approved: CASE_ID's draft INDEX, or its only one, through the gate.

    ``liaise case show`` numbers the drafts. The gate judges the text again, every filter of
    it, against the audience its channel reports now. ``--edit`` opens the text in
    ``$VISUAL`` or ``$EDITOR`` first, and the gate judges what you saved.

    It then shows you where the message goes and who can read it there, what the gate holds
    it back for, and the message exactly as it would be sent, and sends it only once you
    answer ``y`` at a terminal. Your answer is an approval bound to that text and that
    audience, recorded with ``--justification``: it releases the message past what it
    showed you, never past a refusal, and if the text or the audience changes before it
    goes out, nothing is sent and you see the new verdict. Without a terminal, as in an
    agent's shell or a processor run, it sends nothing.

    Once sent, the draft leaves the case and the send is recorded as yours. When no draft
    is left, a case in needs-owner moves on as a sent message moves it: an ask, a reply or
    a proposal, to needs-partner. A message the gate diverts is not sent: the draft stays
    on the case with the reason, and the command exits 2. A message its channel refuses
    stays the same way, and exits 1. ``--dry-run`` judges and plans, asks nothing, and
    records nothing.

    It holds the run lock, as ``set-state`` does, and refuses while a tick runs. It also
    refuses while a hold keeps the case's messages waiting, while a run of the case is in
    flight, and for a delivery message whose delivery a hold kept from running.

    A message is never posted twice: a draft whose earlier attempt may have gone out is
    looked for in the conversation, recorded as sent when it is there, and not posted when
    it is not. Check the conversation yourself then, and if it is not there, send it with
    ``--new-attempt``.
    """
    config_root = _root(root)
    global_config = load_global_config(config_root)
    ledger_store = _ledger_store(global_config, store, create=not dry_run)
    draft_index, text, opened = _one_index(case_id, index), None, None
    if edit:  # before the lock: an editor can stay open far longer than a tick waits
        ledger = Ledger(ledger_store)
        draft_index, opened = cases.find_draft(ledger, case_id, index=draft_index)
        text = (editor or edit_in_editor)(opened.get("text") or "")

    def moves(judged: cases.DraftRelease) -> list[str]:
        if not judged.moved:
            return []
        return [f"then {case_id} moves from {judged.moved[0]} to {judged.moved[1]}"]

    done, confirmed = _release_after_confirmation(
        functools.partial(
            cases.send_draft,
            subjects=load_subjects(config_root),
            case_id=case_id,
            text=text,
            by=cases.OPERATOR_ACTOR,
            now=now,
            registry=registry,
            justification=justification,
            fingerprint_key=_key_for(global_config, dry_run=dry_run),
            sends=_send_store(global_config, sends),
            new_attempt=new_attempt,
        ),
        first=dict(index=draft_index, seen=opened, approve_shown=True),
        bind=lambda judged: dict(
            index=judged.index, seen=judged.draft, approval=judged.approval
        ),
        held=lambda judged: _Held(
            label=f"draft [{judged.index}] of {case_id}",
            stays="on the case",
            command=f"liaise case send-draft {case_id} {judged.index}",
            owner=case_id,
        ),
        then=moves,
        ledger_store=ledger_store,
        global_config=global_config,
        dry_run=dry_run,
        edit=edit,
        confirm=confirm or confirm_at_terminal,
    )
    label = f"draft [{done.index}] of {case_id}"
    if not confirmed:
        return f"nothing sent: {label} stays on the case"
    url = getattr(done.attempt.result, "url", None)
    head = (
        f"{'would send' if dry_run else 'sent'} {label} on {done.draft.get('ref')} "
        f"(gate: passed, {done.filters} filters)"
    )
    notes = [f"  note: {note}" for note in done.attempt.decision.notes]
    if done.attempt.replayed and not dry_run:
        notes.append(f"  note: {ALREADY_POSTED}")
    lines = [head + (f": {url}" if url and not dry_run else ""), *notes]
    if done.moved:
        before, after = done.moved
        verb = "would move" if dry_run else "moved"
        lines.append(
            f"{verb} {case_id} from {before} to {after}; its labels follow on the next "
            f"tick"
        )
    else:
        lines.append(f"{case_id} stays {done.case.state}")
    if done.case.drafts:
        lines.append(f"drafts left on {case_id}: {len(done.case.drafts)}")
    return "\n".join(lines)


@_expected_errors(ConfigError, ValueError)
def case_reject_draft(
    case_id: str,
    *index: int,
    reason: str = "",
    dry_run: bool = False,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> str:
    """Decline CASE_ID's draft INDEX, or its only one, recording ``--reason``.

    Nothing is sent. The draft leaves the case, and your refusal is recorded on the case with
    its reason and the draft's text. The case's state stays as it is: move it on with
    ``liaise case set-state``. It holds the run lock, as ``set-state`` does. ``--dry-run``
    changes nothing.
    """
    global_config = load_global_config(_root(root))
    ledger_store = _ledger_store(global_config, store, create=not dry_run)
    ledger = Ledger(ChainMap({}, ledger_store) if dry_run else ledger_store)
    with ExitStack() as between_ticks:
        if not dry_run:
            _hold_run_lock(between_ticks, global_config, case_id, done="changed")
        rejection = cases.reject_draft(
            ledger,
            case_id,
            index=_one_index(case_id, index),
            reason=reason,
            now=now,
            dry_run=dry_run,
        )
    draft = rejection.draft
    to = draft.get("ref") or draft.get("recipient")
    verb = "would reject" if dry_run else "rejected"
    return (
        f"{verb} draft [{rejection.index}] of {case_id} ({draft.get('outcome')} to {to}): "
        f"{reason.strip()}\n{case_id} stays {rejection.case.state}; move it on with "
        f"liaise case set-state {case_id} STATE"
    )


@_expected_errors(ConfigError, ValueError)
def case_cancel_send(
    case_id: str,
    *index: str,
    reason: str = "",
    dry_run: bool = False,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> str:
    """Take CASE_ID's held message ID (or INDEX), or its only one, out of the delay outbox, unsent.

    ID is what ``liaise case show`` and the tick's hold line print (like ``h3f9a0c12``) and
    always names the same message; INDEX, its position, shifts as earlier ones leave.

    A send to a public or organisation-wide place waits in the outbox for
    ``policy.delay_minutes`` before the tick sends it (liaise #38); this is how you stop it.
    Your cancellation is recorded on the case with ``--reason`` and the message's text.
    The case's state stays as it is. It holds the run lock, so it never races a tick's
    release. ``--dry-run`` changes nothing.
    """
    global_config = load_global_config(_root(root))
    ledger_store = _ledger_store(global_config, store, create=not dry_run)
    ledger = Ledger(ChainMap({}, ledger_store) if dry_run else ledger_store)
    with ExitStack() as between_ticks:
        if not dry_run:
            _hold_run_lock(between_ticks, global_config, case_id, done="changed")
        cancelled = outbox.cancel_send(
            ledger,
            case_id,
            index=_one_index(case_id, index, what="held message"),
            reason=reason,
            now=now,
            dry_run=dry_run,
        )
    item = cancelled.item
    verb = "would cancel" if dry_run else "cancelled"
    claimed = item.get("claimed_at")
    fate = (
        f"its release was interrupted at {claimed}, so it may have gone out: check "
        f"{item.get('ref')}"
        if claimed
        else "nothing was sent"
    )
    return (
        f"{verb} held message [{cancelled.index}] of {case_id} ({outbox.held_id(item)}, "
        f"{item.get('outcome')} to {item.get('ref')}, due at {item.get('release_at')}): "
        f"{fate}\n"
        f"{case_id} stays {cancelled.case.state}"
    )


# ---- messages outside a case ----


def _edit_title_and_text(
    draft: Mapping[str, Any], editor: Callable[[str], str]
) -> tuple[Optional[str], str]:
    """The title and text the operator leaves in ``editor``; a draft with no title edits its text.

    A titled draft opens as ``Title: <title>``, a ``---`` line, then its text, so a title
    the gate diverted can be fixed as its text can. Raises ``ValueError``, sending nothing,
    when the first two lines are not left in that shape.
    """
    text = draft.get("text") or ""
    if not draft.get("title"):
        return None, editor(text)
    edited = editor(f"{TITLE_LINE_PREFIX}{draft['title']}\n{TITLE_RULE}\n{text}")
    head, _, rest = edited.partition("\n")
    rule, _, body = rest.partition("\n")
    if not head.startswith(TITLE_LINE_PREFIX) or rule.strip() != TITLE_RULE:
        raise ValueError(
            f"the edit must keep {TITLE_LINE_PREFIX!r} and the title on its first line, and "
            f"{TITLE_RULE} on its second, so nothing was sent"
        )
    return head[len(TITLE_LINE_PREFIX) :], body


def _message_text(text: str, text_file: str) -> str:
    """The message's text: ``--text``, or the file ``--text-file`` names (``-``: standard input).

    Raises ``ValueError`` unless exactly one is given, and for a file that cannot be read.
    """
    if bool(text) == bool(text_file):
        raise ValueError(
            "give the message's text with exactly one of --text and --text-file "
            f"(--text-file {STDIN_FILE_NAME} reads standard input)"
        )
    if text:
        return text
    if text_file == STDIN_FILE_NAME:
        return sys.stdin.read()
    try:
        return Path(text_file).expanduser().read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError(f"cannot read --text-file {text_file}: {error}") from error


@_expected_errors(ConfigError, ValueError, DraftSentNotRecorded)
def message_send(
    recipient: str,
    *,
    ref: str = "",
    text: str = "",
    text_file: str = "",
    title: str = "",
    purpose: str = messages.DFLT_MESSAGE_PURPOSE,
    dry_run: bool = False,
    root: Optional[str] = None,
    registry: Optional[Mapping[str, Any]] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    now: Optional[datetime] = None,
    notify_fn: Optional[Callable[..., Any]] = None,
    sends: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """Send a message to PERSON outside any case, through the gate, or hold it for the operator.

    ``--ref`` is the conversation it goes to, and a subject must bind it: an issue
    (``github:example/app#12``), or a repository with ``--title`` to open an issue. That
    subject's policy judges it, through the filters every message passes: the hold on a
    message outside a case, the outbound policy (of the title too), the writing card,
    deslop and the mention. The text is
    ``--text`` or ``--text-file`` (``-`` reads standard input). ``--purpose`` is ``ask``,
    the default, ``reply`` or ``propose``.

    In 0.1 the message is held for the operator: its sender chose where it goes, and only
    the operator's release lets such a message out. A hold on the subject, the person or
    the repository keeps it too. It is recorded with its reason, the operator is told a
    message waits (never what it says), and the command exits 2, or 1 when its channel
    refused it. The operator sends it with ``liaise message send-draft``, and the gate
    judges it again then. Nothing opens a case or sets a label. ``--dry-run`` judges and
    plans, and records and tells nothing.
    """
    if not ref:
        raise ValueError(
            "a message needs --ref, the conversation it goes to: an issue such as "
            "github:example/app#12, or a repository with --title to open an issue"
        )
    body = _message_text(text, text_file)
    config_root = _root(root)
    global_config = load_global_config(config_root)
    ledger_store = _ledger_store(global_config, store, create=not dry_run)
    topic_env = global_config.notify.ntfy_topic_env
    result = messages.send_message(
        Ledger(ledger_store),
        load_subjects(config_root),
        recipient,
        ref=ref,
        text=body,
        title=title or None,
        purpose=purpose,
        now=now,
        registry=registry,
        notify_fn=notify_fn or functools.partial(notify, topic_env=topic_env),
        dry_run=dry_run,
        fingerprint_key=_key_for(global_config, dry_run=dry_run),
        sends=_send_store(global_config, sends),
    )
    message, attempt = result.message, result.attempt
    notes = [f"  note: {note}" for note in (attempt.decision.notes if attempt else ())]
    if result.sent:
        url = getattr(attempt.result, "url", None)
        verb = "would send a message" if dry_run else f"sent message {message.id}"
        head = (
            f"{verb} to {recipient} on {ref} (gate: passed, {result.filters} filters)"
        )
        return "\n".join([head + (f": {url}" if url and not dry_run else ""), *notes])
    if result.hold is not None:
        why, held_back = f"the hold on {result.hold.scope} ({result.hold.mode})", True
    elif attempt.decision.send is None:
        decision = attempt.decision
        why, held_back = (
            f"diverted by {decision.diverted_by} ({decision.flow}): {decision.diverted}",
            True,
        )
    else:
        why, held_back = f"send failed: {attempt.failure}", False
    head = (
        f"the message to {recipient} on {ref} would be held: {why}"
        if dry_run
        else f"the message to {recipient} on {ref} is held as {message.id}: {why}. "
        f"liaise status lists it for the operator, who sends it with liaise message "
        f"send-draft {message.id}"
    )
    code = {"code": DIVERTED_EXIT_CODE} if held_back else {}
    raise cw.CommandError("\n".join([head, *notes]), **code)


@_expected_errors(ConfigError, ValueError)
def message_list(
    *,
    state: Optional[str] = None,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """Every message sent or held outside a case, a line each: id, state, and where it goes.

    ``--state held`` lists what waits on you. It changes nothing.
    """
    global_config = load_global_config(_root(root))
    ledger_store = _ledger_store(global_config, store, create=False)
    return "\n".join(messages.message_lines(ledger_store, state=state))


@_expected_errors(ConfigError, ValueError)
def message_show(
    message_id: str,
    *,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """MESSAGE_ID as the ledger holds it: where it goes, why it is held, its text, its entries.

    It changes nothing.
    """
    global_config = load_global_config(_root(root))
    ledger_store = _ledger_store(global_config, store, create=False)
    return "\n".join(messages.message_show_lines(ledger_store, message_id))


@_expected_errors(ConfigError, ValueError, DraftSentNotRecorded)
def message_send_draft(
    message_id: str,
    *,
    edit: bool = False,
    new_attempt: bool = False,
    justification: str = "",
    dry_run: bool = False,
    root: Optional[str] = None,
    registry: Optional[Mapping[str, Any]] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    now: Optional[datetime] = None,
    editor: Optional[Callable[[str], str]] = None,
    confirm: Optional[Callable[[str], bool]] = None,
    sends: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """Send a held message you approved, through the gate, as ``liaise case send-draft`` does.

    The gate judges it again, and your answer is an approval bound to the text and the
    audience it showed you, recorded with ``--justification``. ``--edit`` opens it in your
    editor first. It shows where the message goes, the verdict and the exact text, and sends
    once you answer ``y`` at a terminal. A message the gate diverts stays held with the
    reason and exits 2; one its channel refuses exits 1. ``--dry-run`` judges and plans,
    asks nothing, and records nothing. It holds the run lock, and refuses while a hold keeps
    the message waiting. ``--new-attempt``, after checking that an earlier attempt did not
    go out, sends it under a new idempotency key.
    """
    config_root = _root(root)
    global_config = load_global_config(config_root)
    ledger_store = _ledger_store(global_config, store, create=not dry_run)
    title, text, opened = None, None, None
    if edit:  # before the lock: an editor can stay open far longer than a tick waits
        held = messages.held_message(Ledger(ledger_store), message_id)
        opened = messages.message_draft(held)
        title, text = _edit_title_and_text(opened, editor or edit_in_editor)
    names = _Held(
        label=f"message {message_id}",
        stays="held",
        command=f"liaise message send-draft {message_id}",
        owner=message_id,
    )
    done, confirmed = _release_after_confirmation(
        functools.partial(
            messages.send_held_message,
            subjects=load_subjects(config_root),
            message_id=message_id,
            by=messages.OPERATOR_ACTOR,
            text=text,
            title=title,
            now=now,
            registry=registry,
            justification=justification,
            fingerprint_key=_key_for(global_config, dry_run=dry_run),
            sends=_send_store(global_config, sends),
            new_attempt=new_attempt,
        ),
        first=dict(seen=opened, approve_shown=True),
        bind=lambda judged: dict(seen=judged.draft, approval=judged.approval),
        held=lambda judged: names,
        then=lambda judged: (),
        ledger_store=ledger_store,
        global_config=global_config,
        dry_run=dry_run,
        edit=edit,
        confirm=confirm or confirm_at_terminal,
    )
    if not confirmed:
        return f"nothing sent: message {message_id} stays held"
    outbound = done.attempt.outbound
    url = getattr(done.attempt.result, "url", None)
    head = (
        f"{'would send' if dry_run else 'sent'} message {message_id} to "
        f"{outbound.recipient} on {outbound.ref} (gate: passed, {done.filters} filters)"
    )
    notes = [f"  note: {note}" for note in done.attempt.decision.notes]
    if done.attempt.replayed and not dry_run:
        notes.append(f"  note: {ALREADY_POSTED}")
    return "\n".join([head + (f": {url}" if url and not dry_run else ""), *notes])


@_expected_errors(ConfigError, ValueError)
def message_reject_draft(
    message_id: str,
    *,
    reason: str = "",
    dry_run: bool = False,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    now: Optional[datetime] = None,
) -> str:
    """Decline a held message, recording ``--reason``.

    Nothing is sent: the message is recorded as rejected, with its reason and its text. It
    holds the run lock. ``--dry-run`` changes nothing.
    """
    global_config = load_global_config(_root(root))
    ledger_store = _ledger_store(global_config, store, create=not dry_run)
    ledger = Ledger(ChainMap({}, ledger_store) if dry_run else ledger_store)
    with ExitStack() as between_ticks:
        if not dry_run:
            _hold_run_lock(between_ticks, global_config, message_id, done="changed")
        rejected = messages.reject_message(
            ledger, message_id, reason=reason, now=now, dry_run=dry_run
        )
    verb = "would reject" if dry_run else "rejected"
    return (
        f"{verb} message {message_id} ({rejected.purpose} to {rejected.recipient} on "
        f"{rejected.ref}): {reason.strip()}"
    )


# ---- the gate ----


def _vet_lines(found: Mapping[str, Any]) -> list[str]:
    """``liaise vet``'s answer in words: the verdict, the audience, the readers, the reasons."""
    lines = [
        f"{found['route']} ({found['flow']}) for {found['ref']} "
        f"(subject {found['subject']})",
        f"  audience: {found['audience']}",
    ]
    for person, entry in found["readers"].items():
        tier, clearance = entry.get("tier") or NONE_SHOWN, entry.get("clearance")
        lines.append(
            f"  reader {person}: tier {tier}, cleared to {clearance or NONE_SHOWN}"
        )
    lines += [f"  reason: {visible(reason)}" for reason in found["reasons"]]
    lines += [f"  note: {visible(note)}" for note in found["notes"]]
    return lines


def _readers(given: Optional[Sequence[str]]) -> tuple[str, ...]:
    """The readers of ``--to``, ``--cc`` or ``--bcc``: a ``-`` among them is standard input, not a reader.

    ``liaise vet --to ada -`` (the form acquaint-write runs) reads the draft on stdin, as
    the default does.
    """
    return tuple(reader for reader in given or () if reader != STDIN_FILE_NAME)


def _vet_hook(
    *,
    refused: Sequence[str],
    root: Optional[str],
    registry: Optional[Mapping[str, Any]],
    now: Optional[datetime],
    disclosure: Optional[Callable[..., Mapping[str, Any]]],
    store: Optional[MutableMapping[str, Any]],
    repo_of: Optional[Callable[[Optional[str]], Optional[str]]],
) -> Optional[str]:
    """``liaise vet --hook``: the hook's answer for the JSON on standard input, or None."""
    import json as json_module

    from liaise import hook as hooks
    from liaise import vet as vetting
    from liaise.gate import outbound_policy

    raw = sys.stdin.read()
    if refused:
        # The hook judges with the provenance unknown and the destination the command
        # names; a flag that would change either is refused, and the write goes to the
        # operator.
        return json_module.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": hooks.PRE_TOOL_USE,
                    "permissionDecision": hooks.ASK,
                    "permissionDecisionReason": (
                        f"liaise: vet --hook takes no {', '.join(refused)}; fix the hook "
                        f"command (liaise hook install)"
                    ),
                }
            }
        )
    config_root = _root(root)
    filters = vetting.VET_FILTERS
    if disclosure is not None:
        policy = functools.partial(outbound_policy, disclosure=disclosure)
        filters = tuple(policy if f is outbound_policy else f for f in filters)
    vet_fn = functools.partial(
        vetting.vet, registry=registry, now=now, outbound_filters=filters
    )

    def ledger_store() -> MutableMapping[str, Any]:
        if store is not None:
            return store
        return _ledger_store(load_global_config(config_root), None, create=True)

    answer = hooks.run_hook(
        raw,
        ledger_store=ledger_store,
        vet_fn=vet_fn,
        root=config_root,
        repo_of=repo_of or hooks.repo_of_checkout,
        now=now,
    )
    return answer or None


@_expected_errors(ConfigError, ValueError)
def hook_install(*, settings: str = "") -> str:
    """Add liaise's PreToolUse and PostToolUse hooks to Claude Code's settings (``~/.claude/settings.json``).

    Both run ``liaise vet --hook`` on Bash and correspond's MCP write tools. Every other
    hook and setting is kept, and running it again changes nothing. The hook can only hold
    a write back (``ask``, ``deny``), never let one through that the operator's own
    permission rules would not. ``--settings`` names another settings file.
    """
    from liaise import hook as hooks

    return hooks.install_hooks(settings or hooks.DFLT_SETTINGS)


@_expected_errors(ConfigError, ValueError)
def hook_uninstall(*, settings: str = "") -> str:
    """Remove liaise's hooks from Claude Code's settings, keeping everything else."""
    from liaise import hook as hooks

    return hooks.uninstall_hooks(settings or hooks.DFLT_SETTINGS)


@_expected_errors(ConfigError, ValueError)
def hook_status(*, settings: str = "") -> str:
    """Whether liaise's hooks are in Claude Code's settings: installed, outdated or missing, per event."""
    from liaise import hook as hooks

    states = hooks.hook_status(settings or hooks.DFLT_SETTINGS)
    return "\n".join(f"{event}: {state}" for event, state in states.items())


@_expected_errors(ConfigError, ValueError)
def vet(
    *,
    ref: str = "",
    to: Optional[Sequence[str]] = None,
    cc: Optional[Sequence[str]] = None,
    bcc: Optional[Sequence[str]] = None,
    project: str = "",
    title: str = "",
    text: str = "",
    text_file: str = STDIN_FILE_NAME,
    tainted: bool = False,
    untainted: bool = False,
    json: bool = False,
    hook: bool = False,
    root: Optional[str] = None,
    registry: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
    disclosure: Optional[Callable[..., Mapping[str, Any]]] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    repo_of: Optional[Callable[[Optional[str]], Optional[str]]] = None,
) -> Optional[str]:
    """Vet a draft for REF outside any case: the gate's verdict, the audience in words, the readers. Sends nothing.

    The draft is ``--text``, or ``--text-file`` (standard input by default). ``--to`` names
    the person (or people) it is for, ``--cc`` and ``--bcc`` further readers, and
    ``--project`` the project it is about. What its author read is unknown, which counts as
    tainted, unless ``--untainted`` (nothing untrusted) or ``--tainted`` says. ``--json``
    prints the verdict record. ``--to``, ``--cc`` and ``--bcc`` may be repeated. The exit
    code is the route of a write made at once: 0 send, 2 draft-to-operator (a ``delay``
    too), 3 block (1: the draft could not be vetted). It records nothing.

    ``--hook`` reads a Claude Code hook's JSON on standard input instead (``liaise hook
    install`` sets it up; see :mod:`liaise.hook`): on PreToolUse it prints ``deny`` or
    ``ask`` with the reasons for a ``gh`` or ``correspond`` write the gate holds back, and
    nothing otherwise; on PostToolUse it records the override when a command it asked
    about ran. It always exits 0, and fails closed (``ask``).
    """
    import json as json_module

    from liaise import vet as vetting
    from liaise.gate import outbound_policy

    if hook:
        return _vet_hook(
            refused=[
                flag
                for flag, given in (
                    ("--untainted", untainted),
                    ("--tainted", tainted),
                    ("--ref", ref),
                    ("--text", text),
                    ("--to", to),
                    ("--cc", cc),
                    ("--bcc", bcc),
                    ("--json", json),
                )
                if given
            ],
            root=root,
            registry=registry,
            now=now,
            disclosure=disclosure,
            store=store,
            repo_of=repo_of,
        )
    if tainted and untainted:
        raise ValueError("give at most one of --tainted and --untainted")
    if not ref:
        raise ValueError(
            "vet needs --ref, the conversation the draft goes to, such as "
            "github:example/app#12"
        )
    body = _message_text(text, "" if text else text_file)
    if not body.strip():
        raise ValueError("there is no draft to vet: the text is empty")
    filters = vetting.VET_FILTERS
    if disclosure is not None:
        policy = functools.partial(outbound_policy, disclosure=disclosure)
        filters = tuple(policy if f is outbound_policy else f for f in filters)
    found = vetting.vet(
        body,
        ref=ref,
        to=_readers(to),
        cc=_readers(cc),
        bcc=_readers(bcc),
        title=title or None,
        project=project or None,
        tainted=True if tainted else (False if untainted else None),
        root=_root(root),
        registry=registry,
        now=now,
        outbound_filters=filters,
    )
    shown = (
        json_module.dumps(found, indent=2, sort_keys=True, default=str)
        if json
        else "\n".join(_vet_lines(found))
    )
    if found["exit_code"]:
        print(shown)
        raise SystemExit(found["exit_code"])
    return shown


@_expected_errors(ConfigError, ValueError)
def gate_report(
    *,
    subject: Optional[str] = None,
    since: Optional[str] = None,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """What the outbound gate did, in counts: judged, released, rejected, per rule, and whether to enforce.

    ``--subject`` keeps one subject's messages and ``--since`` (ISO 8601; a date or a time
    without an offset is UTC) the entries at or after it. Counts only: it never prints a message's text, a value or a fingerprint. The
    last line applies the rollout rule of discussion 32 (liaise #39). It changes nothing.
    """
    from liaise import report

    config_root = _root(root)
    global_config = load_global_config(config_root)
    subjects = load_subjects(config_root)
    if subject is not None and subject not in subjects:
        known = ", ".join(sorted(subjects)) or "none"
        raise ValueError(f"no subject {subject!r} (subjects: {known})")
    shadow = [slug for slug, s in subjects.items() if s.policy.mode == SHADOW]
    found = report.gate_report(
        _ledger_store(global_config, store, create=False),
        subject=subject,
        since=since,
        shadow_subjects=shadow,
    )
    return "\n".join(report.report_lines(found))


# ---- reviews of partner pull requests ----


def _pull_ref(repo: str, number: int) -> str:
    """``github:owner/repo#N``, lower-cased as liaise keys a pull request's case."""
    return f"github:{repo}#{number}".lower()


@_expected_errors(ConfigError)
def review_list(
    *,
    subject: Optional[str] = None,
    root: Optional[str] = None,
    labeler: Optional[GitHub] = None,
    store: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """The open pull requests each reviewed subject's partners have, with their review state.

    One line per subject with a ``[review]`` table (whose pull requests, in which
    repositories, whether liaise merges), then one per open pull request by a reviewed
    author: its state (``not yet taken in``, or the case's state, with whether its head
    has been reviewed), whether it is a draft, its checks and its head commit. ``--subject``
    lists one subject alone. It reads GitHub and the ledger, and changes nothing.
    """
    config_root = _root(root)
    global_config = load_global_config(config_root)
    subjects = load_subjects(config_root)
    if subject is not None:
        subjects = {subject: _subject_named(subjects, subject)}
    ledger = Ledger(_ledger_store(global_config, store, create=False))
    github = labeler if labeler is not None else GhCli()
    return "\n".join(review_list_lines(subjects, ledger, github))


@_expected_errors(ConfigError, ValueError)
def review_show(
    repo: str,
    number: int,
    *,
    root: Optional[str] = None,
    store: Optional[MutableMapping[str, Any]] = None,
) -> str:
    """Every review of one pull request, then its case as ``liaise case show`` prints it.

    Each review with its head commit, verdict, summary, findings and the note for you;
    the verdicts held for you, with how to post them; then the case. Changes nothing.
    """
    config_root = _root(root)
    global_config = load_global_config(config_root)
    ledger_store = _ledger_store(global_config, store, create=False)
    ledger = Ledger(ledger_store)
    ref = _pull_ref(repo, number)
    lines = review_show_lines(ledger, ref)
    case = ledger.case_for_conversation(ref)
    lines += cases.case_show_lines(ledger_store, case.id)
    return "\n".join(lines)


@_expected_errors(ConfigError, ValueError)
def review_post(
    repo: str,
    number: int,
    *,
    justification: str = "",
    dry_run: bool = False,
    root: Optional[str] = None,
    registry: Optional[Mapping[str, Any]] = None,
    labeler: Optional[GitHub] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    now: Optional[datetime] = None,
    confirm: Optional[Callable[[str], bool]] = None,
) -> str:
    """Post a verdict the gate held for you, once you confirm it at a terminal.

    The held verdict is the pull request's ``review`` draft (``liaise review show`` lists
    it). It is judged again by the gate, against who can read the pull request now; you
    are shown the audience, what the gate holds it back for, and the exact text; and it is
    posted as the review it was meant to be (approve, request changes, or a comment) only
    once you answer ``y``. Your answer is an approval bound to that text and that
    audience, recorded with ``--justification``. The case then moves to the verdict's
    state, and its label follows on the next tick. ``--dry-run`` judges and shows, asks
    nothing and posts nothing. A verdict the gate diverts again exits 2. While a hold keeps
    the case's effects waiting nothing is posted: ``liaise unhold`` it first.
    """
    config_root = _root(root)
    global_config = load_global_config(config_root)
    subjects = load_subjects(config_root)
    ledger_store = _ledger_store(global_config, store, create=not dry_run)
    ledger = Ledger(ledger_store)
    ref = _pull_ref(repo, number)
    case = ledger.case_for_conversation(ref)
    if case is None or case.kind != "pull":
        raise ValueError(
            f"no review case for {ref}; liaise review list shows what there is"
        )
    held = review_drafts(case)
    if not held:
        raise ValueError(f"{case.id} holds no verdict for you to post")
    _, draft = held[-1]
    subject = subjects.get(case.subject)
    if subject is None:
        raise ValueError(
            f"{case.id} belongs to {case.subject}, which is not configured"
        )
    github = labeler if labeler is not None else GhCli()
    at = now if now is not None else datetime.now(timezone.utc)
    options = dict(
        ledger=ledger,
        github=github,
        now=at,
        registry=registry,
        fingerprint_key=_key_for(global_config, dry_run=dry_run),
    )
    shown, approval = release_review_draft(
        subject, case, draft, approve_shown=True, justification=justification, **options
    )
    decision = shown.decision
    lines = [
        f"{case.id}: {draft.get('event')} on {ref} for {draft.get('recipient')}",
        f"audience: {decision.audience_words if decision else cases.AUDIENCE_UNKNOWN}",
    ]
    if decision is not None and decision.settled:
        lines.append(
            f"gate: posts once you release it past {len(decision.settled)} concern(s):"
        )
        lines += [f"  [{c.flow}] {c.rule}: {c.text}" for c in decision.settled]
    else:
        lines.append("gate: passed")
    lines += [f"  note: {note}" for note in decision.notes] if decision else []
    if not shown.sent:
        lines += [f"not posted: {shown.reason or 'the gate holds it back'}"]
        raise cw.CommandError("\n".join(lines), code=DIVERTED_EXIT_CODE)
    text = shown.outbound.text if shown.outbound else draft.get("text", "")
    lines += [
        "--- the review, as it would be posted (invisible characters as <U+XXXX>) ---",
        visible(text),
        "---",
    ]
    if dry_run:
        return "\n".join((*lines, "dry run: nothing posted"))
    ask = confirm if confirm is not None else confirm_at_terminal
    if not ask("\n".join(lines)):
        return "not posted"
    with ExitStack() as between_ticks:
        _hold_run_lock(between_ticks, global_config, case.id, done="posted")
        posted, _ = release_review_draft(
            subject, case, draft, approval=approval, **options
        )
    if not posted.sent:
        raise cw.CommandError(
            f"not posted: {posted.reason or 'the gate holds it back'}",
            code=DIVERTED_EXIT_CODE,
        )
    return f"posted {draft.get('event')} on {ref}; {case.id} is now {ledger.get_case(case.id).state}"


#: SSOT command tree consumed by ``__main__.py`` and any later surface (MCP, HTTP). Named
#: explicitly, so the commands read ``liaise subject show`` and ``liaise migrate-config``.
_dispatch_funcs = {
    "run": run,
    "status": status,
    "hold": hold,
    "unhold": unhold,
    "case": {
        "list": case_list,
        "show": case_show,
        "set-state": case_set_state,
        "send-draft": case_send_draft,
        "reject-draft": case_reject_draft,
        "cancel-send": case_cancel_send,
    },
    "message": {
        "send": message_send,
        "list": message_list,
        "show": message_show,
        "send-draft": message_send_draft,
        "reject-draft": message_reject_draft,
    },
    "subject": {"list": subject_list, "show": subject_show},
    "chat": {"run": chat_run, "log": chat_log, "show": chat_show},
    "review": {"list": review_list, "show": review_show, "post": review_post},
    "gate": {"report": gate_report},
    "vet": vet,
    "hook": {
        "install": hook_install,
        "uninstall": hook_uninstall,
        "status": hook_status,
    },
    "setup": setup,
    "migrate-config": migrate_config,
    "schedule": {
        "install": schedule_install,
        "uninstall": schedule_uninstall,
        "status": schedule_status_cmd,
    },
}

#: Each command's seams: keyword arguments with working defaults that no command line can
#: spell (a registry, a processor, a store, a clock). A group's are nested once more.
_SEAMS = {
    "run": (
        "registry",
        "processor",
        "labeler",
        "store",
        "notify_fn",
        "sessions_dir",
        "now",
        "resolver",
        "workspace",
        "triage",
        "sends",
    ),
    "status": ("store", "now"),
    "hold": ("store",),
    "unhold": ("store",),
    "case": {
        "list": ("store",),
        "show": ("store",),
        "set-state": ("store", "now"),
        "send-draft": ("registry", "store", "now", "editor", "confirm", "sends"),
        "reject-draft": ("store", "now"),
        "cancel-send": ("store", "now"),
    },
    "message": {
        "send": ("registry", "store", "now", "notify_fn", "sends"),
        "list": ("store",),
        "show": ("store",),
        "send-draft": ("registry", "store", "now", "editor", "confirm", "sends"),
        "reject-draft": ("store", "now"),
    },
    "review": {
        "list": ("labeler", "store"),
        "show": ("store",),
        "post": ("registry", "labeler", "store", "now", "confirm"),
    },
    "gate": {"report": ("store",)},
    "chat": {
        "run": ("registry", "answer", "audit", "cursors", "sends", "notify_fn", "now"),
        "log": ("audit",),
    },
    "vet": ("registry", "now", "disclosure", "store", "repo_of"),
    "setup": ("labeler",),
}


def _hidden(seams: Mapping[str, Any]) -> dict[str, Any]:
    """``seams`` as ``cw`` config: every seam hidden, keeping its default; a group's nested."""
    return {
        name: (
            _hidden(params)
            if isinstance(params, Mapping)
            else dict.fromkeys(params, cw.HIDE)
        )
        for name, params in seams.items()
    }


#: What a command's arguments need beyond their signature, nested as :data:`_SEAMS` is: a
#: draft's INDEX is a number (see :func:`_one_index`).
_READERS = {"action": "extend", "nargs": "+"}  # --to a --to b, or --to a b: both kept
_ARGUMENTS = {
    "vet": {"to": _READERS, "cc": _READERS, "bcc": _READERS},
    "chat": {"log": {"kind": _READERS}},
    "case": {
        "send-draft": {"index": {"type": int, "metavar": "INDEX"}},
        "reject-draft": {"index": {"type": int, "metavar": "INDEX"}},
        "cancel-send": {"index": {"type": str, "metavar": "ID|INDEX"}},
    },
    "review": {
        "show": {"number": {"type": int, "metavar": "NUMBER"}},
        "post": {"number": {"type": int, "metavar": "NUMBER"}},
    },
}


def _merged(base: Mapping[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    """``base`` with ``extra`` laid over it, a command group's entries merged, not replaced."""
    merged = dict(base)
    for name, value in extra.items():
        if isinstance(value, Mapping) and isinstance(merged.get(name), Mapping):
            merged[name] = _merged(merged[name], value)
        else:
            merged[name] = value
    return merged


#: The seams, hidden from the command line and each keeping its default, and the arguments.
_dispatch_config = _merged(_hidden(_SEAMS), _ARGUMENTS)
