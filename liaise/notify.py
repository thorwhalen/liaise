"""Owner notification (A.7): one function sending through a ``notices`` channel, and the one builder of what it says.

`liaise` has no owner-facing UI; an ntfy channel of ``notices`` is the default.
Silent when unconfigured, because a package should not require a notification
service just to run its tests or a first `liaise run --once --dry-run`.

**No case content goes to the notifier.** Anyone who knows an ntfy topic's name can read
it, so :func:`notice_body` is the only builder of a notification's body. It names the
subject, the case, the event and what liaise calls its cause (an error class, a gate
filter, an exit code), and points at ``liaise case show``. It never carries what an agent
wrote (a draft, a reason, a summary), a message, or a command's output: those stay on the
case, where the operator reads them on their own machine. :func:`notice_title` is the only
builder of a title, which goes out with the body: fixed text, the subject's slug and the
case ids, never a person's name or address, an issue's title or a report's subject.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Iterable
from types import MappingProxyType
from typing import Optional

from liaise.config import DFLT_NTFY_TOPIC_ENV
from liaise.errors import ERROR_CLASSES
from liaise.model import require_one_of

#: M-4: this used to be a second, independent definition of the same default
#: env var name as config.py's — the two could drift silently. config.py is
#: the SSOT (it's what a partner/global config resolves against); this module
#: just uses it.
DFLT_TOPIC_ENV = DFLT_NTFY_TOPIC_ENV
DFLT_NTFY_BASE_URL = "https://ntfy.sh"

#: Set in a process that must not send a real push (a test run, a rehearsal): any value.
UNDER_TEST_ENV = "LIAISE_NOTIFY_UNDER_TEST"
#: ``1`` lets :func:`notify` send although it is under test: for a test that has faked
#: its channel (see :func:`notify`'s ``channel``) and checks what goes out.
ALLOW_UNDER_TEST_ENV = "LIAISE_NOTIFY_ALLOW_UNDER_TEST"

#: The events an operator notification is about, as its body names them.
NOTICE_ESCALATION = "escalation"
NOTICE_NO_CHANNEL = "no channel to reach the reporter"
NOTICE_DIVERTED = "message diverted by the gate"
NOTICE_SEND_FAILED = "send failed"
NOTICE_EFFECTS_HELD = "effects held"
NOTICE_DEPLOY_FAILED = "deploy failed"
NOTICE_DELIVERY_FAILED = "delivery raised an exception"
NOTICE_RUN_LOST = "run lost"
NOTICE_RUN_CANCELLED = "run cancelled for a hold"
NOTICE_ERROR = "error"
NOTICE_START_REFUSED = "start refused"
NOTICE_DAILY_CAP = "daily cap reached"
NOTICE_ISSUE_UNREADABLE = "issue state unreadable"
NOTICE_MESSAGE_HELD = "message outside a case held"
NOTICE_SEND_DELAYED = "message held in the outbox"
NOTICE_REVIEW_POSTED = "review posted"
NOTICE_PR_MERGED = "pull request merged"
NOTICE_MERGE_FAILED = "merge failed"
NOTICE_EVENTS = (
    NOTICE_ESCALATION,
    NOTICE_NO_CHANNEL,
    NOTICE_DIVERTED,
    NOTICE_SEND_FAILED,
    NOTICE_EFFECTS_HELD,
    NOTICE_DEPLOY_FAILED,
    NOTICE_DELIVERY_FAILED,
    NOTICE_RUN_LOST,
    NOTICE_RUN_CANCELLED,
    NOTICE_ERROR,
    NOTICE_START_REFUSED,
    NOTICE_DAILY_CAP,
    NOTICE_ISSUE_UNREADABLE,
    NOTICE_MESSAGE_HELD,
    NOTICE_SEND_DELAYED,
    NOTICE_REVIEW_POSTED,
    NOTICE_PR_MERGED,
    NOTICE_MERGE_FAILED,
)
#: Each event's notification title, in :func:`notice_title`'s fields: ``{cases}`` (the case
#: ids, else the subject's slug), ``{subject}`` (the slug) and, for an error alone,
#: ``{error_class}``. Nothing else ever fills a title.
NOTICE_TITLES = MappingProxyType(
    {
        NOTICE_ESCALATION: "{cases} needs you",
        NOTICE_NO_CHANNEL: "no channel to reach the reporter of {cases}",
        NOTICE_DIVERTED: "liaise: a draft for {cases} waits for you",
        NOTICE_SEND_FAILED: "liaise: a message for {cases} was not sent",
        NOTICE_EFFECTS_HELD: "liaise: {cases}'s effects are held",
        NOTICE_DEPLOY_FAILED: "liaise: {cases} landed but did not deploy",
        NOTICE_DELIVERY_FAILED: "liaise: delivering {cases} failed",
        NOTICE_RUN_LOST: "liaise: {cases} run lost",
        NOTICE_RUN_CANCELLED: "liaise: {cases}'s run was cancelled",
        NOTICE_ERROR: "liaise: {cases} {error_class}",
        NOTICE_START_REFUSED: "liaise: {cases} needs you before work starts",
        NOTICE_DAILY_CAP: "liaise: {subject} reached its daily cap",
        NOTICE_ISSUE_UNREADABLE: "liaise: {cases}'s issue cannot be read",
        NOTICE_MESSAGE_HELD: "liaise: a message on {subject} waits for you",
        NOTICE_SEND_DELAYED: "liaise: a message for {cases} is held before it sends",
        NOTICE_REVIEW_POSTED: "liaise: {cases} reviewed",
        NOTICE_PR_MERGED: "liaise: {cases} merged",
        NOTICE_MERGE_FAILED: "liaise: {cases} did not merge",
    }
)
#: Where a notification points the operator for what it leaves out: each case it names,
#: or the status when it names none.
CASE_SHOW_POINTER = "see liaise case show {case_id}"
STATUS_POINTER = "see liaise status"


def notice_title(
    event: str,
    *,
    subject: str,
    case_ids: Iterable[str] = (),
    cause: Optional[str] = None,
) -> str:
    """The title of an operator notification about ``event``: fixed text, the slug, the case ids.

    A title is pushed with its body, and is held to the body's rule and to a narrower one:
    it never names a person or an address, an issue's title or a report's subject, whatever
    the event. It is :data:`NOTICE_TITLES`'s text for ``event``, filled with the case ids,
    or the subject's slug without any. ``cause`` is the one :func:`notice_body` gets: a title
    names it only for :data:`NOTICE_ERROR`, where it must be one of
    :data:`liaise.errors.ERROR_CLASSES`, and ignores it for every other event.

    >>> notice_title(NOTICE_ERROR, subject="example-app", case_ids=["example-app-1"],
    ...     cause="timed_out")
    'liaise: example-app-1 timed_out'

    Raises ``ValueError`` for an event outside :data:`NOTICE_EVENTS`, and for an error whose
    cause is not an error class.
    """
    require_one_of(event, NOTICE_EVENTS, what="notice event")
    cases = ", ".join(dict.fromkeys(case_ids)) or subject
    fields = {"cases": cases, "subject": subject}
    if event == NOTICE_ERROR:
        fields["error_class"] = require_one_of(cause, ERROR_CLASSES, what="error class")
    return NOTICE_TITLES[event].format(**fields)


def notice_body(
    event: str,
    *,
    subject: str,
    case_ids: Iterable[str] = (),
    cause: Optional[str] = None,
) -> str:
    """The body of an operator notification about ``event``: nothing a case holds.

    A line each for the subject's slug, the case ids (a batch deploy has several), the
    event (one of :data:`NOTICE_EVENTS`) and its ``cause`` when there is one, then a
    :data:`CASE_SHOW_POINTER` per case, or :data:`STATUS_POINTER` without one. ``cause`` is
    a name liaise gives the cause: an error class, a gate filter, an exit code, a hold's
    scope kind. Callers never pass text an agent wrote, a message, or a command's output.

    >>> print(notice_body(NOTICE_ERROR, subject="example-app",
    ...     case_ids=["example-app-1"], cause="timed_out"))
    subject: example-app
    case: example-app-1
    event: error
    cause: timed_out
    see liaise case show example-app-1

    Raises ``ValueError`` for an event outside :data:`NOTICE_EVENTS`.
    """
    require_one_of(event, NOTICE_EVENTS, what="notice event")
    ids = list(dict.fromkeys(case_ids))
    lines = [f"subject: {subject}"]
    if ids:
        lines.append(f"case: {', '.join(ids)}")
    lines.append(f"event: {event}")
    if cause:
        lines.append(f"cause: {cause}")
    lines += [CASE_SHOW_POINTER.format(case_id=case_id) for case_id in ids] or [
        STATUS_POINTER
    ]
    return "\n".join(lines)


def under_test() -> bool:
    """Whether this process is a test run: pytest is running a test, or the owner said so.

    >>> import os
    >>> under_test() == bool(os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get(UNDER_TEST_ENV))
    True
    """
    return bool(os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get(UNDER_TEST_ENV))


#: ntfy's priority names (what liaise's callers pass) as notices' urgency names.
URGENCY_OF_PRIORITY = MappingProxyType(
    {
        "min": "min",
        "low": "low",
        "default": "normal",
        "high": "high",
        "urgent": "urgent",
        "max": "urgent",
    }
)


def ntfy_channel(
    *,
    topic_env: str = DFLT_NTFY_TOPIC_ENV,
    base_url: str = DFLT_NTFY_BASE_URL,
    opener=None,
):
    """The ``notices`` ntfy channel for the topic named by ``topic_env``, resolved when sending.

    The one place liaise builds a channel. ``exposure`` stays ``public``: a topic is a shared
    secret, so the body is content-free (see the module docstring), never relied on being private.
    """
    from notices.channels.ntfy import NtfyChannel

    return NtfyChannel(topic=f"env:{topic_env}", server=base_url, opener=opener)


def notify(
    title: str,
    body: str,
    *,
    priority: str = "default",
    topic_env: str = DFLT_NTFY_TOPIC_ENV,
    base_url: str = DFLT_NTFY_BASE_URL,
    channel=None,
) -> bool:
    """Send `body` through a ``notices`` channel (ntfy, to the topic named by `topic_env`).

    Returns whether it actually sent. No-ops (returns False) when `topic_env`
    is unset. Never raises: a notification failure must not take down a run
    that otherwise succeeded. Build `body` with :func:`notice_body`. ``channel`` is any
    ``notices`` channel (a ``RecordingChannel`` in a test); the default is :func:`ntfy_channel`.

    **Under test it does not send** (:func:`under_test`; ``LIAISE_NOTIFY_ALLOW_UNDER_TEST=1``
    overrides it for a test that has injected its channel): a test that forgets to inject one
    must never push a real notification. It returns False, as for an unset topic.
    """
    if not os.environ.get(topic_env):
        return False
    if under_test() and os.environ.get(ALLOW_UNDER_TEST_ENV) != "1":
        return False
    try:
        from notices import Notice

        notice = Notice(
            id=f"liaise-{uuid.uuid4().hex}",  # every notification is its own event
            title=title,
            description=body,
            urgency=URGENCY_OF_PRIORITY.get(priority, "normal"),
            reveal=True,  # liaise's body and title carry no case content (module docstring)
        )
        receipt = (
            channel or ntfy_channel(topic_env=topic_env, base_url=base_url)
        ).send(notice)
        return receipt.status == "sent"
    except Exception:  # never raises; the reason is on the debug log, not in the run
        logging.getLogger(__name__).debug("notification not sent", exc_info=True)
        return False
