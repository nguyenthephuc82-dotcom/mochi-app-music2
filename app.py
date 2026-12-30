import asyncio
import os
import re
import time
import unicodedata
import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from ytmusicapi import YTMusic

app = FastAPI(title="MochiMusic Full Audio Backend")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

ytm = YTMusic()
STREAM_CACHE = {}  # key -> (url, mime, expires_at)

PIPED_INSTANCES = [
    "https://pipedapi.kavin.rocks",
    "https://pipedapi.adminforge.de",
    "https://api.piped.private.coffee",
]


def norm(text: str) -> str:
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("đ", "d").replace("Đ", "d").lower()
    return re.sub(r"[^a-z0-9\s]", " ", s).strip()


def parse_dur(d) -> int:
    if isinstance(d, (int, float)):
        return int(d)
    if not d:
        return 0
    parts = [int(x) for x in str(d).split(":") if x.isdigit()]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return 0


def try_ytdlp_video(video_id: str):
    clients = [["tv_embedded"], ["ios"], ["android_vr"], ["mweb"]]
    cookie_file = None
    cookie_env = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if cookie_env:
        cookie_file = "/tmp/yt_cookies.txt"
        with open(cookie_file, "w", encoding="utf-8") as cf:
            cf.write(cookie_env)

    for cl in clients:
        try:
            ydl_opts = {
                "format": "bestaudio[ext=m4a]/bestaudio/best",
                "quiet": True,
                "no_warnings": True,
                "noplaylist": True,
                "skip_download": True,
                "extractor_args": {"youtube": {"player_client": cl}},
            }
            if cookie_file:
                ydl_opts["cookiefile"] = cookie_file
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(f"https://music.youtube.com/watch?v={video_id}", download=False)
                url = info.get("url")
                if url:
                    ext = info.get("ext") or "m4a"
                    mime = "audio/mp4" if ext in ("m4a", "mp4") else ("audio/webm" if ext == "webm" else "audio/mpeg")
                    return url, mime, "Topic Audio"
        except Exception:
            continue
    return None


def try_piped_video(video_id: str):
    for base in PIPED_INSTANCES:
        try:
            r = httpx.get(f"{base}/streams/{video_id}", timeout=6.0, follow_redirects=True)
            if r.status_code != 200:
                continue
            data = r.json()
            streams = data.get("audioStreams") or []
            if not streams:
                continue
            streams.sort(key=lambda x: x.get("bitrate", 0), reverse=True)
            best = next((s for s in streams if "mp4" in str(s.get("mimeType", ""))), streams[0])
            if best.get("url"):
                return best["url"], best.get("mimeType", "audio/mp4").split(";")[0], "Topic Audio"
        except Exception:
            continue
    return None


