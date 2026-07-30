#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
================================================================================
  GitHub Code Scraper  -  (.pyw)
================================================================================
  A modern GUI application that scrapes GitHub code-search results, downloads
  every matching file, and saves them locally with SHA256-based names.

  HOW IT WORKS
  ------------
  1.  User enters a search query (e.g. "Luraph Obfuscator v13.4.5") AND pastes
      their GitHub cookies (code search REQUIRES being logged in).
  2.  The app opens  https://github.com/search?q=<query>&type=code
      (the ``=code`` is always appended).
  3.  It reads the total result count and scrolls through the virtualised
      result list so that all files are collected (e.g. all 115 of them).
  4.  For each result only the **file** link is kept — the repository link that
      sits on the left of the "·" separator is discarded.
  5.  Forks are skipped: when the same file path appears in several repos only
      the **first** (original) occurrence is kept.
  6.  Each file page is resolved to its **raw** URL (equivalent to pressing the
      "Raw" button).
  7.  The raw content is downloaded and saved as ``.lua`` **regardless** of the
      original extension.
  8.  Each file is named with the first 16 characters of its SHA-256 hash.
  9.  After every file has been processed, duplicates sharing the same name are
      removed — only the **largest** copy survives.
  10. All files land in a new folder named after the search query, created in
      the chosen base directory.

  LIBRARIES USED (all required)
  -----------------------------
  - cloudscraper            – Cloudflare-bypassing HTTP client for raw downloads
  - playwright              – browser automation (fallback engine)
  - playwright_stealth      – stealth patches for playwright
  - fake_useragent          – rotating User-Agent strings
  - backoff                 – exponential-backoff retry decorators
  - undetected_chromedriver – anti-detection Chrome driver (primary engine)
  - customtkinter           – modern dark-themed GUI

  RUN
  ---
  Windows :  pythonw github_scraper.pyw
  Linux/Mac: python github_scraper.pyw
