"""Real FFmpeg integration tests for the original Railway worker."""
import subprocess
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import Render, auth, probe, run_ffmpeg, validate_url


def make_sample(output: Path):
    subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:duration=4",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(output)],
        check=True, timeout=30,
    )


def test_two_trims_one_original_mp4_produce_playable_video(tmp_path):
    source = tmp_path / "source.mp4"
    make_sample(source)
    identity = str(uuid.uuid4())
    request = Render(
        job_id=str(uuid.uuid4()), project_id=str(uuid.uuid4()), user_id=identity,
        video=[
            dict(url="https://example.test/signed.mp4", source_start_ms=0, source_end_ms=1200,
                 timeline_start_ms=0, timeline_end_ms=1200),
            dict(url="https://example.test/signed.mp4", source_start_ms=2000, source_end_ms=3200,
                 timeline_start_ms=1200, timeline_end_ms=2400),
        ],
        audio=[], width=720, height=720, fps=24,
    )
    output = run_ffmpeg(request, tmp_path, [source, source], [])
    assert output.exists() and output.stat().st_size > 1024
    assert abs(probe(output) - 2.4) < 0.75
    details = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=codec_name,width,height", "-of", "csv=p=0", str(output)],
        text=True, capture_output=True, check=True, timeout=15,
    ).stdout.strip()
    assert details == "h264,720,720"


def test_reject_private_or_cross_project_urls(monkeypatch):
    monkeypatch.setenv("INPUT_HOST_ALLOWLIST", "example.test")
    with pytest.raises(ValueError):
        validate_url("https://127.0.0.1/private.mp4")
    with pytest.raises(ValueError):
        validate_url("https://example.test/public/movie.mp4")
    with pytest.raises(ValueError):
        validate_url("https://example.test/storage/v1/object/sign/gwa-customer-media/other/project/file.mp4?token=x", "owner", "project")
    assert validate_url(
        "https://example.test/storage/v1/object/sign/gwa-customer-media/owner/project/file.mp4?token=x",
        "owner", "project"
    ) == "example.test"


def test_worker_requires_secret(monkeypatch):
    monkeypatch.setenv("WORKER_API_KEY", "secret-" + "a" * 40)
    with pytest.raises(HTTPException) as e:
        auth("incorrect")
    assert e.value.status_code == 401


def test_staging_preview_disabled_by_default(monkeypatch):
    from fastapi.testclient import TestClient
    from app import app
    monkeypatch.delenv("STAGING_PREVIEW_ENABLED", raising=False)
    request={
        "project_id": str(uuid.uuid4()), "asset_id":str(uuid.uuid4()),
        "signed_url":"https://example.test/storage/v1/object/sign/gwa-customer-media/u/p/f.mp4?token=x",
        "clips":[{"start_ms":0,"end_ms":1100},{"start_ms":1200,"end_ms":2400}]
    }
    response=TestClient(app).post("/v1/preview-mp4",json=request,
                                  headers={"Origin":"https://gwaldiart.stylo.news"})
    assert response.status_code==403


def test_staging_preview_requires_bearer_and_exact_origin(monkeypatch):
    from fastapi.testclient import TestClient
    from app import app
    monkeypatch.setenv("STAGING_PREVIEW_ENABLED","true")
    request={
        "project_id": str(uuid.uuid4()), "asset_id":str(uuid.uuid4()),
        "signed_url":"https://example.test/storage/v1/object/sign/gwa-customer-media/u/p/f.mp4?token=x",
        "clips":[{"start_ms":0,"end_ms":1100},{"start_ms":1200,"end_ms":2400}]
    }
    client=TestClient(app)
    response=client.post("/v1/preview-mp4",json=request,
                         headers={"Origin":"https://gwaldiart.stylo.news"})
    assert response.status_code==401
    denied=client.post("/v1/preview-mp4",json=request,
                       headers={"Origin":"https://untrusted.invalid", "Authorization":"Bearer invalid"})
    assert denied.status_code==403


def test_staging_preview_rejects_invalid_or_too_long_clips():
    from app import DemoPreview
    from pydantic import ValidationError
    base={"project_id":str(uuid.uuid4()),"asset_id":str(uuid.uuid4()),
          "signed_url":"https://example.test/private.mp4"}
    with pytest.raises(ValidationError):
        DemoPreview(**base,clips=[{"start_ms":0,"end_ms":3000},{"start_ms":3000,"end_ms":6000}])
    with pytest.raises(ValidationError):
        DemoPreview(**base,clips=[{"start_ms":1000,"end_ms":900}]*2)
