#!/usr/bin/env python3
"""thermal-governor-ai — entry point.

Zero-dependency Python 3.9+ CLI that watches CPU/GPU temperatures and, *only
with --apply*, throttles or pauses the AI / render worker processes you name,
then resumes them automatically once the machine has cooled down.

Usage:
    python3 thermal_governor.py status
    python3 thermal_governor.py watch --pid 1234            # dry-run (default)
    python3 thermal_governor.py watch --name 'python*' --apply
    python3 thermal_governor.py simulate --profile cpu-ramp
"""

import os
import sys

# Make the package importable when this file is invoked from another directory.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from thermal_governor.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
