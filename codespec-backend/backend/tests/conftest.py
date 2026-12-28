"""Test environment defaults so unit tests run independently of local .env settings."""

import os

# Local test runs do not require production secrets unless a test explicitly sets DEBUG=False.
os.environ.setdefault("DEBUG", "true")
