"""Logging configuration shared by the RE1R Archipelago client.

Archipelago's Kivy GameManager already routes the ``Client`` logger to its
standard log tab. This module configures that logger without adding another
handler, which would risk duplicate log lines in the GUI.
"""

import logging


def setup_logging():
    """Return the Archipelago GUI-compatible client logger.

    Existing print() calls are intentionally left unchanged for now. As
    individual modules are migrated, they can use this logger without needing
    to change the logging configuration again.
    """
    logger = logging.getLogger("Client")
    logger.setLevel(logging.INFO)
    logger.propagate = True
    logger.disabled = False
    return logger
