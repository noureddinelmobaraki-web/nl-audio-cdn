#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NL Editorial Studio — Headless Cloud Render Runner for GitHub Actions.

Target Public Repository: noureddinelmobaraki-web/nl-audio-cdn
Bridges `ass_studio/engines/editorial_liquid.py` (all 18 modes, dual-script Arabic/Latin
typography, 2x supersampled Liquid Glass, physics frames, and 35mm post-FX) into a
clean, zero-server CLI that runs on GitHub-hosted CPU runners with 4-way matrix parallelism.

Placement in `noureddinelmobaraki-web/nl-audio-cdn`:
  cloud_render/editorial_cloud_runner.py
  ass_studio/engines/editorial_liquid.py
  .github/workflows/editorial-cloud-render.yml
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import ImageFont, features as pil_features

try:
    import arabic_reshaper  # type: ignore
except Exception:
    arabic_reshaper = None

try:
    from bidi.algorithm import get_display as bidi_get_display  # type: ignore
except Exception:
    bidi_get_display = None


DEFAULT_ASSETS_BASE = os.environ.get(
    "NL_STUDIO_ASSETS_BASE",
    "https://huggingface.co/datasets/Nordinegb/nl-studio-assets/resolve/main",
).rstrip("/")


# =============================================================================
# 1. MINIMAL RUNTIME HELPERS REQUIRED BY editorial_liquid.bind_runtime(ns)
# =============================================================================

class ClusterCancelledError(RuntimeError):
    """Raised if a render job is cancelled."""


_XP_HAS_ARABIC_CHARS_RX = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
_FONT_REGISTRY: Dict[str, str] = {}
_XP_PIL_FONT_CACHE: Dict[Tuple[str, int], Any] = {}
_XP_FONT_AR_CACHE: Dict[str, bool] = {}

WORK = Path.cwd() / ".render_work"
PROJECT_ROOT = WORK
UPLOADS = WORK / "uploads"
OUTPUTS = WORK / "outputs"
JOBS_DIR = WORK / "jobs"
TMP_DIR = WORK / "tmp"
CACHE_DIR = WORK / "cache"
FONTS_DIR = WORK / "fonts"


def _xp_num(val: Any, default: float, lo: Optional[float] = None, hi: Optional[float] = None) -> float:
    try:
        v = float(val)
        if not math.isfinite(v):
            v = float(default)
    except Exception:
        v = float(default)
    if lo is not None:
        v = max(float(lo), v)
    if hi is not None:
        v = min(float(hi), v)
    return v


def _xp_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return val != 0
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on", "y"):
        return True
    if s in ("0", "false", "no", "off", "n", ""):
        return False
    return default


def _is_job_cancelled(job: Optional[dict] = None) -> bool:
    return bool(job and job.get("_cancelled"))


_LIVE_TEL_STATE: Dict[str, Any] = {
    "enabled": False,
    "work_dir": None,
    "hf_repo": "",
    "job_id": "",
    "last_push_ts": 0.0,
    "last_pct": -1,
    "slices": 1,
    "global_total_frames": 0,
}


def emit_ass_tel(*args: Any, **kwargs: Any) -> None:
    """Streams live per-frame render progress from Slice 0 into HF status.json (throttled)."""
    if not _LIVE_TEL_STATE.get("enabled"):
        return None
    try:
        raw_pct = float(kwargs.get("pct", 0.0) or 0.0)
        # Map slice pct (0..100) into global pipeline progress (26..81)
        global_pct = int(round(26 + max(0.0, min(100.0, raw_pct)) * 0.55))
        now = time.time()
        last_ts = float(_LIVE_TEL_STATE.get("last_push_ts") or 0.0)
        last_pct = int(_LIVE_TEL_STATE.get("last_pct") or -1)
        if global_pct <= last_pct:
            return None
        if (now - last_ts) < 10.0 and (global_pct - last_pct) < 8:
            return None
        _LIVE_TEL_STATE["last_push_ts"] = now
        _LIVE_TEL_STATE["last_pct"] = global_pct
        extra: Dict[str, Any] = {}
        if kwargs.get("stage"):
            extra["stage"] = str(kwargs["stage"])
        n_sl = max(1, int(_LIVE_TEL_STATE.get("slices") or 1))
        g_tot = int(_LIVE_TEL_STATE.get("global_total_frames") or 0)
        if kwargs.get("current_fps") is not None:
            try:
                extra["current_fps"] = round(float(kwargs["current_fps"]) * n_sl, 1)
            except Exception:
                extra["current_fps"] = kwargs["current_fps"]
        if kwargs.get("frame") is not None:
            try:
                est_frame = int(round(float(kwargs["frame"]) * n_sl))
                if g_tot > 0:
                    est_frame = min(g_tot, est_frame)
                extra["frame"] = est_frame
            except Exception:
                extra["frame"] = kwargs["frame"]
        if g_tot > 0:
            extra["total_frames"] = g_tot
        elif kwargs.get("total_frames") is not None:
            extra["total_frames"] = kwargs["total_frames"]
        write_and_upload_status(
            _LIVE_TEL_STATE["work_dir"],
            _LIVE_TEL_STATE["hf_repo"],
            _LIVE_TEL_STATE["job_id"],
            state="rendering",
            progress=global_pct,
            extra=extra,
        )
    except Exception:
        pass
    return None


def rel(path_val: Any) -> str:
    try:
        return str(Path(path_val).resolve().relative_to(WORK.resolve()))
    except Exception:
        return str(path_val)


def mirror_output_file(src_path: Any, *args: Any, **kwargs: Any) -> str:
    return str(src_path)


def _xp_has_raqm() -> bool:
    try:
        return bool(pil_features.check("raqm"))
    except Exception:
        return False


def _xp_font_supports_arabic(font_path: str) -> bool:
    fp = str(font_path or "").strip()
    if not fp or not Path(fp).is_file():
        return False
    if fp in _XP_FONT_AR_CACHE:
        return _XP_FONT_AR_CACHE[fp]
    ok = False
    try:
        from fontTools.ttLib import TTFont  # type: ignore
        tt = TTFont(fp, fontNumber=0)
        cmap = tt.getBestCmap() or {}
        ok = (0x0627 in cmap) and (0x0644 in cmap) and (0x0639 in cmap)
        tt.close()
    except Exception:
        bn = Path(fp).name.lower()
        ok = any(k in bn for k in ("arabic", "cairo", "amiri", "naskh", "readex", "ruqaa", "tajawal", "almarai", "noto"))
    _XP_FONT_AR_CACHE[fp] = ok
    return ok


