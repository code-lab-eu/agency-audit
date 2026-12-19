"""Tests of the systemd units in `systemd/`, which the homelab links from the checkout."""

import configparser
from pathlib import Path

TICK_TIMER = Path(__file__).resolve().parent.parent / "systemd" / "agency-audit-tick.timer"


def _read_unit(path: Path) -> configparser.ConfigParser:
    """Read a systemd unit file: INI sections of `Key=value` lines, `#` comments.

    Keys keep their case (`OnCalendar`, not `oncalendar`). A repeated key raises
    `DuplicateOptionError`: systemd adds every `OnCalendar=` line as one more
    trigger, which a single value per key cannot represent.
    """
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read_string(path.read_text())
    return parser


class TestTickTimer:
    """The schedule of `agency-audit tick`."""

    def test_on_calendar_interval(self):
        timer = _read_unit(TICK_TIMER)["Timer"]
        assert timer["OnCalendar"] == "*-*-* 03:00:00"
        assert timer["RandomizedDelaySec"] == "1h"

    def test_persistent(self):
        assert _read_unit(TICK_TIMER)["Timer"]["Persistent"] == "true"
