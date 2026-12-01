"""GwaldiArt X1 private FFmpeg rendering worker. No billing logic."""
import asyncio
import hmac
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit, unquote

import httpx
from fastapi import FastAPI, Header, HTTPException, Depends
from pydantic import BaseModel, ConfigDict, Field, model_validator

app = FastAPI(title="GwaldiArt X1 Render Engine", docs_url=None, redoc_url=None, openapi_url=None)
ROOT = Path("/tmp/x1-render")
MAX_FILE_BYTES = 300 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
RUN_TIMEOUT = 3600
JOBS = {}
LOCK = asyncio.Lock()


def uuid_valid(s):
    try:
        return str(uuid.UUID(str(s))) == str(s).lower()
    except (ValueError, TypeError):
        return False


def auth(x_worker_key: str | None = Header(default=None)):
    secret = os.environ.get("WORKER_API_KEY", "")
    if len(secret) < 32 or not x_worker_key or not hmac.compare_digest(secret, x_worker_key):
        raise HTTPException(401, "Unauthorized")


class Video(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    source_start_ms: int = Field(ge=0)
    source_end_ms: int = Field(gt=0, le=3600000)
    timeline_start_ms: int = Field(ge=0)
    timeline_end_ms: int = Field(gt=0)

    @model_validator(mode="after")
    def timing(self):
        length = self.source_end_ms - self.source_start_ms
        if length < 1 or length > 10000 or self.timeline_end_ms - self.timeline_start_ms != length:
            raise ValueError("Invalid video time range")
        return self


class Audio(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    source_start_ms: int = Field(ge=0)
    timeline_start_ms: int = Field(ge=0)
    timeline_end_ms: int = Field(gt=0)
    gain_db: float = Field(ge=-60, le=0)
    fade_in_ms: int = Field(ge=0)
    fade_out_ms: int = Field(ge=0)
    role: str = Field(pattern="^(music|dialogue|effect)$")

    @model_validator(mode="after")
    def timing(self):
        length = self.timeline_end_ms - self.timeline_start_ms
        if length < 1 or self.fade_in_ms + self.fade_out_ms > length:
            raise ValueError("Invalid audio time range")
        return self


class Render(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str
    project_id: str
    user_id: str
    video: list[Video] = Field(min_length=2, max_length=180)
    audio: list[Audio] = Field(default_factory=list, max_length=60)
    width: int
    height: int
    fps: int = 24

    @model_validator(mode="after")
    def validate_all(self):
        if not all(uuid_valid(x) for x in [self.job_id, self.project_id, self.user_id]):
            raise ValueError("Invalid UUID")
        if (self.width, self.height) not in {(1280, 720), (720, 1280), (720, 720), (1920, 1080), (1080, 1920), (1080, 1080)} or self.fps != 24:
            raise ValueError("Unsupported output profile")
        cursor = 0
        for v in self.video:
            if v.timeline_start_ms != cursor:
                raise ValueError("Video timeline is not contiguous")
            cursor = v.timeline_end_ms
        if cursor < 1000 or cursor > 1800000:
            raise ValueError("Output duration outside allowed range")
        for a in self.audio:
            if a.timeline_end_ms > cursor:
                raise ValueError("Audio track exceeds video timeline")
        return self


def validate_url(raw: str, user_id: str | None = None, project_id: str | None = None):
    try:
        u = urlsplit(raw)
        hosts = [h.strip().lower() for h in os.environ.get("INPUT_HOST_ALLOWLIST", "").split(",") if h.strip()]
        if u.scheme != "https" or not u.hostname or u.hostname.lower() not in hosts or u.port not in (None, 443) or u.username or u.password or u.fragment:
            raise ValueError("Media origin is not allowed")
        # Only short-lived signed links to the exact customer's project in our private media bucket.
        # Reject public object URLs, query-free paths, encoded traversal and alien projects.
        prefix = "/storage/v1/object/sign/gwa-customer-media/"
        path = unquote(u.path)
        if not path.startswith(prefix) or u.query == "" or ".." in path.split("/") or "\\" in path:
            raise ValueError("Expected a private signed media URL")
        if user_id is not None and project_id is not None:
            if not path.startswith(prefix + user_id + "/" + project_id + "/"):
                raise ValueError("Media URL belongs to another project")
        return u.hostname
    except (ValueError, AttributeError):
        raise ValueError("Invalid or disallowed media URL")


def verify_public_dns(host):
    """Reject disallowed DNS destinations; re-check on every request."""
    addrs = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    if not addrs or any(not ipaddress.ip_address(item[4][0]).is_global for item in addrs):
        raise ValueError("Unsafe media origin")


def probe(path: Path):
    p = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)], capture_output=True, timeout=30, text=True)
    if p.returncode:
        raise ValueError("Media probing failed")
    try:
        d = float(json.loads(p.stdout)["format"]["duration"])
    except (ValueError, KeyError, TypeError):
        raise ValueError("Missing media duration")
    if not 0 < d <= 14400:
        raise ValueError("Media duration outside allowed range")
    return d


