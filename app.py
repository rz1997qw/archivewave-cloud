import json
import os
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import mutagen
    from mutagen.id3 import ID3, TIT2, TPE1, TPE2, TALB, TRCK, TDRC, APIC, ID3NoHeaderError
    HAS_MUTAGEN = True
except ImportError:
    HAS_MUTAGEN = False

APP_DIR = os.path.dirname(os.path.abspath(__file__))
MUSIC_DIR = "/app/downloads"
PORT = 8765
USER_AGENT = "ArchiveWaveDownloader/2.1 (https://archive.org)"
MAX_PARALLEL_DOWNLOADS = 6

AUDIO_PRIORITY = {
    "mp3": ["VBR MP3", "MP3", "128Kbps MP3", "64Kbps MP3", "Flac", "FLAC", "24bit Flac", "Ogg Vorbis"],
    "flac": ["FLAC", "Flac", "24bit Flac", "VBR MP3", "MP3", "128Kbps MP3", "Ogg Vorbis"],
    "ogg": ["Ogg Vorbis", "VBR MP3", "MP3", "128Kbps MP3", "FLAC", "Flac"],
}
AUDIO_EXTS = (".mp3", ".flac", ".ogg", ".wav", ".m4a", ".opus")

STATUS_LOCK = threading.Lock()
DOWNLOAD_STATUS = {
    "active": False,
    "total_items": 0,
    "done_items": 0,
    "downloaded_files": 0,
    "skipped_files": 0,
    "errors": 0,
    "current_task": "Siap mengunduh",
    "logs": [],
}

def add_log(msg):
    with STATUS_LOCK:
        DOWNLOAD_STATUS["logs"].insert(0, msg)
        DOWNLOAD_STATUS["logs"] = DOWNLOAD_STATUS["logs"][:50]

def safe_name(val, fallback="Unknown"):
    if isinstance(val, list):
        val = val[0] if val else fallback
    if not val:
        val = fallback
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(val)).strip(". ")
    return cleaned[:80] or fallback

def normalize_key(text):
    if isinstance(text, list):
        text = text[0] if text else ""
    s = str(text or "").lower()
    s = re.sub(r'\(.*?\)|\[.*?\]', ' ', s)
    s = re.sub(r'\b(full album|cd version|version \d+|remastered|deluxe|edition|mp3|flac|terlengkap|\d{4})\b', ' ', s)
    s = re.sub(r'[^a-z0-9\s]', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()

def clean_track_title(raw_title, artist=""):
    t = re.sub(r'^[\d\s\-_.]+', '', str(raw_title or "")).strip()
    t = re.sub(r'_+', ' ', t).strip()
    if artist and t.lower().startswith(artist.lower() + " - "):
        t = t[len(artist) + 3:].strip()
    return t or str(raw_title or "Untitled")

def fetch_json(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))

def fetch_fallback_cover(artist, album, folder):
    cover_path = os.path.join(folder, "cover.jpg")
    if os.path.exists(cover_path) and os.path.getsize(cover_path) > 1024:
        return cover_path
    q = f"{artist} {album}" if artist not in ("Unknown", "Artis", "Tidak Diketahui") else album
    q = re.sub(r'\(.*?\)|\[.*?\]|full album', '', q, flags=re.IGNORECASE).strip()
    if not q:
        return None
    try:
        url = f"https://itunes.apple.com/search?term={urllib.parse.quote(q)}&entity=album&limit=1"
        res = fetch_json(url, timeout=10)
        results = res.get("results") or []
        if results and results[0].get("artworkUrl100"):
            art_url = results[0]["artworkUrl100"].replace("100x100bb", "600x600bb")
            req = urllib.request.Request(art_url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=15) as r:
                data = r.read()
                if data and len(data) > 1024:
                    with open(cover_path, "wb") as out:
                        out.write(data)
                    return cover_path
    except Exception:
        pass
    return None

