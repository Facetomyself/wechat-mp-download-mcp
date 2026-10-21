from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from wechatdownload.models import Credential

# 4.6 的字符类是 a-zA-z，且不含连字符，密钥会被截断。这里按 URL 安全字符收全。
URL_RE = re.compile(r"https?://[A-Za-z0-9:/?.&=+%_~-]+")
UIN_RE = re.compile(r"uin=(.*?)&")
KEY_RE = re.compile(r"key=(.*?)&")
TICKET_RE = re.compile(r"pass_ticket=([^&]*)")
POC_RE = re.compile(r"poc_token=([^&]*)")
POC_SID_RE = re.compile(r"poc_sid=([^;]+)")

# 常量表只有 skip_dirs 这个名字和「跳过聊天记录、视频、图片文件夹」的说明，
# 没有目录名字符串。下面这组是按这句话做的剪枝，不是逐字节还原。
# 只跳过聊天记录和图片视频目录。cache 里会留下作者页请求，不能跳。
# filestorage 是聊天文件本体，体积大且不是会话来源。
INFERRED_SKIP_DIRS = {
    "msg",
    "message",
    "video",
    "image",
    "img",
    "filestorage",
}
MEDIA_SUFFIXES = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".mp4",
    ".mp3",
    ".silk",
    ".wxgf",
    ".exe",
    ".dll",
    ".pyd",
}
MAX_FILE_BYTES = 4_000_000
SKIP_BINARY_NAMES = {
    "history",
    "favicons",
    "share data",
    "cookies",
    "lock",
    "log",
    "log.old",
    "preferences",
    "history.wxbak",
    "web data",
    "network persistent state",
}
REASON_PAGE_NOT_OPENED = "page_not_opened"
REASON_KEY_EXPIRED = "key_expired"
REASON_MISSING_COOKIE = "missing_cookie"
REASON_COOKIES_LOCKED = "cookies_locked"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_\-%=+/]+$")


@dataclass
class SessionSnapshot:
    page_opened: bool = False
    credentials: list[Credential] = field(default_factory=list)
    cookie: str = ""
    cookie_status: str = "missing"
    history_urls: int = 0
    cache_urls: int = 0
    profiles: int = 0


def default_roots() -> list[Path]:
    home = Path.home()
    roots = [
        home / "AppData" / "Roaming" / "Tencent" / "xwechat",
        home / "AppData" / "Roaming" / "Tencent" / "WeChat",
    ]
    if sys.platform == "darwin":
        roots.append(home / "Library" / "Containers" / "com.tencent.xinWeChat")
    return roots


def _decode_token(value: str) -> str:
    return unquote((value or "").strip())


def credentials_in_text(text: str, source: str = "", mtime: float = 0) -> list[Credential]:
    found: list[Credential] = []
    seen: set[tuple[str, str, str]] = set()
    raw = text or ""
    pieces = URL_RE.findall(raw)
    if "uin=" in raw and "key=" in raw:
        pieces.append(raw)
    for piece in pieces:
        sample = piece if piece.endswith("&") else piece + "&"
        uin_match = UIN_RE.search(sample)
        key_match = KEY_RE.search(sample)
        if not uin_match or not key_match:
            continue
        ticket_match = TICKET_RE.search(sample)
        poc_match = POC_RE.search(sample)
        biz_match = re.search(r"__biz=([^&]*)", sample)
        cred = Credential(
            uin=_decode_token(uin_match.group(1)),
            key=_decode_token(key_match.group(1)),
            pass_ticket=_decode_token(ticket_match.group(1) if ticket_match else ""),
            poc_token=_decode_token(poc_match.group(1) if poc_match else ""),
            source=source,
            mtime=mtime,
            biz=_decode_token(biz_match.group(1) if biz_match else ""),
        )
        if not cred.uin or not cred.key:
            continue
        if not TOKEN_RE.match(cred.uin) or not TOKEN_RE.match(cred.key):
            continue
        if cred.pass_ticket and not TOKEN_RE.match(cred.pass_ticket):
            continue
        ident = (cred.uin, cred.key, cred.pass_ticket)
        if ident in seen:
            continue
        seen.add(ident)
        found.append(cred)
    return found


def extract_poc_sid(set_cookie: str) -> str:
    match = POC_SID_RE.search(set_cookie or "")
    return match.group(1) if match else ""


def _skip_dir(name: str) -> bool:
    return name.lower() in INFERRED_SKIP_DIRS


