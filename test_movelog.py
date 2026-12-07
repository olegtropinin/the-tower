"""Specification of the move-log identity rules and the GeoIP loader.

Run: python3 -m unittest test_movelog. The GeoIP tests use a tiny fixture CSV; one test
also checks the real DB-IP file when it is present under data/ (it is never required).
"""

import gzip
import os
import tempfile
import unittest
from pathlib import Path

import geoip
import movelog

FIXTURE = """\
0.0.0.0,0.255.255.255,ZZ
81.2.69.0,81.2.69.127,GB
81.2.69.128,81.2.69.255,GB
95.59.0.0,95.59.255.255,KZ
2a00:1450::,2a00:1450:ffff:ffff:ffff:ffff:ffff:ffff,DE
"""
REAL_FILES = sorted(Path(__file__).resolve().parent.glob("data/dbip-country-lite-*.csv*"))


def write_fixture(directory, text=FIXTURE, gz=False):
    path = os.path.join(directory, "geo.csv.gz" if gz else "geo.csv")
    with (gzip.open(path, "wt") if gz else open(path, "w")) as f:
        f.write(text)
    return path


class GeoIPLookup(unittest.TestCase):
    """Prevents: wrong flags on the public feed, and a crash on odd addresses."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.geo = geoip.GeoIP.load(write_fixture(cls.tmp.name))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_ipv4_and_ipv6_addresses_resolve_to_their_country(self):
        self.assertEqual(self.geo.country("81.2.69.160"), "GB")
        self.assertEqual(self.geo.country("95.59.1.2"), "KZ")
        self.assertEqual(self.geo.country("2a00:1450:4001::1"), "DE")

    def test_adjacent_ranges_of_one_country_are_merged(self):
        self.assertEqual((len(self.geo.v4), len(self.geo.v6)), (3, 1))
        self.assertEqual(self.geo.country("81.2.69.1"), "GB")

    def test_unknown_private_loopback_invalid_and_gaps_are_none(self):
        for address in ("0.1.2.3", "10.0.0.1", "192.168.1.1", "127.0.0.1", "::1", "fe80::1",
                        "8.8.8.8", "not an ip", "", "2001:db8::1"):
            self.assertIsNone(self.geo.country(address), address)

    def test_ipv4_mapped_ipv6_is_looked_up_as_ipv4(self):
        self.assertEqual(self.geo.country("::ffff:81.2.69.160"), "GB")

    def test_gzip_and_plain_files_load_the_same(self):
        gz = geoip.GeoIP.load(write_fixture(self.tmp.name, gz=True))
        self.assertEqual((gz.loaded, gz.country("95.59.1.2")), (True, "KZ"))

    def test_an_unsorted_or_malformed_file_is_refused_not_half_loaded(self):
        for text in ("95.59.0.0,95.59.255.255,KZ\n81.2.69.0,81.2.69.255,GB\n", "1.2.3.4,nonsense,GB\n"):
            with self.assertRaises(ValueError):
                geoip.GeoIP.load(write_fixture(self.tmp.name, text))

    def test_an_empty_geoip_knows_nothing_and_says_so(self):
        self.assertEqual((geoip.GeoIP().loaded, geoip.GeoIP().country("81.2.69.160")), (False, None))


@unittest.skipUnless(REAL_FILES, "real DB-IP file not downloaded into data/")
class RealDbIpFile(unittest.TestCase):
    """Optional: the real file parses and agrees with what DB-IP says about well-known resolvers."""

    def test_well_known_addresses(self):
        geo = geoip.GeoIP.load(REAL_FILES[-1])
        # values observed in dbip-country-lite-2026-12, not assumed
        self.assertEqual(geo.country("8.8.8.8"), "US")
        self.assertEqual(geo.country("9.9.9.9"), "US")
        self.assertEqual(geo.country("1.1.1.1"), "AU")
        self.assertEqual(geo.country("::ffff:8.8.8.8"), "US")
        self.assertIsNone(geo.country("192.168.0.1"))
        self.assertGreater(len(geo.v6), 100_000)


class ClientNames(unittest.TestCase):
    """Prevents: a hostile User-Agent or clientInfo injecting markup or junk into the public feed."""

    def test_user_agents_become_short_product_tokens(self):
        cases = {
            "curl/8.7.1": "curl/8.7",
            "python-requests/2.31.0": "python-requests/2.31",
            "Wget": "Wget",
            "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36": "Chrome",
            "Mozilla/5.0 (Macintosh) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Safari/605.1.15": "Safari",
            "Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/131.0 Safari/537.36 Edg/131.0": "Edge",
            "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0": "Firefox",
            "Mozilla/5.0 (compatible; SomeBot)": "Browser",
            "": None,
            None: None,
        }
        for user_agent, token in cases.items():
            self.assertEqual(movelog.client_from_user_agent(user_agent), token, user_agent)

    def test_control_characters_markup_and_non_ascii_are_removed(self):
        self.assertEqual(movelog.sanitize("evil\x00\x1b[31m<script>alert(1)</script>‮é"),
                         "evil[31mscriptalert(1)/script")
        self.assertEqual(movelog.client_from_user_agent("<img src=x onerror=alert(1)>/1.0"), "img")

    def test_a_10_kb_value_is_cut_to_40_characters(self):
        self.assertEqual(movelog.sanitize("A" * 10_000), "A" * 40)
        self.assertEqual(len(movelog.client_from_user_agent("x" * 10_000 + "/1.0")), 40)

    def test_nothing_printable_left_means_no_client(self):
        self.assertIsNone(movelog.sanitize("\x00\x01<>&"))
        self.assertIsNone(movelog.client_from_client_info({"name": 42}))

    def test_mcp_client_info_becomes_name_slash_version(self):
        self.assertEqual(movelog.client_from_client_info({"name": "claude-code", "version": "2.0.1"}),
                         "claude-code/2.0.1")
        self.assertEqual(movelog.client_from_client_info({"name": "cursor"}), "cursor")

    def test_session_id_carries_the_client_and_is_visible_ascii(self):
        session_id = movelog.new_session_id("claude-code/2.0.1")
        self.assertRegex(session_id, r"^[\x21-\x7e]+$")
        self.assertEqual(movelog.client_from_session_id(session_id), "claude-code/2.0.1")
        self.assertNotEqual(session_id, movelog.new_session_id("claude-code/2.0.1"), "ids must be unique")

    def test_forged_or_garbage_session_ids_give_a_sanitised_client_or_none(self):
        import base64
        forged = "x." + base64.urlsafe_b64encode(b"<b>\x07evil" + b"z" * 500).decode()
        self.assertEqual(movelog.client_from_session_id(forged), ("bevil" + "z" * 35))
        for garbage in ("no-dot", "x.!!!", "x.é", None):
            self.assertIsNone(movelog.client_from_session_id(garbage), garbage)


class PageArgs(unittest.TestCase):

    def test_defaults_and_valid_values(self):
        self.assertEqual(movelog.parse_page_args(), (None, 50))
        self.assertEqual(movelog.parse_page_args("10", "200"), (10, 200))
        self.assertEqual(movelog.parse_page_args(10, 1), (10, 1))

    def test_invalid_values_are_refused_with_a_reason(self):
        cases = [((None, "0"), "\"limit\" must be a positive integer."),
                 ((None, "201"), "\"limit\" must be between 1 and 200."),
                 (("x", None), "\"before\" must be a positive integer."),
                 (("²", None), "\"before\" must be a positive integer."),
                 ((True, None), "\"before\" must be a positive integer.")]
        for args, message in cases:
            with self.assertRaises(ValueError) as ctx:
                movelog.parse_page_args(*args)
            self.assertEqual(str(ctx.exception), message, args)


if __name__ == "__main__":
    unittest.main()