def lookup_musicbrainz(artist, album):
    clean_alb = re.sub(r'\(.*?\)|\[.*?\]|full album', '', album, flags=re.IGNORECASE).strip()
    clean_art = "" if artist in ("Artis", "Tidak Diketahui", "Unknown") else artist.strip()
    if not clean_alb:
        return None
    q_parts = [f'release:"{clean_alb}"']
    if clean_art:
        q_parts.append(f'artist:"{clean_art}"')
    query = " AND ".join(q_parts)
    try:
        url = f"https://musicbrainz.org/ws/2/release/?query={urllib.parse.quote(query)}&fmt=json&limit=1"
        res = fetch_json(url, timeout=10)
        releases = res.get("releases") or []
        if not releases or int(releases[0].get("score", 0)) < 80:
            return None
        rel = releases[0]
        rel_id = rel.get("id")
        mb_artist = ((rel.get("artist-credit") or [{}])[0].get("name")) or clean_art or artist
        mb_album = rel.get("title") or clean_alb
        mb_date = (rel.get("date") or "")[:4]
        time.sleep(1.05)
        detail = fetch_json(f"https://musicbrainz.org/ws/2/release/{rel_id}?inc=recordings&fmt=json", timeout=10)
        track_map = {}
        for med in detail.get("media") or []:
            for tr in med.get("tracks") or []:
                t_title = tr.get("title") or ""
                t_num = str(tr.get("position") or tr.get("number") or "")
                if t_title and t_num:
                    track_map[normalize_key(t_title)] = (t_num, t_title)
        return {
            "artist": mb_artist,
            "album": mb_album,
            "year": mb_date,
            "tracks": track_map,
        }
    except Exception:
        return None

def write_audio_tags(filepath, artist, album, title, track_num, year="", cover_path=None):
    if not HAS_MUTAGEN or not os.path.exists(filepath):
        return
    ext = os.path.splitext(filepath)[1].lower()
    cover_bytes = None
    if cover_path and os.path.exists(cover_path):
        try:
            with open(cover_path, "rb") as cf:
                cover_bytes = cf.read()
        except Exception:
            pass
    try:
        if ext == ".mp3":
            try:
                tags = ID3(filepath)
            except ID3NoHeaderError:
                tags = ID3()
            tags["TIT2"] = TIT2(encoding=3, text=str(title))
            tags["TPE1"] = TPE1(encoding=3, text=str(artist))
            tags["TPE2"] = TPE2(encoding=3, text=str(artist))
            tags["TALB"] = TALB(encoding=3, text=str(album))
            if track_num:
                tags["TRCK"] = TRCK(encoding=3, text=str(track_num))
            if year:
                tags["TDRC"] = TDRC(encoding=3, text=str(year))
            if cover_bytes:
                tags.delall("APIC")
                tags["APIC"] = APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover_bytes)
            tags.save(filepath, v2_version=3)
        else:
            audio = mutagen.File(filepath, easy=True)
            if audio is not None:
                audio["title"] = [str(title)]
                audio["artist"] = [str(artist)]
                audio["albumartist"] = [str(artist)]
                audio["album"] = [str(album)]
                if track_num:
                    audio["tracknumber"] = [str(track_num)]
                if year:
                    audio["date"] = [str(year)]
                audio.save()
    except Exception:
        pass

def download_album_cover(identifier, folder, artist="", album=""):
    cover_path = os.path.join(folder, "cover.jpg")
    if os.path.exists(cover_path) and os.path.getsize(cover_path) > 1024:
        return cover_path
    url = f"https://archive.org/services/img/{urllib.parse.quote(identifier)}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
            if data and len(data) > 5120:
                with open(cover_path, "wb") as out:
                    out.write(data)
                return cover_path
    except Exception:
        pass
    return fetch_fallback_cover(artist, album, folder)

