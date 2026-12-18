"""Aerohive gatekeeper: the machine between Home Assistant and the network equipment.

It holds every device password, keeps the device sessions, and passes on only the reads and the
kinds of change that its configuration allows for each device (deny by default). Home Assistant
gets a token, never a device password.
"""

__version__ = "0.1.0"
