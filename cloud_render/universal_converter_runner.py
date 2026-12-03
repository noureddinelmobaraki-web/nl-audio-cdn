#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NL Universal Cloud Converter + Admin Pre-Warm Standby Runner for GitHub Actions.

Target Public Repository: noureddinelmobaraki-web/nl-audio-cdn
Placement: cloud_render/universal_converter_runner.py

Capabilities:
  1) Direct Cloud Conversion (`--convert`):
     - Heavy / large Video & Audio transcoding via native FFmpeg (MP4 H.264/HEVC, WebM VP8/VP9,
       MKV, MOV, AVI, FLV, TS, 3GP, GIF, Animated WebP, MP3, WAV, FLAC, M4A, AAC, OPUS, M4R, AC3)
     - Office Documents (`DOCX`, `PPTX`, `XLSX`, `ODT`, `RTF` -> `PDF`) via headless LibreOffice
     - Exotic Images (`TIFF`, `PSD`, `BMP`, `PNG`, `JPG`, `WEBP`, `AVIF`, `ICO`) via Pillow / FFmpeg
     - Live progress reporting into `cloud-renders/conv_<jobId>/status.json` on Hugging Face
  2) Admin-Only Pre-Warm Standby Mode (`--standby`):
     - Boots environment & syncs cached studio assets once, publishes `state: "ready"` to
       `cloud-renders/warm/<warmId>/slot.json`, then polls for `assigned_job.json` every 3s
       (max 10 minutes idle).
     - On job arrival, executes immediately (<3s latency!) for EITHER a Converter job OR an
       Editorial Studio (`/sub`) render job!
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional


OFFICE_INPUT_EXTS = {".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".odt", ".ods", ".odp", ".rtf"}
IMAGE_TARGET_EXTS = {"png", "jpg", "jpeg", "webp", "avif", "bmp", "tiff", "gif", "ico"}
AUDIO_TARGET_EXTS = {"mp3", "wav", "wav_24", "m4a", "aac", "ogg", "opus", "flac", "aiff", "m4r", "ac3", "webm_audio"}
VIDEO_TARGET_EXTS = {"mp4", "mp4_whatsapp", "webm", "webm_vp9", "mov", "mkv", "avi", "flv", "mpeg", "3gp", "ts", "ogv", "gif", "webp_anim"}


def _hf_token() -> str:
    return os.environ.get("HF_WRITE_TOKEN") or os.environ.get("HF_TOKEN") or ""


def _download_file(url: str, dest: Path, timeout: int = 240) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": "NL-Universal-Cloud-Converter/1.0"}
    tok = _hf_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    req = urllib.request.Request(url, headers=headers)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as out:
        shutil.copyfileobj(resp, out)
    tmp.replace(dest)
    return dest


def _fetch_json_optional(url: str, timeout: int = 12) -> Optional[Dict[str, Any]]:
    headers = {"User-Agent": "NL-Universal-Cloud-Converter/1.0", "Cache-Control": "no-cache"}
    tok = _hf_token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    sep = "&" if "?" in url else "?"
    req = urllib.request.Request(f"{url}{sep}t={int(time.time() * 1000)}", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
    except Exception:
        return None


def _upload_hf(local_path: Path, repo_id: str, path_in_repo: str, msg: str = "Cloud converter update") -> str:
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


def _push_json(work_dir: Path, repo_id: str, repo_path: str, payload: Dict[str, Any], msg: str) -> None:
    tmp = work_dir / "tmp" / f"push_{int(time.time() * 1000)}.json"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if repo_id and _hf_token():
        _upload_hf(tmp, repo_id, repo_path, msg=msg)


def push_conv_status(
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
    extra: Optional[Dict[str, Any]] = None,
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
    if extra:
        doc.update(extra)
    _push_json(work_dir, repo_id, f"cloud-renders/{job_id}/status.json", doc, f"Converter status {job_id}: {state}")


def probe_duration(path: Path) -> float:
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, text=True, timeout=25,
        )
        val = float((res.stdout or "").strip() or 0.0)
        return val if val > 0 else 0.0
    except Exception:
        return 0.0


def _parse_hhmmss(txt: str) -> float:
    m = re.search(r"(\d+):(\d+):(\d+(?:\.\d+)?)", txt)
    if not m:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def run_ffmpeg_with_progress(
    cmd: List[str],
    total_dur: float,
    work_dir: Path,
    repo_id: str,
    job_id: str,
    run_id: str,
) -> None:
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="ignore")
    last_push = 0.0
    last_pct = 20
    tail: List[str] = []
    assert proc.stderr is not None
    for line in proc.stderr:
        tail.append(line.strip())
        if len(tail) > 40:
            tail.pop(0)
        if "time=" in line and total_dur > 0:
            t_cur = _parse_hhmmss(line)
            pct = int(round(20 + min(1.0, max(0.0, t_cur / total_dur)) * 70))
            now = time.time()
            if pct > last_pct and ((now - last_push) >= 6.0 or (pct - last_pct) >= 12):
                last_push = now
                last_pct = pct
                spd_m = re.search(r"speed=\s*([0-9.]+x)", line)
                fps_m = re.search(r"fps=\s*([0-9.]+)", line)
                push_conv_status(
                    work_dir, repo_id, job_id,
                    state="converting", progress=pct,
                    stage="جارٍ التحويل السحابي بالمحرك الاحترافي...",
                    run_id=run_id,
                    extra={
                        "processed_sec": round(t_cur, 1),
                        "total_dur_sec": round(total_dur, 1),
                        "speed": spd_m.group(1) if spd_m else None,
                        "fps": float(fps_m.group(1)) if fps_m else None,
                    },
                )
    rc = proc.wait(timeout=3600)
    if rc != 0:
        raise RuntimeError(f"FFmpeg conversion failed (rc={rc}): {' | '.join(tail[-6:])}")


def build_ffmpeg_command(in_path: Path, out_path: Path, target: str, opts: Dict[str, Any]) -> List[str]:
    t = target.lower().strip()
    cmd = ["ffmpeg", "-y", "-hide_banner", "-fflags", "+genpts", "-i", str(in_path)]

    # Trim
    if opts.get("trimStartSec") is not None and float(opts["trimStartSec"]) > 0:
        cmd.extend(["-ss", str(float(opts["trimStartSec"]))])
    if opts.get("trimEndSec") is not None and float(opts["trimEndSec"]) > 0:
        cmd.extend(["-to", str(float(opts["trimEndSec"]))])

    if opts.get("stripMetadata"):
        cmd.extend(["-map_metadata", "-1"])

    if t in AUDIO_TARGET_EXTS:
        cmd.extend(["-vn"])
        af: List[str] = []
        speed = float(opts.get("speed") or 1.0)
        if abs(speed - 1.0) > 0.01:
            af.append(f"atempo={max(0.5, min(2.0, speed)):.3f}")
        gain_db = float(opts.get("volumeGainDb") or 0.0)
        if abs(gain_db) > 0.1:
            af.append(f"volume={gain_db:.1f}dB")
        if opts.get("normalizeLoudness"):
            af.append("loudnorm=I=-14:TP=-1.5:LRA=11")
        if af:
            cmd.extend(["-af", ",".join(af)])
        sr = opts.get("sampleRate")
        if sr and str(sr) != "original":
            cmd.extend(["-ar", str(int(sr))])
        ch = str(opts.get("channels") or "original").lower()
        if ch == "mono":
            cmd.extend(["-ac", "1"])
        elif ch == "stereo":
            cmd.extend(["-ac", "2"])
        br = f"{int(opts.get('bitrateKbps') or 192)}k"
        if t == "mp3":
            cmd.extend(["-c:a", "libmp3lame", "-b:a", br])
        elif t == "wav":
            cmd.extend(["-c:a", "pcm_s16le"])
        elif t == "wav_24":
            cmd.extend(["-c:a", "pcm_s24le"])
        elif t == "flac":
            cmd.extend(["-c:a", "flac"])
        elif t in ("m4a", "aac", "m4r"):
            cmd.extend(["-c:a", "aac", "-b:a", br])
        elif t in ("opus", "webm_audio"):
            cmd.extend(["-c:a", "libopus", "-ar", "48000", "-ac", "2", "-b:a", br])
        elif t == "ogg":
            cmd.extend(["-c:a", "libvorbis", "-b:a", br])
        elif t == "aiff":
            cmd.extend(["-c:a", "pcm_s16be"])
        elif t == "ac3":
            cmd.extend(["-c:a", "ac3", "-b:a", br])
        cmd.append(str(out_path))
        return cmd

    # Video targets
    mute = bool(opts.get("mute"))
    cmd.extend(["-map", "0:v:0", "-sn", "-dn"])
    if mute:
        cmd.append("-an")
    else:
        cmd.extend(["-map", "0:a:0?"])

    reencode_mode = str(opts.get("reencodeMode") or "auto").lower()
    if reencode_mode == "fast_remux" and t in ("mp4", "mov", "mkv", "ts"):
        cmd.extend(["-c", "copy", "-movflags", "+faststart", str(out_path)])
        return cmd

    vf: List[str] = []
    res = str(opts.get("resolution") or "original").lower()
    res_h = {"2160p": 2160, "1440p": 1440, "1080p": 1080, "720p": 720, "480p": 480, "360p": 360}.get(res)
    if t == "mp4_whatsapp" and not res_h:
        res_h = 720
    if res_h:
        vf.append(f"scale=-2:{res_h}:force_original_aspect_ratio=decrease")
    vf.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
    vf.append("setsar=1")

    fps = opts.get("fps")
    if fps and str(fps) != "original":
        vf.append(f"fps={int(float(fps))}")
        cmd.extend(["-fps_mode", "cfr"])

    rot = int(opts.get("rotate") or 0)
    if rot == 90:
        vf.append("transpose=1")
    elif rot == 180:
        vf.append("hflip,vflip")
    elif rot == 270:
        vf.append("transpose=2")
    if opts.get("flipH"):
        vf.append("hflip")
    if opts.get("flipV"):
        vf.append("vflip")

    if t not in ("gif", "webp_anim"):
        vf.append("format=yuv420p")
    cmd.extend(["-vf", ",".join(vf)])

    q_crf = {"lossless_near": "18", "high": "20", "balanced": "23", "compact": "28", "tiny": "33"}.get(
        str(opts.get("quality") or "balanced").lower(), "23"
    )
    a_br = f"{int(opts.get('audioBitrateKbps') or 192)}k"

    if t in ("mp4", "mp4_whatsapp", "mov", "mkv", "flv", "ts"):
        cmd.extend(["-c:v", "libx264", "-preset", "medium", "-crf", q_crf, "-pix_fmt", "yuv420p", "-max_muxing_queue_size", "1024"])
        if not mute:
            cmd.extend(["-c:a", "aac", "-b:a", a_br, "-ar", "48000"])
        if t in ("mp4", "mp4_whatsapp", "mov"):
            cmd.extend(["-movflags", "+faststart"])
    elif t in ("webm", "webm_vp9"):
        vcodec = "libvpx-vp9" if t == "webm_vp9" else "libvpx"
        cmd.extend(["-c:v", vcodec, "-crf", q_crf, "-b:v", "0", "-max_muxing_queue_size", "1024"])
        if not mute:
            cmd.extend(["-c:a", "libopus", "-ar", "48000", "-ac", "2", "-b:a", a_br])
    elif t == "gif":
        cmd.extend(["-loop", "0"])
    elif t == "webp_anim":
        cmd.extend(["-c:v", "libwebp", "-lossless", "0", "-q:v", "78", "-loop", "0"])
    else:
        cmd.extend(["-c:v", "libx264", "-preset", "medium", "-crf", q_crf, "-pix_fmt", "yuv420p"])
        if not mute:
            cmd.extend(["-c:a", "aac", "-b:a", a_br])

    cmd.append(str(out_path))
    return cmd


def execute_conversion_job(job_url: str, job_id: str, work_dir: Path, hf_repo: str, run_id: str) -> None:
    job_file = work_dir / "jobs" / f"{job_id}.json"
    _download_file(job_url, job_file)
    job = json.loads(job_file.read_text(encoding="utf-8"))
    input_url = str(job.get("input_url") or "").strip()
    input_name = str(job.get("input_name") or "input.bin").strip()
    target = str(job.get("target_format") or "mp4").lower().strip()
    opts = dict(job.get("options") or {})

    push_conv_status(work_dir, hf_repo, job_id, state="converting", progress=15, stage="تنزيل الملف المصدر...", run_id=run_id)
    in_path = work_dir / "inputs" / f"{job_id}_{Path(input_name).name}"
    _download_file(input_url, in_path)

    ext_map = {
        "mp4_whatsapp": "mp4", "webm_vp9": "webm", "webm_audio": "webm",
        "wav_24": "wav", "webp_anim": "webp", "jpeg": "jpg",
    }
    out_ext = ext_map.get(target, target)
    stem = Path(input_name).stem or job_id
    out_path = work_dir / "outputs" / f"{stem}_converted.{out_ext}"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Office -> PDF via LibreOffice
    if in_path.suffix.lower() in OFFICE_INPUT_EXTS and out_ext == "pdf":
        push_conv_status(work_dir, hf_repo, job_id, state="converting", progress=45, stage="تحويل المستند عبر LibreOffice...", run_id=run_id)
        with tempfile.TemporaryDirectory(prefix="lo_prof_") as lo_prof:
            res = subprocess.run(
                [
                    "libreoffice", "--headless", f"-env:UserInstallation=file://{lo_prof}",
                    "--convert-to", "pdf", "--outdir", str(out_path.parent), str(in_path),
                ],
                capture_output=True, text=True, timeout=300,
                env={**os.environ, "HOME": "/tmp", "TMPDIR": "/tmp"},
            )
            if res.returncode != 0:
                raise RuntimeError(f"LibreOffice failed: {res.stderr[-500:]}")
            produced = out_path.parent / f"{in_path.stem}.pdf"
            if produced.is_file() and produced != out_path:
                produced.replace(out_path)
    # 2. Image targets via Pillow (with FFmpeg fallback)
    elif target in IMAGE_TARGET_EXTS:
        push_conv_status(work_dir, hf_repo, job_id, state="converting", progress=50, stage="معالجة الصورة بدقة كاملة...", run_id=run_id)
        try:
            from PIL import Image  # type: ignore
            with Image.open(in_path) as im:
                if out_ext in ("jpg", "bmp"):
                    im = im.convert("RGB")
                im.save(out_path, quality=int(opts.get("quality") or 90))
        except Exception:
            subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(in_path), str(out_path)], check=True, timeout=120)
    # 3. Video / Audio via FFmpeg with live progress
    else:
        total_dur = probe_duration(in_path)
        cmd = build_ffmpeg_command(in_path, out_path, target, opts)
        run_ffmpeg_with_progress(cmd, total_dur, work_dir, hf_repo, job_id, run_id)

    if not out_path.is_file() or out_path.stat().st_size == 0:
        raise RuntimeError("Conversion produced an empty output file")

    size_mb = round(out_path.stat().st_size / (1024 * 1024), 2)
    push_conv_status(work_dir, hf_repo, job_id, state="converting", progress=94, stage="رفع الملف النهائي...", size_mb=size_mb, run_id=run_id)
    dl_url = _upload_hf(out_path, hf_repo, f"cloud-renders/{job_id}/{out_path.name}", msg=f"Converted output {job_id}")
    push_conv_status(
        work_dir, hf_repo, job_id,
        state="completed", progress=100, stage="اكتمل التحويل السحابي بنجاح",
        download_url=dl_url, filename=out_path.name, size_mb=size_mb, run_id=run_id,
    )
    print(f"[done] {out_path.name} ({size_mb} MB) -> {dl_url}")