def fetch_and_save_lyrics(artist, track_title, album_title, dest_audio_path):
    lrc_path = os.path.splitext(dest_audio_path)[0] + ".lrc"
    if os.path.exists(lrc_path) and os.path.getsize(lrc_path) > 0:
        return
    clean_track = clean_track_title(track_title, artist)
    if not clean_track or not artist or artist in ("Artis", "Tidak Diketahui"):
        return
    try:
        qs = urllib.parse.urlencode({
            "artist_name": artist,
            "track_name": clean_track,
            "album_name": album_title,
        })
        data = fetch_json(f"https://lrclib.net/api/get?{qs}", timeout=8)
        lyrics = data.get("syncedLyrics") or data.get("plainLyrics")
        if lyrics:
            with open(lrc_path, "w", encoding="utf-8") as f:
                f.write(lyrics)
    except Exception:
        pass

def get_audio_tracks(identifier, pref="mp3"):
    data = fetch_json(f"https://archive.org/metadata/{urllib.parse.quote(identifier)}")
    meta = data.get("metadata") or {}
    if not meta:
        return None, []
    if str(meta.get("access-restricted-item", "")).lower() == "true":
        return None, []
    if str(meta.get("is_dark", "")).lower() == "true":
        return None, []

    priority_list = AUDIO_PRIORITY.get(pref, AUDIO_PRIORITY["mp3"])
    stems = {}
    for f in data.get("files", []):
        name = f.get("name", "")
        fmt = f.get("format", "")
        if not name or not name.lower().endswith(AUDIO_EXTS):
            continue
        stem = os.path.splitext(os.path.basename(name))[0].lower()
        rank = priority_list.index(fmt) if fmt in priority_list else 999
        if stem not in stems or rank < stems[stem]["rank"]:
            stems[stem] = {
                "name": name,
                "title": f.get("title") or os.path.splitext(os.path.basename(name))[0],
                "track": f.get("track") or "",
                "format": fmt or os.path.splitext(name)[1].upper().lstrip("."),
                "size": int(f.get("size") or 0),
                "rank": rank,
                "url": f"https://archive.org/download/{urllib.parse.quote(identifier)}/{urllib.parse.quote(name)}",
            }

    tracks = sorted(stems.values(), key=lambda x: x["name"])
    for idx, t in enumerate(tracks, start=1):
        if not t["track"]:
            m = re.match(r'^(\d{1,2})[\s\-_.]', os.path.basename(t["name"]))
            t["track"] = m.group(1) if m else str(idx)
    return meta, tracks

def find_existing_album_folder(artist, album):
    if not os.path.exists(MUSIC_DIR):
        return None
    target_key = normalize_key(f"{artist} {album}")
    album_only_key = normalize_key(album)
    if len(album_only_key) < 4:
        return None
    for entry in os.listdir(MUSIC_DIR):
        full = os.path.join(MUSIC_DIR, entry)
        if not os.path.isdir(full):
            continue
        audio_count = sum(1 for fn in os.listdir(full) if fn.lower().endswith(AUDIO_EXTS))
        if audio_count == 0:
            continue
        entry_key = normalize_key(entry)
        if entry_key == target_key or (album_only_key in entry_key and len(album_only_key) >= 6):
            return full
    return None

