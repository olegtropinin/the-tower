"""Country of an IP address from the DB-IP "IP to Country Lite" CSV. Standard library only.

The CSV rows are `start,end,cc` for IPv4 and IPv6, sorted by start. At load, adjacent
ranges of the same country are merged and kept in sorted arrays; a lookup is one bisect.
IP geolocation by DB-IP (https://db-ip.com), CC BY 4.0.
"""

import array
import bisect
import gzip
import ipaddress
import socket
from typing import Optional

UNKNOWN = "ZZ"


class _Table:
    """Sorted, non-overlapping ranges of one address family."""

    def __init__(self, starts, ends):
        self.starts = starts
        self.ends = ends
        self.cc = bytearray()  # two ASCII bytes per range

    def append(self, start, end, cc):
        if self.starts and start <= self.ends[-1]:
            raise ValueError(f"ranges are not sorted or overlap at {start}")
        if self.starts and start == self.ends[-1] + 1 and self.cc[-2:] == cc:
            self.ends[-1] = end  # merge with the previous range: same country, adjacent
            return
        self.starts.append(start)
        self.ends.append(end)
        self.cc += cc

    def find(self, n) -> Optional[str]:
        i = bisect.bisect_right(self.starts, n) - 1
        if i < 0 or n > self.ends[i]:
            return None
        cc = self.cc[2 * i:2 * i + 2].decode()
        return None if cc == UNKNOWN else cc

    def __len__(self):
        return len(self.starts)


class GeoIP:
    def __init__(self):
        # IPv4 fits in 32 bits: compact unsigned arrays. IPv6 needs 128 bits: Python ints.
        self.v4 = _Table(array.array("I"), array.array("I"))
        self.v6 = _Table([], [])
        self.loaded = False

    @classmethod
    def load(cls, path) -> "GeoIP":
        geo = cls()
        with open(path, "rb") as raw:
            gzipped = raw.read(2) == b"\x1f\x8b"
        opener = gzip.open if gzipped else open
        with opener(path, "rt", encoding="ascii", newline="") as f:
            for line_no, line in enumerate(f, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    start, end, cc = (part.strip().strip('"') for part in line.split(","))
                    if len(cc) != 2:
                        raise ValueError(f"country code {cc!r}")
                    if ":" in start:
                        geo.v6.append(_v6(start), _v6(end), cc.upper().encode())
                    else:
                        geo.v4.append(_v4(start), _v4(end), cc.upper().encode())
                except (ValueError, OSError) as e:
                    raise ValueError(f"{path}:{line_no}: {e}") from None
        geo.loaded = len(geo.v4) + len(geo.v6) > 0
        return geo

    def country(self, address) -> Optional[str]:
        """ISO 3166-1 alpha-2 code, or None for unknown, private, loopback or invalid."""
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return None
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global:
            return None
        return (self.v4 if ip.version == 4 else self.v6).find(int(ip))


def _v4(text):
    return int.from_bytes(socket.inet_pton(socket.AF_INET, text), "big")


def _v6(text):
    return int.from_bytes(socket.inet_pton(socket.AF_INET6, text), "big")
