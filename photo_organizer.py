#!/usr/bin/env python3
"""
Takeout Photo Organizer  -  for Windows (Python 3.9+, no extra packages needed)

What it does
  1. IMPORT     Extracts your Google Photos Takeout .zip / .tgz files and files every photo
                and video into  Library\\YYYY\\MM\\DD  (taken date comes from EXIF, Google's
                .json sidecar files, the filename, or finally the file date).
  2. DUPLICATES Finds byte-for-byte identical files (SHA-style hashing, cached for speed) and
                lets you review them, then quarantine / recycle / delete the extras.
  3. MERGE      Compares a second photo folder (e.g. an extract from your NAS) against your
                library and copies/moves ONLY the files you don't already have, filing them
                into the same year/month/day structure.  Has a safe "preview only" mode.

Your original zip files are never modified or deleted.
"""
import csv
import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import sqlite3
import struct
import sys
import tarfile
import threading
import time
import traceback
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_NAME = "Takeout Photo Organizer"
STAGING_DIR = "_Takeout_Staging"
QUARANTINE_DIR = "_Duplicates_Quarantine"
UNKNOWN_DIR = "_Unknown Date"
STATE_FILE = ".takeout_organizer_state.json"

# Folders that are never scanned (our own work folders + NAS/Windows junk)
SKIP_DIRS = {STAGING_DIR.lower(), QUARANTINE_DIR.lower(), "@eadir", "#recycle",
             ".thumbnails", "$recycle.bin", "system volume information", ".@__thumb"}

MEDIA_EXT = {
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".gif", ".bmp", ".webp", ".heic", ".heif",
    ".avif", ".tif", ".tiff", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2",
    ".raf", ".srw", ".pef", ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".3g2",
    ".mpg", ".mpeg", ".wmv", ".mts", ".m2ts", ".webm", ".mod", ".tod", ".mpo",
}
JPEG_EXT = {".jpg", ".jpeg", ".jpe", ".jfif", ".mpo"}
HEIF_EXT = {".heic", ".heif", ".avif"}
TIFF_EXT = {".tif", ".tiff", ".dng", ".cr2", ".nef", ".arw", ".orf", ".rw2", ".pef", ".srw"}
MP4_EXT = {".mp4", ".mov", ".m4v", ".3gp", ".3g2"}
ARCHIVE_EXT = (".zip", ".tgz", ".tar.gz", ".tar")

TEMPLATES = {
    "YYYY \\ MM \\ DD            (2021\\03\\15)": "%Y/%m/%d",
    "YYYY \\ MM - Month \\ DD    (2021\\03 - March\\15)": "%Y/%m - %B/%d",
    "YYYY \\ YYYY-MM \\ YYYY-MM-DD   (2021\\2021-03\\2021-03-15)": "%Y/%Y-%m/%Y-%m-%d",
}
TEMPLATE_LABELS = list(TEMPLATES)

SETTINGS_PATH = None  # set in app_data_dir()


# ----------------------------------------------------------------------------------------
# Generic helpers
# ----------------------------------------------------------------------------------------
def lp(p):
    """Long-path-safe version of a path (adds the \\\\?\\ prefix on Windows)."""
    if os.name != "nt":
        return p
    p = os.path.abspath(p)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def clean(p):
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


def app_data_dir():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "TakeoutPhotoOrganizer")
    os.makedirs(d, exist_ok=True)
    return d


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def fmt_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024


def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def is_media(filename):
    return os.path.splitext(filename)[1].lower() in MEDIA_EXT


def unique_path(dest, reserved=()):
    def taken(p):
        return os.path.exists(lp(p)) or p.lower() in reserved

    if not taken(dest):
        return dest
    stem, ext = os.path.splitext(dest)
    i = 1
    while taken(f"{stem}_{i}{ext}"):
        i += 1
    return f"{stem}_{i}{ext}"


def walk_files(root, job=None, skip_dirs=SKIP_DIRS):
    """Yield (full_path, filename) for every file under root, skipping junk folders."""
    for dirpath, dirnames, filenames in os.walk(lp(root)):
        if job:
            job.check()
        dirnames[:] = [d for d in dirnames if d.lower() not in skip_dirs]
        base = clean(dirpath)
        for fn in filenames:
            yield os.path.join(base, fn), fn


class Cancelled(Exception):
    pass


class Job:
    """Lets the worker thread talk to the GUI (log / progress) and be cancelled."""

    def __init__(self, q, cancel_event):
        self.q = q
        self.cancel = cancel_event

    def log(self, msg):
        self.q.put(("log", msg))

    def progress(self, value, maximum, label=""):
        self.q.put(("progress", value, maximum, label))

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()


# ----------------------------------------------------------------------------------------
# Hashing (with an on-disk cache so repeat scans of big libraries / NAS shares are fast)
# ----------------------------------------------------------------------------------------
class HashCache:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS h "
                        "(path TEXT PRIMARY KEY, size INTEGER, mtime INTEGER, hash TEXT)")
        self.lock = threading.Lock()
        self.pending = 0

    def get(self, path, size, mtime):
        with self.lock:
            r = self.db.execute("SELECT size, mtime, hash FROM h WHERE path=?",
                                (path.lower(),)).fetchone()
        if r and r[0] == size and r[1] == mtime:
            return r[2]
        return None

    def put(self, path, size, mtime, digest):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO h VALUES (?,?,?,?)",
                            (path.lower(), size, mtime, digest))
            self.pending += 1
            if self.pending >= 500:
                self.db.commit()
                self.pending = 0

    def close(self):
        with self.lock:
            try:
                self.db.commit()
            finally:
                self.db.close()


def full_hash(path, cache=None, job=None):
    p = lp(path)
    st = os.stat(p)
    size, mt = st.st_size, st.st_mtime_ns // 1_000_000
    if cache:
        cached = cache.get(path, size, mt)
        if cached:
            return cached
    hasher = hashlib.blake2b(digest_size=20)
    with open(p, "rb", buffering=0) as f:
        while True:
            if job:
                job.check()
            block = f.read(4 * 1024 * 1024)
            if not block:
                break
            hasher.update(block)
    digest = hasher.hexdigest()
    if cache:
        cache.put(path, size, mt, digest)
    return digest


def partial_hash(path, size):
    hasher = hashlib.blake2b(digest_size=16)
    hasher.update(str(size).encode())
    with open(lp(path), "rb") as f:
        hasher.update(f.read(65536))
        if size > 131072:
            f.seek(-65536, 2)
            hasher.update(f.read(65536))
    return hasher.hexdigest()


class SizeIndex:
    """In-memory index of the library by file size. Files are only hashed when another
    file with the exact same size exists, which keeps imports fast."""

    def __init__(self, cache):
        self.by_size = defaultdict(list)
        self.cache = cache

    def build(self, root, job):
        n = 0
        for path, fn in walk_files(root, job):
            if not is_media(fn):
                continue
            try:
                size = os.stat(lp(path)).st_size
            except OSError:
                continue
            self.by_size[size].append(path)
            n += 1
            if n % 1000 == 0:
                job.progress(0, 0, f"Indexing library... {n:,} files")
        job.log(f"Library index ready: {n:,} existing media files.")

    def add(self, path, size):
        self.by_size[size].append(path)

    def find_dup(self, path, size, job, src_cache=None):
        cands = self.by_size.get(size)
        if not cands:
            return None
        h = full_hash(path, src_cache, job)
        for c in cands:
            try:
                if full_hash(c, self.cache, job) == h:
                    return c
            except OSError:
                continue
        return None