async def download(client, url, dest, user_id, project_id):
    host = validate_url(url, user_id, project_id)
    verify_public_dns(host)
    size = 0
    # Trust only operator-configured HTTPS hostnames and refuse redirects.
    # httpx does not pin DNS across resolutions; allowlist must contain only trusted managed origins.
    async with client.stream("GET", url, follow_redirects=False) as r:
        if r.status_code != 200:
            raise ValueError("Private source unavailable")
        with dest.open("wb") as f:
            async for chunk in r.aiter_bytes(65536):
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise ValueError("Media file size limit exceeded")
                f.write(chunk)
    if not size:
        raise ValueError("Empty media source")
    return size


def command(argv, timeout=RUN_TIMEOUT):
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout)
        if p.returncode:
            raise ValueError("FFmpeg processing failed")
    except subprocess.TimeoutExpired:
        raise ValueError("FFmpeg exceeded processing time limit")


def run_ffmpeg(req: Render, directory: Path, video_files, audio_files):
    segments = []
    for i, (v, source) in enumerate(zip(req.video, video_files)):
        target = directory / f"clip-{i:03d}.mp4"
        command(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-ss", str(v.source_start_ms / 1000), "-i", str(source), "-t", str((v.source_end_ms-v.source_start_ms)/1000), "-vf", f"fps=24,scale={req.width}:{req.height}:force_original_aspect_ratio=decrease,pad={req.width}:{req.height}:(ow-iw)/2:(oh-ih)/2,setsar=1", "-an", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-r", "24", "-movflags", "+faststart", str(target)])
        segments.append(target)
    concat_txt = directory / "concat.txt"
    concat_txt.write_text("".join("file '" + str(p) + "'\n" for p in segments))
    silent = directory / "silent.mp4"
    command(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(silent)])
    output = directory / "finished.mp4"
    duration = req.video[-1].timeline_end_ms/1000
    if not audio_files:
        command(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(silent), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", str(duration), "-c:v", "copy", "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(output)])
        return output
    argv = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(silent)]
    for source in audio_files:
        argv += ["-i", str(source)]
    filters = []
    for i, a in enumerate(req.audio):
        d = (a.timeline_end_ms-a.timeline_start_ms)/1000
        chain = f"[{i+1}:a]atrim=start={a.source_start_ms/1000}:duration={d},asetpts=PTS-STARTPTS,aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,volume={a.gain_db}dB"
        if a.fade_in_ms:
            chain += f",afade=t=in:st=0:d={a.fade_in_ms/1000}"
        if a.fade_out_ms:
            chain += f",afade=t=out:st={(a.fade_out_ms and (a.timeline_end_ms-a.timeline_start_ms-a.fade_out_ms))/1000}:d={a.fade_out_ms/1000}"
        chain += f",adelay={a.timeline_start_ms}|{a.timeline_start_ms}[a{i}]"
        filters.append(chain)
    filters.append("".join(f"[a{i}]" for i in range(len(req.audio))) + f"amix=inputs={len(req.audio)}:duration=longest:normalize=0,alimiter=limit=0.95[mix]")
    argv += ["-filter_complex", ";".join(filters), "-map", "0:v:0", "-map", "[mix]", "-c:v", "copy", "-c:a", "aac", "-ar", "48000", "-t", str(duration), "-movflags", "+faststart", str(output)]
    command(argv)
    return output


async def upload_private(req: Render, output: Path, transport=None):
    """Stream a verified MP4 to private Storage; never buffer a film in RAM."""
    root = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    expected_root = "https://" + os.environ.get("INPUT_HOST_ALLOWLIST", "").strip().lower()
    if not key or len(key) < 32 or root != expected_root or "," in expected_root:
        raise ValueError("Private output destination not configured or not allowlisted")
    if not output.is_file():
        raise ValueError("Rendered output not found")
    size = output.stat().st_size
    if size < 1024 or size > MAX_FILE_BYTES:
        raise ValueError("Rendered output outside permitted size")
    # Probe the actual result instead of trusting a provider-returned extension.
    result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "default=noprint_wrappers=1:nokey=1", str(output)], capture_output=True, timeout=30, text=True)
    if result.returncode or result.stdout.strip() != "h264":
        raise ValueError("Rendered output failed MP4 video validation")
    bucket = "gwa-customer-media"
    storage_path = f"{req.user_id}/{req.project_id}/montage-{req.job_id}.mp4"
    endpoint = f"{root}/storage/v1/object/{bucket}/{storage_path}"

    async def chunks():
        with output.open("rb") as stream:
            while True:
                piece = await asyncio.to_thread(stream.read, 65536)
                if not piece:
                    return
                yield piece

    opts = {"timeout": httpx.Timeout(300, connect=10), "follow_redirects": False}
    if transport is not None:
        opts["transport"] = transport
    async with httpx.AsyncClient(**opts) as client:
        async with client.stream("POST", endpoint, headers={"Authorization": "Bearer " + key, "apikey": key, "Content-Type": "video/mp4", "Content-Length": str(size), "x-upsert": "false"}, content=chunks()) as r:
            if r.status_code not in (200, 201):
                raise ValueError("Private output upload failed; reconciliation required")
    return {"bucket": bucket, "path": storage_path, "size_bytes": size}


