#!/usr/bin/env python3
"""MD Reader: editorial-grade read-only web reader for OneDrive/知识库.

Env:
  MD_ROOTS          ';'-separated 'key=path' or 'key:label=path' (default: kb:知识库)
  STATE_FILE        JSON file for cross-device read/star/progress sync
  PORT              listen port (default 8787)
  BIND_ADDR         bind address (default 127.0.0.1)
  READER_TOKEN      access token (cookie auth + ?k= or POST /login)
  THUMB_CACHE       thumbnail cache directory
  SYNC_STATUS_FILE  optional JSON file updated by external sync service
  SYNC_TRIGGER_CMD  optional shell command (split via shlex) to trigger sync
"""
from __future__ import annotations

import fcntl
import hashlib
import html as _html_mod
import http.cookies
import io
import json
import math
import os
import posixpath
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode, urlparse

import reader

BASE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "8787"))
BIND_ADDR = os.environ.get("BIND_ADDR", "127.0.0.1")
TOKEN = os.environ.get("READER_TOKEN") or secrets.token_urlsafe(18)
CACHE_DIR = os.environ.get("THUMB_CACHE", os.path.join(BASE, "cache", "thumbs"))
STATE_FILE = os.environ.get("STATE_FILE", os.path.join(BASE, "cache", "reading-state.json"))
SYNC_STATUS_FILE = os.environ.get("SYNC_STATUS_FILE", "")
SYNC_TRIGGER_CMD = os.environ.get("SYNC_TRIGGER_CMD", "")
os.makedirs(CACHE_DIR, exist_ok=True)

TZ_LOCAL = timezone(timedelta(hours=8))
PAGE_SIZE = 40
ENTITY_SIDEBAR_MIN_COUNT = 3

__version__ = "1.0.0"

DEFAULT_LABELS = {"kb": "知识库"}
DEFAULT_ROOTS = [
    ("kb", "知识库", os.path.expanduser("~/Library/CloudStorage/OneDrive-个人/知识库")),
]
IGNORED_TOP_DIRS = {"待核对"}
IGNORED_FILENAMES = {"agents.md", "claude.md", "readme.md", "分类索引.md"}
IMG_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg"}

DATE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")

BRAND_LOGO_SVG_BODY = (
    "<rect width='32' height='32' rx='7' fill='#1F4E79'/>"
    "<path d='M16 9.2 C13.2 7.6 9.5 7.4 6.4 8.2 C5.8 8.35 5.5 8.85 5.5 9.45 L5.5 22.8 "
    "C5.5 23.55 6.15 24.05 6.9 23.9 C9.8 23.3 13.1 23.6 16 25.1 Z' fill='#FFFFFF'/>"
    "<path d='M16 9.2 C18.8 7.6 22.5 7.4 25.6 8.2 C26.2 8.35 26.5 8.85 26.5 9.45 L26.5 22.8 "
    "C26.5 23.55 25.85 24.05 25.1 23.9 C22.2 23.3 18.9 23.6 16 25.1 Z' fill='#DCE8F5'/>"
    "<path d='M19.3 7.7 L22.9 7.8 L22.9 16.6 L21.1 15.0 L19.3 16.6 Z' fill='#F2B84B'/>"
)
FAVICON_SVG = f"<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>{BRAND_LOGO_SVG_BODY}</svg>"
BRAND_LOGO_INLINE_SVG = (
    f"<svg class='brand-logo' viewBox='0 0 32 32' aria-hidden='true'>{BRAND_LOGO_SVG_BODY}</svg>"
)
ICON_HEAD_TAGS = (
    "<link rel='icon' type='image/svg+xml' href='/favicon.svg?v=1'>"
    "<link rel='alternate icon' type='image/x-icon' href='/favicon.ico?v=1'>"
    "<link rel='apple-touch-icon' sizes='180x180' href='/apple-touch-icon.png?v=1'>"
    "<meta name='theme-color' content='#1F4E79'>"
)

_icon_lock = threading.Lock()
_icon_cache: dict[str, bytes] = {}


def _cubic_pts(p0: tuple[float, float], p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float], steps: int = 16) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        t = i / steps
        u = 1.0 - t
        x = (u ** 3) * p0[0] + 3 * (u ** 2) * t * p1[0] + 3 * u * (t ** 2) * p2[0] + (t ** 3) * p3[0]
        y = (u ** 3) * p0[1] + 3 * (u ** 2) * t * p1[1] + 3 * u * (t ** 2) * p2[1] + (t ** 3) * p3[1]
        pts.append((x, y))
    return pts


def _render_icon_assets() -> dict[str, bytes]:
    with _icon_lock:
        if _icon_cache:
            return _icon_cache
        from PIL import Image, ImageDraw

        size = 720
        sc = size / 32.0

        def pt(x: float, y: float) -> tuple[float, float]:
            return (x * sc, y * sc)

        im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        dr = ImageDraw.Draw(im)
        dr.rounded_rectangle([(0, 0), (size - 1, size - 1)], radius=round(7 * sc), fill="#1F4E79")

        left_poly = [pt(16, 9.2)]
        left_poly += _cubic_pts(pt(16, 9.2), pt(13.2, 7.6), pt(9.5, 7.4), pt(6.4, 8.2))
        left_poly += _cubic_pts(pt(6.4, 8.2), pt(5.8, 8.35), pt(5.5, 8.85), pt(5.5, 9.45), steps=8)
        left_poly.append(pt(5.5, 22.8))
        left_poly += _cubic_pts(pt(5.5, 22.8), pt(5.5, 23.55), pt(6.15, 24.05), pt(6.9, 23.9), steps=8)
        left_poly += _cubic_pts(pt(6.9, 23.9), pt(9.8, 23.3), pt(13.1, 23.6), pt(16, 25.1))
        dr.polygon(left_poly, fill="#FFFFFF")

        right_poly = [pt(16, 9.2)]
        right_poly += _cubic_pts(pt(16, 9.2), pt(18.8, 7.6), pt(22.5, 7.4), pt(25.6, 8.2))
        right_poly += _cubic_pts(pt(25.6, 8.2), pt(26.2, 8.35), pt(26.5, 8.85), pt(26.5, 9.45), steps=8)
        right_poly.append(pt(26.5, 22.8))
        right_poly += _cubic_pts(pt(26.5, 22.8), pt(26.5, 23.55), pt(25.85, 24.05), pt(25.1, 23.9), steps=8)
        right_poly += _cubic_pts(pt(25.1, 23.9), pt(22.2, 23.3), pt(18.9, 23.6), pt(16, 25.1))
        dr.polygon(right_poly, fill="#DCE8F5")

        ribbon = [pt(19.3, 7.7), pt(22.9, 7.8), pt(22.9, 16.6), pt(21.1, 15.0), pt(19.3, 16.6)]
        dr.polygon(ribbon, fill="#F2B84B")

        im_touch = im.resize((180, 180), Image.LANCZOS)
        png_buf = io.BytesIO()
        im_touch.save(png_buf, format="PNG", optimize=True)

        ico_buf = io.BytesIO()
        im_touch.save(ico_buf, format="ICO", sizes=[(16, 16), (32, 32)])

        _icon_cache["svg"] = FAVICON_SVG.encode("utf-8")
        _icon_cache["png"] = png_buf.getvalue()
        _icon_cache["ico"] = ico_buf.getvalue()
        return _icon_cache
BODY_DATE_RE = re.compile(r"(?:created|date|发布时间|创建时间|日期)\s*[:：]\s*[^\n]*?(20\d{2}-\d{2}-\d{2})", re.I)
LOCAL_IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")
OBSIDIAN_EMBED_RE = re.compile(r"!\[\[([^\]]+)\]\]")
OBSIDIAN_LINK_RE = re.compile(r"(?<!!)\[\[([^\]]+)\]\]")
ZONE_PREFIX_RE = re.compile(r"^(\d{2})-(.+)$")

BILINGUAL_ZH_RE = re.compile(
    r"<!--\s*web-collector:bilingual-zh-start\s*-->(.*?)<!--\s*web-collector:bilingual-zh-end\s*-->",
    re.S | re.I,
)
BILINGUAL_ORIG_RE = re.compile(
    r"<!--\s*web-collector:bilingual-orig-start\s*-->(.*?)<!--\s*web-collector:bilingual-orig-end\s*-->",
    re.S | re.I,
)
BILINGUAL_ZH_HD_RE = re.compile(r"^##\s*中文译文\s*$", re.M)
BILINGUAL_ORIG_HD_RE = re.compile(r"^##\s*原文(?:\s*[（(]\s*Original\s*[）)])?\s*$", re.M | re.I)

_TRACKING_PARAMS = {
    "spm", "from", "isappinstalled", "scene", "subscene", "clicktime",
    "enterid", "chksm", "poc_token", "mpshare", "srcid", "s", "t",
    "ref_src", "ref_url", "fbclid", "gclid", "igshid",
}

_roots_lock = threading.Lock()
ROOTS: list[tuple[str, str, str]] = []
ROOTMAP: dict[str, tuple[str, str]] = {}


def load_roots() -> list[tuple[str, str, str]]:
    spec = os.environ.get("MD_ROOTS", "").strip()
    roots: list[tuple[str, str, str]] = []
    if spec:
        for part in spec.split(";"):
            part = part.strip()
            if "=" not in part:
                continue
            left, p = part.split("=", 1)
            if ":" in left:
                k, label = left.split(":", 1)
                k, label = k.strip(), label.strip()
            else:
                k = left.strip()
                label = DEFAULT_LABELS.get(k, k)
            if k:
                roots.append((k, label or k, p.strip()))
    return roots or list(DEFAULT_ROOTS)


def refresh_roots() -> bool:
    global ROOTS, ROOTMAP
    loaded = load_roots()
    with _roots_lock:
        if loaded == ROOTS:
            return False
        ROOTS = loaded
        ROOTMAP = {k: (label, os.path.realpath(p)) for k, label, p in loaded}
        return True


refresh_roots()


def read_sync_status() -> dict[str, Any] | None:
    if not SYNC_STATUS_FILE:
        return None
    try:
        with open(SYNC_STATUS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"state": "idle", "finished_at": 0, "summary": "尚未同步"}


def fmt_sync_label(st: dict[str, Any] | None) -> str:
    if not st:
        return ""
    state = st.get("state", "idle")
    if state == "syncing":
        return "同步中…"
    if state == "error":
        return "同步失败"
    fin = st.get("finished_at") or 0
    if fin:
        return time.strftime("%H:%M", time.localtime(fin))
    return "未同步"


# ---------------------------------------------------------------------------
# Cross-device Reading State Store (read / star / scroll pos with LWW merge)
# ---------------------------------------------------------------------------

class StateStore:
    """Thread-safe, process-safe JSON store for cross-device reading state."""

    MAX_POS = 500
    MAX_MARKS = 20000

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._cache: dict[str, Any] | None = None
        self._mtime_ns: int = -1
        self._size: int = -1

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {"version": 1, "updated_at": 0, "read": {}, "star": {}, "pos": {}}

    @classmethod
    def _normalize_bucket(cls, raw: Any, is_pos: bool = False) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        if not isinstance(raw, dict):
            return out
        now_ms = int(time.time() * 1000)
        for k, val in raw.items():
            if not isinstance(k, str) or not k or len(k) > 512:
                continue
            if isinstance(val, dict):
                v = val.get("v")
                ts = val.get("ts")
                ts_int = int(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else now_ms
                if is_pos:
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        fv = round(min(1.0, max(0.0, float(v))), 4)
                        out[k] = {"v": fv, "ts": ts_int}
                else:
                    if isinstance(v, bool):
                        out[k] = {"v": v, "ts": ts_int}
            elif is_pos and isinstance(val, (int, float)) and not isinstance(val, bool):
                out[k] = {"v": round(min(1.0, max(0.0, float(val))), 4), "ts": now_ms}
            elif (not is_pos) and isinstance(val, (int, float)) and not isinstance(val, bool):
                out[k] = {"v": True, "ts": int(val)}
            elif (not is_pos) and isinstance(val, bool):
                out[k] = {"v": val, "ts": now_ms}
        return out

    @classmethod
    def _normalize_doc(cls, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return cls._empty()
        up = raw.get("updated_at")
        return {
            "version": 1,
            "updated_at": int(up) if isinstance(up, (int, float)) else 0,
            "read": cls._normalize_bucket(raw.get("read"), is_pos=False),
            "star": cls._normalize_bucket(raw.get("star"), is_pos=False),
            "pos": cls._normalize_bucket(raw.get("pos"), is_pos=True),
        }

    @classmethod
    def _trim(cls, data: dict[str, Any]) -> None:
        for bname, limit in (("pos", cls.MAX_POS), ("read", cls.MAX_MARKS), ("star", cls.MAX_MARKS)):
            b = data[bname]
            if len(b) > limit:
                kept = sorted(b.items(), key=lambda kv: kv[1]["ts"], reverse=True)[:limit]
                data[bname] = dict(kept)

    def _read_disk_unlocked(self) -> tuple[dict[str, Any], int, int]:
        try:
            st = os.stat(self.path)
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            return self._normalize_doc(raw), getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)), st.st_size
        except FileNotFoundError:
            return self._empty(), -1, -1
        except (OSError, ValueError):
            return self._empty(), -1, -1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            try:
                st = os.stat(self.path)
                m_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))
                sz = st.st_size
            except FileNotFoundError:
                m_ns, sz = -1, -1
            if self._cache is not None and m_ns == self._mtime_ns and sz == self._size:
                return self._cache
            data, m_ns, sz = self._read_disk_unlocked()
            self._cache = data
            self._mtime_ns = m_ns
            self._size = sz
            return data

    def merge(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            return self.snapshot()
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        lock_path = self.path + ".lock"
        with self._lock:
            with open(lock_path, "a+") as lfh:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
                try:
                    cur, _, _ = self._read_disk_unlocked()
                    changed = False
                    max_ts = cur["updated_at"]
                    for bname, is_pos in (("read", False), ("star", False), ("pos", True)):
                        inc = self._normalize_bucket(patch.get(bname), is_pos=is_pos)
                        bucket = cur[bname]
                        for k, rec in inc.items():
                            prev = bucket.get(k)
                            if prev is None or rec["ts"] >= prev["ts"]:
                                if prev != rec:
                                    bucket[k] = rec
                                    changed = True
                                if rec["ts"] > max_ts:
                                    max_ts = rec["ts"]
                    if changed:
                        cur["updated_at"] = max(max_ts, int(time.time() * 1000))
                        self._trim(cur)
                        payload = json.dumps(cur, ensure_ascii=False, separators=(",", ":"))
                        fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=parent)
                        try:
                            with os.fdopen(fd, "w", encoding="utf-8") as wf:
                                wf.write(payload)
                            os.chmod(tmp, 0o640)
                            os.replace(tmp, self.path)
                        except Exception:
                            try:
                                os.unlink(tmp)
                            except OSError:
                                pass
                            raise
                        st = os.stat(self.path)
                        self._cache = cur
                        self._mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))
                        self._size = st.st_size
                    return cur
                finally:
                    fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _lookup_bool(bucket: dict[str, Any], entry_id: str, sid: str) -> bool:
        r_sid = bucket.get(sid) if sid else None
        r_id = bucket.get(entry_id) if entry_id and entry_id != sid else None
        if r_sid and r_id:
            rec = r_sid if r_sid.get("ts", 0) >= r_id.get("ts", 0) else r_id
            return bool(rec.get("v"))
        rec = r_sid or r_id
        return bool(rec.get("v")) if rec else False

    @classmethod
    def is_read(cls, data: dict[str, Any], entry_id: str, sid: str) -> bool:
        return cls._lookup_bool(data.get("read", {}), entry_id, sid)

    @classmethod
    def is_star(cls, data: dict[str, Any], entry_id: str, sid: str) -> bool:
        return cls._lookup_bool(data.get("star", {}), entry_id, sid)


state_store = StateStore(STATE_FILE)


# ---------------------------------------------------------------------------
# Metadata, Tags, Collections, URLs & Bilingual Helpers
# ---------------------------------------------------------------------------

