"""Count public model run starts per source IP over the preceding 24 hours."""
import hashlib
import hmac
import ipaddress
import math
import secrets
import time


class PublicDemoIPQuota:
    def __init__(self, max_starts: int, *, clock=time.time):
        if type(max_starts) is not int or max_starts < 1:
            raise ValueError("The rolling 24-hour allowance must be a positive integer")
        self.max_starts = max_starts
        self.clock = clock

    def reserve(self, connection, peer):
        """Called inside Store's write transaction, after idempotency and before inserting the run."""
        if not isinstance(peer, str) or "%" in peer:
            return "daily_limiter_unavailable"
        try:
            address = ipaddress.ip_address(peer)
        except ValueError:
            return "daily_limiter_unavailable"
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if address.is_unspecified or address.is_multicast:
            return "daily_limiter_unavailable"
        now = self.clock()
        if type(now) not in (int, float) or not math.isfinite(now) or now < 0:
            return "daily_limiter_unavailable"

        # A start exactly 24 hours ago has left the rolling window. The time index also
        # removes abandoned IP buckets at the next check, without an expiry job.
        connection.execute("DELETE FROM curated_ip_starts WHERE started_at <= ?", (now - 86400,))
        row = connection.execute("SELECT secret FROM curated_ip_key WHERE singleton = 1").fetchone()
        if row is None:
            if connection.execute("SELECT 1 FROM curated_ip_starts LIMIT 1").fetchone():
                return "daily_limiter_unavailable"
            secret = secrets.token_bytes(32)
            connection.execute("INSERT INTO curated_ip_key(singleton, secret) VALUES (1, ?)", (secret,))
        else:
            secret = row[0]
        ip_hash = hmac.digest(secret, address.packed, hashlib.sha256)
        starts = connection.execute("SELECT COUNT(*) FROM curated_ip_starts WHERE ip_hash = ?",
                                    (ip_hash,)).fetchone()[0]
        if starts >= self.max_starts:
            return "daily_ip_limit"
        connection.execute("INSERT INTO curated_ip_starts(ip_hash, started_at) VALUES (?, ?)",
                           (ip_hash, now))
        return None
