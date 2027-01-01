"""Files and images Claude shows the user, kept for the web app to load.

Claude Code shows content three ways: markdown in a reply, the SendUserFile
tool, and images in tool results.  Each local file or image among them is copied
here and served at /api/media/<name>.  A copy, because the original is often a
scratch file that is gone or changed by the time someone scrolls back to it.

Names are content hashes, so showing a file twice stores it once, and a name
can't be used to reach anything outside the store.
"""

import base64
import binascii
import hashlib
import mimetypes
import os
import re
import shutil
import time
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

MEDIA_DIR = Path.home() / ".claude" / "voice-multiplexer" / "media"
URL_PREFIX = "/api/media/"
MAX_FILE_BYTES = 500 * 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
MAX_AGE_S = 30 * 86400

_NAME_RE = re.compile(r"^[0-9a-f]{32}(\.[a-z0-9]{1,10})?$")
# Types the mimetypes table lacks or gets wrong (.ts is not a video here).
_MIME = {
    ".md": "text/markdown", ".markdown": "text/markdown", ".ts": "text/plain", ".tsx": "text/plain",
    ".jsx": "text/plain", ".webp": "image/webp", ".svg": "image/svg+xml", ".m4a": "audio/mp4",
    ".mov": "video/quicktime", ".yaml": "text/plain", ".yml": "text/plain", ".toml": "text/plain",
}


def mime_for(name: str) -> str:
    suffix = Path(name).suffix.lower()
    return _MIME.get(suffix) or mimetypes.guess_type(name)[0] or "application/octet-stream"


def _looks_like_text(path: Path) -> bool:
    with open(path, "rb") as f:
        head = f.read(4096)
    if b"\0" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as e:
        return e.start > len(head) - 4  # a character cut at the boundary
    return True


def kind_for(mime: str, path: Path) -> str:
    """How the web app shows it: image, video, audio, pdf, html, markdown, text or file."""
    major = mime.split("/")[0]
    if major in ("image", "video", "audio"):
        return major
    if mime == "application/pdf":
        return "pdf"
    if mime == "text/html":
        return "html"
    if mime == "text/markdown":
        return "markdown"
    return "text" if _looks_like_text(path) else "file"


def _suffix(name: str) -> str:
    suffix = Path(name).suffix.lower()
    return suffix if re.fullmatch(r"\.[a-z0-9]{1,10}", suffix) else ""


def _describe(stored: Path, name: str, mime: str) -> dict:
    return {
        "url": URL_PREFIX + stored.name, "name": name, "mime": mime,
        "size": stored.stat().st_size, "kind": kind_for(mime, stored),
    }


def add_file(path: str) -> Optional[dict]:
    """Store a copy of a local file.  None when it can't be shown."""
    src = Path(path).expanduser()
    try:
        if not src.is_file() or src.stat().st_size > MAX_FILE_BYTES:
            return None
        digest = hashlib.sha256()
        with open(src, "rb") as f:
            while chunk := f.read(1 << 20):
                digest.update(chunk)
        MEDIA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        stored = MEDIA_DIR / (digest.hexdigest()[:32] + _suffix(src.name))
        if stored.exists():
            os.utime(stored)
        else:
            tmp = stored.with_name(stored.name + ".part")
            shutil.copyfile(src, tmp)
            tmp.replace(stored)
            prune()
        return _describe(stored, src.name, mime_for(src.name))
    except OSError:
        return None


def add_base64(data: str, mime: str) -> Optional[dict]:
    """Store an image a tool returned inline."""
    try:
        raw = base64.b64decode(data, validate=True)
        ext = mimetypes.guess_extension(mime) or ".bin"
        MEDIA_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        stored = MEDIA_DIR / (hashlib.sha256(raw).hexdigest()[:32] + ext)
        if stored.exists():
            os.utime(stored)
        else:
            stored.write_bytes(raw)
            prune()
        return _describe(stored, f"image{ext}", mime)
    except (binascii.Error, ValueError, OSError):
        return None


def resolve(name: str) -> Optional[Path]:
    """The stored file for a name from a URL, or None."""
    if not _NAME_RE.fullmatch(name):
        return None
    path = MEDIA_DIR / name
    return path if path.is_file() else None


def prune() -> None:
    """Drop copies past their age, then the oldest until the store fits."""
    try:
        files = sorted(((p, p.stat()) for p in MEDIA_DIR.iterdir() if p.is_file()), key=lambda x: x[1].st_mtime, reverse=True)
    except OSError:
        return
    total, cutoff = 0, time.time() - MAX_AGE_S
    for i, (path, st) in enumerate(files):
        total += st.st_size
        if i and (st.st_mtime < cutoff or total > MAX_TOTAL_BYTES):
            path.unlink(missing_ok=True)


# Fenced blocks and inline code are matched first so an example inside one is left alone.
_EMBED_RE = re.compile(
    r"(?P<code>^[ \t]*(?P<fence>`{3,}|~{3,})[\s\S]*?(?:^[ \t]*(?P=fence)[`~]*[ \t]*$|\Z)|`[^`\n]+`)"
    r"|!\[(?P<alt>[^\]\n]*)\]\((?:<(?P<angled>[^>\n]+)>|(?P<plain>[^\s)]+(?:\([^\s)]*\)[^\s)]*)*))(?:\s+\"[^\"\n]*\")?\)",
    re.MULTILINE,
)


def embed_local_files(text: str, cwd: str) -> str:
    """Point markdown embeds of local files (`![x](/tmp/shot.png)`) at stored copies.

    Web addresses, data URLs and files that don't exist stay as written.
    """
    def replace(m: re.Match) -> str:
        if m.group("code"):
            return m.group(0)
        target = m.group("angled") or m.group("plain")
        if target.startswith("file://"):
            target = target[len("file://"):]
        elif re.match(r"[a-z][a-z0-9+.\-]*:|//|#", target, re.I) or target.startswith(URL_PREFIX):
            return m.group(0)
        for candidate in dict.fromkeys((target, unquote(target))):
            path = os.path.join(cwd or "/", os.path.expanduser(candidate))
            item = add_file(path)
            if item:
                label = m.group("alt") or item["name"]
                return f"![{label}]({item['url']}#{item['kind']})"
        return m.group(0)

    return _EMBED_RE.sub(replace, text)