def _xp_get_pil_font(font_path: str, size: int, *args: Any, **kwargs: Any) -> Any:
    sz = max(8, int(round(size)))
    key = (str(font_path or ""), sz)
    cached = _XP_PIL_FONT_CACHE.get(key)
    if cached is not None:
        return cached
    fnt = None
    if font_path and Path(font_path).is_file():
        try:
            if _xp_has_raqm():
                fnt = ImageFont.truetype(str(font_path), sz, layout_engine=ImageFont.Layout.RAQM)
            else:
                fnt = ImageFont.truetype(str(font_path), sz)
        except Exception:
            try:
                fnt = ImageFont.truetype(str(font_path), sz)
            except Exception:
                fnt = None
    if fnt is None:
        for fallback in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
        ):
            if Path(fallback).is_file():
                try:
                    fnt = ImageFont.truetype(fallback, sz)
                    break
                except Exception:
                    pass
    if fnt is None:
        fnt = ImageFont.load_default()
    _XP_PIL_FONT_CACHE[key] = fnt
    return fnt


def _xp_prepare_text_for_pil(text: str, font_path: Any = None, *args: Any, **kwargs: Any) -> str:
    s = str(text or "")
    if not s or _xp_has_raqm() or not _XP_HAS_ARABIC_CHARS_RX.search(s):
        return s
    try:
        if arabic_reshaper is not None:
            s = arabic_reshaper.reshape(s)
        if bidi_get_display is not None:
            s = bidi_get_display(s)
    except Exception:
        pass
    return s


def _get_word_script(word: str) -> str:
    s = str(word or "")
    if _XP_HAS_ARABIC_CHARS_RX.search(s):
        return "ar"
    if re.search(r"[A-Za-z]", s):
        return "en"
    return "other"


def _xp_reorder_row_bidi(row_items, line_is_rtl: bool):
    """Returns visual left-to-right token list preserving embedded EN runs in RTL lines and embedded AR runs in LTR lines."""
    if not row_items:
        return []
    if line_is_rtl:
        chunks = []
        ltr_run = []
        for item in row_items:
            wtxt = item[1]
            sc = _get_word_script(wtxt)
            is_ltr_tok = (sc == "en") or (bool(ltr_run) and sc == "other" and any(ch.isdigit() or ch in ".:/-+_%#@&" for ch in str(wtxt)))
            if is_ltr_tok:
                ltr_run.append((item, False))
            else:
                if ltr_run:
                    chunks.append(ltr_run)
                    ltr_run = []
                chunks.append([(item, True)])
        if ltr_run:
            chunks.append(ltr_run)
        chunks.reverse()
        out = []
        for ch in chunks:
            out.extend(ch)
        return out
    else:
        out = []
        rtl_run = []
        for item in row_items:
            sc = _get_word_script(item[1])
            if sc == "ar":
                rtl_run.append((item, True))
            else:
                if rtl_run:
                    rtl_run.reverse()
                    out.extend(rtl_run)
                    rtl_run = []
                out.append((item, False))
        if rtl_run:
            rtl_run.reverse()
            out.extend(rtl_run)
        return out


def _scan_fonts(force: bool = False) -> Dict[str, str]:
    if _FONT_REGISTRY and not force:
        return _FONT_REGISTRY
    _FONT_REGISTRY.clear()
    roots = [FONTS_DIR, WORK / "fonts", Path("/usr/share/fonts")]
    for root in roots:
        if not root or not Path(root).is_dir():
            continue
        for fp in sorted(Path(root).rglob("*")):
            if fp.is_file() and fp.suffix.lower() in (".ttf", ".otf", ".ttc"):
                stem = fp.stem
                _FONT_REGISTRY[stem] = str(fp)
                _FONT_REGISTRY[fp.name] = str(fp)
                norm = re.sub(r"[^a-z0-9]+", "", stem.lower())
                if norm and norm not in _FONT_REGISTRY:
                    _FONT_REGISTRY[norm] = str(fp)
    return _FONT_REGISTRY


def resolve_xp_font_path(name_or_path: str, need_arabic: bool = False) -> str:
    s = str(name_or_path or "").strip()
    if s and Path(s).is_file():
        return str(Path(s).resolve())
    reg = _scan_fonts(force=False)
    if s in reg and Path(reg[s]).is_file():
        return reg[s]
    norm = re.sub(r"[^a-z0-9]+", "", s.lower())
    if norm in reg and Path(reg[norm]).is_file():
        return reg[norm]
    for k, fp in reg.items():
        if norm and norm in re.sub(r"[^a-z0-9]+", "", k.lower()):
            if (not need_arabic) or _xp_font_supports_arabic(fp):
                return fp
    return ""


def resolve_file(spec: str) -> str:
    s = str(spec or "").strip()
    if not s:
        return ""
    p = Path(s)
    if p.is_file():
        return str(p.resolve())
    for base in (WORK, UPLOADS, FONTS_DIR, WORK / "editorial_assets", OUTPUTS, TMP_DIR):
        cand = base / s.lstrip("/")
        if cand.is_file():
            return str(cand.resolve())
        cand2 = base / Path(s).name
        if cand2.is_file():
            return str(cand2.resolve())
    return ""


def xp_resolve_exact_asset(spec: str) -> str:
    return resolve_file(spec)


def xp_probe_media(path: Any) -> Dict[str, Any]:
    fp = str(path or "").strip()
    if not fp or not Path(fp).is_file():
        return {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0, "has_audio": False}
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error", "-print_format", "json",
                "-show_format", "-show_streams", fp,
            ],
            capture_output=True, text=True, timeout=30,
        )
        data = json.loads(res.stdout or "{}")
        dur = float((data.get("format") or {}).get("duration") or 0.0)
        w = h = 0
        fps = 0.0
        has_audio = False
        for st in (data.get("streams") or []):
            ct = st.get("codec_type")
            if ct == "video" and w == 0:
                w = int(st.get("width") or 0)
                h = int(st.get("height") or 0)
                rfr = str(st.get("avg_frame_rate") or st.get("r_frame_rate") or "0/1")
                if "/" in rfr:
                    num, den = rfr.split("/", 1)
                    if float(den) > 0:
                        fps = float(num) / float(den)
                if dur <= 0 and st.get("duration"):
                    dur = float(st["duration"])
            elif ct == "audio":
                has_audio = True
                if dur <= 0 and st.get("duration"):
                    dur = float(st["duration"])
        return {"duration": dur, "width": w, "height": h, "fps": fps, "has_audio": has_audio}
    except Exception:
        return {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0, "has_audio": False}


