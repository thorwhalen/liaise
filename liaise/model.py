"""The liaise 0.1 data model: cases, ledger entries, outcomes, holds and runs.

Everything :mod:`liaise.ledger` keeps is one of these frozen dataclasses, stored as
the JSON-ready dict its ``to_dict`` returns and read back with ``from_dict``:
datetimes as ISO-8601 strings, tuples as lists, enums (a correspond ``Grade``) as
their values. ``from_dict`` rebuilds each field from its annotation, so a field's
type is written down in one place.

The vocabularies live here too (case states, entry kinds, outcome kinds,
permissions, hold modes), so each has one home: :mod:`liaise.projection` takes its
label names from :data:`CASE_STATES`.

Nothing in this module touches storage, a channel or the clock. The case helpers
are pure and take the time they record as an argument.
"""

from __future__ import annotations

import copy
import types
import typing
from dataclasses import MISSING, dataclass, field, fields, replace
from datetime import datetime
from enum import Enum
from functools import cache
from typing import Any, Mapping, Optional, Self

#: A case's state: the 0.0.x `liaise:` label vocabulary, unchanged and in its
#: order. The design's `delivered` is `deployed` here.
CASE_STATES = (
    "intake",
    "paused",
    "working",
    "needs-partner",
    "needs-owner",
    "deployed",
    "budget",
)
#: The state a new case opens in.
INITIAL_CASE_STATE = CASE_STATES[0]
#: A pull request's review states (:mod:`liaise.review`), a vocabulary of its own: a
#: review case is never ``working`` or ``needs-partner``, and an issue case is never
#: ``pr-approved``. Labelled ``liaise:<state>`` like the case states, and kept apart from
#: them by :func:`liaise.projection.project_labels`.
PR_STATES = (
    "pr-reviewing",
    "pr-approved",
    "pr-changes",
    "pr-declined",
    "pr-merged",
)
#: The state a review case opens in: a review is owed.
INITIAL_PR_STATE = PR_STATES[0]
#: What a :class:`Case` is about: an issue (or a web-inbox report), or a pull request
#: under review. Each kind has its own state vocabulary (:func:`states_for`).
CASE_KINDS = ("issue", "pull")
ISSUE_KIND, PULL_KIND = CASE_KINDS
#: What a :class:`LedgerEntry` records. A ``note`` is a line of the operator's digest,
#: which ``liaise status`` lists; a ``review`` is a pull request's verdict
#: (:mod:`liaise.review`).
ENTRY_KINDS = (
    "message",
    "transition",
    "outcome",
    "gate",
    "run",
    "hold",
    "projection",
    "note",
    "review",
)
#: The closed vocabulary a processor run reports its outcomes in. Validating an
#: :class:`Outcome` (and treating `decline` as `escalate`) is `liaise.outcomes`'s job.
OUTCOME_KINDS = (
    "ask",
    "reply",
    "escalate",
    "propose",
    "deliver",
    "decline",
    "defer",
    "note",
)
#: What a role can grant on a subject (see :mod:`liaise.subjects`).
PERMISSIONS = ("report", "request_work", "approve_candidate")
#: How a :class:`Hold` stops work in its scope.
HOLD_MODES = ("block", "drain", "cancel")
#: Where an :class:`OutboundMessage` stands: held for the operator, sent, or declined.
MESSAGE_STATES = ("held", "sent", "rejected")
MESSAGE_HELD, MESSAGE_SENT, MESSAGE_REJECTED = MESSAGE_STATES


def require_one_of(value: Any, allowed: tuple[str, ...], *, what: str) -> Any:
    """Return ``value`` when it is in ``allowed``; otherwise raise ``ValueError`` listing them.

    >>> require_one_of("paused", CASE_STATES, what="case state")
    'paused'
    """
    if value not in allowed:
        raise ValueError(f"{what} {value!r} is not one of: {', '.join(allowed)}")
    return value