# ----------------------------------------------------------------------------------------
# Date detection: EXIF / video metadata / Google JSON / filename / file date
# ----------------------------------------------------------------------------------------
def valid_dt(dt):
    if dt is None:
        return False
    if dt.year < 1900 or dt.year > datetime.now().year + 1:
        return False
    # Typical "empty" defaults: 1970 unix epoch, 1980 zip/FAT epoch, 1904 QuickTime epoch
    if dt.year in (1904, 1970, 1980) and dt.month == 1 and dt.day == 1:
        return False
    return True


def ts_to_dt(ts, local):
    try:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        if local:
            dt = dt.astimezone()
        return dt.replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        try:
            return datetime(1970, 1, 1) + timedelta(seconds=ts)
        except OverflowError:
            return None


def json_date(sidecar, local):
    try:
        with open(lp(sidecar), "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return None
    for key in ("photoTakenTime", "creationTime"):
        ts = (d.get(key) or {}).get("timestamp") if isinstance(d, dict) else None
        if ts:
            try:
                return ts_to_dt(int(ts), local)
            except (ValueError, TypeError):
                continue
    return None


def _parse_exif_str(s):
    if not s:
        return None
    try:
        return datetime.strptime(s.strip()[:19], "%Y:%m:%d %H:%M:%S")
    except ValueError:
        try:
            return datetime.strptime(s.strip()[:10], "%Y:%m:%d")
        except ValueError:
            return None


def parse_tiff_dates(t):
    """Find DateTimeOriginal / Digitized / DateTime in a TIFF-structured EXIF block."""
    if len(t) < 8:
        return None
    e = "<" if t[:2] == b"II" else ">" if t[:2] == b"MM" else None
    if e is None or struct.unpack(e + "H", t[2:4])[0] != 42:
        return None

    def read_ifd(off):
        out = {}
        if off < 8 or off + 2 > len(t):
            return out
        n = struct.unpack(e + "H", t[off:off + 2])[0]
        for i in range(min(n, 512)):
            p = off + 2 + i * 12
            if p + 12 > len(t):
                break
            tag, typ, cnt, val = struct.unpack(e + "HHI4s", t[p:p + 12])
            out[tag] = (typ, cnt, val)
        return out

    def get_str(ent):
        typ, cnt, val = ent
        if typ != 2:
            return None
        if cnt <= 4:
            raw = val[:cnt]
        else:
            o = struct.unpack(e + "I", val)[0]
            raw = t[o:o + cnt]
        return raw.split(b"\x00")[0].decode("ascii", "ignore")

    ifd0 = read_ifd(struct.unpack(e + "I", t[4:8])[0])
    cands = []
    ptr = ifd0.get(0x8769)
    if ptr:
        ex = read_ifd(struct.unpack(e + "I", ptr[2])[0])
        for tag in (0x9003, 0x9004):
            if tag in ex:
                cands.append(get_str(ex[tag]))
    if 0x0132 in ifd0:
        cands.append(get_str(ifd0[0x0132]))
    for s in cands:
        dt = _parse_exif_str(s)
        if dt and valid_dt(dt):
            return dt
    return None


def jpeg_exif_date(path):
    with open(lp(path), "rb") as f:
        if f.read(2) != b"\xff\xd8":
            return None
        for _ in range(64):
            b = f.read(1)
            while b == b"\xff":
                nb = f.read(1)
                if nb != b"\xff":
                    b = b"\xff" + nb
                    break
                b = nb
            if len(b) < 2 or b[0] != 0xFF:
                return None
            m = b[1]
            if m in (0xDA, 0xD9):
                return None
            if m == 0x01 or 0xD0 <= m <= 0xD7:
                continue
            size = struct.unpack(">H", f.read(2))[0]
            if m == 0xE1:
                data = f.read(size - 2)
                if data[:6] == b"Exif\x00\x00":
                    return parse_tiff_dates(data[6:])
            else:
                f.seek(size - 2, 1)
    return None


def heif_exif_date(path):
    with open(lp(path), "rb") as f:
        data = f.read(1 << 20)
    i = data.find(b"Exif\x00\x00")
    while i >= 0:
        dt = parse_tiff_dates(data[i + 6:])
        if dt:
            return dt
        i = data.find(b"Exif\x00\x00", i + 1)
    return None


def tiff_file_date(path):
    with open(lp(path), "rb") as f:
        return parse_tiff_dates(f.read(4 << 20))


def mp4_date(path, local):
    with open(lp(path), "rb") as f:
        f.seek(0, 2)
        fsize = f.tell()
        pos = 0
        while pos + 8 <= fsize:
            f.seek(pos)
            hdr = f.read(8)
            if len(hdr) < 8:
                break
            size, typ = struct.unpack(">I4s", hdr)
            hlen = 8
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
                hlen = 16
            elif size == 0:
                size = fsize - pos
            if size < hlen:
                break
            if typ == b"moov":
                data = f.read(min(size - hlen, 16 << 20))
                i = data.find(b"mvhd")
                if i < 0:
                    return None
                ver = data[i + 4]
                if ver == 1:
                    ct = struct.unpack(">Q", data[i + 8:i + 16])[0]
                else:
                    ct = struct.unpack(">I", data[i + 8:i + 12])[0]
                if ct == 0:
                    return None
                dt = datetime(1904, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=ct)
                if local:
                    dt = dt.astimezone()
                return dt.replace(tzinfo=None)
            pos += size
    return None


def embedded_date(path, ext, local):
    try:
        if ext in JPEG_EXT:
            return jpeg_exif_date(path)
        if ext in HEIF_EXT:
            return heif_exif_date(path)
        if ext in TIFF_EXT:
            return tiff_file_date(path)
        if ext in MP4_EXT:
            return mp4_date(path, local)
    except Exception:
        return None
    return None


NAME_DATE_RE = re.compile(
    r"(?<!\d)((?:19|20)\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
    r"(?:[-_ T.]?([01]\d|2[0-3])[-_.:]?([0-5]\d)[-_.:]?([0-5]\d))?(?!\d)")


def filename_date(name):
    m = NAME_DATE_RE.search(name)
    if not m:
        return None
    y, mo, d, hh, mi, ss = m.groups()
    try:
        return datetime(int(y), int(mo), int(d), int(hh or 0), int(mi or 0), int(ss or 0))
    except ValueError:
        return None


class DateResolver:
    def __init__(self, exif_first=True, local_tz=True):
        self.exif_first = exif_first
        self.local = local_tz

    def resolve(self, path, sidecar):
        """Returns (datetime or None, source) where source is exif/json/name/mtime/none."""
        ext = os.path.splitext(path)[1].lower()
        order = ["exif", "json"] if self.exif_first else ["json", "exif"]
        for s in order + ["name"]:
            dt = None
            if s == "exif":
                dt = embedded_date(path, ext, self.local)
            elif s == "json" and sidecar:
                dt = json_date(sidecar, self.local)
            elif s == "name":
                dt = filename_date(os.path.basename(path))
            if dt and valid_dt(dt):
                return dt, s
        try:
            dt = datetime.fromtimestamp(os.stat(lp(path)).st_mtime)
            if valid_dt(dt):
                return dt, "mtime"
        except (OSError, OverflowError, ValueError):
            pass
        return None, "none"


# ----------------------------------------------------------------------------------------
# Google Takeout .json sidecar matching
# ----------------------------------------------------------------------------------------
SUPP = ".supplemental-metadata"
SUPP_SUFFIXES = [SUPP, ""] + [SUPP[:i] for i in range(len(SUPP) - 1, 0, -1)]
EDITED_SUFFIXES = ("-edited", "-bearbeitet", "-modifié", "-modificato", "-editado",
                   "-bewerkt", "-edytowane")
DUP_RE = re.compile(r"^(.*)\((\d+)\)$")


class SidecarFinder:
    """Finds the Google Takeout JSON that belongs to a photo, handling the awkward cases:
    IMG.jpg.json, IMG.jpg.supplemental-metadata.json (and truncated forms), IMG(1).jpg ->
    IMG.jpg(1).json, IMG-edited.jpg -> IMG.jpg.json, and 46-character truncated names."""

    def __init__(self):
        self.cache = {}

    def listing(self, d):
        item = self.cache.get(d)
        if item is None:
            L, long_keys = {}, []
            try:
                for e in os.scandir(lp(d)):
                    n = e.name
                    if n.lower().endswith(".json"):
                        key = n[:-5].lower()
                        L[key] = os.path.join(d, n)
                        if len(key) >= 40:
                            long_keys.append(key)
            except OSError:
                pass
            item = (L, long_keys)
            self.cache[d] = item
        return item

    def find(self, media_path):
        d, name = os.path.split(media_path)
        L, long_keys = self.listing(d)
        if not L:
            return None
        stem, ext = os.path.splitext(name.lower())
        stems = [(stem, None)]
        m = DUP_RE.match(stem)
        if m:
            stems.append((m.group(1), int(m.group(2))))
        for s, n in list(stems):
            for suf in EDITED_SUFFIXES:
                if s.endswith(suf):
                    stems.append((s[:-len(suf)], n))
        pairs = [(s + ext, n) for s, n in stems]
        for base, n in pairs:
            nsfx = f"({n})" if n else ""
            for suf in SUPP_SUFFIXES:
                hit = L.get(f"{base}{suf}{nsfx}")
                if hit:
                    return hit
        for base, n in pairs:  # truncated long titles
            if len(base) < 40:
                continue
            for key in long_keys:
                mm = DUP_RE.match(key)
                k2, kn = (mm.group(1), int(mm.group(2))) if mm else (key, None)
                if kn == n and len(k2) >= 40 and base.startswith(k2):
                    return L[key]
        return None


# ----------------------------------------------------------------------------------------
# Archive extraction
# ----------------------------------------------------------------------------------------
_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')


def _safe_parts(name):
    parts = []
    for p in name.replace("\\", "/").split("/"):
        if p in ("", ".", ".."):
            continue
        if os.name == "nt":
            p = _BAD_CHARS.sub("_", p).rstrip(" .") or "_"
        parts.append(p)
    return parts


def find_archives(folder):
    out = []
    for dirpath, dirs, files in os.walk(lp(folder)):
        dirs[:] = [d for d in dirs if d.lower() not in SKIP_DIRS]
        for fn in files:
            if fn.lower().endswith(ARCHIVE_EXT):
                out.append(os.path.join(clean(dirpath), fn))
    return sorted(out, key=natural_key)


def extract_archive(archive, dest, job, label):
    low = archive.lower()
    count = 0
    if low.endswith(".zip"):
        with zipfile.ZipFile(lp(archive)) as zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            total = len(infos)
            for n, info in enumerate(infos, 1):
                job.check()
                parts = _safe_parts(info.filename)
                if not parts:
                    continue
                target = os.path.join(dest, *parts)
                os.makedirs(lp(os.path.dirname(target)), exist_ok=True)
                with zf.open(info) as src, open(lp(target), "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
                count += 1
                if n % 100 == 0 or n == total:
                    job.progress(n, total, f"{label}: extracting {n:,} / {total:,}")
    else:
        with tarfile.open(lp(archive)) as tf:
            for n, m in enumerate(tf, 1):
                job.check()
                if not m.isfile():
                    continue
                parts = _safe_parts(m.name)
                if not parts:
                    continue
                target = os.path.join(dest, *parts)
                os.makedirs(lp(os.path.dirname(target)), exist_ok=True)
                src = tf.extractfile(m)
                with open(lp(target), "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
                count += 1
                if n % 100 == 0:
                    job.progress(0, 0, f"{label}: extracted {n:,} files")
    return count


# ----------------------------------------------------------------------------------------
# Core "file things into the library" routine (used by Import AND Merge)
# ----------------------------------------------------------------------------------------
def ingest(job, src_root, lib, o, index, cache, mode, dry, report, label=""):
    finder = SidecarFinder()
    resolver = DateResolver(o["exif_first"], o["local_tz"])
    stats = Counter()
    media = []
    job.log(f"Scanning {src_root} ...")
    for path, fn in walk_files(src_root, job):
        if not is_media(fn):
            continue
        if o.get("skip_trash"):
            rel = os.path.relpath(path, src_root).replace("\\", "/").split("/")
            if any(p.lower() == "trash" for p in rel[:-1]):
                stats["trash_skipped"] += 1
                continue
        media.append(path)
        if len(media) % 1000 == 0:
            job.progress(0, 0, f"{label}scanning... {len(media):,} media files")
    total = len(media)
    job.log(f"Found {total:,} photos/videos to process.")
    reserved = set()
    for i, path in enumerate(media, 1):
        job.check()
        if i % 20 == 0 or i == total:
            job.progress(i, total, f"{label}{i:,} / {total:,}")
        try:
            size = os.stat(lp(path)).st_size
            if size == 0:
                stats["empty"] += 1
                continue
            dup = index.find_dup(path, size, job, cache if o.get("cache_src") else None)
            if dup:
                stats["duplicate"] += 1
                report.append((path, "already in library", dup, ""))
                continue
            sidecar = finder.find(path)
            if sidecar:
                stats["sidecar_found"] += 1
            dt, how = resolver.resolve(path, sidecar)
            stats["date_from_" + how] += 1
            if dt is None or (how == "mtime" and o["unknown_folder"]):
                sub = UNKNOWN_DIR
                stats["unknown_date"] += 1
            else:
                sub = dt.strftime(o["template"]).replace("/", os.sep)
            dest_dir = os.path.join(lib, sub)
            dest = unique_path(os.path.join(dest_dir, os.path.basename(path)), reserved)
            reserved.add(dest.lower())
            if not dry:
                os.makedirs(lp(dest_dir), exist_ok=True)
                if mode == "copy":
                    shutil.copy2(lp(path), lp(dest))
                    if os.path.getsize(lp(dest)) != size:
                        os.remove(lp(dest))
                        raise IOError("copy size mismatch")
                else:
                    shutil.move(lp(path), lp(dest))
                if o["set_mtime"] and dt and how != "mtime":
                    try:
                        ts = dt.timestamp()
                        os.utime(lp(dest), (ts, ts))
                    except (OSError, OverflowError, ValueError):
                        pass
                index.add(dest, size)
            else:
                index.add(path, size)
            stats["placed"] += 1
            report.append((path, "would add" if dry else "added", dest, how))
        except Cancelled:
            raise
        except Exception as ex:
            stats["errors"] += 1
            report.append((path, "ERROR", str(ex), ""))
            job.log(f"ERROR with {path}: {ex}")
    return stats


def log_stats(job, stats, dry=False):
    verb = "Would add" if dry else "Added"
    job.log("-" * 60)
    job.log(f"{verb}: {stats['placed']:,} files")
    job.log(f"Skipped as exact duplicates of files already in library: {stats['duplicate']:,}")
    if stats["unknown_date"]:
        job.log(f"No usable date (filed under '{UNKNOWN_DIR}'): {stats['unknown_date']:,}")
    if stats["trash_skipped"]:
        job.log(f"Skipped (Google Photos Trash): {stats['trash_skipped']:,}")
    if stats["empty"]:
        job.log(f"Skipped empty files: {stats['empty']:,}")
    job.log(f"Date taken from -> EXIF/video: {stats['date_from_exif']:,} | Google JSON: "
            f"{stats['date_from_json']:,} | filename: {stats['date_from_name']:,} | "
            f"file date: {stats['date_from_mtime']:,} | none: {stats['date_from_none']:,}")
    if stats["errors"]:
        job.log(f"ERRORS: {stats['errors']:,} (see messages above)")
    job.log("-" * 60)


# ----------------------------------------------------------------------------------------
# JOB 1: Import Takeout archives
# ----------------------------------------------------------------------------------------
def run_import(job, o):
    lib = o["lib"]
    os.makedirs(lp(lib), exist_ok=True)
    archives = find_archives(o["src"])
    state_path = os.path.join(lib, STATE_FILE)
    state = load_json(state_path, {"done": {}})
    todo = []
    for a in archives:
        key = f"{os.path.basename(a)}|{os.path.getsize(lp(a))}"
        if key in state["done"]:
            job.log(f"Skipping (already imported): {os.path.basename(a)}")
        else:
            todo.append((a, key))
    if not todo:
        job.log("Nothing new to import.")
        return {}
    job.log(f"{len(todo)} archive(s) to import.")
    staging = os.path.join(lib, STAGING_DIR)
    shutil.rmtree(lp(staging), ignore_errors=True)
    cache = HashCache(os.path.join(app_data_dir(), "hashcache.db"))
    totals = Counter()
    try:
        index = SizeIndex(cache)
        index.build(lib, job)
        if o["per_zip"]:
            for n, (a, key) in enumerate(todo, 1):
                lab = f"Zip {n}/{len(todo)} "
                job.log(f"[{n}/{len(todo)}] {os.path.basename(a)}")
                extract_archive(a, staging, job, lab)
                st = ingest(job, staging, lib, o, index, cache, "move", False, [], lab)
                totals.update(st)
                shutil.rmtree(lp(staging), ignore_errors=True)
                state["done"][key] = time.strftime("%Y-%m-%d %H:%M:%S")
                save_json(state_path, state)
        else:
            for n, (a, key) in enumerate(todo, 1):
                lab = f"Zip {n}/{len(todo)} "
                job.log(f"[{n}/{len(todo)}] Extracting {os.path.basename(a)}")
                extract_archive(a, staging, job, lab)
            totals = ingest(job, staging, lib, o, index, cache, "move", False, [], "Filing: ")
            for a, key in todo:
                state["done"][key] = time.strftime("%Y-%m-%d %H:%M:%S")
            save_json(state_path, state)
            if not o["keep_staging"]:
                job.log("Cleaning up staging folder...")
                shutil.rmtree(lp(staging), ignore_errors=True)
        log_stats(job, totals)
        job.log("Import finished.")
        return dict(totals)
    finally:
        cache.close()


# ----------------------------------------------------------------------------------------
# JOB 2: Duplicate finder
# ----------------------------------------------------------------------------------------
def run_find_dups(job, o):
    root = o["root"]
    cache = HashCache(os.path.join(app_data_dir(), "hashcache.db"))
    try:
        by_size = defaultdict(list)
        n = 0
        for path, fn in walk_files(root, job):
            if not is_media(fn):
                continue
            try:
                size = os.stat(lp(path)).st_size
            except OSError:
                continue
            if size == 0:
                continue
            by_size[size].append(path)
            n += 1
            if n % 1000 == 0:
                job.progress(0, 0, f"Scanning... {n:,} files")
        job.log(f"Scanned {n:,} media files.")
        items = [(s, p) for s, p in by_size.items() if len(p) > 1]
        total = sum(len(p) for _, p in items)
        job.log(f"{total:,} files share a size with another file; checking contents...")
        groups, done = [], 0
        for size, paths in items:
            job.check()
            if size > (1 << 20):
                sub = defaultdict(list)
                for p in paths:
                    try:
                        sub[partial_hash(p, size)].append(p)
                    except OSError:
                        pass
                buckets = [g for g in sub.values() if len(g) > 1]
            else:
                buckets = [paths]
            for g in buckets:
                byh = defaultdict(list)
                for p in g:
                    try:
                        byh[full_hash(p, cache, job)].append(p)
                    except OSError as ex:
                        job.log(f"Could not read {p}: {ex}")
                for ps in byh.values():
                    if len(ps) > 1:
                        files = []
                        for p in sorted(ps, key=natural_key):
                            try:
                                files.append({"path": p, "size": size,
                                              "mtime": os.stat(lp(p)).st_mtime})
                            except OSError:
                                pass
                        if len(files) > 1:
                            groups.append(files)
            done += len(paths)
            job.progress(done, total, f"Comparing {done:,} / {total:,}")
        wasted = sum(g[0]["size"] * (len(g) - 1) for g in groups)
        job.log(f"Found {len(groups):,} sets of duplicates "
                f"({sum(len(g) - 1 for g in groups):,} extra copies, {fmt_size(wasted)} reclaimable).")
        return {"groups": groups, "root": root}
    finally:
        cache.close()


def recycle_paths(paths):
    """Send files to the Windows Recycle Bin."""
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _pack_ = 1 if ctypes.sizeof(ctypes.c_void_p) == 4 else 8
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT),
                    ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
                    ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

    for i in range(0, len(paths), 50):
        batch = [os.path.normpath(p) for p in paths[i:i + 50]]
        buf = ctypes.create_unicode_buffer("\0".join(batch) + "\0\0")
        op = SHFILEOPSTRUCTW()
        op.wFunc = 3  # FO_DELETE
        op.pFrom = ctypes.cast(buf, wintypes.LPCWSTR)
        op.fFlags = 0x40 | 0x10 | 0x4 | 0x400  # ALLOWUNDO|NOCONFIRMATION|SILENT|NOERRORUI
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if rc != 0 or op.fAnyOperationsAborted:
            raise IOError(f"Recycle Bin operation failed (code {rc})")


def run_dup_remove(job, o):
    paths, action, root = o["paths"], o["action"], o["root"]
    ok = bad = 0
    if action == "recycle":
        job.log("Sending files to the Recycle Bin (files on network drives are deleted instead).")
        try:
            recycle_paths(paths)
            ok = len(paths)
        except Exception as ex:
            job.log(f"Recycle failed: {ex}")
            bad = len(paths)
        job.progress(len(paths), len(paths), "Done")
    else:
        for i, p in enumerate(paths, 1):
            job.check()
            try:
                if action == "quarantine":
                    rel = os.path.relpath(p, root)
                    dest = unique_path(os.path.join(root, QUARANTINE_DIR, rel))
                    os.makedirs(lp(os.path.dirname(dest)), exist_ok=True)
                    shutil.move(lp(p), lp(dest))
                else:
                    os.remove(lp(p))
                ok += 1
            except Exception as ex:
                bad += 1
                job.log(f"Could not remove {p}: {ex}")
            if i % 20 == 0 or i == len(paths):
                job.progress(i, len(paths), f"{i:,} / {len(paths):,}")
    job.log(f"Removed {ok:,} duplicate files" + (f", {bad:,} failed." if bad else "."))
    if action == "quarantine" and ok:
        job.log(f"Quarantined copies are in: {os.path.join(root, QUARANTINE_DIR)}  "
                f"(delete that folder when you're happy).")
    return {"ok": ok, "bad": bad}


# ----------------------------------------------------------------------------------------
# JOB 3: Merge another photo folder (e.g. NAS extract) into the library
# ----------------------------------------------------------------------------------------
def run_merge(job, o):
    src, lib, dry, mode = o["src"], o["lib"], o["dry"], o["mode"]
    a = os.path.normcase(os.path.abspath(src)).rstrip("\\/")
    b = os.path.normcase(os.path.abspath(lib)).rstrip("\\/")
    if a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep):
        raise ValueError("The NAS/source folder and the library folder must be separate "
                         "(neither can be inside the other).")
    os.makedirs(lp(lib), exist_ok=True)
    cache = HashCache(os.path.join(app_data_dir(), "hashcache.db"))
    try:
        index = SizeIndex(cache)
        index.build(lib, job)
        report = []
        o2 = dict(o, cache_src=True, skip_trash=False)
        stats = ingest(job, src, lib, o2, index, cache, mode, dry, report, "Comparing: ")
        log_stats(job, stats, dry)
        rpath = os.path.join(lib, "merge_report_" + time.strftime("%Y%m%d_%H%M%S") + ".csv")
        try:
            with open(lp(rpath), "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["Source file", "Result", "Destination / matching library file",
                            "Date taken from"])
                w.writerows(report)
            job.log(f"Report saved: {rpath}")
        except OSError as ex:
            job.log(f"Could not save report: {ex}")
            rpath = ""
        if dry:
            job.log("PREVIEW ONLY - nothing was copied. Untick 'Preview only' to do it for real.")
        else:
            job.log("Merge finished.")
        return {"report": rpath, "stats": dict(stats)}
    finally:
        cache.close()


