"""Opt-in release worker; the existing src.main entrypoint is unchanged."""

from crawler_common.harvest.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
