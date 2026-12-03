#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NL Audio Edit Studio — On-Demand Cloud Audio DSP Renderer for GitHub Actions.

Target Public Repository: noureddinelmobaraki-web/nl-audio-cdn
Placement: cloud_render/audio_cloud_runner.py

Used ONLY when audio files are too large/long for browser RAM (>30 MB, >15 min,
large video audio extraction >50 MB, or lossless FLAC / 24-bit / high-precision
pitch+tempo stretch). Runs native FFmpeg DSP filtergraph + live status.json updates.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


def _hf_token() -> str:
    return os.environ.get("HF_WRITE_TOKEN") or os.environ.get("HF_TOKEN") or ""


def _download_file(url: str, dest: Path, timeout: int = 240) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": "NL-AudioEdit-Cloud-Runner/1.0"}
    tok = _hf_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(url, headers=headers)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as out:
        shutil.copyfileobj(resp, out)
    tmp.replace(dest)
    return dest


def _upload_hf(local_path: Path, repo_id: str, path_in_repo: str, msg: str) -> str:
    from huggingface_hub import HfApi  # type: ignore

    tok = _hf_token()
    if not tok:
        raise RuntimeError("Missing HF_WRITE_TOKEN / HF_TOKEN")
    api = HfApi(token=tok)
    api.upload_file(
        path_or_fileobj=str(local_path),
        path_in_repo=path_in_repo.lstrip("/"),
        repo_id=repo_id,
        repo_type="dataset",
        commit_message=msg,
    )
    return f"https://huggingface.co/datasets/{repo_id}/resolve/main/{path_in_repo.lstrip('/')}"


