from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from wechatdownload.app import App, ensure_mp_url
from wechatdownload.models import Credential
from wechatdownload.server import AGENT_NAMES, FULL_NAMES, build_server
from wechatdownload.session import SessionSnapshot
from wechatdownload.urls import KEY_EXPIRED_TEXT


def compact(obj: object) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def history_page(title: str, url: str, next_offset: int, can_continue: int) -> str:
    message = {
        "comm_msg_info": {"datetime": 1700000000, "type": 49, "id": 1},
        "app_msg_ext_info": {
            "title": title,
            "content_url": url,
            "copyright_stat": 1,
            "copyright_type": 1,
        },
    }
    return compact(
        {
            "ret": 0,
            "errmsg": "ok",
            "can_msg_continue": can_continue,
            "general_msg_list": compact({"list": [message]}),
            "next_offset": next_offset,
        }
    )


class Scripted:
    def __init__(self) -> None:
        self.pages: dict[int, str] = {}
        self.articles: dict[str, str] = {}
        self.album: dict[str, str] = {}
        self.cookie = ""
        self.require_cookie = False
        self.seen_cookies: list[str] = []

    def get_text(self, url: str, user_agent: str | None = None) -> str:
        if "action=home" in url:
            if "key=bad" in url:
                return KEY_EXPIRED_TEXT
            return "公众号首页"
        if "action=getmsg" in url:
            self.seen_cookies.append(self.cookie)
            if "key=bad" in url:
                return KEY_EXPIRED_TEXT
            if self.require_cookie and not self.cookie:
                return '{"base_resp":{"ret":-3,"errmsg":"no session","cookie_count":0},"ret":-3,"errmsg":"no session"}'
            offset = int(parse_qs(urlparse(url).query)["offset"][0])
            if offset in self.pages:
                return self.pages[offset]
            return history_page("probe", ARTICLE, 0, 0)
        if url in self.articles:
            return self.articles[url]
        for needle, body in self.album.items():
            if needle in url:
                return body
        raise AssertionError(url)


ARTICLE = "https://mp.weixin.qq.com/s?__biz=Abcd1234&mid=5&idx=1&sn=ggg"
HTML = '<html><head><meta property="og:title" content="甲"></head><body><div id="js_content"><p>hi</p></div></body></html>'
SECRET = "secretkey"


class McpAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.transport = Scripted()
        self.app = App(self.root, transport=self.transport, scan=self._scan, inspect=self._inspect)
        self.seen_keys: list[str] = []

    def tearDown(self) -> None:
        for thread in list(self.app._threads.values()):
            thread.join(timeout=5)
        self.tmp.cleanup()

    def _scan(self, roots: list[Path] | None = None) -> list[Credential]:
        return [Credential(uin="11112222", key=SECRET, pass_ticket="ticket", source="mem")]

    def _inspect(self, biz: str, roots: list[Path] | None = None) -> SessionSnapshot:
        return SessionSnapshot(page_opened=True, cookie_status="ok")

    def _import(self, key: str = SECRET) -> dict:
        prepared = self.app.prepare_account("https://mp.weixin.qq.com/s?__biz=Abcd1234&mid=1&idx=1")
        self.assertTrue(prepared["ok"])
        self.assertIn("__biz=Abcd1234", prepared["confirmation_url"])
        return self.app.import_session_url(
            f"https://mp.weixin.qq.com/mp/profile_ext?action=home&__biz=Abcd1234&uin=11112222&key={key}&pass_ticket=ticket&scene=124"
        )

    def test_prepare_rejects_other_hosts_and_hides_secrets(self) -> None:
        rejected = self.app.prepare_account("https://example.com/s?__biz=Abcd1234")
        self.assertFalse(rejected["ok"])
        with self.assertRaises(ValueError):
            ensure_mp_url("https://example.com/a")
        imported = self._import()
        self.assertTrue(imported["ready"])
        self.assertNotIn(SECRET, json.dumps(imported, ensure_ascii=False))
        self.assertEqual(imported["uin_hint"], "…2222")
        captured = self.app.capture_session()
        self.assertTrue(captured["ready"])
        self.assertNotIn(SECRET, json.dumps(captured, ensure_ascii=False))

    def test_restart_reloads_interrupted_job(self) -> None:
        folder = self.root / "jobs" / "abc123"
        folder.mkdir(parents=True)
        done = ["https://mp.weixin.qq.com/s?__biz=Abcd1234&mid=1&idx=1&sn=a"]
        payload = {
            "job_id": "abc123",
            "kind": "album",
            "status": "running",
            "biz": "Abcd1234",
            "resume_offset": None,
            "manifest_path": "",
            "summary": {},
            "error": "",
            "created_at": "2026-10-07T00:00:00",
            "options": {"url": "https://mp.weixin.qq.com/mp/appmsgalbum?__biz=Abcd1234&album_id=9"},
            "done_urls": done,
        }
        (folder / "job.json").write_text(json.dumps(payload), encoding="utf-8")
        restored = App(self.root, transport=self.transport, scan=self._scan, inspect=self._inspect)
        status = restored.job_status("abc123")
        self.assertEqual(status["status"], "failed")
        self.assertIn("resume_job", status["error"])
        self.assertEqual(restored.jobs["abc123"].done_urls, done)

    def test_author_page_does_not_ask_for_a_copied_url(self) -> None:
        prepared = self.app.prepare_account("https://mp.weixin.qq.com/s?__biz=Abcd1234&mid=1&idx=1")
        self.assertIn("文件传输助手", prepared["manual_step"])
        self.assertIn("没有复制链接的按钮", prepared["manual_step"])
        self.assertNotIn("import_session_url", prepared["manual_step"])
        self.app.scan = lambda roots=None: []
        missed = self.app.capture_session()
        self.assertFalse(missed["ok"])
        self.assertNotIn("import_session_url", missed["error"])
        self.assertNotIn("复制出", missed["error"])
        self.assertIn("confirmation_url", missed)
        self.assertIn("Abcd1234", missed["confirmation_url"])

    def test_expired_import_does_not_become_ready(self) -> None:
        self.app.prepare_account("https://mp.weixin.qq.com/s?__biz=Abcd1234&mid=1")
        result = self.app.import_session_url(
            "https://mp.weixin.qq.com/mp/profile_ext?action=home&__biz=Abcd1234&uin=11112222&key=bad&pass_ticket=ticket&x=1"
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "key_expired")
        self.assertFalse(self.app.session_status()["ready"])

    def test_history_job_resumes_after_key_expiry(self) -> None:
        self._import()
        self.transport.pages[0] = KEY_EXPIRED_TEXT
        started = self.app.download_history(max_pages=2, delay_seconds=0, save_pages=False)
        self.assertTrue(started["ok"])
        self.app.wait_job(started["job_id"])
        status = self.app.job_status(started["job_id"])
        self.assertEqual(status["status"], "needs_session")
        self.assertEqual(status["resume_offset"], 0)
        self.transport.pages[0] = history_page("甲", ARTICLE, 10, 0)
        self.transport.articles[ARTICLE] = HTML
        resumed = self.app.resume_job(started["job_id"])
        self.assertIn(resumed["status"], {"queued", "running", "done"})
        self.app.wait_job(started["job_id"])
        done = self.app.job_status(started["job_id"])
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["summary"]["downloaded"], 1)
        self.assertNotIn(SECRET, Path(done["manifest_path"]).read_text(encoding="utf-8"))
        exported = self.app.export_manifest(started["job_id"], "json")
        self.assertTrue(exported["ok"])
        self.assertTrue(Path(exported["path"]).is_file())

    def test_list_download_one_and_diagnose(self) -> None:
        self._import()
        self.transport.pages[0] = history_page("甲", ARTICLE, 10, 0)
        listed = self.app.list_history(max_pages=1)
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["titles"], ["甲"])
        self.transport.articles[ARTICLE] = HTML
        saved = self.app.download_one(ARTICLE)
        self.assertTrue(saved["ok"])
        self.assertTrue(Path(saved["saved_path"]).is_file())

    def test_missing_session_prompts_to_load_page_before_visible_articles(self) -> None:
        link = "https://mp.weixin.qq.com/mp/appmsgalbum?__biz=Abcd1234&album_id=99"
        listed = self.app.list_album(link)
        started = self.app.download_album(link)
        history = self.app.download_history(max_pages=1)
        self.assertFalse(listed["ok"])
        self.assertFalse(started["ok"])
        self.assertFalse(history["ok"])
        self.assertTrue(listed["needs_session"])
        self.assertIn("不要先下载当前页可见的文章", listed["error"])
        self.assertIn("confirmation_url", listed)
        self.assertEqual(self.app.jobs, {})
        self.assertFalse(self.transport.album)

    def test_download_one_public_page_does_not_need_session(self) -> None:
        self.transport.articles[ARTICLE] = HTML
        saved = self.app.download_one(ARTICLE)
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["title"], "甲")
        self.assertTrue(Path(saved["saved_path"]).with_suffix(".md").is_file())
        self.assertFalse(self.app.session_status()["ready"])
        self.assertNotIn(SECRET, json.dumps(saved, ensure_ascii=False))

    def test_download_one_wechat_gate_stays_closed(self) -> None:
        self.transport.articles[ARTICLE] = f"<html><body>{KEY_EXPIRED_TEXT}</body></html>"
        saved = self.app.download_one(ARTICLE)
        self.assertFalse(saved["ok"])
        self.assertEqual(saved["error"], KEY_EXPIRED_TEXT)
        self.assertFalse(list((self.root / "articles").glob("*")))
        body = compact(
            {
                "ret": 0,
                "can_msg_continue": 1,
                "general_msg_list": {
                    "list": [
                        {
                            "comm_msg_info": {"datetime": 1700000000},
                            "app_msg_ext_info": {"title": "对象", "content_url": ARTICLE, "copyright_stat": 1},
                        }
                    ]
                },
                "next_offset": 10,
            }
        )
        diff = self.app.diagnose_page(body=body)
        self.assertTrue(diff["ok"])
        self.assertGreaterEqual(diff["only_fixed_count"], 1)
        outside = self.app.diagnose_page(path=str(Path(self.tmp.name).parent / "outside.json"))
        self.assertFalse(outside["ok"])

    def test_album_list_and_registered_tools(self) -> None:
        self._import()
        link = "https://mp.weixin.qq.com/mp/appmsgalbum?__biz=Abcd1234&album_id=99"
        self.transport.album["homepage"] = f'<html><a href="{link}">合集</a></html>'
        self.transport.album["action=getalbum"] = compact(
            {
                "getalbum_resp": {
                    "continue_flag": 0,
                    "article_list": [{"title": "合集文", "url": ARTICLE, "msgid": "9", "itemidx": "1"}],
                }
            }
        )
        listed = self.app.list_album("https://mp.weixin.qq.com/mp/homepage?__biz=Abcd1234")
        self.assertEqual(listed["titles"], ["合集文"])
        names = {tool.name for tool in build_server(self.app, toolset="full")._tool_manager.list_tools()}
        self.assertEqual(names, set(FULL_NAMES))

    def test_public_album_agent_toolset_and_bounded_excerpt(self) -> None:
        link = "https://mp.weixin.qq.com/mp/appmsgalbum?__biz=Abcd1234&album_id=99"
        self.transport.album["action=getalbum"] = compact(
            {
                "getalbum_resp": {
                    "continue_flag": 0,
                    "article_list": [{"title": "合集文", "url": ARTICLE, "msgid": "9", "itemidx": "1"}],
                }
            }
        )
        blocked = self.app.list_album(link)
        self.assertFalse(blocked["ok"])
        self.assertTrue(blocked["needs_session"])
        self.assertIn("Abcd1234", blocked["confirmation_url"])
        self.assertIn("加载完成", blocked["manual_step"])
        self.assertNotIn("titles", blocked)
        blocked_save = self.app.fetch(link, mode="save")
        self.assertFalse(blocked_save["ok"])
        self.assertNotIn("job_id", blocked_save)
        self.assertEqual(self.app.jobs, {})
        self._import()
        listed = self.app.list_album(link)
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["titles"], ["合集文"])
        self.transport.articles[ARTICLE] = HTML
        started = self.app.download_album(link)
        self.assertTrue(started["ok"])
        self.app.wait_job(started["job_id"])
        done = self.app.job_status(started["job_id"])
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["summary"]["downloaded"], 1)

        info = self.app.fetch(ARTICLE, mode="info")
        self.assertTrue(info["ok"])
        self.assertEqual(info["excerpt"], "hi")
        self.assertNotIn("<", info["excerpt"])
        self.assertNotIn("saved_path", info)
        article_dir = self.root / "articles"
        before = list(article_dir.rglob("*")) if article_dir.exists() else []
        huge = (
            "<html><head><meta property=\"og:title\" content=\"甲\"></head><body>"
            "<script>SECRETTOKEN uin=111 key=abc</script>"
            "<div id=\"js_content\"><p>" + ("字" * 5000) + "</p></div></body></html>"
        )
        self.transport.articles[ARTICLE] = huge
        peeked = self.app.fetch(ARTICLE, mode="info", excerpt_chars=80)
        self.assertLessEqual(len(peeked["excerpt"]), 80)
        self.assertNotIn("SECRETTOKEN", peeked["excerpt"])
        self.assertNotIn("js_content", peeked["excerpt"])
        self.assertNotIn("<", peeked["excerpt"])
        self.assertEqual(list(article_dir.rglob("*")) if article_dir.exists() else [], before)
        saved = self.app.fetch(ARTICLE, mode="save", excerpt_chars=80)
        self.assertTrue(saved["ok"])
        self.assertLessEqual(len(saved["excerpt"]), 80)
        self.assertTrue(Path(saved["saved_path"]).is_file())

        agent_tools = list(build_server(self.app, toolset="agent")._tool_manager.list_tools())
        self.assertEqual({tool.name for tool in agent_tools}, set(AGENT_NAMES))
        described = " ".join(tool.description or "" for tool in agent_tools)
        self.assertLess(len(described), 500)
        diagnose = next(tool for tool in agent_tools if tool.name == "mp_diagnose")
        rejected = diagnose.fn(body="x" * 20_001)
        self.assertFalse(rejected["ok"])

    def test_capture_reports_missing_cookie(self) -> None:
        self.transport.require_cookie = True
        self.app.inspect = lambda biz, roots=None: SessionSnapshot(page_opened=True, cookie_status="missing")
        self.app.prepare_account("https://mp.weixin.qq.com/s?__biz=Abcd1234&mid=1")
        captured = self.app.capture_session()
        self.assertFalse(captured["ok"])
        self.assertEqual(captured["reason"], "missing_cookie")
        self.assertIn("no session", captured["error"])
        self.assertFalse(self.app.session_status()["ready"])
        self.assertNotIn(SECRET, json.dumps(captured, ensure_ascii=False))

    def test_capture_reports_cookies_locked(self) -> None:
        self.transport.require_cookie = True
        self.app.inspect = lambda biz, roots=None: SessionSnapshot(page_opened=True, cookie_status="locked")
        self.app.prepare_account("https://mp.weixin.qq.com/s?__biz=Abcd1234&mid=1")
        captured = self.app.capture_session()
        self.assertFalse(captured["ok"])
        self.assertEqual(captured["reason"], "cookies_locked")
        self.assertIn("不要退出微信", captured["error"])
        self.assertFalse(self.app.session_status()["ready"])

    def test_capture_reports_page_not_opened(self) -> None:
        self.app.scan = lambda roots=None: []
        self.app.inspect = lambda biz, roots=None: SessionSnapshot(page_opened=False, cookie_status="missing")
        self.app.prepare_account("https://mp.weixin.qq.com/s?__biz=Abcd1234&mid=1")
        captured = self.app.capture_session()
        self.assertFalse(captured["ok"])
        self.assertEqual(captured["reason"], "page_not_opened")
        self.assertIn("confirmation_url", captured)
        self.assertNotIn("import_session_url", captured["error"])

    def test_capture_sends_cookie_on_getmsg(self) -> None:
        self.transport.require_cookie = True
        self.app.inspect = lambda biz, roots=None: SessionSnapshot(
            page_opened=True, cookie="wxuin=1; slave_sid=abc", cookie_status="ok"
        )
        self.app.prepare_account("https://mp.weixin.qq.com/s?__biz=Abcd1234&mid=1")
        captured = self.app.capture_session()
        self.assertTrue(captured["ok"])
        self.assertTrue(captured["has_cookie"])
        self.assertNotIn("slave_sid=abc", json.dumps(captured, ensure_ascii=False))
        self.assertIn("wxuin=1; slave_sid=abc", self.transport.seen_cookies)
        self.transport.pages[0] = history_page("甲", ARTICLE, 10, 0)
        listed = self.app.list_history(max_pages=1)
        self.assertTrue(listed["ok"])
        self.assertEqual(self.transport.cookie, "wxuin=1; slave_sid=abc")


if __name__ == "__main__":
    unittest.main()
