"""Pozwala uruchomić skaner jako: python -m omniscanner"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())