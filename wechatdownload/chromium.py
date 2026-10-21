from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlparse

MP_HOSTS = {
    "mp.weixin.qq.com",
    ".mp.weixin.qq.com",
    "weixin.qq.com",
    ".weixin.qq.com",
}
CACHE_URL_RE = re.compile(rb"https?://mp\.weixin\.qq\.com[A-Za-z0-9:/?.&=+%_~#\-]*")
CHUNK = 2_000_000
SQLITE_SIDECARS = ("-wal", "-journal", "-shm")


class CookieReadError(OSError):
    def __init__(self, status: str, message: str = ""):
        self.status = status
        super().__init__(message or status)


def chromium_profiles(roots: list[Path]) -> list[Path]:
    found: list[Path] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.exists():
            continue
        candidates = [
            root / "radium" / "web" / "profiles",
            root / "xwechat" / "radium" / "web" / "profiles",
        ]
        if root.name == "profiles":
            candidates.append(root)
        for base in candidates:
            if not base.is_dir():
                continue
            try:
                children = list(base.iterdir())
            except OSError:
                continue
            for child in children:
                if not child.is_dir():
                    continue
                if child in seen:
                    continue
                if (child / "History").exists() or (child / "Network" / "Cookies").exists() or (child / "Cookies").exists():
                    seen.add(child)
                    found.append(child)
    return found


def copy_shared(src: Path, dst: Path) -> None:
    try:
        _copy_without_vss(src, dst)
        return
    except CookieReadError:
        if os.name != "nt":
            raise
    try:
        _vss_copy_impl(src, dst)
    except CookieReadError:
        raise
    except OSError as exc:
        raise CookieReadError("locked", str(exc)) from exc