def states_for(kind: str) -> tuple[str, ...]:
    """The state vocabulary of a case of ``kind``: :data:`CASE_STATES` or :data:`PR_STATES`.

    >>> states_for("issue")[0], states_for("pull")[0]
    ('intake', 'pr-reviewing')

    Raises ``ValueError`` for a kind outside :data:`CASE_KINDS`.
    """
    require_one_of(kind, CASE_KINDS, what="case kind")
    return PR_STATES if kind == PULL_KIND else CASE_STATES


def to_jsonable(value: Any) -> Any:
    """``value`` as plain JSON-ready data.

    Datetimes become ISO-8601 strings, enums their values, records their
    ``to_dict()``, tuples lists. Mappings and lists are rebuilt rather than shared,
    so storing the result can never alias the object it came from.
    """
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, _Record):
        return value.to_dict()
    if isinstance(value, Mapping):
        return {key: to_jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    return value


_UNION_TYPES = (typing.Union, types.UnionType)


def _from_jsonable(hint: Any, value: Any) -> Any:
    """``value``, as :func:`to_jsonable` left it, rebuilt as the annotation ``hint`` says."""
    if value is None:
        return None
    origin = typing.get_origin(hint)
    if origin in _UNION_TYPES:  # Optional[X]
        (inner,) = (arg for arg in typing.get_args(hint) if arg is not type(None))
        return _from_jsonable(inner, value)
    if origin is tuple:  # tuple[X, ...]
        item_hint = typing.get_args(hint)[0]
        return tuple(_from_jsonable(item_hint, item) for item in value)
    if hint is datetime:
        return value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if isinstance(hint, type) and issubclass(hint, _Record):
        return value if isinstance(value, hint) else hint.from_dict(value)
    return copy.deepcopy(value)


@cache
def _field_hints(cls: type) -> dict[str, Any]:
    return typing.get_type_hints(cls)


class _Record:
    """``to_dict`` and ``from_dict`` for the frozen dataclasses of this module."""

    def to_dict(self) -> dict[str, Any]:
        """This record as JSON-ready data (see :func:`to_jsonable`)."""
        return {f.name: to_jsonable(getattr(self, f.name)) for f in fields(self)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Self:
        """The record ``data`` describes, as :meth:`to_dict` wrote it.

        Keys the record has no field for are ignored, so a ledger written by a newer
        liaise still reads. A missing required field raises ``ValueError``.
        """
        hints = _field_hints(cls)
        required = [
            f.name
            for f in fields(cls)
            if f.default is MISSING and f.default_factory is MISSING
        ]
        missing = [name for name in required if name not in data]
        if missing:
            raise ValueError(
                f"cannot build a {cls.__name__} without {', '.join(missing)} "
                f"(got the keys: {', '.join(sorted(data)) or 'none'})"
            )
        return cls(
            **{
                f.name: _from_jsonable(hints[f.name], data[f.name])
                for f in fields(cls)
                if f.name in data
            }
        )


@dataclass(frozen=True)
class LedgerEntry(_Record):
    """One thing that happened on a case: appended, never changed.

    ``kind`` is one of :data:`ENTRY_KINDS`. ``actor`` is a person id (for a
    ``message``, the person it is attributed to); ``grade`` and ``permission`` are
    what access was judged on; ``delivery_id`` is the channel event it came from.
    ``detail`` holds whatever else the kind needs, such as a transition's ``from``,
    ``to`` and ``reason``.
    """

    at: datetime
    kind: str
    actor: Optional[str] = None
    grade: Optional[str] = None
    permission: Optional[str] = None
    delivery_id: Optional[str] = None
    text: Optional[str] = None
    detail: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        require_one_of(self.kind, ENTRY_KINDS, what="ledger entry kind")


@dataclass(frozen=True)
class Case(_Record):
    """One piece of work on a subject, from its first message to its delivery.

    ``id`` is ``<subject>-<n>``. ``conversations`` are the encoded refs
    (``github:example/app#12``) whose messages belong to it; ``reporter`` is the
    person who opened it; ``state`` is one of :func:`states_for` its ``kind``, an
    ``issue`` (:data:`CASE_STATES`) unless the case is a pull request under review
    (``pull``, :data:`PR_STATES`; see :mod:`liaise.review`). ``entries`` is the
    append-only history and ``drafts`` the outbound messages diverted to the operator.
    ``outbox`` holds the messages the gate gave ``delay``: each waits, cancellable, until
    its ``release_at``, when the tick judges it again and sends it (liaise #38; see
    :mod:`liaise.outbox`). ``defer_until``, when set, is the earliest time the case may be dispatched again
    (after a quota reset, a rate limit, or a busy workspace).
    """

    id: str
    subject: str
    conversations: tuple[str, ...]
    reporter: str
    state: str
    created_at: datetime
    updated_at: datetime
    session_id: Optional[str] = None
    entries: tuple[LedgerEntry, ...] = ()
    drafts: tuple[Mapping[str, Any], ...] = ()
    outbox: tuple[Mapping[str, Any], ...] = ()
    defer_until: Optional[datetime] = None
    kind: str = ISSUE_KIND

    def __post_init__(self) -> None:
        require_one_of(
            self.state, states_for(self.kind), what=f"{self.kind} case state"
        )

    def with_entry(self, entry: LedgerEntry) -> Case:
        """This case with ``entry`` appended, and ``updated_at`` moved forward to it."""
        return replace(
            self,
            entries=(*self.entries, entry),
            updated_at=max(self.updated_at, entry.at),
        )

    def with_state(
        self,
        state: str,
        *,
        at: datetime,
        actor: Optional[str] = None,
        reason: str = "",
    ) -> Case:
        """This case in ``state``, with a ``transition`` entry recording the change.

        Raises ``ValueError`` for a state outside the vocabulary of the case's kind.
        """
        require_one_of(state, states_for(self.kind), what=f"{self.kind} case state")
        entry = LedgerEntry(
            at=at,
            kind="transition",
            actor=actor,
            detail={"from": self.state, "to": state, "reason": reason},
        )
        return replace(self, state=state).with_entry(entry)


@dataclass(frozen=True)
class Outcome(_Record):
    """One outcome a processor run reports: ``kind`` from :data:`OUTCOME_KINDS`.

    Not validated here: ``liaise.outcomes`` validates a run's outcomes as a whole.
    """

    kind: str
    text: str = ""
    questions: tuple[str, ...] = ()
    reason: str = ""


@dataclass(frozen=True)
class Approval(_Record):
    """The operator's release of a held message, bound to the message and audience they saw.

    ``by`` released it at ``at``. ``payload_hash`` and ``audience_hash`` are the hashes of
    the verdict shown to them (:func:`liaise.policy.payload_hash`,
    :func:`liaise.policy.audience_hash`), and ``verdict_id`` names that verdict.
    ``rules_overridden`` are the rules they released it past, and ``justification`` says
    why, in their words.

    The gate reads it from :attr:`liaise.gate.GateContext.approval` and runs every filter
    again (liaise ADR 0002). The approval settles only a concern whose rule it names, whose
    flow is at most ``approve``, and only while both hashes still match the message and the
    audience computed at send time: a changed text, title, recipient or readership voids it,
    and a ``refuse`` is never settled. An approval without hashes binds to nothing. It is
    recorded with the send.
    """

    by: str
    at: datetime
    payload_hash: Optional[str] = None
    audience_hash: Optional[str] = None
    verdict_id: Optional[str] = None
    justification: str = ""
    rules_overridden: tuple[str, ...] = ()

    def binds(self, payload_hash: str, audience_hash: str) -> bool:
        """Whether this approval was given for the message and audience these hashes name.

        >>> from datetime import datetime, timezone
        >>> at = datetime(2026, 9, 15, tzinfo=timezone.utc)
        >>> Approval(by="operator", at=at, payload_hash="p", audience_hash="a").binds("p", "a")
        True
        >>> Approval(by="operator", at=at).binds("p", "a")  # bound to nothing
        False
        """
        return (
            self.payload_hash is not None
            and self.audience_hash is not None
            and self.payload_hash == payload_hash
            and self.audience_hash == audience_hash
        )


@dataclass(frozen=True)
class OutboundMessage(_Record):
    """A message an agent sent, or asked to send, outside any case (``liaise message send``).

    ``id`` is ``<subject>-m<hex>``. ``recipient`` (a person id), ``ref``, ``purpose``,
    ``title`` and ``text`` are the message, as it was last judged. ``state`` is one of
    :data:`MESSAGE_STATES`, and while it is ``held``, ``reason`` and ``notes`` say why.
    ``entries`` is its append-only history of gate decisions, as a case keeps its own. A
    message has no reporter, no run and no label: it is not a unit of work.
    ``send_key`` is the idempotency key its last send carried, and the next one reuses;
    None until one was tried, when the key is its id (see
    :func:`liaise.release.next_attempt_key` for a new attempt's).
    """

    id: str
    subject: str
    recipient: str
    ref: str
    purpose: str
    text: str
    state: str
    created_at: datetime
    updated_at: datetime
    title: Optional[str] = None
    reason: Optional[str] = None
    notes: tuple[str, ...] = ()
    entries: tuple[LedgerEntry, ...] = ()
    send_key: Optional[str] = None

    def __post_init__(self) -> None:
        require_one_of(self.state, MESSAGE_STATES, what="message state")

    def with_entry(self, entry: LedgerEntry) -> OutboundMessage:
        """This message with ``entry`` appended, and ``updated_at`` moved forward to it."""
        return replace(
            self,
            entries=(*self.entries, entry),
            updated_at=max(self.updated_at, entry.at),
        )


@dataclass(frozen=True)
class Hold(_Record):
    """A stop on work in ``scope`` (``global``, ``subject:<slug>``, ``repo:<o/r>``, ...)."""

    scope: str
    mode: str
    reason: str = ""
    set_by: Optional[str] = None
    set_at: Optional[datetime] = None

    def __post_init__(self) -> None:
        require_one_of(self.mode, HOLD_MODES, what="hold mode")


@dataclass(frozen=True)
class Health(_Record):
    """Whether a processor can take work now, and if not, until when or why.

    ``error`` is one of :data:`liaise.errors.ERROR_CLASSES`; ``detail`` says it in words
    when there is something to do about it (which version is needed).
    """

    ok: bool
    defer_until: Optional[datetime] = None
    error: Optional[str] = None
    detail: Optional[str] = None


@dataclass(frozen=True)
class RunRecord(_Record):
    """A processor run started on a case: how it was started, and where it is now.

    ``cancel_sent_at`` is when the tick first cancelled the run for passing its wall clock:
    the lost-run deadline counts from it (see :mod:`liaise.tick`).
    """

    run_id: str
    case_id: str
    subject: str
    mode: str
    status: str
    started_at: datetime
    pid: Optional[int] = None
    heartbeat_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    session_id: Optional[str] = None
    stream_path: Optional[str] = None
    cancel_sent_at: Optional[datetime] = None


@dataclass(frozen=True)
class RunResult(_Record):
    """What a finished run returned: its outcomes, what it cost, and how it ended.

    ``structured`` is the run's structured output as the processor read it, whatever its
    shape: a case run's is the outcomes (already in ``outcomes``), a review run's is the
    verdict :mod:`liaise.review` parses.
    """

    run_id: str
    outcomes: tuple[Outcome, ...] = ()
    usage: Mapping[str, Any] = field(default_factory=dict)
    cost_usd: Optional[float] = None
    rate_limit: Optional[Mapping[str, Any]] = None
    error: Optional[str] = None
    session_id: Optional[str] = None
    summary: str = ""
    structured: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IssueCheck(_Record):
    """The tick's reads of a case's GitHub issue state: when one last succeeded, and the failures since.

    ``failures`` counts the reads that failed in a row; a read that succeeds sets it back
    to 0. With no read yet, ``read_at`` is None.
    """

    read_at: Optional[datetime] = None
    failures: int = 0
