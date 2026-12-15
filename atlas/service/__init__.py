"""Local ATLAS service boundaries.

The package intentionally keeps imports lazy.  The runtime composition root
uses the configuration and ownership modules during import, while the daemon
itself imports the runtime; eager re-exports here would create a circular
dependency.
"""

__all__ = ["claims", "commands", "config", "daemon", "ownership", "shutdown"]
