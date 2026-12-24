"""The tick: one pass of liaise 0.1's loop (design §3.1).

:func:`run_once` takes in what arrived, reconciles the runs in flight, starts the cases
that are ready, nudges quiet deliveries, and shows each touched case's state on its GitHub
labels::

    1. intake     each subject's bindings, through correspond (liaise.intake)
    2. reconcile  each run the tick has not collected: cancelled for a cancel hold or its
                  wall clock, refreshed, and collected once finished, as timed_out only if
                  it ended past its wall clock or the tick cancelled it for that; or given
                  up as timed_out when it still runs LOST_RUN_DEADLINE after the tick
                  cancelled it for its wall clock. The processor signals a run's process
                  only once it has verified, by its start, that the pid is still the run's.
                  An error takes its action from liaise.errors; a
                  success's outcomes are planned (liaise.outcomes) and carried out, every
                  message through the gate (liaise.gate). A deploy per issue runs right
                  after its case's outcomes and batch deploys run last, once per subject;
                  nothing tells a partner a change is live before its deploy succeeded.
                  Last, each case left working with no run in flight, its run lost, goes
                  to needs-owner.
    3. start      each ready case, in the order the triage seam gives, that passes holds,
                  authorization, budget, an open GitHub issue, preflight and the workspace
                  check, as a detached processor run. A case whose issue was read closed
                  has it read again at most once per CLOSED_RECHECK_INTERVAL.
    4. review     each subject with a [review] table: its partners' open pull requests
                  (liaise.review), a case per pull request, a review run per head commit
                  not yet reviewed, within the same daily and concurrent budgets as the
                  starts, and a squash merge of what may be merged
    5. nudge      each deployed case its partner has gone quiet on, once, unless its issue
                  is closed
    6. project    the state label of each case this tick touched, and of each whose state
                  is not the one last projected (liaise.projection)

The tick keeps its own clock: ``now`` stamps every entry, and a run's wall clock counts
from the tick that started it. The ledger's record of a run says ``running`` until the
tick collects it, whatever the processor says, so a run that ended at once (a spawn that
failed, an ``EchoProcessor`` run) is still collected, on the next tick. Any exception a
processor verb raises is a ``crashed`` run, never the tick's end (#24). One case's failure
is a problem line, never the other cases' end: a checkout release or a deploy that raises
hands its cases to the owner. No operator notification carries anything a case holds: its
body comes from :func:`liaise.notify.notice_body`, and ``liaise case show`` has the rest.

**Dry run.** The ledger is ``Ledger(ChainMap({}, store))``: every step runs on real state,
and every write vanishes with the overlay. Nothing is sent (``correspond.send`` gets
``dry_run=True``), labelled, started, cancelled, deployed, locked, stamped, notified or
written (the processor is asked with ``persist=False``), and preflight, which runs a
process, is skipped. The report's plan lines say what would be.

**One tick at a time.** A tick holds the run lock in ``state_dir`` (:func:`run_lock_path`)
and stamps its start and end in the store (:func:`run_stamps`), so ``liaise status`` can
tell a running tick from a finished or an interrupted one. :func:`status_lines` is what
``liaise status`` prints.
"""

from __future__ import annotations

import errno
import functools
import os
import shlex
import subprocess
import sys
import time
from collections import ChainMap
from collections.abc import (
    Collection,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
)
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Union
from uuid import uuid4

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

import correspond
from correspond.errors import ChannelError

from liaise.access import Resolver, resolve_person
from liaise.config import ConfigError, GlobalConfig
from liaise.detect import key_source
from liaise.errors import ERROR_ACTIONS, classify_delivery_failure
from liaise.errors import defer_until as defer_for_error
from liaise.errors import reset_time
from liaise.gate import (
    DELAY,
    DFLT_OUTBOUND_FILTERS,
    GateContext,
    Outbound,
    OutboundFilter,
)
from liaise.github import GhCli, GitHub
from liaise.holds import (
    AUTO_SET_BY_PREFIX,
    auto_hold,
    blocking_hold,
    hold_kinds,
    release_auto_holds,
    scopes_for,
)
from liaise.intake import (
    ADOPTED_EVENT,
    CLOSED_STATE,
    LIAISE_ACTOR,
    OPENING_ID_PREFIX,
    intake,
)
from liaise.ledger import Ledger
from liaise.outbound import case_provenance
from liaise.policy import Provenance
from liaise.model import (
    CASE_STATES,
    ISSUE_KIND,
    MESSAGE_HELD,
    PR_STATES,
    PULL_KIND,
    Case,
    Hold,
    IssueCheck,
    LedgerEntry,
    Outcome,
    RunRecord,
    RunResult,
)
from liaise.notify import (
    NOTICE_DAILY_CAP,
    NOTICE_DELIVERY_FAILED,
    NOTICE_DEPLOY_FAILED,
    NOTICE_DIVERTED,
    NOTICE_EFFECTS_HELD,
    NOTICE_ERROR,
    NOTICE_ISSUE_UNREADABLE,
    NOTICE_RUN_CANCELLED,
    NOTICE_RUN_LOST,
    NOTICE_SEND_DELAYED,
    NOTICE_SEND_FAILED,
    NOTICE_START_REFUSED,
    notice_body,
    notice_title,
    notify,
)
from liaise.outcomes import (
    DFLT_OPERATOR_PRIORITY,
    HELD_REASON_PREFIX,
    OUTCOME_SCHEMA,
    Action,
    Defer,
    Deliver,
    DigestNote,
    NotifyOperator,
    Send,
    StoreDraft,
    Transition,
    make_draft,
    plan_outcomes,
)
from liaise.processor import FINISHED, FRESH, RESUME, RUNNING, ClaudeHeadless, Job
from liaise.projection import github_issue, project_labels, waiting_label
from liaise.prompt import compose_case_prompt
from liaise.triage import (
    DUPLICATE_COMMENT,
    DUPLICATE_PURPOSE,
    GROUPED_EVENT,
    Ask,
    LlmTriage,
    TriageVerdict,
    headless_ask,
    label_specs,
    riding_with_open,
)
from liaise.readiness import compute_readiness, last_partner_activity
from liaise.review import ReviewStep
from liaise.release import error_text as _error_text
from liaise.release import (
    default_send_store,
    failure_reason,
    gate_and_send,
    outbox_key,
    tick_send_key,
)
from liaise.outbox import (
    HOLD,
    INTERRUPTED,
    ISSUE_CLOSED_EVENT,
    ISSUE_CLOSED_REASON,
    held_id,
    held_message,
    held_provenance,
    hold_of,
    is_due,
    make_held,
    release_block,
)
from liaise.subjects import DELIVERY_KINDS, DELIVERY_PERS, Subject
from liaise.workspace import (
    DFLT_LOCKS_SUBDIR,
    SharedCheckout,
    pid_is_alive,
    workspace_for,
)

INTAKE, PAUSED, WORKING, NEEDS_PARTNER, NEEDS_OWNER, DEPLOYED, BUDGET = CASE_STATES
#: The states a case may be started from. ``working``, ``needs-owner`` and ``deployed``
#: wait on something other than the partner's clock. ``budget`` is one, since the cap is
#: per day (0.0.x H-4).
ELIGIBLE_STATES = (INTAKE, NEEDS_PARTNER, PAUSED, BUDGET)
#: How long a ``defer`` outcome puts a case aside.
DFLT_DEFER = timedelta(hours=24)
#: The processor runs' directory under ``state_dir``.
DFLT_RUNS_SUBDIR = "runs"
#: How many of the latest unrouted messages and digest notes :func:`status_lines` lists.
DFLT_STATUS_RECENT = 5
#: The actor of the entries the tick writes.
TICK_ACTOR = LIAISE_ACTOR
#: The permission a case's reporter needs for the tick to start work on it.
REQUEST_WORK = "request_work"
#: The hold scope of the processor, which the tick holds itself after some errors.
PROCESSOR_SCOPE = "processor"
#: How long an automatic ``processor`` hold stands before the tick probes it with
#: preflight, lifting it if preflight passes. A login that has expired where preflight
#: cannot see it then costs one failed run, and one notification, per interval, not a tick.
AUTH_PROBE_INTERVAL = timedelta(minutes=30)
#: How long after the tick first cancelled a run for passing its wall clock it waits for
#: the run to stop. A run its processor still reports running by then is finished as
#: ``timed_out``, sent nothing more (its pid may be another process's by then), and its
#: case goes to the owner. A run no tick has cancelled is never given up.
LOST_RUN_DEADLINE = timedelta(minutes=10)
#: How long a case whose issue was read closed goes before the tick reads its issue again,
#: to notice a reopening. correspond's GitHub poll reports neither a closing nor a
#: reopening, and each read costs the issue and its comment pages, so a closed case that is
#: otherwise ready is not read every tick.
CLOSED_RECHECK_INTERVAL = timedelta(hours=1)
#: How many reads of a case's issue state in a row may fail for good before the case goes
#: to the owner, who is told once: a deleted or transferred issue never reads again.
STATE_READ_FAILURE_LIMIT = 3
#: The kinds of correspond ``ChannelError`` by which a failed state read counts toward that
#: limit: the issue is not there, or not for this account. Any other failure (the network,
#: a rate limit, a login, an exception) counts nothing, and the case waits for the next tick.
PERMANENT_READ_ERRORS = frozenset({"not_found", "permission"})
#: A deploy that runs the subject's command, and a delivery that stops at a pull request.
DEPLOY_DELIVERY, PR_ONLY_DELIVERY = DELIVERY_KINDS
#: A deploy that runs once per tick, after every case of the subject has been collected,
#: and one that runs for each case right after its outcomes.
BATCH_DELIVERY_PER, ISSUE_DELIVERY_PER = DELIVERY_PERS
#: How many hex digits of a uuid4 end a run id, so that no two runs share one.
RUN_ID_SUFFIX_DIGITS = 8

#: The messages the tick sends to a partner on its own, through the gate, which adds the
#: mention: when the daily cap trips, when a batch deploy is live, and on a quiet delivery.
BUDGET_MESSAGE = (
    "Today's limit on automatic work has been reached. This will pick back up tomorrow."
)
TRY_IT_MESSAGE = "It's live: please have a look and let us know how it goes."
NUDGE_MESSAGE = (
    "Just checking in: did you get a chance to try this? Let us know how it goes."
)
#: The ``purpose`` of those messages, as the gate and the ledger see it.
BUDGET_PURPOSE = "budget"
#: Ledger ``note`` events of triage (liaise #19): a verdict applied; a case grouped under a
#: lead; a grouped case settled once its lead is live.
TRIAGED_EVENT = "triaged"
GROUP_SETTLED_EVENT = "group_settled"
GROUP_PURPOSE = "triage_group"
#: What a grouped case is told once the case carrying it is live; ``{ref}`` names that case.
GROUP_LIVE_MESSAGE = (
    "This was handled together with {ref}, and it is live now. Please try it and tell "
    "me if anything is still off."
)
#: The grouping-note key marking a case that rides with an already-open duplicate.
RIDES_OPEN_KEY = "rides_open"
NUDGE_PURPOSE = "nudge"
#: The ntfy priority of the daily-cap notice: news for the operator, not a call to act.
DAILY_CAP_PRIORITY = "default"
#: What a notification names a failed send by when the channel gave no error kind.
SEND_REFUSED_CAUSE = "refused"

#: What a ``run`` entry records: a start, a start that failed, a collection...
RUN_STARTED = "started"
RUN_START_FAILED = "start_failed"
RUN_COLLECTED = "collected"
#: ...a case found ``working`` with no run in flight, its run lost...
RUN_LOST = "lost"
#: ...and the case's GitHub issue found closed, then open again, each once per change. A
#: case whose issue is closed is neither started nor nudged.
RUN_ISSUE_CLOSED = ISSUE_CLOSED_EVENT
RUN_ISSUE_REOPENED = "issue_reopened"
#: ...and a deploy that failed, the tail of its output the entry's text, which ``liaise
#: case show`` prints and no notification carries.
RUN_DEPLOY_FAILED = "deploy_failed"

#: How many characters of a message a plan line shows.
PLAN_TEXT_CHARS = 72
#: How many of a failed deploy's last output characters its ``run`` entry keeps.
DEPLOY_OUTPUT_TAIL_CHARS = 2000

_SECONDS_PER_MINUTE = 60
_SECONDS_PER_HOUR = 3600
_CRASHED = "crashed"
_NEEDS_HUMAN = "needs_human"
_QUOTA_EXHAUSTED = "quota_exhausted"
_TIMED_OUT = "timed_out"
_WORKSPACE_CONFLICT = "workspace_conflict"
#: The ``event`` of the note a case gets when preflight says what there is to do.
PREFLIGHT_FAILED = "preflight-failed"
_REPLY_KIND = "reply"

#: ``(subject, *, lock_dir, sessions_dir, own_pids) -> SharedCheckout | None``: the
#: workspace seam (see :func:`liaise.workspace.workspace_for`).
WorkspaceFactory = Callable[..., Optional[SharedCheckout]]
#: ``(the ready cases, in the tick's order) -> groups of them, in the order to start``: the
#: triage seam (#19). The tick starts the cases group by group, each group in its order,
#: and a case left out is not started this tick. None keeps the tick's own order.
Triage = Callable[[Sequence[Case]], Iterable[Iterable[Case]]]


#: The provenance of a message the tick writes itself (the daily-cap message, a nudge): a
#: fixed text no run wrote, so nothing a run read is in it.
OWN_MESSAGE_PROVENANCE = "the tick's own message, a fixed text no run wrote"


@dataclass(frozen=True)
class Diversion:
    """A message that did not go out: the gate diverted it, or a hold kept it."""

    outbound: Outbound
    reason: str


@dataclass(frozen=True)
class TickReport:
    """What one :func:`run_once` did or, in a dry run, would do.

    ``plan_lines`` has a line per step, event, case and decision, for ``--dry-run`` to
    print. ``dispatched`` and ``collected`` are run ids, ``sent`` the messages as they went
    out (mention added), ``diverted`` those that stayed with the operator as drafts, and
    ``held`` those the tick put in a case's outbox (liaise #38).
    """

    plan_lines: tuple[str, ...] = ()
    dispatched: tuple[str, ...] = ()
    collected: tuple[str, ...] = ()
    sent: tuple[Outbound, ...] = ()
    diverted: tuple[Diversion, ...] = ()
    problems: tuple[str, ...] = ()
    dry_run: bool = False
    held: tuple[Outbound, ...] = ()


@dataclass(frozen=True)
class _DeliveryGroup:
    """A planned ``Deliver``, with the "try it" sends and the transition that follow it."""

    deliver: Deliver
    sends: tuple[Send, ...] = ()
    transition: Optional[Transition] = None


@dataclass(frozen=True)
class _Deployed:
    """How one run of a subject's deploy command went."""

    ok: bool
    #: Why it failed, for the ledger and the plan, without its output.
    reason: str = ""
    #: What a notification may name the failure by: ``exit code 2``, an exception's class.
    cause: Optional[str] = None
    output: str = ""


