"""The integration's output parsers (pure Python), shared with the Home Assistant integration.

On the netmon machine the installer copies parsers.py into ``aerohive_core``; in the repository
(tests) it's read from the integration itself.
"""

from __future__ import annotations

try:  # the netmon machine
    from aerohive_core import parsers  # type: ignore[import-not-found]
except ImportError:  # the repository
    import importlib.util
    import sys
    from pathlib import Path

    _path = Path(__file__).resolve().parents[2] / "custom_components" / "aerohive_local" / "parsers.py"
    _spec = importlib.util.spec_from_file_location("netmon_aerohive_parsers", _path)
    assert _spec and _spec.loader
    parsers = importlib.util.module_from_spec(_spec)
    sys.modules[_spec.name] = parsers
    _spec.loader.exec_module(parsers)

__all__ = ["parsers"]