def _unquote_yaml(val: str) -> str:
    v = val.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
        inner = v[1:-1]
        if v[0] == '"':
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        else:
            inner = inner.replace("''", "'")
        return inner.strip()
    return v


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter cleanly (single/double quotes, multiline lists)."""
    if not text.startswith("---"):
        return {}, text
    m = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)", text, re.S)
    if not m:
        return {}, text
    raw_fm = m.group(1)
    body = text[m.end():]
    data: dict[str, Any] = {}
    cur_list_key: str | None = None
    for raw_line in raw_fm.splitlines():
        line = raw_line.rstrip()
        if not line.strip() or line.strip().startswith("#"):
            continue
        if cur_list_key and re.match(r"^\s*-\s+", line):
            item = _unquote_yaml(re.sub(r"^\s*-\s+", "", line, count=1))
            if item:
                data[cur_list_key].append(item)
            continue
        cur_list_key = None
        km = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not km:
            continue
        k, rest = km.group(1), km.group(2).strip()
        if rest == "":
            data[k] = []
            cur_list_key = k
        elif rest.startswith("[") and rest.endswith("]"):
            inner = rest[1:-1].strip()
            data[k] = [_unquote_yaml(x) for x in inner.split(",") if _unquote_yaml(x)] if inner else []
        else:
            data[k] = _unquote_yaml(rest)
    return data, body


def _fm_str(fm: dict[str, Any], *keys: str) -> str:
    for k in keys:
        v = fm.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _fm_bool(fm: dict[str, Any], *keys: str) -> bool:
    for k in keys:
        v = fm.get(k)
        if isinstance(v, bool):
            return v
        if isinstance(v, str) and v.strip().lower() in ("true", "yes", "1"):
            return True
    return False


def _fm_raw_tags(fm: dict[str, Any]) -> list[str]:
    raw = fm.get("tags")
    items: list[str] = []
    if isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(raw, str) and raw.strip():
        items = [x.strip() for x in re.split(r"[,，、;；]+", raw) if x.strip()]
    seen: set[str] = set()
    out: list[str] = []
    for t in items:
        t = t.lstrip("#").strip()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out[:50]


def _fm_genre(fm: dict[str, Any], raw_tags: list[str]) -> str:
    """Return single genre, preferring explicit frontmatter `genre`."""
    g = fm.get("genre")
    if isinstance(g, str) and g.strip():
        return g.strip().lstrip("#").strip()
    if isinstance(g, list):
        for x in g:
            if str(x).strip():
                return str(x).strip().lstrip("#").strip()
    for t in raw_tags or []:
        if t.startswith("体裁/"):
            val = t[3:].strip().lstrip("#").strip()
            if val:
                return val
    return ""


def _fm_entities(fm: dict[str, Any], raw_tags: list[str]) -> list[str]:
    """Return entities, preferring explicit frontmatter `entities` with legacy fallback."""
    raw = fm.get("entities")
    items: list[str] = []
    if isinstance(raw, list):
        for x in raw:
            s = str(x).strip()
            if s:
                items.extend(re.split(r"[,，、;；]+", s))
    elif isinstance(raw, str) and raw.strip():
        items = re.split(r"[,，、;；]+", raw)
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        ent = item.strip().lstrip("#").strip()
        if ent and ent not in seen:
            seen.add(ent)
            out.append(ent)
    if out:
        return out[:30]
    for t in raw_tags or []:
        if t.startswith("实体/"):
            ent = t[3:].strip().lstrip("#").strip()
            if ent and ent not in seen:
                seen.add(ent)
                out.append(ent)
    return out[:30]


def _fm_tags(fm: dict[str, Any]) -> list[str]:
    """Return content/issue tags; genre and entity layers are stored separately."""
    out: list[str] = []
    for t in _fm_raw_tags(fm):
        if t.startswith("体裁/") or t.startswith("实体/"):
            continue
        out.append(t)
    return out[:10]


def parse_issue_short(tag: str) -> str:
    if tag.startswith("议题/"):
        return tag[3:]
    if tag.startswith("专题/"):
        return tag[3:]
    return tag


def parse_tag_axis(tag: str) -> tuple[str, str]:
    """Return (axis, short_label) where axis is genre|topic|entity|other."""
    if tag.startswith("体裁/"):
        return "genre", tag[3:]
    if tag.startswith("专题/") or tag.startswith("议题/"):
        return "topic", tag[3:]
    if tag.startswith("实体/"):
        return "entity", tag[3:]
    return "other", tag


def pick_card_pills(tags: list[str], entities: list[str]) -> tuple[list[dict[str, str]], int]:
    """Pick up to 2 issue tags + 2 entities for a card; genre is rendered separately."""
    tags = list(tags or [])
    entities = list(entities or [])
    topic_tags: list[tuple[str, str]] = []
    other_tags: list[tuple[str, str]] = []
    for t in tags:
        ax, sh = parse_tag_axis(t)
        if ax == "topic":
            topic_tags.append((t, sh))
        elif ax == "other":
            other_tags.append((t, sh))
    picked: list[dict[str, str]] = []
    shown_tags = 0
    for t, _sh in topic_tags[:2]:
        picked.append({"raw": t, "axis": "topic", "short": parse_issue_short(t)})
        shown_tags += 1
    if shown_tags < 2:
        for t, sh in other_tags[:2 - shown_tags]:
            picked.append({"raw": t, "axis": "other", "short": sh})
            shown_tags += 1
    shown_entities = 0
    for ent in entities[:2]:
        picked.append({"raw": ent, "axis": "entity", "short": ent})
        shown_entities += 1
    extra = max(0, len(tags) - shown_tags) + max(0, len(entities) - shown_entities)
    return picked, extra


def pick_card_tags(tags: list[str]) -> tuple[list[dict[str, str]], int]:
    """Legacy helper: select up to 3 balanced tags (kept for compatibility)."""
    if not tags:
        return [], 0
    parsed = [(t, *parse_tag_axis(t)) for t in tags]
    picked: list[tuple[str, str, str]] = []
    used: set[str] = set()
    for axis in ("genre", "topic", "entity"):
        for item in parsed:
            if item[1] == axis and item[0] not in used:
                picked.append(item)
                used.add(item[0])
                break
    for item in parsed:
        if len(picked) >= 3:
            break
        if item[0] not in used:
            picked.append(item)
            used.add(item[0])
    visible = [{"raw": t, "axis": ax, "short": sh} for t, ax, sh in picked[:3]]
    return visible, max(0, len(tags) - len(visible))


def parse_zone_parts(zone: str) -> tuple[str, str]:
    if not zone:
        return "", ""
    if zone == "00-收件箱":
        return "00", "收件箱"
    m = ZONE_PREFIX_RE.match(zone)
    if m:
        return m.group(1), m.group(2)
    return "", zone


def parse_timestamp(raw: str, rel: str, mtime: int, body: str = "") -> tuple[float, str, str]:
    """Return (sort_ts, date_yyyy_mm_dd, display_str) with strict chronological accuracy."""
    candidates = []
    if raw:
        candidates.append(raw.strip())
    dm = DATE_RE.search(rel)
    if dm:
        candidates.append(dm.group(1))
    if body:
        bm = BODY_DATE_RE.search(body[:600])
        if bm:
            candidates.append(bm.group(1))

    for s in candidates:
        try:
            iso = s.replace("Z", "+00:00")
            if len(iso) == 10 and re.match(r"^\d{4}-\d{2}-\d{2}$", iso):
                dt = datetime.strptime(iso, "%Y-%m-%d").replace(tzinfo=TZ_LOCAL)
                return dt.timestamp(), iso, iso
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ_LOCAL)
            loc = dt.astimezone(TZ_LOCAL)
            return loc.timestamp(), loc.strftime("%Y-%m-%d"), loc.strftime("%Y-%m-%d %H:%M")
        except ValueError:
            pass
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d"):
            try:
                dt = datetime.strptime(s[:19], fmt).replace(tzinfo=TZ_LOCAL)
                disp = dt.strftime("%Y-%m-%d %H:%M") if "H" in fmt else dt.strftime("%Y-%m-%d")
                return dt.timestamp(), dt.strftime("%Y-%m-%d"), disp
            except ValueError:
                continue
        dm2 = DATE_RE.search(s)
        if dm2:
            dstr = dm2.group(1)
            dt = datetime.strptime(dstr, "%Y-%m-%d").replace(tzinfo=TZ_LOCAL)
            return dt.timestamp(), dstr, dstr

    if rel.startswith("00-收件箱/"):
        loc = datetime.fromtimestamp(mtime, TZ_LOCAL)
        return float(mtime), loc.strftime("%Y-%m-%d"), loc.strftime("%Y-%m-%d")
    return 0.0, "", "未标注日期"


def split_bilingual(body: str) -> tuple[str, str, str, str] | None:
    """Split bilingual markdown into (preamble, zh_md, orig_md, postamble) if present."""
    m_zh = BILINGUAL_ZH_RE.search(body)
    m_or = BILINGUAL_ORIG_RE.search(body)
    if m_zh and m_or and m_zh.start() < m_or.start():
        preamble = body[:m_zh.start()].strip()
        zh_md = m_zh.group(1).strip()
        orig_md = m_or.group(1).strip()
        postamble = body[m_or.end():].strip()
        return preamble, zh_md, orig_md, postamble

    hd_zh = BILINGUAL_ZH_HD_RE.search(body)
    hd_or = BILINGUAL_ORIG_HD_RE.search(body)
    if hd_zh and hd_or and hd_zh.start() < hd_or.start():
        preamble = body[:hd_zh.start()].strip()
        zh_raw = body[hd_zh.start():hd_or.start()].strip()
        zh_md = re.sub(r"(?:\r?\n)+\s*---+\s*$", "", zh_raw).strip()
        orig_md = body[hd_or.start():].strip()
        return preamble, zh_md, orig_md, ""
    return None


def estimate_read_mins(body: str) -> int:
    cjk = len(re.findall(r"[\u4e00-\u9fff]", body))
    eng = len(re.findall(r"[A-Za-z0-9_]+", body))
    mins = cjk / 420.0 + eng / 220.0
    return max(1, int(math.ceil(mins)))


def extract_media_info(body: str, rel: str, root: str, asset_map: dict[str, str] | None = None) -> tuple[int, str]:
    md_dir = posixpath.dirname(rel)
    count = 0
    cover = ""
    for m in LOCAL_IMG_RE.finditer(body):
        src = m.group(1).strip().split()[0]
        if not src or src.startswith("data:"):
            continue
        count += 1
        if not cover and not src.startswith(("http://", "https://")):
            img_rel = posixpath.normpath(posixpath.join(md_dir, unquote(src))) if md_dir else posixpath.normpath(unquote(src))
            full = os.path.realpath(os.path.join(root, img_rel))
            if (full.startswith(root + os.sep) or full == root) and os.path.isfile(full):
                cover = img_rel
    for m in OBSIDIAN_EMBED_RE.finditer(body):
        target = m.group(1).split("|", 1)[0].strip()
        if not target:
            continue
        ext = os.path.splitext(target)[1].lower()
        if ext not in IMG_EXTS:
            continue
        count += 1
        if not cover:
            cand = posixpath.normpath(posixpath.join(md_dir, target)) if md_dir else posixpath.normpath(target)
            full = os.path.realpath(os.path.join(root, cand))
            if (full.startswith(root + os.sep) or full == root) and os.path.isfile(full):
                cover = cand
            elif asset_map:
                hit = asset_map.get(os.path.basename(target).lower())
                if hit:
                    cover = hit
    return count, cover


def clean_summary(body: str) -> str:
    for ln in body.splitlines():
        s = ln.strip().lstrip(">").strip()
        if len(s) <= 20:
            continue
        if s.startswith(("#", "!", "|", "```", "---", "<!--", "来源：", "原文：", "原文链接：", "发布时间：", "互动：")):
            continue
        s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
        s = re.sub(r"[*_`]+", "", s).strip()
        if len(s) > 18:
            return s[:180]
    return ""


def norm_source_url(url: str) -> str:
    if not url or not isinstance(url, str):
        return ""
    url = url.strip()
    if not url:
        return ""
    try:
        u = urlparse(url)
    except Exception:
        return ""
    scheme = (u.scheme or "").lower()
    if scheme not in ("http", "https"):
        return ""
    host = (u.hostname or "").lower()
    if not host:
        return ""
    path = u.path or ""
    xhost = host
    for pfx in ("www.", "mobile."):
        if xhost.startswith(pfx):
            xhost = xhost[len(pfx):]
            break
    if xhost in ("x.com", "twitter.com"):
        m = re.match(r"^/(?:[^/]+/)?status/([^/?#]+)", path)
        if m:
            return f"https://x.com/i/status/{m.group(1)}"
        m = re.match(r"^/i/article/([^/?#]+)", path)
        if m:
            return f"https://x.com/i/article/{m.group(1)}"
        host = "x.com"
    if host == "mp.weixin.qq.com":
        if path == "/s":
            keep = ("__biz", "mid", "idx", "sn")
            try:
                qpairs = parse_qsl(u.query, keep_blank_values=True)
            except Exception:
                qpairs = []
            kept = sorted(((k, v) for k, v in qpairs if k in keep), key=lambda kv: (kv[0], kv[1]))
            base = "https://mp.weixin.qq.com/s"
            return base + (("?" + urlencode(kept)) if kept else "")
        if path.startswith("/s/"):
            return "https://mp.weixin.qq.com" + path.rstrip("/")
    netloc = host
    try:
        if u.port:
            netloc = f"{host}:{u.port}"
    except Exception:
        pass
    clean_path = path.rstrip("/")
    try:
        qpairs = parse_qsl(u.query, keep_blank_values=True)
    except Exception:
        qpairs = []
    kept = []
    for k, v in qpairs:
        lk = k.lower()
        if lk.startswith("utm_") or lk.startswith("sharer_shareinfo") or lk in _TRACKING_PARAMS:
            continue
        kept.append((k, v))
    kept.sort(key=lambda kv: (kv[0], kv[1]))
    result = f"{scheme}://{netloc}{clean_path}"
    if kept:
        result += "?" + urlencode(kept)
    return result


# ---------------------------------------------------------------------------
# Indexing with incremental entry cache & corpus facets
# ---------------------------------------------------------------------------

def is_dataless_stat(st: os.stat_result) -> bool:
    flags = getattr(st, "st_flags", 0) or 0
    if flags & 0x40000000:
        return True
    if sys.platform == "darwin" and st.st_size > 0 and getattr(st, "st_blocks", 1) == 0:
        return True
    return False


def manifest() -> tuple[list[tuple[str, str, int, int]], dict[str, dict[str, str]]]:
    items: list[tuple[str, str, int, int]] = []
    assets: dict[str, dict[str, str]] = {}
    for key, (_label, root) in ROOTMAP.items():
        amap: dict[str, str] = {}
        assets[key] = amap
        if not os.path.isdir(root):
            continue
        for dirpath, dirs, files in os.walk(root):
            rel_dir = os.path.relpath(dirpath, root)
            if rel_dir == ".":
                dirs[:] = sorted(
                    d for d in dirs
                    if not d.startswith((".", "_")) and d not in IGNORED_TOP_DIRS
                )
            else:
                dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            for fn in sorted(files):
                if fn.startswith("."):
                    continue
                low = fn.lower()
                p = os.path.join(dirpath, fn)
                if low.endswith(".md"):
                    if low in IGNORED_FILENAMES:
                        continue
                    try:
                        st = os.lstat(p)
                        if not stat.S_ISREG(st.st_mode) or is_dataless_stat(st):
                            continue
                        items.append((key, os.path.relpath(p, root).replace(os.sep, "/"), int(st.st_mtime), int(st.st_size)))
                    except OSError:
                        pass
                elif os.path.splitext(low)[1] in IMG_EXTS:
                    rel_a = os.path.relpath(p, root).replace(os.sep, "/")
                    amap.setdefault(low, rel_a)
                    amap[rel_a.lower()] = rel_a
    return items, assets


_index: dict[str, Any] = {
    "man": None,
    "entries": [],
    "notes": {},
    "assets": {},
    "facets": {},
    "at": 0.0,
    "sync_seen": 0.0,
}
_entry_cache: dict[tuple[str, str], tuple[int, int, dict[str, Any], str, str]] = {}
_lock = threading.Lock()
_html_cache: dict[tuple[str, int], tuple[str, list[tuple[int, str, str, str]], bool]] = {}
_html_lock = threading.Lock()


def build_entry(
    key: str,
    label: str,
    root: str,
    rel_posix: str,
    path: str,
    mtime: int,
    asset_map: dict[str, str] | None = None,
) -> tuple[dict[str, Any], str, str] | None:
    """Parse one markdown file into (entry, stem, rel_noext)."""
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            text = f.read()
    except OSError:
        return None
    fm, body = parse_frontmatter(text)
    title = _fm_str(fm, "title", "generated_title", "original_title")
    if not title:
        m = re.search(r"^#\s+(.+)$", body, re.M)
        if m:
            title = m.group(1).strip()
        else:
            base_fn = os.path.splitext(os.path.basename(rel_posix))[0]
            title = re.sub(r"\s*-\s*20\d{2}-\d{2}-\d{2}$", "", base_fn).strip() or base_fn
    orig_title = _fm_str(fm, "original_title")
    if orig_title and orig_title.strip().lower() == title.strip().lower():
        orig_title = ""
    language = _fm_str(fm, "language")
    translated = _fm_bool(fm, "translated")
    bi_parts = split_bilingual(body)
    bilingual = bool(translated or bi_parts is not None)

    raw_time = _fm_str(fm, "collected_at", "created_at", "published", "created", "date")
    sort_ts, date_str, display_time = parse_timestamp(raw_time, rel_posix, mtime, body)
    summ = _fm_str(fm, "summary", "description") or clean_summary(body)
    source = _fm_str(fm, "source", "author")
    source_url = _fm_str(fm, "source_url", "link", "url", "normalized_url")
    content_type = _fm_str(fm, "content_type")
    raw_tags = _fm_raw_tags(fm)
    genre = _fm_genre(fm, raw_tags)
    entities = _fm_entities(fm, raw_tags)
    tags = _fm_tags(fm)

    parts = rel_posix.split("/")
    zone = parts[0] if len(parts) >= 2 else ""
    zone_num, zone_short = parse_zone_parts(zone)
    sub_dir = parts[1] if (zone and zone != "00-收件箱" and len(parts) >= 3) else ""

    img_count, cover_rel = extract_media_info(body, rel_posix, root, asset_map)
    mins_body = bi_parts[1] if bi_parts else body
    read_mins = estimate_read_mins(mins_body)
    stem = os.path.splitext(os.path.basename(rel_posix))[0].lower()
    rel_noext = os.path.splitext(rel_posix)[0].lower()
    entry_id = f"{key}:{rel_posix}"
    nu = norm_source_url(source_url)
    title_l = title.lower()
    tag_tokens: list[str] = []
    if genre:
        tag_tokens.append(genre)
    for t in tags:
        tag_tokens.append(t)
        short = parse_issue_short(t)
        if short and short != t:
            tag_tokens.append(short)
    for ent in entities:
        tag_tokens.append(ent)
    tags_l = " ".join(tag_tokens).lower()
    summ_l = summ.lower()
    body_l = body[:60000].lower()
    entry: dict[str, Any] = {
        "id": entry_id,
        "sid": ("url:" + nu) if nu else entry_id,
        "norm_url": nu,
        "root": key,
        "label": label,
        "rel": rel_posix,
        "path": path,
        "title": title,
        "original_title": orig_title,
        "language": language,
        "bilingual": bilingual,
        "sort_ts": sort_ts,
        "date": date_str,
        "collected": display_time,
        "mtime": mtime,
        "genre": genre,
        "tags": tags,
        "entities": entities,
        "source": source,
        "source_url": source_url,
        "content_type": content_type,
        "summary": summ,
        "zone": zone,
        "zone_num": zone_num,
        "zone_short": zone_short,
        "sub_dir": sub_dir,
        "collection": "",
        "collection_count": 0,
        "img_count": img_count,
        "cover_rel": cover_rel,
        "read_mins": read_mins,
        "title_l": title_l,
        "tags_l": tags_l,
        "summ_l": summ_l,
        "text": (title_l + "\n" + orig_title.lower() + "\n" + tags_l + "\n" + source.lower() + "\n" + summ_l + "\n" + body_l),
    }
    return entry, stem, rel_noext


def _build_facets(entries: list[dict[str, Any]]) -> dict[str, Any]:
    zone_counts: dict[str, int] = {}
    inbox_count = 0
    bilingual_count = 0
    genre_counts: dict[str, int] = {}
    issue_counts: dict[str, int] = {}
    other_counts: dict[str, int] = {}
    entity_counts: dict[str, int] = {}
    coll_counts: dict[str, int] = {}

    for e in entries:
        z = e["zone"]
        if z == "00-收件箱":
            inbox_count += 1
        elif z:
            zone_counts[z] = zone_counts.get(z, 0) + 1
        if e["bilingual"]:
            bilingual_count += 1
        if e["collection"]:
            coll_counts[e["collection"]] = coll_counts.get(e["collection"], 0) + 1
        g = e.get("genre") or ""
        if g:
            genre_counts[g] = genre_counts.get(g, 0) + 1
        for t in e.get("tags") or []:
            if t.startswith("议题/") or t.startswith("专题/"):
                issue_counts[t] = issue_counts.get(t, 0) + 1
            else:
                other_counts[t] = other_counts.get(t, 0) + 1
        for ent in e.get("entities") or []:
            if ent:
                entity_counts[ent] = entity_counts.get(ent, 0) + 1

    topics = []
    for z in sorted(zone_counts.keys()):
        num, name = parse_zone_parts(z)
        topics.append({"zone": z, "num": num, "name": name, "count": zone_counts[z]})

    genres = sorted(
        [{"genre": g, "count": c} for g, c in genre_counts.items()],
        key=lambda x: (-x["count"], x["genre"].lower()),
    )
    issues = sorted(
        [{"tag": t, "short": parse_issue_short(t), "count": c} for t, c in issue_counts.items()],
        key=lambda x: (-x["count"], x["short"].lower(), x["tag"].lower()),
    )
    other_tags = sorted(
        [{"tag": t, "short": parse_issue_short(t), "count": c} for t, c in other_counts.items()],
        key=lambda x: (-x["count"], x["short"].lower(), x["tag"].lower()),
    )
    entities_all = sorted(
        [{"entity": en, "count": c} for en, c in entity_counts.items()],
        key=lambda x: (-x["count"], x["entity"].lower()),
    )
    entities_top = [x for x in entities_all if x["count"] >= ENTITY_SIDEBAR_MIN_COUNT]
    return {
        "total": len(entries),
        "inbox_count": inbox_count,
        "library_count": len(entries) - inbox_count,
        "bilingual_count": bilingual_count,
        "topics": topics,
        "genres": genres,
        "issues": issues,
        "other_tags": other_tags,
        "entities_top": entities_top,
        "entities_all": entities_all,
        "entity_min_count": ENTITY_SIDEBAR_MIN_COUNT,
        "collections": sorted(
            [{"name": k, "count": v} for k, v in coll_counts.items()],
            key=lambda x: (-x["count"], x["name"].lower()),
        ),
    }


def get_index(force: bool = False) -> list[dict[str, Any]]:
    roots_changed = refresh_roots()
    now = time.time()
    sync_fin = 0.0
    st = read_sync_status()
    if st and isinstance(st.get("finished_at"), (int, float)):
        sync_fin = float(st["finished_at"])
    need_refresh = (
        force or roots_changed or _index["man"] is None
        or (now - _index["at"] >= 20) or (sync_fin > _index["sync_seen"])
    )
    if not need_refresh:
        return _index["entries"]

    with _lock:
        man, assets = manifest()
        if not force and not roots_changed and man == _index["man"]:
            _index["at"] = now
            _index["sync_seen"] = max(_index["sync_seen"], sync_fin)
            return _index["entries"]

        if force or roots_changed:
            _entry_cache.clear()
            with _html_lock:
                _html_cache.clear()

        entries: list[dict[str, Any]] = []
        notes: dict[str, dict[str, str]] = {k: {} for k in ROOTMAP}
        seen_keys: set[tuple[str, str]] = set()
        changed_paths: set[str] = set()

        for key, rel_posix, mtime, size in man:
            ck = (key, rel_posix)
            seen_keys.add(ck)
            label, root = ROOTMAP[key]
            path = os.path.join(root, rel_posix)
            cached = _entry_cache.get(ck)
            if cached and cached[0] == mtime and cached[1] == size:
                entry = dict(cached[2])
                stem, rel_noext = cached[3], cached[4]
            else:
                built = build_entry(key, label, root, rel_posix, path, mtime, assets.get(key))
                if not built:
                    continue
                entry, stem, rel_noext = built
                _entry_cache[ck] = (mtime, size, dict(entry), stem, rel_noext)
                changed_paths.add(path)
            notes[key].setdefault(stem, rel_posix)
            notes[key][rel_noext] = rel_posix
            entries.append(entry)

        # Prune deleted files from caches
        for ck in list(_entry_cache.keys()):
            if ck not in seen_keys:
                old_ent = _entry_cache.pop(ck)[2]
                changed_paths.add(old_ent["path"])

        if changed_paths:
            with _html_lock:
                for hk in [k for k in _html_cache if k[0] in changed_paths]:
                    _html_cache.pop(hk, None)

        # Corpus pass 1: multi-article collection detection
        sub_counts: dict[tuple[str, str], int] = {}
        for e in entries:
            if e["sub_dir"]:
                sk = (e["zone"], e["sub_dir"])
                sub_counts[sk] = sub_counts.get(sk, 0) + 1
        for e in entries:
            sd = e["sub_dir"]
            if sd:
                cnt = sub_counts.get((e["zone"], sd), 0)
                if cnt >= 2 or e["content_type"] == "project":
                    e["collection"] = sd
                    e["collection_count"] = cnt
                    continue
            e["collection"] = ""
            e["collection_count"] = 0

        # Corpus pass 2: unique canonical URL sid for cross-path persistence
        url_counts: dict[tuple[str, str], int] = {}
        for e in entries:
            nu = e["norm_url"]
            if nu:
                uk = (e["root"], nu)
                url_counts[uk] = url_counts.get(uk, 0) + 1
        for e in entries:
            nu = e["norm_url"]
            if nu and url_counts.get((e["root"], nu), 0) == 1:
                e["sid"] = "url:" + nu
            else:
                e["sid"] = e["id"]

        entries.sort(key=lambda e: (e["sort_ts"], e["mtime"]), reverse=True)
        facets = _build_facets(entries)
        _index.update({
            "man": man,
            "entries": entries,
            "notes": notes,
            "assets": assets,
            "facets": facets,
            "at": now,
            "sync_seen": max(_index["sync_seen"], sync_fin),
        })
        print(f"index rebuilt: {len(entries)} docs", flush=True)
        return entries


def get_facets() -> dict[str, Any]:
    get_index()
    return _index.get("facets") or _build_facets([])


# ---------------------------------------------------------------------------
# Markdown Rendering (single-source markdown library + bilingual + lightweight embeds)
# ---------------------------------------------------------------------------

def _norm_title_cmp(s: str) -> str:
    return re.sub(r"[\W_]+", "", (s or "").lower())


def preprocess_obsidian(body: str, entry: dict[str, Any]) -> str:
    """Resolve Obsidian ![[image]] embeds and [[wikilink]] links safely."""
    if "[[" not in body:
        return body
    root_key = entry["root"]
    md_dir = posixpath.dirname(entry["rel"])
    asset_map = _index.get("assets", {}).get(root_key, {})
    note_map = _index.get("notes", {}).get(root_key, {})

    def embed_repl(m: re.Match) -> str:
        raw = m.group(1)
        parts = raw.split("|", 1)
        target = parts[0].strip()
        if not target:
            return m.group(0)
        alt = parts[1].strip() if len(parts) > 1 else os.path.splitext(os.path.basename(target))[0]
        ext = os.path.splitext(target)[1].lower()
        if ext in IMG_EXTS:
            hit = asset_map.get(target.lower()) or asset_map.get(os.path.basename(target).lower())
            if hit:
                rel_src = posixpath.relpath(hit, md_dir) if md_dir else hit
                return f"![{alt}]({quote(rel_src)})"
            return f"![{alt}]({quote(target)})"
        note_key = target.split("#", 1)[0].strip()
        if note_key.lower().endswith(".md"):
            note_key = note_key[:-3]
        nhit = note_map.get(note_key.lower()) or note_map.get(os.path.basename(note_key).lower())
        if nhit:
            return f"[{alt}](/read?root={root_key}&path={quote(nhit)})"
        return f"*{alt}*"

    def link_repl(m: re.Match) -> str:
        raw = m.group(1)
        parts = raw.split("|", 1)
        target = parts[0].strip()
        if not target:
            return m.group(0)
        label = parts[1].strip() if len(parts) > 1 else target.split("#", 1)[0].strip()
        note_key = target.split("#", 1)[0].strip()
        if note_key.lower().endswith(".md"):
            note_key = note_key[:-3]
        nhit = note_map.get(note_key.lower()) or note_map.get(os.path.basename(note_key).lower())
        if nhit:
            return f"[{label}](/read?root={root_key}&path={quote(nhit)})"
        return label

    # Protect fenced code blocks and inline code spans from wikilink rewriting
    code_re = re.compile(r"(```[\s\S]*?```|`[^`\n]+`)")
    chunks = code_re.split(body)
    for i in range(0, len(chunks), 2):
        chunks[i] = OBSIDIAN_EMBED_RE.sub(embed_repl, chunks[i])
        chunks[i] = OBSIDIAN_LINK_RE.sub(link_repl, chunks[i])
    return "".join(chunks)


def _md_to_html(md_text: str) -> str:
    if not md_text.strip():
        return ""
    try:
        import markdown as _md
        return _md.markdown(md_text, extensions=["extra", "sane_lists"])
    except ImportError:
        proc = subprocess.run(
            ["pandoc", "-f", "markdown", "-t", "html5"],
            input=md_text, capture_output=True, text=True, timeout=60,
        )
        return proc.stdout if proc.returncode == 0 else "<pre>" + esc(md_text) + "</pre>"


def _postprocess_html_segment(
    html: str,
    entry: dict[str, Any],
    sec_tag: str,
    strip_leading_h1: bool = False,
) -> tuple[str, list[tuple[int, str, str, str]]]:
    if strip_leading_h1:
        m_h1 = re.match(r"^\s*<h1[^>]*>(.*?)</h1>\s*", html, re.S)
        if m_h1:
            h1_txt = _html_mod.unescape(re.sub(r"<[^>]+>", "", m_h1.group(1))).strip()
            nt_entry = _norm_title_cmp(entry["title"])
            nt_h1 = _norm_title_cmp(h1_txt)
            if nt_h1 and nt_entry and (nt_h1 == nt_entry or nt_h1 in nt_entry or nt_entry in nt_h1):
                html = html[m_h1.end():]

    toc_items: list[tuple[int, str, str, str]] = []
    h_counter = [0]

    def assign_heading(m: re.Match) -> str:
        lvl = int(m.group(1))
        attrs = re.sub(r'\s+id="[^"]*"', "", m.group(2))
        attrs = re.sub(r'\s+data-lang="[^"]*"', "", attrs)
        inner = m.group(3)
        h_counter[0] += 1
        hid = f"sec-{sec_tag}-{h_counter[0]}"
        plain = _html_mod.unescape(re.sub(r"<[^>]+>", "", inner)).strip()
        if plain:
            toc_items.append((lvl, hid, plain, sec_tag))
        return f'<h{lvl}{attrs} id="{hid}" data-lang="{sec_tag}">{inner}</h{lvl}>'

    html = re.sub(r"<h([123])([^>]*)>(.*?)</h\1>", assign_heading, html, flags=re.S)

    root_key = entry["root"]
    md_dir = posixpath.dirname(entry["rel"])

    def img_repl(m: re.Match) -> str:
        src = m.group(1)
        am = re.search(r'alt="([^"]*)"', m.group(0))
        alt = am.group(1) if am else ""
        if src.startswith(("http://", "https://", "data:")):
            return f'<img src="{src}" data-full="{src}" alt="{alt}" loading="lazy" class="lb-img">'
        rel = posixpath.normpath(posixpath.join(md_dir, unquote(src))) if md_dir else posixpath.normpath(unquote(src))
        qs = quote(rel)
        return (
            f'<img src="/thumb?root={root_key}&amp;path={qs}&amp;w=1080" '
            f'data-full="/img?root={root_key}&amp;path={qs}" alt="{alt}" loading="lazy" '
            f'decoding="async" class="lb-img">'
        )

    html = re.sub(r'<img[^>]*\bsrc="([^"]+)"[^>]*>', img_repl, html)

    def link_repl(m: re.Match) -> str:
        href, txt = m.group(1), m.group(2)
        if href.endswith(".md") and not href.startswith(("http://", "https://", "/")):
            rel = posixpath.normpath(posixpath.join(md_dir, unquote(href))) if md_dir else href
            return f'<a href="/read?root={root_key}&amp;path={quote(rel)}">{txt}</a>'
        if href.startswith(("http://", "https://")):
            return f'<a href="{href}" target="_blank" rel="noopener noreferrer">{txt}</a>'
        return m.group(0)

    html = re.sub(r'<a href="([^"]+)"[^>]*>(.*?)</a>', link_repl, html, flags=re.S)
    html = re.sub(r"(<table\b.*?</table>)", r'<div class="table-wrap">\1</div>', html, flags=re.S)
    return html, toc_items


def render_md(entry: dict[str, Any]) -> tuple[str, list[tuple[int, str, str, str]], bool]:
    key = (entry["path"], entry["mtime"])
    with _html_lock:
        if key in _html_cache:
            return _html_cache[key]
    with open(entry["path"], encoding="utf-8", errors="ignore") as f:
        text = f.read()
    _fm, body = parse_frontmatter(text)
    body = preprocess_obsidian(body, entry)

    bi = split_bilingual(body)
    if bi:
        preamble, zh_md, orig_md, postamble = bi
        toc_all: list[tuple[int, str, str, str]] = []
        parts_html: list[str] = []

        if preamble:
            pre_h, pre_toc = _postprocess_html_segment(_md_to_html(preamble), entry, "common", strip_leading_h1=True)
            if pre_h.strip():
                parts_html.append(f'<div class="bilingual-preamble" data-lang-section="common">{pre_h}</div>')
            toc_all.extend(pre_toc)

        zh_h, zh_toc = _postprocess_html_segment(
            _md_to_html(zh_md), entry, "zh", strip_leading_h1=not bool(preamble),
        )
        parts_html.append(f'<div class="bilingual-section" data-lang-section="zh">{zh_h}</div>')
        toc_all.extend(zh_toc)

        parts_html.append('<hr class="bilingual-divider">')

        orig_h, orig_toc = _postprocess_html_segment(_md_to_html(orig_md), entry, "orig", strip_leading_h1=False)
        parts_html.append(f'<div class="bilingual-section" data-lang-section="orig">{orig_h}</div>')
        toc_all.extend(orig_toc)

        if postamble:
            post_h, post_toc = _postprocess_html_segment(_md_to_html(postamble), entry, "common", strip_leading_h1=False)
            if post_h.strip():
                parts_html.append(f'<div class="bilingual-postamble" data-lang-section="common">{post_h}</div>')
            toc_all.extend(post_toc)

        res = ("\n".join(parts_html), toc_all, True)
    else:
        html, toc_all = _postprocess_html_segment(_md_to_html(body), entry, "common", strip_leading_h1=True)
        res = (html, toc_all, False)

    with _html_lock:
        if len(_html_cache) > 100:
            _html_cache.clear()
        _html_cache[key] = res
    return res


def serve_thumb(handler: BaseHTTPRequestHandler, entry_path: str, w: int = 1080) -> None:
    st = os.stat(entry_path)
    key = hashlib.sha1(f"{entry_path}|{int(st.st_mtime)}|{st.st_size}|{w}".encode()).hexdigest()
    cached = os.path.join(CACHE_DIR, key + ".jpg")
    ct = "image/jpeg"
    if os.path.exists(cached):
        with open(cached, "rb") as f:
            data = f.read()
    else:
        try:
            from PIL import Image
            with Image.open(entry_path) as im_raw:
                if im_raw.format == "GIF" and getattr(im_raw, "is_animated", False) and w >= 600:
                    with open(entry_path, "rb") as f:
                        data = f.read()
                    ct = "image/gif"
                else:
                    im = im_raw.convert("RGB")
                    if im.width > w:
                        im = im.resize((w, max(1, round(im.height * w / im.width))), Image.LANCZOS)
                    fd, tmp = tempfile.mkstemp(prefix=".thumb-", suffix=".jpg", dir=CACHE_DIR)
                    os.close(fd)
                    try:
                        im.save(tmp, "JPEG", quality=76, optimize=True)
                        os.replace(tmp, cached)
                    except Exception:
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
                        raise
                    with open(cached, "rb") as f:
                        data = f.read()
        except Exception:
            with open(entry_path, "rb") as f:
                data = f.read()
            ext = os.path.splitext(entry_path)[1].lower()
            ct = {".png": "image/png", ".gif": "image/gif", ".webp": "image/webp",
                  ".svg": "image/svg+xml"}.get(ext, "image/jpeg")
    handler.send_response(200)
    handler.send_header("Content-Type", ct)
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "private, max-age=86400")
    handler.end_headers()
    handler.wfile.write(data)


_sync_trigger_lock = threading.Lock()
_last_trigger_at = 0.0


def trigger_sync() -> dict[str, Any]:
    global _last_trigger_at
    if not SYNC_TRIGGER_CMD:
        return {"ok": False, "error": "未配置云端同步触发命令"}
    now = time.time()
    with _sync_trigger_lock:
        st = read_sync_status() or {}
        if st.get("state") == "syncing":
            return {"ok": True, "state": "syncing", "message": "同步进行中"}
        if now - _last_trigger_at < 10:
            return {"ok": True, "state": st.get("state", "idle"), "message": "刚刚已触发，请稍候"}
        _last_trigger_at = now
    try:
        proc = subprocess.run(
            shlex.split(SYNC_TRIGGER_CMD),
            capture_output=True, text=True, timeout=10,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return {"ok": False, "error": err[:200]}
        return {"ok": True, "state": "syncing", "message": "已触发云端同步"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


# ---------------------------------------------------------------------------
# Unified Multi-Dimensional Filtering & Search
# ---------------------------------------------------------------------------

def esc(s: str) -> str:
    return (
        (s or "").replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def highlight_esc(text: str, query: str) -> str:
    safe = esc(text)
    terms = [t for t in (query or "").strip().split() if t]
    if not terms:
        return safe
    pat = "|".join(re.escape(esc(t)) for t in terms[:6])
    return re.sub(pat, lambda m: f"<mark>{m.group(0)}</mark>", safe, flags=re.I)


def search_snippet(entry: dict[str, Any], query: str) -> str:
    summ = entry["summary"][:180]
    terms = [t.lower() for t in (query or "").strip().split() if t]
    if not terms:
        return summ
    tl = entry["title_l"]
    sl = entry["summ_l"]
    if all(t in tl or t in sl for t in terms):
        return summ
    try:
        with open(entry["path"], encoding="utf-8", errors="ignore") as f:
            _fm, body = parse_frontmatter(f.read(65536))
        bl = body.lower()
        positions = [bl.find(t) for t in terms if bl.find(t) >= 0]
        if positions:
            idx = min(positions)
            start = max(0, idx - 45)
            end = min(len(body), idx + 150)
            snip = re.sub(r"\s+", " ", body[start:end]).strip()
            snip = re.sub(r"[#*_`]+", "", snip)
            return ("…" if start > 0 else "") + snip + ("…" if end < len(body) else "")
    except OSError:
        pass
    return summ


def time_bucket(date_str: str, today_dt: datetime) -> str:
    if not date_str:
        return "未标注日期"
    today_s = today_dt.strftime("%Y-%m-%d")
    yest_s = (today_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    week_s = (today_dt - timedelta(days=7)).strftime("%Y-%m-%d")
    if date_str >= today_s:
        return "今天"
    if date_str == yest_s:
        return "昨天"
    if date_str >= week_s:
        return "最近 7 天"
    if len(date_str) >= 7:
        return f"{date_str[:4]} 年 {int(date_str[5:7])} 月"
    return "更早"


def parse_filter_params(params: dict[str, list[str]]) -> dict[str, Any]:
    view = (params.get("view") or ["all"])[0].strip()
    if view not in ("all", "inbox", "library", "bilingual"):
        view = "all"
    zone = (params.get("zone") or [""])[0].strip()
    if zone == "00-收件箱":
        view = "inbox"
        zone = ""
    raw_tags = params.get("tag") or []
    tags: list[str] = []
    seen_t: set[str] = set()
    for rt in raw_tags:
        for t in rt.split(","):
            t = t.strip()
            if t and t not in seen_t:
                seen_t.add(t)
                tags.append(t)
    raw_genres = params.get("genre") or []
    genres: list[str] = []
    seen_g: set[str] = set()
    for rg in raw_genres:
        for g in rg.split(","):
            g = g.strip()
            if g and g not in seen_g:
                seen_g.add(g)
                genres.append(g)
    raw_entities = params.get("entity") or []
    entities: list[str] = []
    seen_e: set[str] = set()
    for re_val in raw_entities:
        for ent in re_val.split(","):
            ent = ent.strip()
            if ent and ent not in seen_e:
                seen_e.add(ent)
                entities.append(ent)
    collection = (params.get("collection") or [""])[0].strip()
    state_f = (params.get("state") or ["all"])[0].strip()
    if state_f not in ("all", "unread", "star"):
        state_f = "all"
    q = (params.get("q") or [""])[0].strip()
    sortf = (params.get("sort") or ["desc"])[0].strip()
    if sortf not in ("desc", "asc"):
        sortf = "desc"
    return {
        "view": view,
        "zone": zone,
        "tags": tags,
        "genres": genres,
        "entities": entities,
        "collection": collection,
        "state": state_f,
        "q": q,
        "sort": sortf,
    }


def compute_view_counts(entries: list[dict[str, Any]], state_data: dict[str, Any]) -> dict[str, int]:
    inbox = bilingual = unread = star = 0
    for e in entries:
        if e["zone"] == "00-收件箱":
            inbox += 1
        if e["bilingual"]:
            bilingual += 1
        if not state_store.is_read(state_data, e["id"], e["sid"]):
            unread += 1
        if state_store.is_star(state_data, e["id"], e["sid"]):
            star += 1
    return {
        "all": len(entries),
        "inbox": inbox,
        "library": len(entries) - inbox,
        "bilingual": bilingual,
        "unread": unread,
        "star": star,
    }


def filter_entries(
    entries: list[dict[str, Any]],
    state_data: dict[str, Any],
    flt: dict[str, Any],
) -> list[dict[str, Any]]:
    view = flt.get("view", "all")
    zone = flt.get("zone", "")
    tags = flt.get("tags") or []
    genres = flt.get("genres") or []
    entities = flt.get("entities") or []
    collection = flt.get("collection", "")
    state_f = flt.get("state", "all")
    q = flt.get("q", "")
    sortf = flt.get("sort", "desc")
    terms = [t.lower() for t in q.split() if t]
    genre_set = set(genres)

    out: list[tuple[int, dict[str, Any]]] = []
    for e in entries:
        if view == "inbox" and e["zone"] != "00-收件箱":
            continue
        if view == "library" and e["zone"] == "00-收件箱":
            continue
        if view == "bilingual" and not e["bilingual"]:
            continue
        if zone and e["zone"] != zone:
            continue
        if collection and e["collection"] != collection:
            continue
        if genres and (e.get("genre") or "") not in genre_set:
            continue
        if tags:
            etags = set(e.get("tags") or [])
            if not all(t in etags for t in tags):
                continue
        if entities:
            eents = set(e.get("entities") or [])
            if not all(ent in eents for ent in entities):
                continue
        if state_f == "unread" and state_store.is_read(state_data, e["id"], e["sid"]):
            continue
        if state_f == "star" and not state_store.is_star(state_data, e["id"], e["sid"]):
            continue

        rank = 0
        if terms:
            txt = e["text"]
            if not all(t in txt for t in terms):
                continue
            if all(t in e["title_l"] for t in terms):
                rank = 4
            elif any(t in e["title_l"] for t in terms):
                rank = 3
            elif any(t in e["tags_l"] for t in terms):
                rank = 2
            elif any(t in e["summ_l"] for t in terms):
                rank = 1
        out.append((rank, e))

    rev = (sortf == "desc")
    if terms:
        if rev:
            out.sort(key=lambda pair: (pair[0], 1 if pair[1]["sort_ts"] > 0 else 0, pair[1]["sort_ts"], pair[1]["mtime"]), reverse=True)
        else:
            out.sort(key=lambda pair: (-pair[0], 0 if pair[1]["sort_ts"] > 0 else 1, pair[1]["sort_ts"], pair[1]["mtime"]))
    elif not rev:
        out.sort(key=lambda pair: (0 if pair[1]["sort_ts"] > 0 else 1, pair[1]["sort_ts"], pair[1]["mtime"]))
    return [pair[1] for pair in out]


def _scope_pairs(flt: dict[str, Any]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if flt.get("view") and flt["view"] != "all":
        pairs.append(("view", flt["view"]))
    if flt.get("zone"):
        pairs.append(("zone", flt["zone"]))
    if flt.get("collection"):
        pairs.append(("collection", flt["collection"]))
    for t in flt.get("tags") or []:
        if t:
            pairs.append(("tag", t))
    for g in flt.get("genres") or []:
        if g:
            pairs.append(("genre", g))
    for ent in flt.get("entities") or []:
        if ent:
            pairs.append(("entity", ent))
    if flt.get("q"):
        pairs.append(("q", flt["q"]))
    return pairs


def _qs(flt: dict[str, Any] | None = None, **overrides: Any) -> str:
    cur = dict(flt or {
        "view": "all", "zone": "", "tags": [], "genres": [], "entities": [],
        "collection": "", "state": "all", "q": "", "sort": "desc",
    })
    cur.update(overrides)
    pairs = _scope_pairs(cur)
    if cur.get("state") and cur["state"] != "all":
        pairs.append(("state", cur["state"]))
    if cur.get("sort") == "asc":
        pairs.append(("sort", "asc"))
    return "/?" + urlencode(pairs) if pairs else "/"


# ---------------------------------------------------------------------------
# Apple HIG Editorial UI (Icons + CSS + JS + HTML Builders)
# ---------------------------------------------------------------------------

_ICO = {
    "sidebar": "<rect x='2.5' y='3.5' width='15' height='13' rx='2.2'/><path d='M7.5 3.5v13M4.7 7h1.3M4.7 9.8h1.3'/>",
    "search": "<circle cx='9' cy='9' r='5.5'/><path d='M13.2 13.2L17 17'/>",
    "shuffle": "<path d='M2.8 6h3.4c1.2 0 2 .6 2.8 1.8l2.2 3.4c.8 1.2 1.6 1.8 2.8 1.8h3.2M14.8 10.6L17.4 13l-2.6 2.4M2.8 14h3.4c1.2 0 2-.6 2.8-1.8M11.1 7.8c.8-1.2 1.6-1.8 2.9-1.8h3.2M14.8 3.6L17.4 6l-2.6 2.4'/>",
    "sync": "<path d='M16.5 8.5a6.5 6.5 0 0 0-11.4-2.8L3.5 7.3M3.5 3.8v3.5H7M3.5 11.5a6.5 6.5 0 0 0 11.4 2.8l1.6-1.6M16.5 16.2v-3.5H13'/>",
    "chevron_left": "<path d='M12.5 4.5L7 10l5.5 5.5'/>",
    "check_circle": "<circle cx='10' cy='10' r='7.2'/><path d='M6.8 10.2l2.2 2.2 4.3-4.6'/>",
    "star": "<path d='M10 2.7l2.25 4.56 5.03.73-3.64 3.55.86 5.01L10 14.18l-4.5 2.37.86-5.01L2.72 7.99l5.03-.73z'/>",
    "external": "<path d='M11.5 3.5h5v5M16.5 3.5L9.5 10.5M14.5 11.5v3.8a1.2 1.2 0 0 1-1.2 1.2H4.7a1.2 1.2 0 0 1-1.2-1.2V6.7a1.2 1.2 0 0 1 1.2-1.2h3.8'/>",
    "sliders": "<path d='M3.5 5.5h13M3.5 10h13M3.5 14.5h13M7.5 3.7v3.6M12.5 8.2v3.6M8.5 12.7v3.6'/>",
    "sort": "<path d='M6.8 4.2v11.6M4 7l2.8-2.8L9.6 7M13.2 15.8V4.2M10.4 13l2.8 2.8L16 13'/>",
    "folder": "<path d='M2.8 5.8a1.5 1.5 0 0 1 1.5-1.5h3.3l1.6 1.7h6.5a1.5 1.5 0 0 1 1.5 1.5v7.2a1.5 1.5 0 0 1-1.5 1.5H4.3a1.5 1.5 0 0 1-1.5-1.5z'/>",
    "list": "<path d='M7 5.5h10M7 10h10M7 14.5h10'/><circle cx='3.8' cy='5.5' r='.9' fill='currentColor' stroke='none'/><circle cx='3.8' cy='10' r='.9' fill='currentColor' stroke='none'/><circle cx='3.8' cy='14.5' r='.9' fill='currentColor' stroke='none'/>",
    "arrow_up": "<path d='M10 15.8V4.2M5 9.2L10 4.2l5 5'/>",
    "doc": "<path d='M5.2 2.8h6.3l3.3 3.3v11.1a1.2 1.2 0 0 1-1.2 1.2H5.2A1.2 1.2 0 0 1 4 17.2V4a1.2 1.2 0 0 1 1.2-1.2z'/><path d='M11.3 2.8v3.5h3.5M7 9.8h6M7 13h4.5'/>",
    "tray": "<path d='M3.8 4.5h12.4l1.3 7.3v4a1.2 1.2 0 0 1-1.2 1.2H3.7a1.2 1.2 0 0 1-1.2-1.2v-4z'/><path d='M2.6 11.8h4.5l1.2 2h3.4l1.2-2h4.5'/>",
    "unread": "<circle cx='10' cy='10' r='6.8'/><circle cx='10' cy='10' r='2.3' fill='currentColor' stroke='none'/>",
    "globe": "<circle cx='10' cy='10' r='7.2'/><path d='M2.9 10h14.2M10 2.8a11 11 0 0 1 0 14.4M10 2.8a11 11 0 0 0 0 14.4'/>",
}


def _ico(name: str, cls: str = "ico") -> str:
    return (
        f"<svg class='{cls}' viewBox='0 0 20 20' fill='none' stroke='currentColor' "
        f"stroke-width='1.65' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>"
        f"{_ICO[name]}</svg>"
    )


CSS = r"""
:root{
  --fs:17px;--lh:1.82;--width:740px;
  --bg:#F5F5F7;--sidebar-bg:#F2F2F7;--surface:#FFFFFF;--read-bg:#F3F3F6;
  --surface-alt:rgba(118,118,128,.11);--surface-hover:rgba(118,118,128,.08);
  --ink:#1D1D1F;--ink-2:#515154;--muted:#86868B;
  --border:rgba(0,0,0,.08);--border-strong:rgba(0,0,0,.14);
  --accent:#007AFF;--accent-hover:#0066D6;--accent-soft:rgba(0,122,255,.10);
  --codebg:#F2F2F7;--mark:#FFE58F;
  --topbar-bg:rgba(255,255,255,.78);--shadow:0 12px 36px rgba(0,0,0,.14);
  --card-shadow:0 1px 3px rgba(0,0,0,.04);
  --seg-thumb:#FFFFFF;--seg-thumb-ink:#1D1D1F;
  --genre-bg:rgba(118,118,128,.11);--genre-fg:#48484A;
  --topic-bg:rgba(0,122,255,.09);--topic-fg:#0066CC;
  --entity-bg:rgba(255,149,0,.11);--entity-fg:#A85400;
  --bi-bg:rgba(52,199,89,.12);--bi-fg:#1D7A37;
  --star-on:#FF9F0A;--ok:#1E8E3E;--ok-soft:rgba(52,199,89,.12);
}
[data-theme=sepia]{
  --bg:#F4EDE2;--sidebar-bg:#EFE7DB;--surface:#FCF8F1;--read-bg:#EFE7DA;
  --surface-alt:rgba(92,75,55,.09);--surface-hover:rgba(92,75,55,.07);
  --ink:#2C251D;--ink-2:#5D5245;--muted:#8C7F6E;
  --border:rgba(68,52,32,.10);--border-strong:rgba(68,52,32,.18);
  --accent:#0A6B82;--accent-hover:#085568;--accent-soft:rgba(10,107,130,.11);
  --codebg:#EDE4D6;--mark:#F3DC94;
  --topbar-bg:rgba(244,237,226,.82);--shadow:0 12px 36px rgba(42,36,29,.15);
  --card-shadow:0 1px 3px rgba(42,36,29,.05);
  --seg-thumb:#FCF8F1;--seg-thumb-ink:#2C251D;
  --genre-bg:rgba(92,75,55,.10);--genre-fg:#5D5245;
  --topic-bg:rgba(10,107,130,.10);--topic-fg:#0A6B82;
  --entity-bg:rgba(184,107,0,.11);--entity-fg:#9A4E12;
  --bi-bg:rgba(32,107,71,.11);--bi-fg:#206B47;
  --star-on:#C97A00;--ok:#206B47;--ok-soft:rgba(32,107,71,.12);
}
[data-theme=dark]{
  --bg:#0D0D0F;--sidebar-bg:#161618;--surface:#1C1C1E;--read-bg:#141416;
  --surface-alt:rgba(118,118,128,.24);--surface-hover:rgba(255,255,255,.07);
  --ink:#F5F5F7;--ink-2:#AEAEB2;--muted:#8E8E93;
  --border:rgba(255,255,255,.10);--border-strong:rgba(255,255,255,.18);
  --accent:#0A84FF;--accent-hover:#409CFF;--accent-soft:rgba(10,132,255,.18);
  --codebg:#242426;--mark:#5C4B14;
  --topbar-bg:rgba(28,28,30,.78);--shadow:0 14px 40px rgba(0,0,0,.55);
  --card-shadow:0 1px 3px rgba(0,0,0,.28);
  --seg-thumb:#3A3A3C;--seg-thumb-ink:#F5F5F7;
  --genre-bg:rgba(142,142,147,.18);--genre-fg:#C7C7CC;
  --topic-bg:rgba(10,132,255,.18);--topic-fg:#64B5FF;
  --entity-bg:rgba(255,159,10,.18);--entity-fg:#FFB340;
  --bi-bg:rgba(48,209,88,.16);--bi-fg:#4CD964;
  --star-on:#FFD60A;--ok:#30D158;--ok-soft:rgba(48,209,88,.16);
}
*{box-sizing:border-box}
html{scroll-behavior:smooth;-webkit-text-size-adjust:100%;overflow-x:clip}
body{
  margin:0;background:var(--bg);color:var(--ink);font-size:var(--fs);line-height:var(--lh);
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","SF Pro Display","PingFang SC","Hiragino Sans GB","Noto Sans SC",sans-serif;
  -webkit-font-smoothing:antialiased;overflow-x:clip;
}
[data-font=serif] body{
  font-family:"Songti SC","STSong","Noto Serif SC",Georgia,"Times New Roman",serif;
}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
button,input,select{font-family:inherit}
:focus-visible{outline:none;box-shadow:0 0 0 3px var(--accent-soft)}
mark{background:var(--mark);color:inherit;padding:0 2px;border-radius:3px}
.num{font-variant-numeric:tabular-nums}
.ico{width:16px;height:16px;flex:0 0 auto;display:inline-block}
.ico-xs{width:13px;height:13px;flex:0 0 auto;display:inline-block}
@keyframes mdr-spin{to{transform:rotate(360deg)}}
@media(prefers-reduced-motion:reduce){*{transition:none !important;animation:none !important;scroll-behavior:auto !important}}

