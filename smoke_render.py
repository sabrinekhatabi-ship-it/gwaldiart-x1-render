"""One-shot real FFmpeg render smoke test for isolated Railway staging.
No internet requests, no customer media, no billing, no Supabase writes.
"""
import subprocess
import tempfile
import uuid
from pathlib import Path

from app import Render, probe, run_ffmpeg


def run_smoke():
    with tempfile.TemporaryDirectory(prefix="gwaldiart-railway-smoke-") as location:
        root = Path(location)
        original = root / "source.mp4"
        subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
             "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=4",
             "-c:v", "libx264", "-preset", "ultrafast",
             "-pix_fmt", "yuv420p", str(original)],
            check=True, timeout=40,
        )
        request = Render(
            job_id=str(uuid.uuid4()), project_id=str(uuid.uuid4()),
            user_id=str(uuid.uuid4()),
            video=[
                {"url": "https://invalid.example/unused.mp4", "source_start_ms": 0,
                 "source_end_ms": 1200, "timeline_start_ms": 0, "timeline_end_ms": 1200},
                {"url": "https://invalid.example/unused.mp4", "source_start_ms": 2000,
                 "source_end_ms": 3200, "timeline_start_ms": 1200, "timeline_end_ms": 2400},
            ],
            audio=[], width=720, height=720, fps=24,
        )
        output = run_ffmpeg(request, root, [original, original], [])
        duration = probe(output)
        stream = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,width,height",
             "-of", "csv=p=0", str(output)],
            text=True, capture_output=True, check=True, timeout=20,
        ).stdout.strip()
        if stream != "h264,720,720" or abs(duration - 2.4) > 0.75 or output.stat().st_size < 1024:
            raise RuntimeError("Railway FFmpeg smoke test failed: invalid MP4 output")
        print(
            f"GWALDIART_RAILWAY_FFMPEG_SMOKE_OK clips=2 "
            f"source_files=1 duration_seconds={duration:.3f} "
            f"codec=h264 dimensions=720x720 bytes={output.stat().st_size}",
            flush=True,
        )


if __name__ == "__main__":
    run_smoke()