# ----------------------------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------------------------
KEEP_RULES = {
    "Prefer YYYY\\MM\\DD folder, then shortest filename": lambda f: (
        0 if re.search(r"[\\/](19|20)\d{2}[\\/]", f["path"]) and
        not re.search(r"[\\/]_Unknown", f["path"]) else 1,
        len(os.path.basename(f["path"])), f["mtime"]),
    "Oldest modified date": lambda f: (f["mtime"], len(f["path"])),
    "Newest modified date": lambda f: (-f["mtime"], len(f["path"])),
    "Shortest path": lambda f: (len(f["path"]), f["mtime"]),
    "Longest path": lambda f: (-len(f["path"]), f["mtime"]),
}
PRIORITY_CHOICES = [
    "EXIF / video metadata first, then Google JSON, filename, file date",
    "Google JSON first, then EXIF / video metadata, filename, file date",
]
TZ_CHOICES = ["Local time of this PC (recommended)", "UTC"]
MERGE_MODES = {"Copy (leave the NAS files untouched)": "copy",
               "Move (take files off the NAS source folder)": "move"}
DUP_ACTIONS = {"Move to quarantine folder (safest)": "quarantine",
               "Send to Recycle Bin": "recycle",
               "Delete permanently": "delete"}


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        global SETTINGS_PATH
        SETTINGS_PATH = os.path.join(app_data_dir(), "settings.json")
        self.title(APP_NAME)
        self.geometry("1040x820")
        self.minsize(920, 700)
        self.q = queue.Queue()
        self.cancel = threading.Event()
        self.worker = None
        self.finish_cb = None
        self.busy_widgets = []
        self.last_report = ""
        self.dup_groups, self.dup_items = [], {}
        S = load_json(SETTINGS_PATH, {})

        def sv(k, d):
            return tk.StringVar(value=S.get(k, d))

        def bv(k, d):
            return tk.BooleanVar(value=S.get(k, d))

        self.v_lib = sv("lib", "")
        self.v_template = sv("template", TEMPLATE_LABELS[0])
        if self.v_template.get() not in TEMPLATES:
            self.v_template.set(TEMPLATE_LABELS[0])
        self.v_priority = sv("priority", PRIORITY_CHOICES[0])
        self.v_tz = sv("tz", TZ_CHOICES[0])
        self.v_setmtime = bv("setmtime", True)
        self.v_unknown = bv("unknown", False)
        self.v_trash = bv("trash", True)
        self.v_zipsrc = sv("zipsrc", "")
        self.v_perzip = bv("perzip", False)
        self.v_keepstage = bv("keepstage", False)
        self.v_dup_root = sv("duproot", "")
        self.v_rule = sv("rule", list(KEEP_RULES)[0])
        if self.v_rule.get() not in KEEP_RULES:
            self.v_rule.set(list(KEEP_RULES)[0])
        self.v_dup_action = sv("dupaction", list(DUP_ACTIONS)[0])
        self.v_nas = sv("nas", "")
        self.v_mode = sv("mode", list(MERGE_MODES)[0])
        self.v_dry = bv("dry", True)

        self.build_ui()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self.poll)

    # ----- layout -----
    def build_ui(self):
        top = ttk.LabelFrame(self, text=" Photo library (where everything ends up) ")
        top.pack(fill="x", padx=10, pady=(10, 4))
        self.path_row(top, "Library folder:", self.v_lib, 0)
        ttk.Label(top, text="Folder structure:").grid(row=1, column=0, sticky="w", padx=6, pady=4)
        cb = ttk.Combobox(top, textvariable=self.v_template, values=TEMPLATE_LABELS,
                          state="readonly")
        cb.grid(row=1, column=1, sticky="ew", padx=6, pady=4)

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=10, pady=4)
        self.tab_import = ttk.Frame(nb)
        self.tab_dups = ttk.Frame(nb)
        self.tab_merge = ttk.Frame(nb)
        self.tab_opts = ttk.Frame(nb)
        nb.add(self.tab_import, text="  1. Import Takeout zips  ")
        nb.add(self.tab_dups, text="  2. Find duplicates  ")
        nb.add(self.tab_merge, text="  3. Merge from NAS / other folder  ")
        nb.add(self.tab_opts, text="  Date options  ")
        self.build_import()
        self.build_dups()
        self.build_merge()
        self.build_opts()

        bot = ttk.Frame(self)
        bot.pack(fill="both", padx=10, pady=(4, 10))
        row = ttk.Frame(bot)
        row.pack(fill="x")
        self.lbl_prog = ttk.Label(row, text="Ready.")
        self.lbl_prog.pack(side="left")
        self.btn_cancel = ttk.Button(row, text="Cancel", command=self.cancel.set, state="disabled")
        self.btn_cancel.pack(side="right")
        self.pb = ttk.Progressbar(bot, mode="determinate")
        self.pb.pack(fill="x", pady=4)
        lf = ttk.Frame(bot)
        lf.pack(fill="both")
        self.log = tk.Text(lf, height=9, wrap="word", state="disabled", font=("Consolas", 9))
        sb = ttk.Scrollbar(lf, command=self.log.yview)
        self.log.config(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def path_row(self, parent, label, var, row):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=6, pady=4)
        ttk.Entry(parent, textvariable=var).grid(row=row, column=1, sticky="ew", padx=6)
        b = ttk.Button(parent, text="Browse...", command=lambda: self.browse(var))
        b.grid(row=row, column=2, padx=6)
        parent.columnconfigure(1, weight=1)

    def browse(self, var):
        d = filedialog.askdirectory(initialdir=var.get() or None, mustexist=True)
        if d:
            var.set(os.path.normpath(d))

    def add_btn(self, parent, text, cmd, **kw):
        b = ttk.Button(parent, text=text, command=cmd)
        self.busy_widgets.append(b)
        return b

    def build_import(self):
        f = self.tab_import
        self.path_row(f, "Folder with Takeout .zip files:", self.v_zipsrc, 0)
        ttk.Label(f, wraplength=900, justify="left", foreground="#444", text=(
            "Extracts every Takeout archive, uses Google's .json files (plus EXIF) to find the "
            "real date each photo was taken, and files it under the library as year / month / day. "
            "Your zip files are never changed. Already-imported zips are skipped if you run it again."
        )).grid(row=1, column=0, columnspan=3, sticky="w", padx=6, pady=6)
        ttk.Label(f, foreground="#444", text="Exact duplicates are skipped automatically "
                  "(Takeout repeats photos inside albums).").grid(
            row=2, column=0, columnspan=3, sticky="w", padx=6)
        ttk.Checkbutton(f, text="Process one zip at a time (needs far less free disk space; "
                                "tiny risk a photo's .json is in a different zip)",
                        variable=self.v_perzip).grid(row=3, column=0, columnspan=3, sticky="w", padx=6)
        ttk.Checkbutton(f, text="Keep the temporary staging folder afterwards (troubleshooting)",
                        variable=self.v_keepstage).grid(row=4, column=0, columnspan=3, sticky="w", padx=6)
        b = self.add_btn(f, "Start import", self.start_import)
        b.grid(row=5, column=0, sticky="w", padx=6, pady=12)

    def build_opts(self):
        f = self.tab_opts
        ttk.Label(f, text="Which date wins?").grid(row=0, column=0, sticky="w", padx=6, pady=6)
        ttk.Combobox(f, textvariable=self.v_priority, values=PRIORITY_CHOICES, state="readonly",
                     width=70).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(f, text="Google JSON times are stored in UTC.\nConvert them to:").grid(
            row=1, column=0, sticky="w", padx=6, pady=6)
        ttk.Combobox(f, textvariable=self.v_tz, values=TZ_CHOICES, state="readonly",
                     width=40).grid(row=1, column=1, sticky="w", padx=6)
        ttk.Checkbutton(f, text="Set each file's 'Date modified' to the date it was taken",
                        variable=self.v_setmtime).grid(row=2, column=0, columnspan=2, sticky="w", padx=6, pady=4)
        ttk.Checkbutton(f, text="Files with no date info at all go to an '_Unknown Date' folder "
                                "(instead of using the file's modified date)",
                        variable=self.v_unknown).grid(row=3, column=0, columnspan=2, sticky="w", padx=6, pady=4)
        ttk.Checkbutton(f, text="Ignore the 'Trash' folder inside Takeout exports",
                        variable=self.v_trash).grid(row=4, column=0, columnspan=2, sticky="w", padx=6, pady=4)

    def build_dups(self):
        f = self.tab_dups
        top = ttk.Frame(f)
        top.pack(fill="x")
        self.path_row(top, "Folder to scan (blank = library):", self.v_dup_root, 0)
        bar = ttk.Frame(f)
        bar.pack(fill="x", pady=4)
        self.add_btn(bar, "Scan for duplicates", self.start_dup_scan).pack(side="left", padx=6)
        ttk.Label(bar, text="Auto-keep:").pack(side="left", padx=(12, 2))
        ttk.Combobox(bar, textvariable=self.v_rule, values=list(KEEP_RULES), state="readonly",
                     width=44).pack(side="left")
        self.add_btn(bar, "Apply rule", self.apply_auto_mark).pack(side="left", padx=6)

        tf = ttk.Frame(f)
        tf.pack(fill="both", expand=True)
        cols = ("status", "size", "modified", "path")
        self.tree = ttk.Treeview(tf, columns=cols, show="tree headings", selectmode="extended", height=8)
        self.tree.heading("#0", text="")
        self.tree.column("#0", width=30, stretch=False)
        for c, w, t in (("status", 70, "Action"), ("size", 80, "Size"),
                        ("modified", 130, "Modified"), ("path", 600, "File")):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, stretch=(c == "path"))
        self.tree.tag_configure("keep", background="#e6f4ea")
        self.tree.tag_configure("remove", background="#fce8e6")
        self.tree.tag_configure("group", background="#eeeeee")
        vs = ttk.Scrollbar(tf, command=self.tree.yview)
        hs = ttk.Scrollbar(tf, orient="horizontal", command=self.tree.xview)
        self.tree.config(yscrollcommand=vs.set, xscrollcommand=hs.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vs.grid(row=0, column=1, sticky="ns")
        hs.grid(row=1, column=0, sticky="ew")
        tf.rowconfigure(0, weight=1)
        tf.columnconfigure(0, weight=1)
        self.tree.bind("<Double-1>", lambda e: self.toggle_selected())

        b2 = ttk.Frame(f)
        b2.pack(fill="x", pady=4)
        self.add_btn(b2, "Keep selected (remove others in set)", self.keep_selected).pack(side="left", padx=6)
        self.add_btn(b2, "Toggle selected", self.toggle_selected).pack(side="left")
        self.add_btn(b2, "Export list (CSV)", self.export_dups).pack(side="left", padx=6)
        self.lbl_dup = ttk.Label(b2, text="")
        self.lbl_dup.pack(side="right", padx=6)
        b3 = ttk.Frame(f)
        b3.pack(fill="x", pady=(0, 4))
        ttk.Label(b3, text="Marked files:").pack(side="left", padx=6)
        ttk.Combobox(b3, textvariable=self.v_dup_action, values=list(DUP_ACTIONS), state="readonly",
                     width=34).pack(side="left")
        self.add_btn(b3, "Remove marked files", self.start_dup_remove).pack(side="left", padx=6)

    def build_merge(self):
        f = self.tab_merge
        self.path_row(f, "NAS / other photo folder:", self.v_nas, 0)
        ttk.Label(f, wraplength=900, justify="left", foreground="#444", text=(
            "Compares every photo and video in that folder with your library by content (not name). "
            "Anything you already have is skipped; anything new is filed into the library's "
            "year / month / day folders. Tip: run with 'Preview only' first and read the CSV report."
        )).grid(row=1, column=0, columnspan=3, sticky="w", padx=6, pady=6)
        ttk.Label(f, text="Mode:").grid(row=2, column=0, sticky="w", padx=6)
        ttk.Combobox(f, textvariable=self.v_mode, values=list(MERGE_MODES), state="readonly",
                     width=46).grid(row=2, column=1, sticky="w", padx=6)
        ttk.Checkbutton(f, text="Preview only (don't copy anything, just create the report)",
                        variable=self.v_dry).grid(row=3, column=0, columnspan=3, sticky="w", padx=6, pady=6)
        row = ttk.Frame(f)
        row.grid(row=4, column=0, columnspan=3, sticky="w", pady=8)
        self.add_btn(row, "Run merge", self.start_merge).pack(side="left", padx=6)
        self.btn_report = ttk.Button(row, text="Open last report", command=self.open_report,
                                     state="disabled")
        self.btn_report.pack(side="left", padx=6)
        ttk.Button(row, text="Open library folder", command=self.open_library).pack(side="left")

    # ----- options -----
    def opts(self):
        return {
            "lib": self.v_lib.get().strip().strip('"'),
            "template": TEMPLATES[self.v_template.get()],
            "exif_first": self.v_priority.get() == PRIORITY_CHOICES[0],
            "local_tz": self.v_tz.get() == TZ_CHOICES[0],
            "set_mtime": self.v_setmtime.get(),
            "unknown_folder": self.v_unknown.get(),
            "skip_trash": self.v_trash.get(),
        }

    def save_settings(self):
        data = {"lib": self.v_lib.get(), "template": self.v_template.get(),
                "priority": self.v_priority.get(), "tz": self.v_tz.get(),
                "setmtime": self.v_setmtime.get(), "unknown": self.v_unknown.get(),
                "trash": self.v_trash.get(), "zipsrc": self.v_zipsrc.get(),
                "perzip": self.v_perzip.get(),
                "keepstage": self.v_keepstage.get(), "duproot": self.v_dup_root.get(),
                "rule": self.v_rule.get(), "dupaction": self.v_dup_action.get(),
                "nas": self.v_nas.get(), "mode": self.v_mode.get(), "dry": self.v_dry.get()}
        save_json(SETTINGS_PATH, data)

    def on_close(self):
        self.save_settings()
        self.cancel.set()
        self.destroy()

    # ----- job plumbing -----
    def start_job(self, fn, opts, cb=None):
        if self.worker and self.worker.is_alive():
            messagebox.showinfo(APP_NAME, "A task is already running.")
            return
        self.save_settings()
        self.cancel.clear()
        self.finish_cb = cb
        job = Job(self.q, self.cancel)

        def target():
            try:
                res = fn(job, opts)
                self.q.put(("done", "ok", res))
            except Cancelled:
                self.q.put(("done", "cancelled", None))
            except Exception as ex:
                job.log(traceback.format_exc())
                self.q.put(("done", "error", str(ex)))

        self.set_busy(True)
        self.worker = threading.Thread(target=target, daemon=True)
        self.worker.start()

    def set_busy(self, busy):
        for b in self.busy_widgets:
            b.config(state="disabled" if busy else "normal")
        self.btn_cancel.config(state="normal" if busy else "disabled")

    def poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "log":
                    self.append_log(msg[1])
                elif msg[0] == "progress":
                    self.set_progress(msg[1], msg[2], msg[3])
                elif msg[0] == "done":
                    self.on_done(msg[1], msg[2])
        except queue.Empty:
            pass
        self.after(100, self.poll)

    def append_log(self, text):
        self.log.config(state="normal")
        self.log.insert("end", text + "\n")
        if int(self.log.index("end-1c").split(".")[0]) > 4000:
            self.log.delete("1.0", "500.0")
        self.log.see("end")
        self.log.config(state="disabled")

    def set_progress(self, v, mx, label):
        if label:
            self.lbl_prog.config(text=label)
        if mx <= 0:
            if str(self.pb["mode"]) != "indeterminate":
                self.pb.config(mode="indeterminate")
                self.pb.start(12)
        else:
            if str(self.pb["mode"]) != "determinate":
                self.pb.stop()
                self.pb.config(mode="determinate")
            self.pb["maximum"] = mx
            self.pb["value"] = v

    def on_done(self, status, res):
        self.pb.stop()
        self.pb.config(mode="determinate", value=0)
        self.set_busy(False)
        if status == "ok":
            self.lbl_prog.config(text="Finished.")
            if self.finish_cb:
                self.finish_cb(res)
        elif status == "cancelled":
            self.lbl_prog.config(text="Cancelled.")
            self.append_log("Cancelled by user.")
        else:
            self.lbl_prog.config(text="Stopped with an error.")
            messagebox.showerror(APP_NAME, f"Something went wrong:\n\n{res}")

    def need_lib(self):
        lib = self.opts()["lib"]
        if not lib:
            messagebox.showwarning(APP_NAME, "Please choose your Library folder first (top of window).")
            return None
        return lib

    # ----- import -----
    def start_import(self):
        lib = self.need_lib()
        src = self.v_zipsrc.get().strip().strip('"')
        if not lib:
            return
        if not src or not os.path.isdir(src):
            messagebox.showwarning(APP_NAME, "Choose the folder that contains your Takeout .zip files.")
            return
        archives = find_archives(src)
        if not archives:
            messagebox.showinfo(APP_NAME, "No .zip / .tgz files were found in that folder.")
            return
        total = sum(os.path.getsize(lp(a)) for a in archives)
        if not self.v_perzip.get():
            try:
                os.makedirs(lp(lib), exist_ok=True)
                free = shutil.disk_usage(lib).free
                if free < total * 1.05:
                    ans = messagebox.askyesnocancel(
                        APP_NAME,
                        f"Your zips total {fmt_size(total)} but the library drive only has "
                        f"{fmt_size(free)} free.\n\nYES = process one zip at a time (recommended)\n"
                        f"NO = continue anyway\nCANCEL = stop")
                    if ans is None:
                        return
                    if ans:
                        self.v_perzip.set(True)
            except OSError:
                pass
        o = self.opts()
        o.update(src=src, per_zip=self.v_perzip.get(), keep_staging=self.v_keepstage.get())
        self.append_log(f"=== Import started: {len(archives)} archive(s), {fmt_size(total)} ===")
        self.start_job(run_import, o, lambda r: messagebox.showinfo(
            APP_NAME, "Import finished. See the log for the summary."))

    # ----- duplicates -----
    def start_dup_scan(self):
        root = self.v_dup_root.get().strip().strip('"') or self.need_lib()
        if not root:
            return
        if not os.path.isdir(root):
            messagebox.showwarning(APP_NAME, "That folder doesn't exist.")
            return
        self.tree.delete(*self.tree.get_children())
        self.dup_groups, self.dup_items = [], {}
        self.append_log(f"=== Duplicate scan: {root} ===")
        self.start_job(run_find_dups, {"root": root}, self.show_dups)

    def show_dups(self, res):
        self.dup_groups = res["groups"]
        self.dup_root = res["root"]
        self.dup_items = {}
        for gi, g in enumerate(self.dup_groups):
            parent = self.tree.insert("", "end", iid=f"g{gi}", tags=("group",), open=True,
                                      values=("", fmt_size(g[0]["size"]), "",
                                              f"Set {gi + 1}: {len(g)} identical files"))
            for fi, f in enumerate(g):
                iid = f"f{gi}_{fi}"
                f["iid"], f["gi"], f["keep"] = iid, gi, True
                self.dup_items[iid] = f
                self.tree.insert(parent, "end", iid=iid, values=("", fmt_size(f["size"]),
                                                                 self.fmt_time(f["mtime"]), f["path"]))
        self.apply_auto_mark()
        if not self.dup_groups:
            messagebox.showinfo(APP_NAME, "No duplicates found.")

    @staticmethod
    def fmt_time(ts):
        try:
            return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        except (OSError, OverflowError, ValueError):
            return ""

    def set_keep(self, f, keep):
        f["keep"] = keep
        self.tree.item(f["iid"], tags=("keep" if keep else "remove",),
                       values=("KEEP" if keep else "REMOVE", fmt_size(f["size"]),
                               self.fmt_time(f["mtime"]), f["path"]))

    def apply_auto_mark(self):
        keyf = KEEP_RULES[self.v_rule.get()]
        for g in self.dup_groups:
            best = min(g, key=keyf)
            for f in g:
                self.set_keep(f, f is best)
        self.update_dup_summary()

    def selected_files(self):
        return [self.dup_items[i] for i in self.tree.selection() if i in self.dup_items]

    def toggle_selected(self):
        for f in self.selected_files():
            g = self.dup_groups[f["gi"]]
            if f["keep"]:
                if sum(1 for x in g if x["keep"]) > 1:
                    self.set_keep(f, False)
            else:
                self.set_keep(f, True)
        self.update_dup_summary()

    def keep_selected(self):
        sel = self.selected_files()
        gis = {f["gi"] for f in sel}
        for gi in gis:
            chosen = {f["iid"] for f in sel if f["gi"] == gi}
            for f in self.dup_groups[gi]:
                self.set_keep(f, f["iid"] in chosen)
        self.update_dup_summary()

    def update_dup_summary(self):
        rm = [f for g in self.dup_groups for f in g if not f["keep"]]
        self.lbl_dup.config(text=f"{len(rm):,} files marked for removal "
                                 f"({fmt_size(sum(f['size'] for f in rm))})")

    def export_dups(self):
        if not self.dup_groups:
            return
        p = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                         initialfile="duplicates.csv")
        if not p:
            return
        with open(p, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(["Set", "Action", "Size (bytes)", "Modified", "Path"])
            for gi, g in enumerate(self.dup_groups, 1):
                for f in g:
                    w.writerow([gi, "KEEP" if f["keep"] else "REMOVE", f["size"],
                                self.fmt_time(f["mtime"]), f["path"]])
        self.append_log(f"Exported {p}")

    def start_dup_remove(self):
        rm = [f for g in self.dup_groups for f in g if not f["keep"]]
        if not rm:
            messagebox.showinfo(APP_NAME, "Nothing is marked for removal.")
            return
        action = DUP_ACTIONS[self.v_dup_action.get()]
        msg = (f"{len(rm):,} files ({fmt_size(sum(f['size'] for f in rm))}) will be "
               f"{'moved to the quarantine folder' if action == 'quarantine' else 'sent to the Recycle Bin' if action == 'recycle' else 'PERMANENTLY DELETED'}."
               "\n\nOne copy of every set is always kept. Continue?")
        if not messagebox.askyesno(APP_NAME, msg, icon="warning" if action == "delete" else "question"):
            return
        root = getattr(self, "dup_root", self.v_dup_root.get() or self.v_lib.get())
        self.append_log("=== Removing marked duplicates ===")

        def after(_):
            self.tree.delete(*self.tree.get_children())
            self.dup_groups, self.dup_items = [], {}
            self.lbl_dup.config(text="Done - scan again to refresh.")

        self.start_job(run_dup_remove, {"paths": [f["path"] for f in rm], "action": action,
                                        "root": root}, after)

    # ----- merge -----
    def start_merge(self):
        lib = self.need_lib()
        src = self.v_nas.get().strip().strip('"')
        if not lib:
            return
        if not src or not os.path.isdir(src):
            messagebox.showwarning(APP_NAME, "Choose the NAS / other photo folder to merge from.")
            return
        o = self.opts()
        o.update(src=src, dry=self.v_dry.get(), mode=MERGE_MODES[self.v_mode.get()])
        if not o["dry"] and o["mode"] == "move":
            if not messagebox.askyesno(APP_NAME, "Move mode takes new files OFF the source folder. "
                                                 "Continue?", icon="warning"):
                return
        self.append_log(f"=== Merge ({'preview' if o['dry'] else 'for real'}): {src} -> {lib} ===")

        def after(res):
            self.last_report = res.get("report", "")
            self.btn_report.config(state="normal" if self.last_report else "disabled")
            messagebox.showinfo(APP_NAME, "Merge preview finished." if o["dry"]
                                else "Merge finished. See the log for the summary.")

        self.start_job(run_merge, o, after)

    def open_report(self):
        if self.last_report and os.path.exists(self.last_report):
            self.open_path(self.last_report)

    def open_library(self):
        lib = self.v_lib.get().strip()
        if lib and os.path.isdir(lib):
            self.open_path(lib)

    @staticmethod
    def open_path(p):
        try:
            if os.name == "nt":
                os.startfile(p)
        except OSError:
            pass


def main():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()


if __name__ == "__main__":
    main()