@dataclass(frozen=True)
class _PendingDelivery:
    """A delivery waiting for its subject's batch deploy, at the end of reconcile."""

    case_id: str
    group: _DeliveryGroup
    #: Whether the group's transition is the last state the run planned.
    applies_state: bool


# ---- pure helpers ----


def _preview(text: Optional[str]) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= PLAN_TEXT_CHARS else flat[: PLAN_TEXT_CHARS - 1] + "…"


def _fmt_age(seconds: float) -> str:
    seconds = max(int(seconds), 0)
    if seconds < _SECONDS_PER_MINUTE:
        return f"{seconds}s"
    if seconds < _SECONDS_PER_HOUR:
        return f"{seconds // _SECONDS_PER_MINUTE}m"
    hours, rest = divmod(seconds, _SECONDS_PER_HOUR)
    return f"{hours}h{rest // _SECONDS_PER_MINUTE:02d}m"


def _entries_seen_by(case: Case, run_id: str) -> int:
    """How many of ``case``'s entries the run ``run_id`` could have read: those before its start.

    The run's prompt was written when it started, so a message heard while it ran is one
    its outcomes never answered. Without a start entry for it, every entry so far.
    """
    for index in range(len(case.entries) - 1, -1, -1):
        entry = case.entries[index]
        started = entry.kind == "run" and entry.detail.get("event") == RUN_STARTED
        if started and entry.detail.get("run_id") == run_id:
            return index
    return len(case.entries)


def _run_starts(case: Case) -> list[LedgerEntry]:
    """The case's ``run`` entries that record a start, oldest first."""
    return [
        entry
        for entry in case.entries
        if entry.kind == "run" and entry.detail.get("event") == RUN_STARTED
    ]


def _latest_grade(case: Case, person: str) -> Optional[str]:
    """The grade of ``person``'s latest message on the case, or None without one."""
    messages = [e for e in case.entries if e.kind == "message" and e.actor == person]
    return max(messages, key=lambda e: e.at).grade if messages else None


def _entered_state_at(case: Case, state: str) -> datetime:
    """When the case last moved into ``state`` (its creation, if no transition says)."""
    moves = [
        entry.at
        for entry in case.entries
        if entry.kind == "transition" and entry.detail.get("to") == state
    ]
    return max(moves, default=case.created_at)


def _github_repo(case: Case) -> Optional[str]:
    """``owner/repo`` of the case's first GitHub issue, or None."""
    issues = (github_issue(ref) for ref in case.conversations)
    return next((issue[0] for issue in issues if issue is not None), None)


def _github_issue_ref(case: Case) -> Optional[str]:
    """The case's first GitHub issue conversation, as ``github:owner/repo#N``, or None."""
    return next((ref for ref in case.conversations if github_issue(ref)), None)


def _last_handover(case: Case) -> Optional[LedgerEntry]:
    """The case's latest ``run`` entry that handed the turn to the partner, or None.

    That is a run's start, or the case's adoption: a case adopted in ``needs-partner``
    waits for its partner to write after the adoption (see :mod:`liaise.intake`).
    """
    handovers = [
        entry
        for entry in case.entries
        if entry.kind == "run"
        and (entry.detail.get("event") == RUN_STARTED or entry.detail.get("adopted"))
    ]
    return max(handovers, key=lambda entry: entry.at, default=None)


def _issue_seen_closed(case: Case) -> Optional[bool]:
    """True when the case's issue was last seen closed, False when since reopened, else None.

    Read off the case's ``run`` entries that record the issue's state, the latest last.
    """
    marks = [entry for entry in case.entries if entry.kind == "run"]
    states = [entry.detail["closed"] for entry in marks if "closed" in entry.detail]
    return states[-1] if states else None


def _is_auto(found: Optional[Hold]) -> bool:
    return found is not None and (found.set_by or "").startswith(AUTO_SET_BY_PREFIX)


def _is_batch(deliver: Deliver) -> bool:
    return deliver.kind == DEPLOY_DELIVERY and deliver.per == BATCH_DELIVERY_PER


def _group_deliveries(
    actions: Sequence[Action],
) -> list[Union[Action, _DeliveryGroup]]:
    """``actions`` with each ``Deliver`` gathered with the sends and transition it plans.

    :func:`liaise.outcomes.plan_outcomes` plans a ``deliver`` as ``Deliver``, its "try
    it" ``Send`` (or a draft and an operator notification when nothing reaches the
    reporter), then ``Transition`` to ``deployed``. The sends and the transition belong
    to the delivery: they go out only once it has happened.
    """
    grouped: list[Union[Action, _DeliveryGroup]] = []
    open_at: Optional[int] = None
    for action in actions:
        if isinstance(action, Deliver):
            grouped.append(_DeliveryGroup(action))
            open_at = len(grouped) - 1
        elif open_at is not None and isinstance(action, (Send, Transition)):
            group = grouped[open_at]
            if isinstance(action, Send):
                grouped[open_at] = replace(group, sends=(*group.sends, action))
            else:
                grouped[open_at] = replace(group, transition=action)
                open_at = None
        else:
            grouped.append(action)
    return grouped


def _selected_slugs(
    subjects: Mapping[str, Subject],
    only: Optional[Union[str, Collection[str]]],
    *,
    dry_run: bool = False,
) -> tuple[str, ...]:
    """The slugs to tick, sorted: every active subject's, or those ``only`` names.

    An inactive subject (``active = false``) is never ticked, except when a dry run names
    it in ``only``: a dry run changes nothing, and it is how the operator sees what a tick
    would do. Raises :class:`~liaise.config.ConfigError` for an unknown slug in ``only``,
    and for an inactive one outside a dry run.
    """
    if only is None:
        return tuple(sorted(slug for slug, found in subjects.items() if found.active))
    wanted = {only} if isinstance(only, str) else set(only)
    unknown = sorted(wanted - set(subjects))
    if unknown:
        known = ", ".join(sorted(subjects)) or "(none)"
        raise ConfigError(
            f"no subject {', '.join(map(repr, unknown))} is configured; the subjects "
            f"are: {known}. Each is a file subjects/<slug>.toml under the config root."
        )
    inactive = sorted(slug for slug in wanted if not subjects[slug].active)
    if inactive and not dry_run:
        raise ConfigError(
            f"subject {', '.join(map(repr, inactive))} is inactive (active = false), so "
            f"no tick acts on it: add --dry-run to see what a tick would do, or set "
            f"active = true in its file"
        )
    return tuple(sorted(wanted))


# ---- the facade ----


def run_once(
    subjects: Mapping[str, Subject],
    store: MutableMapping[str, Any],
    *,
    global_config: GlobalConfig,
    registry: Optional[Mapping[str, Any]] = None,
    processor: Optional[Any] = None,
    resolver: Resolver = resolve_person,
    workspace: WorkspaceFactory = workspace_for,
    labeler: Optional[GitHub] = None,
    notify_fn: Optional[Callable[..., Any]] = None,
    sessions_dir: Optional[Union[str, os.PathLike]] = None,
    now: Optional[datetime] = None,
    dry_run: bool = False,
    only: Optional[Union[str, Collection[str]]] = None,
    outbound_filters: Iterable[OutboundFilter] = DFLT_OUTBOUND_FILTERS,
    triage: Optional[Triage] = None,
    triage_ask: Optional[Ask] = None,
    lost_run_deadline: timedelta = LOST_RUN_DEADLINE,
    closed_recheck_interval: timedelta = CLOSED_RECHECK_INTERVAL,
    sends: Optional[MutableMapping[str, Any]] = None,
) -> TickReport:
    """One tick over ``subjects`` (slug to :class:`~liaise.subjects.Subject`), on the ledger ``store``.

    See the module docstring for the steps. The seams, each with a working default:

    - ``registry``: correspond's channel registry (its own when None);
    - ``processor``: a :class:`~liaise.processor.Processor`, by default
      ``ClaudeHeadless(runs_dir=<state_dir>/runs)``;
    - ``resolver``: who a channel address is (:func:`liaise.access.resolve_person`);
    - ``workspace``: a subject's checkout (:func:`liaise.workspace.workspace_for`), with
      its locks in ``<state_dir>/locks`` and Claude Code's session records read from
      ``sessions_dir`` (``~/.claude/sessions`` when None);
    - ``labeler``: the GitHub labels (``GhCli()``);
    - ``notify_fn``: ``(title, body, *, priority)``, by default :func:`liaise.notify.notify`
      on ``global_config.notify.ntfy_topic_env``;
    - ``triage``: a :data:`Triage` that groups and orders each subject's ready cases
      before they start; None keeps the tick's own order, oldest first;
    - ``sends``: the idempotency records every send's key is kept in, by default
      :func:`liaise.release.default_send_store` (``<state_dir>/sends``), so a message
      that may have gone out is never posted again.

    ``only`` is a slug or slugs to run alone; an unknown one raises
    :class:`~liaise.config.ConfigError`. An inactive subject (``active = false``) is not
    ticked: ``only`` may name one in a dry run alone, and outside one that raises
    :class:`~liaise.config.ConfigError` too. ``now`` is the tick's clock (the current UTC
    time when None). ``lost_run_deadline`` is how long after the tick cancelled a run for
    its wall clock a run that will not stop is waited on (:data:`LOST_RUN_DEADLINE`), and
    ``closed_recheck_interval`` how long a case whose issue was read closed goes before
    it is read again (:data:`CLOSED_RECHECK_INTERVAL`). Unless ``dry_run``, the tick holds
    the run lock in ``state_dir`` (raising :class:`RunLockHeld` while another tick holds
    it) and stamps its start and end in ``store``.
    """
    now = now if now is not None else datetime.now(timezone.utc)
    state_dir = Path(global_config.state_dir).expanduser()
    tick = _Tick(
        subjects,
        Ledger(ChainMap({}, store) if dry_run else store),
        slugs=_selected_slugs(subjects, only, dry_run=dry_run),
        registry=registry,
        processor=(
            processor
            if processor is not None
            else ClaudeHeadless(runs_dir=state_dir / DFLT_RUNS_SUBDIR)
        ),
        resolver=resolver,
        workspace=workspace,
        lock_dir=state_dir / DFLT_LOCKS_SUBDIR,
        sessions_dir=sessions_dir,
        labeler=labeler if labeler is not None else GhCli(),
        notify_fn=(
            notify_fn
            if notify_fn is not None
            else functools.partial(
                notify, topic_env=global_config.notify.ntfy_topic_env
            )
        ),
        now=now,
        dry_run=dry_run,
        outbound_filters=tuple(outbound_filters),
        fingerprint_key=key_source(state_dir, create=not dry_run),
        triage=triage,
        triage_ask=triage_ask,
        lost_run_deadline=lost_run_deadline,
        closed_recheck_interval=closed_recheck_interval,
        sends=sends if sends is not None else default_send_store(state_dir),
        state_dir=state_dir,
    )
    lock = nullcontext() if dry_run else run_lock(run_lock_path(state_dir))
    stamps = nullcontext() if dry_run else _stamp_run(store, now=now)
    with lock, stamps:
        tick.say(f"tick at {now.isoformat()}" + (" [dry run]" if dry_run else ""))
        for slug in sorted(subjects):
            if subjects[slug].active:
                continue
            if slug in tick.slugs:
                tick.say(
                    f"subject {slug}: inactive (active = false); planned, as a dry run"
                )
            elif only is None:
                tick.say(f"subject {slug}: inactive (active = false), not ticked")
        tick.intake_all()
        tick.release_all()
        tick.reconcile()
        tick.start_all()
        tick.review_all()
        tick.nudge_all()
        tick.project()
    return tick.report()


# ---- the run lock and the run stamps ----

#: The run lock's file under ``state_dir``.
RUN_LOCK_FILE = "run.lock"
#: Where the store keeps a tick's start and end.
RUN_STARTED_KEY = "run_started_at"
RUN_ENDED_KEY = "run_ended_at"
#: 0.0.3 and earlier kept one stamp: a pass's start, written once the pass had finished.
LEGACY_LAST_RUN_KEY = "last_run"
#: The one byte the run lock locks on Windows: past any pid the file holds, since Windows
#: refuses every other handle a read of a locked byte, and ``liaise status`` reads the pid.
_WINDOWS_LOCK_OFFSET = 2**20
_WINDOWS_LOCKED_BYTES = 1
#: The most bytes of the run lock file read for its pid.
_LOCK_PID_BYTES = 32
#: What taking a lock without waiting fails with while another holds it: ``flock`` says
#: EWOULDBLOCK (EAGAIN), ``msvcrt.locking`` EACCES or EDEADLOCK.
_LOCK_HELD_ERRNOS = frozenset(
    {
        errno.EACCES,
        errno.EAGAIN,
        errno.EWOULDBLOCK,
        getattr(errno, "EDEADLOCK", errno.EDEADLK),
    }
)


class RunLockHeld(RuntimeError):
    """Another live liaise process holds the run lock, so this tick did not start."""


def run_lock_path(state_dir: Union[str, os.PathLike]) -> Path:
    """Where a tick keeps its run lock.

    ``liaise status`` reads it too, to tell a running tick from one whose process died.
    """
    return Path(state_dir).expanduser() / RUN_LOCK_FILE