#progress{position:fixed;top:0;left:0;height:2px;background:var(--accent);width:0;z-index:85;pointer-events:none}

/* Topbar (Apple Translucent Unified Toolbar) */
header.top{
  position:sticky;top:0;z-index:50;height:52px;
  background:var(--topbar-bg);
  backdrop-filter:saturate(180%) blur(20px);-webkit-backdrop-filter:saturate(180%) blur(20px);
  border-bottom:1px solid var(--border);
}
.top-inner{
  width:100%;height:100%;padding:0 20px;
  display:flex;align-items:center;gap:10px;
}
.top-inner.read-top-inner{
  max-width:1180px;margin:0 auto;padding:0 24px;justify-content:space-between;
}
.tb-btn{
  height:32px;padding:0 10px;border:1px solid transparent;border-radius:8px;
  background:transparent;color:var(--ink-2);cursor:pointer;font-size:.82rem;font-weight:500;
  display:inline-flex;align-items:center;gap:5px;white-space:nowrap;text-decoration:none;
  transition:background .15s,color .15s,border-color .15s,opacity .15s;
}
.tb-btn:hover{background:var(--surface-hover);color:var(--ink);text-decoration:none}
.tb-btn:disabled{opacity:.5;cursor:wait}
.tb-btn.ico-only{width:32px;padding:0;justify-content:center}
.tb-btn.tinted{
  background:var(--accent-soft);color:var(--accent);border-radius:999px;padding:0 12px;
}
.tb-btn.tinted:hover{background:color-mix(in srgb,var(--accent-soft) 72%,var(--accent) 14%);color:var(--accent)}
.tb-btn.primary{
  background:var(--accent);color:#fff;border-radius:999px;padding:0 13px;
}
.tb-btn.primary:hover{background:var(--accent-hover);color:#fff}
.tb-btn.busy{color:var(--accent)}
.tb-btn.busy svg{animation:mdr-spin .9s linear infinite}
.tb-btn.star-btn{width:auto;height:32px;padding:0 10px;font-size:.82rem;line-height:normal}
.tb-btn.star-btn.on{color:var(--star-on);background:color-mix(in srgb,var(--star-on) 12%,transparent)}
.tb-btn.star-btn.on svg{fill:currentColor}
#art-read-btn.on{color:var(--ok);background:var(--ok-soft)}
.tb-back{
  height:32px;padding:0 10px 0 4px;border-radius:8px;color:var(--accent);font-size:.86rem;font-weight:500;
  display:inline-flex;align-items:center;gap:3px;white-space:nowrap;text-decoration:none;min-width:0;
  transition:background .15s;
}
.tb-back:hover{background:var(--surface-hover);text-decoration:none}
.tb-back span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.read-top-mid{
  font-size:.79rem;font-weight:500;color:var(--muted);white-space:nowrap;
  background:var(--surface-alt);padding:3px 11px;border-radius:999px;
}
.brand{
  font-weight:700;font-size:.98rem;color:var(--ink);white-space:nowrap;
  letter-spacing:-.015em;display:inline-flex;align-items:center;gap:8px;flex:0 0 auto;
}
.brand-logo{width:22px;height:22px;display:block;flex:0 0 auto;border-radius:5px}
.brand:hover{text-decoration:none;color:var(--accent)}
.search-form{flex:1;max-width:420px;display:flex;align-items:center;position:relative;margin-left:8px}
.search-ico{
  position:absolute;left:10px;color:var(--muted);pointer-events:none;
  display:inline-flex;align-items:center;
}
.search-form input{
  width:100%;height:32px;padding:0 28px 0 32px;border:1px solid transparent;border-radius:10px;
  background:var(--surface-alt);color:var(--ink);font-size:.85rem;outline:none;
  transition:background .15s,border-color .15s,box-shadow .15s;
}
.search-form input::placeholder{color:var(--muted)}
.search-form input:focus{
  background:var(--surface);border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft);
}
.search-clear{
  position:absolute;right:6px;color:var(--muted);font-size:15px;line-height:1;
  padding:2px 5px;border:none;background:none;cursor:pointer;display:none;border-radius:50%;
}
.search-clear:hover{color:var(--ink)}
.search-clear.show{display:block}
.top-actions{margin-left:auto;display:flex;align-items:center;gap:4px;flex:0 0 auto}
.read-top-inner .top-actions{margin-left:0}
.sync-time{font-size:.74rem;color:var(--muted);white-space:nowrap;margin-right:2px}
.sync-err{color:#FF3B30 !important}
.rand-short{display:none}

/* Settings Popover & Apple Segmented Controls */
.pop-wrap{position:relative}
.popover{
  display:none;position:absolute;right:0;top:40px;width:280px;
  background:var(--topbar-bg);
  backdrop-filter:saturate(180%) blur(24px);-webkit-backdrop-filter:saturate(180%) blur(24px);
  border:1px solid var(--border);border-radius:14px;
  padding:12px 15px;box-shadow:var(--shadow);z-index:75;font-size:.84rem;
}
.popover.open{display:block}
.pop-row{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px solid var(--border)}
.pop-row:last-child{border-bottom:none;padding-bottom:0}
.pop-row:first-child{padding-top:2px}
.pop-row label{color:var(--muted);white-space:nowrap;font-weight:500}
.seg{display:inline-flex;background:var(--surface-alt);border-radius:8px;padding:2px;gap:2px}
.seg button{
  border:none;background:transparent;color:var(--ink-2);padding:4px 10px;font-size:.8rem;
  font-weight:500;cursor:pointer;border-radius:6px;transition:background .15s,color .15s,box-shadow .15s;
}
.seg button.on{
  background:var(--seg-thumb);color:var(--seg-thumb-ink);box-shadow:0 1px 3px rgba(0,0,0,.12);
}
.pop-row select{
  border:1px solid var(--border);border-radius:8px;background:var(--surface);color:var(--ink);
  padding:4px 8px;font-size:.81rem;
}

/* Home Workspace Layout (macOS Split View) */
.ws{
  display:grid;grid-template-columns:264px minmax(0,1fr);min-height:calc(100vh - 52px);
  align-items:start;
}
.ws.sb-collapsed{grid-template-columns:minmax(0,1fr)}
.ws.sb-collapsed aside.sb{display:none}

/* Sidebar */
aside.sb{
  position:sticky;top:52px;height:calc(100vh - 52px);overflow-y:auto;
  background:var(--sidebar-bg);border-right:1px solid var(--border);
  padding:14px 12px 32px;font-size:.84rem;line-height:1.45;scrollbar-width:thin;
}
.sb-mob-hd{display:none;align-items:center;justify-content:space-between;padding-bottom:12px;margin-bottom:12px;border-bottom:1px solid var(--border)}
.sb-sec{margin-bottom:18px}
.sb-hd{
  font-size:.74rem;font-weight:600;color:var(--muted);padding:0 10px 6px;
  display:flex;align-items:center;justify-content:space-between;letter-spacing:.01em;
}
.sb-list{display:flex;flex-direction:column;gap:2px}
.sb-item{
  width:100%;display:flex;align-items:center;justify-content:space-between;gap:8px;
  padding:6px 10px;border-radius:8px;border:none;background:transparent;
  color:var(--ink-2);cursor:pointer;text-align:left;font-size:.84rem;line-height:1.35;
  transition:background .12s,color .12s;
}
.sb-item:hover{background:var(--surface-hover);color:var(--ink)}
.sb-item.on{background:var(--accent-soft);color:var(--accent);font-weight:600}
.sb-item-l{display:flex;align-items:center;gap:8px;min-width:0;flex:1}
.sb-ico{width:15px;height:15px;color:var(--muted);flex:0 0 auto}
.sb-item.on .sb-ico{color:var(--accent)}
.sb-num{font-family:ui-monospace,"SF Mono",Menlo,monospace;font-size:.73rem;color:var(--muted);flex:0 0 auto;width:18px}
.sb-item.on .sb-num{color:var(--accent)}
.sb-name{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sb-cnt{font-size:.74rem;color:var(--muted);flex:0 0 auto}
.sb-item.on .sb-cnt{color:var(--accent)}

/* 3-Axis Tag Explorer in Sidebar */
.tag-grid-2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:5px;padding:0 4px}
.tag-wrap{display:flex;flex-wrap:wrap;gap:5px;padding:0 4px}
.sb-tag{
  display:inline-flex;align-items:center;justify-content:space-between;gap:4px;
  padding:4px 8px;border-radius:7px;border:1px solid var(--border);background:var(--surface);
  color:var(--ink-2);font-size:.76rem;cursor:pointer;max-width:100%;line-height:1.3;
  transition:border-color .12s,color .12s,background .12s;
}
.sb-tag:hover{border-color:var(--accent);color:var(--accent)}
.sb-tag.on{background:var(--accent);border-color:var(--accent);color:#fff}
.sb-tag .sn{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sb-tag .sc{font-size:.7rem;opacity:.7;flex:0 0 auto}
.sb-more-btn{
  margin:7px 4px 0;padding:3px 8px;border:none;background:transparent;
  color:var(--accent);font-size:.76rem;font-weight:500;cursor:pointer;
}
.sb-more-btn:hover{text-decoration:underline}
.entity-search{
  width:calc(100% - 8px);margin:0 4px 7px;height:30px;padding:0 10px;
  border:1px solid transparent;border-radius:8px;background:var(--surface-alt);
  color:var(--ink);font-size:.78rem;outline:none;transition:background .15s,border-color .15s,box-shadow .15s;
}
.entity-search::placeholder{color:var(--muted)}
.entity-search:focus{background:var(--surface);border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
.sb-details{margin-top:10px;padding:0 4px}
.sb-details summary{cursor:pointer;font-size:.76rem;color:var(--muted);padding:4px;user-select:none}
.sb-details summary:hover{color:var(--ink)}
.sb-empty-hint{font-size:.76rem;color:var(--muted);padding:4px 6px}

/* Mobile Quick Strip + Drawer Mask */
.mob-bar{display:none;gap:6px;align-items:center;margin-bottom:12px;flex-wrap:wrap}
.mob-chip{
  padding:5px 11px;border-radius:999px;border:1px solid var(--border);background:var(--surface);
  color:var(--ink-2);font-size:.8rem;font-weight:500;cursor:pointer;white-space:nowrap;
  display:inline-flex;align-items:center;gap:4px;
}
.mob-chip.on{background:var(--accent);border-color:var(--accent);color:#fff}
.mob-filter-btn{margin-left:auto;color:var(--ink)}
.drawer-mask{display:none;position:fixed;inset:0;background:rgba(0,0,0,.38);backdrop-filter:blur(3px);z-index:70}
.drawer-mask.open{display:block}

/* Main Feed Column (Apple Inset Grouped List) */
.feed-col{min-width:0;max-width:860px;width:100%;margin:0 auto;padding:20px 32px 88px}
.project-list h1{font-size:1.5rem;letter-spacing:-.02em;overflow-wrap:anywhere}
.project-list .item-row{align-items:center;text-decoration:none;box-shadow:none;min-height:56px}
.project-list .item-title{flex:1;overflow-wrap:anywhere}
.project-list .format{font-size:.75rem;font-weight:600;color:var(--muted)}
.project-title{overflow:hidden;white-space:nowrap;text-overflow:ellipsis;font-size:.9rem}
#project-frame{display:block;border:0;background:white;width:100%;height:calc(100vh - 52px);height:calc(100dvh - 52px)}
.filter-bar{
  display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;
  padding-bottom:10px;margin-bottom:6px;font-size:.82rem;
}
.filter-chips{display:flex;align-items:center;flex-wrap:wrap;gap:6px;min-width:0}
.res-cnt{color:var(--muted);margin-right:4px;font-weight:500}
.f-chip{
  display:inline-flex;align-items:center;gap:4px;padding:3px 9px;border-radius:999px;
  background:var(--accent-soft);color:var(--accent);font-size:.77rem;font-weight:500;border:none;cursor:pointer;
}
.f-chip:hover{opacity:.82}
.clear-btn{
  border:none;background:transparent;color:var(--muted);font-size:.77rem;cursor:pointer;padding:2px 6px;
}
.clear-btn:hover{color:var(--accent);text-decoration:underline}
.pill-btn{
  padding:5px 12px;border-radius:999px;border:1px solid var(--border);background:var(--surface);
  color:var(--ink-2);font-size:.8rem;font-weight:500;cursor:pointer;text-decoration:none;
  display:inline-flex;align-items:center;gap:5px;transition:border-color .15s,color .15s,background .15s;
}
.pill-btn:hover{border-color:var(--accent);color:var(--accent);text-decoration:none}
.pill-btn.on{background:var(--accent);color:#fff;border-color:var(--accent)}
.pill-btn.on:hover{background:var(--accent-hover);color:#fff;border-color:var(--accent-hover)}
.sort-btn{
  padding:4px 10px;border-radius:8px;border:none;background:var(--surface-alt);
  color:var(--ink-2);font-size:.78rem;font-weight:500;cursor:pointer;
  display:inline-flex;align-items:center;gap:4px;transition:background .15s,color .15s;
}
.sort-btn:hover{background:var(--surface-hover);color:var(--ink)}

/* Date groups & Article rows */
.group-hd{
  font-size:.8rem;font-weight:600;color:var(--muted);padding:18px 6px 8px;letter-spacing:.01em;
}
.group-hd:first-of-type{padding-top:4px}
.feed-list{
  background:var(--surface);border:1px solid var(--border);border-radius:14px;
  box-shadow:var(--card-shadow);overflow:hidden;
}
.item-row{
  display:flex;gap:16px;padding:16px 20px;border-bottom:1px solid var(--border);
  box-shadow:inset 3px 0 0 var(--accent);cursor:pointer;
  transition:background .14s;align-items:flex-start;
}
.item-row:last-child{border-bottom:none}
.item-row:hover{background:color-mix(in srgb,var(--accent-soft) 42%,var(--surface))}
.item-row:hover .item-title{color:var(--accent)}
.item-row.is-read{box-shadow:none;background:var(--read-bg)}
.item-row.is-read:hover{background:color-mix(in srgb,var(--accent-soft) 28%,var(--read-bg))}
.item-main{flex:1;min-width:0}
.item-top{
  display:flex;flex-wrap:wrap;align-items:center;gap:5px 8px;
  font-size:.75rem;color:var(--muted);margin-bottom:5px;
}
.unread-dot{width:7px;height:7px;border-radius:50%;background:var(--accent);flex:0 0 7px}
.read-pill{
  display:none;align-items:center;gap:2px;padding:0 6px;border-radius:5px;
  background:var(--surface-alt);color:var(--muted);font-size:.71rem;font-weight:500;line-height:1.5;
}
.item-row.is-read .unread-dot{display:none}
.item-row.is-read .read-pill{display:inline-flex}
.item-row.is-read .item-title{color:var(--muted);font-weight:400}
.item-row.is-read:hover .item-title{color:var(--ink-2)}
.item-row.is-read .item-sum{color:var(--muted);opacity:.72}
.item-row.is-read .item-tags{opacity:.66}
.item-row.is-read .item-thumb{opacity:.60;filter:grayscale(25%);transition:opacity .15s,filter .15s}
.item-row.is-read:hover .item-thumb{opacity:.9;filter:none}
.zone-link{color:var(--ink-2);font-weight:500;cursor:pointer;border:none;background:none;padding:0;font-size:.75rem}
.zone-link:hover{color:var(--accent);text-decoration:underline}
.coll-badge{
  display:inline-flex;align-items:center;gap:3px;padding:1px 7px;border-radius:5px;
  background:var(--surface-alt);color:var(--ink-2);font-size:.72rem;font-weight:500;
  border:1px solid transparent;cursor:pointer;line-height:1.45;
}
.coll-badge:hover{color:var(--accent);border-color:var(--accent)}
.genre-badge{
  padding:1px 7px;border-radius:5px;background:var(--genre-bg);color:var(--genre-fg);
  font-size:.72rem;font-weight:600;border:1px solid transparent;cursor:pointer;line-height:1.45;
}
.genre-badge:hover{border-color:var(--accent);text-decoration:none}
.bi-badge{
  padding:1px 7px;border-radius:5px;background:var(--bi-bg);color:var(--bi-fg);
  font-size:.72rem;font-weight:500;border:1px solid transparent;cursor:pointer;line-height:1.45;
}
.bi-badge:hover{border-color:var(--accent)}
.item-title{
  font-size:1.02rem;font-weight:600;line-height:1.42;letter-spacing:-.01em;color:var(--ink);
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;
}
.item-title:hover{color:var(--accent);text-decoration:none}
.item-sum{
  margin:5px 0 0;font-size:.86rem;line-height:1.55;color:var(--ink-2);
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;
}
.item-foot{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;margin-top:9px}
.item-tags{display:flex;flex-wrap:wrap;gap:5px;align-items:center}
.tag-pill{
  font-size:.73rem;padding:1px 7px;border-radius:5px;cursor:pointer;
  text-decoration:none;border:1px solid transparent;line-height:1.45;font-weight:500;
}
.tag-pill:hover{border-color:var(--accent);text-decoration:none}
.tag-pill.on,.genre-badge.on,.coll-badge.on,.bi-badge.on{
  background:var(--accent) !important;color:#fff !important;border-color:var(--accent) !important;
}
.ax-genre{background:var(--genre-bg);color:var(--genre-fg)}
.ax-topic{background:var(--topic-bg);color:var(--topic-fg)}
.ax-entity{background:var(--entity-bg);color:var(--entity-fg)}
.ax-other{background:transparent;color:var(--muted);border-color:var(--border)}
.tag-extra{font-size:.72rem;color:var(--muted)}
.item-meta-end{font-size:.74rem;color:var(--muted);display:flex;flex-wrap:wrap;gap:8px;margin-left:auto}
.item-side{display:flex;flex-direction:column;align-items:flex-end;gap:8px;flex:0 0 auto}
.item-thumb{
  width:96px;height:68px;border-radius:10px;object-fit:cover;
  border:1px solid var(--border);background:var(--surface-alt);display:block;
}
.star-btn{
  width:28px;height:28px;border:none;border-radius:7px;background:transparent;color:var(--muted);
  cursor:pointer;padding:0;display:inline-flex;align-items:center;justify-content:center;
  transition:background .15s,color .15s;
}
.star-btn:hover{background:var(--surface-hover);color:var(--star-on)}
.star-btn.on{color:var(--star-on)}
.star-btn.on svg{fill:currentColor}

.load-more-wrap{display:flex;justify-content:center;margin:24px 0 8px}
.load-more-btn{
  padding:8px 22px;border-radius:999px;border:1px solid var(--border);background:var(--surface);
  color:var(--ink);font-size:.84rem;font-weight:500;cursor:pointer;box-shadow:var(--card-shadow);
  transition:border-color .15s,color .15s;
}
.load-more-btn:hover{border-color:var(--accent);color:var(--accent)}
.load-more-btn:disabled{opacity:.6;cursor:wait}
.empty-box{
  background:var(--surface);border:1px solid var(--border);border-radius:16px;
  padding:44px 22px;text-align:center;color:var(--muted);font-size:.9rem;box-shadow:var(--card-shadow);
}
.done-ico{
  width:46px;height:46px;border-radius:50%;margin:0 auto 14px;
  background:var(--ok-soft);color:var(--ok);display:flex;align-items:center;justify-content:center;
}
.done-ico svg{width:24px;height:24px}

/* Reader Detail View (Apple Safari Reader / Books) */
.read-shell{
  max-width:1180px;margin:0 auto;padding:24px 24px 96px;
  display:grid;grid-template-columns:minmax(0,1fr);justify-items:center;gap:36px;
}
.read-shell.has-toc{
  grid-template-columns:minmax(0,1fr) 236px;align-items:start;justify-items:stretch;
}
.read-col{width:100%;max-width:var(--width);margin:0 auto;min-width:0}

.art-card{
  background:var(--surface);border:1px solid var(--border);border-radius:18px;
  padding:38px 46px;overflow-wrap:break-word;box-shadow:var(--card-shadow);
}
.art-head{margin-bottom:24px;padding-bottom:18px;border-bottom:1px solid var(--border)}
.art-crumbs{
  display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;
  margin-bottom:12px;font-size:.79rem;color:var(--muted);
}
.art-crumb-link{color:var(--ink-2);font-weight:500;display:inline-flex;align-items:center;gap:4px}
.art-crumb-link:hover{color:var(--accent);text-decoration:none}
.art-crumb-sep{opacity:.45;user-select:none}
.art-head h1{
  margin:0 0 8px;font-size:1.8rem;line-height:1.28;letter-spacing:-.025em;
  color:var(--ink);font-weight:700;
}
.art-orig-title{margin:0 0 12px;font-size:.96rem;line-height:1.45;color:var(--muted)}
.art-meta{font-size:.82rem;color:var(--muted);display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center}
.art-tags{display:flex;flex-wrap:wrap;gap:6px;margin-top:12px}

/* Bilingual Segmented Control */
.lang-bar{margin-bottom:22px;display:flex;justify-content:flex-start}
.lang-seg{
  display:inline-flex;background:var(--surface-alt);border-radius:9px;padding:3px;gap:2px;
}
.lang-seg button{
  border:none;background:transparent;color:var(--ink-2);padding:5px 12px;font-size:.8rem;
  font-weight:500;cursor:pointer;border-radius:7px;transition:background .15s,color .15s,box-shadow .15s;
}
.lang-seg button.on{
  background:var(--seg-thumb);color:var(--seg-thumb-ink);box-shadow:0 1px 3px rgba(0,0,0,.12);
}
#art-root[data-lang-mode=zh] [data-lang-section=orig],
#art-root[data-lang-mode=zh] .bilingual-divider,
#art-root[data-lang-mode=zh] .toc-link[data-lang=orig]{display:none}
#art-root[data-lang-mode=orig] [data-lang-section=zh],
#art-root[data-lang-mode=orig] .bilingual-divider,
#art-root[data-lang-mode=orig] .toc-link[data-lang=zh]{display:none}
.bilingual-divider{border:none;border-top:1px dashed var(--border-strong);margin:2.2em 0}

/* Article Typography */
article.body{font-size:var(--fs);line-height:var(--lh);color:var(--ink)}
article.body > :first-child{margin-top:0}
article.body p{margin:0 0 1.12em}
article.body h1{font-size:1.42em;line-height:1.32;letter-spacing:-.015em;margin:1.7em 0 .65em}
article.body h2{font-size:1.22em;line-height:1.38;letter-spacing:-.01em;margin:1.75em 0 .6em;padding-bottom:6px;border-bottom:1px solid var(--border)}
article.body h3{font-size:1.08em;line-height:1.42;margin:1.45em 0 .5em}
article.body ul,article.body ol{padding-left:1.5em;margin:0 0 1.12em}
article.body li{margin:.35em 0}
article.body blockquote{
  margin:1.15em 0;padding:10px 16px;border-left:3px solid var(--accent);
  background:color-mix(in srgb,var(--accent-soft) 42%,transparent);
  color:var(--ink-2);border-radius:0 10px 10px 0;
}
article.body blockquote p:last-child{margin-bottom:0}
article.body hr{border:none;border-top:1px solid var(--border);margin:1.9em 0}
article.body code{
  font-family:ui-monospace,"SF Mono",Menlo,Consolas,monospace;font-size:.86em;
  background:var(--codebg);padding:2px 5px;border-radius:5px;
}
article.body pre{
  position:relative;background:var(--codebg);padding:15px 16px;border-radius:11px;
  overflow-x:auto;margin:1.25em 0;border:1px solid var(--border);line-height:1.55;
}
article.body pre code{background:none;padding:0;font-size:.84em}
.copy-btn{
  position:absolute;top:8px;right:8px;padding:3px 9px;font-size:.73rem;font-weight:500;
  border:1px solid var(--border);border-radius:7px;background:var(--surface);
  color:var(--muted);cursor:pointer;opacity:.9;
}
.copy-btn:hover{opacity:1;color:var(--accent);border-color:var(--accent)}
.table-wrap{overflow-x:auto;margin:1.25em 0;border:1px solid var(--border);border-radius:10px}
article.body table{border-collapse:collapse;width:100%;font-size:.9em;margin:0}
article.body th,article.body td{border-bottom:1px solid var(--border);border-right:1px solid var(--border);padding:8px 11px;text-align:left}
article.body th:last-child,article.body td:last-child{border-right:none}
article.body tr:last-child td{border-bottom:none}
article.body th{background:var(--codebg);font-weight:600}
article.body img{
  max-width:100%;height:auto;border-radius:10px;margin:1.2em auto;display:block;
  cursor:zoom-in;border:1px solid var(--border);
}

/* Collection quick list, Random Bar & Pager */
.coll-box{
  margin-top:16px;background:var(--surface);border:1px solid var(--border);
  border-radius:14px;padding:13px 18px;font-size:.85rem;box-shadow:var(--card-shadow);
}
.coll-box summary{cursor:pointer;font-weight:600;color:var(--ink);display:flex;align-items:center;gap:6px;list-style:none}
.coll-list{margin:10px 0 0;padding-left:18px;display:flex;flex-direction:column;gap:5px}
.coll-list a{color:var(--ink-2)}
.coll-list a.cur{color:var(--accent);font-weight:600}

.random-bar{
  margin-top:18px;padding:16px 20px;border-radius:14px;
  background:var(--surface);border:1px solid var(--border);box-shadow:var(--card-shadow);
  display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:14px;
}
.random-bar-info{display:flex;flex-direction:column;gap:2px;font-size:.82rem;color:var(--muted)}
.random-bar-info strong{color:var(--ink);font-size:.9rem;font-weight:600;display:inline-flex;align-items:center;gap:6px}
.random-bar-info strong svg{color:var(--accent)}
.random-bar-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap}

.pager{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:18px}
.pager a{
  background:var(--surface);border:1px solid var(--border);border-radius:14px;
  padding:14px 16px;color:var(--ink);text-decoration:none;font-size:.85rem;font-weight:500;
  display:block;box-shadow:var(--card-shadow);transition:border-color .15s;
}
.pager a:hover{border-color:var(--accent)}
.pager .pdir{font-size:.74rem;color:var(--muted);display:block;margin-bottom:4px;font-weight:400}
.pager .next{text-align:right}

/* Sticky Sidebar TOC (Apple Documentation Style) */
aside.toc-rail{
  position:sticky;top:70px;max-height:calc(100vh - 96px);overflow-y:auto;
  padding:6px 0 12px;border-left:1px solid var(--border);font-size:.79rem;line-height:1.5;
}
.toc-title{font-weight:600;color:var(--muted);margin:0 0 8px 14px;font-size:.74rem;letter-spacing:.02em}
.toc-link{
  display:block;padding:4px 10px 4px 14px;margin-left:-1px;border-left:2px solid transparent;
  color:var(--muted);text-decoration:none;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  transition:color .12s,border-color .12s;
}
.toc-link:hover{color:var(--ink);text-decoration:none}
.toc-link.on{color:var(--accent);border-left-color:var(--accent);font-weight:600}
.toc-l2{padding-left:22px}
.toc-l3{padding-left:32px;font-size:.76rem}

/* Floating actions & Mobile TOC Drawer */
.fab-stack{position:fixed;right:18px;bottom:22px;z-index:45;display:flex;flex-direction:column;gap:8px;align-items:center}
.fab{
  width:38px;height:38px;padding:0;border-radius:50%;border:1px solid var(--border);
  background:var(--topbar-bg);backdrop-filter:saturate(180%) blur(16px);-webkit-backdrop-filter:saturate(180%) blur(16px);
  color:var(--ink);box-shadow:0 4px 16px rgba(0,0,0,.12);
  cursor:pointer;display:inline-flex;align-items:center;justify-content:center;
  transition:opacity .18s,transform .18s,border-color .15s,color .15s;
}
.fab:hover{border-color:var(--accent);color:var(--accent)}
#toc-fab{display:none;width:auto;padding:0 13px;border-radius:999px;gap:5px;font-size:.8rem;font-weight:500}
#top-fab{opacity:0;pointer-events:none;transform:translateY(8px)}
#top-fab.show{opacity:1;pointer-events:auto;transform:translateY(0)}
.drawer{
  position:fixed;right:0;top:0;bottom:0;width:min(300px,84vw);background:var(--surface);
  z-index:75;padding:18px 16px;overflow-y:auto;transform:translateX(100%);
  transition:transform .22s ease;border-left:1px solid var(--border);
}
.drawer.open{transform:translateX(0)}
.drawer-hd{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}

/* Image Lightbox */
.lb{
  display:none;position:fixed;inset:0;z-index:95;background:rgba(10,12,16,.92);
  flex-direction:column;align-items:center;justify-content:center;padding:16px;
}
.lb.open{display:flex}
.lb-stage{position:relative;flex:1;width:100%;display:flex;align-items:center;justify-content:center;min-height:0}
.lb img{max-width:94vw;max-height:82vh;object-fit:contain;border-radius:8px;box-shadow:0 12px 40px rgba(0,0,0,.5);user-select:none}
.lb-bar{
  width:100%;max-width:960px;display:flex;align-items:center;justify-content:space-between;
  color:#e5e7eb;font-size:.84rem;padding:8px 4px;gap:12px;
}
.lb-cap{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;text-align:center}
.lb-btn{
  border:1px solid rgba(255,255,255,.22);background:rgba(255,255,255,.1);color:#fff;
  border-radius:8px;padding:6px 12px;cursor:pointer;font-size:.84rem;
}
.lb-btn:hover{background:rgba(255,255,255,.22)}
.lb-nav{
  position:fixed;top:50%;transform:translateY(-50%);width:42px;height:56px;
  border-radius:10px;border:1px solid rgba(255,255,255,.2);background:rgba(0,0,0,.45);
  color:#fff;font-size:20px;cursor:pointer;z-index:98;
}
.lb-prev{left:14px}.lb-next{right:14px}

/* Responsive Breakpoints */
@media(max-width:1100px){
  .read-shell.has-toc{grid-template-columns:minmax(0,1fr)}
  aside.toc-rail{display:none}
  #toc-fab{display:inline-flex}
}
@media(max-width:1023px){
  .top-inner{padding:0 14px;gap:8px}
  .top-inner.read-top-inner{padding:0 14px}
  .sb-toggle{display:none}
  .ws{grid-template-columns:minmax(0,1fr)}
  .feed-col{padding:14px 14px 76px}
  .mob-bar{display:flex}
  aside.sb{
    display:block !important;position:fixed;left:0;top:0;bottom:0;width:min(316px,86vw);
    height:100vh;z-index:80;padding:16px 14px 32px;border-right:1px solid var(--border);
    transform:translateX(-100%);transition:transform .22s ease;box-shadow:var(--shadow);
  }
  aside.sb.open{transform:translateX(0)}
  .sb-mob-hd{display:flex}
}
@media(max-width:640px){
  .top-inner{padding:0 12px;gap:6px}
  .top-inner.read-top-inner{padding:0 10px;gap:4px}
  .brand-txt{display:none}
  .search-form{margin-left:2px}
  .sync-time{display:none}
  #sync-btn .tb-lbl{display:none}
  #sync-btn{width:32px;padding:0;justify-content:center}
  .rand-full{display:none}
  .rand-short{display:inline}
  #random-btn{padding:0 10px}
  .read-top-mid{display:none}
  .tb-back{max-width:108px;padding:0 6px 0 2px;font-size:.84rem}
  #art-read-btn .tb-lbl,#art-star .tb-lbl,.orig-link .tb-lbl{display:none}
  #art-read-btn,#art-star,.orig-link{width:32px;padding:0;justify-content:center}
  #random-next-top{padding:0 10px;font-size:.79rem}
  .read-shell{padding:14px 12px 84px}
  .item-row{padding:14px 14px;gap:12px}
  .item-thumb{width:76px;height:56px}
  .item-meta-end{margin-left:0;width:100%}
  .art-card{padding:22px 18px;border-radius:14px}
  .art-head h1{font-size:1.42rem}
  .random-bar{padding:14px 15px}
  .random-bar-actions{width:100%}
  .random-bar-actions .pill-btn{flex:1;justify-content:center}
  .pager{grid-template-columns:1fr}
  .pager .next{text-align:left}
  .lb-nav{width:34px;height:44px;font-size:16px}
}
@media(max-width:440px){
  .mob-bar:has(a){gap:4px}
  .mob-bar:has(a) .mob-chip{padding:7px 6px}
}
"""

JS = r"""
(function(){
  var d=document.documentElement;
  var SET_KEY='reader-settings-v2';
  var STATE_KEY='mdr-state-v2';
  var SB_COLL_KEY='mdr-sb-collapsed';
  var LANG_KEY='mdr-lang-mode';

  function loadJSON(k,def){try{return JSON.parse(localStorage.getItem(k)||'null')||def;}catch(e){return def;}}
  function saveJSON(k,v){try{localStorage.setItem(k,JSON.stringify(v));}catch(e){}}
  function escHtml(x){return String(x||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}
  var STAR_SVG='<svg class="ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 2.7l2.25 4.56 5.03.73-3.64 3.55.86 5.01L10 14.18l-4.5 2.37.86-5.01L2.72 7.99l5.03-.73z"/></svg>';
  var FOLDER_SVG='<svg class="ico-xs" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.8 5.8a1.5 1.5 0 0 1 1.5-1.5h3.3l1.6 1.7h6.5a1.5 1.5 0 0 1 1.5 1.5v7.2a1.5 1.5 0 0 1-1.5 1.5H4.3a1.5 1.5 0 0 1-1.5-1.5z"/></svg>';
  var SORT_SVG='<svg class="ico-xs" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6.8 4.2v11.6M4 7l2.8-2.8L9.6 7M13.2 15.8V4.2M10.4 13l2.8 2.8L16 13"/></svg>';

  // ---- 1. Typography & Theme Settings ----
  var s=loadJSON(SET_KEY,{theme:'light',font:'sans',fs:'17',lh:'1.82',width:'740px'});
  function applySettings(){
    d.dataset.theme=s.theme||'light';
    d.dataset.font=s.font||'sans';
    d.style.setProperty('--fs',(s.fs||'17')+'px');
    d.style.setProperty('--lh',s.lh||'1.82');
    d.style.setProperty('--width',s.width||'740px');
    document.querySelectorAll('[data-set-theme]').forEach(function(b){b.classList.toggle('on',b.dataset.setTheme===s.theme);});
    document.querySelectorAll('[data-set-font]').forEach(function(b){b.classList.toggle('on',b.dataset.setFont===s.font);});
    var efs=document.getElementById('set-fs'); if(efs)efs.value=s.fs||'17';
    var elh=document.getElementById('set-lh'); if(elh)elh.value=s.lh||'1.82';
    var ew=document.getElementById('set-width'); if(ew)ew.value=s.width||'740px';
  }
  applySettings();

  var aaBtn=document.getElementById('aa-btn');
  var aaPop=document.getElementById('aa-pop');
  if(aaBtn&&aaPop){
    aaBtn.addEventListener('click',function(e){e.stopPropagation();aaPop.classList.toggle('open');});
    aaPop.addEventListener('click',function(e){e.stopPropagation();});
    document.addEventListener('click',function(){aaPop.classList.remove('open');});
  }
  document.querySelectorAll('[data-set-theme]').forEach(function(b){
    b.addEventListener('click',function(){s.theme=b.dataset.setTheme;saveJSON(SET_KEY,s);applySettings();});
  });
  document.querySelectorAll('[data-set-font]').forEach(function(b){
    b.addEventListener('click',function(){s.font=b.dataset.setFont;saveJSON(SET_KEY,s);applySettings();});
  });
  [['set-fs','fs'],['set-lh','lh'],['set-width','width']].forEach(function(pair){
    var el=document.getElementById(pair[0]);
    if(el)el.addEventListener('change',function(){s[pair[1]]=el.value;saveJSON(SET_KEY,s);applySettings();});
  });

  // ---- 2. Sync Button ----
  var syncBtn=document.getElementById('sync-btn');
  var syncLbl=document.getElementById('sync-label');
  if(syncBtn){
    var syncTimer=null;
    function setBusy(b,txt){
      syncBtn.disabled=b;syncBtn.classList.toggle('busy',b);
      var sl=syncBtn.querySelector('.tb-lbl');
      if(sl)sl.textContent=b?'同步中…':'同步';
      if(syncLbl&&txt!==undefined)syncLbl.textContent=txt;
    }
    function poll(prevFin){
      if(syncTimer)clearTimeout(syncTimer);
      syncTimer=setTimeout(function(){
        fetch('/api/sync-status',{credentials:'same-origin'})
          .then(function(r){return r.json();})
          .then(function(j){
            var finNow=Number(j.finished_at||0);
            if(j.state==='syncing'){
              var prog=(j.summary||'').replace(/^正在/,'');
              if(prog.length>16)prog=prog.slice(0,16)+'…';
              setBusy(true,prog||'同步中…');
              if(finNow>prevFin){location.reload();return;}
              poll(prevFin);
            }else if(j.state==='error'){
              setBusy(false,'失败');if(syncLbl)syncLbl.classList.add('sync-err');
            }else{
              if(syncLbl)syncLbl.classList.remove('sync-err');
              setBusy(false,j.label||'已同步');
              if(finNow>prevFin)location.reload();
            }
          }).catch(function(){setBusy(false,'重试');});
      },1500);
    }
    if(syncBtn.dataset.state==='syncing'){setBusy(true,'同步中…');poll(Number(syncBtn.dataset.fin||0));}
    syncBtn.addEventListener('click',function(){
      var prevFin=Number(syncBtn.dataset.fin||0);
      if(syncLbl)syncLbl.classList.remove('sync-err');
      setBusy(true,'触发中…');
      fetch('/api/sync',{method:'POST',credentials:'same-origin',headers:{'X-Requested-With':'md-reader'}})
        .then(function(r){return r.json();})
        .then(function(j){
          if(!j.ok){setBusy(false,'失败');if(syncLbl)syncLbl.classList.add('sync-err');}
          else{setBusy(true,'同步中…');poll(prevFin);}
        }).catch(function(){setBusy(false,'错误');});
    });
  }

  // ---- 3. Cross-Device Reading State (LWW + localStorage + /api/state) ----
  var stateObj=loadJSON(STATE_KEY,null);
  if(!stateObj||typeof stateObj!=='object'){
    stateObj={version:1,updated_at:0,read:{},star:{},pos:{}};
    var oldR=loadJSON('reader-read-v1',null);
    var oldS=loadJSON('reader-star-v1',null);
    var oldP=loadJSON('reader-pos-v1',null);
    var now0=Date.now();
    if(oldR){Object.keys(oldR).forEach(function(k){if(oldR[k])stateObj.read[k]={v:true,ts:Number(oldR[k])||now0};});}
    if(oldS){Object.keys(oldS).forEach(function(k){if(oldS[k])stateObj.star[k]={v:true,ts:Number(oldS[k])||now0};});}
    if(oldP){Object.keys(oldP).forEach(function(k){if(typeof oldP[k]==='number')stateObj.pos[k]={v:oldP[k],ts:now0};});}
    saveJSON(STATE_KEY,stateObj);
  }
  stateObj.read=stateObj.read||{};
  stateObj.star=stateObj.star||{};
  stateObj.pos=stateObj.pos||{};

  function getBucketBool(bucket,id,sid){
    var rs=sid?bucket[sid]:null;
    var ri=(id&&id!==sid)?bucket[id]:null;
    if(rs&&ri)return !!((rs.ts||0)>=(ri.ts||0)?rs.v:ri.v);
    var r=rs||ri;
    return !!(r&&r.v);
  }
  function getPosVal(id,sid){
    var rs=sid?stateObj.pos[sid]:null;
    var ri=(id&&id!==sid)?stateObj.pos[id]:null;
    var r=(rs&&ri)?((rs.ts||0)>=(ri.ts||0)?rs:ri):(rs||ri);
    return r&&typeof r.v==='number'?r.v:0;
  }
  function mergeRemoteState(remote){
    if(!remote||typeof remote!=='object')return false;
    var localNewer=false;
    ['read','star','pos'].forEach(function(b){
      var lb=stateObj[b]; var rb=remote[b]||{};
      Object.keys(rb).forEach(function(k){
        var rr=rb[k]; var lr=lb[k];
        if(!lr||(rr.ts||0)>=(lr.ts||0)){lb[k]=rr;}
      });
      Object.keys(lb).forEach(function(k){
        var lr=lb[k]; var rr=rb[k];
        if(!rr||(lr.ts||0)>(rr.ts||0)){localNewer=true;}
      });
    });
    saveJSON(STATE_KEY,stateObj);
    return localNewer;
  }
  var lastStateReq=Promise.resolve();
  function pushStatePatch(patch,keepalive){
    try{
      var p=fetch('/api/state',{
        method:'POST',credentials:'same-origin',keepalive:!!keepalive,
        headers:{'Content-Type':'application/json','X-Requested-With':'md-reader'},
        body:JSON.stringify(patch)
      }).catch(function(){});
      lastStateReq=p;
      return p;
    }catch(e){return Promise.resolve();}
  }
  function setMark(bname,id,sid,val){
    var key=sid||id;
    if(!key)return Promise.resolve();
    var rec={v:!!val,ts:Date.now()};
    stateObj[bname][key]=rec;
    saveJSON(STATE_KEY,stateObj);
    var patch={};patch[bname]={};patch[bname][key]=rec;
    return pushStatePatch(patch,false);
  }

  function paintRowStates(){
    document.querySelectorAll('.item-row[data-id]').forEach(function(row){
      var id=row.dataset.id; var sid=row.dataset.sid;
      row.classList.toggle('is-read',getBucketBool(stateObj.read,id,sid));
      var sb=row.querySelector('.star-btn');
      if(sb){
        var on=getBucketBool(stateObj.star,id,sid);
        sb.classList.toggle('on',on);
        sb.title=on?'取消星标':'加入星标';
        sb.setAttribute('aria-pressed',on?'true':'false');
      }
    });
  }
  paintRowStates();

  var refreshFeedAfterSync=null;
  function updateBadgeCounts(counts){
    if(!counts)return;
    ['all','inbox','unread','star','bilingual'].forEach(function(k){
      var el=document.getElementById('cnt-'+k);
      if(el&&counts[k]!==undefined)el.textContent=String(counts[k]);
    });
  }

  // Pull server state immediately and on bfcache restore
  function pullServerState(isRestore){
    fetch('/api/state',{credentials:'same-origin'})
      .then(function(r){return r.ok?r.json():null;})
      .then(function(j){
        if(!j||!j.ok||!j.state)return;
        var hadLocalNewer=mergeRemoteState(j.state);
        paintRowStates();
        syncArtButtons();
        if(hadLocalNewer){
          pushStatePatch({read:stateObj.read,star:stateObj.star,pos:stateObj.pos},false).then(function(){
            if(refreshFeedAfterSync)refreshFeedAfterSync();
          });
        }else if(isRestore&&refreshFeedAfterSync){
          refreshFeedAfterSync();
        }
      }).catch(function(){});
  }
  pullServerState(false);
  window.addEventListener('pageshow',function(e){if(e.persisted)pullServerState(true);});

  function syncArtButtons(){
    var artRoot=document.getElementById('art-root');
    if(!artRoot)return;
    var artId=artRoot.dataset.id, artSid=artRoot.dataset.sid;
    var artStar=document.getElementById('art-star');
    var artRead=document.getElementById('art-read-btn');
    if(artStar){
      var on=getBucketBool(stateObj.star,artId,artSid);
      artStar.classList.toggle('on',on);
      artStar.title=on?'取消星标':'加入星标';
      var stLbl=artStar.querySelector('.tb-lbl');
      if(stLbl)stLbl.textContent=on?'已星标':'星标';
    }
    if(artRead){
      var rd=getBucketBool(stateObj.read,artId,artSid);
      artRead.classList.toggle('on',rd);
      var rdLbl=artRead.querySelector('.tb-lbl');
      if(rdLbl)rdLbl.textContent=rd?'已读':'标为已读';
    }
  }

  var cardIgnoreSel='a,button,input,select,textarea,summary,[data-tag],[data-entity],[data-genre],[data-pick-genre],[data-pick-zone],[data-pick-coll],[data-view-btn]';
  document.addEventListener('click',function(e){
    var sb=e.target.closest('.star-btn');
    if(sb){
      e.preventDefault();e.stopPropagation();
      var id=sb.dataset.id, sid=sb.dataset.sid;
      var next=!getBucketBool(stateObj.star,id,sid);
      setMark('star',id,sid,next);
      paintRowStates();
      syncArtButtons();
      var scEl=document.getElementById('cnt-star');
      if(scEl){var cur=parseInt(scEl.textContent,10);if(!isNaN(cur))scEl.textContent=String(Math.max(0,cur+(next?1:-1)));}
      return;
    }
    var card=e.target.closest('.item-row[data-href]');
    if(card&&!e.target.closest(cardIgnoreSel)){
      var sel=window.getSelection&&String(window.getSelection()).trim();
      if(sel)return;
      var href=card.dataset.href;
      if(!href)return;
      if(e.metaKey||e.ctrlKey||e.shiftKey){window.open(href,'_blank','noopener');}
      else{location.href=href;}
    }
  });
  document.addEventListener('auxclick',function(e){
    if(e.button!==1)return;
    var card=e.target.closest('.item-row[data-href]');
    if(!card||e.target.closest(cardIgnoreSel))return;
    e.preventDefault();
    if(card.dataset.href)window.open(card.dataset.href,'_blank','noopener');
  });

  // ---- 4. Home Workspace: Sidebar, Drawer, Entity Filter, Dynamic Filtering & Pagination ----
  var ws=document.getElementById('ws');
  var sb=document.getElementById('sb');
  var sbMask=document.getElementById('sb-mask');
  var sbCollapseBtn=document.getElementById('sb-collapse');
  var mobFilterBtn=document.getElementById('mob-filter-btn');
  var sbCloseBtn=document.getElementById('sb-close');

  if(ws&&sbCollapseBtn){
    if(localStorage.getItem(SB_COLL_KEY)==='1'){ws.classList.add('sb-collapsed');}
    sbCollapseBtn.addEventListener('click',function(){
      var c=ws.classList.toggle('sb-collapsed');
      localStorage.setItem(SB_COLL_KEY,c?'1':'0');
    });
  }
  function closeSbDrawer(){if(sb)sb.classList.remove('open');if(sbMask)sbMask.classList.remove('open');}
  if(mobFilterBtn&&sb&&sbMask){
    mobFilterBtn.addEventListener('click',function(){sb.classList.add('open');sbMask.classList.add('open');});
    sbMask.addEventListener('click',closeSbDrawer);
    if(sbCloseBtn)sbCloseBtn.addEventListener('click',closeSbDrawer);
  }

  var feedHost=document.getElementById('feed-host');
  var facetsEl=document.getElementById('facets-data');
  if(feedHost&&facetsEl){
    var facets=JSON.parse(facetsEl.textContent||'{}');
    var curFlt=JSON.parse(feedHost.dataset.flt||'{}');
    var curOffset=Number(feedHost.dataset.shown||0);
    var curTotal=Number(feedHost.dataset.total||0);
    var PAGE_SIZE=Number(feedHost.dataset.limit||40);

    // Issues (top 20 + search all) and entities (top >=3 + search all) in sidebar
    var issueExpanded=false;
    var issueInput=document.getElementById('issue-filter');
    var issueMoreBtn=document.getElementById('issue-more-btn');
    var issueWrap=document.getElementById('sb-issue-wrap');
    function renderIssueTags(){
      if(!issueWrap)return;
      var list=facets.issues||[];
      var kw=(issueInput?issueInput.value:'').trim().toLowerCase();
      var matched=kw?list.filter(function(t){
        return (t.short||'').toLowerCase().indexOf(kw)>=0||(t.tag||'').toLowerCase().indexOf(kw)>=0;
      }):list;
      var shown=(kw||issueExpanded)?matched:matched.slice(0,12);
      if(!shown.length){
        issueWrap.innerHTML='<div class="sb-empty-hint">无匹配议题</div>';
      }else{
        issueWrap.innerHTML=shown.map(function(t){
          var on=(curFlt.tags||[]).indexOf(t.tag)>=0?' on':'';
          return '<button type="button" class="sb-tag'+on+'" data-tag="'+escHtml(t.tag)+'"><span class="sn">'+escHtml(t.short)+'</span><span class="sc num">'+t.count+'</span></button>';
        }).join('');
      }
      if(issueMoreBtn){
        if(kw||list.length<=12){issueMoreBtn.style.display='none';}
        else{
          issueMoreBtn.style.display='';
          issueMoreBtn.textContent=issueExpanded?'收起部分议题':'展开全部 '+list.length+' 个议题';
        }
      }
    }
    if(issueMoreBtn){
      issueMoreBtn.addEventListener('click',function(){issueExpanded=!issueExpanded;renderIssueTags();});
    }
    if(issueInput){issueInput.addEventListener('input',renderIssueTags);}

    var entityInput=document.getElementById('entity-filter');
    var entityWrap=document.getElementById('sb-entity-wrap');
    var entityMoreBtn=document.getElementById('entity-more-btn');
    var entityShowAll=false;
    function renderEntityTags(){
      if(!entityWrap)return;
      var all=facets.entities_all||[];
      var top=facets.entities_top||[];
      var kw=(entityInput?entityInput.value:'').trim().toLowerCase();
      var matched;
      if(kw){
        matched=all.filter(function(t){
          return (t.entity||'').toLowerCase().indexOf(kw)>=0;
        });
      }else if(entityShowAll){
        matched=all;
      }else{
        matched=top.slice(0,15);
      }
      if(!matched.length){
        entityWrap.innerHTML='<div class="sb-empty-hint">'+(kw?'无匹配实体':'暂无高频实体（≥'+((facets.entity_min_count)||3)+' 篇）')+'</div>';
      }else{
        entityWrap.innerHTML=matched.map(function(t){
          var on=(curFlt.entities||[]).indexOf(t.entity)>=0?' on':'';
          return '<button type="button" class="sb-tag'+on+'" data-entity="'+escHtml(t.entity)+'"><span class="sn">'+escHtml(t.entity)+'</span><span class="sc num">'+t.count+'</span></button>';
        }).join('');
      }
      if(entityMoreBtn){
        if(kw){entityMoreBtn.style.display='none';}
        else if(entityShowAll){
          if(all.length>top.length||top.length>15||all.length>15){
            entityMoreBtn.style.display='';entityMoreBtn.textContent='收起至高频实体';
          }else{entityMoreBtn.style.display='none';}
        }else{
          var shownN=Math.min(top.length,15);
          if(all.length>shownN){
            entityMoreBtn.style.display='';
            entityMoreBtn.textContent=(all.length>top.length)?'显示长尾 (1~2 篇)':'展开全部实体';
          }else{entityMoreBtn.style.display='none';}
        }
      }
    }
    if(entityMoreBtn){
      entityMoreBtn.addEventListener('click',function(){entityShowAll=!entityShowAll;renderEntityTags();});
    }
    if(entityInput){entityInput.addEventListener('input',renderEntityTags);}

    function syncSidebarActive(){
      curFlt.genres=curFlt.genres||[];
      curFlt.entities=curFlt.entities||[];
      curFlt.tags=curFlt.tags||[];
      document.querySelectorAll('[data-view-btn]').forEach(function(b){
        var v=b.dataset.viewBtn;
        var isOn=(curFlt.state==='all'&&!curFlt.zone&&curFlt.view===v);
        b.classList.toggle('on',isOn);
      });
      document.querySelectorAll('[data-state-btn]').forEach(function(b){
        b.classList.toggle('on',curFlt.state===b.dataset.stateBtn);
      });
      document.querySelectorAll('[data-zone-btn]').forEach(function(b){
        b.classList.toggle('on',curFlt.zone===b.dataset.zoneBtn);
      });
      document.querySelectorAll('#sb [data-tag]').forEach(function(b){
        b.classList.toggle('on',curFlt.tags.indexOf(b.dataset.tag)>=0);
      });
      document.querySelectorAll('#sb [data-genre]').forEach(function(b){
        b.classList.toggle('on',curFlt.genres.indexOf(b.dataset.genre)>=0);
      });
      document.querySelectorAll('#sb [data-entity]').forEach(function(b){
        b.classList.toggle('on',curFlt.entities.indexOf(b.dataset.entity)>=0);
      });
      document.querySelectorAll('#feed-host [data-tag]').forEach(function(b){
        b.classList.toggle('on',curFlt.tags.indexOf(b.dataset.tag)>=0);
      });
      document.querySelectorAll('#feed-host [data-entity]').forEach(function(b){
        b.classList.toggle('on',curFlt.entities.indexOf(b.dataset.entity)>=0);
      });
      document.querySelectorAll('#feed-host [data-pick-genre]').forEach(function(b){
        b.classList.toggle('on',curFlt.genres.indexOf(b.dataset.pickGenre)>=0);
      });
      document.querySelectorAll('#feed-host [data-pick-coll]').forEach(function(b){
        b.classList.toggle('on',curFlt.collection===b.dataset.pickColl);
      });
      document.querySelectorAll('#feed-host .bi-badge').forEach(function(b){
        b.classList.toggle('on',curFlt.view==='bilingual');
      });
      if(mobFilterBtn){
        var n=(curFlt.zone?1:0)+(curFlt.collection?1:0)+curFlt.tags.length+curFlt.genres.length+curFlt.entities.length;
        var ml=mobFilterBtn.querySelector('.mob-flt-lbl');
        if(ml)ml.textContent=n?'筛选 ('+n+')':'筛选';
        mobFilterBtn.classList.toggle('on',n>0);
      }
      renderIssueTags();
      renderEntityTags();
    }
    syncSidebarActive();

    function buildUrl(flt,withApi,offset){
      var ps=[];
      if(flt.view&&flt.view!=='all')ps.push('view='+encodeURIComponent(flt.view));
      if(flt.zone)ps.push('zone='+encodeURIComponent(flt.zone));
      if(flt.collection)ps.push('collection='+encodeURIComponent(flt.collection));
      (flt.tags||[]).forEach(function(t){ps.push('tag='+encodeURIComponent(t));});
      (flt.genres||[]).forEach(function(g){ps.push('genre='+encodeURIComponent(g));});
      (flt.entities||[]).forEach(function(ent){ps.push('entity='+encodeURIComponent(ent));});
      if(flt.state&&flt.state!=='all')ps.push('state='+encodeURIComponent(flt.state));
      if(flt.q)ps.push('q='+encodeURIComponent(flt.q));
      if(flt.sort==='asc')ps.push('sort=asc');
      if(withApi){
        ps.push('offset='+String(offset||0));
        ps.push('limit='+String(PAGE_SIZE));
        return '/api/articles?'+ps.join('&');
      }
      return ps.length?'/?'+ps.join('&'):'/';
    }

    function timeBucketLabel(dateStr){
      if(!dateStr)return '未标注日期';
      var now=new Date();
      var pad=function(n){return n<10?'0'+n:String(n);};
      var fmt=function(dt){return dt.getFullYear()+'-'+pad(dt.getMonth()+1)+'-'+pad(dt.getDate());};
      var today=fmt(now);
      var yest=fmt(new Date(now.getTime()-86400000));
      var week=fmt(new Date(now.getTime()-7*86400000));
      if(dateStr>=today)return '今天';
      if(dateStr===yest)return '昨天';
      if(dateStr>=week)return '最近 7 天';
      if(dateStr&&dateStr.length>=7)return dateStr.slice(0,4)+' 年 '+parseInt(dateStr.slice(5,7),10)+' 月';
      return '更早';
    }

    function highlightHtml(txt,q){
      var safe=escHtml(txt);
      var terms=String(q||'').trim().split(/\s+/).filter(Boolean).slice(0,6);
      if(!terms.length)return safe;
      var pat=terms.map(function(t){return escHtml(t).replace(/[.*+?^${}()|[\]\\]/g,'\\$&');}).join('|');
      try{return safe.replace(new RegExp('('+pat+')','gi'),'<mark>$1</mark>');}catch(err){return safe;}
    }

    function renderRowHTML(e){
      var url='/read?root='+encodeURIComponent(e.root)+'&path='+encodeURIComponent(e.rel);
      var isRead=e.is_read||getBucketBool(stateObj.read,e.id,e.sid);
      var isStar=e.is_star||getBucketBool(stateObj.star,e.id,e.sid);
      var zoneLabel=e.zone_num&&e.zone_short?(e.zone_num==='00'?'收件箱':(e.zone_num+' '+e.zone_short)):(e.zone_short||e.label);
      var collOn=(curFlt.collection&&curFlt.collection===e.collection)?' on':'';
      var collHtml=e.collection?'<button type="button" class="coll-badge'+collOn+'" data-pick-coll="'+escHtml(e.collection)+'" title="点击筛选合集：'+escHtml(e.collection)+'">'+FOLDER_SVG+'<span>'+escHtml(e.collection)+'</span></button>':'';
      var biOn=(curFlt.view==='bilingual')?' on':'';
      var biHtml=e.bilingual?'<button type="button" class="bi-badge'+biOn+'" data-view-btn="bilingual" title="点击仅看双语译文">双语</button>':'';
      var genreOn=(e.genre&&(curFlt.genres||[]).indexOf(e.genre)>=0)?' on':'';
      var genreHtml=e.genre?'<button type="button" class="genre-badge'+genreOn+'" data-pick-genre="'+escHtml(e.genre)+'" title="点击筛选体裁：'+escHtml(e.genre)+'">'+escHtml(e.genre)+'</button>':'';
      var tagsHtml=(e.tags_display||[]).map(function(t){
        var isEnt=(t.axis==='entity');
        var attr=isEnt?'data-entity':'data-tag';
        var onCls=(isEnt?(curFlt.entities||[]).indexOf(t.raw)>=0:(curFlt.tags||[]).indexOf(t.raw)>=0)?' on':'';
        return '<button type="button" class="tag-pill ax-'+escHtml(t.axis)+onCls+'" '+attr+'="'+escHtml(t.raw)+'" title="点击筛选标签：'+escHtml(t.short)+'">'+escHtml(t.short)+'</button>';
      }).join('');
      if(e.tags_extra>0){
        var fullTitle=(e.tags||[]).concat(e.entities||[]).join(' · ');
        tagsHtml+='<span class="tag-extra" title="'+escHtml(fullTitle)+'">+'+e.tags_extra+'</span>';
      }
      var thumb=e.cover?'<a href="'+url+'"><img class="item-thumb" loading="lazy" decoding="async" src="/thumb?root='+encodeURIComponent(e.root)+'&path='+encodeURIComponent(e.cover)+'&w=320" alt=""></a>':'';
      var titleH=highlightHtml(e.title,curFlt.q);
      var sumH=e.summary?highlightHtml(e.summary,curFlt.q):'';
      return '<div class="item-row'+(isRead?' is-read':'')+'" data-id="'+escHtml(e.id)+'" data-sid="'+escHtml(e.sid)+'" data-href="'+escHtml(url)+'">'
        +'<div class="item-main">'
        +'<div class="item-top"><span class="unread-dot"></span><span class="read-pill">✓ 已读</span>'
        +(e.zone?'<button type="button" class="zone-link" data-pick-zone="'+escHtml(e.zone)+'" title="点击筛选主题：'+escHtml(zoneLabel)+'">'+escHtml(zoneLabel)+'</button>':'')
        +collHtml+biHtml+genreHtml+(e.date?'<span class="num">'+escHtml(e.date)+'</span>':'')+'</div>'
        +'<a class="item-title" href="'+url+'">'+titleH+'</a>'
        +(sumH?'<p class="item-sum">'+sumH+'</p>':'')
        +'<div class="item-foot">'+(tagsHtml?'<div class="item-tags">'+tagsHtml+'</div>':'')
        +'<div class="item-meta-end num"><span>约 '+e.mins+' 分钟</span>'
        +(e.imgs?'<span>'+e.imgs+' 图</span>':'')
        +(e.source?'<span>'+escHtml(e.source.slice(0,28))+'</span>':'')
        +'</div></div></div>'
        +'<div class="item-side"><button type="button" class="star-btn'+(isStar?' on':'')+'" data-id="'+escHtml(e.id)+'" data-sid="'+escHtml(e.sid)+'" title="'+(isStar?'取消星标':'加入星标')+'" aria-pressed="'+(isStar?'true':'false')+'">'+STAR_SVG+'</button>'+thumb+'</div>'
        +'</div>';
    }

    function renderFilterBar(total){
      var fb=document.getElementById('filter-bar');
      if(!fb)return;
      var chips=[];
      if(curFlt.view==='inbox')chips.push('<button type="button" class="f-chip" data-clear-key="view">收件箱 ×</button>');
      else if(curFlt.view==='library')chips.push('<button type="button" class="f-chip" data-clear-key="view">仅主题库 ×</button>');
      else if(curFlt.view==='bilingual')chips.push('<button type="button" class="f-chip" data-clear-key="view">双语译文 ×</button>');
      if(curFlt.state==='unread')chips.push('<button type="button" class="f-chip" data-clear-key="state">未读 ×</button>');
      else if(curFlt.state==='star')chips.push('<button type="button" class="f-chip" data-clear-key="state">星标 ×</button>');
      if(curFlt.zone)chips.push('<button type="button" class="f-chip" data-clear-key="zone">'+escHtml(curFlt.zone)+' ×</button>');
      if(curFlt.collection)chips.push('<button type="button" class="f-chip" data-clear-key="collection">合集：'+escHtml(curFlt.collection)+' ×</button>');
      (curFlt.tags||[]).forEach(function(t){
        chips.push('<button type="button" class="f-chip" data-clear-tag="'+escHtml(t)+'">#'+escHtml(t)+' ×</button>');
      });
      (curFlt.genres||[]).forEach(function(g){
        chips.push('<button type="button" class="f-chip" data-clear-genre="'+escHtml(g)+'">体裁：'+escHtml(g)+' ×</button>');
      });
      (curFlt.entities||[]).forEach(function(ent){
        chips.push('<button type="button" class="f-chip" data-clear-entity="'+escHtml(ent)+'">实体：'+escHtml(ent)+' ×</button>');
      });
      if(curFlt.q)chips.push('<button type="button" class="f-chip" data-clear-key="q">搜：'+escHtml(curFlt.q)+' ×</button>');
      var clearAll=chips.length?'<button type="button" class="clear-btn" id="clear-all-btn">清除全部</button>':'';
      var sortLbl=curFlt.sort==='asc'?'最早':'最新';
      fb.innerHTML='<div class="filter-chips"><span class="res-cnt num">共 '+total+' 篇</span>'+chips.join('')+clearAll+'</div>'
        +'<button type="button" class="sort-btn" id="sort-toggle-btn" title="切换排序方向">'+SORT_SVG+'<span>'+sortLbl+'</span></button>';
    }

    function renderFeedItems(items,append){
      if(!append){
        if(!items.length){
          feedHost.innerHTML='<div class="empty-box">当前筛选条件下暂无文章，可尝试切换分类或清除筛选。</div>';
          return;
        }
        var html=''; var curG=null;
        items.forEach(function(e){
          var g=timeBucketLabel(e.date);
          if(g!==curG){
            if(curG!==null)html+='</div>';
            curG=g;
            html+='<div class="group-hd" data-group="'+escHtml(g)+'">'+escHtml(g)+'</div><div class="feed-list">';
          }
          html+=renderRowHTML(e);
        });
        if(curG!==null)html+='</div>';
        feedHost.innerHTML=html;
      }else{
        items.forEach(function(e){
          var g=timeBucketLabel(e.date);
          var lists=feedHost.querySelectorAll('.feed-list');
          var hds=feedHost.querySelectorAll('.group-hd');
          var lastHd=hds.length?hds[hds.length-1]:null;
          var lastList=lists.length?lists[lists.length-1]:null;
          if(lastHd&&lastList&&lastHd.dataset.group===g){
            lastList.insertAdjacentHTML('beforeend',renderRowHTML(e));
          }else{
            feedHost.insertAdjacentHTML('beforeend','<div class="group-hd" data-group="'+escHtml(g)+'">'+escHtml(g)+'</div><div class="feed-list">'+renderRowHTML(e)+'</div>');
          }
        });
      }
      paintRowStates();
    }

    function updateLoadMore(){
      var wrap=document.getElementById('load-more-wrap');
      if(!wrap)return;
      var rem=Math.max(0,curTotal-curOffset);
      if(rem>0){
        wrap.innerHTML='<button type="button" id="load-more-btn" class="load-more-btn">加载更多（还有 <span class="num">'+rem+'</span> 篇）</button>';
      }else{
        wrap.innerHTML='';
      }
    }

    function applyFilterFetch(pushHist){
      syncSidebarActive();
      if(pushHist){
        history.pushState(curFlt,'',buildUrl(curFlt,false,0));
      }
      var si=document.getElementById('search-input');
      var sc=document.getElementById('search-clear');
      if(si&&si.value!==curFlt.q)si.value=curFlt.q||'';
      if(sc)sc.classList.toggle('show',!!curFlt.q);

      fetch(buildUrl(curFlt,true,0),{credentials:'same-origin'})
        .then(function(r){return r.json();})
        .then(function(data){
          if(!data||!data.ok)return;
          curTotal=data.total||0;
          curOffset=(data.items||[]).length;
          updateBadgeCounts(data.counts);
          renderFilterBar(curTotal);
          renderFeedItems(data.items||[],false);
          updateLoadMore();
        });
    }
    refreshFeedAfterSync=function(){applyFilterFetch(false);};

    var searchForm=document.getElementById('search-form');
    var searchInput=document.getElementById('search-input');
    var searchClear=document.getElementById('search-clear');
    if(searchForm&&searchInput){
      searchForm.addEventListener('submit',function(e){
        e.preventDefault();
        curFlt.q=searchInput.value.trim();
        applyFilterFetch(true);
      });
    }
    if(searchClear&&searchInput){
      searchClear.addEventListener('click',function(){
        searchInput.value='';curFlt.q='';applyFilterFetch(true);
      });
    }

    document.addEventListener('click',function(e){
      var rl=e.target.closest('[data-random-link]');
      if(rl){
        e.preventDefault();e.stopPropagation();
        var rps=[];
        if(curFlt.view&&curFlt.view!=='all')rps.push('view='+encodeURIComponent(curFlt.view));
        if(curFlt.zone)rps.push('zone='+encodeURIComponent(curFlt.zone));
        if(curFlt.collection)rps.push('collection='+encodeURIComponent(curFlt.collection));
        (curFlt.tags||[]).forEach(function(t){rps.push('tag='+encodeURIComponent(t));});
        (curFlt.genres||[]).forEach(function(g){rps.push('genre='+encodeURIComponent(g));});
        (curFlt.entities||[]).forEach(function(ent){rps.push('entity='+encodeURIComponent(ent));});
        if(curFlt.q)rps.push('q='+encodeURIComponent(curFlt.q));
        location.href='/random'+(rps.length?'?'+rps.join('&'):'');
        return;
      }
      var inCard=!!e.target.closest('#feed-host');
      var vb=e.target.closest('[data-view-btn]');
      if(vb){
        e.stopPropagation();
        if(vb.classList.contains('bi-badge')){
          curFlt.view=(curFlt.view==='bilingual')?'all':'bilingual';
        }else{
          curFlt.view=vb.dataset.viewBtn;curFlt.state='all';curFlt.zone='';curFlt.collection='';
        }
        closeSbDrawer();applyFilterFetch(true);
        if(inCard)window.scrollTo({top:0,behavior:'smooth'});
        return;
      }
      var stb=e.target.closest('[data-state-btn]');
      if(stb){
        e.stopPropagation();
        var sv=stb.dataset.stateBtn;
        curFlt.state=(curFlt.state===sv)?'all':sv;
        closeSbDrawer();applyFilterFetch(true);return;
      }
      var zb=e.target.closest('[data-zone-btn]');
      if(zb){
        e.stopPropagation();
        var zv=zb.dataset.zoneBtn;
        curFlt.zone=(curFlt.zone===zv)?'':zv;
        curFlt.view='all';curFlt.collection='';
        closeSbDrawer();applyFilterFetch(true);return;
      }
      var pz=e.target.closest('[data-pick-zone]');
      if(pz){
        e.stopPropagation();
        var zval=pz.dataset.pickZone;
        if(zval==='00-收件箱'){curFlt.view=(curFlt.view==='inbox')?'all':'inbox';curFlt.zone='';}
        else{curFlt.zone=(curFlt.zone===zval)?'':zval;curFlt.view='all';}
        applyFilterFetch(true);
        if(inCard)window.scrollTo({top:0,behavior:'smooth'});
        return;
      }
      var pc=e.target.closest('[data-pick-coll]');
      if(pc){
        e.stopPropagation();
        var cval=pc.dataset.pickColl;
        curFlt.collection=(curFlt.collection===cval)?'':cval;
        applyFilterFetch(true);
        if(inCard)window.scrollTo({top:0,behavior:'smooth'});
        return;
      }
      var gb=e.target.closest('[data-genre]');
      if(gb){
        e.stopPropagation();
        var gv=gb.dataset.genre;
        curFlt.genres=curFlt.genres||[];
        var gix=curFlt.genres.indexOf(gv);
        if(gix>=0)curFlt.genres.splice(gix,1);else curFlt.genres.push(gv);
        closeSbDrawer();applyFilterFetch(true);return;
      }
      var pgb=e.target.closest('[data-pick-genre]');
      if(pgb){
        e.stopPropagation();
        var pgv=pgb.dataset.pickGenre;
        curFlt.genres=curFlt.genres||[];
        var pgix=curFlt.genres.indexOf(pgv);
        if(pgix>=0)curFlt.genres.splice(pgix,1);else curFlt.genres.push(pgv);
        applyFilterFetch(true);
        if(inCard)window.scrollTo({top:0,behavior:'smooth'});
        return;
      }
      var eb=e.target.closest('[data-entity]');
      if(eb){
        e.stopPropagation();
        var ev=eb.dataset.entity;
        curFlt.entities=curFlt.entities||[];
        var eix=curFlt.entities.indexOf(ev);
        if(eix>=0)curFlt.entities.splice(eix,1);else curFlt.entities.push(ev);
        closeSbDrawer();applyFilterFetch(true);
        if(inCard)window.scrollTo({top:0,behavior:'smooth'});
        return;
      }
      var tb=e.target.closest('[data-tag]');
      if(tb){
        e.stopPropagation();
        var tv=tb.dataset.tag;
        curFlt.tags=curFlt.tags||[];
        var ix=curFlt.tags.indexOf(tv);
        if(ix>=0)curFlt.tags.splice(ix,1);else curFlt.tags.push(tv);
        closeSbDrawer();applyFilterFetch(true);
        if(inCard)window.scrollTo({top:0,behavior:'smooth'});
        return;
      }
      var ck=e.target.closest('[data-clear-key]');
      if(ck){
        var k=ck.dataset.clearKey;
        if(k==='view'||k==='state')curFlt[k]='all';else curFlt[k]='';
        applyFilterFetch(true);return;
      }
      var ct=e.target.closest('[data-clear-tag]');
      if(ct){
        var rm=ct.dataset.clearTag;
        curFlt.tags=(curFlt.tags||[]).filter(function(x){return x!==rm;});
        applyFilterFetch(true);return;
      }
      var cg=e.target.closest('[data-clear-genre]');
      if(cg){
        var rg=cg.dataset.clearGenre;
        curFlt.genres=(curFlt.genres||[]).filter(function(x){return x!==rg;});
        applyFilterFetch(true);return;
      }
      var ce=e.target.closest('[data-clear-entity]');
      if(ce){
        var reVal=ce.dataset.clearEntity;
        curFlt.entities=(curFlt.entities||[]).filter(function(x){return x!==reVal;});
        applyFilterFetch(true);return;
      }
      if(e.target&&e.target.id==='clear-all-btn'){
        curFlt={view:'all',zone:'',tags:[],genres:[],entities:[],collection:'',state:'all',q:'',sort:curFlt.sort||'desc'};
        applyFilterFetch(true);return;
      }
      if(e.target&&e.target.id==='sort-toggle-btn'){
        curFlt.sort=(curFlt.sort==='asc')?'desc':'asc';
        applyFilterFetch(true);return;
      }
      if(e.target&&e.target.id==='load-more-btn'){
        var lbtn=e.target;
        lbtn.disabled=true;lbtn.textContent='加载中…';
        fetch(buildUrl(curFlt,true,curOffset),{credentials:'same-origin'})
          .then(function(r){return r.json();})
          .then(function(data){
            if(data&&data.ok){
              var more=data.items||[];
              curOffset+=more.length;
              curTotal=data.total||curTotal;
              renderFeedItems(more,true);
            }
            updateLoadMore();
          }).catch(function(){updateLoadMore();});
      }
    });

    window.addEventListener('popstate',function(){
      var sp=new URLSearchParams(location.search);
      function getAllMulti(k){
        var out=[];
        sp.getAll(k).forEach(function(v){
          v.split(',').forEach(function(x){
            x=x.trim();
            if(x&&out.indexOf(x)<0)out.push(x);
          });
        });
        return out;
      }
      curFlt={
        view:sp.get('view')||'all',
        zone:sp.get('zone')||'',
        collection:sp.get('collection')||'',
        tags:getAllMulti('tag'),
        genres:getAllMulti('genre'),
        entities:getAllMulti('entity'),
        state:sp.get('state')||'all',
        q:sp.get('q')||'',
        sort:sp.get('sort')==='asc'?'asc':'desc'
      };
      applyFilterFetch(false);
    });
  }

  // ---- 5. Article Reader Page ----
  var artRoot=document.getElementById('art-root');
  var pb=document.getElementById('progress');
  if(artRoot){
    var artId=artRoot.dataset.id, artSid=artRoot.dataset.sid;
    var artReadBtn=document.getElementById('art-read-btn');
    var backLink=document.getElementById('back-link');
    if(backLink&&document.referrer&&document.referrer.indexOf(location.origin+'/')===0&&document.referrer.indexOf('/read')===-1&&document.referrer.indexOf('/random')===-1){
      backLink.href=document.referrer;
    }
    syncArtButtons();
    if(artReadBtn){
      artReadBtn.addEventListener('click',function(){
        var next=!getBucketBool(stateObj.read,artId,artSid);
        setMark('read',artId,artSid,next);
        syncArtButtons();
      });
    }
    var randDoneBtn=document.getElementById('random-done-next');
    if(randDoneBtn){
      randDoneBtn.addEventListener('click',function(){
        var nextHref=randDoneBtn.dataset.nextHref;
        if(!nextHref)return;
        randDoneBtn.disabled=true;
        randDoneBtn.textContent='保存已读，抽取中…';
        var p=setMark('read',artId,artSid,true);
        syncArtButtons();
        Promise.race([p,new Promise(function(res){setTimeout(res,800);})]).then(function(){
          location.href=nextHref;
        });
      });
    }
    ['random-next-top','random-skip-next','random-btn'].forEach(function(bid){
      var el=document.getElementById(bid);
      if(!el||el.hasAttribute('data-random-link'))return;
      el.addEventListener('click',function(e){
        var href=el.getAttribute('href');
        if(!href)return;
        e.preventDefault();
        Promise.race([lastStateReq,new Promise(function(res){setTimeout(res,500);})]).then(function(){
          location.href=href;
        });
      });
    });

    // Bilingual switcher + TOC sync
    var langMode=localStorage.getItem(LANG_KEY)||'bilingual';
    function applyLangMode(m){
      langMode=m;
      artRoot.dataset.langMode=m;
      localStorage.setItem(LANG_KEY,m);
      document.querySelectorAll('[data-lang-pick]').forEach(function(b){
        b.classList.toggle('on',b.dataset.langPick===m);
      });
    }
    if(document.querySelector('[data-lang-pick]')){
      applyLangMode(langMode);
      document.querySelectorAll('[data-lang-pick]').forEach(function(b){
        b.addEventListener('click',function(){
          applyLangMode(b.dataset.langPick);
          refreshTocSpy();
        });
      });
    }

    // Resume scroll position
    var savedPos=getPosVal(artId,artSid);
    if(!location.hash&&savedPos>0.05&&savedPos<0.96){
      setTimeout(function(){
        var h=document.documentElement;
        var max=h.scrollHeight-h.clientHeight;
        if(max>400)window.scrollTo({top:Math.round(max*savedPos),behavior:'auto'});
      },120);
    }

    var allTocLinks=Array.prototype.slice.call(document.querySelectorAll('.toc-link'));
    var saveT=null, lastRatio=savedPos||0;
    function flushPos(keepalive){
      var key=artSid||artId;
      if(!key)return;
      var rec={v:Math.round(lastRatio*1000)/1000,ts:Date.now()};
      stateObj.pos[key]=rec;
      var ks=Object.keys(stateObj.pos);
      if(ks.length>450)delete stateObj.pos[ks[0]];
      saveJSON(STATE_KEY,stateObj);
      var patch={pos:{}};patch.pos[key]=rec;
      pushStatePatch(patch,keepalive);
    }
    function refreshTocSpy(){
      var visLinks=allTocLinks.filter(function(a){
        var dl=a.dataset.lang||'common';
        if(langMode==='zh'&&dl==='orig')return false;
        if(langMode==='orig'&&dl==='zh')return false;
        return true;
      });
      var heads=visLinks.map(function(a){return document.getElementById((a.getAttribute('href')||'').slice(1));}).filter(Boolean);
      if(!heads.length)return;
      var curId=heads[0].id;
      for(var i=0;i<heads.length;i++){
        if(heads[i].getBoundingClientRect().top<=105)curId=heads[i].id;
      }
      allTocLinks.forEach(function(a){a.classList.toggle('on',a.getAttribute('href')==='#'+curId);});
    }
    var topFab=document.getElementById('top-fab');
    if(topFab){topFab.addEventListener('click',function(){window.scrollTo({top:0,behavior:'smooth'});});}
    function onScroll(){
      var h=document.documentElement;
      var max=h.scrollHeight-h.clientHeight;
      var ratio=max>0?Math.min(1,Math.max(0,h.scrollTop/max)):0;
      lastRatio=ratio;
      if(pb)pb.style.width=(ratio*100)+'%';
      if(topFab)topFab.classList.toggle('show',h.scrollTop>360);
      if(ratio>0.35&&!getBucketBool(stateObj.read,artId,artSid)){
        setMark('read',artId,artSid,true);
        syncArtButtons();
      }
      if(saveT)clearTimeout(saveT);
      saveT=setTimeout(function(){flushPos(false);},500);
      refreshTocSpy();
    }
    window.addEventListener('scroll',onScroll,{passive:true});
    document.addEventListener('visibilitychange',function(){if(document.visibilityState==='hidden')flushPos(true);});
    onScroll();

    // Code block copy buttons
    document.querySelectorAll('article.body pre').forEach(function(pre){
      var btn=document.createElement('button');
      btn.type='button';btn.className='copy-btn';btn.textContent='复制';
      btn.addEventListener('click',function(){
        var code=pre.querySelector('code');
        var txt=code?code.innerText:pre.innerText;
        navigator.clipboard&&navigator.clipboard.writeText(txt).then(function(){
          btn.textContent='已复制';setTimeout(function(){btn.textContent='复制';},1500);
        });
      });
      pre.appendChild(btn);
    });

    // Mobile TOC drawer
    var tocFab=document.getElementById('toc-fab');
    var drawer=document.getElementById('toc-drawer');
    var mask=document.getElementById('toc-mask');
    var closeDrawer=function(){if(drawer)drawer.classList.remove('open');if(mask)mask.classList.remove('open');};
    if(tocFab&&drawer&&mask){
      tocFab.addEventListener('click',function(){drawer.classList.add('open');mask.classList.add('open');});
      mask.addEventListener('click',closeDrawer);
      var closeBtn=document.getElementById('toc-close');
      if(closeBtn)closeBtn.addEventListener('click',closeDrawer);
      drawer.querySelectorAll('a').forEach(function(a){a.addEventListener('click',closeDrawer);});
    }

    // Lightbox (respects visible bilingual section)
    var lb=document.getElementById('lb');
    var lbImg=document.getElementById('lb-img');
    var lbCap=document.getElementById('lb-cap');
    var lbCnt=document.getElementById('lb-cnt');
    var lbOrig=document.getElementById('lb-orig');
    var lbList=[], lbIdx=0;
    function visibleImgs(){
      return Array.prototype.slice.call(document.querySelectorAll('article.body img.lb-img')).filter(function(el){
        var sec=el.closest('[data-lang-section]');
        if(!sec)return true;
        var sl=sec.dataset.langSection;
        if(langMode==='zh'&&sl==='orig')return false;
        if(langMode==='orig'&&sl==='zh')return false;
        return true;
      });
    }
    function showLb(idx){
      if(!lbList.length||!lb)return;
      lbIdx=(idx+lbList.length)%lbList.length;
      var el=lbList[lbIdx];
      var full=el.dataset.full||el.src;
      lbImg.src=full;lbCap.textContent=el.alt||'';
      lbCnt.textContent=(lbIdx+1)+' / '+lbList.length;
      if(lbOrig)lbOrig.href=full;
      lb.classList.add('open');
      document.body.style.overflow='hidden';
    }
    function closeLb(){if(!lb)return;lb.classList.remove('open');document.body.style.overflow='';}
    document.querySelectorAll('article.body img.lb-img').forEach(function(el){
      el.addEventListener('click',function(){
        lbList=visibleImgs();
        var ix=lbList.indexOf(el);
        showLb(ix>=0?ix:0);
      });
    });
    if(lb){
      document.getElementById('lb-close').addEventListener('click',closeLb);
      document.getElementById('lb-prev').addEventListener('click',function(e){e.stopPropagation();showLb(lbIdx-1);});
      document.getElementById('lb-next').addEventListener('click',function(e){e.stopPropagation();showLb(lbIdx+1);});
      lb.addEventListener('click',function(e){if(e.target===lb||e.target.classList.contains('lb-stage'))closeLb();});
      var tx=0;
      lb.addEventListener('touchstart',function(e){tx=e.changedTouches[0].clientX;},{passive:true});
      lb.addEventListener('touchend',function(e){
        var dx=e.changedTouches[0].clientX-tx;
        if(Math.abs(dx)>45)showLb(dx<0?lbIdx+1:lbIdx-1);
      },{passive:true});
    }
  }

  // Global keyboard shortcuts
  document.addEventListener('keydown',function(e){
    var tag=(document.activeElement||{}).tagName;
    if((e.key==='/'||(e.key==='k'&&(e.metaKey||e.ctrlKey)))&&tag!=='INPUT'&&tag!=='TEXTAREA'){
      var si=document.getElementById('search-input');
      if(si){e.preventDefault();si.focus();si.select();}
    }else if(e.key==='n'&&!e.metaKey&&!e.ctrlKey&&!e.altKey&&tag!=='INPUT'&&tag!=='TEXTAREA'&&tag!=='SELECT'){
      var rn=document.getElementById('random-next-top');
      if(rn){e.preventDefault();rn.click();}
    }else if(e.key==='Escape'){
      if(aaPop)aaPop.classList.remove('open');
      closeSbDrawer();
      var lb=document.getElementById('lb');
      if(lb&&lb.classList.contains('open')){lb.classList.remove('open');document.body.style.overflow='';}
      var dr=document.getElementById('toc-drawer');
      var mk=document.getElementById('toc-mask');
      if(dr)dr.classList.remove('open');if(mk)mk.classList.remove('open');
    }else if(e.key==='ArrowLeft'||e.key==='ArrowRight'){
      var lb2=document.getElementById('lb');
      if(lb2&&lb2.classList.contains('open')){
        document.getElementById(e.key==='ArrowLeft'?'lb-prev':'lb-next').click();
      }
    }
  });
})();
"""


def settings_popover() -> str:
    return (
        "<div class='pop-wrap'>"
        "<button type='button' id='aa-btn' class='tb-btn' title='阅读排版设置'>Aa</button>"
        "<div id='aa-pop' class='popover'>"
        "<div class='pop-row'><label>主题</label><div class='seg'>"
        "<button type='button' data-set-theme='light'>浅色</button>"
        "<button type='button' data-set-theme='sepia'>护眼</button>"
        "<button type='button' data-set-theme='dark'>深色</button>"
        "</div></div>"
        "<div class='pop-row'><label>字体</label><div class='seg'>"
        "<button type='button' data-set-font='sans'>无衬线</button>"
        "<button type='button' data-set-font='serif'>衬线</button>"
        "</div></div>"
        "<div class='pop-row'><label>字号</label><select id='set-fs'>"
        "<option value='15'>15 px</option><option value='16'>16 px</option>"
        "<option value='17'>17 px</option><option value='18'>18 px</option>"
        "<option value='20'>20 px</option><option value='22'>22 px</option>"
        "</select></div>"
        "<div class='pop-row'><label>行距</label><select id='set-lh'>"
        "<option value='1.62'>紧凑 1.6</option><option value='1.82'>标准 1.8</option>"
        "<option value='2.02'>宽松 2.0</option>"
        "</select></div>"
        "<div class='pop-row'><label>版心</label><select id='set-width'>"
        "<option value='640px'>窄 640</option><option value='740px'>标准 740</option>"
        "<option value='880px'>宽 880</option><option value='100%'>全屏</option>"
        "</select></div>"
        "</div></div>"
    )


def sync_widget() -> str:
    if not SYNC_TRIGGER_CMD and not SYNC_STATUS_FILE:
        return ""
    st = read_sync_status() or {}
    state = st.get("state", "idle")
    fin = int(st.get("finished_at") or 0)
    lbl = fmt_sync_label(st)
    err_cls = " sync-err" if state == "error" else ""
    tip = esc(st.get("error") or st.get("summary") or "从 OneDrive 增量同步知识库")
    btn = (
        f"<button type='button' id='sync-btn' class='tb-btn' data-state='{esc(state)}' data-fin='{fin}' title='{tip}'>{_ico('sync')}<span class='tb-lbl'>同步</span></button>"
        if SYNC_TRIGGER_CMD else ""
    )
    return f"<span id='sync-label' class='sync-time{err_cls}' title='{tip}'>{esc(lbl)}</span>{btn}"


def topbar(
    q: str = "",
    show_sb_toggle: bool = False,
    random_href: str = "/random",
    show_random: bool = True,
) -> str:
    toggle = (
        f"<button type='button' id='sb-collapse' class='tb-btn ico-only sb-toggle' title='收起/展开侧边栏'>{_ico('sidebar')}</button>"
        if show_sb_toggle else ""
    )
    clr_cls = " show" if q else ""
    rand_attr = " data-random-link='1'" if show_sb_toggle else ""
    rand_html = (
        f"<a id='random-btn' class='tb-btn tinted random-btn' href='{esc(random_href)}'{rand_attr} title='从未读文章中随机抽一篇学习'>"
        f"{_ico('shuffle')}<span class='rand-full'>随机学习</span><span class='rand-short'>随机</span></a>"
        if show_random else ""
    )
    return (
        "<header class='top'><div class='top-inner'>"
        f"{toggle}"
        f"<a class='brand' href='/'>{BRAND_LOGO_INLINE_SVG}<span class='brand-txt'>知识库</span></a>"
        "<form id='search-form' class='search-form' method='get' action='/'>"
        f"<span class='search-ico'>{_ico('search', 'ico-xs')}</span>"
        f"<input id='search-input' type='search' name='q' value='{esc(q)}' placeholder='搜索标题、摘要、标签或正文（/）'>"
        f"<button type='button' id='search-clear' class='search-clear{clr_cls}' title='清空搜索'>×</button>"
        "</form>"
        f"<div class='top-actions'>{rand_html}{sync_widget()}{settings_popover()}</div>"
        "</div></header>"
    )


def read_topbar(
    back_href: str = "/",
    back_lbl: str = "知识库",
    entry: dict[str, Any] | None = None,
    orig_url: str = "",
    is_random: bool = False,
    rem_unread: int = 0,
    next_rand_href: str = "",
) -> str:
    mid_html = (
        f"<div class='read-top-mid num'>随机学习 · 剩 <span id='rand-rem'>{rem_unread}</span> 篇未读</div>"
        if is_random else ""
    )
    actions: list[str] = []
    if entry:
        actions.append(
            f"<button type='button' id='art-read-btn' class='tb-btn' title='切换已读状态'>{_ico('check_circle')}<span class='tb-lbl'>标为已读</span></button>"
        )
        actions.append(
            f"<button type='button' id='art-star' class='tb-btn star-btn' data-id='{esc(entry['id'])}' data-sid='{esc(entry['sid'])}' title='加入星标'>{_ico('star')}<span class='tb-lbl'>星标</span></button>"
        )
    if orig_url.startswith(("http://", "https://")):
        actions.append(
            f"<a class='tb-btn orig-link' href='{esc(orig_url)}' target='_blank' rel='noopener noreferrer' title='打开原文'>{_ico('external')}<span class='tb-lbl'>原文</span></a>"
        )
    if is_random and next_rand_href:
        actions.append(
            f"<a id='random-next-top' class='tb-btn primary' href='{esc(next_rand_href)}' title='快捷键 N：下一篇随机'>{_ico('shuffle')}<span>下一篇</span></a>"
        )
    actions.append(settings_popover())
    return (
        "<header class='top'><div class='top-inner read-top-inner'>"
        f"<a id='back-link' class='tb-back' href='{esc(back_href)}'>{_ico('chevron_left')}<span>{esc(back_lbl)}</span></a>"
        f"{mid_html}"
        f"<div class='top-actions'>{''.join(actions)}</div>"
        "</div></header>"
    )


def page_shell(title: str, inner: str) -> str:
    return (
        "<!DOCTYPE html><html lang='zh-CN' data-theme='light'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"{ICON_HEAD_TAGS}"
        f"<title>{esc(title)} · 知识库阅读器</title><style>{CSS}</style></head><body>"
        f"<div id='progress'></div>{inner}"
        f"<script>{JS}</" + "script></body></html>"
    )


PROJECT_ROUTE = re.compile(r"/projects(?:/[a-f0-9]{24}){0,2}")


def project_link(mobile: bool = False) -> str:
    try:
        if not reader.REGISTRY.stat().st_size:
            return ""
    except OSError:
        return ""
    if mobile:
        return "<a class='mob-chip' href='/projects'>项目文档</a>"
    return (
        "<a class='sb-item' href='/projects'><span class='sb-item-l'>"
        f"{_ico('folder', 'sb-ico')}<span class='sb-name'>项目文档</span></span></a>"
    )


PROJECT_FRAME_SCRIPT = r"""
(function(){
  const frame = document.getElementById('project-frame');
  const key = 'reader-project:' + location.pathname;
  let saved = '{}';
  try { saved = localStorage.getItem(key) || '{}'; } catch {}
  function initializeDocument(initial) {
    window.addEventListener('click', function(event) {
      const anchor = event.target.closest('a[href^="#"]');
      if(!anchor || event.defaultPrevented) return;
      event.preventDefault();
      const hash = anchor.getAttribute('href');
      if(hash==='#') window.scrollTo(0,0);
      else if(location.hash===hash) document.getElementById(decodeURIComponent(hash.slice(1)))?.scrollIntoView();
      else location.hash = hash;
    });
    function sameDocumentUrl(url) {
      return typeof url === 'string' && url.startsWith('#')
        ? location.href.split('#')[0] + url
        : url;
    }
    for (const method of ['replaceState', 'pushState']) {
      const original = history[method].bind(history);
      history[method] = function(state, title, url) {
        return arguments.length < 3
          ? original(state, title)
          : original(state, title, sameDocumentUrl(url));
      };
    }
    const values = new Map(Object.entries(JSON.parse(initial)));
    function save() {
      parent.postMessage(JSON.stringify(Object.fromEntries(values)), '*');
    }
    Object.defineProperty(window, 'localStorage', {value:{
      getItem(name){ return values.get(String(name)) ?? null; },
      setItem(name,value){ values.set(String(name),String(value)); save(); },
      removeItem(name){ values.delete(String(name)); save(); },
      clear(){ values.clear(); save(); },
      key(index){ return Array.from(values.keys())[index] ?? null; },
      get length(){ return values.size; }
    }});
  }
  window.addEventListener('message', function(event) {
    if(event.source!==frame.contentWindow || event.origin!=='null' ||
       typeof event.data!=='string' || event.data.length>65536) return;
    try {
      const values = JSON.parse(event.data);
      if(values && !Array.isArray(values) && typeof values==='object' &&
         Object.values(values).every(value=>typeof value==='string')) localStorage.setItem(key,event.data);
    } catch {}
  });
  const seed = JSON.stringify(saved).replace(/</g,'\\u003c');
  const bootstrap = '<script>(' + initializeDocument.toString() + ')(' + seed + ')<\/script>';
  frame.srcdoc = frame.dataset.policy + bootstrap + frame.dataset.content;
  frame.removeAttribute('data-content');
})();
"""


def project_document(relative: str, content: str) -> str:
    folder, _, filename = relative.rpartition("/")
    back = reader.project_url(folder or ".")
    header = (
        "<header class='top'><div class='top-inner'>"
        f"<a class='tb-back' href='{back}'>{_ico('chevron_left')}返回</a>"
        f"<strong class='project-title'>{esc(filename)}</strong></div></header>"
    )
    policy = (
        "<!DOCTYPE html><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; "
        "img-src data: blob:; font-src data:; style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\">"
    )
    frame = f"<iframe id='project-frame' title='{esc(filename)}' referrerpolicy='no-referrer' "
    if filename.lower().endswith(".md"):
        _, body = parse_frontmatter(content)
        article = _md_to_html(body)
        article = re.sub(r"(<table\b.*?</table>)", r'<div class="table-wrap">\1</div>', article, flags=re.S)
        source = (
            f"{policy}<style>{CSS}</style><main class='read-shell'><div class='read-col'>"
            f"<article class='body art-card'>{article}</article></div></main>"
        )
        return header + frame + f"sandbox='' srcdoc='{esc(source)}'></iframe>"
    policy += (
        "<style>@media(max-width:640px){:where(html){scroll-padding-top:10vh}"
        ":where(main,section,article,aside){min-width:0;overflow-wrap:anywhere}"
        ":where(input,select,textarea){max-width:100%}"
        "}</style>"
    )
    return (
        header + frame + "sandbox='allow-scripts allow-modals' "
        f"data-policy='{esc(policy)}' data-content='{esc(content)}'></iframe>"
        f"<script>{PROJECT_FRAME_SCRIPT}</script>"
    )


def projects_page(route: str) -> tuple[str, int]:
    missing = read_topbar("/projects", "项目文档") + "<div class='empty-box'>文档未登记、已撤销或暂不可用。</div>"
    try:
        files = reader.documents()
    except (OSError, ValueError):
        return page_shell("登记清单不可用", missing), 503
    groups: dict[str, list[str]] = {}
    for relative in sorted(files):
        group = os.path.dirname(relative) or "."
        groups.setdefault(group, []).append(relative)
    rows = []
    if route == "/projects":
        title = "项目文档"
        top = read_topbar()
        for folder, documents in groups.items():
            label = os.path.basename(folder) if folder != "." else "根目录"
            rows.append(
                f"<a class='item-row' href='{reader.project_url(folder)}'>{_ico('folder')}"
                f"<span class='item-title'>{esc(label)}</span><span class='format'>{len(documents)} 份</span></a>"
            )
    else:
        group_id = route.split("/")[2]
        folder = next((name for name in groups if group_id == reader.identifier(name)), None)
        if folder is None:
            return page_shell("未找到", missing), 404
        title = os.path.basename(folder) if folder != "." else "根目录"
        top = read_topbar("/projects", "项目文档")
        for relative in groups[folder]:
            urls = [reader.document_url(relative, link) for link in files[relative]]
            filename = os.path.basename(relative)
            if route in urls:
                try:
                    content = reader.read_document(relative)
                except (OSError, ValueError):
                    return page_shell("未找到", missing), 404
                return page_shell(filename, project_document(relative, content)), 200
            label = "MD" if filename.lower().endswith(".md") else "HTML"
            rows.append(
                f"<a class='item-row' href='{urls[0]}'>{_ico('doc')}<span class='item-title'>"
                f"{esc(os.path.splitext(filename)[0])}</span><span class='format'>{label}</span></a>"
            )
        if route != reader.project_url(folder):
            return page_shell("未找到", missing), 404
    listing = "<div class='feed-list'>" + "".join(rows) + "</div>" if rows else "<div class='empty-box'>尚未登记项目文档。</div>"
    return page_shell(title, top + f"<main class='feed-col project-list'><h1>{esc(title)}</h1>{listing}</main>"), 200


def _render_item_row(
    e: dict[str, Any],
    state_data: dict[str, Any],
    q: str = "",
    flt: dict[str, Any] | None = None,
) -> str:
    url = f"/read?root={e['root']}&amp;path={quote(e['rel'])}"
    is_read = state_store.is_read(state_data, e["id"], e["sid"])
    is_star = state_store.is_star(state_data, e["id"], e["sid"])
    title_h = highlight_esc(e["title"], q)
    snip = search_snippet(e, q)
    sum_h = highlight_esc(snip, q) if snip else ""
    cur = flt or {}
    act_tags = set(cur.get("tags") or [])
    act_genres = set(cur.get("genres") or [])
    act_entities = set(cur.get("entities") or [])
    act_coll = cur.get("collection") or ""
    act_view = cur.get("view") or "all"

    zone_html = ""
    if e["zone"]:
        z_lbl = "收件箱" if e["zone_num"] == "00" else (f"{e['zone_num']} {e['zone_short']}" if e["zone_num"] else e["zone_short"])
        zone_html = f"<button type='button' class='zone-link' data-pick-zone='{esc(e['zone'])}' title='点击筛选主题：{esc(z_lbl)}'>{esc(z_lbl)}</button>"

    coll_on = " on" if (act_coll and act_coll == e["collection"]) else ""
    coll_html = (
        f"<button type='button' class='coll-badge{coll_on}' data-pick-coll='{esc(e['collection'])}' title='点击筛选合集：{esc(e['collection'])}'>{_ico('folder', 'ico-xs')}<span>{esc(e['collection'])}</span></button>"
        if e["collection"] else ""
    )
    bi_on = " on" if act_view == "bilingual" else ""
    bi_html = (
        f"<button type='button' class='bi-badge{bi_on}' data-view-btn='bilingual' title='点击仅看双语译文'>双语</button>"
        if e["bilingual"] else ""
    )
    genre_on = " on" if (e.get("genre") and e["genre"] in act_genres) else ""
    genre_html = (
        f"<button type='button' class='genre-badge{genre_on}' data-pick-genre='{esc(e['genre'])}' title='点击筛选体裁：{esc(e['genre'])}'>{esc(e['genre'])}</button>"
        if e.get("genre") else ""
    )

    vis_tags, extra_cnt = pick_card_pills(e["tags"], e["entities"])
    tags_html = ""
    if vis_tags:
        pill_bits = []
        for t in vis_tags:
            is_ent = t["axis"] == "entity"
            attr = "data-entity" if is_ent else "data-tag"
            on_cls = " on" if ((t["raw"] in act_entities) if is_ent else (t["raw"] in act_tags)) else ""
            pill_bits.append(
                f"<button type='button' class='tag-pill ax-{t['axis']}{on_cls}' {attr}='{esc(t['raw'])}' title='点击筛选标签：{esc(t['short'])}'>{esc(t['short'])}</button>"
            )
        pills = "".join(pill_bits)
        full_title = " · ".join(e["tags"] + e["entities"])
        ex = f"<span class='tag-extra' title='{esc(full_title)}'>+{extra_cnt}</span>" if extra_cnt > 0 else ""
        tags_html = f"<div class='item-tags'>{pills}{ex}</div>"

    meta_end = [f"<span>约 {e['read_mins']} 分钟</span>"]
    if e["img_count"]:
        meta_end.append(f"<span>{e['img_count']} 图</span>")
    if e["source"]:
        meta_end.append(f"<span>{esc(e['source'][:28])}</span>")

    thumb_html = ""
    if e["cover_rel"]:
        thumb_html = (
            f"<a href='{url}'><img class='item-thumb' loading='lazy' decoding='async' "
            f"src='/thumb?root={e['root']}&amp;path={quote(e['cover_rel'])}&amp;w=320' alt=''></a>"
        )

    sum_html = f"<p class='item-sum'>{sum_h}</p>" if sum_h else ""
    read_cls = " is-read" if is_read else ""
    star_cls = " on" if is_star else ""
    star_tip = "取消星标" if is_star else "加入星标"

    date_badge = f"<span class='num'>{esc(e['date'])}</span>" if e["date"] else ""
    return (
        f"<div class='item-row{read_cls}' data-id='{esc(e['id'])}' data-sid='{esc(e['sid'])}' data-href='{url}'>"
        f"<div class='item-main'>"
        f"<div class='item-top'><span class='unread-dot'></span><span class='read-pill'>✓ 已读</span>{zone_html}{coll_html}{bi_html}{genre_html}{date_badge}</div>"
        f"<a class='item-title' href='{url}'>{title_h}</a>"
        f"{sum_html}"
        f"<div class='item-foot'>{tags_html}<div class='item-meta-end num'>{''.join(meta_end)}</div></div>"
        f"</div>"
        f"<div class='item-side'>"
        f"<button type='button' class='star-btn{star_cls}' data-id='{esc(e['id'])}' data-sid='{esc(e['sid'])}' title='{star_tip}' aria-pressed='{'true' if is_star else 'false'}'>{_ico('star')}</button>"
        f"{thumb_html}</div></div>"
    )


def _render_sidebar(facets: dict[str, Any], counts: dict[str, int], flt: dict[str, Any]) -> str:
    def vbtn(view_k: str, label: str, cnt_id: str, cnt_val: int, ico_name: str) -> str:
        on = " on" if (flt["state"] == "all" and not flt["zone"] and flt["view"] == view_k) else ""
        return (
            f"<button type='button' class='sb-item{on}' data-view-btn='{view_k}'>"
            f"<span class='sb-item-l'>{_ico(ico_name, 'sb-ico')}<span class='sb-name'>{label}</span></span>"
            f"<span id='{cnt_id}' class='sb-cnt num'>{cnt_val}</span></button>"
        )

    def sbtn(st_k: str, label: str, cnt_id: str, cnt_val: int, ico_name: str) -> str:
        on = " on" if flt["state"] == st_k else ""
        return (
            f"<button type='button' class='sb-item{on}' data-state-btn='{st_k}'>"
            f"<span class='sb-item-l'>{_ico(ico_name, 'sb-ico')}<span class='sb-name'>{label}</span></span>"
            f"<span id='{cnt_id}' class='sb-cnt num'>{cnt_val}</span></button>"
        )

    persp_html = (
        "<div class='sb-sec'><div class='sb-hd'><span>快捷视角</span></div><div class='sb-list'>"
        + vbtn("all", "全部文章", "cnt-all", counts["all"], "doc")
        + vbtn("inbox", "00-收件箱", "cnt-inbox", counts["inbox"], "tray")
        + sbtn("unread", "未读", "cnt-unread", counts["unread"], "unread")
        + sbtn("star", "星标", "cnt-star", counts["star"], "star")
        + vbtn("bilingual", "双语译文", "cnt-bilingual", counts["bilingual"], "globe")
        + project_link()
        + "</div></div>"
    )

    topic_rows = []
    for t in facets.get("topics", []):
        on = " on" if flt["zone"] == t["zone"] else ""
        num_h = f"<span class='sb-num'>{esc(t['num'])}</span>" if t["num"] else ""
        topic_rows.append(
            f"<button type='button' class='sb-item{on}' data-zone-btn='{esc(t['zone'])}' title='{esc(t['zone'])}'>"
            f"<span class='sb-item-l'>{num_h}<span class='sb-name'>{esc(t['name'])}</span></span>"
            f"<span class='sb-cnt num'>{t['count']}</span></button>"
        )
    topics_html = (
        f"<div class='sb-sec'><div class='sb-hd'><span>主题目录（{len(topic_rows)}）</span></div>"
        f"<div class='sb-list'>{''.join(topic_rows)}</div></div>"
    )

    genre_all = facets.get("genres", [])
    genre_btns = "".join(
        f"<button type='button' class='sb-tag{' on' if t['genre'] in flt.get('genres', []) else ''}' data-genre='{esc(t['genre'])}'>"
        f"<span class='sn'>{esc(t['genre'])}</span><span class='sc num'>{t['count']}</span></button>"
        for t in genre_all
    )
    genre_sec = f"<div class='sb-sec'><div class='sb-hd'><span>体裁</span></div><div class='tag-grid-2'>{genre_btns}</div></div>" if genre_btns else ""

    issue_all = facets.get("issues", [])
    issue_sec = ""
    if issue_all:
        issue_initial = "".join(
            f"<button type='button' class='sb-tag{' on' if t['tag'] in flt['tags'] else ''}' data-tag='{esc(t['tag'])}'>"
            f"<span class='sn'>{esc(t['short'])}</span><span class='sc num'>{t['count']}</span></button>"
            for t in issue_all[:12]
        )
        more_txt = "收起部分议题" if len(issue_all) <= 12 else f"展开全部 {len(issue_all)} 个议题"
        issue_style = " style='display:none'" if len(issue_all) <= 12 else ""
        issue_sec = (
            f"<div class='sb-sec'><div class='sb-hd'><span>核心议题（{len(issue_all)}）</span></div>"
            "<input type='search' id='issue-filter' class='entity-search' placeholder='搜议题名…'>"
            f"<div id='sb-issue-wrap' class='tag-wrap'>{issue_initial}</div>"
            f"<button type='button' id='issue-more-btn' class='sb-more-btn'{issue_style}>{more_txt}</button>"
            "</div>"
        )

    ent_top = facets.get("entities_top", [])
    ent_all = facets.get("entities_all", [])
    ent_sec = ""
    if ent_all:
        ent_initial = "".join(
            f"<button type='button' class='sb-tag{' on' if t['entity'] in flt.get('entities', []) else ''}' data-entity='{esc(t['entity'])}'>"
            f"<span class='sn'>{esc(t['entity'])}</span><span class='sc num'>{t['count']}</span></button>"
            for t in ent_top[:15]
        )
        has_more_ent = len(ent_all) > min(len(ent_top), 15)
        more_label = "显示长尾 (1~2 篇)" if len(ent_all) > len(ent_top) else "展开全部实体"
        ent_style = "" if has_more_ent else " style='display:none'"
        ent_sec = (
            f"<div class='sb-sec'><div class='sb-hd'><span>实体（高频 {len(ent_top)} / 全部 {len(ent_all)}）</span></div>"
            "<input type='search' id='entity-filter' class='entity-search' placeholder='搜实体，如 claude / codex…'>"
            f"<div id='sb-entity-wrap' class='tag-wrap'>{ent_initial}</div>"
            f"<button type='button' id='entity-more-btn' class='sb-more-btn'{ent_style}>{more_label}</button>"
            "</div>"
        )

    other_all = facets.get("other_tags", [])
    other_sec = ""
    if other_all:
        ob = "".join(
            f"<button type='button' class='sb-tag{' on' if t['tag'] in flt['tags'] else ''}' data-tag='{esc(t['tag'])}'>"
            f"<span class='sn'>{esc(t.get('short', t['tag']))}</span><span class='sc num'>{t['count']}</span></button>"
            for t in other_all
        )
        other_sec = (
            f"<details class='sb-details'><summary>其他未规范标签（{len(other_all)}）</summary>"
            f"<div class='tag-wrap' style='margin-top:6px'>{ob}</div></details>"
        )

    return (
        "<div id='sb-mask' class='drawer-mask'></div>"
        "<aside id='sb' class='sb'>"
        "<div class='sb-mob-hd'><strong>分类与标签</strong><button type='button' id='sb-close' class='pill-btn'>完成</button></div>"
        f"{persp_html}{topics_html}{genre_sec}{issue_sec}{ent_sec}{other_sec}"
        "</aside>"
    )


def _render_filter_bar(total: int, flt: dict[str, Any]) -> str:
    chips = []
    if flt["view"] == "inbox":
        chips.append("<button type='button' class='f-chip' data-clear-key='view'>收件箱 ×</button>")
    elif flt["view"] == "library":
        chips.append("<button type='button' class='f-chip' data-clear-key='view'>仅主题库 ×</button>")
    elif flt["view"] == "bilingual":
        chips.append("<button type='button' class='f-chip' data-clear-key='view'>双语译文 ×</button>")
    if flt["state"] == "unread":
        chips.append("<button type='button' class='f-chip' data-clear-key='state'>未读 ×</button>")
    elif flt["state"] == "star":
        chips.append("<button type='button' class='f-chip' data-clear-key='state'>星标 ×</button>")
    if flt["zone"]:
        chips.append(f"<button type='button' class='f-chip' data-clear-key='zone'>{esc(flt['zone'])} ×</button>")
    if flt["collection"]:
        chips.append(f"<button type='button' class='f-chip' data-clear-key='collection'>合集：{esc(flt['collection'])} ×</button>")
    for t in flt["tags"]:
        chips.append(f"<button type='button' class='f-chip' data-clear-tag='{esc(t)}'>#{esc(t)} ×</button>")
    for g in flt.get("genres", []):
        chips.append(f"<button type='button' class='f-chip' data-clear-genre='{esc(g)}'>体裁：{esc(g)} ×</button>")
    for ent in flt.get("entities", []):
        chips.append(f"<button type='button' class='f-chip' data-clear-entity='{esc(ent)}'>实体：{esc(ent)} ×</button>")
    if flt["q"]:
        chips.append(f"<button type='button' class='f-chip' data-clear-key='q'>搜：{esc(flt['q'])} ×</button>")
    clr = "<button type='button' class='clear-btn' id='clear-all-btn'>清除全部</button>" if chips else ""
    sort_lbl = "最早" if flt["sort"] == "asc" else "最新"
    return (
        f"<div id='filter-bar' class='filter-bar'>"
        f"<div class='filter-chips'><span class='res-cnt num'>共 {total} 篇</span>{''.join(chips)}{clr}</div>"
        f"<button type='button' class='sort-btn' id='sort-toggle-btn' title='切换排序方向'>{_ico('sort', 'ico-xs')}<span>{sort_lbl}</span></button>"
        "</div>"
    )


def home_page(params: dict[str, list[str]]) -> str:
    entries = get_index()
    facets = get_facets()
    state_data = state_store.snapshot()
    flt = parse_filter_params(params)
    counts = compute_view_counts(entries, state_data)
    filtered = filter_entries(entries, state_data, flt)
    total = len(filtered)
    shown_items = filtered[:PAGE_SIZE]

    today_dt = datetime.now(TZ_LOCAL)
    feed_chunks: list[str] = []
    cur_group: str | None = None
    for e in shown_items:
        g = time_bucket(e["date"], today_dt)
        if g != cur_group:
            if cur_group is not None:
                feed_chunks.append("</div>")
            cur_group = g
            feed_chunks.append(f"<div class='group-hd' data-group='{esc(g)}'>{esc(g)}</div><div class='feed-list'>")
        feed_chunks.append(_render_item_row(e, state_data, flt["q"], flt))
    if cur_group is not None:
        feed_chunks.append("</div>")
    if not shown_items:
        feed_chunks.append("<div class='empty-box'>当前筛选条件下暂无文章，可尝试切换分类或清除筛选。</div>")

    rem = max(0, total - len(shown_items))
    load_more_html = (
        f"<button type='button' id='load-more-btn' class='load-more-btn'>加载更多（还有 <span class='num'>{rem}</span> 篇）</button>"
        if rem > 0 else ""
    )

    mob_bar = (
        "<div class='mob-bar'>"
        "<button type='button' class='mob-chip' data-view-btn='all'>全部</button>"
        "<button type='button' class='mob-chip' data-view-btn='inbox'>收件箱</button>"
        "<button type='button' class='mob-chip' data-state-btn='unread'>未读</button>"
        "<button type='button' class='mob-chip' data-state-btn='star'>星标</button>"
        + project_link(mobile=True)
        + f"<button type='button' id='mob-filter-btn' class='mob-chip mob-filter-btn'>{_ico('sliders', 'ico-xs')}<span class='mob-flt-lbl'>筛选</span></button>"
        "</div>"
    )

    facets_json = json.dumps(facets, ensure_ascii=False).replace("</", "<\\/")
    flt_json = json.dumps(flt, ensure_ascii=False).replace("</", "<\\/")

    inner = (
        topbar(q=flt["q"], show_sb_toggle=True)
        + "<div id='ws' class='ws'>"
        + _render_sidebar(facets, counts, flt)
        + "<main class='feed-col'>"
        + mob_bar
        + _render_filter_bar(total, flt)
        + f"<div id='feed-host' data-flt='{esc(flt_json)}' data-shown='{len(shown_items)}' data-total='{total}' data-limit='{PAGE_SIZE}'>"
        + "".join(feed_chunks)
        + "</div>"
        + f"<div id='load-more-wrap' class='load-more-wrap'>{load_more_html}</div>"
        + "</main></div>"
        + f"<script type='application/json' id='facets-data'>{facets_json}</" + "script>"
    )
    return page_shell("首页", inner)


def read_page(params: dict[str, list[str]]) -> tuple[str, int]:
    entries = get_index()
    rootk = (params.get("root") or ["kb"])[0]
    rel = (params.get("path") or [""])[0].lstrip("/")
    entry = next((e for e in entries if e["root"] == rootk and e["rel"] == rel), None)
    if not entry:
        return page_shell(
            "未找到",
            read_topbar(back_href="/", back_lbl="知识库")
            + "<main class='feed-col' style='padding:28px 16px'><div class='empty-box'>文章未找到，可能已归档移动或删除。<p style='margin-top:14px'><a class='pill-btn on' href='/'>返回知识库首页</a></p></div></main>",
        ), 404

    body_html, toc_items, is_bi = render_md(entry)
    has_toc = len(toc_items) >= 2
    toc_links_html = "".join(
        f"<a class='toc-link toc-l{lvl}' data-lang='{lang}' href='#{hid}'>{esc(txt)}</a>"
        for lvl, hid, txt, lang in toc_items[:100]
    ) if has_toc else ""

    # Previous / Next within same zone (or entire library if inbox)
    same = [e for e in entries if (e["zone"] == entry["zone"] if entry["zone"] else True)]
    idx = next((i for i, e in enumerate(same) if e["rel"] == entry["rel"]), -1)
    prev_html = "<div></div>"
    next_html = "<div></div>"
    if idx > 0:
        p = same[idx - 1]
        prev_html = (
            f"<a href='/read?root={p['root']}&amp;path={quote(p['rel'])}'>"
            f"<span class='pdir'>较新一篇</span>{esc(p['title'][:46])}</a>"
        )
    if 0 <= idx and idx + 1 < len(same):
        n = same[idx + 1]
        next_html = (
            f"<a class='next' href='/read?root={n['root']}&amp;path={quote(n['rel'])}'>"
            f"<span class='pdir'>较旧一篇</span>{esc(n['title'][:46])}</a>"
        )

    # Collection siblings quick nav
    coll_html = ""
    if entry["collection"]:
        siblings = sorted(
            [e for e in entries if e["zone"] == entry["zone"] and e["collection"] == entry["collection"]],
            key=lambda x: x["rel"].lower(),
        )
        if len(siblings) >= 2:
            lis = "".join(
                f"<li><a class='{'cur' if x['rel'] == entry['rel'] else ''}' href='/read?root={x['root']}&amp;path={quote(x['rel'])}'>{esc(x['title'])}</a></li>"
                for x in siblings
            )
            coll_html = (
                f"<details class='coll-box'><summary>{_ico('folder', 'ico-xs')}<span>同合集文章：{esc(entry['collection'])}（{len(siblings)} 篇）</span></summary>"
                f"<ol class='coll-list'>{lis}</ol></details>"
            )

    back_href = "/?view=inbox" if entry["zone"] == "00-收件箱" else (f"/?zone={quote(entry['zone'])}" if entry["zone"] else "/")
    back_lbl = "收件箱" if entry["zone"] == "00-收件箱" else (entry["zone_short"] or "知识库")

    crumbs: list[str] = []
    if entry["zone"]:
        z_txt = "00-收件箱" if entry["zone_num"] == "00" else entry["zone"]
        crumbs.append(f"<a class='art-crumb-link' href='{back_href}'>{esc(z_txt)}</a>")
    if entry["collection"]:
        if crumbs:
            crumbs.append("<span class='art-crumb-sep'>›</span>")
        crumbs.append(
            f"<a class='art-crumb-link' href='/?collection={quote(entry['collection'])}'>{_ico('folder', 'ico-xs')}<span>{esc(entry['collection'])}</span></a>"
        )
    if entry.get("genre"):
        crumbs.append(f"<a class='genre-badge' href='/?genre={quote(entry['genre'])}'>{esc(entry['genre'])}</a>")
    if entry["bilingual"]:
        crumbs.append("<span class='bi-badge'>双语译文</span>")

    orig_title_html = (
        f"<p class='art-orig-title'>{esc(entry['original_title'])}</p>"
        if entry["original_title"] else ""
    )

    date_meta = f"<span>采集 {esc(entry['collected'])}</span>" if entry["date"] else "<span>未标注日期</span>"
    meta_bits = [date_meta, f"<span>约 {entry['read_mins']} 分钟</span>"]
    if entry["img_count"]:
        meta_bits.append(f"<span>{entry['img_count']} 张配图</span>")
    if entry["source"]:
        meta_bits.append(f"<span>{esc(entry['source'])}</span>")

    tags_html = ""
    tp = []
    for t in entry["tags"]:
        tp.append(
            f"<a class='tag-pill ax-topic' href='/?tag={quote(t)}'>{esc(parse_issue_short(t))}</a>"
        )
    for ent in entry["entities"]:
        tp.append(
            f"<a class='tag-pill ax-entity' href='/?entity={quote(ent)}'>{esc(ent)}</a>"
        )
    if tp:
        tags_html = f"<div class='art-tags'>{''.join(tp)}</div>"

    lang_bar = ""
    if is_bi:
        lang_bar = (
            "<div class='lang-bar'>"
            "<div class='lang-seg' role='tablist'>"
            "<button type='button' class='on' data-lang-pick='bilingual'>双语（中文置顶）</button>"
            "<button type='button' data-lang-pick='zh'>仅看中文</button>"
            "<button type='button' data-lang-pick='orig'>仅看原文</button>"
            "</div></div>"
        )

    is_random = (params.get("mode") or [""])[0].strip() == "random"
    scope_flt = parse_filter_params(params)
    allow_read = (params.get("allow_read") or [""])[0].strip() == "1"
    next_rand_pairs = [("exclude", entry["rel"])] + _scope_pairs(scope_flt)
    if allow_read:
        next_rand_pairs.append(("allow_read", "1"))
    next_rand_href = "/random?" + urlencode(next_rand_pairs)

    rem_unread = 0
    random_bar_html = ""
    if is_random:
        pool_flt = dict(scope_flt)
        pool_flt["state"] = "unread"
        rem_unread = len(filter_entries(entries, state_store.snapshot(), pool_flt))
        scope_parts = []
        if scope_flt["view"] == "inbox":
            scope_parts.append("00-收件箱")
        elif scope_flt["view"] == "bilingual":
            scope_parts.append("双语译文")
        if scope_flt["zone"]:
            scope_parts.append(scope_flt["zone"])
        if scope_flt["collection"]:
            scope_parts.append(f"合集 {scope_flt['collection']}")
        scope_parts.extend(scope_flt.get("genres") or [])
        scope_parts.extend(parse_issue_short(t) for t in (scope_flt.get("tags") or []))
        scope_parts.extend(scope_flt.get("entities") or [])
        if scope_flt["q"]:
            scope_parts.append(f"搜 {scope_flt['q']}")
        scope_desc = " · ".join(scope_parts) if scope_parts else "全库未读"
        if allow_read:
            scope_desc += "（含已读回顾）"
        random_bar_html = (
            "<div class='random-bar'>"
            "<div class='random-bar-info'>"
            f"<strong>{_ico('shuffle')}<span>随机学习模式</span></strong>"
            f"<span>范围：{esc(scope_desc)} · 剩余 <span class='num'>{rem_unread}</span> 篇未读（按 N 切下一篇）</span>"
            "</div>"
            "<div class='random-bar-actions'>"
            f"<button type='button' id='random-done-next' class='pill-btn on' data-next-href='{esc(next_rand_href)}'>✓ 标为已读，随机下一篇</button>"
            f"<a id='random-skip-next' class='pill-btn' href='{esc(next_rand_href)}'>跳过，换一篇</a>"
            "</div></div>"
        )

    toc_rail = (
        f"<aside class='toc-rail'><div class='toc-title'>文章目录</div>{toc_links_html}</aside>"
        if has_toc else ""
    )
    toc_drawer = (
        "<div id='toc-mask' class='drawer-mask'></div>"
        "<div id='toc-drawer' class='drawer'>"
        "<div class='drawer-hd'><strong>文章目录</strong>"
        "<button type='button' id='toc-close' class='pill-btn'>完成</button></div>"
        f"{toc_links_html}</div>"
        if has_toc else ""
    )
    fabs = (
        "<div class='fab-stack'>"
        + (f"<button type='button' id='toc-fab' class='fab'>{_ico('list')}<span>目录</span></button>" if has_toc else "")
        + f"<button type='button' id='top-fab' class='fab' title='回到顶部'>{_ico('arrow_up')}</button>"
        + "</div>"
    )
    lightbox = (
        "<div id='lb' class='lb'>"
        "<div class='lb-bar'><span id='lb-cnt'></span><span id='lb-cap' class='lb-cap'></span>"
        "<span><a id='lb-orig' class='lb-btn' href='#' target='_blank' rel='noopener'>原图</a> "
        "<button type='button' id='lb-close' class='lb-btn'>关闭</button></span></div>"
        "<div class='lb-stage'><img id='lb-img' src='' alt=''></div>"
        "<button type='button' id='lb-prev' class='lb-nav lb-prev'>‹</button>"
        "<button type='button' id='lb-next' class='lb-nav lb-next'>›</button>"
        "</div>"
    )

    bottom_nav_html = random_bar_html if is_random else f"{coll_html}<div class='pager'>{prev_html}{next_html}</div>"
    crumbs_html = f"<div class='art-crumbs'>{''.join(crumbs)}</div>" if crumbs else ""
    main_html = (
        f"<div id='art-root' class='read-shell{' has-toc' if has_toc else ''}' data-id='{esc(entry['id'])}' data-sid='{esc(entry['sid'])}' data-lang-mode='bilingual'>"
        "<div class='read-col'>"
        "<div class='art-card'>"
        "<div class='art-head'>"
        f"{crumbs_html}"
        f"<h1>{esc(entry['title'])}</h1>"
        f"{orig_title_html}"
        f"<div class='art-meta num'>{''.join(meta_bits)}</div>{tags_html}"
        "</div>"
        f"{lang_bar}"
        f"<article class='body'>{body_html}</article>"
        "</div>"
        f"{bottom_nav_html}"
        "</div>"
        f"{toc_rail}{toc_drawer}</div>{fabs}{lightbox}"
    )
    top_html = read_topbar(
        back_href=back_href,
        back_lbl=back_lbl,
        entry=entry,
        orig_url=entry["source_url"],
        is_random=is_random,
        rem_unread=rem_unread,
        next_rand_href=next_rand_href,
    )
    return page_shell(entry["title"], top_html + main_html), 200


def random_page(params: dict[str, list[str]]) -> tuple[int, dict[str, str], str]:
    entries = get_index()
    state_data = state_store.snapshot()
    flt = parse_filter_params(params)
    allow_read = (params.get("allow_read") or [""])[0].strip() == "1"
    exclude = (params.get("exclude") or [""])[0].strip().lstrip("/")

    pool_flt = dict(flt)
    pool_flt["state"] = "all" if allow_read else "unread"
    candidates = filter_entries(entries, state_data, pool_flt)
    if exclude and len(candidates) > 1:
        others = [e for e in candidates if e["rel"] != exclude]
        if others:
            candidates = others

    scope_pairs = _scope_pairs(flt)
    if candidates:
        chosen = secrets.choice(candidates)
        qpairs = [("root", chosen["root"]), ("path", chosen["rel"]), ("mode", "random")] + scope_pairs
        if allow_read:
            qpairs.append(("allow_read", "1"))
        return 302, {"Location": "/read?" + urlencode(qpairs), "Cache-Control": "no-store"}, ""

    review_pairs = scope_pairs + [("allow_read", "1")]
    review_href = "/random?" + urlencode(review_pairs)
    has_scope = bool(scope_pairs)
    msg = "当前筛选范围内暂无匹配文章。" if allow_read else "当前范围内的未读文章已全部学完！"
    btns = []
    if has_scope and not allow_read:
        btns.append("<a class='pill-btn on' href='/random'>从全库未读随机学习</a>")
    if not allow_read:
        btns.append(f"<a class='pill-btn{' on' if not has_scope else ''}' href='{esc(review_href)}'>随机回顾一篇已读</a>")
    btns.append("<a class='pill-btn' href='/'>返回知识库首页</a>")
    html = page_shell(
        "随机学习",
        read_topbar(back_href="/", back_lbl="知识库")
        + "<main class='feed-col' style='padding:36px 16px'>"
        + f"<div class='empty-box'><div class='done-ico'>{_ico('check_circle')}</div>"
        + f"<p style='font-size:1.05rem;font-weight:600;color:var(--ink);margin:0 0 18px'>{esc(msg)}</p>"
        + f"<div style='display:flex;gap:10px;justify-content:center;flex-wrap:wrap'>{''.join(btns)}</div></div></main>",
    )
    return 200, {"Cache-Control": "no-store"}, html


# ---------------------------------------------------------------------------
# HTTP Auth, Rate Limiting & Request Handler
# ---------------------------------------------------------------------------

LOGIN_FORM = (
    "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
    "<meta name='viewport' content='width=device-width,initial-scale=1'>"
    f"{ICON_HEAD_TAGS}"
    "<title>知识库阅读器 · 登录</title>"
    "<style>:root{color-scheme:light dark;--bg:#F5F5F7;--card:#FFFFFF;--ink:#1D1D1F;--muted:#6E6E73;--bd:rgba(0,0,0,.08);--inp:rgba(118,118,128,.12);--acc:#007AFF;--acc-h:#0066D6}"
    "@media(prefers-color-scheme:dark){:root{--bg:#0D0D0F;--card:#1C1C1E;--ink:#F5F5F7;--muted:#8E8E93;--bd:rgba(255,255,255,.10);--inp:rgba(118,118,128,.24);--acc:#0A84FF;--acc-h:#409CFF}}"
    "body{margin:0;background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,'SF Pro Text','PingFang SC',sans-serif;"
    "-webkit-font-smoothing:antialiased;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:20px}"
    ".box{width:100%;max-width:368px;background:var(--card);border:1px solid var(--bd);border-radius:18px;padding:30px 28px;box-shadow:0 12px 36px rgba(0,0,0,.08)}"
    ".login-brand{margin:0 0 8px;font-size:1.22rem;font-weight:700;letter-spacing:-.015em;display:flex;align-items:center;gap:10px}"
    ".login-brand .brand-logo{width:28px;height:28px;border-radius:7px;display:block;flex:0 0 auto}"
    "p{margin:0 0 20px;color:var(--muted);font-size:.86rem}"
    "input{width:100%;padding:11px 13px;font-size:16px;border:1px solid transparent;border-radius:10px;background:var(--inp);color:var(--ink);box-sizing:border-box;outline:none;transition:background .15s,border-color .15s,box-shadow .15s}"
    "input:focus{background:var(--card);border-color:var(--acc);box-shadow:0 0 0 3px rgba(0,122,255,.18)}"
    "button{width:100%;margin-top:12px;padding:11px;font-size:15px;font-weight:600;border:none;border-radius:10px;background:var(--acc);color:#fff;cursor:pointer;transition:background .15s}"
    "button:hover{background:var(--acc-h)}.err{color:#FF3B30;font-size:.84rem;margin-top:10px}</style></head><body>"
    f"<div class='box'><h2 class='login-brand'>{BRAND_LOGO_INLINE_SVG}<span>知识库阅读器</span></h2><p>输入访问令牌，验证一次后 1 年免输。</p>"
    "<form method='post' action='/login'>"
    "<input name='k' type='password' autocomplete='current-password' autofocus placeholder='输入访问令牌'>"
    "<button type='submit'>进入阅读器</button></form></div></body></html>"
)

def login_form(destination: str) -> str:
    if not PROJECT_ROUTE.fullmatch(destination):
        return LOGIN_FORM
    return LOGIN_FORM.replace("</form>", f"<input type='hidden' name='next' value='{destination}'></form>")


_login_fails: dict[str, list[float]] = {}
_login_lock = threading.Lock()


def check_login_rate(ip: str) -> bool:
    now = time.time()
    with _login_lock:
        ts = [t for t in _login_fails.get(ip, []) if now - t < 900]
        _login_fails[ip] = ts
        return len(ts) < 5


def record_login_fail(ip: str) -> None:
    now = time.time()
    with _login_lock:
        ts = [t for t in _login_fails.get(ip, []) if now - t < 900]
        ts.append(now)
        _login_fails[ip] = ts


def _serialize_article_item(e: dict[str, Any], state_data: dict[str, Any], q: str = "") -> dict[str, Any]:
    vis_tags, extra_cnt = pick_card_pills(e["tags"], e["entities"])
    snip = search_snippet(e, q) if q else e["summary"]
    return {
        "id": e["id"],
        "sid": e["sid"],
        "root": e["root"],
        "label": e["label"],
        "rel": e["rel"],
        "zone": e["zone"],
        "zone_num": e["zone_num"],
        "zone_short": e["zone_short"],
        "collection": e["collection"],
        "title": e["title"],
        "original_title": e["original_title"],
        "bilingual": e["bilingual"],
        "genre": e["genre"],
        "date": e["date"],
        "mins": e["read_mins"],
        "imgs": e["img_count"],
        "source": e["source"],
        "tags": e["tags"],
        "entities": e["entities"],
        "tags_display": vis_tags,
        "tags_extra": extra_cnt,
        "summary": (snip or "")[:180],
        "cover": e["cover_rel"],
        "is_read": state_store.is_read(state_data, e["id"], e["sid"]),
        "is_star": state_store.is_star(state_data, e["id"], e["sid"]),
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        msg = fmt % args
        msg = re.sub(r'([?&]k=)[^&\s"]+', r'\1***', msg)
        sys.stderr.write("%s - %s\n" % (self.address_string(), msg))

    def token_ok(self, val: str) -> bool:
        if not val or not TOKEN:
            return False
        v = val.strip()
        if v.startswith("READER_TOKEN="):
            v = v.split("=", 1)[1].strip()
        return secrets.compare_digest(v, TOKEN)

    def authed(self, params: dict[str, list[str]]) -> bool:
        if not TOKEN:
            return True
        raw_cookie = self.headers.get("Cookie", "")
        if raw_cookie:
            c = http.cookies.SimpleCookie()
            try:
                c.load(raw_cookie)
                m = c.get("reader_token")
                if m and secrets.compare_digest(m.value, TOKEN):
                    return True
            except Exception:
                pass
        k = (params.get("k") or [""])[0]
        return self.token_ok(k)

    def send_html(self, body: str, code: int = 200) -> None:
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        if PROJECT_ROUTE.fullmatch(urlparse(self.path).path):
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, obj: Any, code: int = 200) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_bytes(self, data: bytes, content_type: str, cache_control: str = "public, max-age=604800") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(data)

    def set_auth_cookie(self, redirect_to: str = "/") -> None:
        self.send_response(302)
        self.send_header("Location", redirect_to)
        self.send_header("Set-Cookie", f"reader_token={TOKEN}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax")
        self.end_headers()

    def resolve(self, params: dict[str, list[str]]) -> str | None:
        refresh_roots()
        rootk = (params.get("root") or ["kb"])[0]
        rel = (params.get("path") or [""])[0].lstrip("/")
        if rootk not in ROOTMAP or not rel:
            return None
        root = ROOTMAP[rootk][1]
        p = os.path.realpath(os.path.join(root, rel))
        if not p.startswith(root + os.sep) and p != root:
            return None
        return p if os.path.isfile(p) else None

    def read_json_body(self, max_bytes: int = 524288) -> dict[str, Any]:
        raw_len = int(self.headers.get("Content-Length", "0") or "0")
        if raw_len > max_bytes:
            raise ValueError("payload too large")
        raw = self.rfile.read(max(0, raw_len)).decode("utf-8", errors="ignore")
        return json.loads(raw) if raw.strip() else {}

    def do_POST(self) -> None:
        u = urlparse(self.path)
        if u.path == "/login":
            ip = self.client_address[0]
            if not check_login_rate(ip):
                self.send_html(LOGIN_FORM.replace("</form>", "<p class='err'>尝试次数过多，请 15 分钟后再试。</p></form>"), 429)
                return
            length = min(int(self.headers.get("Content-Length", "0") or "0"), 4096)
            body = self.rfile.read(length).decode("utf-8", errors="ignore")
            form = parse_qs(body)
            destination = (form.get("next") or [""])[0]
            k = (form.get("k") or [""])[0]
            if self.token_ok(k):
                self.set_auth_cookie(destination if PROJECT_ROUTE.fullmatch(destination) else "/")
            else:
                record_login_fail(ip)
                self.send_html(login_form(destination).replace("</form>", "<p class='err'>令牌无效，请重新输入。</p></form>"), 401)
            return

        if u.path in ("/api/sync", "/api/state"):
            if not self.authed({}):
                self.send_json({"ok": False, "error": "未认证"}, 401)
                return
            if self.headers.get("X-Requested-With") != "md-reader":
                self.send_json({"ok": False, "error": "非法请求"}, 403)
                return
            if u.path == "/api/sync":
                res = trigger_sync()
                self.send_json(res, 200 if res.get("ok") else 500)
                return
            try:
                payload = self.read_json_body(524288)
            except ValueError:
                self.send_json({"ok": False, "error": "状态数据过大"}, 413)
                return
            except Exception:
                self.send_json({"ok": False, "error": "无效 JSON"}, 400)
                return
            merged = state_store.merge(payload)
            self.send_json({"ok": True, "state": merged}, 200)
            return

        self.send_error(404)

    def do_GET(self) -> None:
        u = urlparse(self.path)
        if u.path == "/healthz":
            self.send_bytes(b"ok", "text/plain; charset=utf-8", "no-store")
            return
        if u.path == "/favicon.svg":
            self.send_bytes(FAVICON_SVG.encode("utf-8"), "image/svg+xml; charset=utf-8")
            return
        if u.path == "/favicon.ico":
            self.send_bytes(_render_icon_assets()["ico"], "image/x-icon")
            return
        if u.path == "/apple-touch-icon.png":
            self.send_bytes(_render_icon_assets()["png"], "image/png")
            return
        params = parse_qs(u.query)
        if not self.authed(params):
            if u.path.startswith("/api/"):
                self.send_json({"ok": False, "error": "未认证"}, 401)
            else:
                self.send_html(login_form(u.path), 401)
            return
        if params.get("k"):
            rest = [(k, v[0]) for k, v in params.items() if k != "k"]
            clean = u.path + (("?" + "&".join(f"{quote(k)}={quote(v)}" for k, v in rest)) if rest else "")
            self.set_auth_cookie(clean or "/")
            return
        try:
            if u.path == "/":
                self.send_html(home_page(params))
            elif PROJECT_ROUTE.fullmatch(u.path):
                body, code = projects_page(u.path)
                self.send_html(body, code)
            elif u.path == "/read":
                body, code = read_page(params)
                self.send_html(body, code)
            elif u.path == "/random":
                code, hdrs, body = random_page(params)
                if code == 302:
                    self.send_response(302)
                    for hk, hv in hdrs.items():
                        self.send_header(hk, hv)
                    self.end_headers()
                else:
                    data = body.encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("X-Robots-Tag", "noindex, nofollow")
                    for hk, hv in hdrs.items():
                        self.send_header(hk, hv)
                    self.end_headers()
                    self.wfile.write(data)
            elif u.path == "/api/state":
                self.send_json({"ok": True, "state": state_store.snapshot()})
            elif u.path == "/api/facets":
                out = {"ok": True}
                out.update(get_facets())
                self.send_json(out)
            elif u.path == "/api/articles":
                entries = get_index()
                state_data = state_store.snapshot()
                flt = parse_filter_params(params)
                counts = compute_view_counts(entries, state_data)
                filtered = filter_entries(entries, state_data, flt)
                try:
                    offset = max(0, int((params.get("offset") or ["0"])[0]))
                except ValueError:
                    offset = 0
                try:
                    limit = max(1, min(200, int((params.get("limit") or [str(PAGE_SIZE)])[0])))
                except ValueError:
                    limit = PAGE_SIZE
                page_items = filtered[offset:offset + limit]
                self.send_json({
                    "ok": True,
                    "total": len(filtered),
                    "offset": offset,
                    "limit": limit,
                    "has_more": offset + len(page_items) < len(filtered),
                    "counts": counts,
                    "items": [_serialize_article_item(e, state_data, flt["q"]) for e in page_items],
                })
            elif u.path == "/api/sync-status":
                st = read_sync_status() or {"state": "idle", "finished_at": 0}
                docs = len(get_index())
                self.send_json({
                    "state": st.get("state", "idle"),
                    "started_at": st.get("started_at", 0),
                    "finished_at": st.get("finished_at", 0),
                    "duration_sec": st.get("duration_sec", 0),
                    "summary": st.get("summary", ""),
                    "error": st.get("error", ""),
                    "label": fmt_sync_label(st),
                    "docs": docs,
                })
            elif u.path == "/thumb":
                p = self.resolve(params)
                if not p:
                    self.send_error(404)
                    return
                try:
                    w = int((params.get("w") or ["1080"])[0])
                except ValueError:
                    w = 1080
                serve_thumb(self, p, max(200, min(w, 1920)))
            elif u.path == "/img":
                p = self.resolve(params)
                if not p:
                    self.send_error(404)
                    return
                with open(p, "rb") as f:
                    data = f.read()
                ext = os.path.splitext(p)[1].lower()
                ct = {".png": "image/png", ".gif": "image/gif", ".webp": "image/webp",
                      ".svg": "image/svg+xml"}.get(ext, "image/jpeg")
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "private, max-age=86400")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)
        except BrokenPipeError:
            pass
        except Exception as e:
            import traceback
            traceback.print_exc()
            try:
                self.send_error(500, str(e))
            except Exception:
                pass


if __name__ == "__main__":
    print(f"MD Reader on http://{BIND_ADDR}:{PORT} (auth={'on' if TOKEN else 'off'})", flush=True)
    print("roots:", ROOTMAP, flush=True)
    ThreadingHTTPServer((BIND_ADDR, PORT), Handler).serve_forever()
