"""The suite reads no settings of the machine it runs on, and reaches no GitHub."""

import os
import subprocess
from pathlib import Path

from correspond import settings


def test_the_config_files_a_send_reads_are_the_tests_own(tmp_path_factory):
    base = tmp_path_factory.getbasetemp().resolve()
    named = [settings.config_path(), os.environ["PUBCHECK_CONFIG"], os.environ["PUBLIC_TEXT_GUARD_STATE_DIR"]]
    for path in named:
        assert os.path.realpath(path).startswith(str(base))
    assert settings.load_config() == {}


def test_home_is_a_temporary_folder_and_gh_cannot_act(tmp_path_factory):
    assert Path.home().resolve().is_relative_to(tmp_path_factory.getbasetemp().resolve())
    assert not os.environ.get("GH_TOKEN")
    if os.name != "nt":
        done = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
        assert done.returncode != 0 and "no gh under test" in done.stderr


def test_the_default_paths_computed_at_import_are_not_this_machines():
    import tempfile

    from liaise import config, schedule

    for path in (config.DFLT_CONFIG_ROOT, schedule.DFLT_LAUNCHD_LOG_DIR, schedule.DFLT_SYSTEMD_DIR):
        assert path.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
        assert "liaise-test-home-" in str(path)