def _parse_retro_cues(raw_text: str) -> List[Dict[str, Any]]:
    text = str(raw_text or "").strip()
    if not text:
        return []
    cues: List[Dict[str, Any]] = []
    srt_rx = re.compile(
        r"(\d{1,2}:)?(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{1,2}:)?(\d{2}):(\d{2})[,.](\d{3})"
    )
    blocks = re.split(r"\r?\n\s*\r?\n", text)
    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        for idx, ln in enumerate(lines):
            m = srt_rx.search(ln)
            if m:
                h1 = int((m.group(1) or "0:").rstrip(":"))
                m1, s1, ms1 = int(m.group(2)), int(m.group(3)), int(m.group(4))
                h2 = int((m.group(5) or "0:").rstrip(":"))
                m2, s2, ms2 = int(m.group(6)), int(m.group(7)), int(m.group(8))
                t0 = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000.0
                t1 = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000.0
                body = " ".join(lines[idx + 1 :]).strip()
                if body:
                    cues.append({"start": t0, "end": max(t0 + 0.1, t1), "text": body})
                break
    if cues:
        return cues
    lrc_rows: List[Tuple[float, str]] = []
    for ln in text.splitlines():
        m = re.match(r"^\[(\d{1,2}):(\d{2})(?:[.:](\d{1,3}))?\]\s*(.*)$", ln.strip())
        if m:
            mm, ss = int(m.group(1)), int(m.group(2))
            frac = m.group(3) or "0"
            ms = int(frac.ljust(3, "0")[:3])
            t0 = mm * 60 + ss + ms / 1000.0
            body = m.group(4).strip()
            if body:
                lrc_rows.append((t0, body))
    for i, (t0, body) in enumerate(lrc_rows):
        t1 = lrc_rows[i + 1][0] if i + 1 < len(lrc_rows) else t0 + 3.5
        cues.append({"start": t0, "end": max(t0 + 0.2, t1), "text": body})
    return cues


def get_smart_gpu_encoder_args(
    codec: str = "h264",
    quality: str = "1080p",
    quality_preset: str = "high",
    force_cpu: bool = True,
    fast_preset: bool = True,
    gop: Optional[int] = None,
    threads: Optional[int] = None,
    **kwargs: Any,
) -> List[str]:
    """Deterministic high-quality CPU libx264 encoder matching ass.py call signature."""
    q_tier = str(quality_preset).lower()
    crf = "18" if q_tier in ("master", "ultra") else "20"
    preset = os.environ.get("NL_X264_PRESET", "veryfast" if fast_preset else "medium")
    q_res = str(quality or "1080p").lower()
    maxrate_map = {"720p": "8M", "1080p": "14M", "1440p": "22M", "4k": "35M"}
    bufsize_map = {"720p": "16M", "1080p": "28M", "1440p": "44M", "4k": "70M"}
    maxrate = maxrate_map.get(q_res, "14M")
    bufsize = bufsize_map.get(q_res, "28M")
    args = [
        "-c:v", "libx264",
        "-preset", preset,
        "-crf", crf,
        "-maxrate", maxrate,
        "-bufsize", bufsize,
        "-pix_fmt", "yuv420p",
        "-profile:v", "high",
    ]
    if gop:
        args.extend(["-g", str(max(12, int(gop)))])
    if threads:
        args.extend(["-threads", str(max(1, int(threads)))])
    args.extend(["-movflags", "+faststart"])
    return args


def _get_verified_h264_encoder_args(
    quality: str = "1080p",
    quality_preset: str = "high",
    fast_preset: bool = True,
    gop: Optional[int] = None,
    threads: Optional[int] = None,
    log_fn: Any = None,
    **kwargs: Any,
) -> List[str]:
    return get_smart_gpu_encoder_args(
        quality=quality,
        quality_preset=quality_preset,
        fast_preset=fast_preset,
        gop=gop,
        threads=threads,
    )