def _lock_owner(lock_path: Path) -> Optional[int]:
    """The pid of the live process holding ``lock_path``, or None.

    None for no lock, an unreadable one, or one left by a process that is gone. Liveness
    is :func:`liaise.workspace.pid_is_alive`'s, which is right on Windows too.
    """
    try:
        pid = int(lock_path.read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if pid_is_alive(pid) else None


def _try_lock(descriptor: int) -> bool:
    """Take the OS lock on the open file ``descriptor`` without waiting; False while another holds it.

    ``flock`` on POSIX, one byte locked with ``msvcrt.locking`` on Windows. Both refuse a
    second descriptor of the file, in this process or in another, and both go with the
    process holding them. Any other failure is raised.
    """
    try:
        if sys.platform == "win32":
            os.lseek(descriptor, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, _WINDOWS_LOCKED_BYTES)
        else:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in _LOCK_HELD_ERRNOS:
            return False
        raise
    return True


def _unlock(descriptor: int) -> None:
    """Release the OS lock :func:`_try_lock` took on ``descriptor``."""
    if sys.platform == "win32":
        os.lseek(descriptor, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, _WINDOWS_LOCKED_BYTES)
    else:
        fcntl.flock(descriptor, fcntl.LOCK_UN)


def _pid_in(descriptor: int) -> Optional[int]:
    """The pid the open lock file ``descriptor`` holds; None when it is empty or unreadable."""
    try:
        os.lseek(descriptor, 0, os.SEEK_SET)
        return int(os.read(descriptor, _LOCK_PID_BYTES).decode("ascii").strip())
    except (OSError, ValueError):
        return None


def _write_pid(descriptor: int, pid: Optional[int]) -> None:
    """Make the open lock file ``descriptor`` hold ``pid`` alone, or nothing for None."""
    os.lseek(descriptor, 0, os.SEEK_SET)
    os.ftruncate(descriptor, 0)
    if pid is not None:
        os.write(descriptor, str(pid).encode("ascii"))


@contextmanager
def run_lock(lock_path: Union[str, os.PathLike]) -> Iterator[None]:
    """Hold the run lock while the block runs: a tick, or an operator's change between ticks.

    One tick at a time (0.0.x L-3). The lock is an exclusive OS lock on the open lock file
    (see :func:`_try_lock`), taken without waiting. Finding it free and taking it are one
    step, and it goes with the process that held it, so no lock is ever stale and none is
    taken over. While held, the file holds this process's pid, for ``liaise status`` and
    for another tick's error; it is emptied before the lock is released, and the file is
    never removed. Raises :class:`RunLockHeld` while another holds the lock, in this
    process too.
    """
    path = Path(lock_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
    try:
        if not _try_lock(descriptor):
            pid = _pid_in(descriptor)
            holder = (
                f"another liaise tick (pid {pid})" if pid else "another liaise tick"
            )
            raise RunLockHeld(f"{holder} is already in progress (lock: {path})")
        try:
            _write_pid(descriptor, os.getpid())
            yield
        finally:
            try:
                _write_pid(descriptor, None)  # while still held: no pid of a tick gone
            finally:
                _unlock(descriptor)
    finally:
        os.close(descriptor)


@dataclass(frozen=True)
class RunStamps:
    """When the latest tick that was not a dry run started and ended."""

    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    #: Whether a live process held the run lock when these were read; None when the lock
    #: was not checked.
    lock_held: Optional[bool] = None

    @property
    def state(self) -> str:
        """``never``, ``finished``, ``running`` or ``interrupted``.

        A tick that started later than the last one ended is ``running``, unless the lock
        was checked and no live process holds it. Then the tick was killed before it could
        stamp its end (a ``launchctl bootout``, a shutdown): ``interrupted``, since a job
        that stopped must not read as one that is busy.
        """
        if self.started_at is None:
            return "never"
        if self.ended_at is not None and self.started_at <= self.ended_at:
            return "finished"
        return "interrupted" if self.lock_held is False else "running"


def run_stamps(
    store: Mapping[str, Any], *, lock_path: Optional[Union[str, os.PathLike]] = None
) -> RunStamps:
    """The run stamps a tick keeps in ``store``.

    Pass ``lock_path`` (see :func:`run_lock_path`) to tell a running tick from a killed
    one. A store last written by 0.0.3 or earlier holds only ``last_run``, the start of a
    pass that had already finished, read here as a run that started and ended then.
    """
    started, ended = store.get(RUN_STARTED_KEY), store.get(RUN_ENDED_KEY)
    if started is None and ended is None:
        started = ended = store.get(LEGACY_LAST_RUN_KEY)
    return RunStamps(
        started_at=datetime.fromisoformat(started) if started else None,
        ended_at=datetime.fromisoformat(ended) if ended else None,
        lock_held=(
            None if lock_path is None else _lock_owner(Path(lock_path)) is not None
        ),
    )


@contextmanager
def _stamp_run(store: MutableMapping[str, Any], *, now: datetime) -> Iterator[None]:
    """Stamp the tick's start on entry and its end on exit, an exit by exception included.

    The end is ``now`` plus the monotonic time elapsed, so both stamps share the tick's
    own clock (an injected ``now`` included) and the end never precedes the start.
    """
    store[RUN_STARTED_KEY] = now.isoformat()
    started = time.monotonic()
    try:
        yield
    finally:
        elapsed = timedelta(seconds=time.monotonic() - started)
        store[RUN_ENDED_KEY] = (now + elapsed).isoformat()


def last_run_age(
    store: Mapping[str, Any], *, now: Optional[datetime] = None
) -> Optional[float]:
    """Seconds since the latest tick that was not a dry run started, or None before any."""
    started_at = run_stamps(store).started_at
    if started_at is None:
        return None
    now = now if now is not None else datetime.now(timezone.utc)
    return (now - started_at).total_seconds()


# ---- status ----


def _stamp_lines(stamps: RunStamps, *, now: datetime) -> list[str]:
    if stamps.state == "never":
        return ["last_run: never"]

    def fmt(stamp: Optional[datetime]) -> str:
        if stamp is None:
            return "never"
        age = _fmt_age((now - stamp).total_seconds())
        return f"{stamp.isoformat(timespec='seconds')} ({age} ago)"

    note = (
        " (no live liaise process holds the run lock)"
        if stamps.state == "interrupted"
        else ""
    )
    return [
        f"last_run: {stamps.state}{note}",
        f"  run_started_at: {fmt(stamps.started_at)}",
        f"  run_ended_at:   {fmt(stamps.ended_at)}",
    ]


def status_lines(
    subjects: Mapping[str, Subject],
    store: MutableMapping[str, Any],
    *,
    global_config: GlobalConfig,
    now: Optional[datetime] = None,
    recent: int = DFLT_STATUS_RECENT,
) -> list[str]:
    """What ``liaise status`` prints: what the ledger in ``store`` says, read only.

    The run stamps (``running``, ``interrupted`` or ``finished``, the lock checked in
    ``state_dir``), the holds, the runs in flight with their heartbeat age, each subject's
    cases by state and dispatches today, the unrouted queue (its size and the ``recent``
    latest), the drafts waiting for the operator, the messages held in the outbox, and the
    ``recent`` latest digest notes.
    """
    now = now if now is not None else datetime.now(timezone.utc)
    ledger = Ledger(store)
    lock_path = run_lock_path(Path(global_config.state_dir).expanduser())
    lines = _stamp_lines(run_stamps(store, lock_path=lock_path), now=now)

    holds = sorted(ledger.holds(), key=lambda found: found.scope)
    lines.append(f"holds: {len(holds)}")
    for found in holds:
        since = f" since {found.set_at:%Y-%m-%d %H:%M}" if found.set_at else ""
        reason = f": {found.reason}" if found.reason else ""
        by = found.set_by or "unknown"
        lines.append(f"  {found.scope}: {found.mode}, set by {by}{since}{reason}")

    runs = sorted(ledger.runs(status=RUNNING), key=lambda run: run.run_id)
    lines.append(f"runs in flight: {len(runs)}")
    for run in runs:
        heartbeat = run.heartbeat_at or run.started_at
        lines.append(
            f"  {run.run_id} ({run.case_id}, {run.mode}): started "
            f"{_fmt_age((now - run.started_at).total_seconds())} ago, heartbeat "
            f"{_fmt_age((now - heartbeat).total_seconds())} ago"
        )

    cases = sorted(ledger.cases(), key=lambda case: (case.created_at, case.id))
    for slug in sorted(subjects):
        mine = [case for case in cases if case.subject == slug]
        today = ledger.daily_count(slug, now.date())
        cap = subjects[slug].policy.budget.daily_dispatches
        inert = "" if subjects[slug].active else " (inactive: no tick acts on it)"
        lines.append(
            f"subject {slug}: {len(mine)} case(s), {today}/{cap} dispatches today{inert}"
        )
        for state in (*CASE_STATES, *PR_STATES):
            ids = [case.id for case in mine if case.state == state]
            if ids:
                lines.append(f"  {state}: {', '.join(ids)}")

    unrouted = sorted(
        ledger.unrouted(), key=lambda item: str(item.get("at") or ""), reverse=True
    )
    lines.append(f"unrouted: {len(unrouted)}")
    for item in unrouted[:recent]:
        where = item.get("conversation") or item.get("url") or "?"
        lines.append(
            f"  {item.get('at')} {item.get('author')} on {where}: {item.get('reason')}"
        )

    drafts = [(case.id, draft) for case in cases for draft in case.drafts]
    lines.append(f"drafts waiting for the operator: {len(drafts)}")
    for case_id, draft in sorted(drafts, key=lambda pair: str(pair[1].get("at"))):
        to = draft.get("ref") or draft.get("recipient")
        lines.append(
            f"  {case_id} {draft.get('outcome')} to {to}: {draft.get('reason')}"
        )

    outbox = [(case.id, item) for case in cases for item in case.outbox]
    lines.append(f"held in the outbox: {len(outbox)}")
    for case_id, item in sorted(
        outbox, key=lambda pair: str(pair[1].get("release_at"))
    ):
        lines.append(
            f"  {case_id} {held_id(item)} {item.get('outcome')} to {item.get('ref')}: "
            f"sends at {item.get('release_at')} unless cancelled"
        )

    heading = "messages outside a case held for the operator"
    try:
        held = sorted(
            ledger.messages(state=MESSAGE_HELD), key=lambda m: (m.updated_at, m.id)
        )
    except (
        ValueError,
        TypeError,
        KeyError,
    ) as error:  # a record this liaise cannot read
        lines.append(f"{heading}: unreadable ({_error_text(error)})")
    else:
        lines.append(f"{heading}: {len(held)}")
        for message in held:
            lines.append(
                f"  {message.id} {message.purpose} to {message.ref}: {message.reason}"
            )

    notes = sorted(
        (
            (case.id, entry)
            for case in cases
            for entry in case.entries
            if entry.kind == "note" and entry.detail.get("event") != PREFLIGHT_FAILED
        ),
        key=lambda pair: pair[1].at,
        reverse=True,
    )
    lines.append(f"digest notes: {len(notes)}")
    lines += [
        f"  {case_id}: {_preview(entry.text)}" for case_id, entry in notes[:recent]
    ]
    return lines


# ---- the tick itself ----


class _Tick:
    """One pass's context and its steps. :func:`run_once` builds it and runs the steps."""

    def __init__(
        self,
        subjects: Mapping[str, Subject],
        ledger: Ledger,
        *,
        slugs: tuple[str, ...],
        registry: Optional[Mapping[str, Any]],
        processor: Any,
        resolver: Resolver,
        workspace: WorkspaceFactory,
        lock_dir: Path,
        sessions_dir: Optional[Union[str, os.PathLike]],
        labeler: GitHub,
        notify_fn: Callable[..., Any],
        now: datetime,
        dry_run: bool,
        outbound_filters: tuple[OutboundFilter, ...],
        triage: Optional[Triage],
        lost_run_deadline: timedelta,
        closed_recheck_interval: timedelta,
        triage_ask: Optional[Ask] = None,
        fingerprint_key: Optional[Callable[[], bytes]] = None,
        sends: Optional[MutableMapping[str, Any]] = None,
        state_dir: Optional[Path] = None,
    ):
        self.subjects = subjects
        self.ledger = ledger
        self.slugs = slugs
        self.registry = registry
        self.processor = processor
        self.resolver = resolver
        self.workspace = workspace
        self.lock_dir = lock_dir
        self.sessions_dir = sessions_dir
        self.labeler = labeler
        self.notify_fn = notify_fn
        self.now = now
        self.dry_run = dry_run
        self.outbound_filters = outbound_filters
        self.triage = triage
        self.triage_ask = triage_ask
        #: Repos whose triage labels this tick already created.
        self.triage_labelled: set[str] = set()
        self.lost_run_deadline = lost_run_deadline
        self.closed_recheck_interval = closed_recheck_interval
        self.fingerprint_key = fingerprint_key
        self.sends = sends
        #: Where a review with no checkout runs (see :func:`liaise.review.scratch_dir`).
        self.state_dir = state_dir if state_dir is not None else lock_dir.parent
        #: The review step, over this tick's plumbing.
        self.review = ReviewStep(self)
        #: Per case, whether its GitHub issue was read closed this tick (None: unreadable).
        self.issue_closed: dict[str, Optional[bool]] = {}
        self.lines: list[str] = []
        self.problems: list[str] = []
        self.dispatched: list[str] = []
        self.collected: list[str] = []
        self.sent: list[Outbound] = []
        self.diverted: list[Diversion] = []
        self.held: list[Outbound] = []
        #: Per case, how many entries it had when this tick planned a run's actions.
        self.planned_at: dict[str, int] = {}
        #: Subjects whose intake failed this tick: their outboxes wait for the next.
        self.intake_failed: set[str] = set()
        #: Cases this tick changed, in the order it changed them: the label projection's.
        self.touched: dict[str, None] = {}
        #: Per subject slug, the deliveries waiting for its batch deploy.
        self.pending: dict[str, list[_PendingDelivery]] = {}
        #: Runs whose checkout lock this tick released (in a dry run, would have).
        self.released: set[str] = set()

    # ---- shared plumbing ----

    def say(self, line: str) -> None:
        self.lines.append(line)

    def problem(self, text: str) -> None:
        self.problems.append(text)
        self.lines.append(f"  problem: {text}")

    def report(self) -> TickReport:
        return TickReport(
            plan_lines=tuple(self.lines),
            dispatched=tuple(self.dispatched),
            collected=tuple(self.collected),
            sent=tuple(self.sent),
            diverted=tuple(self.diverted),
            problems=tuple(self.problems),
            dry_run=self.dry_run,
            held=tuple(self.held),
        )

    def _case(self, case_id: str) -> Case:
        case = self.ledger.get_case(case_id)
        if case is None:
            raise KeyError(f"no case {case_id!r} in the ledger")
        return case

    def _save(self, case: Case) -> None:
        self.ledger.save_case(case)
        self.touched[case.id] = None

    def _entry(
        self,
        case_id: str,
        kind: str,
        *,
        text: Optional[str] = None,
        detail: Mapping[str, Any],
    ) -> None:
        entry = LedgerEntry(
            at=self.now, kind=kind, actor=TICK_ACTOR, text=text, detail=dict(detail)
        )
        self.ledger.append(case_id, entry)
        self.touched[case_id] = None

    def _transition(self, case_id: str, state: str, reason: str) -> None:
        before = self._case(case_id).state
        if before == state:
            return
        self.ledger.transition(
            case_id, state, at=self.now, actor=TICK_ACTOR, reason=reason
        )
        self.touched[case_id] = None
        self.say(f"  case {case_id}: {before} -> {state} ({reason})")

    def _defer(self, case_id: str, until: datetime) -> None:
        self._save(replace(self._case(case_id), defer_until=until))
        self.say(f"  case {case_id}: deferred until {until.isoformat()}")

    def _add_draft(self, case_id: str, draft: Mapping[str, Any]) -> None:
        case = self._case(case_id)
        self._save(replace(case, drafts=(*case.drafts, dict(draft))))

    def _record_diversion(self, outbound: Outbound, reason: str) -> None:
        self.diverted.append(Diversion(outbound, reason))

    def _notify(
        self, title: str, body: str, *, priority: str = DFLT_OPERATOR_PRIORITY
    ) -> None:
        if self.dry_run:
            self.say(f"  would notify the operator: {title}")
            return
        try:
            self.notify_fn(title, body, priority=priority)
        except Exception as error:  # a notifier must not end the tick
            self.problem(f"notifying the operator failed: {_error_text(error)}")

    def _notice(
        self,
        event: str,
        *,
        subject: str,
        case_ids: Iterable[str] = (),
        cause: Optional[str] = None,
        priority: str = DFLT_OPERATOR_PRIORITY,
    ) -> None:
        """Tell the operator of ``event``, its title and body built by :mod:`liaise.notify` alone."""
        notice = dict(subject=subject, case_ids=tuple(case_ids), cause=cause)
        self._notify(
            notice_title(event, **notice),
            notice_body(event, **notice),
            priority=priority,
        )

    def _call(self, verb: str, *args: Any, **kwargs: Any) -> tuple[Any, Optional[str]]:
        """``processor.<verb>(...)``, and the exception it raised as text, if any (#24)."""
        try:
            return getattr(self.processor, verb)(*args, **kwargs), None
        except Exception as error:
            return None, f"processor.{verb} raised {_error_text(error)}"

    def _scopes(
        self,
        subject: Subject,
        case: Case,
        *,
        effect: Optional[str] = None,
        processor: bool = True,
    ) -> tuple[str, ...]:
        return scopes_for(
            subject=subject.slug,
            person=case.reporter,
            repo=_github_repo(case),
            checkout=subject.workspace.path or None,
            effect=effect,
            processor=processor,
        )

    def _effect_hold(
        self, subject: Subject, case: Case, *, effect: Optional[str] = None
    ) -> Optional[Hold]:
        """The hold keeping a finished run's effects waiting. The processor has no part in them."""
        scopes = self._scopes(subject, case, effect=effect, processor=False)
        return blocking_hold(self.ledger, scopes, for_="effect")

    def _workspace(self, subject: Subject) -> Optional[SharedCheckout]:
        own_pids = {run.pid for run in self.ledger.runs(status=RUNNING) if run.pid}
        return self.workspace(
            subject,
            lock_dir=self.lock_dir,
            sessions_dir=self.sessions_dir,
            own_pids=own_pids,
        )

    # ---- 1. intake ----

    def intake_all(self) -> None:
        for slug in self.slugs:
            try:
                report = intake(
                    self.subjects[slug],
                    self.ledger,
                    registry=self.registry,
                    resolver=self.resolver,
                    now=self.now,
                    dry_run=self.dry_run,
                )
            except Exception as error:  # one subject's failure is not the tick's
                self.problem(f"intake of {slug} failed: {_error_text(error)}")
                self.intake_failed.add(slug)
                continue
            self.lines += report.plan_lines()
            self.problems += report.problems
            if report.problems:  # a conversation went unheard: its outbox waits
                self.intake_failed.add(slug)
            for case in (*report.new_cases, *report.updated_cases):
                self.touched[case.id] = None

    # ---- 2. reconcile ----

    def reconcile(self) -> None:
        runs = sorted(self.ledger.runs(status=RUNNING), key=lambda run: run.run_id)
        orphans = [run for run in runs if run.subject not in self.subjects]
        for run in orphans:
            self.problem(
                f"run {run.run_id} belongs to subject {run.subject}, which is not "
                f"configured, so it cannot be reconciled"
            )
        inert = [
            run
            for run in runs
            if run.subject in self.subjects and not self.subjects[run.subject].active
        ]
        for run in inert:
            if run.subject not in self.slugs:
                self.problem(
                    f"run {run.run_id} belongs to subject {run.subject}, which is "
                    f"inactive (active = false), so it is not collected and its outcomes "
                    f"wait: set active = true to collect it"
                )
        mine = [run for run in runs if run.subject in self.slugs]
        self.say(f"reconcile: {len(mine)} run(s) in flight")
        for run in mine:
            try:
                self._reconcile_run(run)
            except Exception as error:  # one run's failure is not the tick's
                self.problem(
                    f"reconciling run {run.run_id} failed: {_error_text(error)}"
                )
        self._run_batches()
        self._watch_for_lost_runs()

    def _watch_for_lost_runs(self) -> None:
        """Hand the owner each case left ``working`` with no run in flight: its run was lost.

        A tick that failed after it had collected a run leaves such a case, and so does an
        issue adopted with a 0.0.x ``working`` label. Nothing else would ever move one on,
        so it goes to ``needs-owner``, and the operator is told once.
        """
        in_flight = {run.case_id for run in self.ledger.runs(status=RUNNING)}
        for slug in self.slugs:
            working = self.ledger.cases(subject=slug, state=WORKING)
            for case in sorted(working, key=lambda case: case.id):
                if case.id in in_flight:
                    continue
                try:
                    self._run_lost(case)
                except Exception as error:  # one case's failure is not the tick's
                    self.problem(
                        f"handing {case.id}, whose run was lost, to the owner failed: "
                        f"{_error_text(error)}"
                    )

    def _run_lost(self, case: Case) -> None:
        since = _entered_state_at(case, WORKING)
        told = any(
            entry.kind == "run"
            and entry.detail.get("event") == RUN_LOST
            and entry.at >= since
            for entry in case.entries
        )
        self._transition(case.id, NEEDS_OWNER, "run lost: no run of it is in flight")
        if not told:
            self._notice(NOTICE_RUN_LOST, subject=case.subject, case_ids=(case.id,))
        self._entry(case.id, "run", detail={"event": RUN_LOST})

    def _give_up(self, subject: Subject, case: Case, run: RunRecord) -> None:
        """Finish a run still running the lost-run deadline after its cancel, as ``timed_out``.

        Only a run the tick cancelled for its wall clock is given up, and only once its
        processor still says it is running :data:`LOST_RUN_DEADLINE` after that cancel, so
        a checkout is never handed on while a run nobody stopped works in it. It is sent
        nothing more, whether or not its pid is alive: by now that pid may be another
        process's. Its case goes to the owner, who is told.
        """
        since = _fmt_age((self.now - run.cancel_sent_at).total_seconds())
        self.say(
            f"  run {run.run_id} ({case.id}): still running {since} after the tick "
            f"cancelled it for its wall clock, past the lost-run deadline: given up as "
            f"{_TIMED_OUT}"
        )
        finished = replace(run, status=FINISHED, ended_at=self.now)
        result = RunResult(
            run_id=run.run_id, error=_TIMED_OUT, session_id=run.session_id
        )
        self._collected(subject, case, finished, result)

    def _cancel_is_overdue(self, run: RunRecord) -> bool:
        """Whether the tick cancelled ``run`` for its wall clock at least the lost-run deadline ago."""
        return (
            run.cancel_sent_at is not None
            and self.now - run.cancel_sent_at >= self.lost_run_deadline
        )

    def _ran_past_wall_clock(
        self, run: RunRecord, current: RunRecord, *, wall_clock: timedelta
    ) -> bool:
        """Whether a finished run ran past its wall clock, and so is collected as ``timed_out``.

        It did when the tick cancelled it for its wall clock while it still ran, or when it
        ended past it. It ended at ``current``'s end stamp; one later than the tick's clock
        (a run that ended while this tick ran) counts as ``now``, and so does none. So a run
        that ended well inside its wall clock keeps its outcomes however late a tick first
        collects it, after a reboot or a laptop's sleep.
        """
        if run.cancel_sent_at is not None:
            return True
        ended = current.ended_at
        if ended is None or ended.tzinfo is None or ended > self.now:
            ended = self.now
        return ended - run.started_at > wall_clock

    @staticmethod
    def _in_flight(current: RunRecord, run: RunRecord) -> RunRecord:
        """``current`` as the processor refreshed it, kept running with the ledger's start and cancel."""
        return replace(
            current,
            status=RUNNING,
            started_at=run.started_at,
            cancel_sent_at=run.cancel_sent_at,
        )

    def _cancel(
        self, subject: Subject, case: Case, run: RunRecord, *, hold: Optional[Hold]
    ) -> tuple[RunRecord, Any, Optional[str]]:
        """Cancel ``run`` for ``hold``, or for its wall clock without one: ``(run, current, failure)``.

        A wall-clock cancel is ``now``, and the first one that finds the run still running is
        stamped on the ``run`` returned as its ``cancel_sent_at``, from which the lost-run
        deadline counts. It is stamped whether or not the processor could signal the run: a
        run whose process cannot be verified is sent nothing, and given up at the deadline.
        A hold's cancel is graceful, and recorded on the case once. A dry run cancels
        nothing: it refreshes the run, writing nothing.
        """
        mode = "now" if hold is None else "graceful"
        why = (
            f"past its {subject.policy.budget.timeout_minutes}-minute wall clock"
            if hold is None
            else f"held by {hold.scope} ({hold.mode})"
        )
        label = f"  run {run.run_id} ({case.id})"
        if self.dry_run:
            self.say(f"{label}: {why}: would cancel ({mode})")
            current, failure = self._call("status", run, persist=False)
            return run, current, failure
        self.say(f"{label}: {why}: cancelling ({mode})")
        current, failure = self._call("cancel", run, mode=mode)
        still_running = failure is None and current.status != FINISHED
        if hold is None and still_running and run.cancel_sent_at is None:
            run = replace(run, cancel_sent_at=self.now)
        if hold is not None and not self._cancelled_for_hold(case, run.run_id):
            self._entry(
                case.id,
                "hold",
                detail={
                    "scope": hold.scope,
                    "mode": hold.mode,
                    "cancelled_run": run.run_id,
                },
            )
        return run, current, failure

    def _reconcile_run(self, run: RunRecord) -> None:
        subject = self.subjects[run.subject]
        case = self._case(run.case_id)
        label = f"  run {run.run_id} ({case.id})"
        wall_clock = timedelta(minutes=subject.policy.budget.timeout_minutes)
        timed_out = self.now - run.started_at > wall_clock
        hold: Optional[Hold] = None
        if timed_out and self._cancel_is_overdue(run):
            # Its cancel had the lost-run deadline: ask whether it stopped, and send nothing.
            current, failure = self._call("status", run, persist=not self.dry_run)
            if failure is None and current.status != FINISHED:
                self._give_up(subject, case, run)
                return
        else:
            if not timed_out:
                scopes = self._scopes(subject, case)
                hold = blocking_hold(self.ledger, scopes, for_="running")
            if timed_out or hold is not None:
                run, current, failure = self._cancel(subject, case, run, hold=hold)
            else:
                current, failure = self._call("status", run, persist=not self.dry_run)

        result: Optional[RunResult] = None
        if failure is None and current.status != FINISHED:
            self.ledger.save_run(self._in_flight(current, run))
            if not (timed_out or hold is not None):
                beat = current.heartbeat_at or run.started_at
                age = _fmt_age((self.now - beat).total_seconds())
                self.say(f"{label}: running, heartbeat {age} ago")
            return
        if failure is None:
            ran_out = self._ran_past_wall_clock(run, current, wall_clock=wall_clock)
            result, failure = self._call(
                "collect", current, timed_out=ran_out, persist=not self.dry_run
            )
            if failure is None and result is None:
                self.ledger.save_run(self._in_flight(current, run))
                self.say(f"{label}: finished, its result not readable yet")
                return
        if failure is not None:
            self.problem(f"run {run.run_id}: {failure}; counted as {_CRASHED}")
            current = current if current is not None else run
            result = RunResult(
                run_id=run.run_id, error=_CRASHED, session_id=run.session_id
            )
        finished = replace(
            current,
            status=FINISHED,
            started_at=run.started_at,
            ended_at=current.ended_at or self.now,
            cancel_sent_at=run.cancel_sent_at,
        )
        self._collected(subject, case, finished, result)

    @staticmethod
    def _cancelled_for_hold(case: Case, run_id: str) -> bool:
        return any(
            entry.kind == "hold" and entry.detail.get("cancelled_run") == run_id
            for entry in case.entries
        )

    def _release(self, subject: Subject, run_id: str) -> Optional[str]:
        """Release ``run_id``'s checkout lock; why that failed, or None.

        A lock that cannot be released must not strand the run's case in ``working``:
        :meth:`_collected` hands the case to the owner instead.
        """
        self.released.add(run_id)
        if self.dry_run:
            return None
        try:
            checkout = self._workspace(subject)
            if checkout is not None:
                checkout.release(run_id=run_id)
        except Exception as error:  # a lock file that cannot be read or removed
            return _error_text(error)
        return None

    def _collected(
        self, subject: Subject, case: Case, run: RunRecord, result: RunResult
    ) -> None:
        self.ledger.save_run(run)
        self.collected.append(run.run_id)
        release_failure = self._release(subject, run.run_id)
        if release_failure is not None:
            self.problem(
                f"run {run.run_id}: releasing its checkout failed: {release_failure}; "
                f"counted as {_CRASHED}, and its outcomes are not carried out"
            )
            result = replace(result, error=_CRASHED, outcomes=())
        if case.kind == PULL_KIND:
            self.review.collected(subject, case, run, result)
            return
        if result.session_id and result.session_id != case.session_id:
            self._save(replace(self._case(case.id), session_id=result.session_id))
        error = result.error or (None if result.outcomes else _NEEDS_HUMAN)
        cancelled = (
            release_failure is None
            and error == _CRASHED
            and self._cancelled_for_hold(case, run.run_id)
        )
        defer = None
        if error and not cancelled and error in ERROR_ACTIONS:
            attempt = max(len(_run_starts(case)) - 1, 0)
            defer = defer_for_error(
                error, now=self.now, attempt=attempt, rate_limit=result.rate_limit
            )
        reset = reset_time(result.rate_limit) if error == _QUOTA_EXHAUSTED else None
        quota_notified = self._quota_notified(reset)
        detail = {
            "event": RUN_COLLECTED,
            "run_id": run.run_id,
            "error": error,
            "cost_usd": result.cost_usd,
        }
        if defer is not None:
            detail["defer_until"] = defer.isoformat()
        if reset is not None:
            detail["quota_resets_at"] = reset.isoformat()
        self._entry(case.id, "run", text=result.summary or None, detail=detail)
        self.say(
            f"  run {run.run_id} ({case.id}): collected, "
            f"{'cancelled for a hold' if cancelled else error or 'no error'}"
        )
        if cancelled:
            self._transition(
                case.id, INTAKE, f"run {run.run_id} was cancelled for a hold"
            )
            self._notice(
                NOTICE_RUN_CANCELLED, subject=subject.slug, case_ids=(case.id,)
            )
        elif error:
            self._apply_error(
                subject,
                case.id,
                error,
                source=f"run {run.run_id}",
                defer=defer,
                uncount_run=run.run_id,
                notify_operator=not quota_notified,
            )
        else:
            self._carry_out(subject, case.id, result.outcomes, run_id=run.run_id)

    def _quota_notified(self, reset: Optional[datetime]) -> bool:
        """Whether a run already reported this quota reset, so the operator heard once."""
        if reset is None:
            return False
        stamp = reset.isoformat()
        return any(
            entry.kind == "run"
            and entry.detail.get("error") == _QUOTA_EXHAUSTED
            and entry.detail.get("quota_resets_at") == stamp
            for case in self.ledger.cases()
            for entry in case.entries
        )

    def _apply_error(
        self,
        subject: Subject,
        case_id: str,
        error: str,
        *,
        source: str,
        defer: Optional[datetime] = None,
        uncount_run: Optional[str] = None,
        notify_operator: bool = True,
    ) -> None:
        """What :data:`liaise.errors.ERROR_ACTIONS` says for ``error``; an unknown class is ``crashed``.

        An error whose action holds a scope itself tells the operator only when that hold
        is new, so a login that has expired is one notification, not one per run.
        """
        action = ERROR_ACTIONS.get(error) or ERROR_ACTIONS[_CRASHED]
        reason = f"{source}: {error}"
        if defer is not None:
            self._defer(case_id, defer)
        # A review case keeps its own vocabulary: an error leaves it where it is, and
        # liaise.review decides whether that head commit gets another run.
        if action.state is not None and self._case(case_id).kind == ISSUE_KIND:
            self._transition(case_id, action.state, reason)
        if action.auto_hold:
            placed, created = auto_hold(
                self.ledger, action.auto_hold, error_class=error, now=self.now
            )
            self._entry(
                case_id,
                "hold",
                detail={
                    "scope": placed.scope,
                    "mode": placed.mode,
                    "set_by": placed.set_by,
                },
            )
            self.say(f"  hold {placed.scope}: {placed.mode} ({placed.set_by})")
            notify_operator = notify_operator and created
        if not action.counts and uncount_run is not None:
            self._uncount(subject.slug, case_id, uncount_run)
        if action.notify and notify_operator:
            named = error if error in ERROR_ACTIONS else _CRASHED
            self._notice(
                NOTICE_ERROR, subject=subject.slug, case_ids=(case_id,), cause=named
            )

    def _uncount(self, slug: str, case_id: str, run_id: str) -> None:
        """Take back the daily dispatch counted when ``run_id`` started."""
        day = next(
            (
                entry.detail.get("day")
                for entry in reversed(_run_starts(self._case(case_id)))
                if entry.detail.get("run_id") == run_id
            ),
            None,
        )
        if day is None:
            return
        if self.ledger.daily_count(slug, day) > 0:
            self.ledger.decrement_daily(slug, day)
            self.say(f"  {slug}: run {run_id} not counted against {day}'s cap")

    # ---- 2b. a finished run's outcomes ----

    def _carry_out(
        self,
        subject: Subject,
        case_id: str,
        outcomes: Sequence[Outcome],
        *,
        run_id: str,
    ) -> None:
        for outcome in outcomes:
            self._entry(
                case_id,
                "outcome",
                text=outcome.text or None,
                detail={
                    "kind": outcome.kind,
                    "questions": list(outcome.questions),
                    "reason": outcome.reason,
                    "run_id": run_id,
                },
            )
            summary = outcome.text or outcome.reason or "; ".join(outcome.questions)
            self.say(f"  outcome {outcome.kind}: {_preview(summary)}")
        try:
            actions = plan_outcomes(
                self._case(case_id), outcomes, subject, now=self.now
            )
        except ValueError as error:
            self.problem(f"planning {case_id}'s outcomes failed: {error}")
            self._apply_error(subject, case_id, _NEEDS_HUMAN, source=f"run {run_id}")
            return
        self._execute(subject, case_id, actions, run_id=run_id)

    def _execute(
        self,
        subject: Subject,
        case_id: str,
        actions: Sequence[Action],
        *,
        run_id: str,
    ) -> None:
        """Carry out a run's planned actions in order: the S5b tick rules."""
        case = self._case(case_id)
        self.planned_at[case_id] = _entries_seen_by(case, run_id)
        planned_send = any(isinstance(action, Send) for action in actions)
        held: list[str] = []
        final: Union[None, tuple[str, str], _DeliveryGroup] = None
        deferred: Optional[datetime] = None
        deploys: list[_DeliveryGroup] = []
        for item in _group_deliveries(actions):
            if isinstance(item, _DeliveryGroup):
                hold = self._effect_hold(subject, case, effect=item.deliver.kind)
                if hold is not None:
                    held.append(hold.scope)
                    self.say(f"  deliver ({item.deliver.kind}): held by {hold.scope}")
                    for send in item.sends:
                        self._hold_send(send, hold)
                elif item.deliver.kind == PR_ONLY_DELIVERY:
                    for send in item.sends:
                        self._send(subject, self._try_it(item.deliver, send))
                    if item.transition is not None:
                        final = (item.transition.state, item.transition.reason)
                else:  # a deploy: nothing says it is live before its command succeeds
                    deploys.append(item)
                    final = item
                    self.say(
                        f"  deliver: waits for {subject.slug}'s batch deploy, after "
                        f"every run is collected"
                        if _is_batch(item.deliver)
                        else f"  deliver: deploys {case_id} once its outcomes are carried out"
                    )
            elif isinstance(item, Send):
                hold = self._effect_hold(subject, case)
                if hold is not None:
                    held.append(hold.scope)
                    self._hold_send(item, hold)
                else:
                    self._send(subject, item)
            elif isinstance(item, Transition):
                final = (item.state, item.reason)
            elif isinstance(item, Defer):
                final = (INTAKE, f"deferred: {item.reason}")
                deferred = self.now + DFLT_DEFER
            elif isinstance(item, NotifyOperator):
                self._notify(item.title, item.body, priority=item.priority)
            elif isinstance(item, StoreDraft):
                self._add_draft(case_id, item.draft)
                self.say(f"  draft kept for the operator: {item.draft.get('reason')}")
            elif isinstance(item, DigestNote):
                self._entry(case_id, "note", text=item.text, detail={"run_id": run_id})
        deliveries = [
            _PendingDelivery(case_id, group, applies_state=final is group and not held)
            for group in deploys
        ]
        for delivery in deliveries:
            if _is_batch(delivery.group.deliver):
                self.pending.setdefault(subject.slug, []).append(delivery)
        if deferred is not None:
            self._defer(case_id, deferred)
        if held:
            scopes = ", ".join(dict.fromkeys(held))
            self._transition(case_id, NEEDS_OWNER, f"effects held by {scopes}")
            self._notice(
                NOTICE_EFFECTS_HELD,
                subject=subject.slug,
                case_ids=(case_id,),
                cause=hold_kinds(held),
            )
        elif isinstance(final, _DeliveryGroup):
            pass  # its deploy decides the state
        elif final is not None:
            self._transition(case_id, *final)
        else:
            state = NEEDS_PARTNER if planned_send else NEEDS_OWNER
            self._transition(case_id, state, f"run {run_id} ended")
        immediate = [d for d in deliveries if not _is_batch(d.group.deliver)]
        if immediate:
            self._deliver(subject, immediate)  # a deploy per issue: a batch of one, now

    def _send_key(self, send: Send) -> str:
        """The idempotency key of ``send`` now (:func:`liaise.release.tick_send_key`).

        The serial is the case's entry count and draft count: a held send adds a draft and
        no entry, so two held sends of one text in a tick still differ.
        """
        case = self._case(send.case_id)
        serial = f"{len(case.entries)}.{len(case.drafts)}"
        return tick_send_key(send.case_id, send.ref, send.text, send.title, serial)

    def _hold_send(self, send: Send, hold: Hold) -> None:
        reason = f"{HELD_REASON_PREFIX}{hold.scope}"
        draft = make_draft(
            at=self.now,
            outcome=send.purpose,
            recipient=send.recipient,
            ref=send.ref,
            text=send.text,
            reason=reason,
            send_key=self._send_key(send),
        )
        self._add_draft(send.case_id, draft)
        self.diverted.append(Diversion(send, reason))
        self.say(f"  {send.purpose} to {send.ref}: {reason}, kept as a draft")

    @staticmethod
    def _try_it(deliver: Deliver, send: Send) -> Send:
        """A deployed change's message ends by telling the partner it is live."""
        if deliver.kind != DEPLOY_DELIVERY:
            return send
        text = f"{send.text}\n\n{TRY_IT_MESSAGE}" if send.text else TRY_IT_MESSAGE
        return replace(send, text=text)

    def _send(
        self,
        subject: Subject,
        send: Send,
        *,
        provenance: Optional[Provenance] = None,
        released: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        """Put ``send`` through the gate, then send it, hold it or keep it as a draft; True once sent.

        ``provenance`` is what wrote the message: None for a run's, which is judged from the
        case's messages (:func:`liaise.outbound.case_provenance`). A ``delay`` goes into the
        case's outbox (liaise #38). ``released`` is the outbox item ``send`` is released
        from: its hold is the approval on the context, and it is never held again.

        The send carries an idempotency key: ``<case>/<held id>`` for a release, else
        ``<case>/<payload hash>/<entry serial>``. A failure keeps the message as a draft
        with that key, so its release never posts it twice; one that may have gone out
        (``unconfirmed``) says to check the conversation first.
        """
        case = self._case(send.case_id)
        key = (
            self._send_key(send)
            if released is None
            else outbox_key(case.id, held_id(released))
        )
        context = GateContext(
            approval=None if released is None else hold_of(released),
            subject=subject,
            case=case,
            now=self.now,
            provenance=(
                provenance
                if provenance is not None
                else case_provenance(case, subject, self.ledger)
            ),
            fingerprint_key=self.fingerprint_key,
        )
        attempt = gate_and_send(
            send,
            context,
            registry=self.registry,
            dry_run=self.dry_run,
            outbound_filters=self.outbound_filters,
            idempotency_key=key,
            sends=self.sends,
        )
        decision = attempt.decision
        head = f"  gate {send.purpose} to {send.ref}"
        detail = {
            "purpose": send.purpose,
            "ref": send.ref,
            "notes": list(decision.notes),
            **decision.record(),
        }
        if released is not None:
            detail["released_from"] = {
                "held_id": held_id(released),
                "at": released.get("at"),
                "release_at": released.get("release_at"),
            }
        notes = [f"    note: {note}" for note in decision.notes]
        holdable = decision.send is None and decision.flow == DELAY
        outbox_on = subject.policy.delay_minutes is not None
        if holdable and outbox_on and released is None and decision.overridable:
            return self._hold(
                subject, case, send, decision, detail, provenance=provenance
            )
        if decision.send is None:
            draft = make_draft(
                at=self.now,
                outcome=send.purpose,
                recipient=send.recipient,
                ref=send.ref,
                text=send.text,
                reason=decision.diverted,
                notes=decision.notes,
                gate=decision.summary(),
                send_key=key,
            )
            self._add_draft(case.id, draft)
            self._entry(
                case.id,
                "gate",
                text=send.text,
                detail={**detail, "decision": "divert", "reason": decision.diverted},
            )
            self.diverted.append(Diversion(send, decision.diverted))
            self.say(
                f"{head}: diverted ({decision.flow}: {decision.diverted}), kept as a draft"
            )
            self.lines += notes
            self._notice(
                NOTICE_DIVERTED,
                subject=subject.slug,
                case_ids=(case.id,),
                cause=decision.diverted_by,
            )
            return False
        outbound = decision.send
        failure = attempt.failure
        if failure is not None:
            reason = failure_reason(attempt, outbound.ref)
            unconfirmed = {"unconfirmed": True} if attempt.unconfirmed else {}
            self._entry(
                case.id,
                "gate",
                text=outbound.text,
                detail={
                    **detail,
                    "decision": "send",
                    "error": failure,
                    "send_key": key,
                    **unconfirmed,
                },
            )
            self._add_draft(
                case.id,
                make_draft(
                    at=self.now,
                    outcome=outbound.purpose,
                    recipient=outbound.recipient,
                    ref=outbound.ref,
                    text=outbound.text,
                    reason=reason,
                    notes=decision.notes,
                    title=outbound.title,
                    send_key=key,
                ),
            )
            self.problem(f"{case.id}: {outbound.purpose} to {outbound.ref}: {reason}")
            self._notice(
                NOTICE_SEND_FAILED,
                subject=subject.slug,
                case_ids=(case.id,),
                cause=attempt.failure_kind or SEND_REFUSED_CAUSE,
            )
            return False
        self._entry(
            case.id,
            "gate",
            text=outbound.text,
            detail={
                **detail,
                "decision": "send",
                "url": attempt.result.url,
                "send_key": key,
                **({"replayed": True} if attempt.replayed else {}),
                **(
                    {"disclosure_failure": attempt.disclosure_failure}
                    if attempt.disclosure_failure
                    else {}
                ),
            },
        )
        if attempt.disclosure_failure:
            self.problem(
                f"{case.id}: the {outbound.purpose} to {outbound.ref} went out, and "
                f"recording what it disclosed failed: {attempt.disclosure_failure}"
            )
        self.sent.append(outbound)
        verb = "would send" if self.dry_run else "sent"
        self.say(f"{head}: {verb}: {_preview(outbound.text)}")
        self.lines += notes
        return True

    # ---- the delay outbox (liaise #38) ----

    def _hold(
        self,
        subject: Subject,
        case: Case,
        send: Send,
        decision: Any,
        detail: Mapping[str, Any],
        *,
        provenance: Optional[Provenance] = None,
    ) -> bool:
        """Hold ``send``, which the gate gave ``delay``, in its case's outbox; True once sent.

        ``provenance`` is the one ``send`` was judged with when the tick wrote it (a nudge),
        kept so its release is judged alike. With ``policy.delay_minutes = 0`` it is
        released at once, through the same path.
        """
        minutes = subject.policy.delay_minutes
        item = make_held(
            send,
            decision,
            at=self.now,
            delay=timedelta(minutes=minutes),
            seen=self.planned_at.get(case.id, len(case.entries)),
            provenance=provenance,
            serial=len(case.entries),
        )
        index = len(case.outbox)
        ident = held_id(item)
        self._save(replace(case, outbox=(*case.outbox, item)))
        self._entry(
            case.id,
            "gate",
            text=send.text,
            detail={
                **detail,
                "decision": HOLD,
                "release_at": item["release_at"],
                "outbox": index,
                "held_id": ident,
            },
        )
        self.held.append(send)
        if self.dry_run:  # nothing is kept, so there is no id to cancel it by
            self.say(
                f"  gate {send.purpose} to {send.ref}: would hold in the outbox until "
                f"{item['release_at']} ({decision.flow})"
            )
        else:
            self.say(
                f"  gate {send.purpose} to {send.ref}: held in the outbox as {ident} "
                f"until {item['release_at']} ({decision.flow}); liaise case cancel-send "
                f"{case.id} {ident} takes it off"
            )
        if minutes == 0:
            return self._release_one(subject, case.id, item)
        self._notice(
            NOTICE_SEND_DELAYED,
            subject=subject.slug,
            case_ids=(case.id,),
            cause=f"sends in {minutes} minutes unless cancelled",
        )
        return False

    def release_all(self) -> None:
        """Step 2: release each case's held messages that are due, oldest case first.

        Every item is checked on every tick, due or not (:func:`liaise.outbox.release_block`):
        one the conversation moved past, one reached too late and one whose release was
        interrupted go to the operator as drafts. A subject whose intake failed this tick is
        skipped, since the conversation may have moved unheard. Within a case the items go
        in order, and one that does not go out keeps the rest for the next tick.
        """
        cases = sorted(self.ledger.cases(), key=lambda case: (case.created_at, case.id))
        for case in cases:
            if not case.outbox or case.subject not in self.slugs:
                continue
            subject = self.subjects[case.subject]
            if case.subject in self.intake_failed:
                self.say(
                    f"  outbox of {case.id}: waits, since intake of {case.subject} failed"
                )
                continue
            releasing = True
            for item in tuple(case.outbox):
                try:
                    done = self._release_one(subject, case.id, item, release=releasing)
                except Exception as error:  # one case's failure is not the tick's
                    self.problem(
                        f"releasing {case.id}'s outbox failed: {_error_text(error)}"
                    )
                    break
                releasing = releasing and done is not None

    def _release_one(
        self,
        subject: Subject,
        case_id: str,
        item: Mapping[str, Any],
        *,
        release: bool = True,
    ) -> Optional[bool]:
        """Release ``item`` if it is due and nothing blocks it: True once sent.

        False when it went to the operator instead, and None when it stays held (not due,
        an effect hold, or ``release`` False: an earlier item of its case stayed) or its
        release did not go out.
        """
        case = self._case(case_id)
        if item not in case.outbox:
            return False
        stale = subject.policy.delay_stale_minutes
        block = release_block(
            case,
            item,
            now=self.now,
            stale_after=timedelta(minutes=stale) if stale else None,
        )
        if block is not None:
            self._held_to_draft(subject, case, item, *block)
            return False
        if not release or not is_due(item, self.now):
            return None
        hold = self._effect_hold(subject, case)
        if hold is not None:
            self.say(
                f"  outbox of {case_id}: {item.get('outcome')} to {item.get('ref')} "
                f"stays held by {hold.scope}"
            )
            return None
        label = f"  outbox of {case_id}"
        if self._issue_is_closed(case, label):
            if self.issue_closed.get(case_id) is None:
                return None  # unreadable: it waits, and lapses if that lasts
            self._held_to_draft(
                subject, self._case(case_id), item, "divert", ISSUE_CLOSED_REASON
            )
            return False
        claimed = {**item, "claimed_at": self.now.isoformat()}
        self._swap_item(
            case_id, item, claimed
        )  # at most once: claimed before it is sent
        sent = self._send(
            subject,
            held_message(item, case_id=case_id),
            provenance=held_provenance(item),
            released=claimed,
        )
        self._swap_item(case_id, claimed, None)
        return True if sent else None

    def _swap_item(
        self,
        case_id: str,
        item: Mapping[str, Any],
        new: Optional[Mapping[str, Any]],
    ) -> None:
        """Put ``new`` in place of ``item`` in the case's outbox, or take ``item`` off for None."""
        case = self._case(case_id)
        items = list(case.outbox)
        index = items.index(item)
        items[index : index + 1] = [] if new is None else [dict(new)]
        self._save(replace(case, outbox=tuple(items)))

    def _held_to_draft(
        self,
        subject: Subject,
        case: Case,
        item: Mapping[str, Any],
        decision: str,
        reason: str,
    ) -> None:
        """Take ``item`` out of the outbox and keep it as a draft for the operator, with ``reason``."""
        index = case.outbox.index(item)
        draft = make_draft(
            at=self.now,
            outcome=item.get("outcome"),
            recipient=item.get("recipient"),
            ref=item.get("ref"),
            text=item.get("text") or "",
            reason=reason,
            notes=item.get("notes") or (),
            title=item.get("title"),
            gate=item.get("gate"),
            send_key=outbox_key(case.id, held_id(item)),
        )
        others = (*case.outbox[:index], *case.outbox[index + 1 :])
        self._save(replace(case, outbox=others, drafts=(*case.drafts, draft)))
        self._entry(
            case.id,
            "gate",
            text=item.get("text"),
            detail={
                "decision": decision,
                "reason": reason,
                "purpose": item.get("outcome"),
                "ref": item.get("ref"),
                "outbox": index,
                "held_id": held_id(item),
                "release_at": item.get("release_at"),
            },
        )
        self.diverted.append(Diversion(held_message(item, case_id=case.id), reason))
        self.say(
            f"  outbox of {case.id}: {item.get('outcome')} to {item.get('ref')}: "
            f"{reason}, kept as a draft"
        )
        self._notice(
            NOTICE_SEND_FAILED if decision == INTERRUPTED else NOTICE_DIVERTED,
            subject=subject.slug,
            case_ids=(case.id,),
            cause="outbox",
        )

    def _send_own(
        self, subject: Subject, case: Case, text: str, *, purpose: str
    ) -> None:
        """Send one of the tick's own messages to the reporter, as a ``reply`` would go."""
        actions = plan_outcomes(
            case, (Outcome(kind=_REPLY_KIND, text=text),), subject, now=self.now
        )
        for action in actions:
            if isinstance(action, Send):
                send = replace(action, purpose=purpose)
                hold = self._effect_hold(subject, case)
                if hold is None:
                    own = Provenance.clean(OWN_MESSAGE_PROVENANCE)
                    self._send(subject, send, provenance=own)
                    continue
                self._hold_send(send, hold)
                self._notice(
                    NOTICE_EFFECTS_HELD,
                    subject=subject.slug,
                    case_ids=(case.id,),
                    cause=hold_kinds((hold.scope,)),
                )
            elif isinstance(action, StoreDraft):
                self._add_draft(case.id, {**action.draft, "outcome": purpose})
            elif isinstance(action, NotifyOperator):
                self._notify(action.title, action.body, priority=action.priority)

    # ---- 2c. batch deploys ----

    def _run_batches(self) -> None:
        for slug in sorted(self.pending):
            self._deliver(self.subjects[slug], self.pending[slug])

    def _deliver(self, subject: Subject, pending: Sequence[_PendingDelivery]) -> None:
        """Deploy ``pending`` (a subject's batch, or one case's deploy per issue) and act on it.

        An exception on the way is a problem line, and each of those cases still
        ``working`` goes to ``needs-owner``, the operator told once: it never ends the
        tick for the other cases and subjects.
        """
        try:
            self._run_delivery(subject, pending)
        except Exception as error:  # one delivery's failure is not the tick's
            why = _error_text(error)
            case_ids = ", ".join(item.case_id for item in pending)
            self.problem(f"delivering {case_ids} for {subject.slug} failed: {why}")
            for item in pending:
                try:
                    if self._case(item.case_id).state == WORKING:
                        reason = f"delivery failed: {why}"
                        self._transition(item.case_id, NEEDS_OWNER, reason)
                except Exception as stranded:
                    self.problem(
                        f"handing {item.case_id} to the owner failed: "
                        f"{_error_text(stranded)}"
                    )
            self._notice(
                NOTICE_DELIVERY_FAILED,
                subject=subject.slug,
                case_ids=[item.case_id for item in pending],
                cause=type(error).__name__,
            )

    def _run_delivery(
        self, subject: Subject, pending: Sequence[_PendingDelivery]
    ) -> None:
        """Run the subject's deploy command once for ``pending``, then say "try it" or fail them.

        Only a command that ran and succeeded sends the "try it" messages and moves the
        cases to ``deployed``; anything else, an empty command included, moves them to
        ``needs-owner`` and tells the operator.
        """
        slug = subject.slug
        case_ids = ", ".join(item.case_id for item in pending)
        deployed = self._deploy(subject)
        if deployed.ok:
            verb = "would run" if self.dry_run else "ran"
            self.say(f"deploy {slug}: {verb} {subject.delivery.command} for {case_ids}")
            for item in pending:
                for send in item.group.sends:
                    self._send(subject, self._try_it(item.group.deliver, send))
                transition = item.group.transition
                if item.applies_state and transition is not None:
                    self._transition(item.case_id, transition.state, transition.reason)
            return
        error = classify_delivery_failure(deployed.output)
        self.say(f"deploy {slug}: failed for {case_ids}: {deployed.reason}")
        if error is not None:
            action = ERROR_ACTIONS[error]
            placed, _ = auto_hold(
                self.ledger, action.auto_hold, error_class=error, now=self.now
            )
            self.say(f"  hold {placed.scope}: {placed.mode} ({placed.set_by})")
        for item in pending:
            if error is not None:
                self._entry(
                    item.case_id,
                    "hold",
                    detail={"scope": placed.scope, "set_by": placed.set_by},
                )
            self._entry(
                item.case_id,
                "run",
                text=deployed.output[-DEPLOY_OUTPUT_TAIL_CHARS:] or None,
                detail={
                    "event": RUN_DEPLOY_FAILED,
                    "cause": deployed.cause,
                    "error": error,
                },
            )
            self._transition(
                item.case_id, NEEDS_OWNER, f"deploy failed: {deployed.reason}"
            )
        self._notice(
            NOTICE_DEPLOY_FAILED,
            subject=slug,
            case_ids=[item.case_id for item in pending],
            cause=", ".join(part for part in (deployed.cause, error) if part),
        )

    def _deploy(self, subject: Subject) -> _Deployed:
        """Run the subject's deploy command once.

        A failure's ``reason`` never quotes the command's output, which the ``run`` entry
        of each of its cases keeps (see :data:`RUN_DEPLOY_FAILED`).
        """
        command = subject.delivery.command
        if not command:
            return _Deployed(
                ok=False,
                reason="no deploy command is configured for this subject",
                cause="no deploy command",
            )
        if self.dry_run:
            return _Deployed(ok=True)
        path = subject.workspace.path
        try:
            done = subprocess.run(
                shlex.split(command),
                cwd=Path(path).expanduser() if path else None,
                timeout=subject.policy.budget.timeout_minutes * _SECONDS_PER_MINUTE,
                capture_output=True,
                text=True,
            )
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            return _Deployed(
                ok=False,
                reason=f"the deploy command did not finish ({type(error).__name__})",
                cause=type(error).__name__,
                output=str(error),
            )
        output = f"{done.stdout or ''}\n{done.stderr or ''}".strip()
        if done.returncode != 0:
            return _Deployed(
                ok=False,
                reason=f"the deploy command exited {done.returncode}",
                cause=f"exit code {done.returncode}",
                output=output,
            )
        return _Deployed(ok=True, output=output)

    # ---- 3. start ----

    def start_all(self) -> None:
        for slug in self.slugs:
            subject = self.subjects[slug]
            cases = sorted(
                self.ledger.cases(subject=slug), key=lambda c: (c.created_at, c.id)
            )
            self._settle_groups(subject, cases)
            cases = sorted(
                self.ledger.cases(subject=slug), key=lambda c: (c.created_at, c.id)
            )
            eligible = [case for case in cases if case.state in ELIGIBLE_STATES]
            self.say(f"start {slug}: {len(eligible)} eligible case(s)")
            ready: list[tuple[Case, str]] = []
            for case in eligible:
                try:
                    why_ready = self._readiness(subject, case)
                except Exception as error:  # one case's failure is not the tick's
                    self.problem(f"starting {case.id} failed: {_error_text(error)}")
                    continue
                if why_ready is not None:
                    ready.append((case, why_ready))
            for group in self._triaged(subject, ready):
                lead, why_ready = group[0]
                before = len(self.dispatched)
                also = tuple(case for case, _ in group[1:])
                try:
                    self._consider(subject, self._case(lead.id), why_ready, also=also)
                except Exception as error:  # one case's failure is not the tick's
                    self.problem(f"starting {lead.id} failed: {_error_text(error)}")
                    continue
                if also and len(self.dispatched) > before:
                    self._record_group(subject, lead, also)

    def _triage_for(self, subject: Subject) -> Optional[Triage]:
        """The explicit seam, else the subject's own LLM triage when it asks for one."""
        if self.triage is not None:
            return self.triage
        if not subject.triage.enabled:
            return None
        if self.dry_run:
            self.say(f"  triage {subject.slug}: skipped (dry run)")
            return None
        ask = self.triage_ask or functools.partial(
            headless_ask, max_turns=subject.triage.max_turns
        )
        return LlmTriage(ask)

    def _triaged(
        self, subject: Subject, ready: list[tuple[Case, str]]
    ) -> list[list[tuple[Case, str]]]:
        """``ready`` as groups to start, in order; one single-case group each without a triage.

        The triage gets the ready cases in the tick's order and returns them in groups. A
        case it leaves out is not started this tick; one it names that is not ready, or
        names twice, is started once at most. A triage that raises is a problem line, and
        the cases start one at a time in the tick's own order. A seam that
        ``merges_groups`` (:class:`~liaise.triage.LlmTriage`) has each multi-case group
        started as one job, its lead carrying the rest; any other starts every case alone.
        """
        slug = subject.slug
        alone = [[item] for item in ready]
        triage = self._triage_for(subject)
        if triage is None or not ready:
            return alone
        by_id = {case.id: (case, why) for case, why in ready}
        merging = getattr(triage, "merges_groups", False)
        fresh = [case for case, _ in ready if not self._triaged_before(case)]
        context = self._open_context(slug, ready) if merging else []
        try:
            if merging:
                called = triage(tuple(fresh), context=context)
                groups = [list(group) for group in called]
                groups += [[case] for case, _ in ready if case not in fresh]
            else:
                groups = [
                    list(group) for group in triage(tuple(case for case, _ in ready))
                ]
            named = dict.fromkeys(case.id for group in groups for case in group)
        except Exception as error:  # a triage that fails must not stop every start
            self.problem(
                f"triage of {slug} failed: {_error_text(error)}; the cases start in "
                f"the tick's own order"
            )
            return alone
        riding: dict[str, str] = {}
        if merging:
            verdicts = getattr(triage, "verdicts", {})
            riding = self._ride_with_open(verdicts, context)
            self._apply_verdicts(subject, verdicts)
        kept = [
            [
                by_id[case.id]
                for case in group
                if case.id in by_id and case.id not in riding
            ]
            for group in groups
        ]
        kept = [group for group in kept if group]
        if not merging:  # the seam's order, one case at a time
            kept = [[item] for group in kept for item in group]
        left_out = [case_id for case_id in by_id if case_id not in named]
        order = (
            ", ".join("+".join(case.id for case, _ in group) for group in kept)
            or "none"
        )
        self.say(
            f"  triage {slug}: {order}"
            + (f"; left out this tick: {', '.join(left_out)}" if left_out else "")
            + (f"; waiting for open duplicates: {', '.join(riding)}" if riding else "")
        )
        return kept

    @staticmethod
    def _triage_entry(case: Case) -> Optional[LedgerEntry]:
        """The case's latest triage verdict entry, or None when it was never triaged."""
        found = [
            e
            for e in case.entries
            if e.kind == "note" and e.detail.get("event") == TRIAGED_EVENT
        ]
        return found[-1] if found else None

    def _triaged_before(self, case: Case) -> bool:
        return self._triage_entry(self._case(case.id)) is not None

    def _open_context(self, slug: str, ready: list[tuple[Case, str]]) -> list[Case]:
        """The partner's open cases (waiting on them, or deployed), for spotting duplicates."""
        batch = {case.id for case, _ in ready}
        return [
            case
            for case in self.ledger.cases(subject=slug)
            if case.state in (NEEDS_PARTNER, DEPLOYED) and case.id not in batch
        ]

    def _apply_verdicts(
        self, subject: Subject, verdicts: Mapping[str, TriageVerdict]
    ) -> None:
        """Show each verdict on its issue: labels, and one comment on a duplicate; then record it."""
        prefix = subject.triage.label_prefix
        for case_id, verdict in verdicts.items():
            case = self._case(case_id)
            self.say(
                f"  triage {case_id}: {verdict.kind}, {verdict.size}, {verdict.priority}"
                + (
                    f", duplicate of {verdict.duplicate_of}"
                    if verdict.duplicate_of
                    else ""
                )
                + f", group {verdict.group}"
            )
            if self.dry_run:
                continue
            self._label_issue(case, verdict.labels(prefix), prefix)
            comment = (
                subject.reply_mode_for(case.reporter) != "draft"
                and verdict.duplicate_of
            )
            if comment:
                target = self.ledger.get_case(verdict.duplicate_of)
                ref = self._issue_mention(case, target) if target else None
                if ref:
                    self._send_own(
                        subject,
                        self._case(case_id),
                        DUPLICATE_COMMENT.format(ref=ref),
                        purpose=DUPLICATE_PURPOSE,
                    )
            self._entry(
                case_id,
                "note",
                detail={
                    "event": TRIAGED_EVENT,
                    "kind": verdict.kind,
                    "size": verdict.size,
                    "priority": verdict.priority,
                    "group": verdict.group,
                    "duplicate_of": verdict.duplicate_of,
                },
            )

    @staticmethod
    def _issue_mention(case: Case, other: Case) -> Optional[str]:
        """``#N`` (or ``owner/repo#N``) for ``other``'s first GitHub issue, as seen from ``case``."""
        ref = _github_issue_ref(other)
        parsed = github_issue(ref) if ref else None
        if parsed is None:
            return None
        repo, number = parsed
        return f"#{number}" if repo == _github_repo(case) else f"{repo}#{number}"

    def _label_issue(self, case: Case, labels: Sequence[str], prefix: str) -> None:
        ref = _github_issue_ref(case)
        parsed = github_issue(ref) if ref else None
        if parsed is None:
            return
        repo, number = parsed
        try:
            if repo not in self.triage_labelled:
                for name, color, description in label_specs(prefix):
                    self.labeler.create_label(
                        repo, name, color=color, description=description
                    )
                self.triage_labelled.add(repo)
            self.labeler.add_labels(repo, number, list(labels))
        except Exception as error:  # a label that cannot be written is not the tick's
            self.problem(
                f"labelling {case.id} with its triage failed: {_error_text(error)}"
            )

    def _ride_with_open(
        self, verdicts: Mapping[str, TriageVerdict], context: Sequence[Case]
    ) -> dict[str, str]:
        """Group each case that duplicates an already-open case under it, so it waits for it.

        Only an open case waiting on the partner carries it (a duplicate of a case that is
        already live may be a new report that it is still broken, so it runs on its own). It
        is not started on its own, and settles once that case is live, unless
        :meth:`_ride_released` lets it go first.
        """
        waiting = (case.id for case in context if case.state == NEEDS_PARTNER)
        riding = riding_with_open(verdicts, waiting)
        for case_id, lead_id in riding.items():
            self.say(
                f"  case {case_id}: duplicates open case {lead_id}; it waits for that one"
            )
            if not self.dry_run:
                self._entry(
                    case_id,
                    "note",
                    detail={
                        "event": GROUPED_EVENT,
                        "lead": lead_id,
                        # Same shape as an in-batch group note; no run carries it yet.
                        "run_started_with": None,
                        RIDES_OPEN_KEY: True,
                    },
                )
        return riding

    def _record_group(self, subject: Subject, lead: Case, also: Sequence[Case]) -> None:
        """Note on each grouped case which case carries it, so it waits for that one."""
        for other in also:
            self._entry(
                other.id,
                "note",
                detail={
                    "event": GROUPED_EVENT,
                    "lead": lead.id,
                    "run_started_with": lead.id,
                },
            )
            self.say(f"  case {other.id}: grouped under {lead.id}, which carries it")

    @staticmethod
    def _group_note(case: Case) -> Optional[LedgerEntry]:
        """The grouping note in force on ``case``, or None once it is settled."""
        notes = [
            e
            for e in case.entries
            if e.kind == "note"
            and e.detail.get("event") in (GROUPED_EVENT, GROUP_SETTLED_EVENT)
        ]
        if not notes or notes[-1].detail.get("event") != GROUPED_EVENT:
            return None
        return notes[-1]

    def _ride_released(self, subject: Subject, case: Case, lead: Case) -> Optional[str]:
        """Why a case riding with an open duplicate stops waiting for it, or None.

        It waits only while the lead may still go live: while the lead is in one of the
        subject's ``triage.ride_wait_states`` (so not once it needs the owner or is out of
        budget), not once the partner has written on the rider itself, and not past
        ``triage.ride_max_wait``.
        """
        note = self._group_note(case)
        if note is None or not note.detail.get(RIDES_OPEN_KEY):
            return None
        triage = subject.triage
        if lead.state not in triage.ride_wait_states:
            return f"{lead.id} is {lead.state}"
        if last_partner_activity(case, partner_persons={case.reporter}) > note.at:
            return "the partner wrote on it since"
        if self.now - note.at > triage.ride_max_wait:
            return f"it waited longer than {triage.ride_max_wait_days} days"
        return None

    def _group_lead(self, case: Case) -> Optional[Case]:
        """The case carrying ``case`` while the grouping holds; None once it is settled."""
        notes = [
            e
            for e in case.entries
            if e.kind == "note"
            and e.detail.get("event") in (GROUPED_EVENT, GROUP_SETTLED_EVENT)
        ]
        if not notes or notes[-1].detail.get("event") != GROUPED_EVENT:
            return None
        return self.ledger.get_case(str(notes[-1].detail.get("lead")))

    def _settle_groups(self, subject: Subject, cases: Sequence[Case]) -> None:
        """Tell a grouped case its lead is live, and move it there, once the lead is deployed."""
        for case in cases:
            lead = self._group_lead(case)
            if (
                lead is None
                or lead.state != DEPLOYED
                or case.state not in ELIGIBLE_STATES
            ):
                continue
            ref = self._issue_mention(case, lead) or lead.id
            self._entry(
                case.id, "note", detail={"event": GROUP_SETTLED_EVENT, "lead": lead.id}
            )
            if self.dry_run:
                self.say(f"  case {case.id}: would settle with {lead.id}, now live")
                continue
            self._send_own(
                subject,
                self._case(case.id),
                GROUP_LIVE_MESSAGE.format(ref=ref),
                purpose=GROUP_PURPOSE,
            )
            self._transition(case.id, DEPLOYED, f"handled together with {lead.id}")

    def _readiness(self, subject: Subject, case: Case) -> Optional[str]:
        """Why ``case`` is ready to start, or None, after a plan line saying why it is not."""
        label = f"  case {case.id} ({case.state})"
        policy = subject.policy
        in_flight = [
            r for r in self.ledger.runs(status=RUNNING) if r.case_id == case.id
        ]
        if in_flight:
            self.say(f"{label}: run {in_flight[0].run_id} is still in flight")
            return None
        if case.defer_until is not None and case.defer_until > self.now:
            self.say(f"{label}: deferred until {case.defer_until.isoformat()}")
            return None
        lead = self._group_lead(case)
        if lead is not None and lead.state != DEPLOYED:
            released = self._ride_released(subject, case, lead)
            if released is None:
                self.say(
                    f"{label}: grouped under {lead.id} ({lead.state}), which carries it"
                )
                return None
            self.say(f"{label}: no longer waits for {lead.id}: {released}")
            if not self.dry_run:
                self._entry(
                    case.id,
                    "note",
                    detail={
                        "event": GROUP_SETTLED_EVENT,
                        "lead": lead.id,
                        "released": released,
                    },
                )
        partners = {case.reporter}
        handover = _last_handover(case)
        if (
            case.state == NEEDS_PARTNER
            and handover is not None
            and last_partner_activity(case, partner_persons=partners) <= handover.at
        ):
            since = (
                "it was adopted" if handover.detail.get("adopted") else "the last run"
            )
            self.say(f"{label}: awaiting the partner's reply since {since}")
            return None
        readiness = compute_readiness(
            case,
            quiet_minutes=policy.readiness.quiet_minutes,
            go_minutes=policy.readiness.go_minutes,
            markers=policy.readiness.markers,
            partner_persons=partners,
            now=self.now,
        )
        if readiness.paused:
            if case.state == PAUSED:
                self.say(f"{label}: paused ({readiness.reason})")
            else:
                self._transition(case.id, PAUSED, readiness.reason)
            return None
        if not readiness.ready:
            countdown = _fmt_age(readiness.countdown.total_seconds())
            self.say(f"{label}: not ready ({readiness.reason}, {countdown} to go)")
            return None
        return readiness.reason

    def _consider(
        self,
        subject: Subject,
        case: Case,
        why_ready: str,
        *,
        also: Sequence[Case] = (),
    ) -> None:
        """Start ``case``, ready for ``why_ready``, if it passes every other check."""
        label = f"  case {case.id} ({case.state})"
        budget = subject.policy.budget
        passed = [f"ready ({why_ready})"]

        # An automatic processor hold is probed with preflight, and lifted once it passes
        # again, but only AUTH_PROBE_INTERVAL after it was set: a login that has expired
        # where preflight cannot see it would otherwise cost a failed run every tick.
        processor_hold = self.ledger.get_hold(PROCESSOR_SCOPE)
        auto_processor = (
            _is_auto(processor_hold)
            and processor_hold.set_at is not None
            and self.now - processor_hold.set_at >= AUTH_PROBE_INTERVAL
        )
        scopes = self._scopes(subject, case, processor=not auto_processor)
        hold = blocking_hold(self.ledger, scopes, for_="start")
        if hold is not None:
            self.say(
                f"{label}: held by {hold.scope} ({hold.mode}) {hold.reason}".rstrip()
            )
            return
        passed.append("no hold")

        refusal = self._authorization_refusal(subject, case)
        if refusal is not None:
            if self._issue_is_closed(case, label):
                return
            self._transition(case.id, NEEDS_OWNER, f"cannot start work: {refusal}")
            self._notice(
                NOTICE_START_REFUSED,
                subject=subject.slug,
                case_ids=(case.id,),
                cause=REQUEST_WORK,
            )
            return
        passed.append(f"{case.reporter} may {REQUEST_WORK}")

        today = self.ledger.daily_count(subject.slug, self.now.date())
        if today >= budget.daily_dispatches:
            if case.state == BUDGET:
                self.say(
                    f"{label}: still over the daily cap ({today}/{budget.daily_dispatches})"
                )
            else:
                if self._issue_is_closed(case, label):
                    return
                reason = f"daily cap of {budget.daily_dispatches} dispatches reached"
                self._transition(case.id, BUDGET, reason)
                self._send_own(
                    subject, self._case(case.id), BUDGET_MESSAGE, purpose=BUDGET_PURPOSE
                )
            self._notify_daily_cap(subject, case, count=today)
            return
        running = sum(
            1 for r in self.ledger.runs(status=RUNNING) if r.subject == subject.slug
        )
        if running >= budget.concurrent:
            self.say(
                f"{label}: ready, but {running} run(s) in flight "
                f"(concurrent cap {budget.concurrent})"
            )
            return
        passed.append(
            f"within budget ({today}/{budget.daily_dispatches} today, "
            f"{running}/{budget.concurrent} running)"
        )
        if self._issue_is_closed(case, label):
            return
        if _github_issue_ref(case) is not None:
            passed.append("issue open")

        checkout = self._workspace(subject)
        if checkout is None:
            self.problem(
                f"{subject.source or subject.slug} names no workspace path, so "
                f"{case.id} has nowhere to run"
            )
            return
        run_id = self._next_run_id(case)
        mode = RESUME if case.session_id else FRESH
        try:
            job = Job(
                run_id=run_id,
                case_id=case.id,
                subject=subject.slug,
                prompt=compose_case_prompt(
                    subject, case, mode, also=also, kind=self._triage_kind(case)
                ),
                cwd=str(checkout.path),
                permission_mode=subject.processor.permission_mode,
                timeout_minutes=budget.timeout_minutes,
                json_schema=OUTCOME_SCHEMA,
                session_id=case.session_id,
            )
        except Exception as error:  # a brief that cannot be read, say
            self._start_failed(
                subject, case, run_id, f"composing the prompt: {_error_text(error)}"
            )
            return

        if (
            self.dry_run
        ):  # preflight runs `claude auth status`: a process, so never here
            if auto_processor:
                self.say(
                    f"{label}: held by {PROCESSOR_SCOPE} (set automatically); preflight "
                    f"skipped (dry run), so the hold is not probed"
                )
                return
            passed.append("preflight skipped (dry run)")
        elif self._preflight_passes(
            subject, case, job, label=label, auto_processor=auto_processor
        ):
            passed.append("preflight ok")
        else:
            return

        conflict = checkout.conflict() or self._lock_conflict(checkout, run_id)
        if conflict is not None:
            self.say(f"{label}: {_WORKSPACE_CONFLICT}: {conflict}")
            self._defer(case.id, defer_for_error(_WORKSPACE_CONFLICT, now=self.now))
            return
        passed.append("workspace free")
        self.say(f"{label}: {', '.join(passed)}")
        self._dispatch(subject, case, job, checkout, mode=mode)

    def _triage_kind(self, case: Case) -> Optional[str]:
        entry = self._triage_entry(case)
        return str(entry.detail.get("kind")) if entry is not None else None

    def _preflight_passes(
        self,
        subject: Subject,
        case: Case,
        job: Job,
        *,
        label: str,
        auto_processor: bool,
    ) -> bool:
        """Whether ``job`` passes preflight, acting on it when it does not. Never in a dry run.

        A preflight that raises is a start that failed. An automatic ``processor`` hold
        being probed stays while preflight fails, and is lifted once it passes, after which
        the other holds are asked again.
        """
        health, failure = self._call("preflight", job)
        if failure is not None:
            self._start_failed(subject, case, job.run_id, failure)
            return False
        if not health.ok:
            if auto_processor:
                self.say(
                    f"{label}: held by {PROCESSOR_SCOPE} (set automatically), and "
                    f"preflight still fails ({health.error})"
                )
            else:
                self._preflight_failed(subject, case, health)
            return False
        if auto_processor:
            for lifted in release_auto_holds(self.ledger, PROCESSOR_SCOPE):
                self._entry(
                    case.id,
                    "hold",
                    detail={"scope": lifted.scope, "released": lifted.set_by},
                )
                self.say(
                    f"  released the hold on {lifted.scope} ({lifted.set_by}): "
                    f"preflight passes again"
                )
            hold = blocking_hold(self.ledger, self._scopes(subject, case), for_="start")
            if hold is not None:
                self.say(f"{label}: held by {hold.scope} ({hold.mode})")
                return False
        return True

    def _issue_is_closed(self, case: Case, label: str) -> bool:
        """Whether ``case`` waits because its GitHub issue is closed, or cannot be read now.

        The issue is read at most once a tick, only for a case about to start or to be told
        something, and, once read closed, at most once per ``closed_recheck_interval`` (see
        :meth:`_read_issue_closed`). A case with no GitHub issue never waits for this.
        """
        if case.id not in self.issue_closed:
            self.issue_closed[case.id] = self._read_issue_closed(case)
        closed = self.issue_closed[case.id]
        if closed is False:
            return False
        if closed is None:
            self.say(f"{label}: its issue could not be read")
            return True
        read_at = self.ledger.get_issue_check(case.id).read_at
        if read_at is None or read_at == self.now:
            self.say(f"{label}: its issue is closed")
        else:
            ago = _fmt_age((self.now - read_at).total_seconds())
            due = read_at + self.closed_recheck_interval - self.now
            self.say(
                f"{label}: its issue is closed (read {ago} ago; read again in "
                f"{_fmt_age(due.total_seconds())})"
            )
        return True

    def _read_issue_closed(self, case: Case) -> Optional[bool]:
        """Whether ``case``'s GitHub issue is closed: True or False, None when it cannot be read now.

        Read with ``correspond.read``, from the opening's ``native["state"]``. A read costs
        the issue and every page of its comments, and correspond's poll reports neither a
        closing nor a reopening, so a case recorded closed counts as closed, unread, until
        ``closed_recheck_interval`` has passed since its last read (kept in the ledger's
        :class:`~liaise.model.IssueCheck`). The case records a closing once, as a ``run``
        entry ``{"closed": True}``, and a reopening as one with ``{"closed": False}``. A read
        that fails is a problem line, and :data:`STATE_READ_FAILURE_LIMIT` of them in a row
        hand the case to the owner (see :meth:`_state_read_failed`).
        """
        ref = _github_issue_ref(case)
        if ref is None:
            return False
        check = self.ledger.get_issue_check(case.id)
        if (
            _issue_seen_closed(case) is True
            and check.read_at is not None
            and self.now - check.read_at < self.closed_recheck_interval
        ):
            return True
        try:
            messages = correspond.read(ref, registry=self.registry)
        except Exception as error:  # a channel that fails: the next tick reads it again
            self._state_read_failed(case, ref, check, error)
            return None
        self.ledger.save_issue_check(case.id, IssueCheck(read_at=self.now))
        opening = next(
            (
                message
                for message in messages
                if message.id.startswith(OPENING_ID_PREFIX)
            ),
            None,
        )
        closed = opening is not None and opening.native.get("state") == CLOSED_STATE
        seen = _issue_seen_closed(self._case(case.id))
        if closed and seen is not True:
            detail = {"event": RUN_ISSUE_CLOSED, "closed": True}
            self._entry(case.id, "run", detail=detail)
            self.say(
                f"  case {case.id}: {ref} is closed, so the case is neither started nor "
                f"nudged until it reopens"
            )
        elif not closed and seen is True:
            detail = {"event": RUN_ISSUE_REOPENED, "closed": False}
            self._entry(case.id, "run", detail=detail)
            self.say(f"  case {case.id}: {ref} was reopened")
        return closed

    def _state_read_failed(
        self, case: Case, ref: str, check: IssueCheck, error: Exception
    ) -> None:
        """Count a failed read of ``case``'s issue state, and hand the case to the owner at the limit.

        Only a read that failed for good counts: a correspond ``ChannelError`` of a kind in
        :data:`PERMANENT_READ_ERRORS`. Any other failure, such as a network that is down, a
        login that expired or an exception, is a problem line, and leaves the count as it
        was. Past :data:`STATE_READ_FAILURE_LIMIT` failures in a row, the case goes to
        ``needs-owner``, its count starts again, and the owner is told once, of the kind of
        failure only: its message stays in the transition's reason, on the case.
        """
        why = _error_text(error)
        if not (
            isinstance(error, ChannelError) and error.kind in PERMANENT_READ_ERRORS
        ):
            self.problem(
                f"{case.id}: reading {ref} failed: {why}; the case waits for the next tick"
            )
            return
        failures = check.failures + 1
        if failures < STATE_READ_FAILURE_LIMIT:
            self.ledger.save_issue_check(case.id, replace(check, failures=failures))
            self.problem(
                f"{case.id}: reading {ref} failed ({failures} in a row): {why}; the case "
                f"waits for the next tick"
            )
            return
        self.ledger.save_issue_check(case.id, replace(check, failures=0))
        self.problem(
            f"{case.id}: reading {ref} failed {failures} times in a row: {why}; the case "
            f"goes to the owner"
        )
        self._transition(
            case.id,
            NEEDS_OWNER,
            f"its issue {ref} could not be read {failures} times in a row; the last "
            f"read: {why}",
        )
        self._notice(
            NOTICE_ISSUE_UNREADABLE,
            subject=case.subject,
            case_ids=(case.id,),
            cause=error.kind,
        )

    def _notify_daily_cap(self, subject: Subject, case: Case, *, count: int) -> None:
        """Tell the operator the daily cap holds ``subject``'s work back: once a day (0.0.x M-8).

        The ledger keeps the day the operator was told, so a second capped case that day
        adds no notification, and the first one the next day does.
        """
        day = self.now.date()
        if self.ledger.daily_cap_notified(subject.slug, day):
            return
        self.ledger.mark_daily_cap_notified(subject.slug, day, at=self.now)
        cap = subject.policy.budget.daily_dispatches
        self._notice(
            NOTICE_DAILY_CAP,
            subject=subject.slug,
            case_ids=(case.id,),
            cause=f"{count} of {cap} dispatches today",
            priority=DAILY_CAP_PRIORITY,
        )

    def _authorization_refusal(self, subject: Subject, case: Case) -> Optional[str]:
        """Why the reporter may not have work started, or None when they may."""
        role = subject.policy.roles.get(case.reporter)
        if REQUEST_WORK not in subject.permissions_for(role):
            return f"{case.reporter}'s role ({role or 'none'}) does not grant {REQUEST_WORK}"
        grade = _latest_grade(case, case.reporter)
        if grade is None:
            return f"{case.reporter} has no message on the case to grade"
        if not subject.accepts(REQUEST_WORK, grade):
            return (
                f"the grade of {case.reporter}'s latest message ({grade}) is not "
                f"accepted for {REQUEST_WORK}"
            )
        return None

    def _next_run_id(self, case: Case) -> str:
        """``<case id>-r<n>-<suffix>``: the case's n-th start, and a fresh uuid4's first hex digits.

        The suffix keeps a run id from ever naming an earlier run's directory, even where the
        ledger's count of the case's starts was lost (see :data:`RUN_ID_SUFFIX_DIGITS`).
        """

        def run_id(number: int) -> str:
            return f"{case.id}-r{number}-{uuid4().hex[:RUN_ID_SUFFIX_DIGITS]}"

        number = len(_run_starts(case)) + 1
        candidate = run_id(number)
        while self.ledger.get_run(candidate) is not None:  # a start the entries lost
            number += 1
            candidate = run_id(number)
        return candidate

    def _lock_conflict(self, checkout: SharedCheckout, run_id: str) -> Optional[str]:
        holder = checkout.holder()
        if (
            holder is None
            or holder.get("run_id") == run_id
            or holder.get("run_id") in self.released
            or not pid_is_alive(holder.get("pid"))
        ):
            return None
        return f"the checkout is locked by run {holder.get('run_id')}"

    def _preflight_failed(self, subject: Subject, case: Case, health: Any) -> None:
        label = f"  case {case.id} ({case.state})"
        if health.error is None:
            self.say(f"{label}: preflight not ok")
            if health.defer_until is not None:
                self._defer(case.id, health.defer_until)
            return
        why = f" ({health.detail})" if health.detail else ""
        self.say(f"{label}: preflight: {health.error}{why}")
        defer = health.defer_until
        if defer is None and health.error in ERROR_ACTIONS:
            defer = defer_for_error(health.error, now=self.now)
        told = False
        if health.detail is not None:
            self._note_preflight(case, health)
        action = ERROR_ACTIONS.get(health.error)
        waits = action is not None and action.state is None and not action.auto_hold
        if (
            health.detail is not None and waits
        ):  # not an error of this one case, nor a hold
            day = self.now.date()
            told = self.ledger.preflight_notified(health.error, day)
            if not told:  # once a day, over all the cases that wait
                self.ledger.mark_preflight_notified(health.error, day, at=self.now)
        self._apply_error(
            subject,
            case.id,
            health.error,
            source="preflight",
            defer=defer,
            notify_operator=not told,
        )

    def _note_preflight(self, case: Case, health: Any) -> None:
        """Note on the case what preflight says there is to do, unless its last such note says it."""
        said = (
            entry.text
            for entry in reversed(self._case(case.id).entries)
            if entry.kind == "note" and entry.detail.get("event") == PREFLIGHT_FAILED
        )
        if next(said, None) != health.detail:
            self._entry(
                case.id,
                "note",
                text=health.detail,
                detail={"event": PREFLIGHT_FAILED, "error": health.error},
            )

    def _start_failed(
        self, subject: Subject, case: Case, run_id: str, why: str
    ) -> None:
        self.problem(f"{case.id} did not start: {why}")
        self._entry(
            case.id,
            "run",
            detail={"event": RUN_START_FAILED, "run_id": run_id, "error": _CRASHED},
            text=why,
        )
        self._apply_error(subject, case.id, _CRASHED, source=f"start of {run_id}")

    def _dispatch(
        self,
        subject: Subject,
        case: Case,
        job: Job,
        checkout: SharedCheckout,
        *,
        mode: str,
    ) -> None:
        if self.dry_run:
            record = RunRecord(
                run_id=job.run_id,
                case_id=case.id,
                subject=subject.slug,
                mode=mode,
                status=RUNNING,
                started_at=self.now,
            )
            self.say(f"  would dispatch {case.id} as run {job.run_id} ({mode})")
        else:
            if not checkout.acquire(run_id=job.run_id, pid=os.getpid(), now=self.now):
                self.say(
                    f"  case {case.id}: {_WORKSPACE_CONFLICT}: the checkout is locked"
                )
                self._defer(case.id, defer_for_error(_WORKSPACE_CONFLICT, now=self.now))
                return
            if job.session_id:
                record, failure = self._call("resume", job.session_id, job)
            else:
                record, failure = self._call("start", job)
            if failure is None and not isinstance(record, RunRecord):
                failure = f"processor returned {type(record).__name__}, not a RunRecord"
            if failure is not None:
                checkout.release(run_id=job.run_id)
                self._start_failed(subject, case, job.run_id, failure)
                return
            if record.pid:
                checkout.acquire(run_id=job.run_id, pid=record.pid, now=self.now)
            self.say(f"  dispatched {case.id} as run {job.run_id} ({mode})")
        day = self.now.date().isoformat()
        self.ledger.save_run(replace(record, status=RUNNING, started_at=self.now))
        self._entry(
            case.id,
            "run",
            detail={
                "event": RUN_STARTED,
                "run_id": job.run_id,
                "mode": mode,
                "day": day,
            },
        )
        if case.defer_until is not None:
            self._save(replace(self._case(case.id), defer_until=None))
        self._transition(case.id, WORKING, f"dispatched run {job.run_id} ({mode})")
        self.ledger.increment_daily(subject.slug, day)
        self.dispatched.append(job.run_id)

    # ---- 4. review ----

    def review_all(self) -> None:
        for slug in self.slugs:
            try:
                self.review.run(slug)
            except Exception as error:  # one subject's failure is not the tick's
                self.problem(f"reviewing {slug} failed: {_error_text(error)}")

    # ---- 5. nudge ----

    def nudge_all(self) -> None:
        for slug in self.slugs:
            subject = self.subjects[slug]
            quiet = timedelta(days=subject.policy.deployed_nudge_days)
            deployed = sorted(
                self.ledger.cases(subject=slug, state=DEPLOYED), key=lambda c: c.id
            )
            for case in deployed:
                try:
                    self._nudge(subject, case, quiet=quiet)
                except Exception as error:  # one case's failure is not the tick's
                    self.problem(f"nudging {case.id} failed: {_error_text(error)}")

    def _nudge(self, subject: Subject, case: Case, *, quiet: timedelta) -> None:
        since_deployed = _entered_state_at(case, DEPLOYED)
        if any(
            entry.kind == "gate"
            and entry.detail.get("nudged")
            and entry.at >= since_deployed
            for entry in case.entries
        ):
            return
        activity = last_partner_activity(case, partner_persons={case.reporter})
        since = max(activity, since_deployed)
        if self.now - since < quiet:
            return
        if _issue_seen_closed(case) or self._issue_is_closed(
            case, f"  nudge {case.id}"
        ):
            return  # a closed case is never nudged
        self.say(f"nudge {case.id}: deployed, and quiet since {since.isoformat()}")
        self._send_own(subject, case, NUDGE_MESSAGE, purpose=NUDGE_PURPOSE)
        self._entry(case.id, "gate", detail={"purpose": NUDGE_PURPOSE, "nudged": True})

    # ---- 6. labels ----

    def project(self) -> None:
        """Show each case's state on its GitHub issues, as their one state label.

        The targets are the cases this tick changed, and every other case of the subjects
        ticked whose labels are not the ones last projected, such as a case the operator
        moved with ``liaise case set-state`` between ticks, or one whose subject has just
        turned on waiting labels. A projection is recorded on the case as a ``projection``
        entry holding the state and its waiting label, its error too when it failed, so a
        failed one is not retried until the case changes.
        """

        def projected(case: Case) -> Optional[tuple[Any, Any]]:
            projections = [e for e in case.entries if e.kind == "projection"]
            if not projections:
                return None
            detail = projections[-1].detail
            return detail.get("state"), detail.get("waiting")

        def labels_of(case: Case) -> tuple[str, Optional[str]]:
            return case.state, waiting_label(case, self.subjects[case.subject])

        def recorded(case: Case, **detail: Any) -> dict[str, Any]:
            waiting = waiting_label(case, self.subjects[case.subject])
            return {
                "state": case.state,
                **({"waiting": waiting} if waiting else {}),
                **detail,
            }

        touched = [self.ledger.get_case(case_id) for case_id in list(self.touched)]
        drifted = [
            case
            for slug in self.slugs
            for case in sorted(self.ledger.cases(subject=slug), key=lambda c: c.id)
            if case.id not in self.touched and projected(case) != labels_of(case)
        ]
        targets = [
            case
            for case in (*touched, *drifted)
            if case is not None
            and case.subject
            in self.slugs  # an inactive subject's issues keep their labels
            and _github_issue_ref(case) is not None
        ]
        self.say(f"labels: {len(targets)} case(s)")
        for case in targets:
            before = projected(case)
            try:
                lines = project_labels(
                    case,
                    self.subjects[case.subject],
                    labeler=self.labeler,
                    dry_run=self.dry_run,
                    stale=[before[1]] if before and before[1] else [],
                )
            except Exception as error:  # a GitHubError, usually: labels never set up
                why = _error_text(error)
                self.ledger.append(
                    case.id,
                    LedgerEntry(
                        at=self.now,
                        kind="projection",
                        actor=TICK_ACTOR,
                        detail=recorded(case, error=why),
                    ),
                )
                self.problem(f"labelling {case.id} {case.state} failed: {why}")
                continue
            self.lines += [f"  {line}" for line in lines]
            if projected(case) != labels_of(case):
                entry = LedgerEntry(
                    at=self.now,
                    kind="projection",
                    actor=TICK_ACTOR,
                    detail=recorded(case),
                )
                self.ledger.append(case.id, entry)
