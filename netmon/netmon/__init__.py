"""netmon: the UPS and network monitoring dashboard.

Runs on a small VM next to the gatekeeper. It reads the UPS through Network UPS Tools (NUT, on the
same VM), pings the machines you list, reads switch and access point ports through the gatekeeper
(read only), and OPNsense's interfaces with a read-only API key, and serves one dashboard page.

Standard library only, so the service needs nothing but Python 3.11+.
"""

__version__ = "0.1.0"