def download_single_file(task):
    creator, album_title, year, folder, cover_path, mb_info, t = task
    raw_title = clean_track_title(t.get("title", ""), creator)
    track_num = str(t.get("track") or "")
    if mb_info and mb_info.get("tracks"):
        matched = mb_info["tracks"].get(normalize_key(raw_title))
        if matched:
            track_num, raw_title = matched

    prefix = f"{int(track_num):02d} - " if track_num.isdigit() else ""
    ext = os.path.splitext(t["name"])[1].lower() or ".mp3"
    filename = safe_name(f"{prefix}{raw_title}", "track") + ext
    dest = os.path.join(folder, filename)
    temp_dest = dest + ".part"

    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        write_audio_tags(dest, creator, album_title, raw_title, track_num, year, cover_path)
        fetch_and_save_lyrics(creator, raw_title, album_title, dest)
        with STATUS_LOCK:
            DOWNLOAD_STATUS["skipped_files"] += 1
        return

    with STATUS_LOCK:
        DOWNLOAD_STATUS["current_task"] = f"Mengunduh + Tag ID3 ({MAX_PARALLEL_DOWNLOADS}x): {filename}"

    try:
        req = urllib.request.Request(t["url"], headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=120) as r, open(temp_dest, "wb") as out:
            while True:
                chunk = r.read(131072)
                if not chunk:
                    break
                out.write(chunk)
        os.replace(temp_dest, dest)
        write_audio_tags(dest, creator, album_title, raw_title, track_num, year, cover_path)
        fetch_and_save_lyrics(creator, raw_title, album_title, dest)
        with STATUS_LOCK:
            DOWNLOAD_STATUS["downloaded_files"] += 1
        add_log(f"[Selesai + ID3] {creator} - {filename}")
    except Exception as e:
        if os.path.exists(temp_dest):
            try:
                os.remove(temp_dest)
            except OSError:
                pass
        with STATUS_LOCK:
            DOWNLOAD_STATUS["errors"] += 1
        add_log(f"[Gagal] {filename}: {e}")

def download_worker(items, pref):
    with STATUS_LOCK:
        DOWNLOAD_STATUS.update({
            "active": True,
            "total_items": len(items),
            "done_items": 0,
            "downloaded_files": 0,
            "skipped_files": 0,
            "errors": 0,
            "current_task": "Memeriksa duplikat & membaca metadata MusicBrainz...",
        })
    os.makedirs(MUSIC_DIR, exist_ok=True)

    file_tasks = []
    seen_batch_keys = set()

    for idx, item_id in enumerate(items):
        try:
            with STATUS_LOCK:
                DOWNLOAD_STATUS["current_task"] = f"Mengecek metadata ({idx + 1}/{len(items)}): {item_id}"
            meta, tracks = get_audio_tracks(item_id, pref)
            time.sleep(0.4)
            if not meta or not tracks:
                add_log(f"[Lewati] {item_id}: tidak ada file audio terbuka")
            else:
                raw_creator = meta.get("creator")
                if isinstance(raw_creator, list):
                    raw_creator = raw_creator[0] if raw_creator else "Artis"
                raw_title = meta.get("title")
                if isinstance(raw_title, list):
                    raw_title = raw_title[0] if raw_title else item_id

                mb_info = lookup_musicbrainz(str(raw_creator or ""), str(raw_title or item_id))
                creator = safe_name(mb_info["artist"] if mb_info else raw_creator, "Artis")
                title = safe_name(mb_info["album"] if mb_info else raw_title, item_id)
                year = (mb_info["year"] if mb_info else str(meta.get("date") or ""))[:4]

                batch_key = normalize_key(f"{creator} {title}")
                if batch_key in seen_batch_keys:
                    add_log(f"[Lewati Duplikat Antrean] {creator} - {title}")
                    continue
                seen_batch_keys.add(batch_key)

                existing_dir = find_existing_album_folder(creator, title)
                target_folder = os.path.join(MUSIC_DIR, f"{creator} - {title}")
                if existing_dir and os.path.normcase(existing_dir) != os.path.normcase(target_folder):
                    add_log(f"[Lewati Sudah Ada] {creator} - {title} (ada di {os.path.basename(existing_dir)})")
                    with STATUS_LOCK:
                        DOWNLOAD_STATUS["skipped_files"] += len(tracks)
                    continue

                os.makedirs(target_folder, exist_ok=True)
                cover_path = download_album_cover(item_id, target_folder, creator, title)
                for t in tracks:
                    file_tasks.append((creator, title, year, target_folder, cover_path, mb_info, t))
        except Exception as e:
            with STATUS_LOCK:
                DOWNLOAD_STATUS["errors"] += 1
            add_log(f"[Gagal Metadata] {item_id}: {e}")
        finally:
            with STATUS_LOCK:
                DOWNLOAD_STATUS["done_items"] = idx + 1

    if file_tasks:
        with ThreadPoolExecutor(max_workers=MAX_PARALLEL_DOWNLOADS) as pool:
            futures = [pool.submit(download_single_file, task) for task in file_tasks]
            for _ in as_completed(futures):
                pass

    with STATUS_LOCK:
        DOWNLOAD_STATUS["active"] = False
        DOWNLOAD_STATUS["current_task"] = "Selesai! Metadata ID3 & anti-duplikat diterapkan. Klik Scan di Navidrome."