def try_soundcloud_fallback(title: str, artist: str, duration: int):
    q = f"{title} {artist}".strip()
    ydl_opts = {
        "format": "bestaudio[protocol=https][ext=mp3]/bestaudio[protocol=http][ext=mp3]/http_mp3_128_url/bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "extract_flat": False,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            res = ydl.extract_info(f"scsearch5:{q}", download=False)
            entries = (res or {}).get("entries") or []
            t_norm = norm(title)
            best_entry = None
            best_sc = -999
            for e in entries:
                if not e or not e.get("url"):
                    continue
                e_dur = int(e.get("duration") or 0)
                if e_dur < 60:
                    continue  # skip 30s Go+ previews on SoundCloud
                e_title = norm(e.get("title", ""))
                sc = 0
                if t_norm in e_title:
                    sc += 80
                if duration > 0 and e_dur > 0:
                    diff = abs(duration - e_dur)
                    if diff <= 10:
                        sc += 50
                    elif diff <= 25:
                        sc += 20
                if sc > best_sc:
                    best_sc = sc
                    best_entry = e
            if best_entry and best_entry.get("url"):
                ext = best_entry.get("ext") or "mp3"
                mime = "audio/mpeg" if ext == "mp3" else "audio/mp4"
                return best_entry["url"], mime, best_entry.get("title", title), int(best_entry.get("duration") or duration)
    except Exception:
        pass
    return None


@app.get("/")
def health():
    return {"status": "ok", "service": "MochiMusic Full Audio Backend v2"}


@app.get("/resolve")
def resolve_song(title: str, artist: str = "", duration: int = 0, request: Request = None):
    errors = []
    base = str(request.base_url).rstrip("/") if request else ""
    if base.startswith("http://") and "localhost" not in base and "127.0.0.1" not in base:
        base = "https://" + base[len("http://"):]

    # Step 1: Try YouTube Music Topic (filter="songs") -> yt-dlp / Piped
    vid = None
    matched_title = title
    matched_dur = duration
    try:
        q = f"{title} {artist}".strip()
        results = ytm.search(q, filter="songs", limit=6) or []
        t_norm = norm(title)
        a_tokens = [norm(x) for x in re.split(r"[,&]|feat\.?|ft\.", artist, flags=re.I) if len(norm(x)) >= 2]
        best = None
        best_score = -999
        for r in results:
            v = r.get("videoId")
            if not v:
                continue
            r_title = norm(r.get("title", ""))
            r_artists = norm(" ".join(a.get("name", "") for a in (r.get("artists") or [])))
            r_dur = int(r.get("duration_seconds") or parse_dur(r.get("duration")))
            sc = 0
            if r_title == t_norm:
                sc += 100
            elif t_norm in r_title or r_title in t_norm:
                sc += 65
            if any(tok in r_artists or tok in r_title for tok in a_tokens):
                sc += 60
            if duration > 0 and r_dur > 0:
                diff = abs(duration - r_dur)
                if diff <= 4:
                    sc += 65
                elif diff <= 10:
                    sc += 30
            if sc > best_score:
                best_score = sc
                best = (v, r.get("title", title), r_dur)
        if best:
            vid, matched_title, matched_dur = best
    except Exception as e:
        errors.append("ytm:" + str(e)[:80])

    if vid:
        found = try_ytdlp_video(vid) or try_piped_video(vid)
        if found:
            url, mime, qual = found
            key = "yt_" + vid
            STREAM_CACHE[key] = (url, mime, time.time() + 1200)
            return {
                "videoId": vid,
                "title": matched_title,
                "duration": matched_dur,
                "streamUrl": f"{base}/stream?k={key}",
                "quality": qual,
            }
        errors.append("yt_blocked_on_cloud_ip")

    # Step 2: SoundCloud Full Track Fallback (does NOT block Render cloud IPs!)
    sc_found = try_soundcloud_fallback(title, artist, duration)
    if sc_found:
        url, mime, sc_title, sc_dur = sc_found
        key = "sc_" + str(int(time.time() * 1000))
        STREAM_CACHE[key] = (url, mime, time.time() + 1200)
        return {
            "videoId": key,
            "title": sc_title,
            "duration": sc_dur,
            "streamUrl": f"{base}/stream?k={key}",
            "quality": "SoundCloud Full",
        }

    return JSONResponse(status_code=404, content={"error": "not_found", "details": errors})


@app.get("/stream")
async def stream_audio(k: str = "", v: str = "", request: Request = None):
    key = k or ("yt_" + v if v else "")
    cached = STREAM_CACHE.get(key)
    if not cached or cached[2] <= time.time():
        if v:
            found = try_ytdlp_video(v) or try_piped_video(v)
            if found:
                cached = (found[0], found[1], time.time() + 1200)
                STREAM_CACHE[key] = cached
    if not cached:
        raise HTTPException(status_code=404, detail="Stream expired or not found")

    audio_url, mime, _ = cached

    # If upstream is an HLS .m3u8 playlist (common on SoundCloud), pipe through ffmpeg into pure MP3!
    if ".m3u8" in audio_url or "hls" in audio_url.lower():
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-loglevel", "error",
            "-i", audio_url,
            "-vn", "-c:a", "libmp3lame", "-b:a", "192k", "-f", "mp3", "pipe:1",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        async def ffmpeg_iter():
            try:
                while True:
                    chunk = await proc.stdout.read(32768)
                    if not chunk:
                        break
                    yield chunk
            finally:
                try:
                    proc.kill()
                except Exception:
                    pass
                await proc.wait()
        return StreamingResponse(ffmpeg_iter(), media_type="audio/mpeg")

    headers = {"User-Agent": "Mozilla/5.0"}
    range_hdr = request.headers.get("range") if request else None
    if range_hdr:
        headers["Range"] = range_hdr

    client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)
    req = client.build_request("GET", audio_url, headers=headers)
    upstream = await client.send(req, stream=True)

    resp_headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": upstream.headers.get("content-type", mime),
    }
    for h in ("content-length", "content-range"):
        if h in upstream.headers:
            resp_headers[h.title()] = upstream.headers[h]

    async def body_iter():
        try:
            async for chunk in upstream.aiter_bytes(chunk_size=65536):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(body_iter(), status_code=upstream.status_code, headers=resp_headers)