def iter_candidate_files(roots: list[Path]):
    """os.scandir 遍历，剪枝后按 mtime 从新到旧交给调用方。"""
    files: list[tuple[float, Path]] = []
    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        stack = [root]
        while stack:
            current = stack.pop()
            try:
                entries = list(os.scandir(current))
            except OSError:
                continue
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if _skip_dir(entry.name):
                            continue
                        stack.append(Path(entry.path))
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    suffix = Path(entry.name).suffix.lower()
                    if suffix in MEDIA_SUFFIXES:
                        continue
                    if entry.name.lower() in SKIP_BINARY_NAMES:
                        continue
                    stat = entry.stat()
                except OSError:
                    continue
                if stat.st_size <= 0 or stat.st_size > MAX_FILE_BYTES:
                    continue
                files.append((stat.st_mtime, Path(entry.path)))
    files.sort(key=lambda item: item[0], reverse=True)
    for mtime, path in files:
        yield mtime, path


def scan_credentials(roots: list[Path] | None = None, limit: int = 20) -> list[Credential]:
    found: list[Credential] = []
    seen: set[tuple[str, str, str]] = set()
    for mtime, path in iter_candidate_files(roots if roots is not None else default_roots()):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"uin=" not in raw or b"key=" not in raw:
            continue
        text = raw.decode("utf-8", errors="ignore")
        for cred in credentials_in_text(text, source=str(path), mtime=mtime):
            if not credential_plausible(cred):
                continue
            ident = (cred.uin, cred.key, cred.pass_ticket)
            if ident in seen:
                continue
            seen.add(ident)
            found.append(cred)
            if len(found) >= limit:
                return found
    return found


def credentials_from_urls(urls: list[str], source: str, mtime: float = 0) -> list[Credential]:
    found: list[Credential] = []
    seen: set[tuple[str, str, str]] = set()
    for url in urls:
        for cred in credentials_in_text(url, source=source, mtime=mtime):
            cred.biz = (parse_qs(urlparse(url).query).get("__biz") or [""])[0]
            ident = (cred.uin, cred.key, cred.pass_ticket)
            if ident in seen:
                continue
            seen.add(ident)
            found.append(cred)
    return found


def credential_plausible(cred: Credential) -> bool:
    if not cred.uin or not cred.key:
        return False
    if len(cred.uin) > 128 or len(cred.key) > 1024:
        return False
    if not TOKEN_RE.match(cred.uin) or not TOKEN_RE.match(cred.key):
        return False
    if cred.pass_ticket and not TOKEN_RE.match(cred.pass_ticket):
        return False
    return True


def rank_credentials(credentials: list[Credential], biz: str) -> list[Credential]:
    def score(item: Credential) -> tuple[int, int, int, float]:
        matched = 1 if biz and item.biz == biz else 0
        long_key = 1 if len(item.key) >= 64 else 0
        ticket = 1 if item.pass_ticket else 0
        return (matched, long_key, ticket, item.mtime)

    unique: dict[tuple[str, str, str], Credential] = {}
    for item in credentials:
        if not credential_plausible(item):
            continue
        ident = (item.uin, item.key, item.pass_ticket)
        previous = unique.get(ident)
        if previous is None or score(item) > score(previous):
            unique[ident] = item
    return sorted(unique.values(), key=score, reverse=True)


def inspect_session_sources(biz: str, roots: list[Path] | None = None) -> SessionSnapshot:
    from wechatdownload.chromium import (
        CookieReadError,
        cache_urls,
        chromium_profiles,
        cookie_header,
        history_urls,
        page_opened_for_biz,
    )

    selected = roots if roots is not None else default_roots()
    snapshot = SessionSnapshot()
    profiles = chromium_profiles(selected)
    snapshot.profiles = len(profiles)
    cookie_locked = False
    cookies: list[str] = []
    all_history: list[str] = []
    creds: list[Credential] = []
    for profile in profiles:
        hist = history_urls(profile)
        all_history.extend(hist)
        snapshot.history_urls += len(hist)
        creds.extend(credentials_from_urls(hist, source=f"history:{profile.name}"))
        cached = cache_urls(profile)
        snapshot.cache_urls += len(cached)
        mtime = 0.0
        cache_dir = profile / "Cache" / "Cache_Data"
        if cache_dir.exists():
            try:
                mtime = cache_dir.stat().st_mtime
            except OSError:
                mtime = 0.0
        creds.extend(credentials_from_urls(cached, source=f"cache:{profile.name}", mtime=mtime))
        try:
            header = cookie_header(profile)
        except CookieReadError:
            cookie_locked = True
            header = ""
        if header:
            cookies.append(header)
    snapshot.page_opened = page_opened_for_biz(all_history, biz) or any(item.biz == biz for item in creds)
    snapshot.credentials = rank_credentials(creds, biz)
    if cookies:
        snapshot.cookie = cookies[0]
        snapshot.cookie_status = "ok"
    elif cookie_locked:
        snapshot.cookie_status = "locked"
    else:
        snapshot.cookie_status = "missing"
    return snapshot