def cleanup_library_worker():
    with STATUS_LOCK:
        DOWNLOAD_STATUS.update({
            "active": True,
            "total_items": 1,
            "done_items": 0,
            "downloaded_files": 0,
            "skipped_files": 0,
            "errors": 0,
            "current_task": "Mencari sampul kosong, menghapus duplikat & merapikan Tag ID3...",
        })
    try:
        if not os.path.exists(MUSIC_DIR):
            return
        groups = {}
        for entry in os.listdir(MUSIC_DIR):
            full = os.path.join(MUSIC_DIR, entry)
            if not os.path.isdir(full):
                continue
            audio_files = [fn for fn in os.listdir(full) if fn.lower().endswith(AUDIO_EXTS)]
            if not audio_files:
                continue
            parts = entry.split(" - ", 1)
            album_part = parts[1] if len(parts) == 2 else entry
            key = normalize_key(album_part) or normalize_key(entry)
            groups.setdefault(key, []).append((len(audio_files), os.path.exists(os.path.join(full, "cover.jpg")), full))

        removed_dirs = 0
        tagged_files = 0
        covers_added = 0
        for key, items in groups.items():
            items.sort(key=lambda x: (x[0], x[1]), reverse=True)
            keeper = items[0][2]
            for _, _, dup_dir in items[1:]:
                try:
                    shutil.rmtree(dup_dir)
                    removed_dirs += 1
                    add_log(f"[Hapus Duplikat] {os.path.basename(dup_dir)}")
                except Exception as e:
                    add_log(f"[Gagal Hapus] {os.path.basename(dup_dir)}: {e}")

            folder_name = os.path.basename(keeper)
            parts = folder_name.split(" - ", 1)
            artist_name = parts[0].strip() if len(parts) == 2 else "Unknown"
            album_name = parts[1].strip() if len(parts) == 2 else folder_name
            cover_path = os.path.join(keeper, "cover.jpg")
            if not os.path.exists(cover_path):
                cover_path = fetch_fallback_cover(artist_name, album_name, keeper)
                if cover_path:
                    covers_added += 1

            files = sorted(fn for fn in os.listdir(keeper) if fn.lower().endswith(AUDIO_EXTS))
            for idx, fn in enumerate(files, start=1):
                fpath = os.path.join(keeper, fn)
                m = re.match(r'^(\d{1,2})[\s\-_.]+(.+)$', os.path.splitext(fn)[0])
                t_num = m.group(1) if m else str(idx)
                t_title = clean_track_title(m.group(2) if m else os.path.splitext(fn)[0], artist_name)
                write_audio_tags(fpath, artist_name, album_name, t_title, t_num, "", cover_path)
                tagged_files += 1

        with STATUS_LOCK:
            DOWNLOAD_STATUS["downloaded_files"] = tagged_files
            DOWNLOAD_STATUS["skipped_files"] = removed_dirs
            DOWNLOAD_STATUS["done_items"] = 1
        add_log(f"[Selesai] {removed_dirs} duplikat dihapus, {covers_added} sampul baru ditambah, {tagged_files} file dirapikan.")
    finally:
        with STATUS_LOCK:
            DOWNLOAD_STATUS["active"] = False
            DOWNLOAD_STATUS["current_task"] = "Selesai! Tekan Ctrl+F5 di Navidrome setelah Full Scan."

