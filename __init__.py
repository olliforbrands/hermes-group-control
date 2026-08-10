"""Hermes group-control plugin entrypoint."""

try:
    from .group_control import register
except ImportError:
    # Loaded as a plain directory rather than a package (pytest, tooling).
    from group_control import register

__all__ = ["register"]
