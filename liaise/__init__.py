"""liaise: the loop between a non-technical partner and a coding agent, over conversations.

A subject (``subjects/<slug>.toml``, :func:`load_subjects`) binds conversations, such as
GitHub issues or a web inbox, and says who may ask for what. Each tick (:func:`run_once`)
takes in what arrived as cases in the :class:`Ledger`, starts ready cases as detached
processor runs, and carries out their outcomes through the outbound gate
(:func:`run_gate`). ``liaise run --once --dry-run`` prints one tick's plan and changes
nothing.

Names are imported on first use, so ``import liaise.detect`` (the outbound detectors, and
:func:`~liaise.detect.scan`) does not load the channel stack.
"""

import sys
from importlib import import_module
from importlib.util import find_spec
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from liaise.access import (
        authorize,
        resolve_person,
    )
    from liaise.config import (
        ConfigError,
        GlobalConfig,
        load_global_config,
    )
    from liaise.detect import (
        scan,
    )
    from liaise.gate import (
        DFLT_OUTBOUND_FILTERS,
        GateContext,
        GateDecision,
        Outbound,
        outbound_policy,
        run_gate,
    )
    from liaise.github import (
        FakeGitHub,
        GhCli,
        GitHub,
        GitHubError,
        Pull,
    )
    from liaise.holds import (
        hold,
        unhold,
    )
    from liaise.intake import (
        IntakeReport,
        intake,
    )
    from liaise.ledger import (
        Ledger,
        default_ledger_store,
    )
    from liaise.migrate import (
        migrate_config,
    )
    from liaise.model import (
        Approval,
        Case,
        Health,
        Hold,
        LedgerEntry,
        Outcome,
        RunRecord,
        RunResult,
    )
    from liaise.notify import (
        notify,
    )
    from liaise.outcomes import (
        OUTCOME_SCHEMA,
        parse_outcomes,
        plan_outcomes,
    )
    from liaise.policy import (
        Provenance,
        Verdict,
        evaluate,
    )
    from liaise.processor import (
        ClaudeHeadless,
        EchoProcessor,
        Job,
        Processor,
    )
    from liaise.review import (
        REVIEW_SCHEMA,
        Review,
        ReviewPolicy,
    )
    from liaise.subjects import (
        Subject,
        load_subjects,
    )
    from liaise.tick import (
        TickReport,
        run_once,
        status_lines,
    )

#: Which module each public name lives in.
_NAMES_OF = {
    "liaise.access": "authorize resolve_person",
    "liaise.config": "ConfigError GlobalConfig load_global_config",
    "liaise.detect": "scan",
    "liaise.gate": "DFLT_OUTBOUND_FILTERS GateContext GateDecision Outbound outbound_policy run_gate",
    "liaise.github": "FakeGitHub GhCli GitHub GitHubError Pull",
    "liaise.holds": "hold unhold",
    "liaise.intake": "IntakeReport intake",
    "liaise.ledger": "Ledger default_ledger_store",
    "liaise.migrate": "migrate_config",
    "liaise.model": "Approval Case Health Hold LedgerEntry Outcome RunRecord RunResult",
    "liaise.notify": "notify",
    "liaise.outcomes": "OUTCOME_SCHEMA parse_outcomes plan_outcomes",
    "liaise.policy": "Provenance Verdict evaluate",
    "liaise.processor": "ClaudeHeadless EchoProcessor Job Processor",
    "liaise.review": "REVIEW_SCHEMA Review ReviewPolicy",
    "liaise.subjects": "Subject load_subjects",
    "liaise.tick": "TickReport run_once status_lines",
}
_EXPORTS = {
    name: module for module, names in _NAMES_OF.items() for name in names.split()
}

__all__ = [
    "Approval",
    "Case",
    "ClaudeHeadless",
    "ConfigError",
    "DFLT_OUTBOUND_FILTERS",
    "EchoProcessor",
    "FakeGitHub",
    "GateContext",
    "GateDecision",
    "GhCli",
    "GitHub",
    "GitHubError",
    "GlobalConfig",
    "Health",
    "Hold",
    "IntakeReport",
    "Job",
    "Ledger",
    "LedgerEntry",
    "OUTCOME_SCHEMA",
    "Outbound",
    "Outcome",
    "Processor",
    "Provenance",
    "Pull",
    "REVIEW_SCHEMA",
    "Review",
    "ReviewPolicy",
    "RunRecord",
    "RunResult",
    "Subject",
    "TickReport",
    "Verdict",
    "authorize",
    "default_ledger_store",
    "evaluate",
    "hold",
    "intake",
    "load_global_config",
    "load_subjects",
    "migrate_config",
    "notify",
    "outbound_policy",
    "parse_outcomes",
    "plan_outcomes",
    "resolve_person",
    "run_gate",
    "run_once",
    "scan",
    "status_lines",
    "unhold",
]


class _Package(ModuleType):
    def __setattr__(self, name, value):
        # Importing a submodule binds it on the package. Where a public name is also its
        # module's name (``intake``, ``notify``), the name stays the function.
        if isinstance(value, ModuleType) and _EXPORTS.get(name) == value.__name__:
            value = getattr(value, name)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _Package


def __getattr__(name: str):
    if name in _EXPORTS:
        value = getattr(import_module(_EXPORTS[name]), name)
    elif not name.startswith("__") and find_spec(f"{__name__}.{name}"):
        value = import_module(
            f"{__name__}.{name}"
        )  # ``liaise.tick`` after ``import liaise``
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    setattr(sys.modules[__name__], name, value)
    return value


def __dir__():
    return sorted({*globals(), *__all__})