class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def send_json(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/":
            with open(os.path.join(APP_DIR, "index.html"), "rb") as f:
                html = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if parsed.path == "/api/search":
            q = qs.get("q", ["collection:freemusicarchive AND mediatype:audio"])[0]
            page = int(qs.get("page", ["1"])[0])
            rows = int(qs.get("rows", ["24"])[0])
            dedup = qs.get("dedup", ["1"])[0] == "1"
            if dedup and "collection:" not in q:
                q = f"({q}) AND NOT collection:librivoxaudio"
            fetch_rows = rows * 3 if dedup else rows
            params = urllib.parse.urlencode({
                "q": q,
                "fl[]": ["identifier", "title", "creator", "downloads", "licenseurl"],
                "sort[]": "downloads desc",
                "rows": str(fetch_rows),
                "page": str(page),
                "output": "json",
            }, doseq=True)
            try:
                res = fetch_json(f"https://archive.org/advancedsearch.php?{params}")
                resp = res.get("response", {})
                docs = []
                seen_titles = set()
                for d in resp.get("docs", []):
                    ident = d.get("identifier", "")
                    creator = d.get("creator", "Tidak Diketahui")
                    if isinstance(creator, list):
                        creator = ", ".join(str(x) for x in creator)
                    title = d.get("title", ident)
                    if isinstance(title, list):
                        title = title[0] if title else ident
                    if dedup:
                        norm = normalize_key(title)
                        if norm and norm in seen_titles:
                            continue
                        if norm:
                            seen_titles.add(norm)
                    docs.append({
                        "id": ident,
                        "title": title,
                        "creator": creator,
                        "downloads": d.get("downloads", 0),
                        "license": d.get("licenseurl", ""),
                        "cover": f"https://archive.org/services/img/{urllib.parse.quote(ident)}",
                    })
                    if len(docs) >= rows:
                        break
                self.send_json(200, {"numFound": resp.get("numFound", 0), "docs": docs})
            except Exception as e:
                self.send_json(500, {"error": str(e)})
            return

        if parsed.path == "/api/tracks":
            ident = qs.get("id", [""])[0]
            pref = qs.get("pref", ["mp3"])[0]
            try:
                meta, tracks = get_audio_tracks(ident, pref)
                self.send_json(200, {
                    "title": (meta or {}).get("title", ident),
                    "creator": (meta or {}).get("creator", ""),
                    "license": (meta or {}).get("licenseurl", ""),
                    "tracks": tracks,
                })
            except Exception as e:
                self.send_json(500, {"error": str(e)})
            return

        if parsed.path == "/api/status":
            with STATUS_LOCK:
                self.send_json(200, DOWNLOAD_STATUS)
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}

        if parsed.path == "/api/download":
            with STATUS_LOCK:
                if DOWNLOAD_STATUS["active"]:
                    self.send_json(409, {"error": "Unduhan masih berjalan"})
                    return
            items = body.get("items", [])
            pref = body.get("format", "mp3")
            threading.Thread(target=download_worker, args=(items, pref), daemon=True).start()
            self.send_json(200, {"ok": True})
            return

        if parsed.path == "/api/cleanup":
            with STATUS_LOCK:
                if DOWNLOAD_STATUS["active"]:
                    self.send_json(409, {"error": "Proses lain masih berjalan"})
                    return
            threading.Thread(target=cleanup_library_worker, daemon=True).start()
            self.send_json(200, {"ok": True})
            return

        if parsed.path == "/api/open-folder":
            os.makedirs(MUSIC_DIR, exist_ok=True)
            os.startfile(MUSIC_DIR)
            self.send_json(200, {"ok": True})
            return

        self.send_response(404)
        self.end_headers()

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()

