"""What PyPI refuses in the package's metadata, found before the release is tagged."""

import configparser
import tomllib
from importlib.resources import files
from pathlib import Path


def test_the_description_fits_pypis_summary_limit():
    """PyPI refuses a longer one at the upload (HTTP 400); `twine check` does not look."""
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert len(project["description"]) <= 512


def test_the_packaged_repo_lines_timer_cannot_lose_its_schedule_or_targets():
    """A timer that is missing, empty or edited to another time installs and runs wrong or not at all."""
    text = files("nousergon_lib").joinpath("systemd", "repo-lines.timer").read_text(encoding="utf-8")
    timer = configparser.ConfigParser(interpolation=None)
    timer.read_string(text)
    assert timer["Unit"]["Description"] == "Schedule the repo-lines check"
    assert timer["Timer"]["OnCalendar"] == "*-*-* 09:03:00 UTC"
    assert timer["Timer"]["Persistent"] == "yes"
    assert timer["Timer"]["Unit"] == "lib-monitor@repo-lines.service"
    assert timer["Install"]["WantedBy"] == "timers.target"
