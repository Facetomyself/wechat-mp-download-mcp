from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from wechatdownload.chromium import cache_urls, chromium_profiles, cookie_header, copy_shared, history_urls, page_opened_for_biz
from wechatdownload.models import Credential
from wechatdownload.session import (
    credential_plausible,
    credentials_from_urls,
    credentials_in_text,
    inspect_session_sources,
    rank_credentials,
    scan_credentials,
)


BIZ = "MzcwNjI5NTQzNw=="
OTHER = "MzkxMzMxMjM0Ng=="


class RankTests(unittest.TestCase):
    def test_prefers_matching_biz_and_long_key(self) -> None:
        short = Credential(uin="1", key="short", pass_ticket="", source="bin", biz=BIZ)
        other = Credential(uin="1", key="k" * 64, pass_ticket="t", source="cache", biz=OTHER)
        good = Credential(uin="2", key="k" * 64, pass_ticket="t", source="cache", biz=BIZ, mtime=9)
        ranked = rank_credentials([short, other, good], BIZ)
        self.assertEqual(ranked[0].uin, "2")
        self.assertEqual(ranked[0].biz, BIZ)

    def test_rejects_javascript_false_positives(self) -> None:
        junk = "https://mp.weixin.qq.com/s?uin=t.uinLength>4?xD(e,n)&key=function(e,t){var n=0}&pass_ticket=1"
        self.assertEqual(credentials_in_text(junk), [])
        bad = Credential(uin="t.uinLength>4", key="short", pass_ticket="", biz=BIZ)
        self.assertFalse(credential_plausible(bad))


class ChromiumSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.profile = self.root / "radium" / "web" / "profiles" / "multitab_test"
        self.profile.mkdir(parents=True)
        (self.profile / "Network").mkdir()
        (self.profile / "Cache" / "Cache_Data").mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_history(self, urls: list[str]) -> None:
        path = self.profile / "History"
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, last_visit_time INTEGER)")
        for index, url in enumerate(urls, start=1):
            con.execute("INSERT INTO urls VALUES (?, ?, ?)", (index, url, 1000 + index))
        con.commit()
        con.close()

    def test_history_urls_and_page_opened(self) -> None:
        home = f"https://mp.weixin.qq.com/mp/profile_ext?action=home&__biz={BIZ}&scene=124"
        article = "https://mp.weixin.qq.com/s/7QfKvcOze8SzZl1Sve7_rQ"
        self._write_history([article, home])
        urls = history_urls(self.profile)
        self.assertIn(home, urls)
        self.assertTrue(page_opened_for_biz(urls, BIZ))
        self.assertFalse(page_opened_for_biz(urls, OTHER))

    def test_cache_urls_keep_full_key(self) -> None:
        key = "a" * 256
        url = (
            f"https://mp.weixin.qq.com/s?__biz={BIZ}&uin=11112222&key={key}&pass_ticket=ticketvalue"
        )
        (self.profile / "Cache" / "Cache_Data" / "data_1").write_bytes(b"\x00" + url.encode("ascii") + b"\x00")
        found = cache_urls(self.profile)
        self.assertEqual(found, [url])
        creds = credentials_from_urls(found, source="cache")
        self.assertEqual(creds[0].key, key)
        self.assertEqual(creds[0].biz, BIZ)

    def test_cookie_header_reads_wal(self) -> None:
        path = self.profile / "Network" / "Cookies"
        writer = sqlite3.connect(path)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB)")
        writer.commit()
        writer.execute(
            "INSERT INTO cookies VALUES (?, ?, ?, ?)",
            ("mp.weixin.qq.com", "slave_sid", "from-wal", b""),
        )
        writer.commit()
        try:
            self.assertTrue((Path(str(path) + "-wal")).exists())
            header = cookie_header(self.profile)
            self.assertEqual(header, "slave_sid=from-wal")
        finally:
            writer.close()

    def test_copy_shared_falls_back_to_vss(self) -> None:
        from unittest.mock import patch

        from wechatdownload.chromium import CookieReadError, copy_shared

        src = self.profile / "locked.bin"
        src.write_bytes(b"live")
        dest = self.profile / "out.bin"

        def vss(_src, dst):
            dst.write_bytes(b"from-vss")

        with patch.object(type(src), "read_bytes", side_effect=PermissionError("x")):
            with patch("wechatdownload.chromium._win_shared_copy", side_effect=CookieReadError("locked")):
                with patch("wechatdownload.chromium._vss_copy_impl", side_effect=vss):
                    copy_shared(src, dest)
        self.assertEqual(dest.read_bytes(), b"from-vss")

    def test_plaintext_cookies(self) -> None:
        path = self.profile / "Network" / "Cookies"
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB)")
        con.execute(
            "INSERT INTO cookies VALUES (?, ?, ?, ?)",
            ("mp.weixin.qq.com", "slave_sid", "sid-value", b""),
        )
        con.execute(
            "INSERT INTO cookies VALUES (?, ?, ?, ?)",
            ("example.com", "other", "nope", b""),
        )
        con.commit()
        con.close()
        header = cookie_header(self.profile)
        self.assertEqual(header, "slave_sid=sid-value")

    def test_v10_cookie_strips_host_hash(self) -> None:
        import hashlib

        from wechatdownload.chromium import _cookie_value

        host = "mp.weixin.qq.com"
        prefix = hashlib.sha256(host.encode("utf-8")).digest()
        self.assertEqual(_cookie_value(prefix + b"1234567890", host), "1234567890")
        self.assertEqual(_cookie_value(b"plain-sid", host), "plain-sid")
        self.assertEqual(_cookie_value(prefix + "\u046c".encode("utf-8"), host), "")

    def test_inspect_reads_profile(self) -> None:
        home = f"https://mp.weixin.qq.com/mp/profile_ext?action=home&__biz={BIZ}&scene=124"
        article = f"https://mp.weixin.qq.com/s?__biz={BIZ}&uin=11112222&key={'b' * 64}&pass_ticket=tt"
        self._write_history([home])
        (self.profile / "Cache" / "Cache_Data" / "data_2").write_bytes(article.encode("ascii"))
        path = self.profile / "Network" / "Cookies"
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB)")
        con.execute("INSERT INTO cookies VALUES ('mp.weixin.qq.com', 'wxuin', '1', X'')")
        con.commit()
        con.close()
        snapshot = inspect_session_sources(BIZ, [self.root])
        self.assertTrue(snapshot.page_opened)
        self.assertEqual(snapshot.cookie_status, "ok")
        self.assertTrue(snapshot.cookie.startswith("wxuin="))
        self.assertEqual(snapshot.credentials[0].biz, BIZ)
        self.assertEqual(len(snapshot.credentials[0].key), 64)
        self.assertIn(self.profile, chromium_profiles([self.root]))

    def test_scan_skips_sqlite_history_binary(self) -> None:
        garbage = "https://mp.weixin.qq.com/s?uin=1&key=truncated"
        (self.profile / "History").write_bytes(garbage.encode("ascii") + b"\x00junk")
        found = scan_credentials([self.root], limit=20)
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
