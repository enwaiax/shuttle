"""Shuttle — Secure SSH gateway for AI assistants."""

import warnings

# Suppress upstream asyncssh import-time DSA deprecation warnings under
# cryptography>=51 (asyncssh still references dsa.DSA*Key in type annotations).
warnings.filterwarnings(
    "ignore",
    message=r"DSA is deprecated",
    category=UserWarning,
    module=r"^asyncssh\.",
)

__version__ = "0.3.1"
