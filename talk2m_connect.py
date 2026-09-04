#!/usr/bin/env python3
"""Compatibility entry point. The client lives in the talk2m package now.

Kept because scripts and docs refer to ./talk2m_connect.py; `python3 -m talk2m`
and the talk2m.pyz zipapp are the same program.
"""

import sys

from talk2m.cli import main

if __name__ == "__main__":
    sys.exit(main())