def _copy_without_vss(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        dst.write_bytes(src.read_bytes())
        return
    except OSError:
        pass
    if os.name != "nt":
        raise CookieReadError("locked", f"无法读取 {src.name}")
    _win_shared_copy(src, dst)


def _powershell_exe() -> str:
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return str(Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")


_VSS_SCRIPT = """param($Volume,$Rel,$Dest)
$sc = ([Wmiclass]'Win32_ShadowCopy').Create($Volume,'ClientAccessible')
if ($sc.ReturnValue -ne 0) { exit [int]$sc.ReturnValue }
$id = $sc.ShadowID
try {
  $obj = Get-WmiObject Win32_ShadowCopy | Where-Object { $_.ID -eq $id }
  if (-not $obj -or -not $obj.DeviceObject) { exit 2 }
  $src = $obj.DeviceObject + '\\' + $Rel
  Copy-Item -LiteralPath $src -Destination $Dest -Force
} finally {
  Get-WmiObject Win32_ShadowCopy | Where-Object { $_.ID -eq $id } | ForEach-Object { $_.Delete() }
}
"""


def _vss_copy_impl(src: Path, dst: Path) -> None:
    resolved = src.resolve()
    drive = resolved.drive
    if len(drive) < 2:
        raise CookieReadError("locked", f"无法读取 {src.name}")
    volume = drive + "\\"
    rel = str(resolved)[len(volume) :]
    if not rel:
        raise CookieReadError("locked", f"无法读取 {src.name}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="wechat-mp-vss-")) / "copy.ps1"
    tmp.write_text(_VSS_SCRIPT, encoding="utf-8")
    try:
        proc = subprocess.run(
            [
                _powershell_exe(),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(tmp),
                "-Volume",
                volume,
                "-Rel",
                rel,
                "-Dest",
                str(dst),
            ],
            capture_output=True,
            timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CookieReadError("locked", f"无法读取 {src.name}") from exc
    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size <= 0:
        raise CookieReadError("locked", f"无法读取 {src.name}")


def _win_shared_copy(src: Path, dst: Path) -> None:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    GENERIC_READ = 0x80000000
    FILE_SHARE = 0x00000001 | 0x00000002 | 0x00000004
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80
    INVALID = wintypes.HANDLE(-1).value
    CreateFileW = kernel32.CreateFileW
    CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    CreateFileW.restype = wintypes.HANDLE
    ReadFile = kernel32.ReadFile
    ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    ReadFile.restype = wintypes.BOOL
    GetFileSizeEx = kernel32.GetFileSizeEx
    GetFileSizeEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong)]
    GetFileSizeEx.restype = wintypes.BOOL
    handle = CreateFileW(str(src), GENERIC_READ, FILE_SHARE, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    if handle == INVALID:
        raise CookieReadError("locked", f"无法读取 {src.name}")
    try:
        size = ctypes.c_longlong(0)
        if not GetFileSizeEx(handle, ctypes.byref(size)) or size.value < 0:
            raise CookieReadError("locked", f"无法读取 {src.name}")
        buf = ctypes.create_string_buffer(size.value or 1)
        read = wintypes.DWORD(0)
        if size.value and not ReadFile(handle, buf, size.value, ctypes.byref(read), None):
            raise CookieReadError("locked", f"无法读取 {src.name}")
        dst.write_bytes(buf.raw[: read.value])
    finally:
        kernel32.CloseHandle(handle)


def open_copied_sqlite(src: Path) -> sqlite3.Connection | None:
    if not src.exists():
        return None
    tmpdir = Path(tempfile.mkdtemp(prefix="wechat-mp-"))
    tmp = tmpdir / src.name
    try:
        copy_shared(src, tmp)
        _copy_sqlite_sidecars(src, tmpdir)
    except CookieReadError:
        raise
    except OSError as exc:
        raise CookieReadError("locked", str(exc)) from exc
    try:
        con = sqlite3.connect(str(tmp))
        try:
            con.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass
        return con
    except sqlite3.Error:
        return None


def _copy_sqlite_sidecars(src: Path, tmpdir: Path) -> None:
    for suffix in SQLITE_SIDECARS:
        side = Path(str(src) + suffix)
        try:
            if not side.exists() or side.stat().st_size <= 0:
                continue
            _copy_without_vss(side, tmpdir / side.name)
        except (CookieReadError, OSError):
            continue


def history_urls(profile: Path) -> list[str]:
    con = None
    try:
        con = open_copied_sqlite(profile / "History")
    except CookieReadError:
        return []
    if con is None:
        return []
    try:
        rows = con.execute(
            "SELECT url FROM urls WHERE url LIKE '%mp.weixin.qq.com%' ORDER BY last_visit_time DESC"
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()
    return [str(row[0]) for row in rows if row and row[0]]


def page_opened_for_biz(urls: list[str], biz: str) -> bool:
    if not biz:
        return False
    for url in urls:
        parsed = urlparse(url)
        if parsed.path.rstrip("/") != "/mp/profile_ext":
            continue
        query = parse_qs(parsed.query)
        if (query.get("__biz") or [""])[0] == biz:
            return True
        if biz in url:
            return True
    return False


def cache_urls(profile: Path) -> list[str]:
    folders = [profile / "Cache" / "Cache_Data", profile / "Cache"]
    found: list[str] = []
    seen: set[str] = set()
    for folder in folders:
        if not folder.is_dir():
            continue
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for path in entries:
            if not path.is_file():
                continue
            name = path.name.lower()
            if name.startswith("f_") or name.startswith("data_"):
                for url in _urls_in_file(path):
                    if url not in seen:
                        seen.add(url)
                        found.append(url)
    return found


def _urls_in_file(path: Path) -> list[str]:
    found: list[str] = []
    try:
        with path.open("rb") as handle:
            carry = b""
            while True:
                chunk = handle.read(CHUNK)
                if not chunk:
                    break
                data = carry + chunk
                for match in CACHE_URL_RE.findall(data):
                    try:
                        found.append(match.decode("ascii").rstrip(".,;"))
                    except UnicodeDecodeError:
                        continue
                carry = data[-200:] if len(data) > 200 else data
    except OSError:
        return []
    return found


def cookie_header(profile: Path) -> str:
    paths = [profile / "Network" / "Cookies", profile / "Cookies"]
    last_error: CookieReadError | None = None
    for path in paths:
        if not path.exists():
            continue
        try:
            header = _cookie_header_from_db(path, profile)
        except CookieReadError as exc:
            last_error = exc
            continue
        if header:
            return header
    if last_error is not None:
        raise last_error
    return ""


def _cookie_header_from_db(path: Path, profile: Path) -> str:
    con = open_copied_sqlite(path)
    if con is None:
        raise CookieReadError("locked", f"无法打开 {path.name}")
    try:
        rows = con.execute(
            "SELECT host_key, name, value, encrypted_value FROM cookies"
        ).fetchall()
    except sqlite3.Error as exc:
        raise CookieReadError("locked", str(exc)) from exc
    finally:
        con.close()
    master = _os_crypt_key(profile)
    parts: list[str] = []
    for host, name, value, blob in rows:
        host_key = str(host or "").lower()
        if host_key not in MP_HOSTS and not host_key.endswith("weixin.qq.com"):
            continue
        token = str(value or "")
        if not token and blob:
            token = _decrypt_cookie_blob(bytes(blob), master, host=str(host or ""))
        if name and token and _http_header_safe(f"{name}={token}"):
            parts.append(f"{name}={token}")
    return "; ".join(parts)


def _os_crypt_key(profile: Path) -> bytes | None:
    for candidate in (profile / "Local State", profile.parent / "Local State", profile.parent.parent / "Local State"):
        if not candidate.is_file():
            continue
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
            raw = base64.b64decode(payload["os_crypt"]["encrypted_key"])
        except (OSError, KeyError, ValueError, json.JSONDecodeError):
            continue
        if raw.startswith(b"DPAPI"):
            raw = raw[5:]
        decrypted = _dpapi_decrypt(raw)
        if decrypted:
            return decrypted
    return None


def _decrypt_cookie_blob(blob: bytes, master: bytes | None, host: str = "") -> str:
    if not blob:
        return ""
    if blob.startswith((b"v10", b"v11")):
        if not master:
            return ""
        nonce = blob[3:15]
        payload = blob[15:]
        plain = _aes_gcm_decrypt(master, nonce, payload)
        return _cookie_value(plain, host)
    decrypted = _dpapi_decrypt(blob)
    return _cookie_value(decrypted, host)


def _cookie_value(plain: bytes, host: str = "") -> str:
    if not plain:
        return ""
    if host:
        digest = hashlib.sha256(host.encode("utf-8")).digest()
        if plain.startswith(digest):
            plain = plain[len(digest) :]
    try:
        text = plain.decode("utf-8")
    except UnicodeDecodeError:
        text = plain.decode("latin-1")
    return text if _http_header_safe(text) else ""


def _http_header_safe(text: str) -> bool:
    if not text:
        return False
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return all(ord(ch) >= 32 or ch == "\t" for ch in text)


def _dpapi_decrypt(blob: bytes) -> bytes:
    if os.name != "nt" or not blob:
        return b""
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    CryptUnprotectData = crypt32.CryptUnprotectData
    CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    CryptUnprotectData.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(blob)
    inp = DATA_BLOB(len(blob), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    out = DATA_BLOB()
    if not CryptUnprotectData(ctypes.byref(inp), None, None, None, None, 0, ctypes.byref(out)):
        return b""
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def _aes_gcm_decrypt(key: bytes, nonce: bytes, payload: bytes) -> bytes:
    if len(payload) < 16:
        return b""
    ciphertext, tag = payload[:-16], payload[-16:]
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        return AESGCM(key).decrypt(nonce, ciphertext + tag, None)
    except Exception:
        pass
    if os.name != "nt":
        return b""
    return _bcrypt_aes_gcm(key, nonce, ciphertext, tag)


def _bcrypt_aes_gcm(key: bytes, nonce: bytes, ciphertext: bytes, tag: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    bcrypt = ctypes.WinDLL("bcrypt", use_last_error=True)
    BCRYPT_ALG_HANDLE = wintypes.HANDLE
    BCRYPT_KEY_HANDLE = wintypes.HANDLE
    STATUS_SUCCESS = 0
    open_alg = bcrypt.BCryptOpenAlgorithmProvider
    open_alg.argtypes = [ctypes.POINTER(BCRYPT_ALG_HANDLE), wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.ULONG]
    open_alg.restype = wintypes.ULONG
    set_prop = bcrypt.BCryptSetProperty
    set_prop.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG]
    set_prop.restype = wintypes.ULONG
    gen_key = bcrypt.BCryptGenerateSymmetricKey
    gen_key.argtypes = [
        BCRYPT_ALG_HANDLE,
        ctypes.POINTER(BCRYPT_KEY_HANDLE),
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
        wintypes.ULONG,
    ]
    gen_key.restype = wintypes.ULONG
    decrypt = bcrypt.BCryptDecrypt
    decrypt.argtypes = [
        BCRYPT_KEY_HANDLE,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
        wintypes.ULONG,
    ]
    decrypt.restype = wintypes.ULONG

    class AUTH_INFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.ULONG),
            ("dwInfoVersion", wintypes.ULONG),
            ("cbNonce", wintypes.ULONG),
            ("pbNonce", ctypes.c_void_p),
            ("cbAuthData", wintypes.ULONG),
            ("pbAuthData", ctypes.c_void_p),
            ("cbTag", wintypes.ULONG),
            ("pbTag", ctypes.c_void_p),
            ("cbMacContext", wintypes.ULONG),
            ("pbMacContext", ctypes.c_void_p),
        ]

    alg = BCRYPT_ALG_HANDLE()
    if open_alg(ctypes.byref(alg), "AES", None, 0) != STATUS_SUCCESS:
        return b""
    mode = ctypes.create_unicode_buffer("ChainingModeGCM")
    if set_prop(alg, "ChainingMode", mode, ctypes.sizeof(mode), 0) != STATUS_SUCCESS:
        return b""
    key_handle = BCRYPT_KEY_HANDLE()
    key_buf = ctypes.create_string_buffer(key)
    if gen_key(alg, ctypes.byref(key_handle), None, 0, key_buf, len(key), 0) != STATUS_SUCCESS:
        return b""
    nonce_buf = ctypes.create_string_buffer(nonce)
    tag_buf = ctypes.create_string_buffer(tag)
    info = AUTH_INFO(
        ctypes.sizeof(AUTH_INFO),
        1,
        len(nonce),
        ctypes.cast(nonce_buf, ctypes.c_void_p),
        0,
        None,
        len(tag),
        ctypes.cast(tag_buf, ctypes.c_void_p),
        0,
        None,
    )
    out = ctypes.create_string_buffer(len(ciphertext) or 1)
    written = wintypes.ULONG(0)
    cipher_buf = ctypes.create_string_buffer(ciphertext)
    status = decrypt(
        key_handle,
        cipher_buf,
        len(ciphertext),
        ctypes.byref(info),
        None,
        0,
        out,
        len(ciphertext),
        ctypes.byref(written),
        0,
    )
    if status != STATUS_SUCCESS:
        return b""
    return out.raw[: written.value]
