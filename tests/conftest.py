"""Shared test configuration."""

import os

# Isolated deterministic test-only Fernet key; never used in production.
os.environ["GFJPROXY_KEYRING_ENCRYPTION_KEYS"] = (
    "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA="
)
