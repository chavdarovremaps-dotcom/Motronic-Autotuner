"""Bosch MED9.1 tuner: ``python -m motronic_autotuner.apps.med91`` or the ``motronic-med91`` script."""

from __future__ import annotations

import sys


def main() -> int:
    from ..families.bosch_med91 import BOSCH_MED91
    from ..gui.app import run

    return run(BOSCH_MED91)


if __name__ == "__main__":
    sys.exit(main())
