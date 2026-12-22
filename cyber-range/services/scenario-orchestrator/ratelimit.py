"""The request limiter shared by every route module (SECURITY #7).

It caps how fast one client can burn worker slots and cloud quota, by remote
address. Tests disable it with RATE_LIMIT_ENABLED=false.
"""
import os

from slowapi import Limiter
from slowapi.util import get_remote_address

limiter = Limiter(
    key_func=get_remote_address,
    enabled=os.getenv("RATE_LIMIT_ENABLED", "true").lower() == "true",
)
# Exec and HTTP run in an agent loop: more frequent than deploy and destroy.
RATE_LIMIT_EXEC = os.getenv("RATE_LIMIT_EXEC", "120/minute")
