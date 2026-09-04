#!/usr/bin/env python3
"""Executable entry point. The client lives in the catchfree package.

`./catchfree.py`, `python3 -m catchfree` and the catchfree.pyz zipapp are the
same program.
"""

import sys

from catchfree.cli import main

if __name__ == "__main__":
    sys.exit(main())