async def process(req: Render):
    try:
        with tempfile.TemporaryDirectory(prefix="x1-render-", dir=str(ROOT)) as scratch:
            directory = Path(scratch)
            async with httpx.AsyncClient(timeout=httpx.Timeout(90, connect=15), follow_redirects=False) as client:
                sources = []
                budget = 0
                for i, item in enumerate([*req.video, *req.audio]):
                    path = directory / f"input-{i:03d}.bin"
                    budget += await download(client, item.url, path, req.user_id, req.project_id)
                    if budget > MAX_TOTAL_BYTES:
                        raise ValueError("Aggregate input size limit exceeded")
                    d = await asyncio.to_thread(probe, path)
                    end_ms = item.source_end_ms if isinstance(item, Video) else item.source_start_ms + item.timeline_end_ms-item.timeline_start_ms
                    if round(d * 1000) + 200 < end_ms:
                        raise ValueError("Media source shorter than requested trim")
                    sources.append(path)
            output = await asyncio.to_thread(run_ffmpeg, req, directory, sources[:len(req.video)], sources[len(req.video):])
            # A successful ffmpeg exit alone cannot certify a complete playable output.
            # Reject truncated/malformed renders before writing to private Storage.
            verified_seconds = await asyncio.to_thread(probe, output)
            target_seconds = req.video[-1].timeline_end_ms / 1000
            if abs(verified_seconds - target_seconds) > 0.75:
                raise ValueError("Rendered MP4 duration differs from approved timeline")
            info = await upload_private(req, output)
        JOBS[req.job_id] = {"status":"completed", "result":info, "updated_at":time.time()}
    except Exception as e:
        JOBS[req.job_id] = {"status":"failed", "error":str(e) if isinstance(e, ValueError) else "Rendering operation failed", "updated_at":time.time()}
    finally:
        LOCK.release()


@app.get("/healthz")
async def health():
    p = await asyncio.to_thread(subprocess.run,["ffmpeg", "-version"], capture_output=True, text=True, timeout=10)
    return {"ok":p.returncode == 0, "ffmpeg":p.stdout.splitlines()[0] if p.returncode==0 else "unavailable", "execution_enabled":os.environ.get("RENDER_EXECUTION_ENABLED", "false").lower()=="true"}


@app.post("/v1/validate", dependencies=[Depends(auth)])
async def validate(request: Render):
    for item in [*request.video, *request.audio]:
        validate_url(item.url, request.user_id, request.project_id)
    return {"valid": True, "video_clips":len(request.video), "audio_tracks":len(request.audio), "duration_ms":request.video[-1].timeline_end_ms, "provider_called":False, "execution_enabled":False}


@app.post("/v1/render", dependencies=[Depends(auth)])
async def render(request: Render):
    if os.environ.get("RENDER_EXECUTION_ENABLED", "false").lower() != "true":
        raise HTTPException(403, "Rendering disabled")
    if not os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or not os.environ.get("SUPABASE_URL"):
        raise HTTPException(503, "Private delivery not configured")
    for item in [*request.video, *request.audio]:
        validate_url(item.url, request.user_id, request.project_id)
    if request.job_id in JOBS:
        raise HTTPException(409, "Job already exists in worker")
    if LOCK.locked():
        raise HTTPException(429, "Render worker busy")
    await LOCK.acquire()
    JOBS[request.job_id]={"status":"processing", "updated_at":time.time()}
    asyncio.create_task(process(request))
    return {"status":"processing", "job_id":request.job_id, "billed":False}


@app.get("/v1/jobs/{job_id}", dependencies=[Depends(auth)])
async def job(job_id: str):
    if not uuid_valid(job_id):
        raise HTTPException(400, "Invalid job reference")
    if job_id not in JOBS:
        raise HTTPException(404, "Job not found; check recovery after restart")
    return JOBS[job_id]
