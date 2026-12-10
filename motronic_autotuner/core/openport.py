"""Reader for the CSV of the OpenPort RAM logger (openport-obd-logger, MED9 and ME7 RAM logging).

One header row of RAM names with the unit in brackets (``nmot_w [1/min]``,
``dwkrz[0] [Grad KW]``; a name without a unit stands alone), the elapsed time
in seconds as ``time_s``, then numbers. The units go to ``df.attrs["units"]``
under the bare names, so the hooks that read them (ml_w in kg/h) work as on
the other loggers, and the channel names on the profile tab are the RAM names.
"""

from __future__ import annotations

import re
from pathlib import Path

import pandas as pd

from .logs import read_logger_csv

_NAME_UNIT = re.compile(r"^(.*\S)\s+\[([^\[\]]*)\]$")
TIME_COLUMN = "time_s"


def split_name_unit(header: str) -> tuple[str, str]:
    """``"nmot_w [1/min]"`` -> ``("nmot_w", "1/min")``; ``"dwkrz[0] [Grad KW]"`` -> ``("dwkrz[0]", "Grad KW")``;
    a header without a bracketed unit after a space comes back as it is, with no unit."""
    text = str(header).strip()
    m = _NAME_UNIT.match(text)
    return (m.group(1), m.group(2).strip()) if m else (text, "")


def read_openport_csv(path: str | Path) -> pd.DataFrame:
    df = read_logger_csv(path)
    names, units = [], {}
    for c in df.columns:
        name, unit = split_name_unit(c)
        names.append(name)
        if unit:
            units[name] = unit
    df.columns = names
    if TIME_COLUMN in names:
        units.setdefault(TIME_COLUMN, "s")
    df.attrs["units"] = units
    return df