def run_standby_loop(warm_id: str, max_wait_sec: int, work_dir: Path, hf_repo: str, run_id: str) -> None:
    """
    Admin-only pre-warmed standby runner:
    Announces `ready` in `cloud-renders/warm/<warm_id>/slot.json`, then polls
    `cloud-renders/warm/<warm_id>/assigned_job.json` every 3s for up to `max_wait_sec`.
    Executes either a Converter job OR an Editorial Studio job immediately on arrival!
    """
    slot_repo_path = f"cloud-renders/warm/{warm_id}/slot.json"
    assigned_url = f"https://huggingface.co/datasets/{hf_repo}/resolve/main/cloud-renders/warm/{warm_id}/assigned_job.json"
    stop_url = f"https://huggingface.co/datasets/{hf_repo}/resolve/main/cloud-renders/warm/{warm_id}/stop.json"

    started = time.time()
    expires_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started + max_wait_sec))
    _push_json(
        work_dir, hf_repo, slot_repo_path,
        {
            "warm_id": warm_id,
            "state": "ready",
            "github_run_id": run_id,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
            "expires_at": expires_at,
        },
        f"Standby runner ready: {warm_id}",
    )
    print(f"[standby] warm_id={warm_id} ready until {expires_at}")

    while (time.time() - started) < max_wait_sec:
        if _fetch_json_optional(stop_url):
            _push_json(work_dir, hf_repo, slot_repo_path, {"warm_id": warm_id, "state": "stopped", "github_run_id": run_id}, f"Standby stopped: {warm_id}")
            print(f"[standby] stopped by admin: {warm_id}")
            return

        assigned = _fetch_json_optional(assigned_url)
        if assigned and assigned.get("job_id") and assigned.get("job_url"):
            kind = str(assigned.get("kind") or "converter").lower()
            job_id = str(assigned["job_id"])
            job_url = str(assigned["job_url"])
            _push_json(work_dir, hf_repo, slot_repo_path, {"warm_id": warm_id, "state": "busy", "job_id": job_id, "github_run_id": run_id}, f"Standby claimed {job_id}")
            print(f"[standby] claimed kind={kind} job_id={job_id}")
            if kind == "editorial":
                # Hand off directly to editorial_cloud_runner.py on this warm runner (single-node fast path!)
                ed_runner = Path(__file__).resolve().parent / "editorial_cloud_runner.py"
                subprocess.run(
                    [
                        sys.executable, str(ed_runner),
                        "--render-slice", "--job-id", job_id, "--job-url", job_url,
                        "--run-id", run_id, "--slice-index", "0", "--total-slices", "1",
                        "--work-dir", str(work_dir),
                    ],
                    check=True,
                )
                subprocess.run(
                    [
                        sys.executable, str(ed_runner),
                        "--concat-and-upload", "--job-id", job_id, "--job-url", job_url,
                        "--run-id", run_id, "--slices-dir", str(work_dir / "outputs"),
                        "--work-dir", str(work_dir),
                    ],
                    check=True,
                )
            else:
                execute_conversion_job(job_url, job_id, work_dir, hf_repo, run_id)
            _push_json(work_dir, hf_repo, slot_repo_path, {"warm_id": warm_id, "state": "completed", "job_id": job_id, "github_run_id": run_id}, f"Standby finished {job_id}")
            return
        time.sleep(3.0)

    _push_json(work_dir, hf_repo, slot_repo_path, {"warm_id": warm_id, "state": "expired", "github_run_id": run_id}, f"Standby expired: {warm_id}")
    print(f"[standby] idle timeout reached for {warm_id}")


