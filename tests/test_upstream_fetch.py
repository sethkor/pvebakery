"""What pvebakery accepts from an upstream it fetches from (pvebakery.upstream, and integrity's security indexes): how
much, over what, and which errors are an outage. urllib's own handlers answer from a table of pages, so its redirects
and errors are the real ones; nothing leaves the machine."""
import http.client
import io
import lzma
import os
import unittest
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from unittest import mock

import bakery
from bakery import pk

URL = "https://mirror.example.com/index"


class Web(unittest.TestCase):
    """self.pages: url → (code, headers, body); self.opened: the urls asked for."""

    def setUp(self):
        self.pages, self.opened = {}, []
        for handler, method in ((urllib.request.HTTPSHandler, "https_open"), (urllib.request.HTTPHandler, "http_open")):
            p = mock.patch.object(handler, method, lambda h, req: self.answer(req))
            p.start()
            self.addCleanup(p.stop)

    def answer(self, req):
        url = req.full_url
        self.opened.append(url)
        code, headers, body = self.pages[url]
        msg = Message()
        for k, v in headers.items():
            msg[k] = v
        r = urllib.response.addinfourl(io.BytesIO(body), msg, url, code)
        r.msg = "answer"
        return r

    def page(self, url, body, **headers):
        self.pages[url] = (200, headers, body)

    def redirect(self, url, to):
        self.pages[url] = (302, {"Location": to}, b"")


class Redirects(Web):
    def test_https_never_goes_on_over_http(self):
        """The last hop back on https doesn't help: whoever answered the http one chose it."""
        plain, back = "http://mirror.example.com/index", "https://elsewhere.example.com/index"
        self.page(back, b"theirs")
        self.redirect(URL, plain)
        for what, answer in (("served there", lambda: self.page(plain, b"theirs")),
                             ("redirected on", lambda: self.redirect(plain, back))):
            answer()
            self.opened.clear()
            with self.subTest(what=what), self.assertRaisesRegex(urllib.error.HTTPError, "redirect"):
                pk.fetch_raw(URL)
            self.assertEqual(self.opened, [URL])

    def test_a_security_index_doesnt_either(self):
        (url,) = pk.SECURITY["debian-security"].urls
        self.redirect(url, "http://mirror.example.com/Packages.xz")
        self.page("http://mirror.example.com/Packages.xz", lzma.compress(b"Package: a\nVersion: 1\n"))
        with self.assertRaisesRegex(urllib.error.HTTPError, "redirect"):
            pk.security_index("debian-security")

    def test_https_to_https_is_followed(self):
        self.redirect(URL, "https://elsewhere.example.com/index")
        self.page("https://elsewhere.example.com/index", b"moved")
        self.assertEqual(pk.fetch_raw(URL), b"moved")


class Sizes(Web):
    def limit(self, module, name, value):
        p = mock.patch.object(pk.module(module), name, value, create=True)
        p.start()
        self.addCleanup(p.stop)

    def test_a_response_over_the_limit_is_refused(self):
        self.limit("upstream", "FETCH_MAX", 100)
        self.page(URL, b"x" * 100)
        self.assertEqual(len(pk.fetch_raw(URL)), 100)
        self.page(URL, b"x" * 101)
        with self.assertRaisesRegex(ValueError, "over 100 bytes"):
            pk.fetch_raw(URL)

    def test_so_is_a_security_index(self):
        self.limit("upstream", "FETCH_MAX", 100)
        (url,) = pk.SECURITY["debian-security"].urls
        self.page(url, os.urandom(101))
        with self.assertRaisesRegex(ValueError, "over 100 bytes"):
            pk.security_index("debian-security")

    def test_an_index_that_decompresses_past_the_limit_is_refused(self):
        self.limit("integrity", "PACKAGES_MAX", 1000)
        with self.assertRaisesRegex(ValueError, "over 1000 bytes decompressed"):
            pk.deb_index(lzma.compress(b"Package: a\nVersion: 1\n" + b"\n" * 1000), "debian-security")
        self.assertEqual(pk.deb_index(lzma.compress(b"Package: a\nVersion: 1\n"), "debian-security"), {"a": "1"})

    def test_only_one_whole_xz_stream(self):
        """Never part of an index read as all of it."""
        data = lzma.compress(b"Package: a\nVersion: 1\n" * 50)
        for bad, why in ((data[:-20], "cut short"), (data + data, "data after"), (b"not xz", "not a whole xz stream")):
            with self.subTest(why=why), self.assertRaisesRegex(ValueError, why):
                pk.deb_index(bad, "debian-security")

    def test_a_response_cut_short_is_an_outage(self):
        """http.client says nothing of it for a read() with a size."""
        self.page(URL, b"x" * 10, **{"Content-Length": "100"})
        with self.assertRaisesRegex(ConnectionError, "cut short: 10 of 100 bytes") as e:
            pk.fetch_raw(URL)
        self.assertTrue(pk.transient(e.exception))
        for whole in ("10", "", "ten"):
            self.page(URL, b"x" * 10, **{"Content-Length": whole})
            self.assertEqual(pk.fetch_raw(URL), b"x" * 10, whole)
        chunked = mock.MagicMock()
        chunked.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b"xx")
        with mock.patch.object(pk.module("upstream"), "open_stream", return_value=chunked), \
                self.assertRaisesRegex(ConnectionError, "cut short"):
            pk.fetch_raw(URL)


