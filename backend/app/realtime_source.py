"""Serialize runtime generation changes with the in-memory quote commit."""

from threading import RLock

# Take this after preference or provider locks. Never call into a provider while
# holding it: publication only reads the opaque generation, not the call lease.
realtime_lock = RLock()
