"""Aerohive gatekeeper: the machine between Home Assistant and the network equipment.

It holds every device password, keeps the device sessions, and passes on only the reads and the
kinds of change that its configuration allows for each device (deny by default). Home Assistant
never gets a device password, can't change the gatekeeper's rules, and can't approve what the
owner wants to approve himself.

The parts:

* ``config``: the owner's settings (config.toml, secrets.toml), checked when loaded
* ``policy``: which commands pass, by device kind, mode and kind of change
* ``engine``: the one path every request takes: rules, approval, limits, log and alert, then the device
* ``limits``, ``approvals``, ``alerts``, ``audit``: the steps of that path
* ``api``: Home Assistant's API and the read-only diagnostics page
* ``__main__``: the commands the owner runs over SSH
"""

__version__ = "0.3.0"
