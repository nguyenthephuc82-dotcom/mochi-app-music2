import re
import time
import unicodedata
from typing import Optional
import httpx
import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from ytmusicapi import YTMusic

app = FastAPI(title="MochiMusic Topic Audio Backend")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

ytm = YTMusic()
STREAM_CACHE = {}  # videoId -> (url, mime, expires_at)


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


def extract_audio_url(video_id: str):
    now = time.time()
    cached = STREAM_CACHE.get(video_id)
    if cached and cached[2] > now:
        return cached[0], cached[1]

    ydl_opts = {
        "format": "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best",
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "extractor_args": {
            "youtube": {
                "player_client": ["android_vr", "ios", "tv_embedded", "android"],
                "skip": ["hls", "dash"]
            }
        }
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(f"https://music.youtube.com/watch?v={video_id}", download=False)
        url = info.get("url")
        ext = info.get("ext") or "m4a"
        mime = "audio/mp4" if ext in ("m4a", "mp4") else ("audio/webm" if ext == "webm" else "audio/mpeg")
        if not url:
            raise HTTPException(status_code=404, detail="No audio stream found")
        STREAM_CACHE[video_id] = (url, mime, now + 1200)
        return url, mime


@app.get("/")
def health():
    return {"status": "ok", "service": "MochiMusic Topic Audio Backend"}


@app.get("/resolve")
def resolve_song(title: str, artist: str = "", duration: int = 0, request: Request = None):
    q = f"{title} {artist}".strip()
    results = ytm.search(q, filter="songs", limit=8) or []
    if not results:
        raise HTTPException(status_code=404, detail="No Topic song found")

    t_norm = norm(title)
    a_tokens = [norm(x) for x in re.split(r"[,&]|feat\.?|ft\.", artist, flags=re.I) if len(norm(x)) >= 2]

    best = None
    best_score = -999
    for r in results:
        vid = r.get("videoId")
        if not vid:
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
            if diff <= 3:
                sc += 65
            elif diff <= 8:
                sc += 35
            elif diff > 25:
                sc -= 50

        if sc > best_score:
            best_score = sc
            best = (vid, r.get("title", title), r_dur)

    if not best:
        raise HTTPException(status_code=404, detail="No matching Topic song")

    vid, matched_title, matched_dur = best
    # Pre-warm audio url cache
    extract_audio_url(vid)
    base = str(request.base_url).rstrip("/") if request else ""
    if base.startswith("http://") and "localhost" not in base and "127.0.0.1" not in base:
        base = "https://" + base[len("http://"):]
    return {
        "videoId": vid,
        "title": matched_title,
        "duration": matched_dur,
        "streamUrl": f"{base}/stream?v={vid}",
        "quality": "Topic Audio"
    }


@app.get("/stream")
async def stream_audio(v: str, request: Request):
    audio_url, mime = extract_audio_url(v)
    headers = {"User-Agent": "Mozilla/5.0"}
    range_hdr = request.headers.get("range")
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
