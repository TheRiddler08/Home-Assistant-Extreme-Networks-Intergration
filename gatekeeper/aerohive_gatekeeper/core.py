"""The integration's device code that runs without Home Assistant.

On the gatekeeper machine the install script copies these modules into the ``aerohive_core``
package; in the repository (tests) they're read from the integration itself.
"""

from __future__ import annotations

try:  # the gatekeeper machine
    from aerohive_core import client, commands, guard, opnsense, opnsense_setup, parsers  # type: ignore[import-not-found]
except ImportError:  # the repository
    from custom_components.aerohive_local import client, commands, guard, opnsense, opnsense_setup, parsers

__all__ = ["client", "commands", "guard", "opnsense", "opnsense_setup", "parsers"]
