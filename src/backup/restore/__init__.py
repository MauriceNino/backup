"""Restoring files. `plan` decides what to restore from where to where, `run` restores into a directory or starts an
in-place restore in a helper container, and `swap` replaces the live data in place. Nothing here knows Docker: stopping
and starting the container is up to the caller.
"""