def _run_cancellable_ffmpeg(
    cmd: List[str],
    job: Optional[dict] = None,
    timeout: float = 300.0,
    **kwargs: Any,
) -> Tuple[int, str]:
    """Exact ass.py contract: returns (returncode, stderr_text)."""
    if _is_job_cancelled(job):
        raise ClusterCancelledError("Job cancelled before FFmpeg launch")
    proc = subprocess.Popen(
        list(cmd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    err_chunks: List[bytes] = []

    def _drain() -> None:
        try:
            if proc.stderr is not None:
                while True:
                    blk = proc.stderr.read(4096)
                    if not blk:
                        break
                    err_chunks.append(blk)
        except Exception:
            pass

    t_err = threading.Thread(target=_drain, daemon=True)
    t_err.start()
    try:
        rc = proc.wait(timeout=max(5.0, float(timeout or 300.0)))
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        rc = -9
    finally:
        t_err.join(timeout=5.0)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            except Exception:
                pass
    return int(rc if rc is not None else -1), b"".join(err_chunks).decode("utf-8", errors="ignore")


def _spawn_ffmpeg_pipe_session(ff_cmd: List[str], **kwargs: Any) -> Tuple[subprocess.Popen, List[bytes], threading.Thread]:
    """Exact ass.py contract: returns (proc, err_chunks, err_thread)."""
    proc = subprocess.Popen(
        list(ff_cmd),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        bufsize=2 * 1024 * 1024,
    )
    err_chunks: List[bytes] = []

    def _drain_stderr() -> None:
        try:
            if proc.stderr is not None:
                while True:
                    blk = proc.stderr.read(4096)
                    if not blk:
                        break
                    err_chunks.append(blk)
        except Exception:
            pass

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()
    return proc, err_chunks, err_thread


def _close_ffmpeg_pipe_session(
    proc: Optional[subprocess.Popen],
    err_chunks: Optional[List[bytes]],
    err_thread: Optional[threading.Thread],
    cancel_kill: bool = False,
    timeout: int = 180,
    **kwargs: Any,
) -> Tuple[int, str]:
    """Exact ass.py contract: returns (rc, stderr_text)."""
    if proc is None:
        return 0, ""
    try:
        if proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.flush()
            except Exception:
                pass
            try:
                proc.stdin.close()
            except Exception:
                pass
    except Exception:
        pass
    if cancel_kill and proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        rc = proc.wait(timeout=max(1, int(timeout or 180)))
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            rc = proc.wait(timeout=10)
        except Exception:
            rc = -9
    except Exception:
        rc = proc.poll() if proc.poll() is not None else -1

    if err_thread is not None:
        try:
            err_thread.join(timeout=5.0)
        except Exception:
            pass
    try:
        if proc.stderr is not None and not proc.stderr.closed:
            proc.stderr.close()
    except Exception:
        pass
    err_txt = b"".join(err_chunks or []).decode("utf-8", errors="ignore")
    return int(rc if rc is not None else -1), err_txt


def xp_finalize_mux(
    video_path: Any,
    audio_path: Any,
    out_path: Any,
    job: Optional[dict] = None,
    audio_bitrate: str = "320k",
    target_dur: Optional[float] = None,
    copy_video: bool = True,
    **kwargs: Any,
) -> str:
    v_path = Path(video_path)
    o_path = Path(out_path)
    o_path.parent.mkdir(parents=True, exist_ok=True)
    a_path = Path(audio_path) if audio_path else None
    if a_path and a_path.is_file():
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(v_path),
            "-i", str(a_path),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy" if copy_video else "libx264",
            "-c:a", "aac", "-b:a", str(audio_bitrate), "-ar", "48000",
            "-shortest", "-movflags", "+faststart",
            str(o_path),
        ]
        rc, err = _run_cancellable_ffmpeg(cmd, job=job, timeout=600.0)
        if rc != 0:
            raise RuntimeError(f"FFmpeg mux failed (rc={rc}): {err[-800:]}")
    else:
        if v_path.resolve() != o_path.resolve():
            shutil.copy2(v_path, o_path)
    return str(o_path)


# =============================================================================
# 2. ASSET SYNC FROM HUGGING FACE (Nordinegb/nl-studio-assets)
# =============================================================================

def _download_file(url: str, dest: Path, token: Optional[str] = None, timeout: int = 120) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    headers = {"User-Agent": "NL-Editorial-Cloud-Runner/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as out:
        shutil.copyfileobj(resp, out)
    tmp.replace(dest)
    return dest


def _download_with_candidates(urls: List[str], dest: Path, token: Optional[str] = None) -> Path:
    last_err: Optional[Exception] = None
    seen = set()
    for u in urls:
        u = str(u or "").strip()
        if not u or u in seen:
            continue
        seen.add(u)
        try:
            return _download_file(u, dest, token=token)
        except Exception as exc:
            last_err = exc
    if last_err:
        raise last_err
    raise FileNotFoundError(f"No valid URL for {dest.name}")


def sync_studio_assets(work_dir: Path, assets_base: str = DEFAULT_ASSETS_BASE) -> Path:
    hf_token = os.environ.get("HF_TOKEN") or os.environ.get("HF_WRITE_TOKEN") or ""
    assets_dir = work_dir / "editorial_assets"
    fonts_dir = work_dir / "fonts"
    assets_dir.mkdir(parents=True, exist_ok=True)
    fonts_dir.mkdir(parents=True, exist_ok=True)

    remote_manifest_url = f"{assets_base}/manifest.json"
    raw_manifest_path = assets_dir / "remote_manifest.json"
    if raw_manifest_path.is_file():
        raw_manifest_path.unlink()
    _download_file(remote_manifest_url, raw_manifest_path, token=hf_token)
    raw = json.loads(raw_manifest_path.read_text(encoding="utf-8", errors="replace") or "{}")

    def _candidate_urls(item: Dict[str, Any], folder: str, default_ext: str) -> Tuple[str, List[str]]:
        raw_url = str(item.get("url") or "").strip()
        raw_rel = str(item.get("rel_path") or item.get("file") or "").strip().lstrip("/")
        fname = ""
        if raw_url:
            fname = Path(urllib.parse.urlparse(raw_url).path).name
        if not fname and raw_rel:
            fname = Path(raw_rel).name
        if not fname:
            fname = f"{item.get('id', folder)}{default_ext}"
        cands: List[str] = []
        if raw_url.startswith(("http://", "https://")):
            cands.append(raw_url)
        elif raw_url.startswith("/"):
            cands.append(f"{assets_base}/{raw_url.lstrip('/')}")
        cands.append(f"{assets_base}/{folder}/{urllib.parse.quote(fname)}")
        if raw_rel:
            cands.append(f"{assets_base}/{raw_rel}")
            if not raw_rel.startswith(f"{folder}/"):
                cands.append(f"{assets_base}/{folder}/{raw_rel}")
        return fname, cands

    norm_overlays = []
    for item in raw.get("overlays") or []:
        if not isinstance(item, dict):
            continue
        fname, cands = _candidate_urls(item, "overlays", ".png")
        local_rel = f"editorial_assets/overlays/{fname}"
        try:
            _download_with_candidates(cands, work_dir / local_rel, token=hf_token)
            entry = dict(item)
            entry["rel_path"] = local_rel
            norm_overlays.append(entry)
        except Exception as exc:
            print(f"[warn] overlay skip {fname}: {exc}", file=sys.stderr)

    norm_frames = []
    for item in raw.get("frames") or []:
        if not isinstance(item, dict) or item.get("isProcedural"):
            continue
        fname, cands = _candidate_urls(item, "frames", ".png")
        local_rel = f"editorial_assets/frames/{fname}"
        try:
            _download_with_candidates(cands, work_dir / local_rel, token=hf_token)
            entry = dict(item)
            entry["rel_path"] = local_rel
            norm_frames.append(entry)
        except Exception as exc:
            print(f"[warn] frame skip {fname}: {exc}", file=sys.stderr)

    fonts_ok = 0
    for item in raw.get("fonts") or []:
        if not isinstance(item, dict):
            continue
        fname, cands = _candidate_urls(item, "fonts", ".ttf")
        try:
            _download_with_candidates(cands, fonts_dir / fname, token=hf_token)
            fonts_ok += 1
        except Exception as exc:
            print(f"[warn] font skip {fname}: {exc}", file=sys.stderr)

    local_manifest = assets_dir / "manifest.json"
    local_manifest.write_text(
        json.dumps({"overlays": norm_overlays, "frames": norm_frames}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"[sync] overlays={len(norm_overlays)} frames={len(norm_frames)} fonts={fonts_ok} fonts_dir={fonts_dir}")
    return local_manifest


# =============================================================================
# 3. 100% LITERAL REACT-CONFIG -> editorial_liquid.py NORMALIZER
# =============================================================================

def normalize_editorial_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Guarantees 1:1 literal key and unit parity between React `EditorialStudioConfig`
    and `ass_studio/engines/editorial_liquid.py`'s exact `cfg.get(...)` / `p.get(...)` keys.
    Accepts either already-mapped Python keys OR raw nested React `studio_config`.
    """
    p = dict(payload)
    cfg = dict(p.get("editorial_config") or {})
    sc = p.get("studio_config") or {}

    if isinstance(sc, dict) and sc:
        cov = sc.get("cover") or {}
        bfx = sc.get("beatFx") or {}
        fad = sc.get("fade") or {}
        lgl = sc.get("liquidGlass") or {}
        opt = sc.get("optical35mm") or {}
        typ = sc.get("typography") or {}
        exp = sc.get("exportConfig") or {}

        # Style mode (all 18 exact StyleIds)
        style_id = str(sc.get("styleId") or cfg.get("liquidMode") or p.get("liquid_mode") or "webgl").strip().lower()
        cfg["liquidMode"] = style_id
        p["liquid_mode"] = style_id

        # Resolution & FPS & Trial
        preset = str(exp.get("preset") or p.get("quality") or cfg.get("quality") or "1080p").lower()
        if preset not in ("720p", "1080p", "1440p", "4k"):
            preset = "1080p"
        p["quality"] = preset
        cfg["quality"] = preset
        if exp.get("fps") is not None:
            p["fps"] = int(exp["fps"])
            cfg["fps"] = int(exp["fps"])
        if exp.get("trialMode") is not None:
            p["preview"] = bool(exp["trialMode"])
        if exp.get("trialDurationSec") is not None:
            p["preview_sec"] = float(exp["trialDurationSec"])
            cfg["previewSec"] = float(exp["trialDurationSec"])

        # Cover & Background (with exact unit conversions!)
        if cov:
            cfg.setdefault("coverOverlayId", cov.get("overlayId", "none"))
            cfg.setdefault("coverOverlayBlend", cov.get("overlayBlend", "auto"))
            cfg.setdefault("coverOverlayOpacity", cov.get("overlayOpacity", 0.72))
            cfg.setdefault("coverFrameStyle", cov.get("frameId", "none"))
            cfg.setdefault("coverFrameColor", cov.get("frameColor", "#D4AF37"))
            cfg.setdefault("coverFrameWidth", cov.get("frameWidth", 1.0))
            cfg.setdefault("coverFrameGlow", cov.get("frameGlow", 0.85))
            cfg.setdefault("coverFrameSpeed", cov.get("frameSpeed", 1.0))
            cfg.setdefault("coverFrameDensity", cov.get("frameDensity", 1.0))
            cfg.setdefault("coverFrameWallReach", cov.get("frameWallReach", 1.0))
            cfg.setdefault("songTitle", cov.get("songTitleBelow", ""))
            cfg.setdefault("bgTextureMode", cov.get("bgTextureMode", "cover_blur"))
            cfg.setdefault("bgColor", cov.get("bgBaseColor", "#050507"))
            cfg.setdefault("bgBlurPx", cov.get("bgBlurPx", 60))
            cfg.setdefault("bgTextureOpacity", cov.get("bgTextureOpacity", 0.08))
            cfg.setdefault("coverShadowStrength", cov.get("coverShadowStrength", 1.0))
            cfg.setdefault("coverVideoSpeed", cov.get("coverVideoSpeed", 1.0))
            cfg.setdefault("coverVideoBrightness", cov.get("coverVideoBrightness", 1.0))
            cfg.setdefault("coverVideoContrast", cov.get("coverVideoContrast", 1.0))
            cfg.setdefault("coverVideoSaturation", cov.get("coverVideoSaturation", 1.0))
            cfg.setdefault("autoVocalEntry", cov.get("autoVocalEntry", True))
            cfg.setdefault("tIntroStart", cov.get("tIntro", 0.0))
            cfg.setdefault("revealDuration", cov.get("tCenterHold", 1.2))
            cfg.setdefault("tVocalEntry", cov.get("tVocalEntry", 2.4))
            # Unit conversion: shiftDurationMs (ms) -> shiftDuration (seconds)
            if "shiftDuration" not in cfg and cov.get("shiftDurationMs") is not None:
                cfg["shiftDuration"] = round(float(cov["shiftDurationMs"]) / 1000.0, 4)
            cfg.setdefault("coverFinalScale", cov.get("coverScale", 0.84))
            # Unit conversion: coverAnchorX (0..100%) -> coverFinalX (0..1)
            if "coverFinalX" not in cfg and cov.get("coverAnchorX") is not None:
                ax = float(cov["coverAnchorX"])
                cfg["coverFinalX"] = round(ax / 100.0 if ax > 1.5 else ax, 4)
            if cov.get("sourceUrl"):
                if str(cov.get("sourceType") or "").lower() == "video":
                    cfg.setdefault("coverVideo", cov["sourceUrl"])
                else:
                    cfg.setdefault("coverImage", cov["sourceUrl"])
            if cov.get("customBgImageUrl"):
                cfg.setdefault("bgTexture", cov["customBgImageUrl"])

        # Beat FX
        if bfx:
            cfg.setdefault("coverBeatEnabled", bool(bfx.get("enabled", False)))
            cfg.setdefault("coverBeatMethod", bfx.get("method", "bass"))
            cfg.setdefault("coverBeatIntensity", bfx.get("sensitivity", 1.0))
            cfg.setdefault("coverBeatZoomMode", bfx.get("zoomMode", "unit"))
            cfg.setdefault("coverBeatZoom", bfx.get("zoomStrength", 0.1))
            cfg.setdefault("coverBeatColorPulse", bfx.get("colorPulse", 0.35))
            cfg.setdefault("coverBeatGlow", bfx.get("glowStrength", 0.3))
            cfg.setdefault("coverBeatGlowColor", bfx.get("glowColor", "#D6B882"))
            cfg.setdefault("coverBeatThreshold", bfx.get("threshold", 0.1))
            cfg.setdefault("coverBeatPunch", bfx.get("punch", 1.25))
            cfg.setdefault("coverBeatSmooth", bfx.get("smooth", 0.38))
            cfg.setdefault("coverBeatShake", bfx.get("shakeStrength", 0.0))

        # Fade & Outro
        if fad:
            cfg.setdefault("fadeEnabled", bool(fad.get("enabled", True)))
            cfg.setdefault("fadeInSec", fad.get("fadeInSec", 2.2))
            cfg.setdefault("fadeOutSec", fad.get("fadeOutSec", 2.6))
            cfg.setdefault("fadeInBlurPx", fad.get("fadeInBlurPx", 32))
            cfg.setdefault("fadeOutSignature", fad.get("outroSignature", "Nordine GB"))

        # Liquid Glass
        if lgl:
            cfg.setdefault("liquidEnabled", bool(lgl.get("enabled", True)))
            cfg.setdefault("liquidBulge", lgl.get("bulge", lgl.get("refractionStrength", 0.18)))
            cfg.setdefault("liquidCa", lgl.get("chromaticAberration", 0.0025))
            cfg.setdefault("liquidSheen", lgl.get("specularIntensity", 0.15))
            cfg.setdefault("liquidNoiseAmp", lgl.get("noiseAmp", 0.07))
            cfg.setdefault("liquidRadius", lgl.get("radius", lgl.get("edgeThickness", 0.48)))

        # Optical 35mm
        if opt:
            opt_on = bool(opt.get("enabled", True))
            cfg.setdefault("bloomIntensity", opt.get("halationStrength", 0.1) if opt_on else 0.0)
            cfg.setdefault("bloomThreshold", opt.get("bloomThreshold", 0.85))
            cfg.setdefault("grainOpacity", opt.get("grainIntensity", 0.045) if opt_on else 0.0)
            cfg.setdefault("grainFps", opt.get("grainFps", 24))
            cfg.setdefault("grainBlendMode", opt.get("grainBlendMode", "overlay"))
            cfg.setdefault("vignetteStrength", opt.get("vignetteStrength", 0.12) if opt_on else 0.0)

        # Typography
        if typ:
            cfg.setdefault("latinFontFamily", typ.get("fontFamily", "Cinzel"))
            cfg.setdefault("arabicFontFamily", typ.get("arabicFontFamily", "Cairo"))
            base_px = float(typ.get("fontSizePx", 44))
            scale = float(typ.get("fontSizeScale", 1.0))
            cfg.setdefault("fontSize", round(base_px * scale, 2))
            cfg.setdefault("latinLetterSpacingEm", typ.get("letterSpacing", 0.12))
            cfg.setdefault("lineHeight", typ.get("lineHeight", 1.7))
            cfg.setdefault("latinUppercase", bool(typ.get("latinUppercase", True)))
            cfg.setdefault("textColor", typ.get("textColor", "#F2EFE9"))
            cfg.setdefault("inactiveOpacity", typ.get("dimWordOpacity", 0.35))
            cfg.setdefault("interruptScale", typ.get("interruptScale", 1.6))
            cfg.setdefault("interruptMarker", typ.get("interruptMarker", "*******"))
            cfg.setdefault("scrollDamping", typ.get("scrollDamping", 6.5))

    # Cues compatibility: editorial_liquid.py checks p["editorial_cues"], p["cues"], cfg["lines"]
    cues = p.get("editorial_cues") or p.get("cues") or p.get("timed_json") or cfg.get("lines")
    if cues:
        p["editorial_cues"] = cues
        p["cues"] = cues
        cfg["lines"] = cues

    # Bridge custom uploaded PNG frame key from cloudRenderMapper.ts
    if cfg.get("coverFrameImage") and not cfg.get("coverFrameFile"):
        cfg["coverFrameFile"] = cfg["coverFrameImage"]

    # Safety unit normalization even if passed directly in editorial_config
    if cfg.get("shiftDuration") is not None and float(cfg["shiftDuration"]) > 10.0:
        cfg["shiftDuration"] = round(float(cfg["shiftDuration"]) / 1000.0, 4)
    if cfg.get("coverFinalX") is not None and float(cfg["coverFinalX"]) > 1.5:
        cfg["coverFinalX"] = round(float(cfg["coverFinalX"]) / 100.0, 4)

    p["editorial_config"] = cfg
    return p


# =============================================================================
# 4. ENGINE LOADER & JOB HYDRATION
# =============================================================================

def load_editorial_engine(work_dir: Path, engine_path: Path):
    global WORK, PROJECT_ROOT, UPLOADS, OUTPUTS, JOBS_DIR, TMP_DIR, CACHE_DIR, FONTS_DIR
    WORK = work_dir.resolve()
    PROJECT_ROOT = WORK
    UPLOADS = WORK / "uploads"
    OUTPUTS = WORK / "outputs"
    JOBS_DIR = WORK / "jobs"
    TMP_DIR = WORK / "tmp"
    CACHE_DIR = WORK / "cache"
    FONTS_DIR = WORK / "fonts"
    for d in (UPLOADS, OUTPUTS, JOBS_DIR, TMP_DIR, CACHE_DIR, FONTS_DIR):
        d.mkdir(parents=True, exist_ok=True)

    _scan_fonts(force=True)

    spec = importlib.util.spec_from_file_location("editorial_liquid_engine", str(engine_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load engine module at {engine_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.bind_runtime(globals())
    return mod


def _fetch_job_payload(job_url: str, work_dir: Path) -> Dict[str, Any]:
    hf_token = os.environ.get("HF_TOKEN") or os.environ.get("HF_WRITE_TOKEN") or ""
    if Path(job_url).is_file():
        return json.loads(Path(job_url).read_text(encoding="utf-8"))
    dest = work_dir / "jobs" / "current_job.json"
    if dest.is_file():
        dest.unlink()
    _download_file(job_url, dest, token=hf_token)
    return json.loads(dest.read_text(encoding="utf-8"))


def _hydrate_remote_media(payload: Dict[str, Any], work_dir: Path) -> Dict[str, Any]:
    hf_token = os.environ.get("HF_TOKEN") or os.environ.get("HF_WRITE_TOKEN") or ""
    p = normalize_editorial_payload(payload)
    cfg = dict(p.get("editorial_config") or {})
    p["editorial_config"] = cfg

    def _pull(url_val: Any, prefix: str) -> str:
        s = str(url_val or "").strip()
        if not s:
            return ""
        if not (s.startswith("http://") or s.startswith("https://")):
            return s
        parsed = urllib.parse.urlparse(s)
        ext = Path(parsed.path).suffix or ".bin"
        h = hashlib.sha1(s.encode("utf-8")).hexdigest()[:12]
        local_p = work_dir / "uploads" / f"{prefix}_{h}{ext}"
        _download_file(s, local_p, token=hf_token, timeout=240)
        return str(local_p)

    for key, prefix in (("audio", "audio"), ("audio_path", "audio")):
        if p.get(key):
            p[key] = _pull(p[key], prefix)

    for key, prefix in (
        ("audioFile", "audio"),
        ("coverImage", "cover"),
        ("coverVideo", "cover_vid"),
        ("bgTexture", "bg"),
        ("coverOverlayFile", "overlay"),
        ("coverFrameFile", "frame"),
    ):
        if cfg.get(key):
            cfg[key] = _pull(cfg[key], prefix)

    return p


def _compute_total_frames(p: Dict[str, Any]) -> Tuple[int, int, float]:
    cfg = p.get("editorial_config") or {}
    fps = int(round(_xp_num(p.get("fps") if p.get("fps") is not None else cfg.get("fps"), 60.0, 24.0, 60.0)))
    preview = _xp_bool(p.get("preview", False))
    preview_sec = float(_xp_num(p.get("preview_sec") if p.get("preview_sec") is not None else cfg.get("previewSec"), 30.0, 1.0, 600.0))

    max_cue_end = 6.0
    for item in (p.get("editorial_cues") or p.get("cues") or cfg.get("lines") or []):
        if isinstance(item, dict):
            max_cue_end = max(max_cue_end, float(item.get("end") or 0.0) + 1.0)
    aud_path = str(p.get("audio") or p.get("audio_path") or cfg.get("audioFile") or "")
    aud_dur = float(xp_probe_media(aud_path).get("duration") or 0.0) if aud_path else 0.0
    total_dur = max(max_cue_end, aud_dur)
    if preview:
        total_dur = max(1.0, min(total_dur, preview_sec))
    return max(1, int(round(total_dur * fps))), fps, total_dur


# =============================================================================
# 5. HUGGING FACE UPLOAD & STATUS UPDATE
# =============================================================================

def upload_to_hf_dataset(local_path: Path, repo_id: str, path_in_repo: str) -> str:
    from huggingface_hub import HfApi  # type: ignore

    token = os.environ.get("HF_WRITE_TOKEN") or os.environ.get("HF_TOKEN")
    if not token:
        raise RuntimeError("Missing HF_WRITE_TOKEN environment variable")
    api = HfApi(token=token)
    api.upload_file(
        path_or_fileobj=str(local_path),
        path_in_repo=path_in_repo.lstrip("/"),
        repo_id=repo_id,
        repo_type="dataset",
        commit_message=f"Cloud render output: {path_in_repo}",
    )
    return f"https://huggingface.co/datasets/{repo_id}/resolve/main/{path_in_repo.lstrip('/')}"


def write_and_upload_status(
    work_dir: Path,
    repo_id: str,
    job_id: str,
    state: str,
    progress: int = 0,
    download_url: str = "",
    error: str = "",
    extra: Optional[Dict[str, Any]] = None,
    run_id: str = "",
) -> None:
    payload: Dict[str, Any] = {
        "job_id": job_id,
        "state": state,
        "progress": progress,
        "download_url": download_url,
        "error": error,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    eff_run_id = str(run_id or os.environ.get("GITHUB_RUN_ID") or "").strip()
    if eff_run_id:
        payload["github_run_id"] = eff_run_id
    if extra:
        payload.update(extra)
    st_file = work_dir / "jobs" / f"status_{job_id}.json"
    st_file.parent.mkdir(parents=True, exist_ok=True)
    st_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if repo_id and (os.environ.get("HF_WRITE_TOKEN") or os.environ.get("HF_TOKEN")):
        upload_to_hf_dataset(st_file, repo_id, f"cloud-renders/{job_id}/status.json")


# =============================================================================
# 6. CLI ENTRYPOINT
# =============================================================================

def main() -> int:
    ap = argparse.ArgumentParser(description="NL Editorial Studio Cloud Runner")
    ap.add_argument("--work-dir", default=".render_work")
    ap.add_argument("--engine-path", default="ass_studio/engines/editorial_liquid.py")
    ap.add_argument("--assets-base", default=DEFAULT_ASSETS_BASE)
    ap.add_argument("--hf-repo", default=os.environ.get("NL_HF_RENDERS_REPO", "Nordinegb/nl-studio-assets"))
    ap.add_argument("--job-url", default="")
    ap.add_argument("--job-id", default="")
    ap.add_argument("--run-id", default="")
    ap.add_argument("--sync-assets", action="store_true")
    ap.add_argument("--plan", action="store_true")
    ap.add_argument("--render-slice", action="store_true")
    ap.add_argument("--concat-and-upload", action="store_true")
    ap.add_argument("--mark-failed", default="")
    ap.add_argument("--slice-index", type=int, default=0)
    ap.add_argument("--total-slices", type=int, default=12)
    ap.add_argument("--slices-dir", default="")
    args = ap.parse_args()

    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    if args.mark_failed:
        write_and_upload_status(
            work_dir, args.hf_repo, args.job_id or "unknown",
            state="failed", progress=0, error=args.mark_failed,
        )
        return 0

    if args.sync_assets:
        sync_studio_assets(work_dir, assets_base=args.assets_base)
        return 0

    if not args.job_url:
        raise SystemExit("--job-url is required")

    raw_payload = _fetch_job_payload(args.job_url, work_dir)
    job_id = str(args.job_id or raw_payload.get("job_id") or "ed_cloud")
    p = _hydrate_remote_media(raw_payload, work_dir)

    def _compute_smart_autoscaling_slices(dur_sec: float, total_frames: int, quality: str, requested_max: int) -> int:
        """
        Smart Auto-Scaling Matrix Planner (1..12 GitHub Actions runners):
        - Leaves >=8 of 20 account runners free for Converter/VidEdit/AudioEdit/Standby.
        - Enforces >=60 frames per slice so short clips never produce empty/tiny chunks.
        """
        q = str(quality or "1080p").lower()
        is_hi_res = q in ("1440p", "4k")
        if dur_sec <= 20.0 or total_frames < 180:
            target = 1
        elif dur_sec <= 60.0:
            target = 4 if is_hi_res else 2
        elif dur_sec <= 150.0:
            target = 8 if is_hi_res else 4
        elif dur_sec <= 300.0:
            target = 12 if is_hi_res else 8
        else:
            target = 12
        # Hard guard: at least 60 frames per slice & never exceed 12
        max_by_frames = max(1, total_frames // 60)
        cap = max(1, min(12, requested_max if requested_max > 0 else 12, max_by_frames))
        return max(1, min(cap, target))

    if args.plan:
        total_frames, fps, total_dur = _compute_total_frames(p)
        q_res = str(p.get("quality") or (p.get("editorial_config") or {}).get("quality") or "1080p").lower()
        req_slices = int(args.total_slices) if int(args.total_slices) > 0 else 12
        slices = _compute_smart_autoscaling_slices(total_dur, total_frames, q_res, req_slices)
        plan = {
            "job_id": job_id,
            "total_frames": total_frames,
            "fps": fps,
            "duration_sec": round(total_dur, 3),
            "slices": slices,
            "matrix": list(range(slices)),
        }
        print(json.dumps(plan))
        write_and_upload_status(
            work_dir, args.hf_repo, job_id,
            state="rendering", progress=25,
            extra={"total_frames": total_frames, "fps": fps, "slices": slices},
        )
        return 0

    if args.render_slice:
        mod = load_editorial_engine(work_dir, Path(args.engine_path).resolve())
        total_frames, fps, _ = _compute_total_frames(p)
        n_slices = max(1, int(args.total_slices))
        idx = max(0, min(n_slices - 1, int(args.slice_index)))
        f0 = int(round(total_frames * idx / n_slices))
        f1 = int(round(total_frames * (idx + 1) / n_slices))
        if idx == n_slices - 1:
            f1 = total_frames

        p["_cluster_frame_start"] = f0
        p["_cluster_frame_end"] = max(f0 + 1, f1)
        p["_cluster_node_index"] = idx
        p["_cluster_video_only"] = True

        if idx == 0:
            _LIVE_TEL_STATE.update({
                "enabled": True,
                "work_dir": work_dir,
                "hf_repo": args.hf_repo,
                "job_id": job_id,
                "last_push_ts": 0.0,
                "last_pct": 25,
                "slices": n_slices,
                "global_total_frames": total_frames,
            })
            write_and_upload_status(
                work_dir, args.hf_repo, job_id,
                state="rendering", progress=28,
                extra={"slices": n_slices, "total_frames": total_frames},
            )
        job = {"id": job_id, "log": [], "files": []}
        t_start = time.time()
        out_file = mod.render_editorial_liquid_video(job, p)
        if idx == 0:
            _LIVE_TEL_STATE["enabled"] = False
        elapsed = round(time.time() - t_start, 2)
        target_slice = work_dir / "outputs" / f"slice_{idx:02d}.mp4"
        if Path(out_file).resolve() != target_slice.resolve():
            shutil.copy2(out_file, target_slice)
        print(f"[slice {idx}/{n_slices}] frames={f0}..{f1} done in {elapsed}s -> {target_slice}")
        return 0

    if args.concat_and_upload:
        write_and_upload_status(
            work_dir, args.hf_repo, job_id,
            state="rendering", progress=85,
            extra={"stage": "concat_and_mux"},
        )
        slices_dir = Path(args.slices_dir).resolve()
        slice_files = sorted(slices_dir.rglob("slice_*.mp4"))
        if not slice_files:
            raise RuntimeError(f"No slice_*.mp4 files found under {slices_dir}")

        concat_list = work_dir / "tmp" / f"concat_{job_id}.txt"
        concat_list.parent.mkdir(parents=True, exist_ok=True)
        concat_list.write_text(
            "\n".join(f"file '{sf.resolve()}'" for sf in slice_files) + "\n",
            encoding="utf-8",
        )
        merged_video = work_dir / "tmp" / f"merged_{job_id}.mp4"
        res = subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_list),
                "-c:v", "copy", str(merged_video),
            ],
            capture_output=True, text=True, timeout=600,
        )
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg concat failed: {res.stderr[-800:]}")

        aud_path = str(p.get("audio") or p.get("audio_path") or (p.get("editorial_config") or {}).get("audioFile") or "")
        cfg_ed = p.get("editorial_config") or {}
        req_codec = str(p.get("video_codec") or cfg_ed.get("cloudVideoCodec") or "hevc").strip().lower()
        q_res = str(p.get("quality") or cfg_ed.get("quality") or "1080p").lower()
        final_mp4 = work_dir / "outputs" / f"NL_Editorial_{job_id}.mp4"

        if req_codec in ("hevc", "h265", "x265"):
            write_and_upload_status(
                work_dir, args.hf_repo, job_id,
                state="rendering", progress=88,
                extra={"stage": "ضغط استوديو فائق الكفاءة (H.265 HEVC) + دمج الصوت..."},
            )
            hevc_max = {"720p": "4500k", "1080p": "8500k", "1440p": "14M", "4k": "22M"}.get(q_res, "8500k")
            hevc_buf = {"720p": "9000k", "1080p": "17M", "1440p": "28M", "4k": "44M"}.get(q_res, "17M")
            hevc_cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(merged_video),
            ]
            if aud_path and Path(aud_path).is_file():
                hevc_cmd.extend(["-i", str(aud_path), "-map", "0:v:0", "-map", "1:a:0"])
            else:
                hevc_cmd.extend(["-map", "0:v:0"])
            hevc_cmd.extend([
                "-c:v", "libx265", "-preset", "medium", "-crf", "22",
                "-maxrate", hevc_max, "-bufsize", hevc_buf,
                "-pix_fmt", "yuv420p", "-tag:v", "hvc1",
                "-x265-params", "log-level=error",
            ])
            if aud_path and Path(aud_path).is_file():
                hevc_cmd.extend(["-c:a", "aac", "-b:a", "320k", "-ar", "48000", "-shortest"])
            hevc_cmd.extend(["-movflags", "+faststart", str(final_mp4)])
            rc_h, err_h = _run_cancellable_ffmpeg(hevc_cmd, timeout=3600.0)
            if rc_h != 0 or not final_mp4.is_file():
                print(f"[warn] libx265 fallback to H.264 copy (rc={rc_h}): {err_h[-400:]}", file=sys.stderr)
                xp_finalize_mux(merged_video, aud_path, final_mp4, audio_bitrate="320k")
        else:
            xp_finalize_mux(merged_video, aud_path, final_mp4, audio_bitrate="320k")

        size_mb = round(final_mp4.stat().st_size / (1024 * 1024), 2)
        write_and_upload_status(
            work_dir, args.hf_repo, job_id,
            state="rendering", progress=91,
            extra={"stage": "تجهيز نسخة المعاينة الخفيفة للبث الفوري...", "size_mb": size_mb},
        )
        preview_mp4 = work_dir / "outputs" / f"NL_Editorial_{job_id}_preview.mp4"
        preview_url = ""
        preview_size_mb = 0.0
        try:
            prev_res = subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(final_mp4),
                    "-vf", "scale=-2:720:force_original_aspect_ratio=decrease",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
                    "-maxrate", "2200k", "-bufsize", "4400k",
                    "-pix_fmt", "yuv420p", "-profile:v", "main",
                    "-c:a", "aac", "-b:a", "128k", "-ar", "48000",
                    "-movflags", "+faststart",
                    str(preview_mp4),
                ],
                capture_output=True, text=True, timeout=600,
            )
            if prev_res.returncode == 0 and preview_mp4.is_file() and preview_mp4.stat().st_size > 1000:
                preview_size_mb = round(preview_mp4.stat().st_size / (1024 * 1024), 2)
        except Exception as exc:
            print(f"[warn] preview transcode skipped: {exc}", file=sys.stderr)

        write_and_upload_status(
            work_dir, args.hf_repo, job_id,
            state="rendering", progress=95,
            extra={"stage": "رفع النسخة الأصلية ونسخة المعاينة...", "size_mb": size_mb},
        )
        download_url = upload_to_hf_dataset(
            final_mp4, args.hf_repo, f"cloud-renders/{job_id}/{final_mp4.name}"
        )
        if preview_mp4.is_file() and preview_size_mb > 0:
            preview_url = upload_to_hf_dataset(
                preview_mp4, args.hf_repo, f"cloud-renders/{job_id}/{preview_mp4.name}"
            )
        write_and_upload_status(
            work_dir, args.hf_repo, job_id,
            state="completed", progress=100, download_url=download_url,
            extra={
                "filename": final_mp4.name,
                "size_mb": size_mb,
                "preview_url": preview_url or download_url,
                "preview_size_mb": preview_size_mb or size_mb,
            },
        )
        print(f"[done] uploaded {final_mp4.name} ({size_mb} MB) -> {download_url}")
        return 0

    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