class Parsing(unittest.TestCase):
    @staticmethod
    def packages(*versions):
        return "".join(f"Package: tool\nVersion: {v}\n\n" for v in versions)

    def test_apt_versions_are_in_dpkgs_order(self):
        for versions, newest in ((("2.0", "2.0~rc1"), "2.0"), (("2.0-1", "1:1.0-1"), "1:1.0-1"),
                                 (("1.0", "1.0+b1"), "1.0+b1"), (("2.1.99-1", "2.1.292-1"), "2.1.292-1")):
            for order in (versions, versions[::-1]):
                with self.subTest(order=order):
                    self.assertEqual(pk.parse_apt_version(self.packages(*order), "tool"), newest)

    def test_an_apt_version_dpkg_wouldnt_take_is_skipped(self):
        self.assertEqual(pk.parse_apt_version(self.packages("1.0-1", "9_9"), "tool"), "1.0-1")
        with self.assertRaisesRegex(ValueError, "tool"):
            pk.parse_apt_version(self.packages("9_9"), "tool")

    def test_a_template_row_with_no_version_is_skipped(self):
        row = {"package": "debian-13-standard", "sha512sum": "d" * 128,
               "template": "debian-13-standard_13.6-1_amd64.tar.zst"}
        self.assertEqual(pk.parse_pve_template([row, dict(row, version="13.6-1")], row["package"])["version"], "13.6-1")
        for rows in ([row], [dict(row, version=None)], [dict(row, version="")]):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "no version"):
                pk.parse_pve_template(rows, row["package"])

    def test_a_carriage_return_in_a_checksummed_name(self):
        """sha256sum writes a carriage return in a name as backslash-r, a line that starts with a backslash."""
        digest = b"a" * 64
        for line, name in ((b"\\" + digest + rb"  /etc/a\rb", "/etc/a\rb"),
                           (b"\\" + digest + rb"  /etc/a\nb", "/etc/a\nb"),
                           (b"\\" + digest + rb"  /etc/a\\rb", r"/etc/a\rb"),
                           (digest + rb"  /etc/arb", "/etc/arb")):
            with self.subTest(line=line):
                self.assertEqual(pk.sum_name(line), name)


class SourcesHook(unittest.TestCase):
    def fixture(self, **env):
        with mock.patch.dict(os.environ, env):
            return bakery.load("sources_hook").module("config").SOURCES_FIXTURE

    def test_the_sources_file_needs_the_test_flag_too(self):
        """A stray $PVEBAKERY_SOURCES on a node would name versions and digests with no signature checked."""
        self.assertIsNone(self.fixture(PVEBAKERY_SOURCES="/x.json"))
        self.assertIsNone(self.fixture(PVEBAKERY_SOURCES="/x.json", PVEBAKERY_TESTING="0"))
        self.assertEqual(self.fixture(PVEBAKERY_SOURCES="/x.json", PVEBAKERY_TESTING="1"), "/x.json")


if __name__ == "__main__":
    unittest.main()
