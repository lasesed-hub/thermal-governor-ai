"""Allow ``python3 -m thermal_governor``."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