def push_status(
    work_dir: Path,
    repo_id: str,
    job_id: str,
    state: str,
    progress: int = 0,
    stage: str = "",
    download_url: str = "",
    filename: str = "",
    size_mb: float = 0.0,
    error: str = "",
    run_id: str = "",
) -> None:
    eff_run_id = str(run_id or os.environ.get("GITHUB_RUN_ID") or "").strip()
    doc: Dict[str, Any] = {
        "job_id": job_id,
        "state": state,
        "progress": max(0, min(100, int(progress))),
        "stage": stage,
        "download_url": download_url,
        "filename": filename,
        "size_mb": round(float(size_mb), 2),
        "error": error,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if eff_run_id:
        doc["github_run_id"] = eff_run_id
    tmp = work_dir / "tmp" / f"status_{job_id}.json"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    if repo_id and _hf_token():
        _upload_hf(tmp, repo_id, f"cloud-renders/{job_id}/status.json", f"AudioEdit status {job_id}: {state}")


def _chain_atempo(ratio: float) -> List[str]:
    r = max(0.25, min(4.0, float(ratio)))
    parts: List[str] = []
    while r > 2.0:
        parts.append("atempo=2.0")
        r /= 2.0
    while r < 0.5:
        parts.append("atempo=0.5")
        r /= 0.5
    if abs(r - 1.0) > 0.005:
        parts.append(f"atempo={r:.4f}")
    return parts


def render_audio_job(job_url: str, job_id: str, work_dir: Path, hf_repo: str, run_id: str) -> None:
    job_file = work_dir / "jobs" / f"{job_id}.json"
    _download_file(job_url, job_file)
    job = json.loads(job_file.read_text(encoding="utf-8"))

    in_url = str(job.get("input_url") or "").strip()
    in_name = str(job.get("input_name") or "audio.wav").strip()
    dsp = dict(job.get("dsp") or {})
    exp = dict(job.get("export") or {})

    push_status(work_dir, hf_repo, job_id, state="rendering", progress=15, stage="تنزيل الملف الصوتي المصدر...", run_id=run_id)
    in_path = work_dir / "inputs" / f"{job_id}_{Path(in_name).name}"
    _download_file(in_url, in_path)

    sr = int(exp.get("sampleRate") or 48000)
    ch = 1 if str(exp.get("channels") or "stereo").lower() == "mono" else 2
    fmt = str(exp.get("format") or "mp3").lower().strip()
    bitrate = f"{int(exp.get('bitrateKbps') or 320)}k"

    af: List[str] = []
    # Trim
    t_start = dsp.get("trimStartSec")
    t_end = dsp.get("trimEndSec")
    if (t_start is not None and float(t_start) > 0) or (t_end is not None and float(t_end) > 0):
        s0 = max(0.0, float(t_start or 0.0))
        if t_end is not None and float(t_end) > s0:
            af.append(f"atrim=start={s0:.3f}:end={float(t_end):.3f},asetpts=PTS-STARTPTS")
        else:
            af.append(f"atrim=start={s0:.3f},asetpts=PTS-STARTPTS")

    if dsp.get("reverse"):
        af.append("areverse")

    # Pitch & Speed
    speed = float(dsp.get("speed") or 1.0)
    preserve_pitch = bool(dsp.get("preservePitch", True))
    semitones = float(dsp.get("semitones") or 0.0) + float(dsp.get("cents") or 0.0) / 100.0 + float(dsp.get("octave") or 0.0) * 12.0
    pitch_ratio = math.pow(2.0, semitones / 12.0)

    if not preserve_pitch and abs(speed - 1.0) > 0.005:
        af.append(f"asetrate={int(round(sr * speed))},aresample={sr}")
    else:
        if abs(pitch_ratio - 1.0) > 0.003:
            af.append(f"asetrate={int(round(sr * pitch_ratio))},aresample={sr}")
            af.extend(_chain_atempo(speed / pitch_ratio))
        elif abs(speed - 1.0) > 0.005:
            af.extend(_chain_atempo(speed))

    # High-pass / Low-pass cleanup
    hpf = float(dsp.get("highPassHz") or 0.0)
    if hpf >= 20.0:
        af.append(f"highpass=f={hpf:.1f}")
    lpf = float(dsp.get("lowPassHz") or 0.0)
    if 1000.0 <= lpf <= 20000.0:
        af.append(f"lowpass=f={lpf:.1f}")

    # 10-band EQ
    eq_bands = dsp.get("eqBands") or []
    eq_freqs = [32, 64, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]
    for freq, gain in zip(eq_freqs, eq_bands):
        g = float(gain or 0.0)
        if abs(g) >= 0.2:
            af.append(f"equalizer=f={freq}:width_type=o:width=1.0:g={g:.1f}")

    # Delay / Echo
    delay = dsp.get("delay") or {}
    if delay.get("enabled"):
        ms = max(20, min(1500, int(delay.get("timeMs") or 280)))
        wet = max(0.05, min(0.85, float(delay.get("mix") or 0.25)))
        af.append(f"aecho=0.8:0.88:{ms}:{wet:.2f}")

    # Compressor
    comp = dsp.get("compressor") or {}
    if comp.get("enabled"):
        th = max(-60.0, min(-1.0, float(comp.get("thresholdDb") or -18.0)))
        rat = max(1.0, min(20.0, float(comp.get("ratio") or 4.0)))
        af.append(f"acompressor=threshold={th}dB:ratio={rat:.1f}:attack=10:release=120")

    # Fades
    fin = max(0.0, float(dsp.get("fadeInSec") or 0.0))
    if fin > 0.02:
        af.append(f"afade=t=in:st=0:d={fin:.3f}")

    # Normalization
    norm_mode = str(dsp.get("normalizeMode") or "").lower()
    if norm_mode == "lufs":
        af.append("loudnorm=I=-14:TP=-1.0:LRA=11")
    elif norm_mode == "peak":
        af.append("alimiter=limit=0.95")

    ext_map = {"wav_24": "wav", "webm_opus": "webm"}
    out_ext = ext_map.get(fmt, fmt)
    stem = Path(in_name).stem or job_id
    out_path = work_dir / "outputs" / f"{stem}_studio.{out_ext}"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(in_path), "-vn"]
    if af:
        cmd.extend(["-af", ",".join(af)])
    cmd.extend(["-ar", str(sr), "-ac", str(ch)])

    if fmt == "mp3":
        cmd.extend(["-c:a", "libmp3lame", "-b:a", bitrate])
    elif fmt == "wav":
        cmd.extend(["-c:a", "pcm_s16le"])
    elif fmt == "wav_24":
        cmd.extend(["-c:a", "pcm_s24le"])
    elif fmt == "flac":
        cmd.extend(["-c:a", "flac"])
    elif fmt == "m4a":
        cmd.extend(["-c:a", "aac", "-b:a", bitrate, "-movflags", "+faststart"])
    elif fmt in ("ogg", "opus", "webm_opus"):
        cmd.extend(["-c:a", "libopus", "-ar", "48000", "-b:a", bitrate])
    else:
        cmd.extend(["-c:a", "libmp3lame", "-b:a", bitrate])

    cmd.append(str(out_path))
    push_status(work_dir, hf_repo, job_id, state="rendering", progress=55, stage="معالجة الصوت والتأثيرات بدقة الاستوديو...", run_id=run_id)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if res.returncode != 0 or not out_path.is_file():
        raise RuntimeError(f"Audio FFmpeg failed: {res.stderr[-600:]}")

    size_mb = round(out_path.stat().st_size / (1024 * 1024), 2)
    push_status(work_dir, hf_repo, job_id, state="rendering", progress=92, stage="رفع الملف الصوتي النهائي...", size_mb=size_mb, run_id=run_id)
    dl_url = _upload_hf(out_path, hf_repo, f"cloud-renders/{job_id}/{out_path.name}", f"AudioEdit output {job_id}")
    push_status(
        work_dir, hf_repo, job_id,
        state="completed", progress=100, stage="الملف الصوتي جاهز للاستماع والتنزيل",
        download_url=dl_url, filename=out_path.name, size_mb=size_mb, run_id=run_id,
    )
    print(f"[done] {out_path.name} ({size_mb} MB) -> {dl_url}")


def main() -> int:
    ap = argparse.ArgumentParser(description="NL Audio Edit Cloud Renderer")
    ap.add_argument("--work-dir", default=".render_work")
    ap.add_argument("--hf-repo", default=os.environ.get("NL_HF_RENDERS_REPO", "Nordinegb/nl-studio-assets"))
    ap.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    ap.add_argument("--job-id", required=True)
    ap.add_argument("--job-url", default="")
    ap.add_argument("--mark-failed", default="")
    args = ap.parse_args()

    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    if args.mark_failed:
        push_status(work_dir, args.hf_repo, args.job_id, state="failed", error=args.mark_failed, run_id=args.run_id)
        return 0
    if not args.job_url:
        raise SystemExit("--job-url is required")
    render_audio_job(args.job_url, args.job_id, work_dir, args.hf_repo, args.run_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())