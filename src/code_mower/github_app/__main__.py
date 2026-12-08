"""Module entrypoint for ``python -m code_mower.github_app``."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