def main() -> int:
    ap = argparse.ArgumentParser(description="NL Universal Cloud Converter + Standby Runner")
    ap.add_argument("--work-dir", default=".render_work")
    ap.add_argument("--hf-repo", default=os.environ.get("NL_HF_RENDERS_REPO", "Nordinegb/nl-studio-assets"))
    ap.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", ""))
    ap.add_argument("--convert", action="store_true")
    ap.add_argument("--standby", action="store_true")
    ap.add_argument("--mark-failed", default="")
    ap.add_argument("--job-id", default="")
    ap.add_argument("--job-url", default="")
    ap.add_argument("--warm-id", default="")
    ap.add_argument("--max-wait-sec", type=int, default=600)
    args = ap.parse_args()

    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    if args.mark_failed:
        if args.job_id:
            push_conv_status(work_dir, args.hf_repo, args.job_id, state="failed", error=args.mark_failed, run_id=args.run_id)
        return 0

    if args.standby:
        if not args.warm_id:
            raise SystemExit("--warm-id is required in --standby mode")
        run_standby_loop(args.warm_id, args.max_wait_sec, work_dir, args.hf_repo, args.run_id)
        return 0

    if args.convert:
        if not args.job_id or not args.job_url:
            raise SystemExit("--job-id and --job-url are required in --convert mode")
        execute_conversion_job(args.job_url, args.job_id, work_dir, args.hf_repo, args.run_id)
        return 0

    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())