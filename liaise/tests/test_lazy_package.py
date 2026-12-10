"""``import liaise.detect`` loads the detectors only, and the public names are unchanged (#79)."""

import subprocess
import sys


def _run(code: str) -> None:
    subprocess.run([sys.executable, "-c", code], check=True)


def test_importing_detect_loads_no_channel_stack():
    _run(
        "import sys; from liaise.detect import scan\n"
        "assert not {'correspond', 'liaise.gate', 'liaise.tick'} & set(sys.modules)"
    )


def test_every_public_name_resolves_in_a_fresh_interpreter():
    _run(
        "import liaise\n"
        "assert all(getattr(liaise, n) is not None for n in liaise.__all__)\n"
        "assert liaise.tick.run_once is liaise.run_once"
    )


def test_a_name_that_is_also_its_module_s_stays_the_function():
    for first in ("import liaise.intake, liaise.notify", "from liaise import tick"):
        _run(
            first + "\n"
            "import liaise\n"
            "assert callable(liaise.intake) and callable(liaise.notify)"
        )
