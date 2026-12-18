"""Aerohive gatekeeper: the machine between Home Assistant and the network equipment.

It holds every device password, keeps the device sessions, and passes on only the reads and the
kinds of change that its configuration allows for each device (deny by default). Home Assistant
never gets a device password, can't change the gatekeeper's rules, and can't approve what
the owner wants to approve himself.
"""

__version__ = "0.2.0"