================================================================================
"""

# ------------------------------------------------------------------------------
#  Standard-library imports
# ------------------------------------------------------------------------------
import os
import sys
import re
import time
import queue
import hashlib
import shutil
import subprocess
import threading
import traceback
from pathlib import Path
from collections import defaultdict
from urllib.parse import quote_plus

# ------------------------------------------------------------------------------
#  Third-party imports  (networking / retry / user-agent)
# ------------------------------------------------------------------------------
import cloudscraper
import backoff

try:
    from fake_useragent import UserAgent
except Exception:                                  # pragma: no cover
    UserAgent = None

# ------------------------------------------------------------------------------
#  GUI – customtkinter gives a modern dark look; fall back to plain tkinter
# ------------------------------------------------------------------------------
try:
    import customtkinter as ctk
    _HAS_CTK = True
except ImportError:                                # pragma: no cover
    _HAS_CTK = False
    import tkinter as tk


# ==============================================================================
#  CONSTANTS
# ==============================================================================
APP_TITLE = "GitHub Code Scraper"
APP_VERSION = "1.7.5"
GITHUB_BASE = "https://github.com"
RAW_BASE = "https://raw.githubusercontent.com"

# Pastefy API – https://pastefy.app/apikeys  (get your token there)
PASTEFY_API_URL = "https://pastefy.app/api/v2/paste"
PASTEFY_WEB_BASE = "https://pastefy.app/"

# File (next to this script) where the cookie string is saved when the user
# ticks "Remember cookies".  Contains a live GitHub session – keep it private.
try:
    _SCRIPT_DIR = Path(__file__).resolve().parent
except Exception:                       # pragma: no cover  (frozen / REPL)
    _SCRIPT_DIR = Path.cwd()
COOKIE_FILE = _SCRIPT_DIR / "github_cookies.txt"
# File (next to this script) where the Pastefy API key is saved when the user
# ticks "Remember API key".  Keep it private.
PASTEFY_APIKEY_FILE = _SCRIPT_DIR / "pastefy_apikey.txt"

# Regex that validates a GitHub **blob** (file) URL once resolved to absolute.
BLOB_RE = re.compile(
    r"^https?://github\.com/[^/]+/[^/]+/blob/[^/]+/.+$"
)

# Regex that extracts the file path from a blob URL (after the ref segment).
BLOB_PATH_RE = re.compile(r"/blob/[^/]+/(.+)$")

# Characters that are illegal in folder names.
ILLEGAL_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


# ==============================================================================
#  UTILITY FUNCTIONS
# ==============================================================================
def sanitize_folder_name(name: str) -> str:
    """Return a safe folder name derived from the raw search query."""
    name = ILLEGAL_NAME_CHARS.sub("_", name).strip().rstrip(".")
    return name or "github_scraper_results"


def build_search_url(query: str, page: int = 1) -> str:
    """Build a GitHub code-search URL (``=code`` is always present)."""
    q = quote_plus(query)
    url = f"{GITHUB_BASE}/search?q={q}&type=code"
    if page > 1:
        url += f"&p={page}"
    return url


def blob_to_raw(blob_url: str) -> str:
    """
    Convert a GitHub **blob** URL to its **raw** equivalent.

        https://github.com/<u>/<r>/blob/<ref>/<path>
        ->  https://raw.githubusercontent.com/<u>/<r>/<ref>/<path>
    """
    if "/blob/" not in blob_url:
        return blob_url
    return (blob_url
            .replace("https://github.com/", RAW_BASE + "/", 1)
            .replace("/blob/", "/", 1))


def extract_file_path(blob_url: str) -> str | None:
    """Return just the file-path portion of a blob URL (for fork dedup)."""
    m = BLOB_PATH_RE.search(blob_url)
    return m.group(1) if m else None


def short_sha(content: bytes) -> str:
    """Return the first 16 hex characters of the SHA-256 of *content*."""
    return hashlib.sha256(content).hexdigest()[:16]


# ------------------------------------------------------------------------------
#  Folder re-hash  –  recompute every .lua file's SHA256 and rename to match
# ------------------------------------------------------------------------------
REHASH_TEMP_PREFIX = ".__rehash_tmp_"


def rehash_folder(folder, log_fn, progress_fn, stats_fn, stop_flag):
    """
    Re-check a folder of SHA-256-named files.

    Processes **every file** in the folder, regardless of its original
    extension (so you can drop in ``.txt``, ``.lua``, ``.luac``, extensionless
    files, etc.).  Each file is renamed to ``<sha256[:16]>.lua`` — the
    **original extension is discarded and always replaced with ``.lua``**.
    A ``.lua`` file becomes ``<hash>.lua``; a ``.txt`` file becomes
    ``<hash>.lua``; an extensionless file becomes ``<hash>.lua``.

    Use this AFTER you have manually edited / replaced / updated / added
    files: every file's name is rebuilt from its **current** content hash so
    the name always reflects what's inside, and every file ends up with the
    same ``.lua`` extension.

    Collision handling: if two or more files now share the same hash (because
    their contents became identical — even across different original
    extensions), only the **largest** copy is kept and the rest are deleted —
    exactly like the scraper's own dedup pass.

    The rename is done via hidden temp files in a two-phase commit so that
    "swapped" names (e.g. file A's content now hashes to B's name and vice
    versa) never collide or clobber each other.

    Reports progress via *progress_fn* (0-100) and stats via *stats_fn* using
    the keyword ``rehash=(scanned, renamed, removed, final)``.
    """
    folder = Path(folder)
    if not folder.is_dir():
        log_fn(f"[rehash] not a folder: {folder}")
        return None

    # Clean up any leftover temp files from a previous interrupted run.
    # (Temp files carry their own extensionless prefix so we glob by prefix.)
    for stale in folder.iterdir():
        if (stale.is_file()
                and stale.name.startswith(REHASH_TEMP_PREFIX)):
            try:
                stale.unlink()
            except Exception:
                pass

    # Every immediate file child (any extension, including none).
    files = sorted(p for p in folder.iterdir() if p.is_file())
    total = len(files)
    log_fn("=" * 60)
    log_fn(f"[rehash] folder      : {folder}")
    log_fn(f"[rehash] files       : {total}  (any extension -> .lua)")
    log_fn("=" * 60)
    stats_fn(rehash=(0, 0, 0, 0))
    progress_fn(0)

    if total == 0:
        log_fn("[rehash] nothing to do – no files found.")
        progress_fn(100)
        return {"scanned": 0, "renamed": 0, "removed": 0, "final": 0}

    # ---- Pass 1: hash every file, group by its current SHA256[:16] ----------
    # Each member is (path, size).  The target name is always <hash>.lua
    # regardless of the original extension, so we don't need to track ext.
    groups: dict[str, list[tuple[Path, int]]] = defaultdict(list)
    scanned = 0
    for i, f in enumerate(files, 1):
        if stop_flag.is_set():
            log_fn("[rehash] stopped by user.")
            return None
        try:
            content = f.read_bytes()
        except Exception as exc:
            log_fn(f"[rehash] read error {f.name}: {exc}")
            continue
        h = hashlib.sha256(content).hexdigest()[:16]
        groups[h].append((f, len(content)))
        scanned += 1
        progress_fn(i / total * 50)            # first 50% = hashing
        if i % 25 == 0 or i == total:
            log_fn(f"[rehash] hashed {i}/{total}  "
                   f"({len(groups)} unique hash group(s) so far)")
        stats_fn(rehash=(scanned, 0, 0, 0))

    # ---- Pass 2: per group, keep largest; rename keeper to <hash>.lua -------
    # Phase A: move every keeper that needs renaming to a unique hidden temp,
    #          and delete all losers (smaller duplicates) in each group.
    # Phase B: rename the temps to their final <hash>.lua names (all unique
    #          because each hash group has exactly one keeper).
    # This two-phase approach is immune to name swaps / collisions.
    renamed = 0
    removed = 0
    pending: list[tuple[Path, Path, int, str]] = []   # (temp, final, size, orig)
    temp_counter = 0
    total_groups = len(groups)

    for gi, (h, members) in enumerate(groups.items(), 1):
        if stop_flag.is_set():
            break
        members.sort(key=lambda x: x[1], reverse=True)   # largest first
        keeper, ksize = members[0]
        final_path = folder / f"{h}.lua"        # always .lua

        # Delete the smaller duplicates within this group (any extension).
        for loser, _lsize in members[1:]:
            try:
                loser.unlink()
                removed += 1
                log_fn(f"[rehash] removed dup  {loser.name}  "
                       f"(same hash {h}, smaller)")
            except Exception as exc:
                log_fn(f"[rehash] delete error {loser.name}: {exc}")

        if keeper == final_path:
            # Already correctly named – nothing to do.
            pass
        else:
            temp_counter += 1
            # Temp files are extensionless so they never collide with real
            # files and are easy to spot / clean up.
            temp_path = folder / f"{REHASH_TEMP_PREFIX}{temp_counter:06d}"
            try:
                keeper.rename(temp_path)
                pending.append((temp_path, final_path, ksize, keeper.name))
            except Exception as exc:
                log_fn(f"[rehash] temp-move error {keeper.name}: {exc}")

        progress_fn(50 + (gi / total_groups) * 30)       # 50%-80% = grouping
        stats_fn(rehash=(scanned, 0, removed, 0))

    # Phase B: commit the renames.  Each keeper's target name is unique
    # (one keeper per hash group), so no collision is possible here.
    for idx, (temp_path, final_path, ksize, orig_name) in enumerate(pending, 1):
        if stop_flag.is_set():
            # Best-effort: leave the temp where it is so the user can recover.
            log_fn(f"[rehash] stopped – leaving temp file {temp_path.name}")
            break
        try:
            temp_path.rename(final_path)
            renamed += 1
            log_fn(f"[rehash] renamed  {orig_name} -> {final_path.name}  "
                   f"({ksize:,} bytes)")
        except Exception as exc:
            log_fn(f"[rehash] rename error {orig_name} -> {final_path.name}: "
                   f"{exc}")
        progress_fn(80 + (idx / max(1, len(pending))) * 20)  # 80%-100%
        stats_fn(rehash=(scanned, renamed, removed, 0))

    final_count = len([p for p in folder.iterdir() if p.is_file()])
    progress_fn(100)
    stats_fn(rehash=(scanned, renamed, removed, final_count))
    log_fn("=" * 60)
    log_fn(f"[rehash] DONE  —  scanned {scanned}, renamed {renamed}, "
           f"removed {removed}, final {final_count} file(s)")
    log_fn("=" * 60)
    return {"scanned": scanned, "renamed": renamed,
            "removed": removed, "final": final_count}


# ------------------------------------------------------------------------------
#  Remove spaces  –  strip every 0x20 byte from each file's CONTENT
# ------------------------------------------------------------------------------
def remove_spaces_folder(folder, log_fn, progress_fn, stats_fn, stop_flag):
    """
    Pick a folder and remove **every space character** (ASCII 0x20) from the
    *content* of every file inside it.  Filenames are left untouched; only the
    bytes inside each file change.  No other whitespace (tabs, newlines, etc.)
    is affected – only the space character.

    Each file is rewritten atomically (write to a temp file, then ``replace``
    the original) so an interruption can't leave a half-written file.

    Reports progress via *progress_fn* (0-100) and stats via *stats_fn* using
    the keyword ``rmspaces=(scanned, modified, skipped, spaces_removed)``.
    """
    folder = Path(folder)
    if not folder.is_dir():
        log_fn(f"[rmspaces] not a folder: {folder}")
        return None

    # All immediate file children (any extension).  Sub-folders are skipped.
    files = sorted(p for p in folder.iterdir() if p.is_file())
    total = len(files)
    log_fn("=" * 60)
    log_fn(f"[rmspaces] folder    : {folder}")
    log_fn(f"[rmspaces] files     : {total}")
    log_fn("[rmspaces] removing every space (0x20) from each file's CONTENT "
           "(filenames untouched; tabs/newlines kept)")
    log_fn("=" * 60)
    stats_fn(rmspaces=(0, 0, 0, 0))
    progress_fn(0)

    if total == 0:
        log_fn("[rmspaces] nothing to do – no files found.")
        progress_fn(100)
        return {"scanned": 0, "modified": 0, "skipped": 0, "spaces": 0}

    scanned = 0
    modified = 0
    skipped = 0
    total_spaces = 0

    for i, f in enumerate(files, 1):
        if stop_flag.is_set():
            log_fn("[rmspaces] stopped by user.")
            break
        try:
            content = f.read_bytes()
        except Exception as exc:
            log_fn(f"[rmspaces] read error {f.name}: {exc}")
            skipped += 1
            stats_fn(rmspaces=(scanned, modified, skipped, total_spaces))
            progress_fn(i / total * 100)
            continue

        scanned += 1
        count = content.count(b" ")
        if count == 0:
            skipped += 1
            if i % 25 == 0 or i == total:
                log_fn(f"[rmspaces] {i}/{total}  {f.name} – no spaces")
        else:
            new_content = content.replace(b" ", b"")
            tmp = f.with_name(f.name + ".__rmspaces_tmp")
            try:
                tmp.write_bytes(new_content)
                tmp.replace(f)               # atomic on same filesystem
                modified += 1
                total_spaces += count
                log_fn(f"[rmspaces] {i}/{total}  {f.name} – removed "
                       f"{count:,} space(s)  "
                       f"({len(content):,} -> {len(new_content):,} bytes)")
            except Exception as exc:
                log_fn(f"[rmspaces] write error {f.name}: {exc}")
                try:
                    if tmp.exists():
                        tmp.unlink()
                except Exception:
                    pass
                skipped += 1

        stats_fn(rmspaces=(scanned, modified, skipped, total_spaces))
        progress_fn(i / total * 100)

    log_fn("=" * 60)
    log_fn(f"[rmspaces] DONE  —  scanned {scanned}, modified {modified}, "
           f"skipped {skipped}, {total_spaces:,} space(s) removed in total")
    log_fn("=" * 60)
    return {"scanned": scanned, "modified": modified,
            "skipped": skipped, "spaces": total_spaces}


# ------------------------------------------------------------------------------
#  Pastefy upload  –  POST files/folders to https://pastefy.app via API v2
# ------------------------------------------------------------------------------
# Mapping of file-extension -> Pastefy "type" (content language hint).
# Anything not in the map is uploaded without an explicit type.
_PASTEFY_TYPE_MAP = {
    ".lua": "lua", ".luac": "lua",
    ".py": "python", ".pyw": "python",
    ".js": "javascript", ".mjs": "javascript", ".ts": "typescript",
    ".tsx": "typescript", ".jsx": "javascript",
    ".json": "json", ".xml": "xml", ".yaml": "yaml", ".yml": "yaml",
    ".html": "html", ".htm": "html", ".css": "css", ".scss": "scss",
    ".md": "markdown", ".markdown": "markdown",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".hpp": "cpp",
    ".cs": "csharp", ".java": "java", ".kt": "kotlin",
    ".go": "go", ".rs": "rust", ".rb": "ruby", ".php": "php",
    ".sh": "bash", ".bash": "bash", ".zsh": "bash", ".ps1": "powershell",
    ".sql": "sql", ".swift": "swift", ".dart": "dart",
    ".txt": "text", ".log": "text",
    ".toml": "toml", ".ini": "ini", ".cfg": "ini", ".conf": "ini",
    ".bat": "batch", ".cmd": "batch",
}


def _pastefy_type_for(path: Path) -> str:
    """Return the Pastefy content-type hint for a file, or '' if unknown."""
    return _PASTEFY_TYPE_MAP.get(path.suffix.lower(), "")


def _pastefy_post(payload: dict, api_key: str, *, log_fn=None,
                  label: str = "") -> tuple[dict | None, str]:
    """
    Send one POST /api/v2/paste request.

    Returns ``(parsed_json_or_None, error_detail)``.  *error_detail* is '' on
    success or a short string describing the failure (HTTP code + body, or
    exception text).
    """
    import json as _json
    import urllib.request as _ureq
    import urllib.error as _uerr

    body = _json.dumps(payload).encode("utf-8")
    req = _ureq.Request(
        PASTEFY_API_URL,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "github-scraper-pyw/1.7",
        },
    )
    try:
        with _ureq.urlopen(req, timeout=60) as resp:
            data = resp.read().decode("utf-8", errors="replace")
        try:
            return _json.loads(data), ""
        except Exception:
            return {"raw_response": data}, ""
    except _uerr.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        return None, f"HTTP {exc.code}: {detail}"
    except Exception as exc:
        return None, str(exc)


def upload_file_to_pastefy(file_path, api_key: str, *,
                           title: str | None = None,
                           visibility: str = "unlisted",
                           encrypted: bool = False,
                           folder: str = "",
                           tags: list | None = None,
                           ai: bool = False,
                           log_fn=None) -> dict | None:
    """
    Upload a single file to Pastefy via POST /api/v2/paste.

    Returns the parsed JSON response (containing ``paste.id``, ``paste.raw_url``
    etc.) on success, or ``None`` on failure.

    *api_key* is sent as ``Authorization: Bearer <key>``.

    Pastefy can be picky about payload validation, so this function tries a
    sequence of progressively simpler payloads until one succeeds:

      1. Full payload (title + content + visibility + type + encrypted/ai)
      2. content + visibility (no title — Pastefy auto-generates one)
      3. content + title (no visibility — uses server default)
      4. content only (bare minimum)
      5. content + title=<prefixed> (title that doesn't look like a paste ID)

    Strategy 2/3/4 handle the case where the title (a 16-char hex SHA256
    prefix like ``75fbcb57dc567dba.lua``) is being misinterpreted by Pastefy
    as a paste ID, causing a ``ValidationException`` with ``"exists": false``.
    """
    path = Path(file_path)
    if not path.is_file():
        if log_fn:
            log_fn(f"[pastefy] not a file: {path}")
        return None
    if not api_key or not api_key.strip():
        if log_fn:
            log_fn("[pastefy] no API key provided – cannot upload.")
        return None

    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        if log_fn:
            log_fn(f"[pastefy] read error {path.name}: {exc}")
        return None

    vis = visibility or "unlisted"
    fname = title or path.name
    ptype = _pastefy_type_for(path)

    # ---- Build a series of candidate payloads (most-specific → minimal) ---
    payloads: list[tuple[str, dict]] = []

    # 1. Full payload
    p1: dict = {"title": fname, "content": content, "visibility": vis}
    if encrypted:
        p1["encrypted"] = True
    if ai:
        p1["ai"] = True
    if folder:
        p1["folder"] = folder
    if tags:
        p1["tags"] = list(tags)
    if ptype:
        p1["type"] = ptype
    payloads.append(("full", p1))

    # 2. No title (let Pastefy auto-generate) — avoids paste-ID confusion
    p2: dict = {"content": content, "visibility": vis}
    if ptype:
        p2["type"] = ptype
    payloads.append(("no-title", p2))

    # 3. No visibility (use server default) + original title
    p3: dict = {"title": fname, "content": content}
    payloads.append(("no-visibility", p3))

    # 4. Bare minimum: content only
    payloads.append(("content-only", {"content": content}))

    # 5. Prefixed title (so it doesn't look like a paste ID) + visibility
    prefixed_title = f"file_{fname}"
    p5: dict = {"title": prefixed_title, "content": content, "visibility": vis}
    payloads.append(("prefixed-title", p5))

    # ---- Try each payload until one succeeds -----------------------------
    last_err = ""
    for label, payload in payloads:
        # Handle rate-limiting: if the previous attempt was a 429, wait
        # before sending the next request.
        if last_err and "HTTP 429" in last_err:
            wait = 10
            if log_fn:
                log_fn(f"  [rate-limit] HTTP 429 – waiting {wait}s before "
                       f"retrying")
            time.sleep(wait)
        result, err = _pastefy_post(payload, api_key, log_fn=log_fn,
                                    label=fname)
        if result is not None:
            if label != "full" and log_fn:
                log_fn(f"  [ok] succeeded with '{label}' payload")
            return result
        last_err = err
        # Only retry on validation-type errors OR rate-limiting (429);
        # bail on auth/network errors.
        if not err:
            continue
        if not ("ValidationException" in err or "HTTP 400" in err
                or "HTTP 422" in err or "HTTP 500" in err
                or "HTTP 409" in err or "HTTP 429" in err
                or "HTTP 503" in err):
            # Different error class (e.g. 401 auth) — no point retrying.
            break
        if log_fn and "HTTP 429" not in err:
            log_fn(f"  [retry:{label}] failed ({err[:80]})")

    if log_fn:
        log_fn(f"[pastefy] {fname}: all attempts failed — {last_err[:120]}")
    return None


def upload_to_pastefy(targets, api_key: str, *,
                      visibility: str = "unlisted",
                      encrypted: bool = False,
                      ai: bool = False,
                      folder: str = "",
                      save_urls_to: str | None = None,
                      delay: float = 2.0,
                      log_fn=None, progress_fn=None, stats_fn=None,
                      stop_flag=None) -> dict:
    """
    Upload one or more files (or every file inside one or more folders) to
    Pastefy.

    *targets* is a list of paths (files and/or folders).  Folders are
    expanded recursively; files are uploaded directly.

    *delay* – seconds to wait between consecutive uploads (default 2.0).
    Pastefy is fronted by Cloudflare which rate-limits rapid requests, so
    pacing uploads avoids HTTP 429 errors.

    *save_urls_to* (optional) – if given, every successful paste's URL is
    appended to that text file (one per line: ``<filename>\t<url>``).

    Returns a summary dict: ``{scanned, uploaded, errors, urls}``.
    """
    # Build the flat list of files to upload.
    files: list[Path] = []
    for t in targets:
        p = Path(t)
        if p.is_file():
            files.append(p)
        elif p.is_dir():
            files.extend(sorted(p.rglob("*")))
            files = [f for f in files if f.is_file()]
        else:
            if log_fn:
                log_fn(f"[pastefy] skipping (not file/folder): {p}")
    # de-dup, preserve order
    seen: set = set()
    uniq: list[Path] = []
    for f in files:
        rp = f.resolve()
        if rp in seen:
            continue
        seen.add(rp)
        uniq.append(f)
    files = uniq

    total = len(files)
    log_fn("=" * 60)
    log_fn(f"[pastefy] files to upload : {total}")
    log_fn(f"[pastefy] visibility      : {visibility}")
    log_fn(f"[pastefy] encrypted       : {encrypted}")
    log_fn(f"[pastefy] ai              : {ai}")
    log_fn(f"[pastefy] delay           : {delay}s between uploads")
    if folder:
        log_fn(f"[pastefy] folder         : {folder}")
    if save_urls_to:
        log_fn(f"[pastefy] urls saved to  : {save_urls_to}")
    log_fn("=" * 60)
    if stats_fn:
        stats_fn(upload=(0, 0, 0))
    if progress_fn:
        progress_fn(0)

    if total == 0:
        log_fn("[pastefy] nothing to upload.")
        if progress_fn:
            progress_fn(100)
        return {"scanned": 0, "uploaded": 0, "errors": 0, "urls": []}

    uploaded = 0
    errors = 0
    urls: list[str] = []

    for i, f in enumerate(files, 1):
        if stop_flag and stop_flag.is_set():
            log_fn("[pastefy] stopped by user.")
            break
        log_fn(f"[pastefy] {i}/{total}  {f.name}  "
               f"({f.stat().st_size:,} bytes)")
        result = upload_file_to_pastefy(
            f, api_key,
            visibility=visibility, encrypted=encrypted, ai=ai,
            folder=folder, log_fn=log_fn)
        if result and isinstance(result, dict):
            paste = result.get("paste", result)
            pid = paste.get("id")
            raw_url = paste.get("raw_url")
            # Build the URL in the form  https://pastefy.app/<id>/raw
            # (the user wants the raw URL form everywhere – per-file log,
            #  saved URL file, and the comma-separated list).
            if pid:
                url = f"{PASTEFY_WEB_BASE}{pid}/raw"
            elif raw_url:
                # Ensure the API-provided raw_url ends with /raw
                url = raw_url if raw_url.endswith("/raw") else raw_url + "/raw"
            else:
                url = None
            if url:
                uploaded += 1
                urls.append(url)
                log_fn(f"  [ok] {url}")
                if save_urls_to:
                    try:
                        with open(save_urls_to, "a", encoding="utf-8") as fh:
                            fh.write(f"{f.name}\t{url}\n")
                    except Exception as exc:
                        log_fn(f"  [warn] could not save URL: {exc}")
            else:
                errors += 1
                log_fn(f"  [error] unexpected response: {str(result)[:200]}")
        else:
            errors += 1

        if stats_fn:
            stats_fn(upload=(i, uploaded, errors))
        if progress_fn:
            progress_fn(i / total * 100)
        # Pace uploads: wait `delay` seconds before the next file (unless
        # this was the last one or the user asked to stop).  Cloudflare
        # rate-limits Pastefy, so this avoids HTTP 429 errors.
        if i < total and delay > 0 and not (stop_flag and stop_flag.is_set()):
            time.sleep(delay)

    log_fn("=" * 60)
    log_fn(f"[pastefy] DONE  —  {uploaded} uploaded, {errors} error(s)")
    if urls:
        log_fn(f"[pastefy] {len(urls)} paste URL(s) created")
        # Print all URLs as a single comma-separated line (in /raw form)
        # so the user can copy-paste the whole lot at once.
        comma_list = ", ".join(urls)
        log_fn("")
        log_fn("[pastefy] ALL URLS (comma-separated, /raw form):")
        log_fn(comma_list)
        log_fn("")
        # Also save the comma-separated list to a file for easy access.
        if save_urls_to:
            comma_file = save_urls_to.replace(".txt", "_commas.txt") \
                if save_urls_to.endswith(".txt") \
                else save_urls_to + "_commas"
            try:
                Path(comma_file).write_text(comma_list, encoding="utf-8")
                log_fn(f"[pastefy] comma-separated URLs saved to: "
                       f"{comma_file}")
            except Exception as exc:
                log_fn(f"[pastefy] could not save comma list: {exc}")
    log_fn("=" * 60)
    return {"scanned": total, "uploaded": uploaded,
            "errors": errors, "urls": urls}


# ------------------------------------------------------------------------------
#  Cookie parsing
# ------------------------------------------------------------------------------
def parse_cookies(raw: str, log_fn=None) -> list[dict]:
    """
    Parse a cookie string (``name=value; name=value; ...``) or a path to a
    text file containing one, into a list of cookie dicts suitable for both
    Selenium/UC ``add_cookie`` and Playwright ``context.add_cookies``.
    """
    if not raw or not raw.strip():
        return []

    text = raw.strip()
    # If the user gave a path to an existing file, read it.
    if "\n" not in text and ";" not in text and "=" in text:
        candidate = Path(text)
        if candidate.is_file():
            try:
                text = candidate.read_text(encoding="utf-8", errors="ignore")
            except Exception as exc:
                if log_fn:
                    log_fn(f"[cookie] could not read file {text}: {exc}")
                return []

    cookies: list[dict] = []
    for pair in text.split(";"):
        pair = pair.strip()
        if not pair or "=" not in pair:
            continue
        name, _, value = pair.partition("=")
        name = name.strip()
        value = value.strip()
        if not name:
            continue
        is_host = name.startswith("__Host-")
        cookies.append({
            "name": name,
            "value": value,
            "domain": "github.com" if is_host else ".github.com",
            "path": "/",
            "secure": True,
            "httpOnly": True,
        })
    if log_fn and cookies:
        log_fn(f"[cookie] parsed {len(cookies)} cookie(s): "
               f"{', '.join(c['name'] for c in cookies)}")
    return cookies


# ------------------------------------------------------------------------------
#  Chrome version detection  (fixes ChromeDriver 151 vs Chrome 150 mismatch)
# ------------------------------------------------------------------------------
def detect_chrome_major_version(log_fn=None) -> int | None:
    """
    Detect the installed Google Chrome / Chromium major version so we can pin
    ``version_main`` for undetected_chromedriver (otherwise it grabs the
    newest driver which may be ahead of the installed browser).
    """
    candidates: list[str] = []

    if sys.platform.startswith("win"):
        # Windows registry (most reliable on Windows).
        try:
            out = subprocess.check_output(
                ["reg", "query",
                 r"HKEY_CURRENT_USER\Software\Google\Chrome\BLBeacon",
                 "/v", "version"],
                stderr=subprocess.DEVNULL, timeout=8,
            ).decode(errors="ignore")
            m = re.search(r"(\d+)\.", out)
            if m:
                v = int(m.group(1))
                if log_fn:
                    log_fn(f"[browser] Chrome major version (registry): {v}")
                return v
        except Exception:
            pass
        candidates += [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            os.path.expandvars(
                r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        ]
    elif sys.platform == "darwin":
        candidates += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    else:  # Linux
        candidates += [
            "google-chrome", "google-chrome-stable",
            "chromium", "chromium-browser", "chrome",
        ]

    for path in candidates:
        try:
            exe = shutil.which(path) if not os.path.exists(path) else path
            if not exe:
                continue
            out = subprocess.check_output(
                [exe, "--version"],
                stderr=subprocess.DEVNULL, timeout=10,
            ).decode(errors="ignore")
            m = re.search(r"(\d+)\.", out)
            if m:
                v = int(m.group(1))
                if log_fn:
                    log_fn(f"[browser] Chrome major version ({exe}): {v}")
                return v
        except Exception:
            continue

    if log_fn:
        log_fn("[browser] could not auto-detect Chrome version "
               "– letting UC choose")
    return None


# ==============================================================================
#  BROWSER MANAGER
# ==============================================================================
class BrowserManager:
    """
    Drives the GitHub search pages using **undetected_chromedriver** (primary)
    with a **playwright + stealth** fallback.  Cookies are injected into both
    engines so GitHub code search sees an authenticated session.
    """

    # NOTE: each snippet is an arrow-function EXPRESSION.  ``execute_script``
    # wraps it as ``return (<fn>)();`` for Selenium and calls it directly for
    # Playwright, so the same source works on both engines.

    #: Collect every unique blob (file) URL currently in the DOM.
    #: Prefers the modern ``link-to-search-result`` anchors; falls back to any
    #: anchor whose href contains ``/blob/``.
    JS_GET_BLOB_URLS = r"""
() => {
    const out = [];
    const seen = new Set();
    const add = (h) => {
        if (!h) return;
        if (h.indexOf('#') !== -1) h = h.split('#')[0];
        if (!/^https?:\/\/github\.com\/[^\/]+\/[^\/]+\/blob\/[^\/]+\/.+/.test(h)) return;
        if (seen.has(h)) return;
        seen.add(h);
        out.push(h);
    };
    document.querySelectorAll('a[data-testid="link-to-search-result"]')
            .forEach(a => add(a.href));
    if (out.length === 0) {
        document.querySelectorAll('a[href*="/blob/"]').forEach(a => add(a.href));
    }
    return out;
}
"""

    #: Read the total result count (modern ``resolved-count-label`` first,
    #: then the legacy "N results" text).
    JS_GET_TOTAL = r"""
() => {
    const el = document.querySelector('[data-testid="resolved-count-label"]');
    if (el) {
        const t = (el.innerText || el.textContent || '').trim();
        const m = t.match(/([\d,]+)/);
        if (m) return parseInt(m[1].replace(/,/g, ''), 10);
    }
    const txt = document.body ? document.body.innerText : '';
    const m = txt.match(/([\d,]+)\s+(?:code\s+)?results?/i);
    if (m) return parseInt(m[1].replace(/,/g, ''), 10);
    return null;
}
"""

    #: Are we authenticated?  (GitHub code search hides results for anon users)
    JS_IS_LOGGED_IN = r"""
() => {
    const meta = document.querySelector('meta[name="user-login"]');
    if (meta && meta.content && meta.content.trim()) return true;
    if (window.location.href.indexOf('/login') !== -1) return false;
    const t = (document.body ? document.body.innerText : '').toLowerCase();
    if (t.indexOf('sign in to search') !== -1) return false;
    if (t.indexOf('you must be signed in') !== -1) return false;
    return false;
}
"""

    #: Find the "Raw" button href on a file page.
    JS_GET_RAW_HREF = r"""
() => {
    const sel = document.querySelector('a[data-testid="raw-button"]')
              || document.querySelector('a#raw-url')
              || document.querySelector('a[href*="/raw/"]');
    return sel ? sel.href : null;
}
"""

    #: Count currently-rendered result links (for scroll-load progress).
    JS_COUNT_RESULTS = r"""
() => document.querySelectorAll('a[data-testid="link-to-search-result"]').length
"""

    #: Find the GitHub "Next" pagination link.
    #: Returns the absolute URL of the next page, or null when there is no
    #: next page (last page: the anchor is aria-disabled and/or has no href).
    JS_GET_NEXT_PAGE_URL = r"""
() => {
    let next = document.querySelector('a[data-component="Pagination.NextPage"]');
    if (!next) {
        next = document.querySelector('nav[aria-label="Pagination"] a[rel="next"]');
    }
    if (!next) return null;
    if (next.getAttribute('aria-disabled') === 'true') return null;
    if (!next.href) return null;
    return next.href;
}
"""

    #: Detect the current page number from the pagination nav (the anchor
    #: with aria-current="page").  Returns null if not found.
    JS_GET_CURRENT_PAGE = r"""
() => {
    const cur = document.querySelector('a[data-component="Pagination.Page"][aria-current="page"]');
    if (!cur) return null;
    const m = (cur.href || '').match(/[?&]p=(\d+)/);
    return m ? parseInt(m[1], 10) : null;
}
"""

    # ------------------------------------------------------------------ __init__
    def __init__(self, log_fn, headless: bool = True,
                 cookies: list[dict] | None = None):
        self.log = log_fn
        self.headless = headless
        self.cookies = cookies or []
        self.engine: str | None = None
        self.driver = None          # undetected_chromedriver instance
        self.pw = None              # playwright instance
        self.browser = None         # playwright browser
        self.page = None            # playwright page

    # ------------------------------------------------------------------- start
    def start(self) -> bool:
        """Try undetected_chromedriver first, fall back to playwright."""
        try:
            self._start_uc()
            self.engine = "uc"
            self.log("[browser] undetected_chromedriver ready")
            return True
        except Exception as exc:
            self.log(f"[browser] undetected_chromedriver failed: {exc}")
        try:
            self._start_pw()
            self.engine = "pw"
            self.log("[browser] playwright + stealth ready")
            return True
        except Exception as exc:
            self.log(f"[browser] playwright also failed: {exc}")
            return False

    # -------------------------------------------------------------- _start_uc
    def _start_uc(self):
        import undetected_chromedriver as uc
        opts = uc.ChromeOptions()
        if self.headless:
            opts.add_argument("--headless=new")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--disable-gpu")
        opts.add_argument("--window-size=1920,1080")

        kwargs: dict = {"options": opts}
        version_main = detect_chrome_major_version(self.log)
        if version_main:
            kwargs["version_main"] = version_main
        self.driver = uc.Chrome(**kwargs)

        # Inject cookies: Selenium requires being on the domain first.
        if self.cookies:
            try:
                self.driver.get(GITHUB_BASE + "/")
                time.sleep(2)
                added = 0
                for c in self.cookies:
                    try:
                        self.driver.add_cookie(c)
                        added += 1
                    except Exception as exc:
                        self.log(f"[cookie] UC add '{c['name']}' failed: {exc}")
                self.log(f"[cookie] UC injected {added}/{len(self.cookies)} "
                         f"cookie(s)")
            except Exception as exc:
                self.log(f"[cookie] UC inject error: {exc}")

    # -------------------------------------------------------------- _start_pw
    def _start_pw(self):
        from playwright.sync_api import sync_playwright
        try:
            from playwright_stealth import stealth_sync
        except ImportError:                        # pragma: no cover
            stealth_sync = None

        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch(
            headless=self.headless,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        ctx = self.browser.new_context(
            viewport={"width": 1920, "height": 1080},
            locale="en-US",
        )
        if self.cookies:
            try:
                ctx.add_cookies(self.cookies)
                self.log(f"[cookie] Playwright injected "
                         f"{len(self.cookies)} cookie(s)")
            except Exception as exc:
                self.log(f"[cookie] Playwright inject error: {exc}")
        self.page = ctx.new_page()
        if stealth_sync:
            stealth_sync(self.page)

    # ------------------------------------------------------------------- get
    def get(self, url: str):
        if self.engine == "uc":
            self.driver.get(url)
        else:
            self.page.goto(url, wait_until="domcontentloaded", timeout=60_000)

    # -------------------------------------------------------- execute_script
    def execute_script(self, script: str):
        """
        Run a JS arrow-function expression and return its result.

        Selenium needs ``return (<fn>)();``; Playwright calls the fn directly.
        """
        if self.engine == "uc":
            return self.driver.execute_script("return (" + script + ")();")
        return self.page.evaluate(script)

    # ----------------------------------------------------------- scroll_down
    def scroll_down(self):
        """Scroll down by ~one viewport (gentle, so virtualised lists render)."""
        if self.engine == "uc":
            self.driver.execute_script(
                "window.scrollBy(0, Math.floor(window.innerHeight * 0.9));")
        else:
            self.page.evaluate(
                "window.scrollBy(0, Math.floor(window.innerHeight * 0.9));")

    # ----------------------------------------------------------- scroll_top
    def scroll_top(self):
        if self.engine == "uc":
            self.driver.execute_script("window.scrollTo(0, 0);")
        else:
            self.page.evaluate("window.scrollTo(0, 0);")

    # --------------------------------------------------------------- current
    @property
    def current_url(self) -> str:
        if self.engine == "uc":
            return self.driver.current_url
        return self.page.url

    # ----------------------------------------------------------------- close
    def close(self):
        for obj, meth in ((self.driver, "quit"),
                          (self.browser, "close"),
                          (self.pw, "stop")):
            try:
                if obj is not None:
                    getattr(obj, meth)()
            except Exception:
                pass
        self.driver = self.browser = self.pw = self.page = None


# ==============================================================================
#  SCRAPER
# ==============================================================================
class GitHubScraper:
    """Runs in a background thread; talks to the GUI via callbacks."""

    PAGE_DELAY = 3.0          # seconds to wait for the search page to settle
    FILE_DELAY = 0.6          # politeness delay between raw downloads
    MAX_DEAD_SCROLLS = 14     # scroll attempts with zero new results before stop
    SCROLL_WAIT = 1.6         # seconds between scrolls (let new items render)
    MAX_PAGES = 50            # hard cap on pages to follow via the Next link

    # --------------------------------------------------------------- __init__
    def __init__(self, query: str, base_dir: str, cookies: list[dict],
                 log_fn, progress_fn, stats_fn, stop_flag: threading.Event,
                 headless: bool = True):
        self.query = query
        self.base_dir = Path(base_dir)
        self.cookies = cookies or []
        self.log = log_fn
        self.progress = progress_fn
        self.stats = stats_fn
        self.stop_flag = stop_flag
        self.headless = headless

        self.folder_name = sanitize_folder_name(query)
        self.output_dir = self.base_dir / self.folder_name

        self.scraper = None
        self.ua = None

    # --------------------------------------------------------- _init_scraper
    def _init_scraper(self):
        """Set up cloudscraper + fake_useragent for raw downloads."""
        if UserAgent is not None:
            try:
                self.ua = UserAgent()
            except Exception:
                self.ua = None
                self.log("[net] fake_useragent init failed – using fixed UA")
        else:
            self.log("[net] fake_useragent not installed – using fixed UA")

        self.scraper = cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows",
                     "mobile": False},
            delay=10,
        )
        # Share the GitHub session cookies with cloudscraper too (helps with
        # rate-limited / private raw downloads).
        for c in self.cookies:
            try:
                self.scraper.cookies.set(
                    c["name"], c["value"], domain=c["domain"])
            except Exception:
                pass

    # ----------------------------------------------------------------- _ua
    def _random_ua(self) -> str:
        if self.ua:
            try:
                return self.ua.random
            except Exception:
                pass
        return ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36")

    # ------------------------------------------------------- _wait_for
    def _wait_for(self, browser: BrowserManager, js_expr: str,
                  timeout: float = 25.0, interval: float = 0.6) -> bool:
        """
        Poll a JS boolean *expression* until it evaluates truthy or timeout.

        The expression is wrapped in an arrow function so that
        ``execute_script``'s ``return (<fn>)();`` calling convention works on
        both Selenium and Playwright.
        """
        fn = "() => (" + js_expr + ")"
        deadline = time.time() + timeout
        while time.time() < deadline and not self.stop_flag.is_set():
            try:
                if browser.execute_script(fn):
                    return True
            except Exception:
                pass
            time.sleep(interval)
        return False

    # ----------------------------------------------------- _collect_urls
    def _collect_urls(self, browser: BrowserManager) -> list[str]:
        """
        Load the GitHub code-search page, verify we are authenticated, then
        **scroll-exhaust the current page** collecting every unique file
        (blob) URL.  Only when the current page is fully exhausted (no new
        results after several dead scrolls) do we follow the GitHub "Next"
        pagination link to the next page and repeat.  This continues until
        there is no Next link (last page) or ``MAX_PAGES`` is hit.

        Forks are filtered: first repo per file path wins.
        """
        all_urls: list[str] = []
        seen_paths: set[str] = set()

        # Start on page 1.
        next_url = build_search_url(self.query, 1)
        page_num = 1

        while (next_url and not self.stop_flag.is_set()
               and page_num <= self.MAX_PAGES):

            self.log("-" * 60)
            self.log(f"[search] page {page_num} -> {next_url}")
            browser.get(next_url)
            time.sleep(self.PAGE_DELAY)

            # --- Page-1 setup: auth check + total count -------------------
            if page_num == 1:
                try:
                    logged_in = browser.execute_script(
                        BrowserManager.JS_IS_LOGGED_IN)
                except Exception:
                    logged_in = False
                if not logged_in:
                    self.log("[search] *** NOT LOGGED IN ***")
                    self.log("[search] GitHub code search requires "
                             "authentication.")
                    self.log("[search] Paste your GitHub cookies in the GUI "
                             "(see the 'How to get cookies?' button).")
                else:
                    self.log("[search] authenticated session detected ✓")

                try:
                    total = browser.execute_script(
                        BrowserManager.JS_GET_TOTAL)
                    if total:
                        self.log(f"[search] GitHub reports ~{total} "
                                 f"result(s)")
                        self.stats(total_found=total)
                except Exception:
                    pass

            # --- Wait for results to render on this page ------------------
            # Either a result link appears, or the pagination nav appears
            # (which is present even on pages with fewer results).
            self._wait_for(
                browser,
                "document.querySelector('a[data-testid=\"link-to-search-result\"]') !== null"
                " || document.querySelector('nav[data-component=\"Pagination\"]') !== null"
                " || document.querySelector('nav[aria-label=\"Pagination\"]') !== null",
                timeout=20.0, interval=0.5,
            )

            # --- Scroll-exhaust the current page -------------------------
            # GitHub's code search is a virtualised list: only visible rows
            # live in the DOM.  We scroll one viewport at a time and
            # accumulate file URLs; first-seen repo wins for each file path
            # (fork dedup).  We only move on to the next page when scrolling
            # yields no new results for MAX_DEAD_SCROLLS consecutive rounds.
            page_new = 0
            dead = 0
            last_rendered = 0
            scroll_round = 0
            while (dead < self.MAX_DEAD_SCROLLS
                   and not self.stop_flag.is_set()):
                scroll_round += 1
                urls = browser.execute_script(
                    BrowserManager.JS_GET_BLOB_URLS) or []

                new_on_round = 0
                for u in urls:
                    fpath = extract_file_path(u)
                    if not fpath:
                        continue
                    if fpath in seen_paths:
                        continue
                    seen_paths.add(fpath)
                    all_urls.append(u)
                    new_on_round += 1
                    page_new += 1

                try:
                    rendered = browser.execute_script(
                        BrowserManager.JS_COUNT_RESULTS)
                except Exception:
                    rendered = len(urls)

                if new_on_round > 0 or rendered != last_rendered:
                    dead = 0
                else:
                    dead += 1
                last_rendered = rendered

                self.log(f"[search] page {page_num} scroll #{scroll_round}: "
                         f"+{new_on_round} new (page {page_new}, "
                         f"total {len(all_urls)}, rendered {rendered})")
                self.stats(total_found=len(all_urls))

                browser.scroll_down()
                time.sleep(self.SCROLL_WAIT)

            self.log(f"[search] page {page_num} exhausted: "
                     f"{page_new} file(s) this page "
                     f"(running total {len(all_urls)})")

            if self.stop_flag.is_set():
                break

            # --- Find the GitHub "Next" pagination link -------------------
            # Scroll to the very bottom first so the pagination nav is
            # rendered, then read the Next-page anchor.  On the last page
            # the Next button is aria-disabled="true" with no href.
            browser.scroll_down()
            time.sleep(1.0)
            try:
                next_url = browser.execute_script(
                    BrowserManager.JS_GET_NEXT_PAGE_URL)
            except Exception:
                next_url = None

            if not next_url:
                self.log("[search] no 'Next' page link – reached the last "
                         "page ✓")
                break

            page_num += 1

        return all_urls

    # ------------------------------------------------------- _fetch_raw
    @backoff.on_exception(
        backoff.expo,
        Exception,
        max_tries=5,
        max_time=120,
        factor=2,
    )
    def _fetch_raw(self, raw_url: str) -> bytes:
        """Download raw file content via cloudscraper with backoff retries."""
        headers = {
            "User-Agent": self._random_ua(),
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": GITHUB_BASE + "/",
        }
        resp = self.scraper.get(raw_url, headers=headers, timeout=30)
        resp.raise_for_status()
        return resp.content

    # --------------------------------------------------- _find_raw_button
    def _find_raw_button_url(self, browser: BrowserManager,
                             file_url: str) -> str | None:
        """Fallback: visit the file page and read the Raw button href."""
        try:
            browser.get(file_url)
            time.sleep(1.5)
            href = browser.execute_script(
                BrowserManager.JS_GET_RAW_HREF)
            if href:
                if href.startswith("/"):
                    href = GITHUB_BASE + href
                return href
        except Exception as exc:
            self.log(f"  [raw-button] error: {exc}")
        return None

    # ----------------------------------------------------------- _save
    def _save(self, content: bytes) -> str:
        """
        Save *content* as ``<sha256[:16]>.lua``.  If the name already exists
        write ``<hash>_N.lua`` so the dedup pass can pick the largest.
        """
        name = short_sha(content) + ".lua"
        target = self.output_dir / name
        if target.exists():
            i = 1
            while True:
                alt = self.output_dir / f"{short_sha(content)}_{i}.lua"
                if not alt.exists():
                    target = alt
                    break
                i += 1
        target.write_bytes(content)
        return target.name

    # ---------------------------------------------------- _deduplicate
    def _deduplicate(self) -> int:
        """
        Remove same-name duplicates, keeping the **largest** copy.  Files are
        grouped by their base hash (16-char SHA prefix before any ``_N``).
        """
        groups: dict[str, list[Path]] = defaultdict(list)
        for f in self.output_dir.glob("*.lua"):
            base = f.stem.split("_")[0]
            groups[base].append(f)

        removed = 0
        for base, files in groups.items():
            if len(files) <= 1:
                continue
            files.sort(key=lambda p: p.stat().st_size, reverse=True)
            keeper = files[0]
            for loser in files[1:]:
                try:
                    loser.unlink()
                    removed += 1
                except OSError:
                    pass
            target = self.output_dir / f"{base}.lua"
            if keeper != target:
                if target.exists():
                    target.unlink()
                keeper.rename(target)
        return removed

    # ---------------------------------------------------------------- run
    def run(self):
        """Main pipeline – called from the worker thread."""
        try:
            self.output_dir.mkdir(parents=True, exist_ok=True)
            self.log(f"[setup] output folder: {self.output_dir}")
            self._init_scraper()
            self.log("[setup] cloudscraper + fake_useragent ready")

            if not self.cookies:
                self.log("[warn] no cookies provided – GitHub code search "
                         "almost certainly requires being logged in.")

            browser = BrowserManager(
                self.log, headless=self.headless, cookies=self.cookies)
            if not browser.start():
                self.log("[fatal] no browser engine available – aborting.")
                self.log("        Install Chrome, or run: "
                         "playwright install chromium")
                return

            try:
                blob_urls = self._collect_urls(browser)
            finally:
                browser.close()

            total = len(blob_urls)
            self.log(f"[done-search] {total} unique file(s) to download")
            self.stats(total_found=total, downloaded=0)

            if total == 0:
                self.log("[info] no files found.")
                self.log("[info] if you did NOT provide cookies, GitHub code "
                         "search will return 0 results for anonymous users.")
                self.log("[info] paste your github.com cookies in the GUI "
                         "and try again.")
                return

            fallback_browser: BrowserManager | None = None
            ok = 0
            errors = 0
            for idx, blob_url in enumerate(blob_urls, 1):
                if self.stop_flag.is_set():
                    self.log("[stop] user requested stop.")
                    break

                raw_url = blob_to_raw(blob_url)
                self.log(f"[{idx}/{total}] {raw_url[:96]}")

                content: bytes | None = None
                try:
                    content = self._fetch_raw(raw_url)
                except Exception as exc:
                    self.log(f"  [retry-failed] {exc}")
                    if fallback_browser is None:
                        fallback_browser = BrowserManager(
                            self.log, headless=self.headless,
                            cookies=self.cookies)
                        fallback_browser.start()
                    alt_raw = self._find_raw_button_url(
                        fallback_browser, blob_url)
                    if alt_raw and alt_raw != raw_url:
                        self.log(f"  [raw-button] trying {alt_raw[:96]}")
                        try:
                            content = self._fetch_raw(alt_raw)
                        except Exception as exc2:
                            self.log(f"  [error] {exc2}")

                if content is None or not content:
                    self.log("  [skip] could not fetch / empty file")
                    errors += 1
                else:
                    fname = self._save(content)
                    self.log(f"  [saved] {fname}  ({len(content):,} bytes)")
                    ok += 1

                self.stats(total_found=total, downloaded=ok, errors=errors)
                self.progress(idx / total * 100)
                time.sleep(self.FILE_DELAY)

            if fallback_browser:
                fallback_browser.close()

            self.log("[dedup] removing same-name duplicates (keep largest)…")
            removed = self._deduplicate()
            final_count = len(list(self.output_dir.glob("*.lua")))
            self.log(f"[dedup] removed {removed} duplicate(s); "
                     f"{final_count} file(s) remain")

            self.log("=" * 60)
            self.log(f"FINISHED  –  {ok} downloaded, {errors} error(s)")
            self.log(f"Output  :  {self.output_dir}")
            self.log("=" * 60)

        except Exception as exc:
            self.log(f"[fatal] {exc}")
            self.log(traceback.format_exc())


# ==============================================================================
#  GUI
# ==============================================================================
class ScraperGUI(ctk.CTk):
    """Dark-themed window with search box, cookies, progress, stats and log."""

    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("green")

        self.title(f"{APP_TITLE}  v{APP_VERSION}")
        self.geometry("940x980")
        self.minsize(800, 860)

        self.stop_flag = threading.Event()
        self.worker: threading.Thread | None = None
        self.msg_queue: queue.Queue = queue.Queue()

        self._build_ui()
        self.after(120, self._drain_queue)

    # ------------------------------------------------------------- _build_ui
    def _build_ui(self):
        pad = {"padx": 16, "pady": (8, 4)}

        # ---- Header ------------------------------------------------------
        hdr = ctk.CTkFrame(self, fg_color="transparent")
        hdr.pack(fill="x", **pad)
        ctk.CTkLabel(
            hdr, text=APP_TITLE,
            font=ctk.CTkFont(size=26, weight="bold"),
        ).pack(side="left")
        ctk.CTkLabel(
            hdr, text=f"v{APP_VERSION}",
            font=ctk.CTkFont(size=12),
            text_color=("gray60", "gray50"),
        ).pack(side="left", padx=(8, 0), pady=(10, 0))
        ctk.CTkLabel(
            hdr, text="Search • Download • Deduplicate",
            font=ctk.CTkFont(size=12),
            text_color=("gray50", "gray60"),
        ).pack(side="right", pady=(12, 0))

        # ---- Search row --------------------------------------------------
        search_frame = ctk.CTkFrame(self, fg_color="transparent")
        search_frame.pack(fill="x", **pad)
        ctk.CTkLabel(search_frame, text="Search Query:",
                     font=ctk.CTkFont(size=14, weight="bold")
                     ).pack(anchor="w", pady=(4, 2))
        self.query_entry = ctk.CTkEntry(
            search_frame,
            placeholder_text="e.g.  Luraph Obfuscator v13.4.5",
            font=ctk.CTkFont(size=15), height=42,
        )
        self.query_entry.pack(fill="x", pady=(0, 8))
        self.query_entry.bind("<Return>", lambda e: self._on_start())

        # ---- Cookies row -------------------------------------------------
        ck_frame = ctk.CTkFrame(self, fg_color="transparent")
        ck_frame.pack(fill="x", **pad)
        ck_top = ctk.CTkFrame(ck_frame, fg_color="transparent")
        ck_top.pack(fill="x")
        ctk.CTkLabel(ck_top, text="GitHub Cookies:",
                     font=ctk.CTkFont(size=13, weight="bold")
                     ).pack(side="left", pady=(2, 2))
        ctk.CTkButton(ck_top, text="How to get cookies?",
                      width=170, height=26, fg_color="transparent",
                      border_width=1, border_color=("gray60", "gray40"),
                      font=ctk.CTkFont(size=11),
                      command=self._show_cookie_help
                      ).pack(side="right")
        self.cookies_box = ctk.CTkTextbox(
            ck_frame, height=70, wrap="word",
            font=ctk.CTkFont(family="Consolas", size=11),
        )
        self.cookies_box.pack(fill="x", pady=(4, 4))
        # Try to load a previously saved cookie string.  If found, populate
        # the box with it and tick the "remember" checkbox; otherwise show
        # the placeholder.
        saved = self._load_saved_cookies()
        if saved:
            self.cookies_box.insert("1.0", saved)
        else:
            self.cookies_box.insert("1.0",
                                    "Paste your github.com cookie string here, "
                                    "or the path to a cookie file. "
                                    "Code search REQUIRES being logged in.")
            self.cookies_box.bind("<FocusIn>", self._clear_cookie_placeholder)

        # "Remember cookies" switch — saves the cookie string to a local
        # file so it auto-loads on the next launch.
        self.remember_ck_var = ctk.BooleanVar(value=bool(saved))
        ctk.CTkSwitch(
            ck_frame, text="Remember cookies on this computer",
            variable=self.remember_ck_var,
            font=ctk.CTkFont(size=12),
            command=self._on_remember_toggled,
        ).pack(anchor="w", pady=(2, 2))

        # ---- Pastefy API key row -----------------------------------------
        pf_frame = ctk.CTkFrame(self, fg_color="transparent")
        pf_frame.pack(fill="x", **pad)
        pf_top = ctk.CTkFrame(pf_frame, fg_color="transparent")
        pf_top.pack(fill="x")
        ctk.CTkLabel(pf_top, text="Pastefy API Key:",
                     font=ctk.CTkFont(size=13, weight="bold")
                     ).pack(side="left", pady=(2, 2))
        ctk.CTkLabel(pf_top, text="(get one at pastefy.app/apikeys)",
                     font=ctk.CTkFont(size=10),
                     text_color=("gray50", "gray60")
                     ).pack(side="left", padx=(8, 0), pady=(4, 0))
        self.apikey_entry = ctk.CTkEntry(
            pf_frame, show="*", height=38,
            font=ctk.CTkFont(family="Consolas", size=12),
            placeholder_text="Paste your Pastefy API token here (optional – "
                             "needed for uploads)",
        )
        self.apikey_entry.pack(fill="x", pady=(4, 2))
        # Load saved API key if present.
        saved_key = self._load_saved_apikey()
        if saved_key:
            self.apikey_entry.insert(0, saved_key)
        self.remember_key_var = ctk.BooleanVar(value=bool(saved_key))
        ctk.CTkSwitch(
            pf_frame, text="Remember API key on this computer",
            variable=self.remember_key_var,
            font=ctk.CTkFont(size=12),
            command=self._on_remember_apikey_toggled,
        ).pack(anchor="w", pady=(2, 2))

        # ---- Output dir row ----------------------------------------------
        dir_frame = ctk.CTkFrame(self, fg_color="transparent")
        dir_frame.pack(fill="x", **pad)
        ctk.CTkLabel(dir_frame, text="Output Folder:",
                     font=ctk.CTkFont(size=13, weight="bold")
                     ).pack(anchor="w", pady=(2, 2))
        inner = ctk.CTkFrame(dir_frame, fg_color="transparent")
        inner.pack(fill="x")
        self.dir_var = ctk.StringVar(value=str(Path.cwd()))
        self.dir_entry = ctk.CTkEntry(inner, textvariable=self.dir_var,
                                      height=38, font=ctk.CTkFont(size=13))
        self.dir_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(inner, text="Browse…", width=110, height=38,
                      command=self._on_browse
                      ).pack(side="right")

        # ---- Options row -------------------------------------------------
        opt_frame = ctk.CTkFrame(self, fg_color="transparent")
        opt_frame.pack(fill="x", **pad)
        self.headless_var = ctk.BooleanVar(value=True)
        ctk.CTkSwitch(opt_frame, text="Headless browser",
                      variable=self.headless_var,
                      font=ctk.CTkFont(size=13)).pack(side="left")

        # ---- Pastefy upload options row ----------------------------------
        up_opt_frame = ctk.CTkFrame(self, fg_color="transparent")
        up_opt_frame.pack(fill="x", **pad)
        ctk.CTkLabel(up_opt_frame, text="Upload visibility:",
                     font=ctk.CTkFont(size=12)
                     ).pack(side="left", padx=(0, 6))
        self.upload_vis_var = ctk.StringVar(value="unlisted")
        ctk.CTkOptionMenu(
            up_opt_frame, variable=self.upload_vis_var, width=130,
            values=["public", "unlisted", "private"],
            font=ctk.CTkFont(size=12),
        ).pack(side="left", padx=(0, 16))
        self.upload_enc_var = ctk.BooleanVar(value=False)
        ctk.CTkSwitch(up_opt_frame, text="Encrypted",
                      variable=self.upload_enc_var,
                      font=ctk.CTkFont(size=12)).pack(side="left", padx=(0, 16))
        self.upload_ai_var = ctk.BooleanVar(value=False)
        ctk.CTkSwitch(up_opt_frame, text="AI",
                      variable=self.upload_ai_var,
                      font=ctk.CTkFont(size=12)).pack(side="left")

        # ---- Buttons -----------------------------------------------------
        btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        btn_frame.pack(fill="x", **pad)
        self.start_btn = ctk.CTkButton(
            btn_frame, text="Start Scraping",
            font=ctk.CTkFont(size=15, weight="bold"),
            height=44, command=self._on_start)
        self.start_btn.pack(side="left", padx=(0, 10))
        self.stop_btn = ctk.CTkButton(
            btn_frame, text="Stop",
            font=ctk.CTkFont(size=15), height=44, width=120,
            fg_color="#c0392b", hover_color="#922b21",
            state="disabled", command=self._on_stop)
        self.stop_btn.pack(side="left", padx=(0, 10))
        self.clear_btn = ctk.CTkButton(
            btn_frame, text="Clear Log",
            font=ctk.CTkFont(size=15), height=44, width=120,
            fg_color="transparent", border_width=1,
            command=self._on_clear)
        self.clear_btn.pack(side="left", padx=(0, 10))
        self.rehash_btn = ctk.CTkButton(
            btn_frame, text="Re-hash Folder",
            font=ctk.CTkFont(size=15, weight="bold"),
            height=44, width=160,
            fg_color="transparent", border_width=1,
            command=self._on_rehash)
        self.rehash_btn.pack(side="left", padx=(0, 10))
        self.rmspaces_btn = ctk.CTkButton(
            btn_frame, text="Remove Spaces",
            font=ctk.CTkFont(size=15, weight="bold"),
            height=44, width=160,
            fg_color="transparent", border_width=1,
            command=self._on_remove_spaces)
        self.rmspaces_btn.pack(side="left", padx=(0, 10))
        self.upload_files_btn = ctk.CTkButton(
            btn_frame, text="Upload Files",
            font=ctk.CTkFont(size=15, weight="bold"),
            height=44, width=150,
            fg_color="transparent", border_width=1,
            command=self._on_upload_files)
        self.upload_files_btn.pack(side="left", padx=(0, 10))
        self.upload_folder_btn = ctk.CTkButton(
            btn_frame, text="Upload Folder",
            font=ctk.CTkFont(size=15, weight="bold"),
            height=44, width=160,
            fg_color="transparent", border_width=1,
            command=self._on_upload_folder)
        self.upload_folder_btn.pack(side="left")

        # ---- Stats row ---------------------------------------------------
        stat_frame = ctk.CTkFrame(self, fg_color="transparent")
        stat_frame.pack(fill="x", **pad)
        self.found_var = ctk.StringVar(value="Found: 0")
        self.dl_var = ctk.StringVar(value="Downloaded: 0")
        self.err_var = ctk.StringVar(value="Errors: 0")
        for var in (self.found_var, self.dl_var, self.err_var):
            ctk.CTkLabel(stat_frame, textvariable=var,
                         font=ctk.CTkFont(size=13, weight="bold"),
                         width=140).pack(side="left", padx=(0, 16))

        # ---- Progress ----------------------------------------------------
        prog_frame = ctk.CTkFrame(self, fg_color="transparent")
        prog_frame.pack(fill="x", **pad)
        self.progress_bar = ctk.CTkProgressBar(prog_frame, height=18)
        self.progress_bar.set(0)
        self.progress_bar.pack(side="left", fill="x", expand=True,
                               padx=(0, 10))
        self.pct_var = ctk.StringVar(value="0%")
        ctk.CTkLabel(prog_frame, textvariable=self.pct_var,
                     font=ctk.CTkFont(size=13, weight="bold"),
                     width=50).pack(side="right")

        # ---- Log ---------------------------------------------------------
        log_pad = {"padx": 16, "pady": (8, 16)}
        ctk.CTkLabel(self, text="Log",
                     font=ctk.CTkFont(size=13, weight="bold")
                     ).pack(anchor="w", **log_pad)
        self.log_box = ctk.CTkTextbox(
            self, font=ctk.CTkFont(family="Consolas", size=12),
            wrap="word", height=240,
        )
        self.log_box.pack(fill="both", expand=True, **log_pad)
        self.log_box.configure(state="disabled")

        # ---- Footer / status bar ----------------------------------------
        self.status_var = ctk.StringVar(value="Ready")
        ctk.CTkLabel(
            self, textvariable=self.status_var,
            font=ctk.CTkFont(size=11),
            text_color=("gray50", "gray60"),
            anchor="w",
        ).pack(fill="x", side="bottom", padx=16, pady=(0, 10))

    # ===================================================== GUI helpers
    def _clear_cookie_placeholder(self, _event=None):
        """Clear the placeholder text the first time the cookies box is focused."""
        current = self.cookies_box.get("1.0", "end-1c").strip()
        if current.startswith("Paste your github.com cookie string"):
            self.cookies_box.delete("1.0", "end")

    def _set_status(self, text: str):
        self.status_var.set(text)

    def _log(self, text: str):
        self.msg_queue.put(("log", text))

    def _set_progress(self, pct: float):
        self.msg_queue.put(("progress", pct))

    def _set_stats(self, **kw):
        self.msg_queue.put(("stats", kw))

    def _drain_queue(self):
        try:
            while True:
                kind, payload = self.msg_queue.get_nowait()
                if kind == "log":
                    self.log_box.configure(state="normal")
                    self.log_box.insert("end", payload + "\n")
                    self.log_box.see("end")
                    self.log_box.configure(state="disabled")
                elif kind == "progress":
                    self.progress_bar.set(max(0.0, min(1.0, payload / 100.0)))
                    self.pct_var.set(f"{payload:.0f}%")
                elif kind == "stats":
                    if "rehash" in payload:
                        s, r, rm, fin = payload["rehash"]
                        self.found_var.set(f"Scanned: {s}")
                        self.dl_var.set(f"Renamed: {r}")
                        self.err_var.set(f"Removed: {rm}")
                    elif "rmspaces" in payload:
                        s, m, sk, sp = payload["rmspaces"]
                        self.found_var.set(f"Scanned: {s}")
                        self.dl_var.set(f"Modified: {m}")
                        self.err_var.set(f"Spaces: {sp}")
                    elif "upload" in payload:
                        s, up, er = payload["upload"]
                        self.found_var.set(f"Scanned: {s}")
                        self.dl_var.set(f"Uploaded: {up}")
                        self.err_var.set(f"Errors: {er}")
                    else:
                        if "total_found" in payload:
                            self.found_var.set(
                                f"Found: {payload['total_found']}")
                        if "downloaded" in payload:
                            self.dl_var.set(
                                f"Downloaded: {payload['downloaded']}")
                        if "errors" in payload:
                            self.err_var.set(f"Errors: {payload['errors']}")
        except queue.Empty:
            pass
        self.after(120, self._drain_queue)

    # ===================================================== Button handlers
    def _on_browse(self):
        from tkinter import filedialog
        d = filedialog.askdirectory(initialdir=self.dir_var.get(),
                                    title="Select output folder")
        if d:
            self.dir_var.set(d)

    def _show_cookie_help(self):
        msg = (
            "GitHub code search REQUIRES you to be logged in.\n\n"
            "How to get your cookie string:\n\n"
            "1. Open https://github.com in your browser and SIGN IN.\n"
            "2. Press F12 to open DevTools, go to the Network tab.\n"
            "3. Visit: https://github.com/search?q=test&type=code\n"
            "4. In the Network list, click any request to 'github.com'.\n"
            "5. Under 'Headers' → 'Request Headers', find the 'cookie:' line.\n"
            "6. Copy the ENTIRE value (a long 'name=value; name=value; ...' "
            "string).\n"
            "7. Paste it into the 'GitHub Cookies' box.\n\n"
            "Alternative: use a 'Cookie-Editor' browser extension on "
            "github.com and export as a header string, or save it to a .txt "
            "file and paste the file PATH into the box.\n\n"
            "The most important cookies are: user_session, "
            "__Host-user_session_same_site, logged_in, dotcom_user.\n\n"
            "Your cookies stay on this machine – they are only sent to "
            "github.com.\n\n"
            "REMEMBER COOKIES: if you tick 'Remember cookies on this "
            "computer', the cookie string is saved to a file named "
            "'github_cookies.txt' next to the script so it auto-loads next "
            "time.  That file contains your live GitHub session – treat it "
            "like a password.  Untick the box (or delete the file) to clear "
            "it.  On Linux/macOS the file is chmod 600 (owner-only)."
        )
        try:
            from tkinter import messagebox
            messagebox.showinfo("How to get GitHub cookies", msg)
        except Exception:
            self._log(msg)

    def _on_start(self):
        query = self.query_entry.get().strip()
        if not query:
            self._log("[error] please enter a search query first.")
            return
        base_dir = self.dir_var.get().strip()
        if not base_dir or not Path(base_dir).is_dir():
            self._log("[error] output folder does not exist.")
            return

        raw_cookies = self.cookies_box.get("1.0", "end-1c").strip()
        if raw_cookies.startswith("Paste your github.com cookie string"):
            raw_cookies = ""
        # Persist the cookie string if the user asked us to remember it.
        if self.remember_ck_var.get():
            self._save_cookies(raw_cookies)
        cookies = parse_cookies(raw_cookies, self._log)
        if not cookies:
            self._log("[warn] no cookies parsed – GitHub code search will "
                      "almost certainly return 0 results.")
            self._log("[warn] click 'How to get cookies?' for instructions.")

        self.stop_flag.clear()
        self._disable_action_buttons()
        self.stop_btn.configure(state="normal")
        # Restore normal stat labels in case a previous op changed them.
        self.found_var.set("Found: 0")
        self.dl_var.set("Downloaded: 0")
        self.err_var.set("Errors: 0")
        self._set_status("Scraping…")
        self._log("=" * 60)
        self._log(f"Starting scrape for:  {query}")
        self._log(f"Output base folder :  {base_dir}")
        self._log(f"Cookies loaded     :  {len(cookies)}")
        self._log("=" * 60)

        scraper = GitHubScraper(
            query=query,
            base_dir=base_dir,
            cookies=cookies,
            log_fn=self._log,
            progress_fn=self._set_progress,
            stats_fn=self._set_stats,
            stop_flag=self.stop_flag,
            headless=self.headless_var.get(),
        )
        self.worker = threading.Thread(target=scraper.run, daemon=True)
        self.worker.start()
        self._poll_worker()

    def _poll_worker(self):
        if self.worker and self.worker.is_alive():
            self.after(500, self._poll_worker)
        else:
            self._enable_action_buttons()
            self.stop_btn.configure(state="disabled")
            self._set_status("Ready")

    def _on_stop(self):
        self.stop_flag.set()
        self._log("[stop] stop requested – finishing current file…")
        self.stop_btn.configure(state="disabled")

    def _on_clear(self):
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    # ---------------------------------------------------------- Re-hash
    def _on_rehash(self):
        """
        Pick a folder of already-downloaded (SHA256-named) .lua files and
        re-compute every file's hash, renaming each to match its current
        content.  Useful after manually editing/replacing files.
        """
        from tkinter import filedialog
        initial = self.dir_var.get().strip()
        if not initial or not Path(initial).is_dir():
            initial = str(Path.cwd())
        folder = filedialog.askdirectory(
            initialdir=initial,
            title="Select a folder of .lua files to re-hash",
        )
        if not folder:
            return
        if not Path(folder).is_dir():
            self._log(f"[rehash] not a folder: {folder}")
            return

        self.stop_flag.clear()
        self._disable_action_buttons()
        self.stop_btn.configure(state="normal")
        # Switch stat labels to rehash mode.
        self.found_var.set("Scanned: 0")
        self.dl_var.set("Renamed: 0")
        self.err_var.set("Removed: 0")
        self.progress_bar.set(0)
        self.pct_var.set("0%")
        self._set_status("Re-hashing…")
        self._log("=" * 60)
        self._log(f"Re-hashing folder:  {folder}")
        self._log("(recomputing SHA-256 of every .lua file and renaming "
                  "to match its current content)")
        self._log("=" * 60)

        def _job():
            rehash_folder(
                folder=folder,
                log_fn=self._log,
                progress_fn=self._set_progress,
                stats_fn=self._set_stats,
                stop_flag=self.stop_flag,
            )

        self.worker = threading.Thread(target=_job, daemon=True)
        self.worker.start()
        self._poll_worker()

    # ------------------------------------------------------- Remove spaces
    def _on_remove_spaces(self):
        """
        Pick a folder and remove every space character (0x20) from the
        *content* of every file inside it.  Filenames are not changed; only
        the bytes inside each file.  Tabs, newlines and other whitespace are
        left alone.
        """
        from tkinter import filedialog
        initial = self.dir_var.get().strip()
        if not initial or not Path(initial).is_dir():
            initial = str(Path.cwd())
        folder = filedialog.askdirectory(
            initialdir=initial,
            title="Select a folder – spaces will be removed from every "
                  "file's CONTENT",
        )
        if not folder:
            return
        if not Path(folder).is_dir():
            self._log(f"[rmspaces] not a folder: {folder}")
            return

        self.stop_flag.clear()
        self._disable_action_buttons()
        self.stop_btn.configure(state="normal")
        # Switch stat labels to rmspaces mode.
        self.found_var.set("Scanned: 0")
        self.dl_var.set("Modified: 0")
        self.err_var.set("Spaces: 0")
        self.progress_bar.set(0)
        self.pct_var.set("0%")
        self._set_status("Removing spaces…")
        self._log("=" * 60)
        self._log(f"Removing spaces from:  {folder}")
        self._log("(strips every 0x20 byte from each file's content; "
                  "filenames untouched; tabs/newlines kept)")
        self._log("=" * 60)

        def _job():
            remove_spaces_folder(
                folder=folder,
                log_fn=self._log,
                progress_fn=self._set_progress,
                stats_fn=self._set_stats,
                stop_flag=self.stop_flag,
            )

        self.worker = threading.Thread(target=_job, daemon=True)
        self.worker.start()
        self._poll_worker()

    # ------------------------------------------------------- Pastefy upload
    def _disable_action_buttons(self):
        """Disable every action button (used while any worker is running)."""
        for btn in (self.start_btn, self.rehash_btn, self.rmspaces_btn,
                    self.upload_files_btn, self.upload_folder_btn):
            try:
                btn.configure(state="disabled")
            except Exception:
                pass

    def _enable_action_buttons(self):
        """Re-enable every action button (called when a worker finishes)."""
        for btn in (self.start_btn, self.rehash_btn, self.rmspaces_btn,
                    self.upload_files_btn, self.upload_folder_btn):
            try:
                btn.configure(state="normal")
            except Exception:
                pass

    def _get_api_key(self) -> str:
        """Return the trimmed API key from the entry, or ''."""
        return self.apikey_entry.get().strip()

    def _run_upload(self, targets: list, label: str):
        """Common upload launcher for files / folder."""
        api_key = self._get_api_key()
        if not api_key:
            self._log("[error] no Pastefy API key – paste one into the "
                      "'Pastefy API Key' box first.")
            return
        # Persist API key if asked.
        if self.remember_key_var.get():
            self._save_apikey(api_key)

        vis = self.upload_vis_var.get()
        enc = self.upload_enc_var.get()
        ai = self.upload_ai_var.get()

        # Save paste URLs next to the first target (or the output folder).
        save_dir = Path(self.dir_var.get().strip() or Path.cwd())
        if targets:
            t0 = Path(targets[0])
            save_dir = t0.parent if t0.is_file() else t0
        save_urls_to = str(save_dir / "pastefy_urls.txt")

        self.stop_flag.clear()
        self._disable_action_buttons()
        self.stop_btn.configure(state="normal")
        self.found_var.set("Scanned: 0")
        self.dl_var.set("Uploaded: 0")
        self.err_var.set("Errors: 0")
        self.progress_bar.set(0)
        self.pct_var.set("0%")
        self._set_status(f"Uploading {label} to Pastefy…")
        self._log("=" * 60)
        self._log(f"Uploading {label} to Pastefy ({len(targets)} target(s))")
        self._log(f"  visibility: {vis}  encrypted: {enc}  ai: {ai}")
        self._log(f"  URLs will be saved to: {save_urls_to}")
        self._log("=" * 60)

        def _job():
            upload_to_pastefy(
                targets=targets,
                api_key=api_key,
                visibility=vis,
                encrypted=enc,
                ai=ai,
                save_urls_to=save_urls_to,
                log_fn=self._log,
                progress_fn=self._set_progress,
                stats_fn=self._set_stats,
                stop_flag=self.stop_flag,
            )

        self.worker = threading.Thread(target=_job, daemon=True)
        self.worker.start()
        self._poll_worker()

    def _on_upload_files(self):
        """Pick individual files and upload each to Pastefy."""
        from tkinter import filedialog
        initial = self.dir_var.get().strip()
        if not initial or not Path(initial).is_dir():
            initial = str(Path.cwd())
        files = filedialog.askopenfilenames(
            initialdir=initial,
            title="Select files to upload to Pastefy",
        )
        if not files:
            return
        self._run_upload(list(files), f"{len(files)} file(s)")

    def _on_upload_folder(self):
        """Pick a folder and upload every file inside it to Pastefy."""
        from tkinter import filedialog
        initial = self.dir_var.get().strip()
        if not initial or not Path(initial).is_dir():
            initial = str(Path.cwd())
        folder = filedialog.askdirectory(
            initialdir=initial,
            title="Select a folder – all files will be uploaded to Pastefy",
        )
        if not folder:
            return
        if not Path(folder).is_dir():
            self._log(f"[pastefy] not a folder: {folder}")
            return
        self._run_upload([folder], f"folder {Path(folder).name}")

    # ----------------------------------------------- Pastefy API key persistence
    def _load_saved_apikey(self) -> str:
        """Return the saved Pastefy API key, or '' if none."""
        try:
            if PASTEFY_APIKEY_FILE.is_file():
                return PASTEFY_APIKEY_FILE.read_text(
                    encoding="utf-8", errors="ignore").strip()
        except Exception as exc:
            self._log(f"[pastefy] could not read saved API key: {exc}")
        return ""

    def _save_apikey(self, text: str):
        """Write the Pastefy API key to its file with restrictive perms."""
        text = (text or "").strip()
        try:
            PASTEFY_APIKEY_FILE.write_text(text, encoding="utf-8")
            try:
                os.chmod(PASTEFY_APIKEY_FILE, 0o600)
            except Exception:
                pass
            if text:
                self._log(f"[pastefy] API key saved to "
                          f"{PASTEFY_APIKEY_FILE.name} "
                          f"(will auto-load next launch)")
            else:
                self._log(f"[pastefy] cleared saved API key file "
                          f"{PASTEFY_APIKEY_FILE.name}")
        except Exception as exc:
            self._log(f"[pastefy] could not save API key: {exc}")

    def _on_remember_apikey_toggled(self):
        """Handle the 'Remember API key' checkbox being toggled."""
        if self.remember_key_var.get():
            self._save_apikey(self._get_api_key())
        else:
            try:
                if PASTEFY_APIKEY_FILE.is_file():
                    PASTEFY_APIKEY_FILE.unlink()
                    self._log(f"[pastefy] deleted saved API key file "
                              f"{PASTEFY_APIKEY_FILE.name}")
            except Exception as exc:
                self._log(f"[pastefy] could not delete saved API key file: "
                          f"{exc}")

    # ===================================================== Window close
    def destroy(self):
        self.stop_flag.set()
        # Make sure any "remembered" cookies / API key are flushed on exit.
        try:
            if self.remember_ck_var.get():
                txt = self.cookies_box.get("1.0", "end-1c").strip()
                if txt.startswith("Paste your github.com cookie string"):
                    txt = ""
                self._save_cookies(txt)
            if self.remember_key_var.get():
                self._save_apikey(self._get_api_key())
        except Exception:
            pass
        super().destroy()

    # ------------------------------------------------- Cookie persistence
    def _load_saved_cookies(self) -> str:
        """Return the saved cookie string, or '' if none / unreadable."""
        try:
            if COOKIE_FILE.is_file():
                return COOKIE_FILE.read_text(encoding="utf-8",
                                             errors="ignore").strip()
        except Exception as exc:
            self._log(f"[cookie] could not read saved cookies: {exc}")
        return ""

    def _save_cookies(self, text: str):
        """Write the cookie string to COOKIE_FILE with restrictive perms."""
        text = (text or "").strip()
        try:
            COOKIE_FILE.write_text(text, encoding="utf-8")
            # Lock the file down to the current user only (Unix).
            try:
                os.chmod(COOKIE_FILE, 0o600)
            except Exception:
                pass
            if text:
                self._log(f"[cookie] saved to {COOKIE_FILE.name} "
                          f"(will auto-load next launch)")
            else:
                self._log(f"[cookie] cleared saved file {COOKIE_FILE.name}")
        except Exception as exc:
            self._log(f"[cookie] could not save cookies: {exc}")

    def _on_remember_toggled(self):
        """Handle the 'Remember cookies' checkbox being toggled."""
        if self.remember_ck_var.get():
            txt = self.cookies_box.get("1.0", "end-1c").strip()
            if txt.startswith("Paste your github.com cookie string"):
                txt = ""
            self._save_cookies(txt)
        else:
            try:
                if COOKIE_FILE.is_file():
                    COOKIE_FILE.unlink()
                    self._log(f"[cookie] deleted saved file "
                              f"{COOKIE_FILE.name}")
            except Exception as exc:
                self._log(f"[cookie] could not delete saved file: {exc}")


# ==============================================================================
#  ENTRY POINT
# ==============================================================================
def main():
    if not _HAS_CTK:
        root = tk.Tk()
        root.title(APP_TITLE)
        tk.Label(root, text="customtkinter is not installed.\n\n"
                            "Run:  pip install customtkinter",
                 font=("Arial", 14)).pack(padx=40, pady=40)
        root.mainloop()
        return

    app = ScraperGUI()
    app.mainloop()


if __name__ == "__main__":
    main()
