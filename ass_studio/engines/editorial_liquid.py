#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ASS Studio — Extracted Modular Rendering Engine (Minimalist Editorial + Liquid Glass + Modes 5-18 Renderer).
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import math
import os
from pathlib import Path
import posixpath
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib
import urllib.parse
import urllib.request
import uuid
import wave
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORK = PROJECT_ROOT
UPLOADS = WORK / "uploads"
OUTPUTS = WORK / "outputs"
JOBS_DIR = WORK / "jobs"
TMP_DIR = WORK / "tmp"
CACHE_DIR = WORK / "cache"
IS_COLAB = Path("/content").is_dir() and os.access("/content", os.W_OK)
FONTS_DIR = None


def bind_runtime(ns: dict) -> None:
    """Binds live runtime paths, caches, and helpers from the host ass.py namespace."""
    g = globals()
    skip = {"__name__", "__file__", "__doc__", "__package__", "__loader__", "__spec__", "__all__", "bind_runtime"}
    own_exports = set(g.get("__all__", ()))
    for k, v in ns.items():
        if k in skip:
            continue
        if k not in own_exports or k in (
            "PROJECT_ROOT", "WORK", "UPLOADS", "OUTPUTS", "JOBS_DIR", "TMP_DIR", "CACHE_DIR",
            "RENDERS_DIR", "PREVIEWS_DIR", "IS_COLAB", "FONTS_DIR", "StudioHandler",
            "_FONT_REGISTRY", "_XP_PIL_FONT_CACHE", "_XP_FONT_AR_CACHE",
        ):
            g[k] = v
    # Refresh derived roots if WORK changed (e.g., on Colab)
    if "XP_REPOS_ROOT" in g:
        for _cand in (
            g["WORK"] / "xp_repos", g["PROJECT_ROOT"] / "xp_repos",
            g["WORK"] / "xp_repos_synced", g["PROJECT_ROOT"] / "xp_repos_synced",
            Path("/content/ASS_Studio/xp_repos"), Path("/content/ASS_Studio/xp_repos_synced"),
        ):
            if _cand.is_dir():
                g["XP_REPOS_ROOT"] = _cand
                break
    if "RETRO_WEB_ASSETS_ROOT" in g and "_retro_refresh_asset_roots" in g:
        try:
            g["_retro_refresh_asset_roots"]()
        except Exception:
            pass


# =============================================================================
# MINIMALIST EDITORIAL LYRIC VIDEO + LIQUID GLASS ENGINE (LOCAL CPU + COLAB GPU)
# =============================================================================

def _editorial_normalize_hex(val: str, fallback: str = "#050507") -> str:
    s = str(val or "").strip()
    if not s:
        return fallback
    if not s.startswith("#"):
        s = "#" + s
    if re.fullmatch(r"#[0-9a-fA-F]{3}", s):
        s = "#" + "".join(ch * 2 for ch in s[1:])
    if re.fullmatch(r"#[0-9a-fA-F]{6}", s):
        return s.upper()
    return fallback


def _editorial_hex_to_rgb(hex_str: str) -> tuple[int, int, int]:
    h = _editorial_normalize_hex(hex_str, "#050507")[1:]
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _editorial_rel_luma(hex_str: str) -> float:
    r, g, b = _editorial_hex_to_rgb(hex_str)
    vals = []
    for c in (r, g, b):
        v = c / 255.0
        vals.append(v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4)
    return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]


def _editorial_smoothstep(e0: float, e1: float, x: float) -> float:
    if e1 <= e0:
        return 1.0 if x >= e1 else 0.0
    t = max(0.0, min(1.0, (x - e0) / (e1 - e0)))
    return t * t * (3.0 - 2.0 * t)


def _editorial_cubic_bezier(x1: float, y1: float, x2: float, y2: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ax = 3.0 * x1 - 3.0 * x2 + 1.0
    bx = 3.0 * x2 - 6.0 * x1
    cx = 3.0 * x1
    ay = 3.0 * y1 - 3.0 * y2 + 1.0
    by = 3.0 * y2 - 6.0 * y1
    cy = 3.0 * y1
    t = x
    for _ in range(7):
        xt = ((ax * t + bx) * t + cx) * t - x
        if abs(xt) < 1e-6:
            break
        dx = (3.0 * ax * t + 2.0 * bx) * t + cx
        if abs(dx) < 1e-6:
            break
        t = max(0.0, min(1.0, t - xt / dx))
    return ((ay * t + by) * t + cy) * t


def _editorial_extract_interrupt_tag(text: str) -> tuple[str, str]:
    t = str(text or "").strip()
    mode = "roll"
    if re.search(r"^\s*\[interrupt\]|\[interrupt\]\s*$", t, flags=re.IGNORECASE):
        mode = "interrupt"
        t = re.sub(r"\[interrupt\]", "", t, flags=re.IGNORECASE).strip()
    elif re.match(r"^\*{3,}\s*.+?\s*\*{3,}$", t):
        mode = "interrupt"
        t = re.sub(r"^\*+\s*|\s*\*+$", "", t).strip()
    return t, mode


def _editorial_build_uniform_words(text: str, s: float, e: float) -> list[dict]:
    ws = [w for w in str(text or "").strip().split() if w]
    if not ws:
        return []
    dur = max(0.12, float(e) - float(s))
    tot_w = sum(max(2, len(w)) for w in ws) or len(ws)
    cur = float(s)
    out = []
    for i, w in enumerate(ws):
        frac = max(2, len(w)) / float(tot_w)
        w_end = float(e) if i == len(ws) - 1 else min(float(e), cur + dur * frac)
        out.append({"text": w, "start": round(cur, 3), "end": round(max(cur + 0.04, w_end), 3)})
        cur = w_end
    return out


def _editorial_sanitize_char_colors(
    raw_cc,
    text_len: int,
    default_hex: Optional[str] = None,
) -> Optional[list]:
    """
    Validates & normalizes a per-character color list (length == text_len) containing '#RRGGBB' or None.
    Returns None if empty, invalid, or identical to default_hex everywhere (zero overhead fast path).
    """
    if text_len <= 0 or not isinstance(raw_cc, (list, tuple)) or not raw_cc:
        return None
    def_norm = _editorial_normalize_hex(default_hex, "") if default_hex else ""
    out: list[Optional[str]] = [None] * text_len
    has_override = False
    lim = min(len(raw_cc), text_len)
    for i in range(lim):
        v = raw_cc[i]
        if not isinstance(v, str) or not v.strip():
            continue
        nh = _editorial_normalize_hex(v, "")
        if not nh:
            continue
        if def_norm and nh == def_norm:
            continue
        out[i] = nh
        has_override = True
    return out if has_override else None


def _parse_editorial_cues(p: dict, cfg: dict) -> list[dict]:
    """Parses Word-Level Editorial JSON (preserving line_id, mode='roll'|'interrupt', & per-char/word char_colors), timed_words.json, ASS/SRT/VTT/LRC or plain text."""
    def _norm_items(raw_list):
        norm = []
        for idx, it in enumerate(raw_list):
            if not isinstance(it, dict):
                continue
            raw_ws = it.get("words") if isinstance(it.get("words"), list) else []
            norm_ws = []
            for w in raw_ws:
                if not isinstance(w, dict):
                    continue
                wt = str(w.get("text") if w.get("text") is not None else (w.get("word") or "")).strip()
                if not wt:
                    continue
                try:
                    ws = float(w.get("start"))
                except Exception:
                    continue
                try:
                    we = float(w.get("end"))
                except Exception:
                    we = ws + 0.35
                w_item = {"text": wt, "start": ws, "end": max(ws + 0.05, we)}
                w_cc = _editorial_sanitize_char_colors(w.get("char_colors"), len(wt))
                if w_cc is None and isinstance(w.get("color"), str) and w.get("color").strip():
                    wc_hex = _editorial_normalize_hex(w.get("color"), "")
                    if wc_hex:
                        w_cc = [wc_hex] * len(wt)
                if w_cc is not None:
                    w_item["char_colors"] = w_cc
                norm_ws.append(w_item)
            s_val = it.get("start")
            e_val = it.get("end")
            if s_val is None and norm_ws:
                s_val = norm_ws[0]["start"]
            if e_val is None and norm_ws:
                e_val = norm_ws[-1]["end"]
            try:
                s = float(s_val if s_val is not None else 0.0)
            except Exception:
                s = 0.0
            try:
                e = max(s + 0.25, float(e_val if e_val is not None else (s + 2.0)))
            except Exception:
                e = s + 2.0
            raw_txt = str(it.get("text") or it.get("line") or " ".join(w["text"] for w in norm_ws)).strip()
            clean_txt, tag_mode = _editorial_extract_interrupt_tag(raw_txt)
            mode = "interrupt" if str(it.get("mode") or tag_mode).strip().lower() == "interrupt" else "roll"
            if not clean_txt and not norm_ws:
                continue
            if not norm_ws:
                norm_ws = _editorial_build_uniform_words(clean_txt, s, e)
            cue_txt = clean_txt or " ".join(w["text"] for w in norm_ws)
            cue_obj = {
                "line_id": int(it.get("line_id") or (idx + 1)),
                "idx": len(norm),
                "mode": mode,
                "start": s,
                "end": e,
                "text": cue_txt,
                "words": norm_ws,
            }
            cue_cc = _editorial_sanitize_char_colors(it.get("char_colors"), len(cue_txt))
            if cue_cc is None and isinstance(it.get("color"), str) and it.get("color").strip():
                cc_hex = _editorial_normalize_hex(it.get("color"), "")
                if cc_hex:
                    cue_cc = [cc_hex] * len(cue_txt)
            if cue_cc is not None:
                cue_obj["char_colors"] = cue_cc
            norm.append(cue_obj)
        norm.sort(key=lambda c: c["start"])
        for i, c in enumerate(norm):
            c["idx"] = i
        return norm

    direct_cues = cfg.get("lines") or p.get("cues") or p.get("editorial_cues") or []
    if isinstance(direct_cues, list) and direct_cues:
        res = _norm_items(direct_cues)
        if res:
            return res

    raw_t = str(p.get("raw_text") or "").strip()
    sub_spec = p.get("ass") or p.get("text") or p.get("subtitles") or ""
    sub_ext = ""
    if not raw_t and sub_spec:
        try:
            rf = xp_resolve_exact_asset(sub_spec) or ""
        except Exception:
            rf = ""
        if not rf:
            rf = resolve_file(sub_spec) or ""
        if rf and Path(rf).is_file():
            sub_ext = Path(rf).suffix.lower()
            raw_t = Path(rf).read_text(encoding="utf-8", errors="replace")

    if raw_t:
        stripped = raw_t.lstrip("\ufeff \t\r\n")
        if sub_ext == ".json" or stripped.startswith(("{", "[")):
            try:
                obj = json.loads(stripped)
                if isinstance(obj, list):
                    arr = obj
                elif isinstance(obj, dict):
                    arr = obj.get("lines") or obj.get("items") or obj.get("segments") or obj.get("subtitles") or ([obj] if obj.get("words") else [])
                else:
                    arr = []
                res = _norm_items(arr)
                if res:
                    return res
            except Exception:
                pass

    # Fallback to _parse_retro_cues (supports ASS \k, SRT, VTT, LRC, plain text) and extract [interrupt] / *** tags
    base_cues = _parse_retro_cues(p, cfg)
    out = []
    for idx, c in enumerate(base_cues):
        clean_txt, tag_mode = _editorial_extract_interrupt_tag(str(c.get("text") or ""))
        mode = "interrupt" if str(c.get("mode") or tag_mode).lower() == "interrupt" else "roll"
        s = float(c.get("start") or 0.0)
        e = max(s + 0.25, float(c.get("end") or (s + 2.0)))
        ws = c.get("words") if isinstance(c.get("words"), list) and c.get("words") else _editorial_build_uniform_words(clean_txt, s, e)
        if clean_txt:
            cue_item = {
                "line_id": int(c.get("line_id") or (idx + 1)),
                "idx": len(out),
                "mode": mode,
                "start": s,
                "end": e,
                "text": clean_txt,
                "words": ws,
            }
            cue_cc = _editorial_sanitize_char_colors(c.get("char_colors"), len(clean_txt))
            if cue_cc is not None:
                cue_item["char_colors"] = cue_cc
            out.append(cue_item)
    return out


def _editorial_find_system_serif_font(require_arabic: bool = False) -> str:
    """Locates the highest-quality installed high-contrast Editorial Serif font (Latin or Arabic)."""
    if require_arabic:
        candidates = [
            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-SemiBold.ttf",
            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Medium.ttf",
            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
            "/usr/share/fonts/truetype/amiri/Amiri-Regular.ttf",
            "/usr/share/fonts/truetype/amiri/Amiri-Bold.ttf",
            "/usr/share/fonts/opentype/amiri/Amiri-Regular.otf",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-SemiBold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    else:
        candidates = [
            "/usr/share/fonts/truetype/noto/NotoSerif-SemiBold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSerif-Medium.ttf",
            "/usr/share/fonts/truetype/noto/NotoSerif-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSerif-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
        ]
    for cp in candidates:
        if Path(cp).is_file():
            return cp
    # Search WORK/fonts and UPLOADS for uploaded editorial serif fonts
    keywords = ("naskh", "amiri", "scheherazade", "cairo", "arabic") if require_arabic else ("cinzel", "cormorant", "playfair", "notoserif", "serif", "georgia")
    for root in (WORK / "fonts", UPLOADS):
        if root.is_dir():
            for fp in sorted(root.rglob("*")):
                if fp.is_file() and fp.suffix.lower() in (".ttf", ".otf"):
                    low = fp.name.lower()
                    if any(kw in low for kw in keywords):
                        if (not require_arabic) or _xp_font_supports_arabic(str(fp)):
                            return str(fp)
    return ""


_EDITORIAL_FONT_EXTS = (".ttf", ".otf", ".ttc")


def _editorial_font_search_roots() -> list:
    """All font roots used locally and on Colab (staged fonts, Drive vault, system)."""
    roots = [
        WORK / "fonts",
        PROJECT_ROOT / "fonts",
        WORK / "editorial_assets" / "fonts",
        PROJECT_ROOT / "editorial_assets" / "fonts",
        UPLOADS,
        UPLOADS / "fonts",
        WORK / "drive_vault" / "fonts",
        Path("/content/ASS_Studio/fonts"),
        Path("/content/ASS_Studio/drive_vault/fonts"),
        Path("/content/drive/MyDrive/ASS_Studio/fonts"),
        Path("/usr/local/share/fonts/ass_studio"),
        Path.home() / ".fonts",
        Path.home() / ".local" / "share" / "fonts",
        Path("/usr/local/share/fonts"),
        Path("/usr/share/fonts"),
    ]
    out, seen = [], set()
    for r in roots:
        try:
            k = str(r.resolve()) if r.exists() else str(r)
        except Exception:
            k = str(r)
        if k in seen:
            continue
        seen.add(k)
        try:
            if r.is_dir():
                out.append(r)
        except Exception:
            continue
    return out


def _editorial_iter_font_files(root: Path):
    try:
        for fp in sorted(root.rglob("*")):
            if fp.suffix.lower() in _EDITORIAL_FONT_EXTS and fp.is_file():
                yield fp
    except Exception:
        return


def _editorial_font_weight_rank(stem: str) -> int:
    """Lower is better: Regular/Medium/SemiBold first, Light/Black/Condensed last."""
    s = re.sub(r"[^a-z]+", "", str(stem or "").lower())
    if "regular" in s or s.endswith("book"):
        return 0
    if "medium" in s:
        return 1
    if "semibold" in s or "demibold" in s:
        return 2
    if "extrabold" in s or "ultrabold" in s or "black" in s or "heavy" in s:
        return 5
    if "bold" in s:
        return 3
    if "light" in s or "condensed" in s or "narrow" in s or "hairline" in s:
        return 6
    return 1


def _editorial_resolve_font_pair(cfg: dict) -> tuple[str, str]:
    """Resolves independent Latin Serif & Arabic Serif font paths for Minimalist Editorial dual-script pairing."""
    lat_fam = str(cfg.get("latinFontFamily") or "Cinzel").strip()
    lat_id = str(cfg.get("latinFontId") or "").strip()
    lat_pref = str(cfg.get("resolvedLatinFontFile") or cfg.get("latinFontFile") or "").strip()

    ar_fam = str(cfg.get("arabicFontFamily") or "Noto Naskh Arabic").strip()
    ar_id = str(cfg.get("arabicFontId") or "").strip()
    ar_pref = str(cfg.get("resolvedArabicFontFile") or cfg.get("arabicFontFile") or "").strip()

    def _pick(fam: str, fid: str, pref: str, need_ar: bool) -> str:
        # 1. Exact registry font_id
        if fid:
            if not _FONT_REGISTRY:
                try:
                    _scan_fonts(force=False)
                except Exception:
                    pass
            rp = _FONT_REGISTRY.get(fid)
            if rp and Path(rp).is_file():
                if (not need_ar) or _xp_font_supports_arabic(rp):
                    return str(rp)
        # 2. Explicit uploaded filename
        if pref:
            pn = Path(pref).name
            cands = [Path(pref)] + [r / pn for r in _editorial_font_search_roots()]
            for cand in cands:
                try:
                    if cand.is_file():
                        if (not need_ar) or _xp_font_supports_arabic(str(cand)):
                            return str(cand)
                except Exception:
                    continue
        # 3. Direct family match in WORK/fonts / vaults / system fonts (deterministic ordering)
        norm_fam = re.sub(r"[^a-z0-9]+", "", fam.lower())
        if norm_fam:
            bad_kw = ("italic", "thin", "extralight", "extracondensed", "devanagari", "hebrew", "tamil", "thai", "georgian", "armenian", "bengali", "khmer")
            for root in _editorial_font_search_roots():
                hits = []
                for fp in _editorial_iter_font_files(root):
                    bn = re.sub(r"[^a-z0-9]+", "", fp.stem.lower())
                    if norm_fam in bn and not any(bad in bn for bad in bad_kw):
                        hits.append(fp)
                for fp in sorted(hits, key=lambda p: (_editorial_font_weight_rank(p.stem), len(p.stem), p.name.lower())):
                    if (not need_ar) or _xp_font_supports_arabic(str(fp)):
                        return str(fp)
        # 4. System editorial serif fallback before generic sans-serif
        sys_serif = _editorial_find_system_serif_font(require_arabic=need_ar)
        if sys_serif and Path(sys_serif).is_file():
            return sys_serif
        # 5. Global ass.py resolver fallback
        return resolve_xp_font_path(fam, bold=False, require_arabic=need_ar, preferred_file=pref, font_id=fid)

    lat_path = _pick(lat_fam, lat_id, lat_pref, need_ar=False)
    ar_path = _pick(ar_fam, ar_id, ar_pref, need_ar=True)
    return lat_path, ar_path


def _editorial_create_default_cover(side_px: int, latin_font_path: str = "") -> "np.ndarray":
    """Generates the minimalist dark editorial default 1:1 album cover matching the browser preview."""
    from PIL import Image, ImageDraw
    import numpy as np

    s = max(256, int(side_px))
    yy, xx = np.mgrid[0:s, 0:s].astype(np.float32) / float(s)
    diag = (xx + yy) * 0.5
    r = np.where(diag < 0.5, 24.0 + (13.0 - 24.0) * (diag * 2.0), 13.0 + (30.0 - 13.0) * ((diag - 0.5) * 2.0))
    g = np.where(diag < 0.5, 21.0 + (12.0 - 21.0) * (diag * 2.0), 12.0 + (23.0 - 12.0) * ((diag - 0.5) * 2.0))
    b = np.where(diag < 0.5, 30.0 + (18.0 - 30.0) * (diag * 2.0), 18.0 + (18.0 - 18.0) * ((diag - 0.5) * 2.0))
    rad = np.hypot(xx - 0.5, yy - 0.472)
    glow = np.clip(1.0 - rad / 0.45, 0.0, 1.0) ** 1.8
    r = np.clip(r + glow * 214.0 * 0.22, 0, 255)
    g = np.clip(g + glow * 184.0 * 0.22, 0, 255)
    b = np.clip(b + glow * 130.0 * 0.22, 0, 255)
    rgb = np.stack([r, g, b], axis=-1).astype(np.uint8)
    im = Image.fromarray(rgb, mode="RGB").convert("RGBA")
    ov = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    dr = ImageDraw.Draw(ov)
    pad = max(12, int(round(s * (42.0 / 720.0))))
    lw = max(1, int(round(s / 360.0)))
    dr.rectangle([pad, pad, s - pad, s - pad], outline=(242, 239, 233, 58), width=lw)
    c = s // 2
    r1 = int(round(s * (170.0 / 720.0)))
    r2 = int(round(s * (118.0 / 720.0)))
    dr.ellipse([c - r1, c - r1, c + r1, c + r1], outline=(214, 184, 130, 108), width=lw)
    dr.ellipse([c - r2, c - r2, c + r2, c + r2], outline=(242, 239, 233, 36), width=lw)
    f_big = _xp_get_pil_font(latin_font_path, max(18, int(round(s * (44.0 / 720.0)))))
    f_sub = _xp_get_pil_font(latin_font_path, max(11, int(round(s * (18.0 / 720.0)))))
    for txt, fnt, y_frac, col in (
        ("EDITION NO. I", f_big, 345.0 / 720.0, (242, 239, 233, 255)),
        ("LIQUID GLASS  •  35MM", f_sub, 396.0 / 720.0, (214, 184, 130, 218)),
    ):
        bb = dr.textbbox((0, 0), txt, font=fnt)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        dr.text((c - tw * 0.5 - bb[0], s * y_frac - th * 0.5 - bb[1]), txt, font=fnt, fill=col)
    out = Image.alpha_composite(im, ov).convert("RGB")
    return np.asarray(out, dtype=np.uint8)


def _editorial_load_image_rgb(spec: str) -> Optional["np.ndarray"]:
    from PIL import Image, ImageOps
    import numpy as np

    rp = _editorial_resolve_media_path(spec)
    if not rp or not Path(rp).is_file():
        return None

    def _pil_to_rgb_arr(raw_im) -> "np.ndarray":
        im = ImageOps.exif_transpose(raw_im)
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (5, 5, 7, 255))
            im = Image.alpha_composite(bg, rgba).convert("RGB")
        else:
            im = im.convert("RGB")
        return np.asarray(im, dtype=np.uint8).copy()

    try:
        with Image.open(rp) as raw_im:
            return _pil_to_rgb_arr(raw_im)
    except Exception:
        pass

    # Fallback via FFmpeg for exotic static formats (e.g., HEIC/HEIF/AVIF/EXR/JPEG2000/PSD)
    try:
        pr = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-i", str(rp), "-frames:v", "1",
                "-f", "image2pipe", "-vcodec", "png", "-",
            ],
            capture_output=True,
            timeout=30,
        )
        if pr.returncode == 0 and pr.stdout:
            with Image.open(io.BytesIO(pr.stdout)) as raw_im:
                return _pil_to_rgb_arr(raw_im)
    except Exception:
        pass
    return None


def _editorial_crop_square_rgb(rgb: "np.ndarray", side_px: int) -> "np.ndarray":
    from PIL import Image
    import numpy as np

    h, w = rgb.shape[:2]
    side = min(h, w)
    x0 = (w - side) // 2
    y0 = (h - side) // 2
    sq = rgb[y0:y0 + side, x0:x0 + side]
    if sq.shape[0] != side_px:
        im = Image.fromarray(sq, mode="RGB").resize((side_px, side_px), Image.Resampling.LANCZOS)
        return np.asarray(im, dtype=np.uint8)
    return np.ascontiguousarray(sq)


def _editorial_gaussian_blur_rgb(rgb: "np.ndarray", radius_px: float) -> "np.ndarray":
    from PIL import Image, ImageFilter
    import numpy as np

    r = float(radius_px)
    if r <= 0.4:
        return rgb
    h, w = rgb.shape[:2]
    # Fast mathematically equivalent downsampled Gaussian blur for large radii (e.g. 60px)
    if r >= 12.0 and min(w, h) >= 360:
        ds = 4 if r >= 28.0 else 2
        sw, sh = max(32, w // ds), max(32, h // ds)
        im_small = Image.fromarray(rgb, mode="RGB").resize((sw, sh), Image.Resampling.BILINEAR)
        im_small = im_small.filter(ImageFilter.GaussianBlur(radius=r / float(ds)))
        im_out = im_small.resize((w, h), Image.Resampling.BILINEAR)
        return np.asarray(im_out, dtype=np.uint8)
    im = Image.fromarray(rgb, mode="RGB").filter(ImageFilter.GaussianBlur(radius=r))
    return np.asarray(im, dtype=np.uint8)


def _editorial_build_background(W: int, H: int, cfg: dict, cover_sq_rgb: "np.ndarray", custom_bg_rgb: Optional["np.ndarray"]) -> "np.ndarray":
    """Composes the base background canvas (custom solid HEX + optional blurred cover or custom image texture)."""
    from PIL import Image, ImageEnhance
    import numpy as np

    bg_r, bg_g, bg_b = _editorial_hex_to_rgb(cfg.get("bgColor") or "#050507")
    base = np.empty((H, W, 3), dtype=np.float32)
    base[:, :, 0] = bg_r
    base[:, :, 1] = bg_g
    base[:, :, 2] = bg_b

    tex_mode = str(cfg.get("bgTextureMode") or "cover_blur").strip().lower()
    tex_op = max(0.0, min(0.65, float(_xp_num(cfg.get("bgTextureOpacity"), 0.06, 0.0, 0.65))))
    if tex_mode == "solid" or tex_op <= 0.0005:
        return np.clip(base, 0, 255).astype(np.uint8)

    src = custom_bg_rgb if (tex_mode == "custom_image" and custom_bg_rgb is not None) else cover_sq_rgb
    if src is None:
        return np.clip(base, 0, 255).astype(np.uint8)

    S = H / 1080.0
    sh, sw = src.shape[:2]
    sc = max(W / float(sw), H / float(sh)) * 1.12
    dw, dh = max(W, int(round(sw * sc))), max(H, int(round(sh * sc)))
    im_cov = Image.fromarray(src, mode="RGB").resize((dw, dh), Image.Resampling.BILINEAR)
    cx0 = (dw - W) // 2
    cy0 = (dh - H) // 2
    im_cov = im_cov.crop((cx0, cy0, cx0 + W, cy0 + H))
    if tex_mode == "custom_image":
        im_cov = ImageEnhance.Contrast(im_cov).enhance(0.75)
        im_cov = ImageEnhance.Brightness(im_cov).enhance(0.72)
        blur_px = max(0.0, 14.0 * S)
    else:
        blur_px = max(0.0, float(_xp_num(cfg.get("bgBlurPx"), 60.0, 0.0, 140.0)) * S)

    tex_rgb = _editorial_gaussian_blur_rgb(np.asarray(im_cov, dtype=np.uint8), blur_px).astype(np.float32)
    comp = base * (1.0 - tex_op) + tex_rgb * tex_op
    return np.clip(comp, 0, 255).astype(np.uint8)


def _editorial_render_cover_sprite(cover_sq_rgb: "np.ndarray", side_px: int, shadow_strength: float, bg_luma: float, S: float) -> tuple["np.ndarray", int, int]:
    """Builds a premultiplied float32 RGBA cover-art sprite with soft ambient drop shadow and subtle 1px rim."""
    from PIL import Image, ImageFilter, ImageDraw
    import numpy as np

    side = max(16, int(round(side_px)))
    sh_str = max(0.0, min(1.5, float(shadow_strength)))
    sh_blur = max(0.0, 54.0 * S * sh_str)
    sh_off_y = int(round(18.0 * S))
    pad = int(math.ceil(sh_blur * 1.65)) + abs(sh_off_y) + 8
    W_sp = side + pad * 2
    H_sp = side + pad * 2

    canvas = Image.new("RGBA", (W_sp, H_sp), (0, 0, 0, 0))
    if sh_str > 0.01 and sh_blur > 0.5:
        sh_alpha = int(round((0.72 if bg_luma < 0.45 else 0.34) * sh_str * 255.0))
        sh_col = (0, 0, 0, min(245, sh_alpha)) if bg_luma < 0.45 else (10, 10, 18, min(200, sh_alpha))
        sh_layer = Image.new("RGBA", (W_sp, H_sp), (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh_layer)
        sd.rectangle([pad, pad + sh_off_y, pad + side, pad + sh_off_y + side], fill=sh_col)
        # Fast downsampled Gaussian blur for wide ambient shadow
        if sh_blur >= 10.0 and min(W_sp, H_sp) >= 160:
            ds = 2
            sh_layer = sh_layer.resize((W_sp // ds, H_sp // ds), Image.Resampling.BILINEAR)
            sh_layer = sh_layer.filter(ImageFilter.GaussianBlur(radius=sh_blur * 0.5 / ds))
            sh_layer = sh_layer.resize((W_sp, H_sp), Image.Resampling.BILINEAR)
        else:
            sh_layer = sh_layer.filter(ImageFilter.GaussianBlur(radius=sh_blur * 0.5))
        canvas = Image.alpha_composite(canvas, sh_layer)

    cov_im = Image.fromarray(cover_sq_rgb, mode="RGB").resize((side, side), Image.Resampling.LANCZOS).convert("RGBA")
    canvas.paste(cov_im, (pad, pad), cov_im)

    # Subtle 1px rim separation hairline
    rim = Image.new("RGBA", (W_sp, H_sp), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rim)
    rim_col = (242, 239, 233, 28) if bg_luma < 0.45 else (0, 0, 0, 36)
    lw = max(1, int(round(S)))
    rd.rectangle([pad, pad, pad + side - 1, pad + side - 1], outline=rim_col, width=lw)
    canvas = Image.alpha_composite(canvas, rim)

    arr = np.asarray(canvas, dtype=np.float32) * (1.0 / 255.0)
    # Convert to premultiplied RGBA float32 [0..1]
    arr[:, :, :3] *= arr[:, :, 3:4]
    return arr, pad + side // 2, pad + side // 2


_EDITORIAL_COVER_VIDEO_EXTS = {
    ".mp4", ".webm", ".mov", ".qt", ".mkv", ".avi", ".m4v", ".ogv", ".ogg",
    ".flv", ".wmv", ".ts", ".mts", ".m2ts", ".3gp", ".3g2", ".mpg", ".mpeg",
    ".mpe", ".mpv", ".m2v", ".vob", ".asf", ".f4v", ".divx", ".xvid", ".rm",
    ".rmvb", ".wtv", ".dvr-ms", ".mxf", ".nut", ".y4m", ".hevc", ".h264", ".h265",
}
_EDITORIAL_COVER_ANIM_IMG_EXTS = {
    ".gif", ".webp", ".apng", ".png", ".avif", ".tif", ".tiff",
}
_EDITORIAL_COVER_STATIC_IMG_EXTS = {
    ".png", ".jpg", ".jpeg", ".jpe", ".jfif", ".webp", ".gif", ".bmp",
    ".avif", ".apng", ".tif", ".tiff", ".heic", ".heif", ".ico", ".ppm",
    ".pgm", ".pbm", ".tga", ".svg",
}
_EDITORIAL_BROWSER_NATIVE_IMG_EXTS = {
    ".png", ".jpg", ".jpeg", ".jpe", ".jfif", ".webp", ".gif", ".bmp", ".avif", ".svg",
}
_EDITORIAL_COVER_PREVIEW_LOCKS_GUARD = threading.Lock()
_EDITORIAL_COVER_PREVIEW_LOCKS: dict[str, threading.Lock] = {}


def _editorial_get_preview_key_lock(key: str) -> threading.Lock:
    with _EDITORIAL_COVER_PREVIEW_LOCKS_GUARD:
        lk = _EDITORIAL_COVER_PREVIEW_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _EDITORIAL_COVER_PREVIEW_LOCKS[key] = lk
        return lk


def _editorial_is_video_path(spec: str) -> bool:
    s = str(spec or "").strip()
    if not s or s.lower() in ("none", "default", "solid"):
        return False
    return Path(s.split("?", 1)[0]).suffix.lower() in _EDITORIAL_COVER_VIDEO_EXTS


def _editorial_resolve_media_path(spec: str) -> str:
    s = str(spec or "").strip()
    if not s or s.lower() in ("none", "default", "solid") or re.match(r"^(?:blob|data):", s, flags=re.IGNORECASE):
        return ""
    if s.startswith("/file"):
        try:
            u_s = urllib.parse.urlsplit(s)
            q_s = urllib.parse.parse_qs(u_s.query)
            s = (q_s.get("p") or [u_s.path[5:].lstrip("/")])[0].strip()
        except Exception:
            pass
    if not s:
        return ""
    # Fast direct check inside PROJECT_ROOT / WORK for relative paths (e.g. editorial_assets/...)
    if ".." not in s:
        rel_clean = s.lstrip("/")
        for root_cand in (PROJECT_ROOT, WORK):
            try:
                cand_rel = (root_cand / rel_clean).resolve()
                if cand_rel.is_file():
                    return str(cand_rel)
            except Exception:
                pass
    res = ""
    try:
        res = xp_resolve_exact_asset(s) or ""
    except Exception:
        res = ""
    if not res:
        res = resolve_file(s) or ""
    if not res:
        try:
            cand = Path(s).expanduser()
            if cand.is_file():
                res = str(cand.resolve())
        except Exception:
            res = ""
    return str(Path(res).resolve()) if (res and Path(res).is_file()) else ""


def _editorial_render_cover_shadow_rim_layers(
    side_px: int, shadow_strength: float, bg_luma: float, S: float
) -> tuple["np.ndarray", "np.ndarray", int, int]:
    """Builds separate premultiplied float32 RGBA drop-shadow and 1px rim layers matching _editorial_render_cover_sprite 1:1."""
    from PIL import Image, ImageFilter, ImageDraw
    import numpy as np

    side = max(16, int(round(side_px)))
    sh_str = max(0.0, min(1.5, float(shadow_strength)))
    sh_blur = max(0.0, 54.0 * S * sh_str)
    sh_off_y = int(round(18.0 * S))
    pad = int(math.ceil(sh_blur * 1.65)) + abs(sh_off_y) + 8
    W_sp = side + pad * 2
    H_sp = side + pad * 2

    sh_canvas = Image.new("RGBA", (W_sp, H_sp), (0, 0, 0, 0))
    if sh_str > 0.01 and sh_blur > 0.5:
        sh_alpha = int(round((0.72 if bg_luma < 0.45 else 0.34) * sh_str * 255.0))
        sh_col = (0, 0, 0, min(245, sh_alpha)) if bg_luma < 0.45 else (10, 10, 18, min(200, sh_alpha))
        sh_layer = Image.new("RGBA", (W_sp, H_sp), (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh_layer)
        sd.rectangle([pad, pad + sh_off_y, pad + side, pad + sh_off_y + side], fill=sh_col)
        if sh_blur >= 10.0 and min(W_sp, H_sp) >= 160:
            ds = 2
            sh_layer = sh_layer.resize((W_sp // ds, H_sp // ds), Image.Resampling.BILINEAR)
            sh_layer = sh_layer.filter(ImageFilter.GaussianBlur(radius=sh_blur * 0.5 / ds))
            sh_layer = sh_layer.resize((W_sp, H_sp), Image.Resampling.BILINEAR)
        else:
            sh_layer = sh_layer.filter(ImageFilter.GaussianBlur(radius=sh_blur * 0.5))
        sh_canvas = sh_layer

    rim_canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rim_canvas)
    rim_col = (242, 239, 233, 28) if bg_luma < 0.45 else (0, 0, 0, 36)
    lw = max(1, int(round(S)))
    rd.rectangle([0, 0, side - 1, side - 1], outline=rim_col, width=lw)

    sh_arr = np.asarray(sh_canvas, dtype=np.float32) * (1.0 / 255.0)
    sh_arr[:, :, :3] *= sh_arr[:, :, 3:4]

    rim_arr = np.asarray(rim_canvas, dtype=np.float32) * (1.0 / 255.0)
    rim_arr[:, :, :3] *= rim_arr[:, :, 3:4]
    return sh_arr, rim_arr, pad + side // 2, pad + side // 2


_EDITORIAL_ASSETS_CACHE_LOCK = threading.Lock()
_EDITORIAL_ASSETS_CACHE: Optional[dict] = None
_EDITORIAL_OVERLAY_IMG_CACHE: dict[tuple[str, float], "np.ndarray"] = {}


def _editorial_load_assets_manifest(force_reload: bool = False) -> dict:
    """Loads curated real glass/plastic cover overlays and CC0 square cover frames from editorial_assets/manifest.json."""
    global _EDITORIAL_ASSETS_CACHE
    with _EDITORIAL_ASSETS_CACHE_LOCK:
        if _EDITORIAL_ASSETS_CACHE is not None and not force_reload:
            return _EDITORIAL_ASSETS_CACHE
        manifest_path = None
        base_root = PROJECT_ROOT
        for root_cand in (PROJECT_ROOT, WORK):
            cand = root_cand / "editorial_assets" / "manifest.json"
            if cand.is_file():
                manifest_path = cand
                base_root = root_cand
                break
        overlays_out = []
        frames_out = []
        if manifest_path is not None:
            try:
                raw_m = json.loads(manifest_path.read_text(encoding="utf-8", errors="replace") or "{}")
            except Exception:
                raw_m = {}
            for item in (raw_m.get("overlays") or []):
                if not isinstance(item, dict):
                    continue
                rel_p = str(item.get("rel_path") or "").strip().lstrip("/")
                if not rel_p:
                    continue
                abs_p = (base_root / rel_p).resolve()
                if not abs_p.is_file():
                    continue
                overlays_out.append({
                    "id": str(item.get("id") or abs_p.stem),
                    "label_ar": str(item.get("label_ar") or item.get("id") or abs_p.stem),
                    "category": str(item.get("category") or "glass"),
                    "blend": str(item.get("blend") or "screen").strip().lower(),
                    "default_opacity": float(_xp_num(item.get("default_opacity"), 0.72, 0.05, 1.0)),
                    "rel_path": rel_p,
                    "url": "/file?p=" + urllib.parse.quote(rel_p),
                    "source": str(item.get("source") or ""),
                    "_abs_path": str(abs_p),
                })
            for item in (raw_m.get("frames") or []):
                if not isinstance(item, dict):
                    continue
                rel_p = str(item.get("rel_path") or "").strip().lstrip("/")
                if not rel_p:
                    continue
                abs_p = (base_root / rel_p).resolve()
                if not abs_p.is_file():
                    continue
                frames_out.append({
                    "id": str(item.get("id") or abs_p.stem),
                    "label_ar": str(item.get("label_ar") or item.get("id") or abs_p.stem),
                    "category": str(item.get("category") or "luxury").strip().lower(),
                    "style": str(item.get("style") or "gold_24k"),
                    "default_color": str(item.get("default_color") or "").strip(),
                    "rel_path": rel_p,
                    "url": "/file?p=" + urllib.parse.quote(rel_p),
                    "source": str(item.get("source") or ""),
                    "_abs_path": str(abs_p),
                })
        data = {
            "overlays": overlays_out,
            "frames": frames_out,
            "overlays_by_id": {x["id"]: x for x in overlays_out},
            "frames_by_id": {x["id"]: x for x in frames_out},
        }
        _EDITORIAL_ASSETS_CACHE = data
        return data


def _editorial_list_curated_assets() -> dict:
    """Returns JSON-safe list of curated overlays and CC0 frames for GET /api/editorial/assets."""
    m = _editorial_load_assets_manifest()
    return {
        "ok": True,
        "overlays": [{k: v for k, v in it.items() if not k.startswith("_")} for it in m["overlays"]],
        "frames": [{k: v for k, v in it.items() if not k.startswith("_")} for it in m["frames"]],
    }


def _editorial_resolve_overlay_spec(overlay_id: str, overlay_file: str = "") -> tuple[str, str]:
    """Resolves a curated or custom cover overlay into (local_abs_path, default_blend_mode)."""
    oid = str(overlay_id or "").strip()
    ofile = str(overlay_file or "").strip()
    if oid.lower() in ("", "none") and not ofile:
        return "", "screen"
    m = _editorial_load_assets_manifest()
    if oid and oid in m["overlays_by_id"]:
        entry = m["overlays_by_id"][oid]
        if Path(entry["_abs_path"]).is_file():
            return entry["_abs_path"], entry["blend"]
    if ofile:
        rp = _editorial_resolve_media_path(ofile)
        if rp and Path(rp).is_file():
            default_b = "alpha" if Path(rp).suffix.lower() in (".png", ".webp") else "screen"
            if oid and oid in m["overlays_by_id"]:
                default_b = m["overlays_by_id"][oid]["blend"]
            return rp, default_b
    return "", "screen"


def _editorial_resolve_frame_spec(frame_style: str, frame_file: str = "") -> str:
    """Resolves a curated CC0 PNG frame or custom uploaded PNG frame into a local absolute path."""
    fst = str(frame_style or "").strip()
    ffile = str(frame_file or "").strip()
    if ffile:
        rp = _editorial_resolve_media_path(ffile)
        if rp and Path(rp).is_file():
            return rp
    m = _editorial_load_assets_manifest()
    if fst and fst in m["frames_by_id"]:
        p_abs = m["frames_by_id"][fst]["_abs_path"]
        if Path(p_abs).is_file():
            return p_abs
    return ""


def _editorial_load_overlay_rgba(spec: str) -> Optional["np.ndarray"]:
    """Loads an overlay or frame image as straight uint8 RGBA (H, W, 4), cached by resolved path & mtime."""
    from PIL import Image, ImageOps
    import numpy as np

    rp = _editorial_resolve_media_path(spec)
    if not rp or not Path(rp).is_file():
        return None
    try:
        mt = float(Path(rp).stat().st_mtime)
    except Exception:
        mt = 0.0
    ckey = (rp, mt)
    with _EDITORIAL_ASSETS_CACHE_LOCK:
        hit = _EDITORIAL_OVERLAY_IMG_CACHE.get(ckey)
        if hit is not None:
            return hit
    try:
        with Image.open(rp) as raw_im:
            im = ImageOps.exif_transpose(raw_im).convert("RGBA")
            arr = np.ascontiguousarray(np.asarray(im, dtype=np.uint8))
    except Exception:
        return None
    with _EDITORIAL_ASSETS_CACHE_LOCK:
        if len(_EDITORIAL_OVERLAY_IMG_CACHE) > 24:
            _EDITORIAL_OVERLAY_IMG_CACHE.clear()
        _EDITORIAL_OVERLAY_IMG_CACHE[ckey] = arr
    return arr


def _editorial_resize_overlay_f32(rgba_u8: "np.ndarray", side_px: int, cv2_mod=None) -> "np.ndarray":
    """Center-crops square and resizes an overlay RGBA uint8 image to (side_px, side_px, 4) float32 [0..1]."""
    import numpy as np

    side = max(16, int(round(side_px)))
    h, w = rgba_u8.shape[:2]
    if h != w:
        s0 = min(h, w)
        y0 = (h - s0) // 2
        x0 = (w - s0) // 2
        sq = rgba_u8[y0:y0 + s0, x0:x0 + s0]
    else:
        sq = rgba_u8
    if sq.shape[0] != side or sq.shape[1] != side:
        if cv2_mod is not None:
            interp = cv2_mod.INTER_AREA if side < sq.shape[0] else cv2_mod.INTER_LINEAR
            sq = cv2_mod.resize(sq, (side, side), interpolation=interp)
        else:
            from PIL import Image
            sq = np.asarray(Image.fromarray(sq, mode="RGBA").resize((side, side), Image.Resampling.LANCZOS), dtype=np.uint8)
    return np.ascontiguousarray(sq.astype(np.float32) * np.float32(1.0 / 255.0))


def _editorial_apply_cover_overlay(
    cov_rgb_u8: "np.ndarray",
    ov_rgba_f32: "np.ndarray",
    blend_mode: str,
    opacity: float,
) -> "np.ndarray":
    """
    Blends a square float32 [0..1] RGBA cover overlay onto an RGB uint8 cover square
    using exact HTML5 Canvas2D W3C Compositing formulas (screen, alpha/source-over, lighter, soft-light, overlay).
    """
    import numpy as np

    op = max(0.0, min(1.0, float(opacity)))
    if op <= 0.002 or ov_rgba_f32 is None:
        return cov_rgb_u8
    B = cov_rgb_u8.astype(np.float32) * np.float32(1.0 / 255.0)
    S = ov_rgba_f32[:, :, :3]
    a = np.clip(ov_rgba_f32[:, :, 3:4] * np.float32(op), np.float32(0.0), np.float32(1.0))
    mode = str(blend_mode or "screen").strip().lower().replace("_", "-")

    if mode in ("alpha", "normal", "source-over"):
        out = B * (np.float32(1.0) - a) + S * a
    elif mode in ("lighter", "add"):
        out = np.clip(B + S * a, np.float32(0.0), np.float32(1.0))
    elif mode == "overlay":
        blended = np.where(
            B < np.float32(0.5),
            np.float32(2.0) * B * S,
            np.float32(1.0) - np.float32(2.0) * (np.float32(1.0) - B) * (np.float32(1.0) - S),
        )
        out = B * (np.float32(1.0) - a) + blended * a
    elif mode == "soft-light":
        d_b = np.where(
            B <= np.float32(0.25),
            ((np.float32(16.0) * B - np.float32(12.0)) * B + np.float32(4.0)) * B,
            np.sqrt(np.maximum(B, np.float32(0.0))),
        )
        blended = np.where(
            S <= np.float32(0.5),
            B - (np.float32(1.0) - np.float32(2.0) * S) * B * (np.float32(1.0) - B),
            B + (np.float32(2.0) * S - np.float32(1.0)) * (d_b - B),
        )
        out = B * (np.float32(1.0) - a) + blended * a
    else:
        # Default 'screen' (exact match for shrink-wrap / glass glare / vinyl dust on black)
        blended = np.float32(1.0) - (np.float32(1.0) - B) * (np.float32(1.0) - S)
        out = B * (np.float32(1.0) - a) + blended * a

    return np.clip(out * np.float32(255.0) + np.float32(0.5), np.float32(0.0), np.float32(255.0)).astype(np.uint8)


def _editorial_render_cover_frame_layer(
    side_px: int,
    cfg: dict,
    bg_luma: float,
    S: float,
    asset_rgba_u8: Optional["np.ndarray"] = None,
) -> tuple[Optional["np.ndarray"], Optional["np.ndarray"], int, int]:
    """
    Renders a luxury 1:1 square cover frame (6 procedural styles OR real CC0/custom PNG frame)
    into (base_premult_f32, glow_premult_f32_or_None, ox, oy) matching browser Canvas2D drawEditorialCoverFrame 1:1.
    """
    from PIL import Image, ImageDraw, ImageFilter
    import numpy as np

    style = str(cfg.get("coverFrameStyle") or "none").strip().lower()
    if style in ("", "none"):
        return None, None, 0, 0

    side = max(16, int(round(side_px)))
    u = float(side) / 626.0
    width_mul = float(_xp_num(cfg.get("coverFrameWidth"), 1.0, 0.5, 2.2))
    glow_mul = float(_xp_num(cfg.get("coverFrameGlow"), 0.85, 0.0, 1.5))
    frame_hex = _editorial_normalize_hex(cfg.get("coverFrameColor") or "#D4AF37", "#D4AF37")
    fr, fg_c, fb = _editorial_hex_to_rgb(frame_hex)
    bw = max(2.0, 10.0 * u * width_mul)

    extra_asset_pad = int(math.ceil(side * 0.04 * width_mul)) if asset_rgba_u8 is not None else 0
    pad = int(math.ceil(max(24.0 * u, bw * 2.6 + 46.0 * u * glow_mul))) + extra_asset_pad + 10
    W_sp = side + pad * 2
    H_sp = side + pad * 2
    ox = pad + side // 2
    oy = pad + side // 2

    def _mix_rgb(c1: tuple[float, float, float], c2: tuple[float, float, float], t: float) -> tuple[int, int, int]:
        return (
            int(round(max(0.0, min(255.0, c1[0] + (c2[0] - c1[0]) * t)))),
            int(round(max(0.0, min(255.0, c1[1] + (c2[1] - c1[1]) * t)))),
            int(round(max(0.0, min(255.0, c1[2] + (c2[2] - c1[2]) * t)))),
        )

    def _scale_rgb(c: tuple[float, float, float], k: float) -> tuple[int, int, int]:
        return (
            int(round(max(0.0, min(255.0, c[0] * k)))),
            int(round(max(0.0, min(255.0, c[1] * k)))),
            int(round(max(0.0, min(255.0, c[2] * k)))),
        )

    def _paint_grad_ring(
        dst_im: Image.Image,
        x0: float, y0: float, x1: float, y1: float,
        ix0: float, iy0: float, ix1: float, iy1: float,
        stops: list[tuple[float, tuple[int, int, int, int]]],
    ) -> None:
        bx0 = max(0, int(math.floor(x0)))
        by0 = max(0, int(math.floor(y0)))
        bx1 = min(W_sp, int(math.ceil(x1)))
        by1 = min(H_sp, int(math.ceil(y1)))
        if bx1 <= bx0 or by1 <= by0:
            return
        rw, rh = bx1 - bx0, by1 - by0
        yy, xx = np.mgrid[by0:by1, bx0:bx1].astype(np.float32)
        denom = max(1.0, float((x1 - x0) + (y1 - y0)))
        t = np.clip(((xx - float(x0)) + (yy - float(y0))) / np.float32(denom), np.float32(0.0), np.float32(1.0))
        sp_pos = np.array([st[0] for st in stops], dtype=np.float32)
        rgba = np.empty((rh, rw, 4), dtype=np.uint8)
        for ch in range(4):
            sp_val = np.array([st[1][ch] for st in stops], dtype=np.float32)
            rgba[:, :, ch] = np.clip(np.interp(t, sp_pos, sp_val) + 0.5, 0.0, 255.0).astype(np.uint8)
        in_hole = (xx >= float(ix0)) & (xx < float(ix1)) & (yy >= float(iy0)) & (yy < float(iy1))
        rgba[in_hole, 3] = 0
        patch = Image.fromarray(rgba, mode="RGBA")
        dst_im.alpha_composite(patch, dest=(bx0, by0))

    def _build_glow_ring(
        x0: float, y0: float, x1: float, y1: float,
        stroke_w: float,
        blur_px: float,
        rgb_col: tuple[int, int, int],
        alpha_f: float,
    ) -> Image.Image:
        g_im = Image.new("RGBA", (W_sp, H_sp), (0, 0, 0, 0))
        a_u8 = int(round(max(0.0, min(1.0, alpha_f)) * 255.0))
        if a_u8 <= 1 or blur_px <= 0.2:
            return g_im
        gd = ImageDraw.Draw(g_im)
        sw_i = max(2, int(round(stroke_w)))
        gd.rectangle([int(round(x0)), int(round(y0)), int(round(x1)), int(round(y1))], outline=(rgb_col[0], rgb_col[1], rgb_col[2], a_u8), width=sw_i)
        rad = max(0.6, blur_px * 0.5)
        if rad >= 8.0 and min(W_sp, H_sp) >= 160:
            ds = 2
            g_im = g_im.resize((W_sp // ds, H_sp // ds), Image.Resampling.BILINEAR)
            g_im = g_im.filter(ImageFilter.GaussianBlur(radius=rad / ds))
            g_im = g_im.resize((W_sp, H_sp), Image.Resampling.BILINEAR)
        else:
            g_im = g_im.filter(ImageFilter.GaussianBlur(radius=rad))
        return g_im

    base_im = Image.new("RGBA", (W_sp, H_sp), (0, 0, 0, 0))
    glow_im: Optional[Image.Image] = None
    bd = ImageDraw.Draw(base_im)
    f_rgb = (float(fr), float(fg_c), float(fb))

    if asset_rgba_u8 is not None and (style.startswith("asset_") or style == "custom"):
        size_extra = 0.14 if style == "asset_plasma_aura_glow" else (0.075 if style in ("asset_black_mercury_drip", "asset_crimson_blood_drip", "asset_electric_lightning", "asset_blazing_fire") else 0.055)
        fr_side = max(16, int(round(side * (1.0 + size_extra * width_mul))))
        a_im = Image.fromarray(asset_rgba_u8, mode="RGBA").resize((fr_side, fr_side), Image.Resampling.LANCZOS)
        if style == "asset_notched_obsidian":
            arr_t = np.asarray(a_im, dtype=np.float32)
            arr_t[:, :, 0] *= np.float32(fr / 255.0)
            arr_t[:, :, 1] *= np.float32(fg_c / 255.0)
            arr_t[:, :, 2] *= np.float32(fb / 255.0)
            a_im = Image.fromarray(np.clip(arr_t + 0.5, 0, 255).astype(np.uint8), mode="RGBA")
        elif style in ("asset_neon_tube_glow", "asset_plasma_aura_glow"):
            arr_t = np.asarray(a_im, dtype=np.float32)
            lum = np.max(arr_t[:, :, :3], axis=2, keepdims=True) * np.float32(1.0 / 255.0)
            hot = np.clip((lum - np.float32(0.72)) * np.float32(1.0 / 0.28), np.float32(0.0), np.float32(1.0))
            t_col = np.array([fr, fg_c, fb], dtype=np.float32)[None, None, :]
            arr_t[:, :, :3] = lum * (t_col * (np.float32(1.0) - hot * np.float32(0.65)) + np.float32(255.0) * (hot * np.float32(0.65)))
            a_im = Image.fromarray(np.clip(arr_t + 0.5, 0, 255).astype(np.uint8), mode="RGBA")
        px0 = ox - fr_side // 2
        py0 = oy - fr_side // 2
        base_im.alpha_composite(a_im, dest=(px0, py0))
        if glow_mul > 0.02:
            a_mask = base_im.split()[3]
            rad = max(1.0, (28.0 if style in ("asset_neon_tube_glow", "asset_plasma_aura_glow", "asset_electric_lightning") else 20.0) * u * glow_mul * 0.5)
            if rad >= 8.0 and min(W_sp, H_sp) >= 160:
                a_sm = a_mask.resize((W_sp // 2, H_sp // 2), Image.Resampling.BILINEAR).filter(ImageFilter.GaussianBlur(radius=rad * 0.5))
                a_bl = a_sm.resize((W_sp, H_sp), Image.Resampling.BILINEAR)
            else:
                a_bl = a_mask.filter(ImageFilter.GaussianBlur(radius=rad))
            g_arr = np.zeros((H_sp, W_sp, 4), dtype=np.uint8)
            g_arr[:, :, 0] = fr
            g_arr[:, :, 1] = fg_c
            g_arr[:, :, 2] = fb
            g_gain = 0.64 if style in ("asset_neon_tube_glow", "asset_plasma_aura_glow", "asset_electric_lightning") else 0.36
            g_arr[:, :, 3] = np.clip(np.asarray(a_bl, dtype=np.float32) * np.float32(g_gain * min(1.35, glow_mul)), 0, 255).astype(np.uint8)
            glow_im = Image.fromarray(g_arr, mode="RGBA")
    elif style == "liquid_glass":
        c0 = _mix_rgb(f_rgb, (255, 255, 255), 0.72)
        c1 = _mix_rgb(f_rgb, (220, 232, 248), 0.55)
        c2 = _mix_rgb(f_rgb, (255, 255, 255), 0.85)
        c3 = _mix_rgb(f_rgb, (180, 196, 216), 0.40)
        c4 = _mix_rgb(f_rgb, (255, 255, 255), 0.65)
        ox0, oy0 = pad - bw * 0.85, pad - bw * 0.85
        ox1, oy1 = pad + side + bw * 0.85, pad + side + bw * 0.85
        ix0, iy0 = pad + bw * 0.18, pad + bw * 0.18
        ix1, iy1 = pad + side - bw * 0.18, pad + side - bw * 0.18
        _paint_grad_ring(base_im, ox0, oy0, ox1, oy1, ix0, iy0, ix1, iy1, [
            (0.00, (*c0, int(round(0.56 * 255)))),
            (0.28, (*c1, int(round(0.24 * 255)))),
            (0.52, (*c2, int(round(0.48 * 255)))),
            (0.78, (*c3, int(round(0.20 * 255)))),
            (1.00, (*c4, int(round(0.46 * 255)))),
        ])
        # Top & left specular glass bevel sheen
        sp_im = Image.new("RGBA", (W_sp, H_sp), (0, 0, 0, 0))
        spd = ImageDraw.Draw(sp_im)
        sh_t = max(1, int(round(bw * 0.26)))
        spd.rectangle([int(round(ox0)), int(round(oy0)), int(round(ox1)), int(round(oy0)) + sh_t], fill=(255, 255, 255, 108))
        spd.rectangle([int(round(ox0)), int(round(oy0)), int(round(ox0)) + sh_t, int(round(oy1))], fill=(255, 255, 255, 84))
        base_im.alpha_composite(sp_im)
        bd = ImageDraw.Draw(base_im)
        outer_rim = _mix_rgb(f_rgb, (255, 255, 255), 0.75)
        bd.rectangle([int(round(ox0)), int(round(oy0)), int(round(ox1)), int(round(oy1))], outline=(*outer_rim, 204), width=max(1, int(round(1.5 * u))))
        bd.rectangle([int(round(ix0)), int(round(iy0)), int(round(ix1)), int(round(iy1))], outline=(255, 255, 255, 140), width=max(1, int(round(1.2 * u))))
        if glow_mul > 0.02:
            glow_im = _build_glow_ring(ox0, oy0, ox1, oy1, bw * 0.75, 24.0 * u * glow_mul, _mix_rgb(f_rgb, (255, 255, 255), 0.45), 0.34 * min(1.35, glow_mul))
    elif style == "luxury_gold":
        hi = _mix_rgb(f_rgb, (255, 248, 220), 0.65)
        mid = (fr, fg_c, fb)
        lo = _scale_rgb(f_rgb, 0.45)
        deep = _scale_rgb(f_rgb, 0.24)
        ox0, oy0 = pad - bw * 1.10, pad - bw * 1.10
        ox1, oy1 = pad + side + bw * 1.10, pad + side + bw * 1.10
        mx0, my0 = pad - bw * 0.15, pad - bw * 0.15
        mx1, my1 = pad + side + bw * 0.15, pad + side + bw * 0.15
        _paint_grad_ring(base_im, ox0, oy0, ox1, oy1, mx0, my0, mx1, my1, [
            (0.00, (*hi, 250)),
            (0.22, (*mid, 250)),
            (0.42, (*lo, 250)),
            (0.58, (*hi, 250)),
            (0.80, (*mid, 250)),
            (1.00, (*lo, 250)),
        ])
        # Recessed groove + crisp inner gold hairline + outer bevel lines
        _paint_grad_ring(base_im, mx0, my0, mx1, my1, pad + bw * 0.12, pad + bw * 0.12, pad + side - bw * 0.12, pad + side - bw * 0.12, [
            (0.0, (*deep, 185)), (1.0, (*deep, 185)),
        ])
        bd = ImageDraw.Draw(base_im)
        bd.rectangle([int(round(ox0)), int(round(oy0)), int(round(ox1)), int(round(oy1))], outline=(*deep, 220), width=max(1, int(round(1.3 * u))))
        bd.rectangle([int(round(ox0 + bw * 0.16)), int(round(oy0 + bw * 0.16)), int(round(ox1 - bw * 0.16)), int(round(oy1 - bw * 0.16))], outline=(*hi, 192), width=max(1, int(round(1.1 * u))))
        in_o = int(round(bw * 0.18))
        bd.rectangle([pad + in_o, pad + in_o, pad + side - in_o, pad + side - in_o], outline=(*hi, 236), width=max(1, int(round(1.8 * u))))
        # 4 Art-Deco L-bracket corner accents
        c_off = bw * 1.48
        arm = bw * 3.4
        ct = max(2, int(round(bw * 0.32)))
        cx0, cy0 = int(round(pad - c_off)), int(round(pad - c_off))
        cx1, cy1 = int(round(pad + side + c_off)), int(round(pad + side + c_off))
        arm_i = int(round(arm))
        c_col = (*hi, 245)
        # Top-left
        bd.rectangle([cx0, cy0, cx0 + arm_i, cy0 + ct], fill=c_col)
        bd.rectangle([cx0, cy0, cx0 + ct, cy0 + arm_i], fill=c_col)
        # Top-right
        bd.rectangle([cx1 - arm_i, cy0, cx1, cy0 + ct], fill=c_col)
        bd.rectangle([cx1 - ct, cy0, cx1, cy0 + arm_i], fill=c_col)
        # Bottom-left
        bd.rectangle([cx0, cy1 - ct, cx0 + arm_i, cy1], fill=c_col)
        bd.rectangle([cx0, cy1 - arm_i, cx0 + ct, cy1], fill=c_col)
        # Bottom-right
        bd.rectangle([cx1 - arm_i, cy1 - ct, cx1, cy1], fill=c_col)
        bd.rectangle([cx1 - ct, cy1 - arm_i, cx1, cy1], fill=c_col)
        if glow_mul > 0.02:
            glow_im = _build_glow_ring(ox0, oy0, ox1, oy1, bw * 0.9, 20.0 * u * glow_mul, mid, 0.30 * min(1.35, glow_mul))
    elif style == "obsidian_glass":
        ox0, oy0 = pad - bw * 1.30, pad - bw * 1.30
        ox1, oy1 = pad + side + bw * 1.30, pad + side + bw * 1.30
        _paint_grad_ring(base_im, ox0, oy0, ox1, oy1, pad, pad, pad + side, pad + side, [
            (0.00, (34, 36, 46, 235)),
            (0.35, (12, 13, 18, 240)),
            (0.65, (24, 26, 35, 230)),
            (1.00, (10, 11, 15, 242)),
        ])
        sp_im = Image.new("RGBA", (W_sp, H_sp), (0, 0, 0, 0))
        spd = ImageDraw.Draw(sp_im)
        sheen_c = _mix_rgb(f_rgb, (255, 255, 255), 0.55)
        sh_t = max(1, int(round(bw * 0.30)))
        spd.rectangle([int(round(ox0)), int(round(oy0)), int(round(ox1)), int(round(oy0)) + sh_t], fill=(*sheen_c, 86))
        spd.rectangle([int(round(ox0)), int(round(oy0)), int(round(ox0)) + sh_t, int(round(oy1))], fill=(*sheen_c, 64))
        base_im.alpha_composite(sp_im)
        bd = ImageDraw.Draw(base_im)
        rim_out = _mix_rgb(f_rgb, (255, 255, 255), 0.35)
        rim_in = _mix_rgb(f_rgb, (255, 255, 255), 0.50)
        bd.rectangle([int(round(ox0)), int(round(oy0)), int(round(ox1)), int(round(oy1))], outline=(*rim_out, 210), width=max(1, int(round(1.8 * u))))
        bd.rectangle([pad, pad, pad + side - 1, pad + side - 1], outline=(*rim_in, 122), width=max(1, int(round(1.2 * u))))
        if glow_mul > 0.02:
            glow_im = _build_glow_ring(ox0, oy0, ox1, oy1, bw * 0.85, 22.0 * u * glow_mul, (fr, fg_c, fb), 0.28 * min(1.35, glow_mul))
    elif style == "neon_glow":
        ox0, oy0 = pad - bw * 0.52, pad - bw * 0.52
        ox1, oy1 = pad + side + bw * 0.52, pad + side + bw * 0.52
        _paint_grad_ring(base_im, ox0, oy0, ox1, oy1, pad + bw * 0.04, pad + bw * 0.04, pad + side - bw * 0.04, pad + side - bw * 0.04, [
            (0.0, (fr, fg_c, fb, 245)), (1.0, (fr, fg_c, fb, 245)),
        ])
        core_col = _mix_rgb(f_rgb, (255, 255, 255), 0.78)
        cx_o = bw * 0.24
        bd = ImageDraw.Draw(base_im)
        bd.rectangle(
            [int(round(pad - cx_o)), int(round(pad - cx_o)), int(round(pad + side + cx_o)), int(round(pad + side + cx_o))],
            outline=(*core_col, 250),
            width=max(2, int(round(bw * 0.24))),
        )
        if glow_mul > 0.01:
            g_wide = _build_glow_ring(pad - cx_o, pad - cx_o, pad + side + cx_o, pad + side + cx_o, bw * 0.85, 34.0 * u * glow_mul, (fr, fg_c, fb), 0.62 * min(1.35, glow_mul))
            g_tight = _build_glow_ring(pad - cx_o, pad - cx_o, pad + side + cx_o, pad + side + cx_o, bw * 0.45, 10.0 * u * glow_mul, _mix_rgb(f_rgb, (255, 255, 255), 0.42), 0.88 * min(1.35, glow_mul))
            g_wide.alpha_composite(g_tight)
            glow_im = g_wide
    elif style == "liquid_chrome":
        c_hi = _mix_rgb((255, 255, 255), f_rgb, 0.12)
        c_lt = _mix_rgb((226, 232, 240), f_rgb, 0.18)
        c_md = _mix_rgb((148, 163, 184), f_rgb, 0.20)
        c_dk = _mix_rgb((58, 66, 80), f_rgb, 0.18)
        ox0, oy0 = pad - bw * 1.05, pad - bw * 1.05
        ox1, oy1 = pad + side + bw * 1.05, pad + side + bw * 1.05
        _paint_grad_ring(base_im, ox0, oy0, ox1, oy1, pad, pad, pad + side, pad + side, [
            (0.00, (*c_hi, 250)),
            (0.18, (*c_md, 250)),
            (0.36, (*c_hi, 250)),
            (0.54, (*c_dk, 250)),
            (0.72, (*c_lt, 250)),
            (0.88, (*c_md, 250)),
            (1.00, (*c_hi, 250)),
        ])
        bd = ImageDraw.Draw(base_im)
        bd.rectangle([int(round(ox0)), int(round(oy0)), int(round(ox1)), int(round(oy1))], outline=(255, 255, 255, 224), width=max(1, int(round(1.5 * u))))
        bd.rectangle([pad, pad, pad + side - 1, pad + side - 1], outline=(*c_dk, 210), width=max(1, int(round(1.2 * u))))
        # 2 diamond specular star glints at top-left and bottom-right
        g_arm = bw * 1.9
        g_w = max(1.5, bw * 0.28)
        for gx, gy in ((pad - bw * 0.52, pad - bw * 0.52), (pad + side + bw * 0.52, pad + side + bw * 0.52)):
            bd.polygon([(gx, gy - g_arm), (gx + g_w, gy), (gx, gy + g_arm), (gx - g_w, gy)], fill=(255, 255, 255, 235))
            bd.polygon([(gx - g_arm, gy), (gx, gy + g_w), (gx + g_arm, gy), (gx, gy - g_w)], fill=(255, 255, 255, 235))
        if glow_mul > 0.02:
            glow_im = _build_glow_ring(ox0, oy0, ox1, oy1, bw * 0.85, 18.0 * u * glow_mul, c_lt, 0.28 * min(1.35, glow_mul))
    else:
        # 'editorial_double' (and fallback for any unknown procedural name)
        ox0, oy0 = pad - bw * 0.95, pad - bw * 0.95
        ox1, oy1 = pad + side + bw * 0.95, pad + side + bw * 0.95
        _paint_grad_ring(base_im, ox0, oy0, ox1, oy1, pad, pad, pad + side, pad + side, [
            (0.0, (fr, fg_c, fb, 23)), (1.0, (fr, fg_c, fb, 23)),
        ])
        bd = ImageDraw.Draw(base_im)
        lw_out = max(1, int(round(bw * 0.22)))
        lw_in = max(1, int(round(bw * 0.18)))
        in_col = _mix_rgb(f_rgb, (255, 255, 255), 0.35)
        bd.rectangle([int(round(ox0)), int(round(oy0)), int(round(ox1)), int(round(oy1))], outline=(fr, fg_c, fb, 235), width=lw_out)
        bd.rectangle([pad, pad, pad + side - 1, pad + side - 1], outline=(*in_col, 198), width=lw_in)
        tk = int(round(bw * 0.55))
        ix0_i, iy0_i, ix1_i, iy1_i = int(round(ox0)), int(round(oy0)), int(round(ox1)), int(round(oy1))
        for (px, py, dx, dy) in (
            (ix0_i, iy0_i, -tk, 0), (ix0_i, iy0_i, 0, -tk),
            (ix1_i, iy0_i, tk, 0), (ix1_i, iy0_i, 0, -tk),
            (ix0_i, iy1_i, -tk, 0), (ix0_i, iy1_i, 0, tk),
            (ix1_i, iy1_i, tk, 0), (ix1_i, iy1_i, 0, tk),
        ):
            bd.line([(px, py), (px + dx, py + dy)], fill=(fr, fg_c, fb, 230), width=lw_out)
        if glow_mul > 0.02:
            glow_im = _build_glow_ring(ox0, oy0, ox1, oy1, bw * 0.45, 16.0 * u * glow_mul, (fr, fg_c, fb), 0.22 * min(1.35, glow_mul))

    fb_arr = np.asarray(base_im, dtype=np.float32) * np.float32(1.0 / 255.0)
    fb_arr[:, :, :3] *= fb_arr[:, :, 3:4]
    fg_arr = None
    if glow_im is not None:
        fg_arr = np.asarray(glow_im, dtype=np.float32) * np.float32(1.0 / 255.0)
        fg_arr[:, :, :3] *= fg_arr[:, :, 3:4]
        fg_arr = np.ascontiguousarray(fg_arr)
    return np.ascontiguousarray(fb_arr), fg_arr, ox, oy


_EDITORIAL_ANIM_LIQUID_FRAME_IDS = (
    "anim_black_mercury",
    "anim_crimson_blood",
    "anim_molten_gold",
)
_EDITORIAL_ANIM_LUMINOUS_FRAME_IDS = (
    "anim_neon_plasma",
    "anim_electric_arc",
    "anim_luminous_prism",
)
_EDITORIAL_ANIM_PHYSICS_FRAME_IDS = _EDITORIAL_ANIM_LIQUID_FRAME_IDS + _EDITORIAL_ANIM_LUMINOUS_FRAME_IDS

_EDITORIAL_WENDLAND_KERN_CACHE: dict[tuple[int, int], "np.ndarray"] = {}
_EDITORIAL_WENDLAND_KERN_LOCK = threading.Lock()
_EDITORIAL_ANIM_FRAME_SEQ_CACHE: dict[tuple[str, float], tuple[list["np.ndarray"], float]] = {}


def _editorial_is_animated_physics_frame(style: str) -> bool:
    return str(style or "").strip().lower() in _EDITORIAL_ANIM_PHYSICS_FRAME_IDS


def _editorial_is_liquid_physics_frame(style: str) -> bool:
    return str(style or "").strip().lower() in _EDITORIAL_ANIM_LIQUID_FRAME_IDS


def _editorial_load_animated_frame_sequence(spec: str) -> Optional[tuple[list["np.ndarray"], float]]:
    """Loads multi-frame GIF/WebP/APNG custom cover frames as RGBA uint8 frames + fps. Returns None for single-frame images."""
    from PIL import Image, ImageSequence
    import numpy as np

    rp = _editorial_resolve_media_path(spec)
    if not rp or not Path(rp).is_file():
        return None
    try:
        mt = float(Path(rp).stat().st_mtime)
    except Exception:
        mt = 0.0
    ckey = (rp, mt)
    with _EDITORIAL_ASSETS_CACHE_LOCK:
        if ckey in _EDITORIAL_ANIM_FRAME_SEQ_CACHE:
            return _EDITORIAL_ANIM_FRAME_SEQ_CACHE[ckey]
    try:
        with Image.open(rp) as im:
            n_fr = int(getattr(im, "n_frames", 1) or 1)
            if n_fr <= 1:
                return None
            frames: list[np.ndarray] = []
            durs_ms: list[float] = []
            max_frames = 180
            step = max(1, int(math.ceil(n_fr / float(max_frames))))
            for idx, fr in enumerate(ImageSequence.Iterator(im)):
                if idx % step != 0:
                    continue
                d_ms = float(fr.info.get("duration", im.info.get("duration", 66)) or 66)
                durs_ms.append(max(20.0, min(1000.0, d_ms * step)))
                rgba = fr.convert("RGBA")
                if max(rgba.size) > 1024:
                    rgba.thumbnail((1024, 1024), Image.Resampling.LANCZOS)
                frames.append(np.ascontiguousarray(np.asarray(rgba, dtype=np.uint8)))
                if len(frames) >= max_frames:
                    break
            if len(frames) <= 1:
                return None
            avg_ms = sum(durs_ms) / max(1, len(durs_ms))
            fps = max(1.0, min(60.0, 1000.0 / max(16.0, avg_ms)))
            res = (frames, fps)
    except Exception:
        return None
    with _EDITORIAL_ASSETS_CACHE_LOCK:
        if len(_EDITORIAL_ANIM_FRAME_SEQ_CACHE) > 6:
            _EDITORIAL_ANIM_FRAME_SEQ_CACHE.clear()
        _EDITORIAL_ANIM_FRAME_SEQ_CACHE[ckey] = res
    return res


def _editorial_anim_hash_u32(n: int) -> int:
    x = int(n) & 0xFFFFFFFF
    x = ((x ^ (x >> 16)) * 0x45D9F3B) & 0xFFFFFFFF
    x = ((x ^ (x >> 16)) * 0x45D9F3B) & 0xFFFFFFFF
    x = (x ^ (x >> 16)) & 0xFFFFFFFF
    return x


def _editorial_anim_rand01(seed: int) -> float:
    return float(_editorial_anim_hash_u32(seed)) / 4294967295.0


def _editorial_anim_smoothstep(e0: float, e1: float, x: float) -> float:
    if e1 <= e0:
        return 1.0 if x >= e1 else 0.0
    u = max(0.0, min(1.0, (x - e0) / (e1 - e0)))
    return u * u * (3.0 - 2.0 * u)


def _editorial_get_wendland_kern(rx_i: int, ry_i: int) -> "np.ndarray":
    import numpy as np

    key = (rx_i, ry_i)
    with _EDITORIAL_WENDLAND_KERN_LOCK:
        hit = _EDITORIAL_WENDLAND_KERN_CACHE.get(key)
        if hit is not None:
            return hit
    xs = np.linspace(-1.0, 1.0, 2 * rx_i + 1, dtype=np.float32)
    ys = np.linspace(-1.0, 1.0, 2 * ry_i + 1, dtype=np.float32)
    r2 = (xs * xs)[None, :] + (ys * ys)[:, None]
    v = np.maximum(np.float32(0.0), np.float32(1.0) - r2)
    kern = np.ascontiguousarray(v * v)
    with _EDITORIAL_WENDLAND_KERN_LOCK:
        if len(_EDITORIAL_WENDLAND_KERN_CACHE) > 256:
            _EDITORIAL_WENDLAND_KERN_CACHE.clear()
        _EDITORIAL_WENDLAND_KERN_CACHE[key] = kern
    return kern


def _editorial_stamp_fluid_blob(field: "np.ndarray", cx: float, cy: float, rx: float, ry: float, weight: float):
    import numpy as np

    if rx < 0.75 or ry < 0.75 or weight <= 0.001:
        return
    fh, fw = field.shape
    rx_i = max(1, min(42, int(round(rx))))
    ry_i = max(1, min(42, int(round(ry))))
    icx = int(round(cx))
    icy = int(round(cy))
    x0 = icx - rx_i
    y0 = icy - ry_i
    x1 = icx + rx_i + 1
    y1 = icy + ry_i + 1
    if x1 <= 0 or y1 <= 0 or x0 >= fw or y0 >= fh:
        return
    dx0 = max(0, x0)
    dy0 = max(0, y0)
    dx1 = min(fw, x1)
    dy1 = min(fh, y1)
    kx0 = dx0 - x0
    ky0 = dy0 - y0
    kx1 = kx0 + (dx1 - dx0)
    ky1 = ky0 + (dy1 - dy0)
    kern = _editorial_get_wendland_kern(rx_i, ry_i)
    field[dy0:dy1, dx0:dx1] += kern[ky0:ky1, kx0:kx1] * np.float32(weight)


def _editorial_stamp_fluid_capsule(field: "np.ndarray", x_a: float, y_a: float, x_b: float, y_b: float, r_a: float, r_b: float, weight: float):
    dist = math.hypot(x_b - x_a, y_b - y_a)
    r_min = max(1.2, min(r_a, r_b))
    steps = max(2, min(28, int(math.ceil(dist / max(1.8, r_min * 0.65))) + 1))
    step_len = dist / max(1, steps - 1)
    gain = min(1.0, max(0.32, step_len / max(1.0, (r_a + r_b) * 0.52)))
    w_eff = weight * gain
    for i in range(steps):
        u = i / float(max(1, steps - 1))
        pr = r_a + (r_b - r_a) * u
        _editorial_stamp_fluid_blob(field, x_a + (x_b - x_a) * u, y_a + (y_b - y_a) * u, pr, pr, w_eff)


def _editorial_stamp_fluid_teardrop(field: "np.ndarray", cx: float, cy: float, r: float, stretch: float, weight: float = 0.94):
    _editorial_stamp_fluid_blob(field, cx, cy, r * 1.04, r * (1.0 + 0.24 * stretch), weight)
    _editorial_stamp_fluid_blob(field, cx, cy - r * (0.66 + 0.44 * stretch), r * 0.68, r * (0.86 + 0.52 * stretch), weight * 0.74)
    if stretch > 0.30:
        _editorial_stamp_fluid_blob(field, cx, cy - r * (1.32 + 0.82 * stretch), r * 0.42, r * (0.68 + 0.45 * stretch), weight * 0.55)


def _editorial_render_physics_liquid_frame_onto_rgb(
    dst_rgb_f32: "np.ndarray",
    t: float,
    c_cx: float,
    c_cy: float,
    side_q: int,
    style: str,
    cfg: dict,
    bg_luma: float,
    S: float,
    alpha_mul: float = 1.0,
    beat_energy: float = 0.0,
    cv2_mod=None,
):
    """
    Ultra-realistic deterministic 2.5D viscous fluid physics frame renderer.
    Models black mercury, crimson blood, or molten gold coating all 4 cover edges,
    forming Plateau-Rayleigh catenoid necks, detaching into gravity+drag teardrops
    that stream down the video wall beneath the cover square with wet trails,
    contact shadows, specular studio reflections, and bottom-edge wall pooling.
    """
    import numpy as np

    if alpha_mul <= 0.002 or side_q < 16:
        return
    H, W = dst_rgb_f32.shape[:2]
    side = float(side_q)
    half = side * 0.5
    x0_c, y0_c, x1_c, y1_c = float(c_cx) - half, float(c_cy) - half, float(c_cx) + half, float(c_cy) + half

    width_mul = float(_xp_num(cfg.get("coverFrameWidth"), 1.0, 0.5, 2.2))
    glow_mul = float(_xp_num(cfg.get("coverFrameGlow"), 0.85, 0.0, 1.5))
    speed = float(_xp_num(cfg.get("coverFrameSpeed"), 1.0, 0.25, 2.5))
    density = float(_xp_num(cfg.get("coverFrameDensity"), 1.0, 0.3, 2.0))
    wall_reach = float(_xp_num(cfg.get("coverFrameWallReach"), 1.0, 0.2, 1.0))

    default_hex = "#B80F1E" if style == "anim_crimson_blood" else ("#D4AF37" if style == "anim_molten_gold" else "#CBD5E1")
    fr_c, fg_c, fb_c = _editorial_hex_to_rgb(_editorial_normalize_hex(cfg.get("coverFrameColor") or default_hex, default_hex))

    pad_lr = max(24.0, side * 0.20 * max(0.8, width_mul))
    pad_top = max(22.0, side * 0.16 * max(0.8, width_mul))
    wall_below = max(side * 0.28, (float(H) - y1_c) * max(0.15, min(1.0, wall_reach)))
    rx0 = max(0, int(math.floor(x0_c - pad_lr)))
    rx1 = min(W, int(math.ceil(x1_c + pad_lr)))
    ry0 = max(0, int(math.floor(y0_c - pad_top)))
    ry1 = min(H, int(math.ceil(y1_c + wall_below)))
    rw, rh = rx1 - rx0, ry1 - ry0
    if rw < 16 or rh < 16:
        return

    fscale = min(0.58, max(0.32, 215.0 / max(120.0, side)))
    fw = max(24, int(round(rw * fscale)))
    fh = max(24, int(round(rh * fscale)))
    sx = fw / float(rw)
    sy = fh / float(rh)
    fx0, fy0 = (x0_c - rx0) * sx, (y0_c - ry0) * sy
    fx1, fy1 = (x1_c - rx0) * sx, (y1_c - ry0) * sy
    s_f = side * sx
    bw_f = max(2.6, s_f * 0.025 * width_mul)

    is_blood = (style == "anim_crimson_blood")
    is_gold = (style == "anim_molten_gold")
    is_mercury = (not is_blood and not is_gold)
    visc_mul = 0.84 if is_blood else (1.28 if is_gold else 1.0)
    t_eff = float(t) * speed * (1.14 if is_blood else (0.78 if is_gold else 1.0)) + 21.5

    field = np.zeros((fh, fw), dtype=np.float32)

    # 1. Organic undulating 4-sided liquid collar around the 1:1 cover border
    xs_1d = np.arange(fw, dtype=np.float32)
    ys_1d = np.arange(fh, dtype=np.float32)
    cx_f, cy_f, hs_f = (fx0 + fx1) * 0.5, (fy0 + fy1) * 0.5, s_f * 0.5
    dx_q = np.abs(xs_1d - np.float32(cx_f)) - np.float32(hs_f)
    dy_q = np.abs(ys_1d - np.float32(cy_f)) - np.float32(hs_f)
    d_out = np.sqrt(
        np.maximum(dx_q, np.float32(0.0))[None, :] ** 2
        + np.maximum(dy_q, np.float32(0.0))[:, None] ** 2
    )
    d_in = np.maximum(dx_q[None, :], dy_q[:, None])
    sd_sq = np.where(d_in > np.float32(0.0), d_out, d_in)

    inv_sf = np.float32(1.0 / max(1.0, s_f))
    u_x = (xs_1d - np.float32(fx0)) * inv_sf
    u_y = (ys_1d - np.float32(fy0)) * inv_sf
    wx_1d = (
        np.float32(0.24) * np.sin(u_x * np.float32(19.0) + np.float32(t_eff * 0.85))
        + np.float32(0.18) * np.sin(u_x * np.float32(37.0) - np.float32(t_eff * 1.35 - 1.4))
    )
    wy_1d = np.float32(0.14) * np.sin(u_y * np.float32(23.0) + np.float32(t_eff * 1.05 + 0.7))
    corner_1d = np.clip(
        np.float32(1.0) - np.minimum(np.abs(u_x), np.abs(np.float32(1.0) - u_x)) * np.float32(3.6),
        np.float32(0.0),
        np.float32(1.0),
    )
    bot_1d = np.clip((u_y - np.float32(0.62)) * np.float32(1.0 / 0.38), np.float32(0.0), np.float32(1.0))
    top_1d = np.clip((np.float32(0.18) - u_y) * np.float32(1.0 / 0.18), np.float32(0.0), np.float32(1.0))
    thick_local = np.float32(bw_f) * (
        np.float32(1.0)
        + np.float32(0.38) * (wx_1d[None, :] + wy_1d[:, None])
        + np.float32(0.46) * bot_1d[:, None]
        + np.float32(0.32) * (bot_1d[:, None] * corner_1d[None, :])
        + np.float32(0.16) * top_1d[:, None]
    )
    dist_c = np.abs(sd_sq - np.float32(bw_f * 0.28)) / np.maximum(np.float32(1.35), thick_local * np.float32(1.18))
    ck_arr = np.maximum(np.float32(0.0), np.float32(1.0) - dist_c * dist_c)
    field += (ck_arr * ck_arr) * np.float32(0.90 + 0.10 * beat_energy)

    # 2. Top overhang beads hanging slightly over the top inner rim
    n_top = max(4, int(round(7 * density)))
    for i in range(n_top):
        sd = 1001 + i * 73
        ux = 0.06 + 0.88 * ((i + 0.2 + 0.6 * _editorial_anim_rand01(sd)) / float(n_top))
        per = 7.5 + 6.5 * _editorial_anim_rand01(sd + 1)
        ph = _editorial_anim_rand01(sd + 2) * per
        cyc = ((t_eff + ph) % per) / per
        hang = (0.015 + 0.042 * _editorial_anim_rand01(sd + 3)) * (0.35 + 0.65 * math.sin(cyc * math.pi)) * s_f * width_mul
        r_b = (0.011 + 0.009 * _editorial_anim_rand01(sd + 4)) * s_f * max(0.75, width_mul * 0.9)
        bx = fx0 + ux * s_f
        by0 = fy0 + bw_f * 0.10
        by1 = by0 + hang
        _editorial_stamp_fluid_capsule(field, bx, by0, bx, by1, r_b * 0.94, r_b * 0.72, 0.80)
        _editorial_stamp_fluid_blob(field, bx, by1, r_b * 1.02, r_b * 1.12, 0.88)

    # 3. Side runners creeping down left & right vertical rails
    n_side_per = max(3, int(round(5 * density)))
    for side_sign in (-1, 1):
        rail_x = fx0 - bw_f * 0.26 if side_sign < 0 else fx1 + bw_f * 0.26
        for j in range(n_side_per):
            sd = 3100 + (0 if side_sign < 0 else 500) + j * 97
            per = (5.8 + 5.2 * _editorial_anim_rand01(sd)) * visc_mul
            ph = _editorial_anim_rand01(sd + 1) * per
            u = ((t_eff + ph) % per) / per
            uy_start = 0.05 + 0.30 * _editorial_anim_rand01(sd + 2)
            uy_now = uy_start + (1.03 - uy_start) * (u ** 1.42)
            r_run = (0.012 + 0.010 * _editorial_anim_rand01(sd + 3)) * s_f * (0.74 + 0.50 * u) * max(0.75, width_mul * 0.9)
            out_n = side_sign * r_run * 0.46
            px = rail_x + out_n
            py = fy0 + uy_now * s_f
            tr_top = fy0 + max(uy_start, uy_now - 0.36) * s_f
            _editorial_stamp_fluid_capsule(field, rail_x + out_n * 0.35, tr_top, px, py - r_run * 0.4, r_run * 0.42, r_run * 0.68, 0.62)
            _editorial_stamp_fluid_teardrop(field, px, py, r_run, 0.36 + 0.45 * u, 0.88)

    # 4. Bottom & Corner emitters -> catenoid pinch-off -> gravity+drag teardrops falling down the video wall -> wet streaks & bottom pooling
    wall_bot_f = (min(float(H) - 2.0, y1_c + wall_below - 2.0) - ry0) * sy
    wall_span = max(8.0, wall_bot_f - fy1)
    n_emit = max(7, int(round(15 * density)))
    g_base = s_f * (1.22 if is_blood else (0.74 if is_gold else 0.94))
    drag_base = 1.12 if is_blood else (1.95 if is_gold else 1.40)

    for i in range(n_emit):
        sd = 5000 + i * 131
        if i == 0:
            ux, c_boost = 0.002 + 0.014 * _editorial_anim_rand01(sd), 1.38
        elif i == n_emit - 1:
            ux, c_boost = 0.998 - 0.014 * _editorial_anim_rand01(sd), 1.38
        else:
            ux = max(0.03, min(0.97, 0.045 + 0.91 * ((i - 0.5 + 0.65 * (_editorial_anim_rand01(sd) - 0.5)) / max(1.0, float(n_emit - 2)))))
            c_boost = 1.16 if (ux < 0.14 or ux > 0.86) else 1.0

        ex0 = fx0 + ux * s_f
        ey0 = fy1 + bw_f * 0.26
        r_max = (0.0155 + 0.014 * _editorial_anim_rand01(sd + 1)) * s_f * c_boost * max(0.72, width_mul * 0.9)
        t_hang = (2.1 + 3.2 * _editorial_anim_rand01(sd + 2)) * visc_mul
        t_fall_w = (3.2 + 2.8 * _editorial_anim_rand01(sd + 3)) * visc_mul
        t_cycle = t_hang + t_fall_w
        phase = _editorial_anim_rand01(sd + 4) * t_cycle * 3.7
        m_amp = (0.004 + 0.011 * _editorial_anim_rand01(sd + 5)) * s_f
        m_k1 = (5.2 + 4.4 * _editorial_anim_rand01(sd + 6)) / max(20.0, s_f)
        m_p1 = _editorial_anim_rand01(sd + 7) * 6.2831853
        inv_ramp = 1.0 / max(12.0, s_f * 0.16)

        cyc_now = int(math.floor((t_eff + phase) / t_cycle))
        for k_back in (2, 1, 0):
            ck = cyc_now - k_back
            c_sd = sd + (ck & 0xFFFF) * 17
            tau = (t_eff + phase) - ck * t_cycle
            if tau < 0.0:
                continue
            sz_var = 0.82 + 0.36 * _editorial_anim_rand01(c_sd + 9)
            r_drop = r_max * sz_var
            l_crit = r_drop * (3.75 if is_blood else (3.0 if is_gold else 3.35))
            ph_ck = m_p1 + (ck % 7) * 0.42

            if tau < t_hang:
                u = tau / max(0.1, t_hang)
                r_cur = r_drop * (0.44 + 0.56 * (u ** 0.55))
                l_cur = l_crit * (0.20 * u + 0.80 * (u ** 3.1)) * (1.0 + 0.07 * beat_energy * u)
                y_tip = ey0 + l_cur
                _editorial_stamp_fluid_blob(field, ex0, ey0 + r_cur * 0.16, r_cur * 1.52, r_cur * 0.86, 0.90)
                pinch_u = _editorial_anim_smoothstep(0.64, 1.0, u)
                r_neck = r_cur * max(0.20, 0.68 - 0.48 * pinch_u)
                n_seg = max(4, min(14, int(math.ceil(l_cur / max(2.0, r_cur * 0.55)))))
                for si in range(n_seg):
                    su = si / float(max(1, n_seg))
                    py_s = ey0 + l_cur * su
                    dy_w = max(0.0, py_s - ey0)
                    px_s = ex0 + m_amp * math.sin(dy_w * m_k1 + ph_ck) * min(1.0, dy_w * inv_ramp)
                    if su < 0.58:
                        uu = su / 0.58
                        w_uu = (1.0 - uu) ** 1.6
                        rad_s = r_cur * 1.12 * w_uu + r_neck * (1.0 - w_uu)
                    else:
                        uu = (su - 0.58) / 0.42
                        rad_s = r_neck * (1.0 - uu * uu) + r_cur * (uu * uu)
                    _editorial_stamp_fluid_blob(field, px_s, py_s, rad_s, rad_s * 1.12, 0.62)
                dy_tip = max(0.0, y_tip - ey0)
                x_tip = ex0 + m_amp * math.sin(dy_tip * m_k1 + ph_ck) * min(1.0, dy_tip * inv_ramp)
                _editorial_stamp_fluid_teardrop(field, x_tip, y_tip, r_cur * 1.06, 0.25 + 0.55 * u, 0.96)
            else:
                s_fall = tau - t_hang
                if s_fall < 0.85:
                    rec = math.exp(-7.5 * s_fall) * abs(math.cos(14.0 * s_fall))
                    ls = l_crit * 0.36 * rec
                    if ls > 0.8:
                        _editorial_stamp_fluid_capsule(field, ex0, ey0, ex0, ey0 + ls, r_drop * 0.88, r_drop * 0.38, 0.76)

                mass_f = max(0.55, sz_var)
                gamma = drag_base / (mass_f ** 0.75) * (0.86 if (ck % 2 == 1) else 1.0)
                v_term = (g_base * (0.82 + 0.38 * _editorial_anim_rand01(c_sd + 11))) / max(0.25, gamma)
                v0 = r_drop * 1.4
                e_gs = math.exp(-gamma * s_fall)
                v_now = v0 * e_gs + v_term * (1.0 - e_gs)
                y_raw = ey0 + l_crit + v_term * s_fall + ((v0 - v_term) / max(0.15, gamma)) * (1.0 - e_gs)

                hit_bot = y_raw >= wall_bot_f
                y_drop = min(wall_bot_f, y_raw)
                trail_age = max(0.0, s_fall - 1.2)
                trail_life = max(0.0, 1.0 - trail_age / (t_cycle * 1.95))

                if trail_life > 0.04 and y_drop > ey0 + 2.0:
                    y_ts = ey0 + l_crit * 0.28
                    y_te = y_drop - (0.0 if hit_bot else r_drop * 0.75)
                    tr_len = y_te - y_ts
                    if tr_len > 2.0:
                        n_tr = max(4, min(26, int(math.ceil(tr_len / max(4.0, r_drop * 0.95)))))
                        r_tr_b = r_drop * (0.44 if is_blood else 0.40) * (0.58 + 0.42 * trail_life)
                        dy0_t = max(0.0, y_ts - ey0)
                        px_p = ex0 + m_amp * math.sin(dy0_t * m_k1 + ph_ck) * min(1.0, dy0_t * inv_ramp)
                        py_p = y_ts
                        k_bead = 0.34 / max(1.0, r_drop * 0.25)
                        for ti in range(1, n_tr + 1):
                            tu = ti / float(n_tr)
                            ty = y_ts + tr_len * tu
                            dy_t = max(0.0, ty - ey0)
                            tx = ex0 + m_amp * math.sin(dy_t * m_k1 + ph_ck) * min(1.0, dy_t * inv_ramp)
                            bm = 0.80 + 0.28 * math.sin(ty * k_bead + c_sd)
                            w_tr = (0.54 + 0.24 * tu) * trail_life
                            rs = max(1.4, r_tr_b * (0.72 + 0.42 * tu) * bm)
                            _editorial_stamp_fluid_blob(field, (px_p + tx) * 0.5, (py_p + ty) * 0.5, rs, max(rs * 1.55, (ty - py_p) * 0.85), w_tr)
                            px_p, py_p = tx, ty

                dy_d = max(0.0, y_drop - ey0)
                x_drop = ex0 + m_amp * math.sin(dy_d * m_k1 + ph_ck) * min(1.0, dy_d * inv_ramp)
                if not hit_bot:
                    d_norm = (y_drop - ey0) / max(10.0, wall_span)
                    r_live = r_drop * max(0.72, 1.0 - 0.16 * d_norm)
                    stretch = min(1.35, v_now / max(10.0, s_f * 0.55))
                    _editorial_stamp_fluid_teardrop(field, x_drop, y_drop, r_live, stretch, 0.98)
                else:
                    t_hit = (y_raw - wall_bot_f) / max(8.0, v_now)
                    p_fade = max(0.0, 1.0 - t_hit / (t_cycle * 1.75))
                    if p_fade > 0.03:
                        spr = 1.0 + min(2.4, t_hit * 2.2)
                        rx_p = r_drop * (1.30 + 0.95 * spr)
                        ry_p = max(2.0, r_drop * (0.88 / (1.0 + 0.45 * spr)))
                        _editorial_stamp_fluid_blob(field, x_drop, wall_bot_f - ry_p * 0.25, rx_p, ry_p, 0.94 * p_fade)
                        if t_hit < 0.26:
                            su = t_hit / 0.26
                            sr = max(1.1, r_drop * 0.36 * (1.0 - su))
                            sdx = r_drop * (1.1 + 1.45 * su)
                            sdy = r_drop * 0.95 * math.sin(su * math.pi)
                            _editorial_stamp_fluid_blob(field, x_drop - sdx, wall_bot_f - sdy, sr, sr, 0.78 * (1.0 - su))
                            _editorial_stamp_fluid_blob(field, x_drop + sdx, wall_bot_f - sdy, sr, sr, 0.78 * (1.0 - su))

                if k_back <= 1 and s_fall < t_cycle * 0.95:
                    g_sat = gamma * 2.15
                    vt_sat = (g_base * 0.52) / max(0.3, g_sat)
                    e_sat = math.exp(-g_sat * s_fall)
                    y_sat = ey0 + l_crit * 0.58 + vt_sat * s_fall - (vt_sat / max(0.2, g_sat)) * (1.0 - e_sat)
                    if y_sat < wall_bot_f - 1.5:
                        dy_s = max(0.0, y_sat - ey0)
                        x_sat = ex0 + m_amp * math.sin(dy_s * m_k1 + ph_ck) * min(1.0, dy_s * inv_ramp) + ((1 if (c_sd % 2 == 0) else -1) * r_drop * 0.22)
                        r_sat = max(1.4, r_drop * 0.38)
                        _editorial_stamp_fluid_blob(field, x_sat, y_sat, r_sat, r_sat * 1.30, 0.84)

    # 5. Active-pixel-masked 2.5D normal-mapped PBR shading (only shades ~15% active liquid pixels!)
    if cv2_mod is not None:
        field_s = cv2_mod.GaussianBlur(field, (0, 0), sigmaX=0.85)
    else:
        field_s = field
    T0, T1 = np.float32(0.33), np.float32(0.44)
    alpha = np.clip((field_s - T0) * np.float32(1.0 / (0.44 - 0.33)), np.float32(0.0), np.float32(1.0))
    alpha = alpha * alpha * (np.float32(3.0) - np.float32(2.0) * alpha)
    mask = alpha > np.float32(0.004)
    if not bool(np.any(mask)):
        return

    dome = np.clip((field_s - T0) * np.float32(1.0 / 0.68), np.float32(0.0), np.float32(1.0))
    z = np.sqrt(np.maximum(np.float32(0.0), np.float32(1.0) - (np.float32(1.0) - dome) ** 2))
    if cv2_mod is not None:
        gx = cv2_mod.Sobel(z, cv2_mod.CV_32F, 1, 0, ksize=3) * np.float32(0.25)
        gy = cv2_mod.Sobel(z, cv2_mod.CV_32F, 0, 1, ksize=3) * np.float32(0.25)
    else:
        gy, gx = np.gradient(z)
        gx = gx.astype(np.float32)
        gy = gy.astype(np.float32)

    # Slice ONLY active pixels for all transcendental/power BRDF operations
    bump = np.float32(3.8 if is_mercury else (3.3 if is_blood else 3.6))
    nx_m = -gx[mask] * bump
    ny_m = -gy[mask] * bump
    nz_m = np.ones_like(nx_m)
    inv_l = np.float32(1.0) / np.sqrt(nx_m * nx_m + ny_m * ny_m + np.float32(1.000001))
    nx_m *= inv_l
    ny_m *= inv_l
    nz_m *= inv_l
    rx_m = np.float32(2.0) * nz_m * nx_m
    ry_m = np.float32(2.0) * nz_m * ny_m

    ndh1 = np.clip(nx_m * np.float32(-0.34) + ny_m * np.float32(-0.42) + nz_m * np.float32(0.842), np.float32(0.0), np.float32(1.0))
    spec_sharp = np.power(ndh1, np.float32(76.0))
    spec_broad = np.power(ndh1, np.float32(14.0))
    ndh2 = np.clip(nx_m * np.float32(0.45) + ny_m * np.float32(0.36) + nz_m * np.float32(0.817), np.float32(0.0), np.float32(1.0))
    spec_rim = np.power(ndh2, np.float32(34.0))
    diff = np.clip(nx_m * np.float32(-0.48) + ny_m * np.float32(-0.60) + nz_m * np.float32(0.64), np.float32(0.0), np.float32(1.0))
    fresnel = np.power(np.clip(np.float32(1.0) - nz_m, np.float32(0.0), np.float32(1.0)), np.float32(2.2))
    env_r1 = np.power(np.clip(np.float32(1.0) - np.abs(ry_m * np.float32(1.35) + rx_m * np.float32(0.65) + np.float32(0.42)), np.float32(0.0), np.float32(1.0)), np.float32(6.5))
    env_r2 = np.power(np.clip(np.float32(1.0) - np.abs(ry_m * np.float32(1.1) - rx_m * np.float32(0.9) - np.float32(0.55)), np.float32(0.0), np.float32(1.0)), np.float32(8.0))

    rgba_pack = np.zeros((fh, fw, 4), dtype=np.float32)
    a_m = alpha[mask]
    if is_mercury:
        tr = 212.0 * 0.80 + float(fr_c) * 0.20
        tg = 222.0 * 0.80 + float(fg_c) * 0.20
        tb = 240.0 * 0.80 + float(fb_c) * 0.20
        et = env_r1 * np.float32(0.74) + env_r2 * np.float32(0.38)
        rr = np.clip(4.0 + diff * 10.0 + fresnel * (tr * 0.78) + et * (tr * 0.90) + spec_broad * 28.0 + spec_sharp * 255.0 + spec_rim * 118.0, 0.0, 255.0)
        gg = np.clip(5.0 + diff * 12.0 + fresnel * (tg * 0.80) + et * (tg * 0.92) + spec_broad * 32.0 + spec_sharp * 255.0 + spec_rim * 126.0, 0.0, 255.0)
        bb = np.clip(8.0 + diff * 15.0 + fresnel * (tb * 0.86) + et * (tb * 0.96) + spec_broad * 38.0 + spec_sharp * 255.0 + spec_rim * 142.0, 0.0, 255.0)
    elif is_blood:
        z_m = z[mask]
        trans = np.exp(-z_m * np.float32(2.35))
        cbot = np.clip(ny_m, np.float32(0.0), np.float32(1.0)) * (np.float32(1.0) - z_m * np.float32(0.45))
        rr = np.clip(34.0 + trans * 178.0 + cbot * 72.0 + diff * 34.0 + fresnel * 64.0 + env_r1 * 54.0 + spec_broad * 30.0 + spec_sharp * 248.0 + spec_rim * 95.0, 0.0, 255.0)
        gg = np.clip(2.0 + trans * 12.0 + cbot * 4.0 + diff * 4.0 + env_r1 * 24.0 + spec_sharp * 218.0 + spec_rim * 48.0, 0.0, 255.0)
        bb = np.clip(4.0 + trans * 16.0 + cbot * 6.0 + diff * 5.0 + env_r1 * 28.0 + spec_sharp * 228.0 + spec_rim * 54.0, 0.0, 255.0)
        a_m = a_m * np.clip(np.float32(0.68) + z_m * np.float32(0.32), np.float32(0.0), np.float32(1.0))
        alpha[mask] = a_m
    else:
        gr, gg0, gb = max(145.0, float(fr_c)), max(105.0, float(fg_c)), max(25.0, float(fb_c))
        et = env_r1 * np.float32(0.85) + env_r2 * np.float32(0.45)
        rr = np.clip(gr * (0.24 + diff * 0.42 + fresnel * 0.65 + et * 0.95) + spec_broad * 65.0 + spec_sharp * 255.0 + spec_rim * 135.0, 0.0, 255.0)
        gg = np.clip(gg0 * (0.20 + diff * 0.40 + fresnel * 0.62 + et * 0.92) + spec_broad * 52.0 + spec_sharp * 248.0 + spec_rim * 112.0, 0.0, 255.0)
        bb = np.clip(gb * (0.14 + diff * 0.30 + fresnel * 0.50 + et * 0.72) + spec_broad * 22.0 + spec_sharp * 222.0 + spec_rim * 68.0, 0.0, 255.0)

    rgba_pack[mask, 0] = rr * a_m
    rgba_pack[mask, 1] = gg * a_m
    rgba_pack[mask, 2] = bb * a_m
    rgba_pack[mask, 3] = a_m

    # 3D wall contact shadow & optional subtle aura
    sh_dx = max(1, int(round(3.0 * sx)))
    sh_dy = max(1, int(round(5.0 * sy)))
    sh_a = np.zeros_like(alpha)
    if sh_dy < fh and sh_dx < fw:
        sh_a[sh_dy:, sh_dx:] = alpha[:-sh_dy, :-sh_dx]
    if cv2_mod is not None:
        sh_a = cv2_mod.GaussianBlur(sh_a, (0, 0), sigmaX=max(1.0, 2.4 * sx)) * np.float32(0.68)
    else:
        sh_a = sh_a * np.float32(0.55)

    gl_a = None
    if cv2_mod is not None and glow_mul > 0.05 and (is_gold or (is_blood and glow_mul > 0.25) or (is_mercury and glow_mul > 0.35)):
        gl_s = (0.32 if is_gold else (0.20 if is_blood else 0.14)) * min(1.4, glow_mul) * (1.0 + 0.45 * beat_energy)
        gl_a = cv2_mod.GaussianBlur(alpha, (0, 0), sigmaX=max(1.6, 6.2 * sx)) * np.float32(gl_s)

    if cv2_mod is not None:
        rgba_up = cv2_mod.resize(rgba_pack, (rw, rh), interpolation=cv2_mod.INTER_LINEAR)
        sh_up = cv2_mod.resize(sh_a, (rw, rh), interpolation=cv2_mod.INTER_LINEAR)
        gl_up = cv2_mod.resize(gl_a, (rw, rh), interpolation=cv2_mod.INTER_LINEAR) if gl_a is not None else None
    else:
        from PIL import Image as _PILImg
        def _up2d(arr2d):
            im = _PILImg.fromarray(arr2d, mode="F").resize((rw, rh), _PILImg.Resampling.BILINEAR)
            return np.asarray(im, dtype=np.float32)
        rgba_up = np.stack([_up2d(rgba_pack[:, :, c]) for c in range(4)], axis=2)
        sh_up = _up2d(sh_a)
        gl_up = _up2d(gl_a) if gl_a is not None else None

    roi = dst_rgb_f32[ry0:ry1, rx0:rx1]
    am = np.float32(max(0.0, min(1.0, alpha_mul)))
    roi *= (np.float32(1.0) - np.clip(sh_up * am, np.float32(0.0), np.float32(0.85))[:, :, None])
    if gl_up is not None:
        g_col = np.array(
            [float(fr_c), float(fg_c), float(fb_c)] if is_gold else ([180.0, 14.0, 22.0] if is_blood else [180.0, 198.0, 222.0]),
            dtype=np.float32,
        )
        roi += (gl_up * am)[:, :, None] * g_col[None, None, :]
        np.clip(roi, 0.0, 255.0, out=roi)
    a_liq = np.clip(rgba_up[:, :, 3:4] * am, np.float32(0.0), np.float32(1.0))
    roi *= (np.float32(1.0) - a_liq)
    roi += rgba_up[:, :, :3] * am
    np.clip(roi, 0.0, 255.0, out=roi)


def _editorial_perim_point(s_norm: float, x0: float, y0: float, side: float) -> tuple[float, float, float, float]:
    """Maps normalized perimeter coordinate s_norm in [0, 4) -> (x, y, out_nx, out_ny) clockwise from top-left."""
    u = float(s_norm) % 4.0
    if u < 1.0:
        return x0 + u * side, y0, 0.0, -1.0
    if u < 2.0:
        return x0 + side, y0 + (u - 1.0) * side, 1.0, 0.0
    if u < 3.0:
        return x0 + (3.0 - u) * side, y0 + side, 0.0, 1.0
    return x0, y0 + (4.0 - u) * side, -1.0, 0.0


def _editorial_hsv_to_rgb255(h: float, s: float, v: float) -> tuple[float, float, float]:
    hh = (h % 1.0) * 6.0
    i = int(math.floor(hh))
    f = hh - i
    p = v * (1.0 - s)
    q = v * (1.0 - f * s)
    tt = v * (1.0 - (1.0 - f) * s)
    if i == 0:
        r, g, b = v, tt, p
    elif i == 1:
        r, g, b = q, v, p
    elif i == 2:
        r, g, b = p, v, tt
    elif i == 3:
        r, g, b = p, q, v
    elif i == 4:
        r, g, b = tt, p, v
    else:
        r, g, b = v, p, q
    return r * 255.0, g * 255.0, b * 255.0


def _editorial_render_physics_luminous_frame_onto_rgb(
    dst_rgb_f32: "np.ndarray",
    t: float,
    c_cx: float,
    c_cy: float,
    side_q: int,
    style: str,
    cfg: dict,
    bg_luma: float,
    S: float,
    alpha_mul: float = 1.0,
    beat_energy: float = 0.0,
    cv2_mod=None,
):
    """
    Deterministic luminous & energy animated square frames:
    - anim_neon_plasma: counter-rotating HDR plasma comets + glowing border + buoyant ember sparks
    - anim_electric_arc: crackling deterministic branching fractal lightning arcs around all 4 sides
    - anim_luminous_prism: sleek rotating studio optical caustic sweep + iridescent prismatic dispersion + corner glints
    """
    import numpy as np
    from PIL import Image, ImageDraw

    if alpha_mul <= 0.002 or side_q < 16:
        return
    H, W = dst_rgb_f32.shape[:2]
    side = float(side_q)
    half = side * 0.5
    width_mul = float(_xp_num(cfg.get("coverFrameWidth"), 1.0, 0.5, 2.2))
    glow_mul = float(_xp_num(cfg.get("coverFrameGlow"), 0.85, 0.0, 1.5))
    speed = float(_xp_num(cfg.get("coverFrameSpeed"), 1.0, 0.25, 2.5))
    density = float(_xp_num(cfg.get("coverFrameDensity"), 1.0, 0.3, 2.0))

    default_hex = "#00E5FF" if style == "anim_neon_plasma" else ("#38BDF8" if style == "anim_electric_arc" else "#E2E8F0")
    fr_c, fg_c, fb_c = _editorial_hex_to_rgb(_editorial_normalize_hex(cfg.get("coverFrameColor") or default_hex, default_hex))
    # Secondary complementary accent
    sec_r = min(255.0, max(40.0, 255.0 - fr_c * 0.45 + fb_c * 0.35))
    sec_g = min(255.0, max(35.0, fg_c * 0.55 + 65.0))
    sec_b = min(255.0, max(60.0, 255.0 - fg_c * 0.35 + fr_c * 0.25))

    pad = max(36, int(round(side * 0.24 * max(0.85, min(1.5, width_mul)))))
    x0_c = float(c_cx) - half
    y0_c = float(c_cy) - half
    rx0 = max(0, int(math.floor(x0_c - pad)))
    ry0 = max(0, int(math.floor(y0_c - pad)))
    rx1 = min(W, int(math.ceil(x0_c + side + pad)))
    ry1 = min(H, int(math.ceil(y0_c + side + pad)))
    rw, rh = rx1 - rx0, ry1 - ry0
    if rw < 16 or rh < 16:
        return

    lx0 = x0_c - rx0
    ly0 = y0_c - ry0
    lx1 = lx0 + side
    ly1 = ly0 + side
    bw = max(2.0, side * 0.014 * width_mul)
    t_eff = float(t) * speed
    pulse = 1.0 + 0.35 * beat_energy

    # Additive RGB canvas (float32 0..255) for crisp light & HDR bloom
    add_im = Image.new("RGBA", (rw, rh), (0, 0, 0, 0))
    dr = ImageDraw.Draw(add_im)

    if style == "anim_neon_plasma":
        # 1. Base neon glass tube around all 4 sides
        tube_w = max(2, int(round(bw * 1.15)))
        core_w = max(1, int(round(bw * 0.42)))
        dr.rectangle([lx0 - bw * 0.35, ly0 - bw * 0.35, lx1 + bw * 0.35, ly1 + bw * 0.35], outline=(int(fr_c), int(fg_c), int(fb_c), 165), width=tube_w)
        dr.rectangle([lx0 - bw * 0.35, ly0 - bw * 0.35, lx1 + bw * 0.35, ly1 + bw * 0.35], outline=(min(255, int(fr_c * 0.4 + 155)), min(255, int(fg_c * 0.4 + 155)), min(255, int(fb_c * 0.4 + 155)), 155), width=core_w)

        # 2. Dual counter-rotating HDR plasma comets racing seamlessly around all 4 sides
        n_comets = 2
        tail_len = 0.72 * min(1.35, max(0.65, density))
        n_steps = 38
        for ci in range(n_comets):
            dir_s = 1.0 if ci == 0 else -1.0
            head = (t_eff * (0.68 if ci == 0 else 0.52) * dir_s + ci * 2.0) % 4.0
            col_c = (fr_c, fg_c, fb_c) if ci == 0 else (sec_r, sec_g, sec_b)
            pts = []
            for k in range(n_steps + 1):
                u = k / float(n_steps)
                s_pos = (head - dir_s * u * tail_len) % 4.0
                px, py, nx, ny = _editorial_perim_point(s_pos, lx0 - bw * 0.35, ly0 - bw * 0.35, side + bw * 0.70)
                wob = math.sin(u * 14.0 - t_eff * 6.0 + ci * 2.1) * bw * 0.30 * (1.0 - u)
                pts.append((px + nx * wob, py + ny * wob))
            for k in range(n_steps):
                u = k / float(n_steps)
                fade = (1.0 - u) ** 1.65
                lw_out = max(1, int(round(bw * (2.6 * fade + 0.45) * pulse)))
                lw_in = max(1, int(round(bw * (1.15 * fade + 0.25) * pulse)))
                a_out = max(0, min(255, int(round(230 * fade))))
                a_in = max(0, min(255, int(round(255 * (fade ** 0.8)))))
                dr.line([pts[k], pts[k + 1]], fill=(int(col_c[0]), int(col_c[1]), int(col_c[2]), a_out), width=lw_out)
                dr.line([pts[k], pts[k + 1]], fill=(255, 255, 255, a_in), width=lw_in)
            hx, hy = pts[0]
            hr = max(2.5, bw * 1.45 * pulse)
            dr.ellipse([hx - hr, hy - hr, hx + hr, hy + hr], fill=(255, 255, 255, 250))

        # 3. Buoyant glowing plasma sparks drifting outward from edges
        n_sparks = max(10, int(round(26 * density)))
        for si in range(n_sparks):
            sd = 7100 + si * 59
            per = 1.6 + 2.2 * _editorial_anim_rand01(sd)
            ph = _editorial_anim_rand01(sd + 1) * per
            cyc = int(math.floor((t_eff + ph) / per))
            u = ((t_eff + ph) % per) / per
            s_edge = _editorial_anim_rand01(sd + (cyc & 0xFFFF) * 13 + 2) * 4.0
            ex, ey, nx, ny = _editorial_perim_point(s_edge, lx0 - bw * 0.35, ly0 - bw * 0.35, side + bw * 0.70)
            drift_out = (bw * 0.8 + pad * 0.55 * _editorial_anim_rand01(sd + 3)) * (u ** 0.82)
            drift_up = pad * 0.42 * u * (0.4 + 0.6 * _editorial_anim_rand01(sd + 4))
            swirl = math.sin(u * 8.0 + sd) * bw * 1.1
            sx_p = ex + nx * drift_out + (-ny) * swirl
            sy_p = ey + ny * drift_out - drift_up
            life = math.sin(u * math.pi) ** 0.7
            sr = max(1.0, bw * (0.32 + 0.40 * _editorial_anim_rand01(sd + 5)) * (1.0 - 0.55 * u))
            cc = (fr_c, fg_c, fb_c) if (si % 3 != 0) else (sec_r, sec_g, sec_b)
            a_s = max(0, min(255, int(round(235 * life))))
            dr.ellipse([sx_p - sr * 1.6, sy_p - sr * 1.6, sx_p + sr * 1.6, sy_p + sr * 1.6], fill=(int(cc[0]), int(cc[1]), int(cc[2]), int(a_s * 0.65)))
            dr.ellipse([sx_p - sr * 0.75, sy_p - sr * 0.75, sx_p + sr * 0.75, sy_p + sr * 0.75], fill=(255, 255, 255, a_s))

    elif style == "anim_electric_arc":
        # Energized dark-core base rail
        dr.rectangle([lx0 - bw * 0.25, ly0 - bw * 0.25, lx1 + bw * 0.25, ly1 + bw * 0.25], outline=(int(fr_c), int(fg_c), int(fb_c), 120), width=max(1, int(round(bw * 0.7))))
        step_idx = int(math.floor(t_eff * 12.0))
        sub_f = (t_eff * 12.0) - step_idx
        n_layers = 2 if density >= 0.7 else 1
        n_segs = max(14, int(round(20 * min(1.5, max(0.6, density)))))
        amp_base = max(4.0, side * 0.026 * width_mul * (1.0 + 0.42 * beat_energy))

        corners = [
            (lx0 - bw * 0.25, ly0 - bw * 0.25),
            (lx1 + bw * 0.25, ly0 - bw * 0.25),
            (lx1 + bw * 0.25, ly1 + bw * 0.25),
            (lx0 - bw * 0.25, ly1 + bw * 0.25),
        ]
        normals = [(0.0, -1.0), (1.0, 0.0), (0.0, 1.0), (-1.0, 0.0)]

        for lay in range(n_layers):
            amp_l = amp_base * (1.0 if lay == 0 else 0.62)
            lw_g = max(2, int(round(bw * (1.65 if lay == 0 else 1.05))))
            lw_c = max(1, int(round(bw * (0.62 if lay == 0 else 0.36))))
            for ei in range(4):
                p0x, p0y = corners[ei]
                p1x, p1y = corners[(ei + 1) % 4]
                nx, ny = normals[ei]
                pts = []
                for k in range(n_segs + 1):
                    u = k / float(n_segs)
                    bx = p0x + (p1x - p0x) * u
                    by = p0y + (p1y - p0y) * u
                    if k == 0 or k == n_segs:
                        pts.append((bx, by))
                        continue
                    env = math.sin(u * math.pi) ** 0.45
                    sd0 = 9000 + lay * 1009 + ei * 211 + k * 19 + (step_idx & 0xFFFF) * 37
                    sd1 = 9000 + lay * 1009 + ei * 211 + k * 19 + ((step_idx + 1) & 0xFFFF) * 37
                    j0 = (_editorial_anim_rand01(sd0) - 0.5) * 2.0
                    j1 = (_editorial_anim_rand01(sd1) - 0.5) * 2.0
                    disp = (j0 + (j1 - j0) * sub_f * 0.45) * amp_l * env
                    px = bx + nx * disp
                    py = by + ny * disp
                    pts.append((px, py))

                    # Occasional branching fractal lightning forks shooting outward
                    if lay == 0 and k % max(3, int(round(5 / max(0.5, density)))) == 2:
                        if _editorial_anim_rand01(sd0 + 7) > 0.42:
                            flen = amp_l * (0.9 + 1.45 * _editorial_anim_rand01(sd0 + 8))
                            tang_s = (_editorial_anim_rand01(sd0 + 9) - 0.5) * 1.4
                            tx, ty = (p1x - p0x) / max(1.0, side), (p1y - p0y) / max(1.0, side)
                            mx = px + (nx * 0.55 + tx * tang_s * 0.5) * flen
                            my = py + (ny * 0.55 + ty * tang_s * 0.5) * flen
                            ex_f = px + (nx * 1.05 + tx * tang_s) * flen
                            ey_f = py + (ny * 1.05 + ty * tang_s) * flen
                            dr.line([(px, py), (mx, my), (ex_f, ey_f)], fill=(int(fr_c), int(fg_c), int(fb_c), 195), width=max(1, lw_g // 2))
                            dr.line([(px, py), (mx, my), (ex_f, ey_f)], fill=(255, 255, 255, 215), width=1)
                dr.line(pts, fill=(int(fr_c), int(fg_c), int(fb_c), 225 if lay == 0 else 155), width=lw_g, joint="curve")
                dr.line(pts, fill=(255, 255, 255, 248 if lay == 0 else 190), width=lw_c, joint="curve")

        # Hot corner plasma nodes
        cr_r = max(2.5, bw * 1.35 * pulse)
        for cx_n, cy_n in corners:
            dr.ellipse([cx_n - cr_r * 1.8, cy_n - cr_r * 1.8, cx_n + cr_r * 1.8, cy_n + cr_r * 1.8], fill=(int(fr_c), int(fg_c), int(fb_c), 185))
            dr.ellipse([cx_n - cr_r * 0.85, cy_n - cr_r * 0.85, cx_n + cr_r * 0.85, cy_n + cr_r * 0.85], fill=(255, 255, 255, 250))

    else:
        # anim_luminous_prism: luxury optical glass bevel + rotating rainbow caustic sweep + corner glints
        bevel_w = max(2, int(round(bw * 1.55)))
        n_segs = 120
        off = bw * 0.55
        s_len = side + off * 2.0
        for k in range(n_segs):
            s0 = (k / float(n_segs)) * 4.0
            s1 = ((k + 1.15) / float(n_segs)) * 4.0
            p0 = _editorial_perim_point(s0, lx0 - off, ly0 - off, s_len)
            p1 = _editorial_perim_point(s1, lx0 - off, ly0 - off, s_len)
            hue = (s0 * 0.25 + t_eff * 0.16) % 1.0
            pr, pg, pb = _editorial_hsv_to_rgb255(hue, 0.72, 1.0)
            # Blend subtle spectral iridescence with user's frame color
            mr = pr * 0.62 + fr_c * 0.38
            mg = pg * 0.62 + fg_c * 0.38
            mb = pb * 0.62 + fb_c * 0.38
            # Dual rotating caustic highlight waves
            ang = (s0 / 4.0) * 6.2831853 - t_eff * 1.45
            caustic = (max(0.0, math.cos(ang)) ** 6.0) + 0.72 * (max(0.0, math.cos(ang + math.pi)) ** 6.0)
            caustic = min(1.0, caustic * pulse)
            a_seg = max(45, min(255, int(round(88 + 165 * caustic))))
            cr = min(255, int(round(mr * (1.0 - 0.65 * caustic) + 255.0 * (0.65 * caustic))))
            cg = min(255, int(round(mg * (1.0 - 0.65 * caustic) + 255.0 * (0.65 * caustic))))
            cb = min(255, int(round(mb * (1.0 - 0.65 * caustic) + 255.0 * (0.65 * caustic))))
            dr.line([(p0[0], p0[1]), (p1[0], p1[1])], fill=(cr, cg, cb, a_seg), width=bevel_w)
            if caustic > 0.22:
                dr.line([(p0[0], p0[1]), (p1[0], p1[1])], fill=(255, 255, 255, min(255, int(round(240 * caustic)))), width=max(1, bevel_w // 3))

        # Crisp inner luxury hairline
        dr.rectangle([lx0, ly0, lx1, ly1], outline=(255, 255, 255, 165), width=max(1, int(round(bw * 0.32))))

        # 4-point optical corner star glints that flare smoothly as the caustic sweep passes each corner
        c_pts = [
            (lx0 - off, ly0 - off, 0.0),
            (lx1 + off, ly0 - off, 1.0),
            (lx1 + off, ly1 + off, 2.0),
            (lx0 - off, ly1 + off, 3.0),
        ]
        for gx, gy, cs in c_pts:
            ang = (cs / 4.0) * 6.2831853 - t_eff * 1.45
            flare = max(0.0, math.cos(ang)) ** 4.0 + 0.7 * (max(0.0, math.cos(ang + math.pi)) ** 4.0)
            flare = min(1.0, flare * pulse)
            if flare > 0.12:
                arm = bw * (2.6 + 5.2 * flare) * min(1.4, max(0.7, density))
                w_arm = max(1.0, bw * (0.45 + 0.45 * flare))
                a_f = min(255, int(round(245 * flare)))
                dr.polygon([(gx, gy - arm), (gx + w_arm, gy), (gx, gy + arm), (gx - w_arm, gy)], fill=(255, 255, 255, a_f))
                dr.polygon([(gx - arm, gy), (gx, gy + w_arm), (gx + arm, gy), (gx, gy - w_arm)], fill=(255, 255, 255, a_f))

    # Composite with HDR multi-radius additive bloom onto dst_rgb_f32
    arr = np.asarray(add_im, dtype=np.float32)
    a_c = arr[:, :, 3:4] * np.float32(1.0 / 255.0)
    pre = arr[:, :, :3] * a_c
    am = np.float32(max(0.0, min(1.0, alpha_mul)))

    bloom = np.zeros_like(pre)
    if glow_mul > 0.03 and cv2_mod is not None:
        sig1 = max(1.6, 5.5 * S * glow_mul)
        sig2 = max(3.5, 16.0 * S * glow_mul)
        b1 = cv2_mod.GaussianBlur(pre, (0, 0), sigmaX=sig1)
        b2 = cv2_mod.GaussianBlur(pre, (0, 0), sigmaX=sig2)
        g_gain = np.float32(min(1.85, glow_mul * (0.95 if style == "anim_luminous_prism" else 1.25) * (1.0 + 0.45 * beat_energy)))
        bloom = (b1 * np.float32(0.72) + b2 * np.float32(0.65)) * g_gain

    roi = dst_rgb_f32[ry0:ry1, rx0:rx1]
    # Add bloom additively (luminous light) + alpha-over the crisp white-hot core
    if glow_mul > 0.03 and cv2_mod is not None:
        roi += bloom * am
    a_eff = np.clip(a_c * am, np.float32(0.0), np.float32(1.0))
    roi *= (np.float32(1.0) - a_eff * np.float32(0.75))
    roi += pre * am
    np.clip(roi, 0.0, 255.0, out=roi)


def _editorial_render_animated_physics_frame_onto_rgb(
    dst_rgb_f32: "np.ndarray",
    t: float,
    c_cx: float,
    c_cy: float,
    side_q: int,
    cfg: dict,
    bg_luma: float,
    S: float,
    alpha_mul: float = 1.0,
    beat_energy: float = 0.0,
    cv2_mod=None,
):
    """Unified dispatcher for all animated physics & luminous cover frames."""
    style = str(cfg.get("coverFrameStyle") or "none").strip().lower()
    if style in _EDITORIAL_ANIM_LIQUID_FRAME_IDS:
        _editorial_render_physics_liquid_frame_onto_rgb(
            dst_rgb_f32, t, c_cx, c_cy, side_q, style, cfg, bg_luma, S,
            alpha_mul=alpha_mul, beat_energy=beat_energy, cv2_mod=cv2_mod,
        )
    elif style in _EDITORIAL_ANIM_LUMINOUS_FRAME_IDS:
        _editorial_render_physics_luminous_frame_onto_rgb(
            dst_rgb_f32, t, c_cx, c_cy, side_q, style, cfg, bg_luma, S,
            alpha_mul=alpha_mul, beat_energy=beat_energy, cv2_mod=cv2_mod,
        )


def _editorial_composite_cover_rgb_onto_frame(
    dst_rgb_f32: "np.ndarray", cov_rgb_u8: "np.ndarray", x0: int, y0: int, alpha_mul: float = 1.0
):
    """Composites an opaque RGB uint8 square cover video frame onto float32 [0..255] RGB frame in-place."""
    if alpha_mul <= 0.001:
        return
    import numpy as np

    dh, dw = dst_rgb_f32.shape[:2]
    sh, sw = cov_rgb_u8.shape[:2]
    dx0 = max(0, int(x0))
    dy0 = max(0, int(y0))
    dx1 = min(dw, int(x0) + sw)
    dy1 = min(dh, int(y0) + sh)
    if dx1 <= dx0 or dy1 <= dy0:
        return
    sx0 = dx0 - int(x0)
    sy0 = dy0 - int(y0)
    sx1 = sx0 + (dx1 - dx0)
    sy1 = sy0 + (dy1 - dy0)
    patch = cov_rgb_u8[sy0:sy1, sx0:sx1].astype(np.float32)
    if alpha_mul >= 0.999:
        dst_rgb_f32[dy0:dy1, dx0:dx1] = patch
    else:
        a = np.float32(alpha_mul)
        dst_rgb_f32[dy0:dy1, dx0:dx1] = dst_rgb_f32[dy0:dy1, dx0:dx1] * (np.float32(1.0) - a) + patch * a


_EDITORIAL_BEAT_CACHE: dict = {}
_EDITORIAL_BEAT_CACHE_LOCK = threading.Lock()


def _editorial_analyze_audio_beats(
    audio_path: str,
    sample_fps: int = 60,
    use_cuda: bool = False,
    torch_mod=None,
) -> dict:
    """
    Fast, dependency-free (FFmpeg PCM + NumPy/CUDA STFT) audio beat analyzer for the 1:1 Cover Unit.
    Extracts 4 normalized [0..1] envelopes in a single pass (bass, rms, onset, spectral_flux) with
    RAM + disk caching so Live Preview, Local CPU, and Colab GPU share 100% identical beat curves.
    """
    import numpy as np

    p_obj = Path(audio_path).expanduser().resolve()
    if not p_obj.is_file():
        return {"ok": False, "error": f"Audio file not found: {audio_path}"}
    st = p_obj.stat()
    sfps = max(24, min(60, int(sample_fps or 60)))
    sig_raw = f"{p_obj}:{st.st_size}:{st.st_mtime_ns}:{sfps}:v2"
    cache_hash = hashlib.sha1(sig_raw.encode("utf-8")).hexdigest()[:16]

    with _EDITORIAL_BEAT_CACHE_LOCK:
        hit = _EDITORIAL_BEAT_CACHE.get(cache_hash)
        if hit is not None:
            return hit

    cache_dir = TMP_DIR / "editorial_beat_cache"
    cache_file = cache_dir / f"beat_{cache_hash}.json"
    if cache_file.is_file():
        try:
            loaded = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded.get("ok") and isinstance(loaded.get("methods"), dict):
                with _EDITORIAL_BEAT_CACHE_LOCK:
                    if len(_EDITORIAL_BEAT_CACHE) > 24:
                        _EDITORIAL_BEAT_CACHE.clear()
                    _EDITORIAL_BEAT_CACHE[cache_hash] = loaded
                return loaded
        except Exception:
            pass

    sr = 22050
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-i", str(p_obj), "-vn",
        "-acodec", "pcm_s16le", "-ar", str(sr), "-ac", "1",
        "-f", "s16le", "pipe:1",
    ]
    res = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    if res.returncode != 0 or not res.stdout:
        err_tail = (res.stderr or b"").decode("utf-8", errors="ignore")[-240:]
        return {"ok": False, "error": f"FFmpeg audio decode failed: {err_tail}"}

    n_samples = len(res.stdout) // 2
    if n_samples < 512:
        return {"ok": False, "error": "Audio file is too short for beat analysis"}
    y = np.frombuffer(res.stdout[: n_samples * 2], dtype=np.int16).astype(np.float32) * np.float32(1.0 / 32768.0)
    dur = float(n_samples) / float(sr)

    n_fft = 1024
    hop = max(64, int(round(sr / float(sfps))))
    pad = n_fft // 2
    y_pad = np.pad(y, (pad, pad), mode="constant")
    n_frames = max(2, 1 + (len(y_pad) - n_fft) // hop)

    # Frame stride view for exact windowed STFT & RMS
    stride = y_pad.strides[0]
    frames = np.lib.stride_tricks.as_strided(
        y_pad, shape=(n_frames, n_fft), strides=(hop * stride, stride)
    )
    rms_raw = np.sqrt(np.mean(frames * frames, axis=1, dtype=np.float32) + np.float32(1e-12))

    # Compute Hann-windowed STFT magnitude (CUDA GPU on Colab if available, NumPy FFT on CPU)
    mag = None
    if use_cuda and torch_mod is not None:
        try:
            with torch_mod.inference_mode():
                dev = torch_mod.device("cuda:0")
                y_t = torch_mod.from_numpy(y).to(device=dev, dtype=torch_mod.float32)
                win_t = torch_mod.hann_window(n_fft, periodic=True, device=dev, dtype=torch_mod.float32)
                stft_t = torch_mod.stft(
                    y_t, n_fft=n_fft, hop_length=hop, win_length=n_fft,
                    window=win_t, center=True, pad_mode="constant", return_complex=True
                )
                mag = torch_mod.abs(stft_t).transpose(0, 1).contiguous().cpu().numpy().astype(np.float32)
        except Exception:
            mag = None

    if mag is None:
        win = np.hanning(n_fft + 1)[:-1].astype(np.float32)
        mag = np.abs(np.fft.rfft(frames * win[None, :], axis=1)).astype(np.float32)

    # Align frame counts between RMS and STFT
    m_len = min(len(rms_raw), mag.shape[0])
    rms_raw = rms_raw[:m_len]
    mag = mag[:m_len]

    # 1) Bass Kick band (25..155 Hz -> bins 1..7 at 21.53 Hz/bin)
    bass_bins = mag[:, 1:8]
    bass_weights = np.array([1.25, 1.35, 1.25, 1.05, 0.90, 0.75, 0.60], dtype=np.float32)
    bass_raw = np.sqrt(np.sum((bass_bins * bass_weights[None, :]) ** 2, axis=1) + np.float32(1e-12))

    # 2) Spectral Flux (L2 positive+negative full-spectrum transients — avee.py method)
    diff_mag = np.diff(mag, axis=0, prepend=mag[:1])
    flux_raw = np.sqrt(np.sum(diff_mag * diff_mag, axis=1) + np.float32(1e-12))

    # 3) Onset Strength (half-wave rectified bass+mid spectral flux — sharp drum hits)
    pos_diff = np.maximum(np.float32(0.0), diff_mag[:, 1:210])
    onset_w = np.ones((pos_diff.shape[1],), dtype=np.float32)
    onset_w[:10] = np.float32(1.75)
    onset_raw = np.sum(pos_diff * onset_w[None, :], axis=1)

    n_out = max(2, int(round(dur * sfps)))
    src_x = np.linspace(0.0, 1.0, m_len, dtype=np.float32)
    dst_x = np.linspace(0.0, 1.0, n_out, dtype=np.float32)

    def _norm_and_resample(arr: "np.ndarray") -> list[float]:
        a = np.asarray(arr, dtype=np.float32)
        if a.size < 2:
            return [0.0] * n_out
        lo = float(np.percentile(a, 3.0))
        hi = float(np.percentile(a, 98.5))
        if hi - lo < 1e-6:
            lo = float(a.min())
            hi = float(a.max())
        if hi - lo > 1e-6:
            norm = np.clip((a - lo) / (hi - lo), 0.0, 1.0)
        else:
            norm = np.zeros_like(a)
        resamp = np.interp(dst_x, src_x, norm)
        return [round(float(v), 4) for v in resamp]

    result = {
        "ok": True,
        "duration": round(dur, 4),
        "fps": sfps,
        "frames": n_out,
        "methods": {
            "bass": _norm_and_resample(bass_raw),
            "rms": _norm_and_resample(rms_raw),
            "onset": _norm_and_resample(onset_raw),
            "spectral_flux": _norm_and_resample(flux_raw),
        },
    }

    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
    except Exception:
        pass
    with _EDITORIAL_BEAT_CACHE_LOCK:
        if len(_EDITORIAL_BEAT_CACHE) > 24:
            _EDITORIAL_BEAT_CACHE.clear()
        _EDITORIAL_BEAT_CACHE[cache_hash] = result
    return result


def _editorial_build_beat_shaped_curve(beat_data: dict, cfg: dict) -> "np.ndarray":
    """Applies threshold gate, response punch exponent, and asymmetric attack/release smoothing deterministically."""
    import numpy as np

    methods = beat_data.get("methods") or {}
    m_key = str(cfg.get("coverBeatMethod") or "bass").strip().lower()
    raw_list = methods.get(m_key) or methods.get("bass") or methods.get("rms") or []
    if not raw_list:
        return np.zeros((2,), dtype=np.float32)

    thr = float(_xp_num(cfg.get("coverBeatThreshold"), 0.10, 0.0, 0.65))
    punch = float(_xp_num(cfg.get("coverBeatPunch"), 1.25, 0.50, 2.50))
    smooth = float(_xp_num(cfg.get("coverBeatSmooth"), 0.38, 0.0, 0.92))

    raw = np.asarray(raw_list, dtype=np.float32)
    denom = max(0.05, 1.0 - thr)
    gated = np.clip((raw - np.float32(thr)) / np.float32(denom), 0.0, 1.0)
    if abs(punch - 1.0) > 1e-3:
        gated = np.power(gated, np.float32(punch))

    if smooth <= 0.005:
        return gated.astype(np.float32)

    atk_a = float(1.0 - smooth * 0.45)
    rel_a = float(1.0 - smooth * 0.90)
    out = np.empty_like(gated, dtype=np.float32)
    cur = float(gated[0])
    out[0] = cur
    for i in range(1, len(gated)):
        v = float(gated[i])
        alpha = atk_a if v > cur else rel_a
        cur = cur + alpha * (v - cur)
        out[i] = cur
    return out


def _editorial_sample_beat_state(
    t: float, shaped_curve: "np.ndarray", sample_fps: int, cfg: dict, H_out: int
) -> dict:
    """Evaluates deterministic per-frame beat transform/lighting parameters strictly for the 1:1 cover unit."""
    n = len(shaped_curve)
    if n <= 1:
        e = 0.0
    else:
        pos = max(0.0, float(t) * float(sample_fps))
        i0 = int(pos)
        if i0 >= n - 1:
            e = float(shaped_curve[n - 1])
        else:
            frac = pos - i0
            e = float(shaped_curve[i0]) * (1.0 - frac) + float(shaped_curve[i0 + 1]) * frac
    e = max(0.0, min(1.0, e))

    master = float(_xp_num(cfg.get("coverBeatIntensity"), 1.0, 0.05, 2.50))
    zoom_amt = float(_xp_num(cfg.get("coverBeatZoom"), 0.10, 0.0, 0.35))
    zoom_mode = str(cfg.get("coverBeatZoomMode") or "unit").strip().lower()
    color_pulse = float(_xp_num(cfg.get("coverBeatColorPulse"), 0.35, 0.0, 1.0))
    glow_amt = float(_xp_num(cfg.get("coverBeatGlow"), 0.30, 0.0, 1.0))
    shake_amt = float(_xp_num(cfg.get("coverBeatShake"), 0.0, 0.0, 1.0))

    zoom_delta = min(0.48, e * zoom_amt * master)
    if zoom_mode == "inner":
        unit_scale = 1.0
        inner_zoom = 1.0 + zoom_delta
    elif zoom_mode == "both":
        unit_scale = 1.0 + zoom_delta * 0.58
        inner_zoom = 1.0 + zoom_delta * 0.58
    else:
        unit_scale = 1.0 + zoom_delta
        inner_zoom = 1.0

    bright_mul = 1.0 + min(0.45, e * color_pulse * master * 0.24)
    sat_mul = 1.0 + min(0.75, e * color_pulse * master * 0.38)
    glow_strength = min(1.65, e * glow_amt * master * 1.15)

    dx_px = 0.0
    dy_px = 0.0
    if shake_amt > 0.002 and e > 0.12:
        shake_gate = (e - 0.12) / 0.88
        amp_px = float(H_out) * 0.014 * shake_amt * min(1.8, e * master) * shake_gate
        dx_px = amp_px * math.sin(t * 47.0 + 0.7)
        dy_px = amp_px * math.cos(t * 53.0 + 1.9)

    return {
        "energy": e,
        "eff": e * master,
        "unit_scale": unit_scale,
        "inner_zoom": inner_zoom,
        "bright_mul": bright_mul,
        "sat_mul": sat_mul,
        "glow_strength": glow_strength,
        "dx_px": dx_px,
        "dy_px": dy_px,
    }


def _editorial_apply_cover_beat_zoom_and_grade(
    rgb_u8: "np.ndarray",
    target_side: int,
    inner_zoom: float = 1.0,
    bright_mul: float = 1.0,
    sat_mul: float = 1.0,
    cv2_mod=None,
    use_cuda: bool = False,
    torch_mod=None,
) -> "np.ndarray":
    """High-quality inner crop-zoom, resize to target_side, and brightness/saturation pulse strictly for the cover tile."""
    import numpy as np

    h, w = rgb_u8.shape[:2]
    src = rgb_u8
    if inner_zoom > 1.001:
        z = min(1.85, float(inner_zoom))
        cw = max(8, int(round(w / z)))
        ch = max(8, int(round(h / z)))
        x0 = (w - cw) // 2
        y0 = (h - ch) // 2
        src = src[y0 : y0 + ch, x0 : x0 + cw]

    needs_resize = (src.shape[0] != target_side or src.shape[1] != target_side)
    needs_grade = (abs(bright_mul - 1.0) > 0.002 or abs(sat_mul - 1.0) > 0.002)

    if use_cuda and torch_mod is not None and (needs_resize or needs_grade):
        try:
            with torch_mod.inference_mode():
                dev = torch_mod.device("cuda:0")
                t_im = torch_mod.from_numpy(np.ascontiguousarray(src)).to(device=dev, dtype=torch_mod.float32)
                t_im = t_im.permute(2, 0, 1).unsqueeze(0).mul_(1.0 / 255.0)
                if needs_resize:
                    t_im = torch_mod.nn.functional.interpolate(
                        t_im, size=(target_side, target_side), mode="bilinear", align_corners=False
                    )
                if abs(sat_mul - 1.0) > 0.002:
                    luma = t_im[:, 0:1] * 0.2126 + t_im[:, 1:2] * 0.7152 + t_im[:, 2:3] * 0.0722
                    t_im = luma + (t_im - luma) * float(sat_mul)
                if abs(bright_mul - 1.0) > 0.002:
                    t_im = t_im * float(bright_mul)
                out_t = torch_mod.clamp(t_im.squeeze(0) * 255.0 + 0.5, 0.0, 255.0).to(torch_mod.uint8).permute(1, 2, 0).contiguous()
                return out_t.cpu().numpy()
        except Exception:
            pass

    if needs_resize:
        if cv2_mod is not None:
            interp = cv2_mod.INTER_AREA if target_side < src.shape[0] else cv2_mod.INTER_LINEAR
            out = cv2_mod.resize(src, (target_side, target_side), interpolation=interp)
        else:
            from PIL import Image as _PILImg
            out = np.asarray(
                _PILImg.fromarray(src, mode="RGB").resize((target_side, target_side), _PILImg.Resampling.BILINEAR),
                dtype=np.uint8,
            )
    else:
        out = src

    if needs_grade:
        arr = out.astype(np.float32)
        if abs(sat_mul - 1.0) > 0.002:
            luma = (
                arr[:, :, 0:1] * np.float32(0.2126)
                + arr[:, :, 1:2] * np.float32(0.7152)
                + arr[:, :, 2:3] * np.float32(0.0722)
            )
            arr = luma + (arr - luma) * np.float32(sat_mul)
        if abs(bright_mul - 1.0) > 0.002:
            arr *= np.float32(bright_mul)
        out = np.clip(arr + np.float32(0.5), 0.0, 255.0).astype(np.uint8)
    return out


def _editorial_render_beat_aura_sprite(
    side_px: int, tint_hex: str, S: float
) -> tuple["np.ndarray", int, int]:
    """Renders a cached soft square-conforming luminous aura halo behind the 1:1 cover square for beat peaks."""
    import numpy as np
    from PIL import Image as _PILImg, ImageDraw as _PILDraw, ImageFilter as _PILFilter

    r_c, g_c, b_c = _editorial_hex_to_rgb(_editorial_normalize_hex(tint_hex, "#D6B882"))
    pad = max(36, int(round(side_px * 0.24)))
    tw = side_px + pad * 2
    th = side_px + pad * 2
    im = _PILImg.new("RGBA", (tw, th), (0, 0, 0, 0))
    dr = _PILDraw.Draw(im)
    inset = max(2, int(round(4 * S)))
    dr.rounded_rectangle(
        [pad - inset, pad - inset, pad + side_px + inset, pad + side_px + inset],
        radius=max(6, int(round(12 * S))),
        fill=(r_c, g_c, b_c, 155),
    )
    im = im.filter(_PILFilter.GaussianBlur(radius=max(10.0, side_px * 0.085)))
    arr = np.asarray(im, dtype=np.float32) * np.float32(1.0 / 255.0)
    arr[:, :, :3] *= arr[:, :, 3:4]
    return np.ascontiguousarray(arr), pad + side_px // 2, pad + side_px // 2


def _editorial_parse_rate(rate_str: str) -> float:
    s = str(rate_str or "").strip()
    if not s or s in ("0/0", "N/A"):
        return 0.0
    try:
        if "/" in s:
            num_s, den_s = s.split("/", 1)
            den = float(den_s)
            if den <= 0.0:
                return 0.0
            val = float(num_s) / den
        else:
            val = float(s)
        if 0.1 <= val <= 240.0:
            return val
    except Exception:
        pass
    return 0.0


def _editorial_probe_cover_media(local_path: str) -> dict:
    """
    Content-based cover media inspector supporting all static images, animated images
    (GIF, animated WebP, APNG, animated AVIF, multi-frame TIFF), and all FFmpeg video formats
    (MP4, MOV, MKV, AVI, WebM, FLV, WMV, TS/MTS/M2TS, 3GP, OGV, MPG/MPEG, VOB, ProRes, HEVC/10-bit, VFR, rotated).
    """
    p = Path(str(local_path or ""))
    ext = p.suffix.lower()
    out = {
        "path": str(p),
        "ext": ext,
        "kind": "unknown",
        "animated": False,
        "n_frames": 0,
        "duration": 0.0,
        "fps": 0.0,
        "width": 0,
        "height": 0,
        "codec": "",
        "pix_fmt": "",
        "rotation": 0,
        "browser_native": False,
        "has_audio": False,
    }
    if not p.is_file():
        return out

    # Step 1: Pillow inspection for image & animated image formats (crucial for animated WebP/GIF/APNG/TIFF)
    pil_ok = False
    if ext not in _EDITORIAL_COVER_VIDEO_EXTS or ext in _EDITORIAL_COVER_STATIC_IMG_EXTS:
        try:
            from PIL import Image
            with Image.open(p) as im:
                pil_ok = True
                fmt_up = str(im.format or "").upper()
                w, h = im.size
                n_frames = int(getattr(im, "n_frames", 1) or 1)
                is_anim = bool(getattr(im, "is_animated", False)) or (n_frames > 1)
                out["width"] = int(w)
                out["height"] = int(h)
                out["codec"] = fmt_up.lower() or ext.lstrip(".")
                out["n_frames"] = n_frames
                if is_anim and n_frames > 1:
                    total_ms = 0.0
                    sample_limit = min(n_frames, 600)
                    default_ms = float(im.info.get("duration") or 100.0)
                    if default_ms <= 0.0 or (fmt_up == "GIF" and default_ms < 20.0):
                        default_ms = 100.0
                    for idx_f in range(sample_limit):
                        try:
                            im.seek(idx_f)
                            d_ms = float(im.info.get("duration") or 0.0)
                            if d_ms <= 0.0 or (fmt_up == "GIF" and d_ms < 20.0):
                                d_ms = default_ms
                            total_ms += d_ms
                        except EOFError:
                            n_frames = idx_f
                            break
                        except Exception:
                            total_ms += default_ms
                    if n_frames > sample_limit and sample_limit > 0:
                        total_ms *= float(n_frames) / float(sample_limit)
                    dur_s = max(0.05, total_ms / 1000.0)
                    out["kind"] = "animated_image"
                    out["animated"] = True
                    out["n_frames"] = max(2, n_frames)
                    out["duration"] = round(dur_s, 4)
                    out["fps"] = round(min(60.0, max(1.0, out["n_frames"] / dur_s)), 3)
                    # Canvas 2D drawImage(img) freezes animated images on frame 0 -> transcode cached preview MP4
                    out["browser_native"] = False
                    return out
                else:
                    # Could still be animated AVIF/HEIF not exposed as multi-frame by Pillow; double check below for those
                    if ext not in (".avif", ".heic", ".heif"):
                        out["kind"] = "image"
                        out["animated"] = False
                        out["n_frames"] = 1
                        out["browser_native"] = (ext in _EDITORIAL_BROWSER_NATIVE_IMG_EXTS)
                        return out
        except Exception:
            pil_ok = False

    # Step 2: ffprobe inspection for videos, animated AVIF/HEIF, or misnamed files
    try:
        pr = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_streams", "-show_format",
                "-of", "json", str(p),
            ],
            capture_output=True, text=True, timeout=20,
        )
        if pr.returncode == 0 and pr.stdout.strip():
            info = json.loads(pr.stdout)
            streams = info.get("streams") or []
            fmt = info.get("format") or {}
            v_stream = None
            has_aud = False
            for st in streams:
                ct = str(st.get("codec_type") or "").lower()
                if ct == "audio":
                    has_aud = True
                elif ct == "video" and v_stream is None:
                    disp = st.get("disposition") or {}
                    if int(disp.get("attached_pic") or 0) == 1:
                        continue
                    v_stream = st
            out["has_audio"] = has_aud
            if v_stream is not None:
                codec = str(v_stream.get("codec_name") or "").lower()
                pix_fmt = str(v_stream.get("pix_fmt") or "").lower()
                profile = str(v_stream.get("profile") or "").lower()
                vw = int(v_stream.get("width") or 0)
                vh = int(v_stream.get("height") or 0)
                dur = 0.0
                for cand_d in (v_stream.get("duration"), fmt.get("duration")):
                    if cand_d not in (None, "N/A", ""):
                        try:
                            d_f = float(cand_d)
                            if d_f > 0.0:
                                dur = d_f
                                break
                        except Exception:
                            pass
                nb = 0
                if v_stream.get("nb_frames") not in (None, "N/A", ""):
                    try:
                        nb = int(v_stream["nb_frames"])
                    except Exception:
                        nb = 0
                fps_v = _editorial_parse_rate(v_stream.get("avg_frame_rate")) or _editorial_parse_rate(v_stream.get("r_frame_rate"))
                if dur <= 0.0 and nb > 0 and fps_v > 0.0:
                    dur = nb / fps_v
                if nb <= 0 and dur > 0.0 and fps_v > 0.0:
                    nb = max(1, int(round(dur * fps_v)))

                rot = 0
                tags = v_stream.get("tags") or {}
                if tags.get("rotate") not in (None, ""):
                    try:
                        rot = int(round(float(tags["rotate"])))
                    except Exception:
                        rot = 0
                if rot == 0:
                    for sd in (v_stream.get("side_data_list") or []):
                        if isinstance(sd, dict) and sd.get("rotation") not in (None, ""):
                            try:
                                rot = int(round(float(sd["rotation"])))
                                break
                            except Exception:
                                pass

                out["width"] = vw
                out["height"] = vh
                out["codec"] = codec
                out["pix_fmt"] = pix_fmt
                out["duration"] = round(dur, 4) if dur > 0.0 else 0.0
                out["fps"] = round(fps_v, 3) if fps_v > 0.0 else 0.0
                out["n_frames"] = nb
                out["rotation"] = rot

                # Classify animated image vs static image vs video
                still_codecs = {"mjpeg", "png", "bmp", "tiff", "webp", "jpeg2000", "jpegls", "ppm", "pgm", "pbm", "targa", "psd"}
                anim_codecs = {"gif", "apng", "webp"}
                if codec in anim_codecs and (nb > 1 or dur > 0.05):
                    out["kind"] = "animated_image"
                    out["animated"] = True
                    out["browser_native"] = False
                    return out
                if ext in (".avif", ".heic", ".heif") and (nb > 1 or dur > 0.15):
                    out["kind"] = "animated_image"
                    out["animated"] = True
                    out["browser_native"] = False
                    return out
                if (codec in still_codecs and nb <= 1 and dur <= 0.05) or (ext in _EDITORIAL_COVER_STATIC_IMG_EXTS and nb <= 1 and dur <= 0.15):
                    out["kind"] = "image"
                    out["animated"] = False
                    out["n_frames"] = 1
                    out["browser_native"] = (ext in _EDITORIAL_BROWSER_NATIVE_IMG_EXTS)
                    return out

                out["kind"] = "video"
                out["animated"] = True
                rot_clean = (rot % 360 == 0)
                is_8bit_420 = pix_fmt in ("yuv420p", "yuvj420p")
                is_bad_h264_prof = any(k in profile for k in ("10", "4:2:2", "4:4:4", "422", "444"))
                is_native_mp4 = (ext in (".mp4", ".m4v")) and (codec == "h264") and is_8bit_420 and (not is_bad_h264_prof)
                is_native_webm = (ext == ".webm") and (codec in ("vp8", "vp9", "av1")) and is_8bit_420
                out["browser_native"] = bool(rot_clean and (is_native_mp4 or is_native_webm))
                return out
    except Exception:
        pass

    if pil_ok:
        out["kind"] = "image"
        out["animated"] = False
        out["n_frames"] = 1
        out["browser_native"] = (ext in _EDITORIAL_BROWSER_NATIVE_IMG_EXTS)
    return out


def _editorial_grade_rgb_u8(rgb_u8: "np.ndarray", brightness: float, contrast: float, saturation: float) -> "np.ndarray":
    """Applies exact CSS Canvas2D filter parity: brightness(B) contrast(C) saturate(S) to an RGB uint8 image."""
    import numpy as np

    if abs(brightness - 1.0) <= 1e-3 and abs(contrast - 1.0) <= 1e-3 and abs(saturation - 1.0) <= 1e-3:
        return rgb_u8
    arr = rgb_u8.astype(np.float32)
    if abs(brightness - 1.0) > 1e-3:
        arr = np.clip(arr * np.float32(brightness), np.float32(0.0), np.float32(255.0))
    if abs(contrast - 1.0) > 1e-3:
        arr = np.clip((arr - np.float32(127.5)) * np.float32(contrast) + np.float32(127.5), np.float32(0.0), np.float32(255.0))
    if abs(saturation - 1.0) > 1e-3:
        lum = (
            arr[:, :, 0:1] * np.float32(0.2126)
            + arr[:, :, 1:2] * np.float32(0.7152)
            + arr[:, :, 2:3] * np.float32(0.0722)
        )
        arr = np.clip(lum + (arr - lum) * np.float32(saturation), np.float32(0.0), np.float32(255.0))
    return arr.astype(np.uint8)


def _editorial_render_anim_image_to_mp4(
    local_path: str,
    out_mp4: Path,
    sq: int,
    fps: int,
    max_dur: Optional[float] = None,
    crf: int = 16,
    preset: str = "ultrafast",
    job: Optional[dict] = None,
    speed: float = 1.0,
    brightness: float = 1.0,
    contrast: float = 1.0,
    saturation: float = 1.0,
) -> tuple[bool, float, str]:
    """
    Decodes animated images (GIF, animated WebP, APNG, animated AVIF, multi-frame TIFF) using Pillow
    with proper RGBA compositing, speed scaling & per-frame timing, optional cover lighting grade,
    center-crops to sq x sq, and pipes raw RGB24 into FFmpeg to produce a muted, exact-CFR H.264 yuv420p MP4.
    """
    from PIL import Image, ImageSequence
    import numpy as np

    sq_even = max(16, int(round(sq / 2.0) * 2))
    out_fps = max(1, min(60, int(round(fps))))
    spd = max(0.20, min(4.00, float(speed or 1.0)))
    brt = max(0.25, min(2.00, float(brightness if brightness is not None else 1.0)))
    ctr = max(0.40, min(2.00, float(contrast if contrast is not None else 1.0)))
    sat = max(0.00, min(2.20, float(saturation if saturation is not None else 1.0)))
    need_grade = (abs(brt - 1.0) > 1e-3 or abs(ctr - 1.0) > 1e-3 or abs(sat - 1.0) > 1e-3)
    max_out_frames = max(2, int(math.ceil(max_dur * out_fps))) if (max_dur and max_dur > 0.0) else None

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{sq_even}x{sq_even}", "-r", str(out_fps), "-i", "-",
        "-an", "-sn", "-dn",
        "-c:v", "libx264", "-preset", str(preset), "-crf", str(int(crf)),
        "-pix_fmt", "yuv420p", "-g", str(max(1, out_fps)), "-bf", "0",
        "-movflags", "+faststart", str(out_mp4),
    ]
    proc = None
    try:
        with Image.open(local_path) as im:
            fmt_up = str(im.format or "").upper()
            n_frames = int(getattr(im, "n_frames", 1) or 1)
            if n_frames <= 1 and not bool(getattr(im, "is_animated", False)):
                return False, 0.0, "not_animated"
            default_ms = float(im.info.get("duration") or 100.0)
            if default_ms <= 0.0 or (fmt_up == "GIF" and default_ms < 20.0):
                default_ms = 100.0

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            cum_sec = 0.0
            out_n = 0
            last_rgb_bytes = None
            max_src_frames = 3000

            for f_idx, frame in enumerate(ImageSequence.Iterator(im)):
                if f_idx >= max_src_frames:
                    break
                if job is not None and _is_job_cancelled(job):
                    raise RuntimeError("cancelled")
                d_ms = float(frame.info.get("duration") or 0.0)
                if d_ms <= 0.0 or (fmt_up == "GIF" and d_ms < 20.0):
                    d_ms = default_ms
                cum_sec += max(0.004, (d_ms / 1000.0) / spd)

                rgba = frame.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (5, 5, 7, 255))
                comp = Image.alpha_composite(bg, rgba).convert("RGB")
                cw, ch = comp.size
                side = min(cw, ch)
                x0 = (cw - side) // 2
                y0 = (ch - side) // 2
                sq_im = comp.crop((x0, y0, x0 + side, y0 + side))
                if side != sq_even:
                    sq_im = sq_im.resize((sq_even, sq_even), Image.Resampling.LANCZOS)
                if need_grade:
                    graded = _editorial_grade_rgb_u8(np.asarray(sq_im, dtype=np.uint8), brt, ctr, sat)
                    rgb_bytes = np.ascontiguousarray(graded).tobytes()
                else:
                    rgb_bytes = sq_im.tobytes()
                last_rgb_bytes = rgb_bytes

                while ((out_n + 0.5) / float(out_fps)) < cum_sec:
                    if max_out_frames is not None and out_n >= max_out_frames:
                        break
                    proc.stdin.write(rgb_bytes)
                    out_n += 1
                if max_out_frames is not None and out_n >= max_out_frames:
                    break

            if out_n == 0 and last_rgb_bytes is not None:
                proc.stdin.write(last_rgb_bytes)
                out_n = 1

            try:
                proc.stdin.flush()
                proc.stdin.close()
            except Exception:
                pass
            stderr_b = proc.stderr.read() if proc.stderr else b""
            rc = proc.wait(timeout=180)
            if rc != 0 or not out_mp4.is_file() or out_mp4.stat().st_size < 128:
                err_txt = stderr_b.decode("utf-8", errors="replace")[-300:]
                return False, 0.0, err_txt or f"ffmpeg rc={rc}"
            return True, out_n / float(out_fps), ""
    except Exception as ex:
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        return False, 0.0, str(ex)


def _editorial_build_square_vf(
    sq: int,
    fps: int,
    speed: float = 1.0,
    brightness: float = 1.0,
    contrast: float = 1.0,
    saturation: float = 1.0,
) -> str:
    """Builds a SAR-aware, rotation-safe 1:1 center-crop + Lanczos scale + optional speed & CSS-exact lighting + CFR yuv420p FFmpeg filtergraph."""
    spd = max(0.20, min(4.00, float(speed or 1.0)))
    brt = max(0.25, min(2.00, float(brightness if brightness is not None else 1.0)))
    ctr = max(0.40, min(2.00, float(contrast if contrast is not None else 1.0)))
    sat = max(0.00, min(2.20, float(saturation if saturation is not None else 1.0)))

    parts = [
        "scale='max(2,trunc(iw*if(gt(sar\\,0)\\,sar\\,1)/2)*2)':'max(2,trunc(ih/2)*2)'",
        "setsar=1",
        "crop='min(iw,ih)':'min(iw,ih)':'(iw-min(iw,ih))/2':'(ih-min(iw,ih))/2'",
        f"scale={sq}:{sq}:flags=lanczos",
        "setsar=1",
    ]
    if abs(spd - 1.0) > 1e-3:
        parts.append(f"setpts=(PTS-STARTPTS)/{spd:.5f}")
    parts.append(f"fps={fps}")
    if abs(brt - 1.0) > 1e-3 or abs(ctr - 1.0) > 1e-3:
        expr = f"clip((clip(val*{brt:.4f},0,255)-127.5)*{ctr:.4f}+127.5,0,255)"
        parts.append("format=rgb24")
        parts.append(f"lutrgb=r='{expr}':g='{expr}':b='{expr}'")
    if abs(sat - 1.0) > 1e-3:
        parts.append(f"hue=s={sat:.4f}")
    parts.append("format=yuv420p")
    return ",".join(parts)


def _editorial_prepare_cover_preview_for_spec(spec: str, force_transcode: bool = False) -> dict:
    """
    Prepares a browser-playable muted cover preview for ANY video or animated/static image format.
    - Browser-native static images & standard 8-bit H.264 MP4 / VP8-VP9-AV1 WebM (unrotated) are served directly.
    - Non-native videos (MKV, AVI, MOV, ProRes, HEVC/10-bit, FLV, WMV, TS/MTS/M2TS, 3GP, OGV, MPG/MPEG, VOB, rotated MP4)
      AND animated images (GIF, animated WebP, APNG, animated AVIF, multi-frame TIFF) are transcoded once into
      CACHE_DIR/editorial_cover_previews as a cached, muted 1:1 H.264 yuv420p +faststart MP4.
    """
    local_path = _editorial_resolve_media_path(spec)
    if not local_path or not Path(local_path).is_file():
        return {"ok": False, "error": f"ملف الغلاف غير موجود: {spec}"}

    src_p = Path(local_path).resolve()
    rel_orig = rel(src_p)
    orig_url = "/file?p=" + urllib.parse.quote(rel_orig)
    probe = _editorial_probe_cover_media(str(src_p))
    kind = probe.get("kind") or "unknown"

    if kind == "unknown":
        return {"ok": False, "error": f"تعذر قراءة أو التعرف على تنسيق ملف الغلاف: {src_p.name}", "probe": probe}

    # Static image
    if kind == "image":
        if probe.get("browser_native") and not force_transcode:
            return {
                "ok": True,
                "kind": "image",
                "animated": False,
                "transcoded": False,
                "preview_url": orig_url,
                "url": orig_url,
                "orig_url": orig_url,
                "rel_path": rel_orig,
                "width": probe.get("width", 0),
                "height": probe.get("height", 0),
                "codec": probe.get("codec", ""),
            }
        # Transcode exotic static image (e.g. TIFF/TGA/PPM/HEIC) to cached PNG for browser preview
        prev_dir = CACHE_DIR / "editorial_cover_previews"
        prev_dir.mkdir(parents=True, exist_ok=True)
        st = src_p.stat()
        key = hashlib.sha1(f"{src_p}|{st.st_size}|{st.st_mtime_ns}|img_v1".encode("utf-8")).hexdigest()[:16]
        cache_png = prev_dir / f"covprev_{key}.png"
        lk = _editorial_get_preview_key_lock(key)
        with lk:
            if not cache_png.is_file() or cache_png.stat().st_size < 64:
                rgb = _editorial_load_image_rgb(str(src_p))
                if rgb is None:
                    return {"ok": False, "error": f"تعذر تحويل صورة الغلاف للمعاينة: {src_p.name}"}
                from PIL import Image
                tmp_png = prev_dir / f".tmp_{key}_{uuid.uuid4().hex[:6]}.png"
                try:
                    Image.fromarray(rgb, mode="RGB").save(tmp_png, format="PNG")
                    os.replace(tmp_png, cache_png)
                finally:
                    try:
                        tmp_png.unlink(missing_ok=True)
                    except Exception:
                        pass
        prev_url = "/file?p=" + urllib.parse.quote(rel(cache_png))
        return {
            "ok": True,
            "kind": "image",
            "animated": False,
            "transcoded": True,
            "preview_url": prev_url,
            "url": prev_url,
            "orig_url": orig_url,
            "rel_path": rel_orig,
            "width": probe.get("width", 0),
            "height": probe.get("height", 0),
            "codec": probe.get("codec", ""),
        }

    # Browser-native video (direct playback, no transcode needed unless forced)
    if kind == "video" and probe.get("browser_native") and not force_transcode:
        return {
            "ok": True,
            "kind": "video",
            "animated": True,
            "transcoded": False,
            "preview_url": orig_url,
            "url": orig_url,
            "orig_url": orig_url,
            "rel_path": rel_orig,
            "duration": probe.get("duration", 0.0),
            "width": probe.get("width", 0),
            "height": probe.get("height", 0),
            "codec": probe.get("codec", ""),
            "pix_fmt": probe.get("pix_fmt", ""),
            "has_audio": bool(probe.get("has_audio", False)),
            "n_frames": int(probe.get("n_frames") or 0),
        }

    # Non-native video OR animated image OR force_transcode -> build cached muted 1:1 H.264 preview MP4
    prev_dir = CACHE_DIR / "editorial_cover_previews"
    prev_dir.mkdir(parents=True, exist_ok=True)
    st = src_p.stat()
    key = hashlib.sha1(f"{src_p}|{st.st_size}|{st.st_mtime_ns}|vid_sq720_v2".encode("utf-8")).hexdigest()[:16]
    cache_mp4 = prev_dir / f"covprev_{key}.mp4"
    lk = _editorial_get_preview_key_lock(key)
    with lk:
        if not cache_mp4.is_file() or cache_mp4.stat().st_size < 256:
            w0 = int(probe.get("width") or 0)
            h0 = int(probe.get("height") or 0)
            src_min = min(w0, h0) if (w0 > 0 and h0 > 0) else 720
            sq = max(64, min(720, (src_min // 2) * 2))
            p_fps = float(probe.get("fps") or 0.0)
            if kind == "animated_image":
                prev_fps = max(12, min(30, int(round(p_fps)) if p_fps > 0.0 else 24))
            else:
                prev_fps = max(24, min(30, int(round(p_fps)) if 15.0 <= p_fps <= 30.0 else 30))

            tmp_mp4 = prev_dir / f".tmp_{key}_{uuid.uuid4().hex[:6]}.mp4"
            ok_built = False
            last_err = ""
            try:
                if kind == "animated_image":
                    ok_built, _, last_err = _editorial_render_anim_image_to_mp4(
                        str(src_p), tmp_mp4, sq, prev_fps, max_dur=60.0, crf=21, preset="veryfast", job=None
                    )
                if not ok_built:
                    vf = _editorial_build_square_vf(sq, prev_fps)
                    attempts = [
                        [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-fflags", "+genpts", "-i", str(src_p),
                            "-map", "0:v:0", "-an", "-sn", "-dn",
                            "-vf", vf, "-t", "180",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                            "-pix_fmt", "yuv420p", "-g", str(max(1, prev_fps)), "-bf", "0",
                            "-movflags", "+faststart", str(tmp_mp4),
                        ],
                        [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt",
                            "-i", str(src_p),
                            "-an", "-sn", "-dn",
                            "-vf", vf, "-t", "180",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                            "-pix_fmt", "yuv420p", "-g", str(max(1, prev_fps)), "-bf", "0",
                            "-movflags", "+faststart", str(tmp_mp4),
                        ],
                    ]
                    for cmd_try in attempts:
                        pr_tc = subprocess.run(cmd_try, capture_output=True, text=True, timeout=180)
                        if pr_tc.returncode == 0 and tmp_mp4.is_file() and tmp_mp4.stat().st_size >= 256:
                            ok_built = True
                            break
                        last_err = (pr_tc.stderr or "")[-300:]
                if not ok_built:
                    return {
                        "ok": False,
                        "error": f"فشل تجهيز معاينة الغلاف ({src_p.name}): {last_err}",
                        "kind": kind,
                        "rel_path": rel_orig,
                    }
                os.replace(tmp_mp4, cache_mp4)
            finally:
                try:
                    tmp_mp4.unlink(missing_ok=True)
                except Exception:
                    pass

    out_dur, out_nb = _editorial_probe_video_duration_and_frames(str(cache_mp4), 30)
    prev_url = "/file?p=" + urllib.parse.quote(rel(cache_mp4))
    return {
        "ok": True,
        "kind": kind,
        "animated": True,
        "transcoded": True,
        "preview_url": prev_url,
        "url": prev_url,
        "orig_url": orig_url,
        "rel_path": rel_orig,
        "duration": round(out_dur or float(probe.get("duration") or 0.0), 3),
        "width": int(probe.get("width") or 0),
        "height": int(probe.get("height") or 0),
        "codec": probe.get("codec") or "",
        "pix_fmt": probe.get("pix_fmt") or "",
        "has_audio": bool(probe.get("has_audio", False)),
        "n_frames": int(out_nb or probe.get("n_frames") or 0),
    }


def _editorial_probe_video_duration_and_frames(path: str, fps: int) -> tuple[float, int]:
    """Probes exact video duration (seconds) and frame count via ffprobe."""
    dur = 0.0
    nb = 0
    try:
        pr = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=duration,nb_frames:format=duration",
                "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=20,
        )
        if pr.returncode == 0 and pr.stdout.strip():
            info = json.loads(pr.stdout)
            streams = info.get("streams") or []
            if streams:
                st0 = streams[0]
                if st0.get("duration") not in (None, "N/A", ""):
                    dur = float(st0["duration"])
                if st0.get("nb_frames") not in (None, "N/A", ""):
                    nb = int(st0["nb_frames"])
            if dur <= 0.0:
                fmt = info.get("format") or {}
                if fmt.get("duration") not in (None, "N/A", ""):
                    dur = float(fmt["duration"])
    except Exception:
        pass
    if dur <= 0.0:
        try:
            dur = float(xp_probe_media(path).get("duration") or 0.0)
        except Exception:
            dur = 0.0
    if nb <= 0 and dur > 0.0:
        nb = max(1, int(round(dur * fps)))
    return dur, nb


def _editorial_prepare_cover_video_asset(
    src_video_path: str,
    sq_side: int,
    fps: int,
    total_dur: float,
    job_id: str,
    job: dict,
    probe_info: Optional[dict] = None,
    speed: float = 1.0,
    brightness: float = 1.0,
    contrast: float = 1.0,
    saturation: float = 1.0,
) -> tuple[str, Optional["np.ndarray"], list]:
    """
    Prepares a muted (-an -sn -dn), 1:1 center-cropped square, exact-FPS cover video matching total_dur:
    - Accepts ANY video format supported by FFmpeg (MP4, WebM, MOV, MKV, AVI, M4V, OGV, FLV, WMV,
      TS/MTS/M2TS, 3GP, MPG/MPEG, VOB, ProRes, HEVC/10-bit, VFR, rotated, anamorphic SAR, ...)
      AND animated images (GIF, animated WebP, APNG, animated AVIF, multi-frame TIFF).
    - Always removes audio/subtitles/data (-an -sn -dn) so it never conflicts with the song audio.
    - Supports independent playback speed (0.2x..4.0x) and independent cover lighting (brightness/contrast/saturation)
      strictly scoped to the 1:1 cover square.
    - Forces SAR-corrected 1:1 square center-crop regardless of input aspect ratio.
    - If effective duration (src_dur / speed) >= total_dur: trims cleanly to total_dur.
    - If effective duration < total_dur (or unknown header duration): normalizes once, then builds a
      seamless crossfade-dissolve loopable tile (with automatic -stream_loop fallback) covering total_dur.
    Returns (prepared_mp4_path, first_frame_rgb_u8, temp_files_to_clean).
    """
    import numpy as np

    sq = max(16, int(round(sq_side / 2.0) * 2))
    spd = max(0.20, min(4.00, float(speed or 1.0)))
    brt = max(0.25, min(2.00, float(brightness if brightness is not None else 1.0)))
    ctr = max(0.40, min(2.00, float(contrast if contrast is not None else 1.0)))
    sat = max(0.00, min(2.20, float(saturation if saturation is not None else 1.0)))

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    out_mp4 = TMP_DIR / f"ed_covvid_{job_id}.mp4"
    tmp_files = [out_mp4]

    probe = probe_info if isinstance(probe_info, dict) else _editorial_probe_cover_media(src_video_path)
    media_kind = str(probe.get("kind") or "video")
    is_anim_img = (media_kind == "animated_image")
    kind_lbl_ar = "الصورة المتحركة للغلاف" if is_anim_img else "فيديو الغلاف"

    fx_notes = []
    if abs(spd - 1.0) > 1e-3:
        fx_notes.append(f"سرعة={spd:.2f}x")
    if abs(brt - 1.0) > 1e-3:
        fx_notes.append(f"إضاءة={int(round(brt * 100))}%")
    if abs(ctr - 1.0) > 1e-3:
        fx_notes.append(f"تباين={int(round(ctr * 100))}%")
    if abs(sat - 1.0) > 1e-3:
        fx_notes.append(f"تشبع={int(round(sat * 100))}%")
    fx_tag = (" [" + " • ".join(fx_notes) + "]") if fx_notes else ""

    base_vf = _editorial_build_square_vf(sq, fps, speed=spd, brightness=brt, contrast=ctr, saturation=sat)

    def _run_ffmpeg_norm(in_path: str, dst_path: Path, crf_val: int, cap_dur: Optional[float] = None) -> tuple[int, str]:
        cap_args = ["-t", f"{cap_dur:.4f}"] if (cap_dur is not None and cap_dur > 0.0) else []
        cmd1 = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-fflags", "+genpts", "-i", str(in_path),
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", base_vf, *cap_args,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", str(crf_val),
            "-pix_fmt", "yuv420p", "-g", str(max(1, fps)), "-bf", "0",
            "-movflags", "+faststart", str(dst_path),
        ]
        rc1, err1 = _run_cancellable_ffmpeg(cmd1, job=job, timeout=300.0)
        if rc1 == 0 and dst_path.is_file() and dst_path.stat().st_size >= 128:
            return 0, ""
        cmd2 = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt",
            "-i", str(in_path),
            "-an", "-sn", "-dn",
            "-vf", base_vf, *cap_args,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", str(crf_val),
            "-pix_fmt", "yuv420p", "-g", str(max(1, fps)), "-bf", "0",
            "-movflags", "+faststart", str(dst_path),
        ]
        return _run_cancellable_ffmpeg(cmd2, job=job, timeout=300.0)

    def _loop_normalized_clip(norm_mp4: Path, norm_dur: float, n_src: int):
        def _direct_stream_loop():
            cmd_loop = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-stream_loop", "-1", "-i", str(norm_mp4),
                "-an", "-sn", "-dn", "-t", f"{total_dur + 0.15:.4f}",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
                "-pix_fmt", "yuv420p", "-g", str(max(1, fps)), "-bf", "0",
                "-movflags", "+faststart", str(out_mp4),
            ]
            rc_l, err_l = _run_cancellable_ffmpeg(cmd_loop, job=job, timeout=240.0)
            if rc_l != 0 or not out_mp4.is_file():
                raise RuntimeError(f"فشل تكرار {kind_lbl_ar} القصير: {(err_l or '')[-300:]}")
            job["log"].append(f"🎬 {kind_lbl_ar} (1:1 صامت){fx_tag}: تم تجهيز وتكرار المقطع ({norm_dur:.2f}ث ← {total_dur:.2f}ث) بدون صوت.")

        if n_src < 6 or norm_dur < 0.45:
            _direct_stream_loop()
            return

        head_mp4 = TMP_DIR / f"ed_covhead_{job_id}.mp4"
        tile_mp4 = TMP_DIR / f"ed_covtile_{job_id}.mp4"
        list_txt = TMP_DIR / f"ed_covlist_{job_id}.txt"
        tmp_files.extend([head_mp4, tile_mp4, list_txt])

        xf_target = min(1.0, max(0.35, norm_dur * 0.18))
        n_xf = max(2, min(int(round(xf_target * fps)), n_src // 3))
        n_mid_end = n_src - n_xf
        xf_sec = n_xf / float(fps)
        tile_frames = n_src - n_xf
        tile_sec = tile_frames / float(fps)

        cmd_head = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(norm_mp4), "-an", "-sn", "-dn",
            "-vf", f"trim=start_frame=0:end_frame={n_xf},setpts=PTS-STARTPTS,format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
            "-pix_fmt", "yuv420p", "-g", str(max(1, fps)), "-bf", "0",
            "-video_track_timescale", "90000",
            str(head_mp4),
        ]
        rc_h, _ = _run_cancellable_ffmpeg(cmd_head, job=job, timeout=180.0)
        if rc_h != 0 or not head_mp4.is_file():
            _direct_stream_loop()
            return

        s_expr = f"clip((N+0.5)/{n_xf},0,1)"
        w_expr = f"({s_expr}*{s_expr}*(3-2*{s_expr}))"
        fc_tile = (
            f"[0:v]split=3[v_mid][v_tail][v_head];"
            f"[v_mid]trim=start_frame={n_xf}:end_frame={n_mid_end},setpts=PTS-STARTPTS,format=yuv420p[mid];"
            f"[v_tail]trim=start_frame={n_mid_end}:end_frame={n_src},setpts=PTS-STARTPTS,format=yuv420p[tail];"
            f"[v_head]trim=start_frame=0:end_frame={n_xf},setpts=PTS-STARTPTS,format=yuv420p[hd];"
            f"[tail][hd]blend=all_expr='A*(1-{w_expr})+B*{w_expr}':shortest=1,setpts=PTS-STARTPTS,format=yuv420p[diss];"
            f"[mid][diss]concat=n=2:v=1:a=0,fps={fps},format=yuv420p[vout]"
        )
        cmd_tile = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(norm_mp4), "-an", "-sn", "-dn",
            "-filter_complex", fc_tile, "-map", "[vout]",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
            "-pix_fmt", "yuv420p", "-g", str(max(1, fps)), "-bf", "0",
            "-video_track_timescale", "90000",
            str(tile_mp4),
        ]
        rc_t, _ = _run_cancellable_ffmpeg(cmd_tile, job=job, timeout=240.0)
        if rc_t != 0 or not tile_mp4.is_file():
            _direct_stream_loop()
            return

        rem_dur = max(0.0, (total_dur + 0.25) - xf_sec)
        n_reps = max(1, int(math.ceil(rem_dur / max(0.05, tile_sec))) + 1)
        head_esc = str(head_mp4.resolve()).replace("'", "'\\''")
        tile_esc = str(tile_mp4.resolve()).replace("'", "'\\''")
        with open(list_txt, "w", encoding="utf-8") as lf:
            lf.write(f"file '{head_esc}'\n")
            for _ in range(n_reps):
                lf.write(f"file '{tile_esc}'\n")

        cmd_cat = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(list_txt),
            "-an", "-sn", "-dn", "-t", f"{total_dur + 0.15:.4f}",
            "-c:v", "copy", "-movflags", "+faststart",
            str(out_mp4),
        ]
        rc_c, _ = _run_cancellable_ffmpeg(cmd_cat, job=job, timeout=180.0)
        if rc_c != 0 or not out_mp4.is_file():
            _direct_stream_loop()
            return

        job["log"].append(
            f"🎬 {kind_lbl_ar} (1:1 صامت){fx_tag}: تم تكرار المقطع ({norm_dur:.2f}ث ← {total_dur:.2f}ث) بتداخل وتلاشي سلس ({xf_sec:.2f}ث) بدون أي فجوة وبدون صوت."
        )

    # Path A: Animated image (GIF, animated WebP, APNG, animated AVIF, multi-frame TIFF)
    norm_mp4 = TMP_DIR / f"ed_covnorm_{job_id}.mp4"
    tmp_files.append(norm_mp4)
    built_from_anim = False
    if is_anim_img:
        ok_anim, _, _ = _editorial_render_anim_image_to_mp4(
            src_video_path,
            norm_mp4,
            sq,
            fps,
            max_dur=total_dur + 0.15,
            crf=14,
            preset="ultrafast",
            job=job,
            speed=spd,
            brightness=brt,
            contrast=ctr,
            saturation=sat,
        )
        if ok_anim and norm_mp4.is_file():
            built_from_anim = True

    if built_from_anim:
        norm_dur, n_src = _editorial_probe_video_duration_and_frames(str(norm_mp4), fps)
        if norm_dur >= total_dur - 0.05:
            shutil.copy2(norm_mp4, out_mp4)
            job["log"].append(
                f"🎬 {kind_lbl_ar} (1:1 صامت){fx_tag}: تم تحويل وقص الصورة المتحركة إلى مدة الفيديو النهائي ({total_dur:.2f}ث)."
            )
        else:
            _loop_normalized_clip(norm_mp4, norm_dur, n_src)
    else:
        # Path B: Video (or FFmpeg fallback for animated AVIF/etc.)
        src_dur = float(probe.get("duration") or 0.0)
        if src_dur <= 0.0:
            src_dur, _ = _editorial_probe_video_duration_and_frames(src_video_path, fps)
        eff_src_dur = (src_dur / spd) if src_dur > 0.0 else 0.0

        if eff_src_dur >= total_dur - 0.02:
            # Effective speed-adjusted clip is longer than (or equal to) final render duration -> trim cleanly & strip audio
            rc_tr, err_tr = _run_ffmpeg_norm(src_video_path, out_mp4, crf_val=16, cap_dur=total_dur + 0.15)
            if rc_tr != 0 or not out_mp4.is_file():
                raise RuntimeError(f"فشل تجهيز {kind_lbl_ar} المربع (Trim): {(err_tr or '')[-300:]}")
            # Guard against misleading header duration where actual decoded video is shorter than total_dur
            act_dur, act_nb = _editorial_probe_video_duration_and_frames(str(out_mp4), fps)
            if act_dur > 0.05 and act_dur < total_dur - 0.25:
                shutil.move(str(out_mp4), str(norm_mp4))
                _loop_normalized_clip(norm_mp4, act_dur, act_nb)
            else:
                job["log"].append(
                    f"🎬 {kind_lbl_ar} (1:1 صامت){fx_tag}: تم قص الفيديو (بعد السرعة {eff_src_dur:.2f}ث) إلى مدة الفيديو النهائي ({total_dur:.2f}ث) وإزالة الصوت بالكامل."
                )
        else:
            # Shorter than final render duration OR missing container duration (e.g., MKV/WebM/TS/FLV)
            rc_n, err_n = _run_ffmpeg_norm(src_video_path, norm_mp4, crf_val=14, cap_dur=total_dur + 0.15)
            if rc_n != 0 or not norm_mp4.is_file():
                raise RuntimeError(f"فشل تحويل {kind_lbl_ar} إلى مربع 1:1: {(err_n or '')[-300:]}")
            norm_dur, n_src = _editorial_probe_video_duration_and_frames(str(norm_mp4), fps)
            if norm_dur >= total_dur - 0.05:
                shutil.copy2(norm_mp4, out_mp4)
                job["log"].append(
                    f"🎬 {kind_lbl_ar} (1:1 صامت){fx_tag}: تم تجهيز وقص الفيديو إلى مدة الفيديو النهائي ({total_dur:.2f}ث) بدون صوت."
                )
            else:
                _loop_normalized_clip(norm_mp4, norm_dur, n_src)

    # Extract frame 0 as square RGB uint8 for ambient fallback
    first_rgb = None
    try:
        pr_f0 = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-i", str(out_mp4), "-frames:v", "1",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
            ],
            capture_output=True, timeout=30,
        )
        expected_bytes = sq * sq * 3
        if pr_f0.returncode == 0 and len(pr_f0.stdout) >= expected_bytes:
            first_rgb = np.frombuffer(pr_f0.stdout[:expected_bytes], dtype=np.uint8).reshape((sq, sq, 3)).copy()
    except Exception:
        first_rgb = None

    return str(out_mp4), first_rgb, tmp_files


def _editorial_composite_premult_rgba_onto_rgb(dst_rgb_f32: "np.ndarray", src_premult_f32: "np.ndarray", x0: int, y0: int, alpha_mul: float = 1.0):
    """Blends premultiplied float32 [0..1] RGBA sprite onto float32 [0..255] RGB frame in-place."""
    if alpha_mul <= 0.001:
        return
    dh, dw = dst_rgb_f32.shape[:2]
    sh, sw = src_premult_f32.shape[:2]
    dx0 = max(0, int(x0))
    dy0 = max(0, int(y0))
    dx1 = min(dw, int(x0) + sw)
    dy1 = min(dh, int(y0) + sh)
    if dx1 <= dx0 or dy1 <= dy0:
        return
    sx0 = dx0 - int(x0)
    sy0 = dy0 - int(y0)
    sx1 = sx0 + (dx1 - dx0)
    sy1 = sy0 + (dy1 - dy0)
    sub = src_premult_f32[sy0:sy1, sx0:sx1]
    a = sub[:, :, 3:4] * float(alpha_mul)
    dst_slice = dst_rgb_f32[dy0:dy1, dx0:dx1]
    dst_slice *= (1.0 - a)
    dst_slice += sub[:, :, :3] * (255.0 * float(alpha_mul))


def _editorial_composite_premult_rgba_onto_rgba(dst_premult: "np.ndarray", src_premult: "np.ndarray", x0: int, y0: int, alpha_mul: float = 1.0):
    """Blends premultiplied float32 [0..1] RGBA sprite onto premultiplied float32 [0..1] RGBA canvas in-place."""
    if alpha_mul <= 0.001:
        return
    dh, dw = dst_premult.shape[:2]
    sh, sw = src_premult.shape[:2]
    dx0 = max(0, int(x0))
    dy0 = max(0, int(y0))
    dx1 = min(dw, int(x0) + sw)
    dy1 = min(dh, int(y0) + sh)
    if dx1 <= dx0 or dy1 <= dy0:
        return
    sx0 = dx0 - int(x0)
    sy0 = dy0 - int(y0)
    sx1 = sx0 + (dx1 - dx0)
    sy1 = sy0 + (dy1 - dy0)
    sub = src_premult[sy0:sy1, sx0:sx1]
    am = float(alpha_mul)
    sa = sub[:, :, 3:4] * am
    dst_sl = dst_premult[dy0:dy1, dx0:dx1]
    dst_sl *= (1.0 - sa)
    dst_sl += sub * am


def _editorial_snoise2d(vx: "np.ndarray", vy: "np.ndarray") -> "np.ndarray":
    """Exact vectorized Ashima 2D Simplex Noise matching GLSL snoise(vec2 v) 1:1."""
    import numpy as np

    C0 = np.float32(0.211324865405187)
    C1 = np.float32(0.366025403784439)
    C2 = np.float32(-0.577350269189626)
    C3 = np.float32(0.024390243902439)

    dot_v = (vx + vy) * C1
    ix = np.floor(vx + dot_v)
    iy = np.floor(vy + dot_v)
    dot_i = (ix + iy) * C0
    x0x = vx - ix + dot_i
    x0y = vy - iy + dot_i

    gt = x0x > x0y
    i1x = np.where(gt, np.float32(1.0), np.float32(0.0))
    i1y = np.where(gt, np.float32(0.0), np.float32(1.0))

    x1x = x0x + C0 - i1x
    x1y = x0y + C0 - i1y
    x2x = x0x + C2
    x2y = x0y + C2

    ix = ix - np.floor(ix * np.float32(1.0 / 289.0)) * np.float32(289.0)
    iy = iy - np.floor(iy * np.float32(1.0 / 289.0)) * np.float32(289.0)

    def _perm(x):
        v = (x * np.float32(34.0) + np.float32(1.0)) * x
        return v - np.floor(v * np.float32(1.0 / 289.0)) * np.float32(289.0)

    p0 = _perm(_perm(iy) + ix)
    p1 = _perm(_perm(iy + i1y) + ix + i1x)
    p2 = _perm(_perm(iy + np.float32(1.0)) + ix + np.float32(1.0))

    m0 = np.maximum(np.float32(0.5) - (x0x * x0x + x0y * x0y), np.float32(0.0))
    m1 = np.maximum(np.float32(0.5) - (x1x * x1x + x1y * x1y), np.float32(0.0))
    m2 = np.maximum(np.float32(0.5) - (x2x * x2x + x2y * x2y), np.float32(0.0))
    m0 = m0 * m0; m0 = m0 * m0
    m1 = m1 * m1; m1 = m1 * m1
    m2 = m2 * m2; m2 = m2 * m2

    def _grad_term(p_val, dx, dy, m_val):
        xv = np.float32(2.0) * (p_val * C3 - np.floor(p_val * C3)) - np.float32(1.0)
        hv = np.abs(xv) - np.float32(0.5)
        ox = np.floor(xv + np.float32(0.5))
        a0 = xv - ox
        norm = np.float32(1.79284291400159) - np.float32(0.85373472095314) * (a0 * a0 + hv * hv)
        return (m_val * norm) * (a0 * dx + hv * dy)

    return np.float32(130.0) * (
        _grad_term(p0, x0x, x0y, m0)
        + _grad_term(p1, x1x, x1y, m1)
        + _grad_term(p2, x2x, x2y, m2)
    )


def _editorial_apply_liquid_glass_2x(
    sprite_2x_premult: "np.ndarray",
    w1: int,
    h1: int,
    p_prog: float,
    t_sec: float,
    is_rtl: bool,
    cfg: dict,
    cv2_mod=None,
) -> "np.ndarray":
    """
    Applies the 2x supersampled Liquid Glass active-word lens distortion, 2D organic Simplex Noise,
    localized RGB Chromatic Aberration, and Specular Sheen, then cleanly downsamples 2x -> 1x (INTER_AREA).
    Matches ED_LIQUID_GL WebGL fragment shader 1:1.
    """
    import numpy as np

    h2, w2 = sprite_2x_premult.shape[:2]
    p = max(0.0, min(1.0, float(p_prog)))
    env = float(math.sin(p * math.pi))
    if env <= 0.002:
        if cv2_mod is not None:
            return cv2_mod.resize(sprite_2x_premult, (w1, h1), interpolation=cv2_mod.INTER_AREA)
        return sprite_2x_premult.reshape(h1, 2, w1, 2, 4).mean(axis=(1, 3))

    pad_u = 0.14
    lens_u = (1.0 - pad_u) + (pad_u - (1.0 - pad_u)) * p if is_rtl else pad_u + ((1.0 - pad_u) - pad_u) * p
    lens_v = 0.5
    radius = float(_xp_num(cfg.get("liquidRadius"), 0.48, 0.15, 0.95))
    bulge = float(_xp_num(cfg.get("liquidBulge"), 0.18, 0.0, 0.55))
    noise_amp = float(_xp_num(cfg.get("liquidNoiseAmp"), 0.07, 0.0, 0.35))
    ca_base = float(_xp_num(cfg.get("liquidCa"), 0.0025, 0.0, 0.02))
    sheen_amp = float(_xp_num(cfg.get("liquidSheen"), 0.15, 0.0, 0.65))

    aspect = max(0.6, (w2 / float(max(1, h2))) * 0.62)
    ca_eff = ca_base * (2.6 / max(0.75, w2 / float(max(1, h2))))

    # Evaluate smooth 2D Simplex noise at 1x resolution then bilinearly upsample to 2x (4x faster, identical visual bandwidth)
    u1 = (np.arange(w1, dtype=np.float32) + np.float32(0.5)) / np.float32(max(1, w1))
    v1 = (np.arange(h1, dtype=np.float32) + np.float32(0.5)) / np.float32(max(1, h1))
    ug1, vg1 = np.meshgrid(u1, v1)
    n1 = _editorial_snoise2d(ug1 * np.float32(6.0) + np.float32(t_sec * 1.5), vg1 * np.float32(6.0))
    if cv2_mod is not None:
        organic_noise = cv2_mod.resize(n1, (w2, h2), interpolation=cv2_mod.INTER_LINEAR)
    else:
        organic_noise = np.repeat(np.repeat(n1, 2, axis=0), 2, axis=1)[:h2, :w2]

    u2 = (np.arange(w2, dtype=np.float32) + np.float32(0.5)) / np.float32(max(1, w2))
    v2 = (np.arange(h2, dtype=np.float32) + np.float32(0.5)) / np.float32(max(1, h2))
    ug2, vg2 = np.meshgrid(u2, v2)

    dir_x = ug2 - np.float32(lens_u)
    dir_y = vg2 - np.float32(lens_v)
    dist = np.hypot(dir_x * np.float32(aspect), dir_y)

    # smoothstep(radius, 0.0, dist)
    t_m = np.clip((np.float32(radius) - dist) / np.float32(max(1e-4, radius)), np.float32(0.0), np.float32(1.0))
    mask = t_m * t_m * (np.float32(3.0) - np.float32(2.0) * t_m)

    disp_factor = (np.float32(bulge) + np.float32(noise_amp) * organic_noise) * mask * np.float32(env)
    disp_u = ug2 - dir_x * disp_factor
    disp_v = vg2 - dir_y * disp_factor
    ca_map = np.float32(ca_eff * env) * mask

    w_lim = np.float32(max(1, w2 - 1))
    h_lim = np.float32(max(1, h2 - 1))
    map_y = np.clip(disp_v * h_lim, np.float32(0.0), h_lim)
    map_x_g = np.clip(disp_u * w_lim, np.float32(0.0), w_lim)
    map_x_r = np.clip((disp_u + ca_map) * w_lim, np.float32(0.0), w_lim)
    map_x_b = np.clip((disp_u - ca_map) * w_lim, np.float32(0.0), w_lim)

    if cv2_mod is not None:
        sG = cv2_mod.remap(sprite_2x_premult, map_x_g, map_y, interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
        if ca_eff > 1e-6:
            src_ra = sprite_2x_premult[:, :, [0, 3]]
            src_ba = sprite_2x_premult[:, :, [2, 3]]
            sRA = cv2_mod.remap(src_ra, map_x_r, map_y, interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
            sBA = cv2_mod.remap(src_ba, map_x_b, map_y, interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
            out_r, a_r = sRA[:, :, 0], sRA[:, :, 1]
            out_g, a_g = sG[:, :, 1], sG[:, :, 3]
            out_b, a_b = sBA[:, :, 0], sBA[:, :, 1]
        else:
            out_r, out_g, out_b = sG[:, :, 0], sG[:, :, 1], sG[:, :, 2]
            a_r = a_g = a_b = sG[:, :, 3]
    else:
        def _bilin(img, mx, my):
            x0 = np.floor(mx).astype(np.int32)
            y0 = np.floor(my).astype(np.int32)
            x1 = np.minimum(x0 + 1, w2 - 1)
            y1 = np.minimum(y0 + 1, h2 - 1)
            fx = (mx - x0)[..., None]
            fy = (my - y0)[..., None]
            return (
                img[y0, x0] * (1.0 - fx) * (1.0 - fy)
                + img[y0, x1] * fx * (1.0 - fy)
                + img[y1, x0] * (1.0 - fx) * fy
                + img[y1, x1] * fx * fy
            )
        sG = _bilin(sprite_2x_premult, map_x_g, map_y)
        sR = _bilin(sprite_2x_premult, map_x_r, map_y)
        sB = _bilin(sprite_2x_premult, map_x_b, map_y)
        out_r, a_r = sR[:, :, 0], sR[:, :, 3]
        out_g, a_g = sG[:, :, 1], sG[:, :, 3]
        out_b, a_b = sB[:, :, 2], sB[:, :, 3]

    out_a = np.clip(np.maximum(a_g, np.float32(0.5) * (a_r + a_b)), np.float32(0.0), np.float32(1.0))
    sheen = np.float32(sheen_amp * env) * (mask * mask * mask)
    tc = np.clip((out_a - np.float32(0.06)) / np.float32(0.44), np.float32(0.0), np.float32(1.0))
    glyph_cov = tc * tc * (np.float32(3.0) - np.float32(2.0) * tc)
    sh_add = sheen * glyph_cov

    out_2x = np.empty((h2, w2, 4), dtype=np.float32)
    out_2x[:, :, 0] = np.clip(out_r + sh_add, np.float32(0.0), np.float32(1.0))
    out_2x[:, :, 1] = np.clip(out_g + sh_add, np.float32(0.0), np.float32(1.0))
    out_2x[:, :, 2] = np.clip(out_b + sh_add, np.float32(0.0), np.float32(1.0))
    out_2x[:, :, 3] = np.clip(out_a + sh_add * np.float32(0.10), np.float32(0.0), np.float32(1.0))

    if cv2_mod is not None:
        return cv2_mod.resize(out_2x, (w1, h1), interpolation=cv2_mod.INTER_AREA)
    return out_2x.reshape(h1, 2, w1, 2, 4).mean(axis=(1, 3))


def _editorial_apply_organic_liquid_lens_viewport(
    lyric_buf: "np.ndarray",
    lens_cx_norm: float,
    lens_cy_norm: float,
    lens_rx_norm: float,
    lens_ry_norm: float,
    env: float,
    t_sec: float,
    cfg: dict,
    text_rgb_f32: tuple[float, float, float],
    cv2_mod=None,
) -> None:
    """
    Applies the Pipeline 3 Organic Liquid Glass Lens shader (from reference HTML) in-place over the active lens ROI
    of the left-half lyric viewport buffer (lyric_buf), matching ED_ORGANIC_LIQUID_GL 1:1:
    - Dual-octave counter-flowing 2D Simplex Noise (14x18 and 26x22 frequencies)
    - Organic warped lens boundary (rel + vec2(organicNoise*0.22, organicNoise2*0.25))
    - Inward magnification + tangential liquidFlow
    - Edge-ring 2D Chromatic Aberration (caOffset)
    - Warm ivory Specular Liquid Sheen + Sheen Wave + Micro-Halo around active glyphs
    """
    import numpy as np

    if env <= 0.002:
        return
    H_out, half_w = lyric_buf.shape[:2]
    if H_out < 4 or half_w < 4:
        return

    bulge_str = float(_xp_num(cfg.get("liquidBulge"), 0.18, 0.0, 0.55)) * (0.28 / 0.18)
    ca_str = float(_xp_num(cfg.get("liquidCa"), 0.0025, 0.0, 0.02)) * (0.0045 / 0.0025)
    noise_scale = float(_xp_num(cfg.get("liquidNoiseAmp"), 0.07, 0.0, 0.35)) / 0.07
    sheen_scale = float(_xp_num(cfg.get("liquidSheen"), 0.15, 0.0, 0.65)) / 0.15

    rx = max(0.001, float(lens_rx_norm))
    ry = max(0.001, float(lens_ry_norm))

    # Active ROI bounding box where lensMask > 0 (plus margin for inward displacement, CA & micro-halo sampling)
    reach_x = (1.18 + 0.28 * noise_scale) * rx + abs(ca_str) * 2.0 + 0.025
    reach_y = (1.18 + 0.28 * noise_scale) * ry + abs(ca_str) * 2.0 + 0.025
    sx0 = max(0, int(math.floor((float(lens_cx_norm) - reach_x) * half_w)))
    sx1 = min(half_w, int(math.ceil((float(lens_cx_norm) + reach_x) * half_w)))
    sy0 = max(0, int(math.floor((float(lens_cy_norm) - reach_y) * H_out)))
    sy1 = min(H_out, int(math.ceil((float(lens_cy_norm) + reach_y) * H_out)))
    roi_w = sx1 - sx0
    roi_h = sy1 - sy0
    if roi_w < 2 or roi_h < 2:
        return

    # Full-viewport UV coordinates for every pixel in the ROI
    u_vec = (np.arange(sx0, sx1, dtype=np.float32) + np.float32(0.5)) / np.float32(half_w)
    v_vec = (np.arange(sy0, sy1, dtype=np.float32) + np.float32(0.5)) / np.float32(H_out)
    ug, vg = np.meshgrid(u_vec, v_vec)

    rel_x = (ug - np.float32(lens_cx_norm)) / np.float32(rx)
    rel_y = (vg - np.float32(lens_cy_norm)) / np.float32(ry)

    organic_noise = _editorial_snoise2d(
        ug * np.float32(14.0) + np.float32(t_sec * 2.2),
        vg * np.float32(18.0) - np.float32(t_sec * 1.4),
    )
    organic_noise2 = _editorial_snoise2d(
        ug * np.float32(26.0) - np.float32(t_sec * 1.6),
        vg * np.float32(22.0) - np.float32(t_sec * 2.0),
    )

    dist = np.hypot(
        rel_x + organic_noise * np.float32(0.22 * noise_scale),
        rel_y + organic_noise2 * np.float32(0.25 * noise_scale),
    )

    # smoothstep(1.15, 0.0, dist) * u_active * u_envelope
    t_m = np.clip((np.float32(1.15) - dist) / np.float32(1.15), np.float32(0.0), np.float32(1.0))
    lens_mask = (t_m * t_m * (np.float32(3.0) - np.float32(2.0) * t_m)) * np.float32(env)

    dir_x = ug - np.float32(lens_cx_norm)
    dir_y = vg - np.float32(lens_cy_norm)
    flow_x = organic_noise * np.float32(0.0045 * noise_scale) * lens_mask
    flow_y = organic_noise2 * np.float32(0.0045 * noise_scale) * lens_mask
    bulge_factor = np.float32(bulge_str) * (np.float32(1.0) + np.float32(0.45 * noise_scale) * organic_noise)

    disp_u = np.clip(ug - dir_x * bulge_factor * lens_mask + flow_x, np.float32(0.0), np.float32(1.0))
    disp_v = np.clip(vg - dir_y * bulge_factor * lens_mask + flow_y, np.float32(0.0), np.float32(1.0))

    # Edge-ring 2D Chromatic Aberration
    t_er = np.clip((dist - np.float32(0.15)) / np.float32(0.70), np.float32(0.0), np.float32(1.0))
    edge_ring = (t_er * t_er * (np.float32(3.0) - np.float32(2.0) * t_er)) * lens_mask
    ca_u = np.float32(ca_str) * (np.float32(0.6) + np.float32(0.8) * edge_ring) * lens_mask
    ca_v = np.float32(ca_str * 0.35) * organic_noise * lens_mask

    # Convert viewport UV back to local ROI pixel coordinates
    w_lim = np.float32(max(1, roi_w - 1))
    h_lim = np.float32(max(1, roi_h - 1))
    base_mx = disp_u * np.float32(half_w) - np.float32(0.5 + sx0)
    base_my = disp_v * np.float32(H_out) - np.float32(0.5 + sy0)
    ca_px_x = ca_u * np.float32(half_w)
    ca_px_y = ca_v * np.float32(H_out)
    halo_px_x = np.float32(0.0025 * half_w)
    halo_px_y = np.float32(0.0025 * H_out)

    mx_g = np.clip(base_mx, np.float32(0.0), w_lim)
    my_g = np.clip(base_my, np.float32(0.0), h_lim)
    mx_r = np.clip(base_mx + ca_px_x, np.float32(0.0), w_lim)
    my_r = np.clip(base_my + ca_px_y, np.float32(0.0), h_lim)
    mx_b = np.clip(base_mx - ca_px_x, np.float32(0.0), w_lim)
    my_b = np.clip(base_my - ca_px_y, np.float32(0.0), h_lim)
    mx_h1 = np.clip(base_mx + halo_px_x, np.float32(0.0), w_lim)
    my_h1 = np.clip(base_my + halo_px_y, np.float32(0.0), h_lim)
    mx_h2 = np.clip(base_mx - halo_px_x, np.float32(0.0), w_lim)
    my_h2 = np.clip(base_my - halo_px_y, np.float32(0.0), h_lim)

    # Construct straight-RGBA texture ROI matching WebGL UNPACK_PREMULTIPLY_ALPHA_WEBGL=false (preserves per-char custom colors)
    roi_slice = lyric_buf[sy0:sy1, sx0:sx1]
    a_roi = np.ascontiguousarray(roi_slice[:, :, 3])
    has_ink = a_roi > np.float32(0.5 / 255.0)
    safe_a = np.where(has_ink, np.maximum(a_roi, np.float32(1e-4)), np.float32(1.0))
    tex_roi = np.empty((roi_h, roi_w, 4), dtype=np.float32)
    tex_roi[:, :, 0] = np.where(has_ink, np.clip(roi_slice[:, :, 0] / safe_a, np.float32(0.0), np.float32(1.0)), np.float32(0.0))
    tex_roi[:, :, 1] = np.where(has_ink, np.clip(roi_slice[:, :, 1] / safe_a, np.float32(0.0), np.float32(1.0)), np.float32(0.0))
    tex_roi[:, :, 2] = np.where(has_ink, np.clip(roi_slice[:, :, 2] / safe_a, np.float32(0.0), np.float32(1.0)), np.float32(0.0))
    tex_roi[:, :, 3] = a_roi

    if cv2_mod is not None:
        sG = cv2_mod.remap(tex_roi, mx_g, my_g, interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
        sR = cv2_mod.remap(tex_roi[:, :, [0, 3]], mx_r, my_r, interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
        sB = cv2_mod.remap(tex_roi[:, :, [2, 3]], mx_b, my_b, interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
        b1_a = cv2_mod.remap(a_roi, mx_h1, my_h1, interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
        b2_a = cv2_mod.remap(a_roi, mx_h2, my_h2, interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
        col_r, a_r = sR[:, :, 0], sR[:, :, 1]
        col_g, a_g = sG[:, :, 1], sG[:, :, 3]
        col_b, a_b = sB[:, :, 0], sB[:, :, 1]
    else:
        def _bilin_roi(img, mx, my):
            x0 = np.floor(mx).astype(np.int32)
            y0 = np.floor(my).astype(np.int32)
            x1 = np.minimum(x0 + 1, roi_w - 1)
            y1 = np.minimum(y0 + 1, roi_h - 1)
            fx = (mx - x0)[..., None] if img.ndim == 3 else (mx - x0)
            fy = (my - y0)[..., None] if img.ndim == 3 else (my - y0)
            return (
                img[y0, x0] * (1.0 - fx) * (1.0 - fy)
                + img[y0, x1] * fx * (1.0 - fy)
                + img[y1, x0] * (1.0 - fx) * fy
                + img[y1, x1] * fx * fy
            )
        sG = _bilin_roi(tex_roi, mx_g, my_g)
        sR = _bilin_roi(tex_roi, mx_r, my_r)
        sB = _bilin_roi(tex_roi, mx_b, my_b)
        b1_a = _bilin_roi(a_roi, mx_h1, my_h1)
        b2_a = _bilin_roi(a_roi, mx_h2, my_h2)
        col_r, a_r = sR[:, :, 0], sR[:, :, 3]
        col_g, a_g = sG[:, :, 1], sG[:, :, 3]
        col_b, a_b = sB[:, :, 2], sB[:, :, 3]

    alpha = np.maximum(np.maximum(a_r, a_g), a_b)

    # Specular Liquid Sheen + Sheen Wave
    spec_base = np.maximum(np.float32(0.0), np.float32(1.0) - dist)
    specular = (spec_base * spec_base * spec_base) * lens_mask * np.float32(sheen_scale)
    t_sw = np.clip(((organic_noise * np.float32(0.5) + np.float32(0.5)) - np.float32(0.2)) / np.float32(0.65), np.float32(0.0), np.float32(1.0))
    sheen_wave = (t_sw * t_sw * (np.float32(3.0) - np.float32(2.0) * t_sw)) * specular
    sheen_term = (np.float32(0.22) * specular + np.float32(0.18) * sheen_wave) * alpha
    col_r = col_r + np.float32(0.98) * sheen_term
    col_g = col_g + np.float32(0.96) * sheen_term
    col_b = col_b + np.float32(0.92) * sheen_term

    # Micro-Halo around active glyphs
    halo = (b1_a + b2_a) * np.float32(0.5) * lens_mask * np.float32(0.18 * sheen_scale)
    mix_h = halo * (np.float32(1.0) - alpha)
    col_r = col_r * (np.float32(1.0) - mix_h) + np.float32(0.95) * mix_h
    col_g = col_g * (np.float32(1.0) - mix_h) + np.float32(0.93) * mix_h
    col_b = col_b * (np.float32(1.0) - mix_h) + np.float32(0.90) * mix_h
    out_a = np.clip(alpha + halo, np.float32(0.0), np.float32(1.0))

    roi_slice[:, :, 0] = np.clip(col_r, np.float32(0.0), np.float32(1.0)) * out_a
    roi_slice[:, :, 1] = np.clip(col_g, np.float32(0.0), np.float32(1.0)) * out_a
    roi_slice[:, :, 2] = np.clip(col_b, np.float32(0.0), np.float32(1.0)) * out_a
    roi_slice[:, :, 3] = out_a


_EDITORIAL_CRYSTAL_ENV_CACHE = None


def _editorial_get_crystal_studio_env_map() -> "np.ndarray":
    """
    Builds and caches the 256x256 Neutral Warm/Cool Studio Environment Map (u_bgTex)
    matching generateCoverArt() -> envCanvas in gemini-code-1795357036730.html.
    """
    global _EDITORIAL_CRYSTAL_ENV_CACHE
    if _EDITORIAL_CRYSTAL_ENV_CACHE is not None:
        return _EDITORIAL_CRYSTAL_ENV_CACHE
    import numpy as np

    yy, xx = np.mgrid[0:256, 0:256].astype(np.float32)
    env = np.empty((256, 256, 3), dtype=np.float32)
    env[:, :, 0] = np.float32(8.0 / 255.0)
    env[:, :, 1] = np.float32(8.0 / 255.0)
    env[:, :, 2] = np.float32(10.0 / 255.0)

    # Radial gradient 1: (64, 54, 6) -> (80, 74, 155)
    d1 = np.hypot(xx - np.float32(76.0), yy - np.float32(69.0))
    t1 = np.clip((d1 - np.float32(6.0)) / np.float32(149.0), np.float32(0.0), np.float32(1.0))
    w1_a = np.where(
        t1 <= np.float32(0.5),
        np.float32(0.28) + (np.float32(0.10) - np.float32(0.28)) * (t1 * np.float32(2.0)),
        np.float32(0.10) * (np.float32(1.0) - (t1 - np.float32(0.5)) * np.float32(2.0)),
    )
    w1_r = np.where(t1 <= np.float32(0.5), np.float32(242.0 / 255.0) + (np.float32(150.0 / 255.0) - np.float32(242.0 / 255.0)) * (t1 * np.float32(2.0)), np.float32(150.0 / 255.0))
    w1_g = np.where(t1 <= np.float32(0.5), np.float32(234.0 / 255.0) + (np.float32(140.0 / 255.0) - np.float32(234.0 / 255.0)) * (t1 * np.float32(2.0)), np.float32(140.0 / 255.0))
    w1_b = np.where(t1 <= np.float32(0.5), np.float32(220.0 / 255.0) + (np.float32(124.0 / 255.0) - np.float32(220.0 / 255.0)) * (t1 * np.float32(2.0)), np.float32(124.0 / 255.0))
    env[:, :, 0] = env[:, :, 0] * (np.float32(1.0) - w1_a) + w1_r * w1_a
    env[:, :, 1] = env[:, :, 1] * (np.float32(1.0) - w1_a) + w1_g * w1_a
    env[:, :, 2] = env[:, :, 2] * (np.float32(1.0) - w1_a) + w1_b * w1_a

    # Radial gradient 2: (204, 198, 6) -> (196, 190, 130)
    d2 = np.hypot(xx - np.float32(198.0), yy - np.float32(192.0))
    t2 = np.clip((d2 - np.float32(6.0)) / np.float32(124.0), np.float32(0.0), np.float32(1.0))
    w2_a = np.where(
        t2 <= np.float32(0.5),
        np.float32(0.18) + (np.float32(0.07) - np.float32(0.18)) * (t2 * np.float32(2.0)),
        np.float32(0.07) * (np.float32(1.0) - (t2 - np.float32(0.5)) * np.float32(2.0)),
    )
    w2_r = np.where(t2 <= np.float32(0.5), np.float32(215.0 / 255.0) + (np.float32(90.0 / 255.0) - np.float32(215.0 / 255.0)) * (t2 * np.float32(2.0)), np.float32(90.0 / 255.0))
    w2_g = np.where(t2 <= np.float32(0.5), np.float32(222.0 / 255.0) + (np.float32(96.0 / 255.0) - np.float32(222.0 / 255.0)) * (t2 * np.float32(2.0)), np.float32(96.0 / 255.0))
    w2_b = np.where(t2 <= np.float32(0.5), np.float32(232.0 / 255.0) + (np.float32(108.0 / 255.0) - np.float32(232.0 / 255.0)) * (t2 * np.float32(2.0)), np.float32(108.0 / 255.0))
    env[:, :, 0] = env[:, :, 0] * (np.float32(1.0) - w2_a) + w2_r * w2_a
    env[:, :, 1] = env[:, :, 1] * (np.float32(1.0) - w2_a) + w2_g * w2_a
    env[:, :, 2] = env[:, :, 2] * (np.float32(1.0) - w2_a) + w2_b * w2_a

    _EDITORIAL_CRYSTAL_ENV_CACHE = np.clip(env, np.float32(0.0), np.float32(1.0))
    return _EDITORIAL_CRYSTAL_ENV_CACHE


def _editorial_apply_crystal_meniscus_viewport(
    lyric_buf: "np.ndarray",
    lens_cx_norm: float,
    lens_cy_norm: float,
    lens_hw_norm: float,
    lens_hh_norm: float,
    sweep_x_norm: float,
    sweep_y_norm: float,
    word_progress: float,
    vel_stretch: float,
    env: float,
    t_sec: float,
    cfg: dict,
    text_rgb_f32: tuple[float, float, float],
    cv2_mod=None,
) -> None:
    """
    Applies Pipeline 4 Crystal Meniscus (Drop) shader (from gemini-code-1795357036730.html) in-place over
    the active drop + contact-shadow ROI of the left-half lyric viewport buffer (lyric_buf), matching ED_CRYSTAL_LIQUID_GL 1:1.
    """
    import numpy as np

    if env <= 0.002:
        return
    H_out, half_w = lyric_buf.shape[:2]
    if H_out < 4 or half_w < 4:
        return

    bulge_ratio = float(_xp_num(cfg.get("liquidBulge"), 0.18, 0.0, 0.55)) / 0.18
    noise_ratio = float(_xp_num(cfg.get("liquidNoiseAmp"), 0.07, 0.0, 0.30)) / 0.07
    sheen_ratio = float(_xp_num(cfg.get("liquidSheen"), 0.15, 0.0, 0.60)) / 0.15

    u_liquid_amp = np.float32(0.0026 * bulge_ratio)
    u_ripple_amp = np.float32(0.85 * noise_ratio)
    u_lens_zoom = np.float32(0.055 * bulge_ratio)
    u_gloss = np.float32(0.95 * sheen_ratio)
    u_aspect = np.float32(float(half_w) / float(max(1, H_out)))
    u_env = np.float32(env)

    # Bounding ROI covering the rounded-box drop + speech lobe + contact shadow
    min_u = min(lens_cx_norm, sweep_x_norm) - (lens_hw_norm + 0.10)
    max_u = max(lens_cx_norm, sweep_x_norm) + (lens_hw_norm + 0.10)
    min_v = min(lens_cy_norm, sweep_y_norm) - (lens_hh_norm + 0.10)
    max_v = max(lens_cy_norm, sweep_y_norm) + (lens_hh_norm + 0.10)

    sx0 = max(0, int(math.floor(min_u * half_w)) - 6)
    sx1 = min(half_w, int(math.ceil(max_u * half_w)) + 6)
    sy0 = max(0, int(math.floor(min_v * H_out)) - 6)
    sy1 = min(H_out, int(math.ceil(max_v * H_out)) + 6)
    if sx1 - sx0 < 4 or sy1 - sy0 < 4:
        return

    roi_w = sx1 - sx0
    roi_h = sy1 - sy0

    u_coords = (np.arange(sx0, sx1, dtype=np.float32) + np.float32(0.5)) / np.float32(half_w)
    v_coords = (np.arange(sy0, sy1, dtype=np.float32) + np.float32(0.5)) / np.float32(H_out)
    ug, vg = np.meshgrid(u_coords, v_coords)

    pA_x = ug * u_aspect
    pA_y = vg
    cA_x = np.float32(lens_cx_norm) * u_aspect
    cA_y = np.float32(lens_cy_norm)
    hA_x = np.float32(max(0.002, lens_hw_norm * float(u_aspect)))
    hA_y = np.float32(max(0.002, lens_hh_norm))
    sA_x = np.float32(sweep_x_norm) * u_aspect
    sA_y = np.float32(sweep_y_norm)

    radius = np.float32(min(float(hA_x), float(hA_y)) * 0.96)
    sin_wp = np.float32(math.sin(float(word_progress) * 3.14159))
    lobe_r = np.float32(float(hA_y) * (0.82 + 0.08 * float(sin_wp)))
    merge_k = np.float32(max(0.0001, 0.028 + 0.016 * float(vel_stretch)))
    rim_w = np.float32(max(float(hA_y) * 0.42, 0.018))
    lobe_base_x = np.float32(float(cA_x) + (float(sA_x) - float(cA_x)) * 0.55)
    lobe_base_y = np.float32(float(cA_y) + (float(sA_y) - float(cA_y)) * 0.55)
    sweep_denom = np.float32(max(float(hA_x) * 0.72, 0.045))

    def _eval_glass_height(px: "np.ndarray", py: "np.ndarray"):
        qx = px - cA_x
        qy = py - cA_y
        n_edge = _editorial_snoise2d(
            qx * np.float32(3.8) + np.float32(t_sec * 0.85),
            qy * np.float32(3.8) - np.float32(t_sec * 0.55),
        )
        boundary_wave = n_edge * np.float32(0.0028) * u_ripple_amp

        ax = np.abs(qx) - hA_x + radius
        ay = np.abs(qy) - hA_y + radius
        d_main = np.minimum(np.maximum(ax, ay), np.float32(0.0)) + np.hypot(np.maximum(ax, np.float32(0.0)), np.maximum(ay, np.float32(0.0))) - radius

        lobe_y = lobe_base_y + n_edge * np.float32(0.003) * u_ripple_amp
        d_lobe = np.hypot(px - lobe_base_x, py - lobe_y) - lobe_r

        h_sm = np.clip(np.float32(0.5) + np.float32(0.5) * (d_lobe - d_main) / merge_k, np.float32(0.0), np.float32(1.0))
        d_val = (d_lobe * (np.float32(1.0) - h_sm) + d_main * h_sm) - merge_k * h_sm * (np.float32(1.0) - h_sm) + boundary_wave

        edge_t = np.clip(-d_val / rim_w, np.float32(0.0), np.float32(1.0))
        inv_e = np.float32(1.0) - edge_t
        bevel = np.sqrt(np.maximum(np.float32(0.0), np.float32(1.0) - inv_e * inv_e))

        nq_x = qx / np.float32(max(float(hA_x), 0.001))
        nq_y = qy / np.float32(max(float(hA_y), 0.001))
        gentle_dome = np.maximum(np.float32(0.0), np.float32(1.0) - (nq_x * nq_x + nq_y * nq_y) * np.float32(0.28)) * np.float32(0.16)

        flow = _editorial_snoise2d(
            px * np.float32(4.4) + np.float32(t_sec * 1.05),
            py * np.float32(4.4) - np.float32(t_sec * 0.65),
        )
        sweep_dx = (px - sA_x) / sweep_denom
        sweep_pulse = np.exp(-sweep_dx * sweep_dx * np.float32(2.0)) * sin_wp
        liquid_wave = (flow * np.float32(0.048) + sweep_pulse * np.float32(0.055)) * u_ripple_amp

        t_iw = np.clip(edge_t / np.float32(0.55), np.float32(0.0), np.float32(1.0))
        inner_weight = t_iw * t_iw * (np.float32(3.0) - np.float32(2.0) * t_iw)
        h_val = bevel * np.float32(0.80) + (gentle_dome + liquid_wave) * inner_weight
        return h_val, d_val

    _, d_center = _eval_glass_height(pA_x, pA_y)
    eps = np.float32(0.0032)
    h_r, _ = _eval_glass_height(pA_x + eps, pA_y)
    h_l, _ = _eval_glass_height(pA_x - eps, pA_y)
    h_d, _ = _eval_glass_height(pA_x, pA_y + eps)
    h_u, _ = _eval_glass_height(pA_x, pA_y - eps)

    n_scale = np.float32(0.026 / (2.0 * 0.0032))
    nx_raw = (h_l - h_r) * n_scale
    ny_raw = (h_u - h_d) * n_scale
    n_len = np.sqrt(nx_raw * nx_raw + ny_raw * ny_raw + np.float32(1.0))
    Nx = nx_raw / n_len
    Ny = ny_raw / n_len
    Nz = np.float32(1.0) / n_len

    # Masks
    t_in = np.clip((np.float32(0.0028) - d_center) / np.float32(0.0056), np.float32(0.0), np.float32(1.0))
    inside_mask = (t_in * t_in * (np.float32(3.0) - np.float32(2.0) * t_in)) * u_env
    edge_t = np.clip(-d_center / rim_w, np.float32(0.0), np.float32(1.0))
    t_rb = np.clip((np.float32(0.75) - edge_t) / np.float32(0.75), np.float32(0.0), np.float32(1.0))
    rim_band = (t_rb * t_rb * (np.float32(3.0) - np.float32(2.0) * t_rb)) * inside_mask

    # 2. Contact Shadow
    t_sh = np.clip((np.float32(0.032) - d_center) / np.float32(0.035), np.float32(0.0), np.float32(1.0))
    shadow_a = (t_sh * t_sh * (np.float32(3.0) - np.float32(2.0) * t_sh)) * (np.float32(1.0) - inside_mask) * u_env * np.float32(0.36)
    comp_r = np.float32(0.008) * shadow_a
    comp_g = np.float32(0.008) * shadow_a
    comp_b = np.float32(0.012) * shadow_a
    comp_a = shadow_a

    # 3. Smoked Crystal Body + Studio Environment Refraction + Soft Caustics
    env_map = _editorial_get_crystal_studio_env_map()
    env_u = np.clip(ug - (Nx / u_aspect) * np.float32(0.18), np.float32(0.0), np.float32(1.0)) * np.float32(255.0)
    env_v = np.clip(vg - Ny * np.float32(0.18), np.float32(0.0), np.float32(1.0)) * np.float32(255.0)
    if cv2_mod is not None:
        env_ref = cv2_mod.remap(env_map, env_u, env_v, interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
    else:
        ex0 = np.clip(np.floor(env_u).astype(np.int32), 0, 255)
        ey0 = np.clip(np.floor(env_v).astype(np.int32), 0, 255)
        env_ref = env_map[ey0, ex0]

    c_noise = _editorial_snoise2d(
        pA_x * np.float32(6.5) + Nx * np.float32(1.4) + np.float32(t_sec * 0.9),
        pA_y * np.float32(6.5) + Ny * np.float32(1.4) - np.float32(t_sec * 0.6),
    )
    caustic = np.power(np.clip(c_noise * np.float32(0.5) + np.float32(0.5), np.float32(0.0), np.float32(1.0)), np.float32(2.8)) * inside_mask

    tint_r = np.float32(0.065) + (np.float32(0.150) - np.float32(0.065)) * rim_band
    tint_g = np.float32(0.068) + (np.float32(0.148) - np.float32(0.068)) * rim_band
    tint_b = np.float32(0.075) + (np.float32(0.145) - np.float32(0.075)) * rim_band

    t_ir1 = np.clip((np.float32(0.26) - edge_t) / np.float32(0.19), np.float32(0.0), np.float32(1.0))
    t_ir2 = np.clip(edge_t / np.float32(0.06), np.float32(0.0), np.float32(1.0))
    inner_rim = (t_ir1 * t_ir1 * (np.float32(3.0) - np.float32(2.0) * t_ir1)) * (t_ir2 * t_ir2 * (np.float32(3.0) - np.float32(2.0) * t_ir2)) * inside_mask

    glass_r = tint_r + env_ref[:, :, 0] * np.float32(0.85) + np.float32(0.92 * 0.10) * caustic * u_gloss + np.float32(0.95 * 0.18) * inner_rim * u_gloss
    glass_g = tint_g + env_ref[:, :, 1] * np.float32(0.85) + np.float32(0.89 * 0.10) * caustic * u_gloss + np.float32(0.94 * 0.18) * inner_rim * u_gloss
    glass_b = tint_b + env_ref[:, :, 2] * np.float32(0.85) + np.float32(0.84 * 0.10) * caustic * u_gloss + np.float32(0.92 * 0.18) * inner_rim * u_gloss
    glass_a = inside_mask * (np.float32(0.38) + (np.float32(0.64) - np.float32(0.38)) * rim_band)

    comp_r = glass_r * glass_a + comp_r * (np.float32(1.0) - glass_a)
    comp_g = glass_g * glass_a + comp_g * (np.float32(1.0) - glass_a)
    comp_b = glass_b * glass_a + comp_b * (np.float32(1.0) - glass_a)
    comp_a = glass_a + comp_a * (np.float32(1.0) - glass_a)

    # 4. Text Layer through Liquid Glass (Achromatic magnification + capped safeRefract + fluidFlex)
    t_mg = np.clip(edge_t / np.float32(0.45), np.float32(0.0), np.float32(1.0))
    mag_w = -u_lens_zoom * inside_mask * (t_mg * t_mg * (np.float32(3.0) - np.float32(2.0) * t_mg))
    mag_u = (ug - np.float32(lens_cx_norm)) * mag_w
    mag_v = (vg - np.float32(lens_cy_norm)) * mag_w

    raw_rx = -(Nx / u_aspect) * (u_liquid_amp * np.float32(2.2)) * inside_mask
    raw_ry = -Ny * (u_liquid_amp * np.float32(2.2)) * inside_mask
    r_len = np.hypot(raw_rx, raw_ry)
    cap_scale = np.where(r_len > np.float32(0.0042), np.float32(0.0042) / np.maximum(r_len, np.float32(1e-6)), np.float32(1.0))
    safe_rx = raw_rx * cap_scale
    safe_ry = raw_ry * cap_scale

    gentle_wave = _editorial_snoise2d(
        pA_x * np.float32(6.0) + np.float32(t_sec * 1.35),
        pA_y * np.float32(6.0) - np.float32(t_sec * 0.80),
    )
    flex_amp = (u_liquid_amp * np.float32(0.42)) * u_ripple_amp * inside_mask
    flex_u = gentle_wave * flex_amp
    flex_v = -gentle_wave * np.float32(0.5) * flex_amp

    text_u = np.clip(ug + mag_u + safe_rx + flex_u, np.float32(0.0), np.float32(1.0))
    text_v = np.clip(vg + mag_v + safe_ry + flex_v, np.float32(0.0), np.float32(1.0))

    w_lim = np.float32(max(1, roi_w - 1))
    h_lim = np.float32(max(1, roi_h - 1))
    base_mx = np.clip(text_u * np.float32(half_w) - np.float32(0.5 + sx0), np.float32(0.0), w_lim)
    base_my = np.clip(text_v * np.float32(H_out) - np.float32(0.5 + sy0), np.float32(0.0), h_lim)
    hx = np.float32(0.0018 * half_w)
    hy = np.float32(0.0018 * H_out)

    roi_slice = lyric_buf[sy0:sy1, sx0:sx1]
    a_roi = np.ascontiguousarray(roi_slice[:, :, 3])
    rgba_roi = np.ascontiguousarray(roi_slice)

    if cv2_mod is not None:
        text_rgba = cv2_mod.remap(rgba_roi, base_mx, base_my, interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
        text_a = text_rgba[:, :, 3]
        h1 = cv2_mod.remap(a_roi, np.clip(base_mx + hx, np.float32(0.0), w_lim), np.clip(base_my + hy, np.float32(0.0), h_lim), interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
        h2 = cv2_mod.remap(a_roi, np.clip(base_mx - hx, np.float32(0.0), w_lim), np.clip(base_my - hy, np.float32(0.0), h_lim), interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
        h3 = cv2_mod.remap(a_roi, np.clip(base_mx - hx, np.float32(0.0), w_lim), np.clip(base_my + hy, np.float32(0.0), h_lim), interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
        h4 = cv2_mod.remap(a_roi, np.clip(base_mx + hx, np.float32(0.0), w_lim), np.clip(base_my - hy, np.float32(0.0), h_lim), interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_REPLICATE)
    else:
        x0 = np.clip(np.floor(base_mx).astype(np.int32), 0, roi_w - 1)
        y0 = np.clip(np.floor(base_my).astype(np.int32), 0, roi_h - 1)
        text_rgba = rgba_roi[y0, x0]
        text_a = text_rgba[:, :, 3]
        h1 = text_a
        h2 = text_a
        h3 = text_a
        h4 = text_a

    halo_a = (h1 + h2 + h3 + h4) * np.float32(0.25 * 0.16) * inside_mask
    comp_r = np.float32(0.95) * halo_a + comp_r * (np.float32(1.0) - halo_a)
    comp_g = np.float32(0.93) * halo_a + comp_g * (np.float32(1.0) - halo_a)
    comp_b = np.float32(0.89) * halo_a + comp_b * (np.float32(1.0) - halo_a)
    comp_a = halo_a + comp_a * (np.float32(1.0) - halo_a)

    tr_f, tg_f, tb_f = text_rgb_f32
    has_t = text_a > np.float32(0.004)
    safe_ta = np.where(has_t, text_a, np.float32(1.0))
    src_r = np.where(has_t, np.clip(text_rgba[:, :, 0] / safe_ta, np.float32(0.0), np.float32(1.0)), np.float32(tr_f))
    src_g = np.where(has_t, np.clip(text_rgba[:, :, 1] / safe_ta, np.float32(0.0), np.float32(1.0)), np.float32(tg_f))
    src_b = np.where(has_t, np.clip(text_rgba[:, :, 2] / safe_ta, np.float32(0.0), np.float32(1.0)), np.float32(tb_f))

    col_diff = np.sqrt((src_r - np.float32(tr_f)) ** 2 + (src_g - np.float32(tg_f)) ** 2 + (src_b - np.float32(tb_f)) ** 2)
    is_custom = np.clip(col_diff * np.float32(4.0), np.float32(0.0), np.float32(1.0))

    ink_mix = inside_mask * np.float32(0.75)
    lit_def_r = np.float32(tr_f) + (np.float32(0.990) - np.float32(tr_f)) * ink_mix
    lit_def_g = np.float32(tg_f) + (np.float32(0.985) - np.float32(tg_f)) * ink_mix
    lit_def_b = np.float32(tb_f) + (np.float32(0.970) - np.float32(tb_f)) * ink_mix

    cust_mix = inside_mask * np.float32(0.45)
    lit_cus_r = src_r + (np.minimum(src_r * np.float32(1.18) + np.float32(0.08), np.float32(1.0)) - src_r) * cust_mix
    lit_cus_g = src_g + (np.minimum(src_g * np.float32(1.18) + np.float32(0.08), np.float32(1.0)) - src_g) * cust_mix
    lit_cus_b = src_b + (np.minimum(src_b * np.float32(1.18) + np.float32(0.08), np.float32(1.0)) - src_b) * cust_mix

    f_ink_r = lit_def_r + (lit_cus_r - lit_def_r) * is_custom
    f_ink_g = lit_def_g + (lit_cus_g - lit_def_g) * is_custom
    f_ink_b = lit_def_b + (lit_cus_b - lit_def_b) * is_custom

    comp_r = f_ink_r * text_a + comp_r * (np.float32(1.0) - text_a)
    comp_g = f_ink_g * text_a + comp_g * (np.float32(1.0) - text_a)
    comp_b = f_ink_b * text_a + comp_b * (np.float32(1.0) - text_a)
    comp_a = text_a + comp_a * (np.float32(1.0) - text_a)

    # 5. Top Crystal Surface Lighting (Crisp Fresnel + Dual Studio Specular + Top Arc)
    fresnel = np.power(np.float32(1.0) - np.clip(Nz, np.float32(0.0), np.float32(1.0)), np.float32(3.2)) * inside_mask

    # L1 = normalize(-0.46, -0.76, 0.46), H1 = normalize(L1 + (0,0,1))
    l1_norm = math.sqrt(0.46 * 0.46 + 0.76 * 0.76 + 0.46 * 0.46)
    h1x, h1y, h1z = -0.46 / l1_norm, -0.76 / l1_norm, (0.46 / l1_norm) + 1.0
    h1_norm = math.sqrt(h1x * h1x + h1y * h1y + h1z * h1z)
    h1x, h1y, h1z = np.float32(h1x / h1_norm), np.float32(h1y / h1_norm), np.float32(h1z / h1_norm)
    spec1 = np.power(np.maximum(Nx * h1x + Ny * h1y + Nz * h1z, np.float32(0.0)), np.float32(64.0)) * inside_mask

    # L2 = normalize(0.52, 0.72, 0.46), H2 = normalize(L2 + (0,0,1))
    l2_norm = math.sqrt(0.52 * 0.52 + 0.72 * 0.72 + 0.46 * 0.46)
    h2x, h2y, h2z = 0.52 / l2_norm, 0.72 / l2_norm, (0.46 / l2_norm) + 1.0
    h2_norm = math.sqrt(h2x * h2x + h2y * h2y + h2z * h2z)
    h2x, h2y, h2z = np.float32(h2x / h2_norm), np.float32(h2y / h2_norm), np.float32(h2z / h2_norm)
    spec2 = np.power(np.maximum(Nx * h2x + Ny * h2y + Nz * h2z, np.float32(0.0)), np.float32(28.0)) * inside_mask

    t_ta = np.clip((np.float32(0.02) - Ny) / np.float32(0.32), np.float32(0.0), np.float32(1.0))
    top_arc = (t_ta * t_ta * (np.float32(3.0) - np.float32(2.0) * t_ta)) * rim_band * np.float32(0.28)

    cool_term = spec1 * np.float32(0.95) + fresnel * np.float32(0.52) + top_arc
    warm_term = spec2 * np.float32(0.50) + fresnel * np.float32(0.16)
    spec_r = np.float32(0.98) * cool_term + np.float32(0.94) * warm_term
    spec_g = np.float32(0.98) * cool_term + np.float32(0.88) * warm_term
    spec_b = np.float32(0.99) * cool_term + np.float32(0.78) * warm_term

    glyph_atten = np.float32(1.0) + (np.float32(0.24) - np.float32(1.0)) * text_a
    spec_a = np.clip((spec1 * np.float32(0.78) + spec2 * np.float32(0.36) + fresnel * np.float32(0.52) + top_arc) * u_gloss, np.float32(0.0), np.float32(0.76)) * glyph_atten
    spec_mul = u_gloss * glyph_atten

    comp_r = spec_r * spec_mul + comp_r * (np.float32(1.0) - spec_a)
    comp_g = spec_g * spec_mul + comp_g * (np.float32(1.0) - spec_a)
    comp_b = spec_b * spec_mul + comp_b * (np.float32(1.0) - spec_a)
    comp_a = spec_a + comp_a * (np.float32(1.0) - spec_a)

    roi_slice[:, :, 0] = np.clip(comp_r, np.float32(0.0), np.float32(1.0))
    roi_slice[:, :, 1] = np.clip(comp_g, np.float32(0.0), np.float32(1.0))
    roi_slice[:, :, 2] = np.clip(comp_b, np.float32(0.0), np.float32(1.0))
    roi_slice[:, :, 3] = np.clip(comp_a, np.float32(0.0), np.float32(1.0))


_EDITORIAL_AR_NON_LEFT_JOIN = frozenset("اأإآدذرزوؤةىءٱٲٳٵٶٷٸ")
_EDITORIAL_AR_LAM_ALEF_RIGHT = frozenset("اأإآٱ")


def _editorial_is_arabic_char(ch: str) -> bool:
    if not ch:
        return False
    o = ord(ch)
    return (0x0600 <= o <= 0x06FF) or (0x0750 <= o <= 0x077F) or (0x08A0 <= o <= 0x08FF)


def _editorial_is_combining_mark(ch: str) -> bool:
    if not ch:
        return False
    return unicodedata.category(ch) == "Mn"


def _editorial_compute_char_x_bounds_pil(
    text: str, is_rtl: bool, pil_font, total_bw: float, has_raqm: bool
) -> list[float]:
    """
    Computes exact cumulative logical character horizontal offsets [0..total_bw] for an unbroken word
    using HarfBuzz/raqm ZWJ-joined prefix lengths so Arabic cursive joining & Lam-Alef ligatures stay intact.
    """
    n = len(text)
    if n <= 0:
        return [0.0]
    if n == 1:
        return [0.0, float(max(1.0, total_bw))]

    kw = {"direction": "rtl"} if (is_rtl and has_raqm) else {}
    raw = [0.0] * (n + 1)

    def _measure_str(s: str) -> float:
        if not s:
            return 0.0
        try:
            return float(pil_font.getlength(s, **kw))
        except Exception:
            try:
                return float(pil_font.getlength(s))
            except Exception:
                return 0.0

    # Identify base (non-mark) character indices for Arabic joining & ligature handling
    base_indices = [idx for idx, ch in enumerate(text) if not _editorial_is_combining_mark(ch)]
    next_base_map = {}
    for bi_pos, idx in enumerate(base_indices):
        next_base_map[idx] = base_indices[bi_pos + 1] if (bi_pos + 1) < len(base_indices) else -1

    # Measure full logical width in the same measurement metric as prefixes
    full_m = _measure_str(text)
    if full_m <= 0.5:
        # Fallback uniform over base characters
        nb = max(1, len(base_indices))
        step = float(total_bw) / float(nb)
        acc = 0.0
        for i, ch in enumerate(text):
            if not _editorial_is_combining_mark(ch):
                acc += step
            raw[i + 1] = acc
        raw[n] = float(total_bw)
        return raw

    # Track Lam-Alef ligature pairs so both Lam and Alef receive clean half-ligature bands
    lam_alef_pairs = set()
    if is_rtl:
        for idx in base_indices:
            if text[idx] == "ل":
                nxt = next_base_map.get(idx, -1)
                if nxt >= 0 and text[nxt] in _EDITORIAL_AR_LAM_ALEF_RIGHT:
                    lam_alef_pairs.add((idx, nxt))

    lam_skip_map = {a: b for a, b in lam_alef_pairs}

    last_base_idx = -1
    for i in range(n):
        ch = text[i]
        if _editorial_is_combining_mark(ch):
            raw[i + 1] = raw[i]
            continue
        last_base_idx = i
        if i == n - 1:
            raw[i + 1] = full_m
            continue
        if i in lam_skip_map:
            # Defer Lam midpoint until we measure full Lam+Alef ligature end
            raw[i + 1] = -1.0
            continue
        pref = text[: i + 1]
        nxt_idx = next_base_map.get(last_base_idx, -1)
        need_zwj = False
        if is_rtl and has_raqm and nxt_idx >= 0:
            cur_base = text[last_base_idx]
            nxt_base = text[nxt_idx]
            if (
                _editorial_is_arabic_char(cur_base)
                and _editorial_is_arabic_char(nxt_base)
                and (cur_base not in _EDITORIAL_AR_NON_LEFT_JOIN)
            ):
                need_zwj = True
        w_m = _measure_str(pref + ("\u200D" if need_zwj else ""))
        raw[i + 1] = w_m

    # Fill deferred Lam-Alef midpoints proportionally (50/50 split across the ligature width)
    for lam_i, alef_i in lam_alef_pairs:
        prev_w = raw[lam_i]
        end_w = raw[alef_i + 1]
        if end_w < prev_w:
            end_w = prev_w
        mid_w = prev_w + (end_w - prev_w) * 0.5
        for k in range(lam_i + 1, alef_i + 1):
            raw[k] = mid_w

    # Ensure strictly non-decreasing & handle any remaining negative or zero-width base collapses
    for i in range(1, n + 1):
        if raw[i] < raw[i - 1]:
            raw[i] = raw[i - 1]
    raw[n] = max(raw[n], full_m)

    # Interpolate any base-char plateau (e.g. complex font ligature) so every base char gets positive span
    i = 0
    while i < len(base_indices):
        bi = base_indices[i]
        if raw[bi + 1] <= raw[bi] + 1e-4:
            j = i + 1
            while j < len(base_indices) and raw[base_indices[j] + 1] <= raw[bi] + 1e-4:
                j += 1
            end_pos = raw[base_indices[j] + 1] if j < len(base_indices) else raw[n]
            start_pos = raw[bi]
            span_cnt = (j - i + 1) if j < len(base_indices) else (len(base_indices) - i)
            if span_cnt > 0 and end_pos > start_pos:
                for k_off in range(span_cnt):
                    b_cur = base_indices[i + k_off]
                    b_end = base_indices[i + k_off + 1] if (i + k_off + 1) < len(base_indices) else n
                    val = start_pos + (end_pos - start_pos) * ((k_off + 1) / float(span_cnt))
                    for fill_idx in range(b_cur + 1, b_end + 1):
                        if fill_idx <= n:
                            raw[fill_idx] = val
            i = j + 1
        else:
            i += 1

    scale = float(total_bw) / max(1e-3, raw[n])
    out = [float(v * scale) for v in raw]
    out[0] = 0.0
    out[n] = float(total_bw)
    return out


def _editorial_get_interrupt_char_colors(cue: dict, disp_text: str) -> Optional[list]:
    """Resolves per-character colors for an interrupt cue from either cue['char_colors'] or its constituent words."""
    if not disp_text:
        return None
    direct = _editorial_sanitize_char_colors(cue.get("char_colors"), len(disp_text))
    if direct is not None:
        return direct
    words = cue.get("words") or []
    if not words:
        return None
    has_any = any(isinstance(w, dict) and w.get("char_colors") for w in words)
    if not has_any:
        return None
    out = [None] * len(disp_text)
    disp_low = disp_text.lower()
    cursor = 0
    for w in words:
        if not isinstance(w, dict):
            continue
        wt = str(w.get("text") or "").strip()
        if not wt:
            continue
        pos = disp_low.find(wt.lower(), cursor)
        if pos < 0:
            continue
        wcc = _editorial_sanitize_char_colors(w.get("char_colors"), len(wt))
        if wcc:
            for ci, col in enumerate(wcc):
                if col and (pos + ci) < len(out):
                    out[pos + ci] = col
        cursor = pos + len(wt)
    return out if any(out) else None


def _editorial_measure_and_rasterize_word(
    disp_text: str,
    is_rtl: bool,
    fs_px: float,
    cfg: dict,
    latin_font_path: str,
    arabic_font_path: str,
    sprite_cache: dict,
    cache_lock: threading.Lock,
    cv2_mod=None,
    char_colors: Optional[list] = None,
) -> dict:
    """
    Rasterizes a word at 2x supersampling (premultiplied float32 RGBA) and caches both 2x & crisp 1x sprites.
    Latin uses custom letter-spacing; Arabic strictly uses letter-spacing=0 with HarfBuzz/raqm or arabic_reshaper.
    Supports per-character / per-word custom color overrides (char_colors) with zero broken Arabic ligatures.
    """
    from PIL import Image, ImageDraw
    import numpy as np

    fs_q = max(10, int(round(fs_px)))
    ls_em = 0.0 if is_rtl else float(_xp_num(cfg.get("latinLetterSpacingEm"), 0.12, 0.0, 0.5))
    text_hex = _editorial_normalize_hex(cfg.get("textColor") or "#F2EFE9", "#F2EFE9")
    norm_cc = _editorial_sanitize_char_colors(char_colors, len(disp_text), default_hex=text_hex)
    cc_key = tuple(norm_cc) if norm_cc is not None else None
    ckey = (disp_text, bool(is_rtl), fs_q, round(ls_em, 3), text_hex, latin_font_path if not is_rtl else arabic_font_path, cc_key)
    with cache_lock:
        hit = sprite_cache.get(ckey)
        if hit is not None:
            return hit

    # Fast check: single uniform custom color across the entire word
    eff_hex = text_hex
    multi_color = False
    if norm_cc is not None:
        eff_cols = [c or text_hex for c in norm_cc]
        uniq_cols = set(eff_cols)
        if len(uniq_cols) == 1:
            eff_hex = eff_cols[0]
        else:
            multi_color = True

    tr, tg, tb = _editorial_hex_to_rgb(eff_hex)
    f_path = arabic_font_path if is_rtl else latin_font_path
    pil_2x = _xp_get_pil_font(f_path, fs_q * 2)
    ls_2x = 0.0 if is_rtl else (fs_q * 2.0 * ls_em)

    has_raqm = _xp_has_raqm()
    shaped = _xp_prepare_text_for_pil(disp_text, f_path) if is_rtl else disp_text

    # Measure text width at 2x
    dummy = Image.new("RGBA", (4, 4), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dummy)
    if is_rtl or ls_2x <= 0.2 or len(shaped) <= 1:
        kw = {"direction": "rtl"} if (is_rtl and has_raqm) else {}
        try:
            bb = dd.textbbox((0, 0), shaped, font=pil_2x, **kw)
        except Exception:
            kw = {}
            bb = dd.textbbox((0, 0), shaped, font=pil_2x)
        tw_2x = max(8.0, float(bb[2] - bb[0]))
        th_2x = max(float(fs_q * 2), float(bb[3] - bb[1]))
    else:
        kw = {}
        tw_2x = 0.0
        min_y, max_y = 0.0, float(fs_q * 2)
        for ci, ch in enumerate(shaped):
            try:
                adv = float(pil_2x.getlength(ch))
            except Exception:
                cbb = dd.textbbox((0, 0), ch, font=pil_2x)
                adv = float(cbb[2] - cbb[0])
            cbb = dd.textbbox((0, 0), ch, font=pil_2x)
            min_y = min(min_y, float(cbb[1]))
            max_y = max(max_y, float(cbb[3]))
            tw_2x += adv + (ls_2x if ci < len(shaped) - 1 else 0.0)
        tw_2x = max(8.0, tw_2x)
        th_2x = max(float(fs_q * 2), max_y - min_y)

    tw_1x = tw_2x * 0.5
    pad_x = max(18, int(round(fs_q * 0.55)))
    pad_y = max(16, int(round(fs_q * 0.52)))
    w1 = int(math.ceil(tw_1x + pad_x * 2))
    h1 = int(math.ceil(max(fs_q * 1.45, th_2x * 0.52) + pad_y * 2))
    w2, h2 = w1 * 2, h1 * 2

    im2 = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    dr2 = ImageDraw.Draw(im2)
    fill_rgba = (255, 255, 255, 255) if (multi_color and (is_rtl or ls_2x <= 0.2 or len(shaped) <= 1)) else (tr, tg, tb, 255)
    word_x_left = 0.0
    word_x_right = float(w2)
    drawn_bw = float(tw_2x)

    if is_rtl or ls_2x <= 0.2 or len(shaped) <= 1:
        try:
            bb = dr2.textbbox((0, 0), shaped, font=pil_2x, **kw)
            bw, bh = bb[2] - bb[0], bb[3] - bb[1]
            tx = (w2 - bw) * 0.5 - bb[0]
            ty = (h2 - bh) * 0.5 - bb[1]
            dr2.text((tx, ty), shaped, font=pil_2x, fill=fill_rgba, **kw)
            word_x_left = tx + bb[0]
            word_x_right = tx + bb[2]
            drawn_bw = max(1.0, float(bw))
        except Exception:
            bb = dr2.textbbox((0, 0), shaped, font=pil_2x)
            bw, bh = bb[2] - bb[0], bb[3] - bb[1]
            tx = (w2 - bw) * 0.5 - bb[0]
            ty = (h2 - bh) * 0.5 - bb[1]
            dr2.text((tx, ty), shaped, font=pil_2x, fill=fill_rgba)
            word_x_left = tx + bb[0]
            word_x_right = tx + bb[2]
            drawn_bw = max(1.0, float(bw))
    else:
        # Compute shared vertical baseline centering across the word so uppercase/lowercase stay perfectly aligned
        bb_full = dr2.textbbox((0, 0), shaped, font=pil_2x)
        bh_full = bb_full[3] - bb_full[1]
        base_y = (h2 - bh_full) * 0.5 - bb_full[1]
        x_cur = (w2 - tw_2x) * 0.5
        for ci, ch in enumerate(shaped):
            if multi_color and norm_cc is not None and ci < len(norm_cc) and norm_cc[ci]:
                cr, cg, cb = _editorial_hex_to_rgb(norm_cc[ci])
                ch_fill = (cr, cg, cb, 255)
            else:
                ch_fill = (tr, tg, tb, 255)
            dr2.text((x_cur, base_y), ch, font=pil_2x, fill=ch_fill)
            try:
                adv = float(pil_2x.getlength(ch))
            except Exception:
                cbb = dr2.textbbox((0, 0), ch, font=pil_2x)
                adv = float(cbb[2] - cbb[0])
            x_cur += adv + ls_2x

    arr2 = np.asarray(im2, dtype=np.float32) * (1.0 / 255.0)
    if multi_color and norm_cc is not None and (is_rtl or ls_2x <= 0.2 or len(shaped) <= 1):
        # Paint per-character horizontal color bands directly over unbroken alpha mask (preserves 100% Arabic ligatures!)
        cum = _editorial_compute_char_x_bounds_pil(disp_text, is_rtl, pil_2x, drawn_bw, has_raqm)
        color_rgb = np.empty((h2, w2, 3), dtype=np.float32)
        color_rgb[:, :, 0] = tr / 255.0
        color_rgb[:, :, 1] = tg / 255.0
        color_rgb[:, :, 2] = tb / 255.0
        vis_indices = [i for i in range(len(disp_text)) if (cum[i + 1] - cum[i]) > 0.01]
        if not vis_indices and disp_text:
            vis_indices = [0]
        first_vis = vis_indices[0] if vis_indices else 0
        last_vis = vis_indices[-1] if vis_indices else 0
        for i in vis_indices:
            c_hex = norm_cc[i] or text_hex
            cr, cg, cb = _editorial_hex_to_rgb(c_hex)
            if is_rtl:
                x0_f = word_x_right - cum[i + 1]
                x1_f = word_x_right - cum[i]
                ix0 = 0 if i == last_vis else max(0, min(w2, int(round(x0_f))))
                ix1 = w2 if i == first_vis else max(0, min(w2, int(round(x1_f))))
            else:
                x0_f = word_x_left + cum[i]
                x1_f = word_x_left + cum[i + 1]
                ix0 = 0 if i == first_vis else max(0, min(w2, int(round(x0_f))))
                ix1 = w2 if i == last_vis else max(0, min(w2, int(round(x1_f))))
            if ix1 > ix0:
                color_rgb[:, ix0:ix1, 0] = cr / 255.0
                color_rgb[:, ix0:ix1, 1] = cg / 255.0
                color_rgb[:, ix0:ix1, 2] = cb / 255.0
        arr2[:, :, :3] = color_rgb * arr2[:, :, 3:4]
    else:
        arr2[:, :, :3] *= arr2[:, :, 3:4]  # premultiplied float32 [0..1]
    if cv2_mod is not None:
        arr1 = cv2_mod.resize(arr2, (w1, h1), interpolation=cv2_mod.INTER_AREA)
    else:
        arr1 = arr2.reshape(h1, 2, w1, 2, 4).mean(axis=(1, 3))

    entry = {
        "sprite_2x": np.ascontiguousarray(arr2),
        "sprite_1x": np.ascontiguousarray(arr1),
        "w1": w1,
        "h1": h1,
        "tw": tw_1x,
    }
    with cache_lock:
        sprite_cache[ckey] = entry
    return entry


def _editorial_build_song_title_master(
    W: int,
    H: int,
    cfg: dict,
    latin_font_path: str,
    arabic_font_path: str,
    cv2_mod=None,
) -> Optional[dict]:
    """
    Rasterizes the Song Title (shown directly beneath the Cover Art) at 2x supersampling:
    - Uses the exact same font family (Latin/Arabic auto-paired), letter-spacing, uppercase, and textColor as the lyrics.
    - Builds both a crisp 2x premultiplied RGBA glyph sprite and a 3-zone studio optical halation glow 2x sprite.
    - Never touched by liquid glass shaders.
    """
    from PIL import Image, ImageDraw, ImageFilter
    import numpy as np

    raw_title = str(cfg.get("songTitle") or "").strip()
    if not raw_title:
        return None

    is_rtl = bool(_XP_HAS_ARABIC_CHARS_RX.search(raw_title))
    lat_upper = _xp_bool(cfg.get("latinUppercase", True))
    disp_text = raw_title.upper() if ((not is_rtl) and lat_upper) else raw_title

    S = H / 1080.0
    base_side = H * 0.58
    base_fs = max(14.0, float(_xp_num(cfg.get("fontSize"), 44.0, 20.0, 96.0)) * S * 0.82)
    ls_em = 0.0 if is_rtl else float(_xp_num(cfg.get("latinLetterSpacingEm"), 0.12, 0.0, 0.5))
    text_hex = _editorial_normalize_hex(cfg.get("textColor") or "#F2EFE9", "#F2EFE9")
    tr, tg, tb = _editorial_hex_to_rgb(text_hex)
    f_path = arabic_font_path if is_rtl else latin_font_path
    has_raqm = _xp_has_raqm()
    shaped = _xp_prepare_text_for_pil(disp_text, f_path) if is_rtl else disp_text

    def _measure_at_fs(fs_val: float):
        fs_q_loc = max(12, int(round(fs_val)))
        pil_2x_loc = _xp_get_pil_font(f_path, fs_q_loc * 2)
        ls_2x_loc = 0.0 if is_rtl else (fs_q_loc * 2.0 * ls_em)
        dummy_loc = Image.new("RGBA", (4, 4), (0, 0, 0, 0))
        dd_loc = ImageDraw.Draw(dummy_loc)
        if is_rtl or ls_2x_loc <= 0.2 or len(shaped) <= 1:
            kw_loc = {"direction": "rtl"} if (is_rtl and has_raqm) else {}
            try:
                bb_loc = dd_loc.textbbox((0, 0), shaped, font=pil_2x_loc, **kw_loc)
            except Exception:
                kw_loc = {}
                bb_loc = dd_loc.textbbox((0, 0), shaped, font=pil_2x_loc)
            tw_2x_loc = max(8.0, float(bb_loc[2] - bb_loc[0]))
            th_2x_loc = max(float(fs_q_loc * 2), float(bb_loc[3] - bb_loc[1]))
        else:
            kw_loc = {}
            tw_2x_loc = 0.0
            min_y_loc, max_y_loc = 0.0, float(fs_q_loc * 2)
            for ci_loc, ch_loc in enumerate(shaped):
                try:
                    adv_loc = float(pil_2x_loc.getlength(ch_loc))
                except Exception:
                    cbb_loc = dd_loc.textbbox((0, 0), ch_loc, font=pil_2x_loc)
                    adv_loc = float(cbb_loc[2] - cbb_loc[0])
                cbb_loc = dd_loc.textbbox((0, 0), ch_loc, font=pil_2x_loc)
                min_y_loc = min(min_y_loc, float(cbb_loc[1]))
                max_y_loc = max(max_y_loc, float(cbb_loc[3]))
                tw_2x_loc += adv_loc + (ls_2x_loc if ci_loc < len(shaped) - 1 else 0.0)
            tw_2x_loc = max(8.0, tw_2x_loc)
            th_2x_loc = max(float(fs_q_loc * 2), max_y_loc - min_y_loc)
        return fs_q_loc, pil_2x_loc, ls_2x_loc, kw_loc, tw_2x_loc, th_2x_loc

    fs_q, pil_2x, ls_2x, kw, tw_2x, th_2x = _measure_at_fs(base_fs)
    max_title_w = base_side * 1.08
    if (tw_2x * 0.5) > max_title_w:
        base_fs = max(12.0, base_fs * (max_title_w / (tw_2x * 0.5)))
        fs_q, pil_2x, ls_2x, kw, tw_2x, th_2x = _measure_at_fs(base_fs)

    tw_1x = tw_2x * 0.5
    pad_x = max(36, int(math.ceil(fs_q * 1.35)))
    pad_y = max(32, int(math.ceil(fs_q * 1.25)))
    w1 = int(math.ceil(tw_1x + pad_x * 2))
    h1 = int(math.ceil(max(fs_q * 1.5, th_2x * 0.52) + pad_y * 2))
    w2, h2 = w1 * 2, h1 * 2

    im2 = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    dr2 = ImageDraw.Draw(im2)
    fill_rgba = (tr, tg, tb, 255)

    if is_rtl or ls_2x <= 0.2 or len(shaped) <= 1:
        try:
            bb = dr2.textbbox((0, 0), shaped, font=pil_2x, **kw)
            bw, bh = bb[2] - bb[0], bb[3] - bb[1]
            tx = (w2 - bw) * 0.5 - bb[0]
            ty = (h2 - bh) * 0.5 - bb[1]
            dr2.text((tx, ty), shaped, font=pil_2x, fill=fill_rgba, **kw)
        except Exception:
            bb = dr2.textbbox((0, 0), shaped, font=pil_2x)
            bw, bh = bb[2] - bb[0], bb[3] - bb[1]
            dr2.text(((w2 - bw) * 0.5 - bb[0], (h2 - bh) * 0.5 - bb[1]), shaped, font=pil_2x, fill=fill_rgba)
    else:
        bb_full = dr2.textbbox((0, 0), shaped, font=pil_2x)
        bh_full = bb_full[3] - bb_full[1]
        base_y = (h2 - bh_full) * 0.5 - bb_full[1]
        x_cur = (w2 - tw_2x) * 0.5
        for ch in shaped:
            dr2.text((x_cur, base_y), ch, font=pil_2x, fill=fill_rgba)
            try:
                adv = float(pil_2x.getlength(ch))
            except Exception:
                cbb = dr2.textbbox((0, 0), ch, font=pil_2x)
                adv = float(cbb[2] - cbb[0])
            x_cur += adv + ls_2x

    crisp_2x = np.asarray(im2, dtype=np.float32) * np.float32(1.0 / 255.0)
    a_2x = np.ascontiguousarray(crisp_2x[:, :, 3])
    crisp_2x[:, :, :3] *= a_2x[:, :, None]

    # Build 3-Zone Studio Optical Halation Glow at 2x (matching Canvas2D 3-pass shadowBlur 1:1)
    def _blur_alpha(src_a: "np.ndarray", radius_px: float) -> "np.ndarray":
        sig = max(0.5, float(radius_px) * 0.5)
        if cv2_mod is not None:
            return cv2_mod.GaussianBlur(src_a, (0, 0), sigmaX=sig, sigmaY=sig)
        im_a = Image.fromarray(np.clip(src_a * 255.0, 0, 255).astype(np.uint8), mode="L")
        im_b = im_a.filter(ImageFilter.GaussianBlur(radius=sig))
        return np.asarray(im_b, dtype=np.float32) * np.float32(1.0 / 255.0)

    r_f = np.float32(tr / 255.0)
    g_f = np.float32(tg / 255.0)
    b_f = np.float32(tb / 255.0)
    core_r = np.float32(min(1.0, float(r_f) * 0.55 + 0.45))
    core_g = np.float32(min(1.0, float(g_f) * 0.55 + 0.45))
    core_b = np.float32(min(1.0, float(b_f) * 0.55 + 0.45))

    blur_a = _blur_alpha(a_2x, fs_q * 0.62 * 2.0)
    blur_b = _blur_alpha(a_2x, fs_q * 0.26 * 2.0)
    blur_c = _blur_alpha(a_2x, fs_q * 0.095 * 2.0)

    za_a = np.clip(blur_a * np.float32(0.52) + a_2x * np.float32(0.14), np.float32(0.0), np.float32(1.0))
    zb_a = np.clip(blur_b * np.float32(0.72) + a_2x * np.float32(0.22), np.float32(0.0), np.float32(1.0))
    zc_a = np.clip(blur_c * np.float32(0.88) + a_2x * np.float32(0.34), np.float32(0.0), np.float32(1.0))

    # Premultiplied overPM composition: Zone A -> Zone B -> Zone C
    glow_r = r_f * za_a
    glow_g = g_f * za_a
    glow_b = b_f * za_a
    glow_a = za_a

    glow_r = r_f * zb_a + glow_r * (np.float32(1.0) - zb_a)
    glow_g = g_f * zb_a + glow_g * (np.float32(1.0) - zb_a)
    glow_b = b_f * zb_a + glow_b * (np.float32(1.0) - zb_a)
    glow_a = zb_a + glow_a * (np.float32(1.0) - zb_a)

    glow_r = core_r * zc_a + glow_r * (np.float32(1.0) - zc_a)
    glow_g = core_g * zc_a + glow_g * (np.float32(1.0) - zc_a)
    glow_b = core_b * zc_a + glow_b * (np.float32(1.0) - zc_a)
    glow_a = zc_a + glow_a * (np.float32(1.0) - zc_a)

    glow_2x = np.empty((h2, w2, 4), dtype=np.float32)
    glow_2x[:, :, 0] = np.clip(glow_r, np.float32(0.0), np.float32(1.0))
    glow_2x[:, :, 1] = np.clip(glow_g, np.float32(0.0), np.float32(1.0))
    glow_2x[:, :, 2] = np.clip(glow_b, np.float32(0.0), np.float32(1.0))
    glow_2x[:, :, 3] = np.clip(glow_a, np.float32(0.0), np.float32(1.0))

    return {
        "crisp_2x": np.ascontiguousarray(crisp_2x),
        "glow_2x": np.ascontiguousarray(glow_2x),
        "w1": w1,
        "h1": h1,
    }


def _editorial_get_scaled_song_title(
    title_master: Optional[dict],
    cover_scale: float,
    title_scale_cache: dict,
    cache_lock: threading.Lock,
    cv2_mod=None,
) -> Optional[tuple["np.ndarray", "np.ndarray", int, int]]:
    """Returns (crisp_1x, glow_1x, dw, dh) scaled proportionally to cover_scale so the Song Title shrinks 1:1 with the Cover Art."""
    import numpy as np

    if title_master is None:
        return None
    sc_q = round(max(0.25, min(1.5, float(cover_scale))), 3)
    with cache_lock:
        hit = title_scale_cache.get(sc_q)
        if hit is not None:
            return hit

    dw = max(4, int(round(title_master["w1"] * sc_q)))
    dh = max(4, int(round(title_master["h1"] * sc_q)))
    c2 = title_master["crisp_2x"]
    g2 = title_master["glow_2x"]
    if cv2_mod is not None:
        c1 = np.ascontiguousarray(cv2_mod.resize(c2, (dw, dh), interpolation=cv2_mod.INTER_AREA))
        g1 = np.ascontiguousarray(cv2_mod.resize(g2, (dw, dh), interpolation=cv2_mod.INTER_AREA))
    else:
        from PIL import Image as _EdPilImg
        c_im = _EdPilImg.fromarray(np.clip(c2 * 255.0, 0, 255).astype(np.uint8), mode="RGBA").resize((dw, dh), _EdPilImg.Resampling.LANCZOS)
        g_im = _EdPilImg.fromarray(np.clip(g2 * 255.0, 0, 255).astype(np.uint8), mode="RGBA").resize((dw, dh), _EdPilImg.Resampling.LANCZOS)
        c1 = np.ascontiguousarray(np.asarray(c_im, dtype=np.float32) * np.float32(1.0 / 255.0))
        g1 = np.ascontiguousarray(np.asarray(g_im, dtype=np.float32) * np.float32(1.0 / 255.0))

    res = (c1, g1, dw, dh)
    with cache_lock:
        if len(title_scale_cache) > 96:
            title_scale_cache.clear()
        title_scale_cache[sc_q] = res
    return res


def _editorial_build_roll_layout(
    W: int,
    H: int,
    cues: list[dict],
    cfg: dict,
    latin_font_path: str,
    arabic_font_path: str,
    sprite_cache: dict,
    cache_lock: threading.Lock,
    cv2_mod=None,
) -> dict:
    """Computes wrapped visual rows inside the Left Half (0%..50%) with 8% safe horizontal padding and RTL BiDi order."""
    S = H / 1080.0
    fs = float(_xp_num(cfg.get("fontSize"), 44.0, 20.0, 96.0)) * S
    line_height = float(_xp_num(cfg.get("lineHeight"), 1.7, 1.15, 2.6))
    ls_em = float(_xp_num(cfg.get("latinLetterSpacingEm"), 0.12, 0.0, 0.5))
    lat_upper = _xp_bool(cfg.get("latinUppercase", True))

    half_w = W * 0.5
    col_w = half_w * 0.84
    col_cx = half_w * 0.5
    row_step = fs * line_height
    entry_gap = fs * 0.42

    roll_lines = []
    doc_y = 0.0
    for ci, cue in enumerate(cues):
        if str(cue.get("mode") or "roll").lower() == "interrupt":
            continue
        line_text = str(cue.get("text") or "")
        line_is_rtl = bool(_XP_HAS_ARABIC_CHARS_RX.search(line_text))
        words = cue.get("words") or _editorial_build_uniform_words(line_text, cue["start"], cue["end"])
        space_w = fs * (0.30 if line_is_rtl else (0.34 + ls_em * 0.5))

        rows = []
        cur_row = []
        cur_w = 0.0
        for w_obj in words:
            wt_raw = str(w_obj.get("text") or "").strip()
            if not wt_raw:
                continue
            w_has_ar = bool(_XP_HAS_ARABIC_CHARS_RX.search(wt_raw))
            w_has_lat = bool(re.search(r"[A-Za-z]", wt_raw))
            w_rtl = w_has_ar or (line_is_rtl and not w_has_lat)
            disp = wt_raw.upper() if ((not w_rtl) and lat_upper) else wt_raw
            w_cc = w_obj.get("char_colors")
            sp = _editorial_measure_and_rasterize_word(
                disp, w_rtl, fs, cfg, latin_font_path, arabic_font_path, sprite_cache, cache_lock, cv2_mod=cv2_mod, char_colors=w_cc
            )
            ww = float(sp["tw"])
            if cur_row and (cur_w + space_w + ww) > col_w:
                rows.append((cur_row, cur_w))
                cur_row = []
                cur_w = 0.0
            cur_row.append({
                "text": wt_raw,
                "disp": disp,
                "start": float(w_obj["start"]),
                "end": float(w_obj["end"]),
                "is_rtl": w_rtl,
                "width": ww,
                "sprite": sp,
                "char_colors": w_cc,
            })
            cur_w += (space_w if len(cur_row) > 1 else 0.0) + ww
        if cur_row:
            rows.append((cur_row, cur_w))

        laid_words = []
        line_top_y = doc_y
        for r_items, total_w in rows:
            if line_is_rtl:
                # Reorder RTL words right-to-left while preserving embedded LTR runs via _xp_reorder_row_bidi
                bidi_in = [(i, it["text"], it) for i, it in enumerate(r_items)]
                vis_order = [pair[0][2] for pair in _xp_reorder_row_bidi(bidi_in, True)]
            else:
                vis_order = r_items
            x_cur = col_cx - total_w * 0.5
            for it in vis_order:
                it_copy = dict(it)
                it_copy["x_center"] = x_cur + it["width"] * 0.5
                it_copy["doc_y"] = doc_y
                laid_words.append(it_copy)
                x_cur += it["width"] + space_w
            doc_y += row_step

        line_center_y = (line_top_y + (len(rows) - 1) * row_step * 0.5) if rows else doc_y
        roll_lines.append({
            "cue_idx": ci,
            "line_id": cue.get("line_id", ci + 1),
            "start": float(cue["start"]),
            "end": float(cue["end"]),
            "is_rtl": line_is_rtl,
            "center_y": line_center_y,
            "words": laid_words,
        })
        doc_y += entry_gap

    return {"roll_lines": roll_lines, "fs": fs, "col_w": col_w, "col_cx": col_cx, "half_w": int(round(half_w))}


def _editorial_build_scroll_table(roll_lines: list[dict], total_dur: float, cfg: dict) -> "np.ndarray":
    """
    Precomputes the exact deterministic critically-damped analytical spring scroll table at 60Hz
    across [0..total_dur], guaranteeing bit-exact frame continuity across parallel chunks & Multi-Colab cluster slices.
    """
    import numpy as np

    sim_fps = 60
    total_f = max(2, int(math.ceil(max(2.0, total_dur) * sim_fps)) + 4)
    tbl = np.zeros(total_f, dtype=np.float32)
    if not roll_lines:
        return tbl
    omega = max(2.0, float(_xp_num(cfg.get("scrollDamping"), 6.5, 2.0, 16.0)))
    dt = 1.0 / float(sim_fps)
    exp_f = math.exp(-omega * dt)
    cur_y = float(roll_lines[0]["center_y"])
    vel_y = 0.0

    for fi in range(total_f):
        ts = fi * dt
        tgt = float(roll_lines[0]["center_y"])
        for i, L in enumerate(roll_lines):
            if ts < L["start"]:
                if i == 0:
                    tgt = float(L["center_y"])
                else:
                    prev = roll_lines[i - 1]
                    gap = max(0.05, L["start"] - prev["end"])
                    u = _editorial_smoothstep(0.0, 1.0, (ts - prev["end"]) / gap)
                    tgt = float(prev["center_y"]) + (float(L["center_y"]) - float(prev["center_y"])) * u
                break
            if ts <= L["end"]:
                row_y = float(L["center_y"])
                for w in L["words"]:
                    if w["start"] <= ts <= w["end"]:
                        row_y = float(w["doc_y"])
                        break
                tgt = row_y
                break
            tgt = float(L["center_y"])
        dy = cur_y - tgt
        cur_y = tgt + (dy + (vel_y + omega * dy) * dt) * exp_f
        vel_y = (vel_y - omega * (vel_y + omega * dy) * dt) * exp_f
        tbl[fi] = cur_y
    return tbl


def _editorial_state_machine(t: float, cfg: dict) -> dict:
    """Computes exact Center Reveal & Split-Screen Shift cover coordinates + lyric fade alpha."""
    t0 = float(_xp_num(cfg.get("tIntroStart"), 0.0, 0.0, 30.0))
    rev_dur = max(0.15, float(_xp_num(cfg.get("revealDuration"), 1.2, 0.15, 5.0)))
    u_rev = max(0.0, min(1.0, (t - t0) / rev_dur))
    e_rev = _editorial_cubic_bezier(0.16, 1.0, 0.3, 1.0, u_rev)
    reveal_scale = 0.92 + (1.0 - 0.92) * e_rev
    cover_opacity = e_rev

    t_vocal = max(0.0, float(_xp_num(cfg.get("tVocalEntry"), 2.4, 0.0, 120.0)))
    req_shift = max(0.2, float(_xp_num(cfg.get("shiftDuration"), 0.8, 0.2, 3.0)))
    t_shift_start = max(t0, t_vocal - req_shift)
    eff_shift_dur = max(0.15, t_vocal - t_shift_start)

    if t_vocal <= t0 + 0.05:
        u_shift = 1.0
    elif t > t_shift_start:
        u_shift = max(0.0, min(1.0, (t - t_shift_start) / eff_shift_dur))
    else:
        u_shift = 0.0

    e_shift = _editorial_cubic_bezier(0.76, 0.0, 0.24, 1.0, u_shift)
    final_x = float(_xp_num(cfg.get("coverFinalX"), 0.74, 0.55, 0.88))
    final_scale = float(_xp_num(cfg.get("coverFinalScale"), 0.84, 0.50, 1.10))
    cover_x_norm = 0.50 + (final_x - 0.50) * e_shift
    cover_y_norm = 0.50
    shift_scale = 1.0 + (final_scale - 1.0) * e_shift
    cover_scale = reveal_scale * shift_scale
    lyric_alpha = 1.0 if t_vocal <= t0 + 0.05 else _editorial_smoothstep(0.50, 1.0, e_shift)

    return {
        "cover_x_norm": cover_x_norm,
        "cover_y_norm": cover_y_norm,
        "cover_scale": cover_scale,
        "cover_opacity": cover_opacity,
        "lyric_alpha": lyric_alpha,
        "is_steady": (u_rev >= 0.999 and u_shift >= 0.999),
    }


def _editorial_compute_smart_fade_durations(cues: list[dict], total_dur: float) -> tuple[float, float]:
    """
    Computes intelligent Fade In / Fade Out durations (~3.00s default, shortened automatically
    when opening words start early or have fast syllable/word density).
    Matches computeEditorialSmartFadeDurations() in the frontend 1:1.
    """
    fade_in_sec = 3.00
    fade_out_sec = 3.00
    dur = max(2.0, float(total_dur or 16.0))
    if cues:
        first_start = float(cues[0].get("start", 2.4))
        early_words = []
        early_dur_sum = 0.0
        for c in cues:
            for w in (c.get("words") or []):
                ws = float(w.get("start", 0.0))
                we = float(w.get("end", ws + 0.35))
                if ws < 5.0:
                    early_words.append(w)
                    early_dur_sum += max(0.05, we - ws)
        avg_dur = (early_dur_sum / len(early_words)) if early_words else 0.65
        early_span = (
            max(0.5, min(5.0, float(early_words[-1].get("end", 4.0))) - first_start)
            if len(early_words) >= 2
            else 3.0
        )
        words_per_sec = (len(early_words) / early_span) if len(early_words) >= 2 else 1.2
        is_fast = (avg_dur < 0.48) or (words_per_sec > 2.15) or (len(early_words) >= 6 and first_start < 1.8)

        if first_start < 2.2:
            fade_in_sec = max(0.85, min(3.00, first_start + (0.45 if is_fast else 0.85)))
        elif is_fast and first_start < 3.0:
            fade_in_sec = max(1.20, min(2.60, first_start + 0.35))
        else:
            fade_in_sec = 3.00

        last_end = float(cues[-1].get("end", dur - 1.0))
        tail_room = max(0.0, dur - last_end)
        if tail_room < 1.2 and dur < 10.0:
            fade_out_sec = max(1.50, min(3.00, dur * 0.32))
        else:
            fade_out_sec = min(3.00, max(1.60, dur * 0.35)) if dur < 8.5 else 3.00

    max_half = max(0.80, dur * 0.45)
    fade_in_sec = round(max(0.60, min(max_half, fade_in_sec)), 2)
    fade_out_sec = round(max(1.00, min(max_half, fade_out_sec)), 2)
    return fade_in_sec, fade_out_sec


def _editorial_compute_master_fade_state(t: float, total_dur: float, cfg: dict) -> dict:
    """
    Computes Master Fade In (black screen + blur-to-clear) and Master Fade Out
    (white screen + black 'Nordine GB' with 3-zone black glow that stays until video end).
    Matches computeEditorialMasterFadeState() in the frontend 1:1.
    """
    enabled = _xp_bool(cfg.get("fadeEnabled", True))
    if not enabled:
        return {
            "in_active": False,
            "in_black_alpha": 0.0,
            "in_blur_px": 0.0,
            "out_active": False,
            "out_white_alpha": 0.0,
            "out_sig_alpha": 0.0,
        }
    dur = max(1.0, float(total_dur or 16.0))
    in_sec = max(0.0, min(dur * 0.5, float(_xp_num(cfg.get("fadeInSec"), 3.0, 0.0, 12.0))))
    out_sec = max(0.0, min(dur * 0.5, float(_xp_num(cfg.get("fadeOutSec"), 3.0, 0.0, 12.0))))
    max_blur = max(0.0, float(_xp_num(cfg.get("fadeInBlurPx"), 32.0, 0.0, 80.0)))

    in_black_alpha = 0.0
    in_blur_px = 0.0
    in_active = False
    if in_sec > 0.01 and t < in_sec:
        u_in = max(0.0, min(1.0, t / in_sec))
        e_black = _editorial_cubic_bezier(0.22, 0.68, 0.35, 1.0, u_in)
        in_black_alpha = max(0.0, min(1.0, 1.0 - e_black))
        e_blur = u_in * u_in * (3.0 - 2.0 * u_in)
        in_blur_px = max_blur * ((1.0 - e_blur) ** 1.25)
        in_active = (in_black_alpha > 0.001 or in_blur_px > 0.15)

    out_white_alpha = 0.0
    out_sig_alpha = 0.0
    out_active = False
    out_start = max(0.0, dur - out_sec)
    if out_sec > 0.01 and t >= out_start:
        u_out = max(0.0, min(1.0, (t - out_start) / max(0.05, out_sec)))
        u_white = max(0.0, min(1.0, u_out / 0.60))
        out_white_alpha = u_white * u_white * (3.0 - 2.0 * u_white)
        u_sig = max(0.0, min(1.0, (u_out - 0.16) / (0.56 - 0.16)))
        out_sig_alpha = u_sig * u_sig * (3.0 - 2.0 * u_sig)
        out_active = (out_white_alpha > 0.001 or out_sig_alpha > 0.001)

    return {
        "in_active": in_active,
        "in_black_alpha": float(in_black_alpha),
        "in_blur_px": float(in_blur_px),
        "out_active": out_active,
        "out_white_alpha": float(out_white_alpha),
        "out_sig_alpha": float(out_sig_alpha),
    }


def _editorial_build_outro_signature_master(
    W: int,
    H: int,
    cfg: dict,
    latin_font_path: str,
    cv2_mod=None,
) -> dict:
    """
    Pre-renders the centered 'Nordine GB' outro signature at 2x supersampling with pure black (#000000)
    glyphs and a 3-zone black optical glow, downsampled to 1x for fast per-frame compositing over the white fade-out screen.
    """
    from PIL import Image, ImageDraw, ImageFilter
    import numpy as np

    sig_text = str(cfg.get("fadeOutSignature") or "Nordine GB").strip() or "Nordine GB"
    S = H / 1080.0
    fs_1x = max(18, int(round(float(_xp_num(cfg.get("fontSize"), 44.0, 20.0, 96.0)) * S * 1.12)))
    fs_2x = fs_1x * 2
    ls_2x = fs_2x * 0.16
    pil_2x = _xp_get_pil_font(latin_font_path, fs_2x)

    dummy = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dummy)
    tw_2x = 0.0
    min_y, max_y = 0.0, float(fs_2x)
    for ci, ch in enumerate(sig_text):
        try:
            adv = float(pil_2x.getlength(ch))
        except Exception:
            cbb = dd.textbbox((0, 0), ch, font=pil_2x)
            adv = float(cbb[2] - cbb[0])
        cbb = dd.textbbox((0, 0), ch, font=pil_2x)
        min_y = min(min_y, float(cbb[1]))
        max_y = max(max_y, float(cbb[3]))
        tw_2x += adv + (ls_2x if ci < len(sig_text) - 1 else 0.0)
    tw_2x = max(16.0, tw_2x)
    th_2x = max(float(fs_2x), max_y - min_y)

    tw_1x = tw_2x * 0.5
    pad_x = max(48, int(math.ceil(fs_1x * 1.6)))
    pad_y = max(44, int(math.ceil(fs_1x * 1.5)))
    w1 = min(W, int(math.ceil(tw_1x + pad_x * 2)))
    h1 = min(H, int(math.ceil(max(fs_1x * 1.8, th_2x * 0.55) + pad_y * 2)))
    w2, h2 = w1 * 2, h1 * 2

    im2 = Image.new("L", (w2, h2), 0)
    dr2 = ImageDraw.Draw(im2)
    bb_full = dr2.textbbox((0, 0), sig_text, font=pil_2x)
    bh_full = bb_full[3] - bb_full[1]
    base_y = (h2 - bh_full) * 0.5 - bb_full[1]
    x_cur = (w2 - tw_2x) * 0.5
    for ch in sig_text:
        dr2.text((x_cur, base_y), ch, font=pil_2x, fill=255)
        try:
            adv = float(pil_2x.getlength(ch))
        except Exception:
            cbb = dr2.textbbox((0, 0), ch, font=pil_2x)
            adv = float(cbb[2] - cbb[0])
        x_cur += adv + ls_2x

    a_2x = np.asarray(im2, dtype=np.float32) * np.float32(1.0 / 255.0)

    def _blur_mask(src_a: "np.ndarray", radius_px: float) -> "np.ndarray":
        sig = max(0.5, float(radius_px) * 0.5)
        if cv2_mod is not None:
            return cv2_mod.GaussianBlur(src_a, (0, 0), sigmaX=sig, sigmaY=sig)
        im_a = Image.fromarray(np.clip(src_a * 255.0, 0, 255).astype(np.uint8), mode="L")
        im_b = im_a.filter(ImageFilter.GaussianBlur(radius=sig))
        return np.asarray(im_b, dtype=np.float32) * np.float32(1.0 / 255.0)

    # 3-zone black optical glow matching getEditorialOutroSignatureSprites()
    blur_a = _blur_mask(a_2x, fs_2x * 0.72)
    blur_b = _blur_mask(a_2x, fs_2x * 0.32)
    blur_c = _blur_mask(a_2x, fs_2x * 0.12)

    za = np.clip(blur_a * np.float32(0.55), np.float32(0.0), np.float32(1.0))
    zb = np.clip(blur_b * np.float32(0.78), np.float32(0.0), np.float32(1.0))
    zc = np.clip(blur_c * np.float32(0.94), np.float32(0.0), np.float32(1.0))

    # Source-over accumulation of the 3 black glow zones + crisp black glyph core
    comb_2x = za
    comb_2x = zb + comb_2x * (np.float32(1.0) - zb)
    comb_2x = zc + comb_2x * (np.float32(1.0) - zc)
    comb_2x = a_2x + comb_2x * (np.float32(1.0) - a_2x)
    comb_2x = np.clip(comb_2x, np.float32(0.0), np.float32(1.0))

    if cv2_mod is not None:
        mask_1x = np.ascontiguousarray(cv2_mod.resize(comb_2x, (w1, h1), interpolation=cv2_mod.INTER_AREA))
    else:
        im_c = Image.fromarray(np.clip(comb_2x * 255.0, 0, 255).astype(np.uint8), mode="L").resize((w1, h1), Image.Resampling.LANCZOS)
        mask_1x = np.ascontiguousarray(np.asarray(im_c, dtype=np.float32) * np.float32(1.0 / 255.0))

    x0 = max(0, (W - w1) // 2)
    y0 = max(0, (H - h1) // 2)
    x1 = min(W, x0 + w1)
    y1 = min(H, y0 + h1)
    mask_crop = np.ascontiguousarray(mask_1x[: (y1 - y0), : (x1 - x0), None])
    return {
        "mask_3d": mask_crop,
        "x0": x0,
        "y0": y0,
        "x1": x1,
        "y1": y1,
    }


def _editorial_apply_fade_in_blur(
    frame_rgb_f32: "np.ndarray",
    blur_px: float,
    cv2_mod=None,
) -> "np.ndarray":
    """Applies edge-replicated Gaussian blur to the full composited scene during Master Fade In (blur -> clear)."""
    import numpy as np

    if blur_px <= 0.20:
        return frame_rgb_f32
    H, W = frame_rgb_f32.shape[:2]
    if cv2_mod is not None:
        ds = 4 if blur_px >= 12.0 else (2 if blur_px >= 4.0 else 1)
        if ds > 1:
            sw, sh = max(32, W // ds), max(18, H // ds)
            sm = cv2_mod.resize(frame_rgb_f32, (sw, sh), interpolation=cv2_mod.INTER_AREA)
            sig = max(0.35, float(blur_px) / float(ds))
            sm = cv2_mod.GaussianBlur(sm, (0, 0), sigmaX=sig, sigmaY=sig, borderType=cv2_mod.BORDER_REPLICATE)
            return cv2_mod.resize(sm, (W, H), interpolation=cv2_mod.INTER_LINEAR)
        return cv2_mod.GaussianBlur(frame_rgb_f32, (0, 0), sigmaX=float(blur_px), sigmaY=float(blur_px), borderType=cv2_mod.BORDER_REPLICATE)
    from PIL import Image, ImageFilter
    u8 = np.clip(frame_rgb_f32, 0.0, 255.0).astype(np.uint8)
    im = Image.fromarray(u8, mode="RGB").filter(ImageFilter.GaussianBlur(radius=float(blur_px)))
    return np.asarray(im, dtype=np.float32)


def _editorial_build_post_fx_tables(W: int, H: int, vignette_strength: float) -> tuple["np.ndarray", "np.ndarray"]:
    """Precomputes the radial Optical Vignette map and deterministic 35mm monochromatic luma film grain master sheet."""
    import numpy as np

    # Optical Vignette: 12% corner darkening matching ED_POST_GL shader 1:1
    vx = np.linspace(-1.0, 1.0, W, dtype=np.float32)
    vy = np.linspace(-1.0, 1.0, H, dtype=np.float32)
    xg, yg = np.meshgrid(vx, vy)
    dist = np.hypot(xg, yg) / np.float32(1.41421356)
    ts = np.clip((dist - np.float32(0.35)) / np.float32(0.65), np.float32(0.0), np.float32(1.0))
    sm = ts * ts * (np.float32(3.0) - np.float32(2.0) * ts)
    vig = (np.float32(1.0) - np.float32(vignette_strength) * np.power(sm, np.float32(1.4)))[:, :, None]

    # Monochromatic luma-only 35mm silver-halide grain sheet with triangular distribution centered at 0.5
    rng = np.random.default_rng(2025035)
    gh, gw = H + 512, W + 512
    u1 = rng.random((gh, gw), dtype=np.float32)
    u2 = rng.random((gh, gw), dtype=np.float32)
    grain_sheet = np.clip(np.float32(0.5) + (u1 - u2) * np.float32(0.5), np.float32(0.0), np.float32(1.0))
    return vig, grain_sheet


def _editorial_apply_post_fx_cpu(
    frame_rgb_f32: "np.ndarray",
    t_sec: float,
    cfg: dict,
    vig_map: "np.ndarray",
    grain_sheet: "np.ndarray",
    cv2_mod=None,
    fade_st: Optional[dict] = None,
    outro_sig_master: Optional[dict] = None,
) -> "np.ndarray":
    """Applies Halation/Bloom (>0.85 @ 0.10), 24fps Monochromatic 35mm Film Grain (Overlay/Soft Light), 12% Vignette, and Master Fade In/Out on CPU."""
    import numpy as np

    H, W = frame_rgb_f32.shape[:2]
    col = frame_rgb_f32 * np.float32(1.0 / 255.0)

    bloom_int = float(_xp_num(cfg.get("bloomIntensity"), 0.10, 0.0, 0.6))
    bloom_thr = float(_xp_num(cfg.get("bloomThreshold"), 0.85, 0.5, 0.99))
    if bloom_int > 0.001:
        luma = col[:, :, 0] * np.float32(0.2126) + col[:, :, 1] * np.float32(0.7152) + col[:, :, 2] * np.float32(0.0722)
        factor = np.maximum(np.float32(0.0), luma - np.float32(bloom_thr)) / np.float32(max(0.001, 1.0 - bloom_thr))
        bright = col * factor[:, :, None]
        bw, bh = max(64, W // 4), max(36, H // 4)
        if cv2_mod is not None:
            b_sm = cv2_mod.resize(bright, (bw, bh), interpolation=cv2_mod.INTER_AREA)
            b_sm = cv2_mod.GaussianBlur(b_sm, (0, 0), sigmaX=max(2.0, 5.5 * (H / 1080.0)))
            bloom_up = cv2_mod.resize(b_sm, (W, H), interpolation=cv2_mod.INTER_LINEAR)
        else:
            from PIL import Image, ImageFilter
            b_u8 = np.clip(bright * 255.0, 0, 255).astype(np.uint8)
            bi = Image.fromarray(b_u8, mode="RGB").resize((bw, bh), Image.Resampling.BILINEAR)
            bi = bi.filter(ImageFilter.GaussianBlur(radius=max(2.0, 5.5 * (H / 1080.0)))).resize((W, H), Image.Resampling.BILINEAR)
            bloom_up = np.asarray(bi, dtype=np.float32) * np.float32(1.0 / 255.0)
        col = np.clip(col + bloom_up * np.float32(bloom_int * 2.2), np.float32(0.0), np.float32(1.0))

    grain_op = float(_xp_num(cfg.get("grainOpacity"), 0.045, 0.0, 0.20))
    if grain_op > 0.0005:
        grain_fps = max(1, int(round(_xp_num(cfg.get("grainFps"), 24.0, 12.0, 60.0))))
        g_step = int(math.floor(max(0.0, t_sec) * grain_fps))
        ox = (g_step * 97 + 13) % 512
        oy = (g_step * 53 + 29) % 512
        g = grain_sheet[oy:oy + H, ox:ox + W, None]
        g_mode = str(cfg.get("grainBlendMode") or "overlay").strip().lower()
        if g_mode == "soft_light":
            blended = (np.float32(1.0) - np.float32(2.0) * g) * col * col + np.float32(2.0) * g * col
        else:
            blended = np.where(col < np.float32(0.5), np.float32(2.0) * col * g, np.float32(1.0) - np.float32(2.0) * (np.float32(1.0) - col) * (np.float32(1.0) - g))
        luma_delta = (g - np.float32(0.5)) * np.float32(0.36)
        grain_out = blended * np.float32(0.65) + np.clip(col + luma_delta, np.float32(0.0), np.float32(1.0)) * np.float32(0.35)
        col = col * np.float32(1.0 - grain_op) + grain_out * np.float32(grain_op)

    vig_str = float(_xp_num(cfg.get("vignetteStrength"), 0.12, 0.0, 0.55))
    if vig_str > 0.001:
        col *= vig_map

    if fade_st is not None:
        in_blk = float(fade_st.get("in_black_alpha", 0.0))
        if in_blk > 0.0005:
            col *= np.float32(max(0.0, 1.0 - in_blk))
        out_wht = float(fade_st.get("out_white_alpha", 0.0))
        if out_wht > 0.0005:
            w_f = np.float32(min(1.0, out_wht))
            col = col * (np.float32(1.0) - w_f) + w_f
        out_sig = float(fade_st.get("out_sig_alpha", 0.0))
        if out_sig > 0.0005 and outro_sig_master is not None:
            sx0, sy0 = outro_sig_master["x0"], outro_sig_master["y0"]
            sx1, sy1 = outro_sig_master["x1"], outro_sig_master["y1"]
            col[sy0:sy1, sx0:sx1, :] *= (np.float32(1.0) - outro_sig_master["mask_3d"] * np.float32(min(1.0, out_sig)))

    return np.clip(col * np.float32(255.0) + np.float32(0.5), np.float32(0.0), np.float32(255.0)).astype(np.uint8)


def _editorial_style_hash01(seed: int) -> float:
    """Exact 32-bit deterministic hash matching browser _edStyleHash01()."""
    x = (((int(seed) & 0xFFFFFFFF) ^ 0x9E3779B9) * 0x85EBCA6B) & 0xFFFFFFFF
    x = ((x ^ (x >> 13)) * 0xC2B2AE35) & 0xFFFFFFFF
    x = (x ^ (x >> 16)) & 0xFFFFFFFF
    return x / 4294967296.0


def _editorial_resolve_style_fonts(cfg: dict) -> dict:
    """Resolves local/uploaded TTF font files for all Full-Frame Cinematic Style Modes (Modes 5–18)."""
    lat_fb, ar_fb = _editorial_resolve_font_pair(cfg)
    search_roots = [
        PROJECT_ROOT / "editorial_assets" / "fonts",
        WORK / "editorial_assets" / "fonts",
        WORK / "fonts",
        UPLOADS,
        WORK / "uploads",
        WORK / "drive_vault" / "fonts",
        Path("/usr/local/share/fonts/ass_studio"),
    ]
    if "FONTS_DIR" in globals() and FONTS_DIR is not None:
        search_roots.append(Path(FONTS_DIR))
    _dv_env = (os.environ.get("ASS_DRIVE_VAULT_DIR") or os.environ.get("ASS_DRIVE_VAULT") or "").strip()
    if _dv_env:
        search_roots.append(Path(_dv_env) / "fonts")
    if IS_COLAB or Path("/content").is_dir():
        for _cp in (
            Path("/content/ASS_Studio/editorial_assets/fonts"),
            Path("/content/ASS_Studio/uploads"),
            Path("/content/ASS_Studio/fonts"),
            Path("/content/ASS_Studio/drive_vault/fonts"),
            Path("/content/drive/MyDrive/ASS_Studio/editorial_assets/fonts"),
            Path("/content/drive/MyDrive/ASS_Studio/drive_vault/fonts"),
            Path("/content/drive/MyDrive/ASS_Studio/fonts"),
        ):
            search_roots.append(_cp)
    try:
        script_fonts = Path(__file__).resolve().parent / "editorial_assets" / "fonts"
        if script_fonts not in search_roots:
            search_roots.insert(0, script_fonts)
    except Exception:
        pass

    def _find_font(cfg_key: str, filename: str, fallback: str) -> str:
        pref = str(cfg.get(cfg_key) or "").strip()
        cands = []
        if pref:
            cands.append(Path(pref))
            p_bn = Path(pref).name
            for r in search_roots:
                cands.append(r / p_bn)
            try:
                rf = resolve_file(pref)
                if rf:
                    cands.append(Path(rf))
            except Exception:
                pass
        for r in search_roots:
            cands.append(r / filename)
        for c in cands:
            try:
                if c.is_file():
                    return str(c.resolve())
            except Exception:
                continue
        return fallback

    return {
        "road_rage": _find_font("styleFontRoadRage", "RoadRage-Regular.ttf", lat_fb),
        "bebas_neue": _find_font("styleFontBebasNeue", "BebasNeue-Regular.ttf", lat_fb),
        "dawning": _find_font("styleFontDawning", "DawningofaNewDay.ttf", lat_fb),
        "aref_ruqaa": _find_font("styleFontArefRuqaa", "ArefRuqaa-Regular.ttf", ar_fb),
        "reenie_beanie": _find_font("styleFontReenieBeanie", "ReenieBeanie-Regular.ttf", lat_fb),
        "waiting_sunrise": _find_font("styleFontWaitingSunrise", "WaitingfortheSunrise.ttf", lat_fb),
        "comic_bold": _find_font("styleFontComicBold", "ComicNeue-Bold.ttf", lat_fb),
        "ultra_cond_black": _find_font("styleFontUltraCondBlack", "NotoSansDisplay-ExtraCondensedBlack.ttf", lat_fb),
        "wide_heavy": _find_font("styleFontWideHeavy", "NotoSansDisplay-ExtraBold.ttf", lat_fb),
        "condensed_bold": _find_font("styleFontCondensedBold", "NotoSans-CondensedBold.ttf", lat_fb),
        "noto_serif_bold": _find_font("styleFontNotoSerifBold", "NotoSerif-Bold.ttf", lat_fb),
        "tech_mono": _find_font("styleFontTechMono", "Hack-Bold.ttf", lat_fb),
        "geo_monoline": _find_font("styleFontGeoMonoline", "Quicksand-Medium.ttf", lat_fb),
        "art_deco_geo": _find_font("styleFontArtDecoGeo", "Quicksand-Light.ttf", lat_fb),
        "quicksand_bold": _find_font("styleFontQuicksandBold", "Quicksand-Bold.ttf", lat_fb),
        "arabic_cond_bold": _find_font("styleFontArabicCondBold", "NotoSansArabic-CondensedBold.ttf", ar_fb),
        "arabic_heavy": _find_font("styleFontArabicHeavy", "NotoSansArabic-ExtraBold.ttf", ar_fb),
    }


def _editorial_style_split_words_balanced(words: list, target_lines: int) -> list:
    n = len(words)
    k = max(1, min(n, int(target_lines)))
    if k == 1:
        return [list(words)]
    weights = [max(2, len(str(w.get("text") or "").strip())) + 1 for w in words]
    out = []
    idx = 0
    for li in range(k):
        rem_lines = k - li
        if rem_lines == 1:
            out.append(list(words[idx:]))
            break
        rem_weight = sum(weights[idx:])
        ideal = rem_weight / float(rem_lines)
        best_end = idx + 1
        best_err = float("inf")
        acc = 0
        max_end = n - (rem_lines - 1)
        for j in range(idx, max_end):
            acc += weights[j]
            err = abs(acc - ideal)
            if err < best_err:
                best_err = err
                best_end = j + 1
        out.append(list(words[idx:best_end]))
        idx = best_end
    return [g for g in out if g]


def _editorial_style_compute_intro_window(cfg: dict, cues: list[dict]) -> Optional[dict]:
    raw_title = str(cfg.get("songTitle") or "").strip()
    if not raw_title:
        return None
    t_start = max(0.0, float(_xp_num(cfg.get("tIntroStart"), 0.0, 0.0, 30.0)))
    if cues:
        first_cue_start = max(0.0, float(cues[0]["start"]))
        # Never overlap the opening title onto active lyrics
        t_end = min(t_start + 3.4, first_cue_start - 0.14)
    else:
        t_end = t_start + 3.0
    if t_end <= t_start + 0.45:
        return None
    return {"title": raw_title, "start": t_start, "end": t_end}


def _editorial_aspect_fill_rgb(rgb: "np.ndarray", dst_w: int, dst_h: int, cv2_mod=None) -> "np.ndarray":
    from PIL import Image
    import numpy as np

    sh, sw = rgb.shape[:2]
    if sw <= 0 or sh <= 0 or dst_w <= 0 or dst_h <= 0:
        return np.zeros((max(1, dst_h), max(1, dst_w), 3), dtype=np.uint8)
    src_aspect = sw / float(sh)
    dst_aspect = dst_w / float(dst_h)
    if src_aspect > dst_aspect:
        cw = max(1, int(round(sh * dst_aspect)))
        x0 = max(0, (sw - cw) // 2)
        cropped = rgb[:, x0:x0 + cw]
    else:
        ch = max(1, int(round(sw / dst_aspect)))
        y0 = max(0, (sh - ch) // 2)
        cropped = rgb[y0:y0 + ch, :]
    if cropped.shape[1] == dst_w and cropped.shape[0] == dst_h:
        return np.ascontiguousarray(cropped)
    if cv2_mod is not None:
        interp = cv2_mod.INTER_AREA if (dst_w < cropped.shape[1] and dst_h < cropped.shape[0]) else cv2_mod.INTER_LANCZOS4
        return np.ascontiguousarray(cv2_mod.resize(cropped, (dst_w, dst_h), interpolation=interp))
    im = Image.fromarray(cropped, mode="RGB").resize((dst_w, dst_h), Image.Resampling.LANCZOS)
    return np.ascontiguousarray(np.asarray(im, dtype=np.uint8))


def _editorial_style_build_scrim_and_fallback(dst_w: int, dst_h: int, style_kind: str):
    """Precomputes vectorized dark cinematic scrim (mult, add) and moody gradient fallback matching JS edDrawStyleFullBackground."""
    import numpy as np

    yy, xx = np.mgrid[0:dst_h, 0:dst_w].astype(np.float32)
    cx = dst_w * 0.5
    vy = (yy / max(1.0, float(dst_h - 1)))[:, :, None]

    def _uniform_scrim_and_vgrad(flat_a_val: float, flat_rgb_tup: tuple, top_rgb: tuple, bot_rgb: tuple, mid_rgb: Optional[tuple] = None):
        fa = np.float32(flat_a_val)
        frgb = np.array(flat_rgb_tup, dtype=np.float32)
        m3 = np.full((dst_h, dst_w, 1), np.float32(1.0 - fa), dtype=np.float32)
        a3 = np.broadcast_to((frgb * fa)[None, None, :], (dst_h, dst_w, 3)).copy()
        c_top = np.array(top_rgb, dtype=np.float32)[None, None, :]
        c_bot = np.array(bot_rgb, dtype=np.float32)[None, None, :]
        if mid_rgb is None:
            fb = (c_top * (np.float32(1.0) - vy) + c_bot * vy).astype(np.float32)
        else:
            c_mid = np.array(mid_rgb, dtype=np.float32)[None, None, :]
            u1 = np.clip(vy * np.float32(2.0), 0.0, 1.0)
            u2 = np.clip((vy - np.float32(0.5)) * np.float32(2.0), 0.0, 1.0)
            fb = np.where(vy < np.float32(0.5), c_top * (1.0 - u1) + c_mid * u1, c_mid * (1.0 - u2) + c_bot * u2).astype(np.float32)
        return m3, a3, fb

    if style_kind == "ethereal":
        flat_a = np.float32(0.44)
        flat_rgb = np.array([3.0, 4.0, 8.0], dtype=np.float32)
        dist = np.hypot(xx - cx, yy - dst_h * 0.5)
        r0, r1 = dst_h * 0.22, max(1.0, dst_w * 0.72)
        u_vg = np.clip((dist - r0) / max(1.0, r1 - r0), 0.0, 1.0)
        vg_a = np.float32(0.04) + (np.float32(0.46) - np.float32(0.04)) * u_vg
        keep_vg = (np.float32(1.0) - vg_a)[:, :, None]
        mult_3d = (np.float32(1.0) - flat_a) * keep_vg
        add_3d = (flat_rgb[None, None, :] * flat_a) * keep_vg

        f_dist = np.hypot(xx - cx, yy - dst_h * 0.44)
        fr0, fr1 = dst_h * 0.06, max(1.0, max(dst_w, dst_h) * 0.78)
        fu = np.clip((f_dist - fr0) / max(1.0, fr1 - fr0), 0.0, 1.0)
        c0 = np.array([20.0, 24.0, 36.0], dtype=np.float32)
        c1 = np.array([9.0, 11.0, 18.0], dtype=np.float32)
        c2 = np.array([2.0, 3.0, 5.0], dtype=np.float32)
        t1 = np.clip(fu / np.float32(0.55), 0.0, 1.0)[:, :, None]
        t2 = np.clip((fu - np.float32(0.55)) / np.float32(0.45), 0.0, 1.0)[:, :, None]
        fallback_f32 = np.where(
            (fu < np.float32(0.55))[:, :, None],
            c0[None, None, :] * (np.float32(1.0) - t1) + c1[None, None, :] * t1,
            c1[None, None, :] * (np.float32(1.0) - t2) + c2[None, None, :] * t2,
        ).astype(np.float32)
        return mult_3d.astype(np.float32), add_3d.astype(np.float32), fallback_f32
    elif style_kind == "whip":
        flat_a = np.float32(0.28)
        flat_rgb = np.array([7.0, 9.0, 14.0], dtype=np.float32)
        dist = np.hypot(xx - cx, yy - dst_h * 0.5)
        u_vg = np.clip((dist - dst_h * 0.26) / max(1.0, dst_w * 0.76 - dst_h * 0.26), 0.0, 1.0)
        keep_vg = (np.float32(1.0) - (np.float32(0.02) + np.float32(0.28) * u_vg))[:, :, None]
        mult_3d = ((np.float32(1.0) - flat_a) * keep_vg).astype(np.float32)
        add_3d = ((flat_rgb[None, None, :] * flat_a) * keep_vg).astype(np.float32)
        fu = np.clip((np.hypot(xx - cx, yy - dst_h * 0.46) - dst_h * 0.08) / max(1.0, max(dst_w, dst_h) * 0.80 - dst_h * 0.08), 0.0, 1.0)
        c0 = np.array([28.0, 32.0, 41.0], dtype=np.float32)[None, None, :]
        c1 = np.array([16.0, 19.0, 26.0], dtype=np.float32)[None, None, :]
        c2 = np.array([7.0, 9.0, 13.0], dtype=np.float32)[None, None, :]
        t1 = np.clip(fu / np.float32(0.58), 0.0, 1.0)[:, :, None]
        t2 = np.clip((fu - np.float32(0.58)) / np.float32(0.42), 0.0, 1.0)[:, :, None]
        fb = np.where((fu < np.float32(0.58))[:, :, None], c0 * (1.0 - t1) + c1 * t1, c1 * (1.0 - t2) + c2 * t2).astype(np.float32)
        return mult_3d, add_3d, fb
    elif style_kind == "crayon":
        return _uniform_scrim_and_vgrad(0.56, (19.0, 32.0, 39.0), (19.0, 32.0, 39.0), (19.0, 32.0, 39.0))
    elif style_kind == "kinescope":
        fu = np.clip((np.hypot(xx - cx, yy - dst_h * 0.46) - dst_h * 0.06) / max(1.0, max(dst_w, dst_h) * 0.74 - dst_h * 0.06), 0.0, 1.0)
        c0 = np.array([46.0, 46.0, 46.0], dtype=np.float32)[None, None, :]
        c1 = np.array([25.0, 25.0, 25.0], dtype=np.float32)[None, None, :]
        c2 = np.array([11.0, 11.0, 11.0], dtype=np.float32)[None, None, :]
        t1 = np.clip(fu / np.float32(0.60), 0.0, 1.0)[:, :, None]
        t2 = np.clip((fu - np.float32(0.60)) / np.float32(0.40), 0.0, 1.0)[:, :, None]
        fb = np.where((fu < np.float32(0.60))[:, :, None], c0 * (1.0 - t1) + c1 * t1, c1 * (1.0 - t2) + c2 * t2).astype(np.float32)
        m3, a3, _ = _uniform_scrim_and_vgrad(0.22, (12.0, 12.0, 12.0), (12.0, 12.0, 12.0), (12.0, 12.0, 12.0))
        return m3, a3, fb
    elif style_kind == "chrome80":
        return _uniform_scrim_and_vgrad(0.38, (10.0, 8.0, 26.0), (6.0, 5.0, 18.0), (8.0, 5.0, 20.0), (34.0, 14.0, 72.0))
    elif style_kind == "holo3d":
        return _uniform_scrim_and_vgrad(0.56, (11.0, 12.0, 16.0), (11.0, 12.0, 16.0), (11.0, 12.0, 16.0), (20.0, 21.0, 28.0))
    elif style_kind == "botanical":
        return _uniform_scrim_and_vgrad(0.55, (192.0, 68.0, 47.0), (180.0, 52.0, 38.0), (206.0, 86.0, 57.0))
    elif style_kind == "noir_rays":
        return _uniform_scrim_and_vgrad(0.44, (8.0, 15.0, 17.0), (16.0, 28.0, 31.0), (7.0, 13.0, 15.0))
    elif style_kind == "void_shatter":
        return _uniform_scrim_and_vgrad(0.76, (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 0.0))
    elif style_kind == "nebula_pts":
        f_dist = np.hypot(xx - cx, yy - dst_h * 0.5)
        fu = np.clip(f_dist / max(1.0, max(dst_w, dst_h) * 0.72), 0.0, 1.0)[:, :, None]
        c0 = np.array([12.0, 20.0, 69.0], dtype=np.float32)[None, None, :]
        c1 = np.array([5.0, 7.0, 27.0], dtype=np.float32)[None, None, :]
        c2 = np.array([2.0, 2.0, 8.0], dtype=np.float32)[None, None, :]
        u1 = np.clip(fu / np.float32(0.58), 0.0, 1.0)
        u2 = np.clip((fu - np.float32(0.58)) / np.float32(0.42), 0.0, 1.0)
        fb = np.where(fu < np.float32(0.58), c0 * (1.0 - u1) + c1 * u1, c1 * (1.0 - u2) + c2 * u2).astype(np.float32)
        m3, a3, _ = _uniform_scrim_and_vgrad(0.60, (2.0, 2.0, 8.0), (2.0, 2.0, 8.0), (2.0, 2.0, 8.0))
        return m3, a3, fb
    elif style_kind == "cli_lowpoly":
        return _uniform_scrim_and_vgrad(0.32, (12.0, 14.0, 28.0), (8.0, 17.0, 26.0), (8.0, 17.0, 26.0))
    elif style_kind == "chalk_tunnel":
        return _uniform_scrim_and_vgrad(0.66, (23.0, 23.0, 26.0), (23.0, 23.0, 26.0), (23.0, 23.0, 26.0))
    elif style_kind == "alien_crt":
        return _uniform_scrim_and_vgrad(0.56, (12.0, 26.0, 108.0), (4.0, 10.0, 43.0), (22.0, 47.0, 181.0), (11.0, 26.0, 110.0))
    else:
        flat_a = np.float32(0.42)
        flat_rgb = np.array([4.0, 4.0, 7.0], dtype=np.float32)
        mult_3d = np.full((dst_h, dst_w, 1), np.float32(1.0 - flat_a), dtype=np.float32)
        add_3d = np.broadcast_to((flat_rgb * flat_a)[None, None, :], (dst_h, dst_w, 3)).copy()
        fallback_f32 = np.broadcast_to(
            np.array([11.0, 10.0, 13.0], dtype=np.float32)[None, None, :], (dst_h, dst_w, 3)
        ).copy()
        return mult_3d, add_3d, fallback_f32


def _editorial_style_grade_bg_rgb_f32(rgb_u8: "np.ndarray", style_kind: str, S: float, cv2_mod=None) -> "np.ndarray":
    """Applies mode-specific optical media grading (grayscale, contrast, saturation, brightness, defocus blur) matching JS edDrawStyleFullBackground."""
    import numpy as np

    arr = rgb_u8.astype(np.float32)
    params = {
        "kinescope": (1.00, 1.12, 1.00, 0.92, 0.0),
        "chrome80": (0.00, 1.08, 1.16, 1.00, 0.0),
        "holo3d": (0.00, 1.20, 0.82, 0.66, 0.0),
        "botanical": (0.00, 1.08, 1.32, 0.84, 0.0),
        "noir_rays": (0.00, 1.14, 0.68, 0.58, 7.5 * S),
        "void_shatter": (1.00, 1.38, 0.00, 0.32, 0.0),
        "nebula_pts": (0.00, 1.16, 1.28, 0.46, 4.5 * S),
        "cli_lowpoly": (0.00, 1.08, 1.18, 0.76, 0.0),
        "chalk_tunnel": (0.65, 1.12, 1.00, 0.50, 0.0),
        "alien_crt": (0.00, 1.18, 1.25, 0.54, 0.0),
    }.get(style_kind)
    if params is None:
        return arr
    gray_mix, ctr, sat, brt, blur_px = params
    if gray_mix > 0.001 or abs(sat - 1.0) > 0.005:
        lum = (arr[:, :, 0] * np.float32(0.299) + arr[:, :, 1] * np.float32(0.587) + arr[:, :, 2] * np.float32(0.114))[:, :, None]
        eff_sat = (1.0 - gray_mix) * sat
        arr = lum + (arr - lum) * np.float32(eff_sat)
    if style_kind == "botanical":
        # Warm sepia shift matching sepia(0.42)
        arr[:, :, 0] *= np.float32(1.10)
        arr[:, :, 2] *= np.float32(0.84)
    if abs(ctr - 1.0) > 0.005:
        arr = (arr - np.float32(128.0)) * np.float32(ctr) + np.float32(128.0)
    if abs(brt - 1.0) > 0.005:
        arr *= np.float32(brt)
    np.clip(arr, 0.0, 255.0, out=arr)
    if blur_px > 0.6:
        arr = _editorial_style_gaussian_blur_f32(arr, blur_px, cv2_mod=cv2_mod)
    return arr


def _editorial_build_aspect_fill_vf(
    dst_w: int,
    dst_h: int,
    fps: int,
    speed: float = 1.0,
    brightness: float = 1.0,
    contrast: float = 1.0,
    saturation: float = 1.0,
) -> str:
    spd = max(0.20, min(4.00, float(speed or 1.0)))
    brt = max(0.25, min(2.00, float(brightness if brightness is not None else 1.0)))
    ctr = max(0.40, min(2.00, float(contrast if contrast is not None else 1.0)))
    sat = max(0.00, min(2.20, float(saturation if saturation is not None else 1.0)))
    dw = max(16, int(round(dst_w / 2.0) * 2))
    dh = max(16, int(round(dst_h / 2.0) * 2))

    parts = [
        "scale='max(2,trunc(iw*if(gt(sar\\,0)\\,sar\\,1)/2)*2)':'max(2,trunc(ih/2)*2)'",
        "setsar=1",
        f"scale={dw}:{dh}:force_original_aspect_ratio=increase:flags=lanczos",
        f"crop={dw}:{dh}",
        "setsar=1",
    ]
    if abs(spd - 1.0) > 1e-3:
        parts.append(f"setpts=(PTS-STARTPTS)/{spd:.5f}")
    parts.append(f"fps={fps}")
    if abs(brt - 1.0) > 1e-3 or abs(ctr - 1.0) > 1e-3:
        expr = f"clip((clip(val*{brt:.4f},0,255)-127.5)*{ctr:.4f}+127.5,0,255)"
        parts.append("format=rgb24")
        parts.append(f"lutrgb=r='{expr}':g='{expr}':b='{expr}'")
    if abs(sat - 1.0) > 1e-3:
        parts.append(f"hue=s={sat:.4f}")
    parts.append("format=yuv420p")
    return ",".join(parts)


def _editorial_render_anim_image_aspect_fill_to_mp4(
    local_path: str,
    out_mp4: Path,
    dst_w: int,
    dst_h: int,
    fps: int,
    max_dur: Optional[float] = None,
    crf: int = 16,
    preset: str = "ultrafast",
    job: Optional[dict] = None,
    speed: float = 1.0,
    brightness: float = 1.0,
    contrast: float = 1.0,
    saturation: float = 1.0,
) -> tuple[bool, float, str]:
    from PIL import Image, ImageSequence
    import numpy as np

    dw = max(16, int(round(dst_w / 2.0) * 2))
    dh = max(16, int(round(dst_h / 2.0) * 2))
    out_fps = max(1, min(60, int(round(fps))))
    spd = max(0.20, min(4.00, float(speed or 1.0)))
    brt = max(0.25, min(2.00, float(brightness if brightness is not None else 1.0)))
    ctr = max(0.40, min(2.00, float(contrast if contrast is not None else 1.0)))
    sat = max(0.00, min(2.20, float(saturation if saturation is not None else 1.0)))
    need_grade = (abs(brt - 1.0) > 1e-3 or abs(ctr - 1.0) > 1e-3 or abs(sat - 1.0) > 1e-3)
    max_out_frames = max(2, int(math.ceil(max_dur * out_fps))) if (max_dur and max_dur > 0.0) else None

    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{dw}x{dh}", "-r", str(out_fps), "-i", "-",
        "-an", "-sn", "-dn",
        "-c:v", "libx264", "-preset", str(preset), "-crf", str(int(crf)),
        "-pix_fmt", "yuv420p", "-g", str(max(1, out_fps)), "-bf", "0",
        "-movflags", "+faststart", str(out_mp4),
    ]
    proc = None
    try:
        with Image.open(local_path) as im:
            fmt_up = str(im.format or "").upper()
            n_frames = int(getattr(im, "n_frames", 1) or 1)
            if n_frames <= 1 and not bool(getattr(im, "is_animated", False)):
                return False, 0.0, "not_animated"
            default_ms = float(im.info.get("duration") or 100.0)
            if default_ms <= 0.0 or (fmt_up == "GIF" and default_ms < 20.0):
                default_ms = 100.0

            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            cum_sec = 0.0
            out_n = 0
            last_rgb_bytes = None
            for f_idx, frame in enumerate(ImageSequence.Iterator(im)):
                if f_idx >= 3000:
                    break
                if job is not None and _is_job_cancelled(job):
                    raise RuntimeError("cancelled")
                d_ms = float(frame.info.get("duration") or 0.0)
                if d_ms <= 0.0 or (fmt_up == "GIF" and d_ms < 20.0):
                    d_ms = default_ms
                cum_sec += max(0.004, (d_ms / 1000.0) / spd)
                rgba = frame.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (5, 5, 7, 255))
                comp = Image.alpha_composite(bg, rgba).convert("RGB")
                filled = _editorial_aspect_fill_rgb(np.asarray(comp, dtype=np.uint8), dw, dh)
                if need_grade:
                    filled = _editorial_grade_rgb_u8(filled, brt, ctr, sat)
                rgb_bytes = np.ascontiguousarray(filled).tobytes()
                last_rgb_bytes = rgb_bytes
                while ((out_n + 0.5) / float(out_fps)) < cum_sec:
                    if max_out_frames is not None and out_n >= max_out_frames:
                        break
                    proc.stdin.write(rgb_bytes)
                    out_n += 1
                if max_out_frames is not None and out_n >= max_out_frames:
                    break
            if out_n == 0 and last_rgb_bytes is not None:
                proc.stdin.write(last_rgb_bytes)
                out_n = 1
            try:
                proc.stdin.flush()
                proc.stdin.close()
            except Exception:
                pass
            stderr_b = proc.stderr.read() if proc.stderr else b""
            rc = proc.wait(timeout=180)
            if rc != 0 or not out_mp4.is_file() or out_mp4.stat().st_size < 128:
                return False, 0.0, stderr_b.decode("utf-8", errors="replace")[-300:] or f"ffmpeg rc={rc}"
            return True, out_n / float(out_fps), ""
    except Exception as ex:
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        return False, 0.0, str(ex)


def _editorial_prepare_fullframe_video_asset(
    src_video_path: str,
    dst_w: int,
    dst_h: int,
    fps: int,
    total_dur: float,
    job_id: str,
    job: dict,
    probe_info: Optional[dict] = None,
    speed: float = 1.0,
    brightness: float = 1.0,
    contrast: float = 1.0,
    saturation: float = 1.0,
) -> tuple[str, Optional["np.ndarray"], list]:
    """Prepares a muted full-frame aspect-fill background video/GIF matching exact (dst_w, dst_h) and total_dur."""
    import numpy as np

    dw = max(16, int(round(dst_w / 2.0) * 2))
    dh = max(16, int(round(dst_h / 2.0) * 2))
    spd = max(0.20, min(4.00, float(speed or 1.0)))
    brt = max(0.25, min(2.00, float(brightness if brightness is not None else 1.0)))
    ctr = max(0.40, min(2.00, float(contrast if contrast is not None else 1.0)))
    sat = max(0.00, min(2.20, float(saturation if saturation is not None else 1.0)))

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    out_mp4 = TMP_DIR / f"ed_fullbg_{job_id}.mp4"
    tmp_files = [out_mp4]

    probe = probe_info if isinstance(probe_info, dict) else _editorial_probe_cover_media(src_video_path)
    is_anim_img = (str(probe.get("kind") or "video") == "animated_image")
    base_vf = _editorial_build_aspect_fill_vf(dw, dh, fps, speed=spd, brightness=brt, contrast=ctr, saturation=sat)

    def _run_norm(in_path: str, dst_path: Path, crf_val: int, cap_dur: Optional[float] = None) -> tuple[int, str]:
        cap_args = ["-t", f"{cap_dur:.4f}"] if (cap_dur is not None and cap_dur > 0.0) else []
        cmd1 = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-fflags", "+genpts", "-i", str(in_path),
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", base_vf, *cap_args,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", str(crf_val),
            "-pix_fmt", "yuv420p", "-g", str(max(1, fps)), "-bf", "0",
            "-movflags", "+faststart", str(dst_path),
        ]
        rc1, err1 = _run_cancellable_ffmpeg(cmd1, job=job, timeout=300.0)
        if rc1 == 0 and dst_path.is_file() and dst_path.stat().st_size >= 128:
            return 0, ""
        cmd2 = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-err_detect", "ignore_err", "-fflags", "+genpts+discardcorrupt",
            "-i", str(in_path), "-an", "-sn", "-dn",
            "-vf", base_vf, *cap_args,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", str(crf_val),
            "-pix_fmt", "yuv420p", "-g", str(max(1, fps)), "-bf", "0",
            "-movflags", "+faststart", str(dst_path),
        ]
        return _run_cancellable_ffmpeg(cmd2, job=job, timeout=300.0)

    def _loop_clip(norm_mp4: Path, norm_dur: float, n_src: int):
        def _direct_loop():
            cmd_l = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-stream_loop", "-1", "-i", str(norm_mp4),
                "-an", "-sn", "-dn", "-t", f"{total_dur + 0.15:.4f}",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
                "-pix_fmt", "yuv420p", "-g", str(max(1, fps)), "-bf", "0",
                "-movflags", "+faststart", str(out_mp4),
            ]
            rc_l, err_l = _run_cancellable_ffmpeg(cmd_l, job=job, timeout=240.0)
            if rc_l != 0 or not out_mp4.is_file():
                raise RuntimeError(f"فشل تكرار فيديو الخلفية الكامل: {(err_l or '')[-300:]}")

        if n_src < 6 or norm_dur < 0.45:
            _direct_loop()
            return

        head_mp4 = TMP_DIR / f"ed_fullhead_{job_id}.mp4"
        tile_mp4 = TMP_DIR / f"ed_fulltile_{job_id}.mp4"
        list_txt = TMP_DIR / f"ed_fulllist_{job_id}.txt"
        tmp_files.extend([head_mp4, tile_mp4, list_txt])

        xf_target = min(1.0, max(0.35, norm_dur * 0.18))
        n_xf = max(2, min(int(round(xf_target * fps)), n_src // 3))
        n_mid_end = n_src - n_xf
        xf_sec = n_xf / float(fps)
        tile_sec = max(0.05, (n_src - n_xf) / float(fps))

        rc_h, _ = _run_cancellable_ffmpeg([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(norm_mp4), "-an", "-sn", "-dn",
            "-vf", f"trim=start_frame=0:end_frame={n_xf},setpts=PTS-STARTPTS,format=yuv420p",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
            "-pix_fmt", "yuv420p", "-g", str(max(1, fps)), "-bf", "0",
            "-video_track_timescale", "90000", str(head_mp4),
        ], job=job, timeout=180.0)
        if rc_h != 0 or not head_mp4.is_file():
            _direct_loop()
            return

        s_expr = f"clip((N+0.5)/{n_xf},0,1)"
        w_expr = f"({s_expr}*{s_expr}*(3-2*{s_expr}))"
        fc_tile = (
            f"[0:v]split=3[v_mid][v_tail][v_head];"
            f"[v_mid]trim=start_frame={n_xf}:end_frame={n_mid_end},setpts=PTS-STARTPTS,format=yuv420p[mid];"
            f"[v_tail]trim=start_frame={n_mid_end}:end_frame={n_src},setpts=PTS-STARTPTS,format=yuv420p[tail];"
            f"[v_head]trim=start_frame=0:end_frame={n_xf},setpts=PTS-STARTPTS,format=yuv420p[hd];"
            f"[tail][hd]blend=all_expr='A*(1-{w_expr})+B*{w_expr}':shortest=1,setpts=PTS-STARTPTS,format=yuv420p[diss];"
            f"[mid][diss]concat=n=2:v=1:a=0,fps={fps},format=yuv420p[vout]"
        )
        rc_t, _ = _run_cancellable_ffmpeg([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(norm_mp4), "-an", "-sn", "-dn",
            "-filter_complex", fc_tile, "-map", "[vout]",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16",
            "-pix_fmt", "yuv420p", "-g", str(max(1, fps)), "-bf", "0",
            "-video_track_timescale", "90000", str(tile_mp4),
        ], job=job, timeout=240.0)
        if rc_t != 0 or not tile_mp4.is_file():
            _direct_loop()
            return

        n_reps = max(1, int(math.ceil(max(0.0, (total_dur + 0.25) - xf_sec) / tile_sec)) + 1)
        head_esc = str(head_mp4.resolve()).replace("'", "'\\''")
        tile_esc = str(tile_mp4.resolve()).replace("'", "'\\''")
        with open(list_txt, "w", encoding="utf-8") as lf:
            lf.write(f"file '{head_esc}'\n")
            for _ in range(n_reps):
                lf.write(f"file '{tile_esc}'\n")
        rc_c, _ = _run_cancellable_ffmpeg([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(list_txt),
            "-an", "-sn", "-dn", "-t", f"{total_dur + 0.15:.4f}",
            "-c:v", "copy", "-movflags", "+faststart", str(out_mp4),
        ], job=job, timeout=180.0)
        if rc_c != 0 or not out_mp4.is_file():
            _direct_loop()

    norm_mp4 = TMP_DIR / f"ed_fullnorm_{job_id}.mp4"
    tmp_files.append(norm_mp4)
    built_anim = False
    if is_anim_img:
        ok_anim, _, _ = _editorial_render_anim_image_aspect_fill_to_mp4(
            src_video_path, norm_mp4, dw, dh, fps, max_dur=total_dur + 0.15,
            crf=14, preset="ultrafast", job=job, speed=spd, brightness=brt, contrast=ctr, saturation=sat,
        )
        if ok_anim and norm_mp4.is_file():
            built_anim = True

    if built_anim:
        norm_dur, n_src = _editorial_probe_video_duration_and_frames(str(norm_mp4), fps)
        if norm_dur >= total_dur - 0.05:
            shutil.copy2(norm_mp4, out_mp4)
        else:
            _loop_clip(norm_mp4, norm_dur, n_src)
    else:
        src_dur = float(probe.get("duration") or 0.0)
        if src_dur <= 0.0:
            src_dur, _ = _editorial_probe_video_duration_and_frames(src_video_path, fps)
        eff_dur = (src_dur / spd) if src_dur > 0.0 else 0.0
        if eff_dur >= total_dur - 0.02:
            rc_tr, err_tr = _run_norm(src_video_path, out_mp4, crf_val=16, cap_dur=total_dur + 0.15)
            if rc_tr != 0 or not out_mp4.is_file():
                raise RuntimeError(f"فشل تجهيز فيديو الخلفية الكامل: {(err_tr or '')[-300:]}")
            act_dur, act_nb = _editorial_probe_video_duration_and_frames(str(out_mp4), fps)
            if act_dur > 0.05 and act_dur < total_dur - 0.25:
                shutil.move(str(out_mp4), str(norm_mp4))
                _loop_clip(norm_mp4, act_dur, act_nb)
        else:
            rc_n, err_n = _run_norm(src_video_path, norm_mp4, crf_val=14, cap_dur=total_dur + 0.15)
            if rc_n != 0 or not norm_mp4.is_file():
                raise RuntimeError(f"فشل تحويل فيديو الخلفية الكامل: {(err_n or '')[-300:]}")
            norm_dur, n_src = _editorial_probe_video_duration_and_frames(str(norm_mp4), fps)
            if norm_dur >= total_dur - 0.05:
                shutil.copy2(norm_mp4, out_mp4)
            else:
                _loop_clip(norm_mp4, norm_dur, n_src)

    first_rgb = None
    try:
        pr_f0 = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(out_mp4), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, timeout=30,
        )
        exp_b = dw * dh * 3
        if pr_f0.returncode == 0 and len(pr_f0.stdout) >= exp_b:
            first_rgb = np.frombuffer(pr_f0.stdout[:exp_b], dtype=np.uint8).reshape((dh, dw, 3)).copy()
    except Exception:
        first_rgb = None
    job["log"].append(f"🎬 خلفية فيديو كاملة ({dw}x{dh} صامت • بدون قص مربع 1:1): تم التجهيز بنجاح.")
    return str(out_mp4), first_rgb, tmp_files


def _editorial_style_gaussian_blur_f32(arr_f32: "np.ndarray", sigma: float, cv2_mod=None) -> "np.ndarray":
    """Fast zero-bordered Gaussian blur for float32 RGB or premultiplied RGBA buffers."""
    import numpy as np

    sig = float(sigma)
    if sig <= 0.35:
        return arr_f32
    h, w = arr_f32.shape[:2]
    if cv2_mod is not None:
        if sig >= 14.0 and min(w, h) >= 220:
            ds = 4 if (sig >= 32.0 and min(w, h) >= 400) else 2
            sw, sh = max(16, w // ds), max(16, h // ds)
            small = cv2_mod.resize(arr_f32, (sw, sh), interpolation=cv2_mod.INTER_AREA)
            s_sig = sig / float(ds)
            small_b = cv2_mod.GaussianBlur(small, (0, 0), sigmaX=s_sig, sigmaY=s_sig, borderType=cv2_mod.BORDER_CONSTANT)
            return cv2_mod.resize(small_b, (w, h), interpolation=cv2_mod.INTER_LINEAR)
        return cv2_mod.GaussianBlur(arr_f32, (0, 0), sigmaX=sig, sigmaY=sig, borderType=cv2_mod.BORDER_CONSTANT)

    from PIL import Image, ImageFilter
    ch = arr_f32.shape[2] if arr_f32.ndim == 3 else 1
    mode = "RGBA" if ch == 4 else "RGB"
    u8 = np.clip(arr_f32 * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
    im = Image.fromarray(u8, mode=mode)
    if sig >= 12.0 and min(w, h) >= 220:
        ds = 2
        im = im.resize((max(16, w // ds), max(16, h // ds)), Image.Resampling.BILINEAR)
        im = im.filter(ImageFilter.GaussianBlur(radius=sig / float(ds)))
        im = im.resize((w, h), Image.Resampling.BILINEAR)
    else:
        im = im.filter(ImageFilter.GaussianBlur(radius=sig))
    return np.asarray(im, dtype=np.float32) * np.float32(1.0 / 255.0)


def _editorial_ethereal_apply_grunge_matte(rgba_f32: "np.ndarray", seed: int) -> "np.ndarray":
    """Deterministic procedural Grunge Alpha Erosion Matte matching JS _edApplyEtherealGrungeMatte.
    Anisotropic multi-octave fractal dry-brush grain + hairline vertical distress fibers (zero polka-dots)."""
    from PIL import Image
    import numpy as np

    h, w = rgba_f32.shape[:2]
    gw = max(64, min(320, int(w * 0.5 + 0.5)))
    gh = max(32, min(128, int(h * 0.5 + 0.5)))

    yy, xx = np.mgrid[0:gh, 0:gw].astype(np.float64)

    def _hash01_vec(arr_i64: "np.ndarray") -> "np.ndarray":
        with np.errstate(over="ignore"):
            x = (arr_i64 & np.int64(0xFFFFFFFF)).astype(np.uint32)
            x = (x ^ np.uint32(0x9E3779B9)) * np.uint32(0x85EBCA6B)
            x = (x ^ (x >> np.uint32(13))) * np.uint32(0xC2B2AE35)
            x = x ^ (x >> np.uint32(16))
        return x.astype(np.float64) * (1.0 / 4294967296.0)

    def _val_noise(sx: float, sy: float, sd: int) -> "np.ndarray":
        px = xx / sx
        py = yy / sy
        x0 = np.floor(px).astype(np.int64)
        y0 = np.floor(py).astype(np.int64)
        fx = px - x0
        fy = py - y0
        u = fx * fx * (3.0 - 2.0 * fx)
        v = fy * fy * (3.0 - 2.0 * fy)
        sd_off = np.int64(sd) * np.int64(144269)
        h00 = _hash01_vec(x0 * np.int64(374761) + y0 * np.int64(668265) + sd_off)
        h10 = _hash01_vec((x0 + 1) * np.int64(374761) + y0 * np.int64(668265) + sd_off)
        h01 = _hash01_vec(x0 * np.int64(374761) + (y0 + 1) * np.int64(668265) + sd_off)
        h11 = _hash01_vec((x0 + 1) * np.int64(374761) + (y0 + 1) * np.int64(668265) + sd_off)
        return (h00 + (h10 - h00) * u) * (1.0 - v) + (h01 + (h11 - h01) * u) * v

    # Vertically elongated dry-brush fibers + fine organic grit
    n1 = _val_noise(7.5, 22.0, seed * 3 + 1)
    n2 = _val_noise(3.2, 8.5, seed * 5 + 2)
    n3 = _val_noise(1.35, 1.8, seed * 7 + 3)
    fbm = n1 * 0.48 + n2 * 0.32 + n3 * 0.20

    # Carve organic distressed voids where fbm < 0.43; keep dense core readable
    t = np.clip((0.43 - fbm) / 0.28, 0.0, 1.0)
    keep_grid = np.where(fbm < 0.43, 1.0 - (t * t * (3.0 - 2.0 * t)) * 0.78, 1.0)
    keep_u8 = np.clip(np.round(np.clip(keep_grid, 0.16, 1.0) * 255.0), 0.0, 255.0).astype(np.uint8)
    keep_im = Image.fromarray(keep_u8, mode="L").resize((w, h), Image.Resampling.BILINEAR)
    keep = np.asarray(keep_im, dtype=np.float32) * np.float32(1.0 / 255.0)

    # Add ultra-fine vertical hairline dry-brush scratches (matches JS destination-out)
    scratch_count = max(28, int(w * 0.14 + 0.5))
    scale_h = h / 180.0
    for i in range(scratch_count):
        r0 = _editorial_style_hash01(seed * 7919 + i * 131 + 17)
        r1 = _editorial_style_hash01(seed * 7919 + i * 131 + 53)
        r2 = _editorial_style_hash01(seed * 7919 + i * 131 + 89)
        r3 = _editorial_style_hash01(seed * 7919 + i * 131 + 127)
        sx = r0 * w
        sy = (r1 - 0.10) * h
        sw = max(0.55, (0.35 + r2 * 0.95) * scale_h)
        sh = (0.14 + r3 * 0.65) * h
        ix0 = max(0, int(math.floor(sx)))
        ix1 = min(w, int(math.ceil(sx + sw)))
        iy0 = max(0, int(math.floor(sy)))
        iy1 = min(h, int(math.ceil(sy + sh)))
        if ix1 > ix0 and iy1 > iy0:
            er_a = np.float32(0.24 + r2 * 0.44)
            xs_s = np.arange(ix0, ix1, dtype=np.float32)
            cov_x = np.clip(
                np.minimum(xs_s + np.float32(1.0), np.float32(sx + sw)) - np.maximum(xs_s, np.float32(sx)),
                np.float32(0.0),
                np.float32(1.0),
            )
            keep[iy0:iy1, ix0:ix1] *= (np.float32(1.0) - er_a * cov_x[None, :])

    return np.ascontiguousarray(rgba_f32 * keep[:, :, None])


def _editorial_ethereal_measure_text(text: str, is_rtl: bool, font_path: str, fs_px: float, ls_ratio: float = 0.0) -> float:
    from PIL import Image, ImageDraw

    pil_f = _xp_get_pil_font(font_path, max(10, int(round(fs_px))))
    has_raqm = _xp_has_raqm()
    shaped = _xp_prepare_text_for_pil(text, font_path) if is_rtl else text
    if is_rtl or abs(ls_ratio) < 1e-4 or len(shaped) <= 1:
        kw = {"direction": "rtl"} if (is_rtl and has_raqm) else {}
        try:
            adv = float(pil_f.getlength(shaped, **kw))
        except Exception:
            dd = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
            bb = dd.textbbox((0, 0), shaped, font=pil_f)
            adv = float(bb[2] - bb[0])
        return max(6.0, adv)
    ls = fs_px * ls_ratio
    total = 0.0
    for idx, ch in enumerate(shaped):
        try:
            adv = float(pil_f.getlength(ch))
        except Exception:
            dd = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
            bb = dd.textbbox((0, 0), ch, font=pil_f)
            adv = float(bb[2] - bb[0])
        total += adv + (ls if idx < len(shaped) - 1 else 0.0)
    return max(6.0, total)


def _editorial_ethereal_rasterize_title(
    raw_title: str,
    cap_h: float,
    max_w: float,
    seed: int,
    fonts: dict,
    cv2_mod=None,
) -> dict:
    """Rasterizes All-Caps Condensed Bebas Neue (or Arabic Aref Ruqaa) title with Grunge Alpha Erosion Matte."""
    from PIL import Image, ImageDraw
    import numpy as np

    is_rtl = bool(_XP_HAS_ARABIC_CHARS_RX.search(str(raw_title or "")))
    disp = str(raw_title or "").strip() if is_rtl else str(raw_title or "").strip().upper()
    f_path = fonts["aref_ruqaa"] if is_rtl else fonts["bebas_neue"]
    ls_ratio = 0.0 if is_rtl else -0.015

    fs = cap_h * 1.43
    tw = _editorial_ethereal_measure_text(disp, is_rtl, f_path, fs, ls_ratio=ls_ratio)
    if tw > max_w and tw > 1.0:
        sc = max_w / tw
        fs *= sc
        cap_h *= sc
        tw = _editorial_ethereal_measure_text(disp, is_rtl, f_path, fs, ls_ratio=ls_ratio)

    pad_x = int(math.ceil(fs * 0.28))
    pad_y = int(math.ceil(fs * 0.38))
    w1 = max(16, int(math.ceil(tw + pad_x * 2)))
    h1 = max(16, int(math.ceil(fs * 1.38 + pad_y * 2)))
    w2, h2 = w1 * 2, h1 * 2

    pil_2x = _xp_get_pil_font(f_path, max(12, int(round(fs * 2.0))))
    has_raqm = _xp_has_raqm()
    shaped = _xp_prepare_text_for_pil(disp, f_path) if is_rtl else disp
    im2 = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    dr2 = ImageDraw.Draw(im2)

    if is_rtl or abs(ls_ratio) < 1e-4 or len(shaped) <= 1:
        kw = {"direction": "rtl"} if (is_rtl and has_raqm) else {}
        try:
            bb = dr2.textbbox((0, 0), shaped, font=pil_2x, **kw)
            bw, bh = bb[2] - bb[0], bb[3] - bb[1]
            dr2.text(((w2 - bw) * 0.5 - bb[0], (h2 - bh) * 0.5 - bb[1]), shaped, font=pil_2x, fill=(255, 255, 255, 255), **kw)
        except Exception:
            bb = dr2.textbbox((0, 0), shaped, font=pil_2x)
            bw, bh = bb[2] - bb[0], bb[3] - bb[1]
            dr2.text(((w2 - bw) * 0.5 - bb[0], (h2 - bh) * 0.5 - bb[1]), shaped, font=pil_2x, fill=(255, 255, 255, 255))
    else:
        ls_2x = fs * 2.0 * ls_ratio
        bb_full = dr2.textbbox((0, 0), shaped, font=pil_2x)
        bh_full = bb_full[3] - bb_full[1]
        base_y = (h2 - bh_full) * 0.5 - bb_full[1]
        advs = []
        for ch in shaped:
            try:
                advs.append(float(pil_2x.getlength(ch)))
            except Exception:
                cbb = dr2.textbbox((0, 0), ch, font=pil_2x)
                advs.append(float(cbb[2] - cbb[0]))
        tot2 = sum(advs) + ls_2x * max(0, len(advs) - 1)
        x_cur = (w2 - tot2) * 0.5
        for idx, ch in enumerate(shaped):
            dr2.text((x_cur, base_y), ch, font=pil_2x, fill=(255, 255, 255, 255))
            x_cur += advs[idx] + ls_2x

    arr2 = np.asarray(im2, dtype=np.float32) * np.float32(1.0 / 255.0)
    arr2[:, :, :3] *= arr2[:, :, 3:4]
    if cv2_mod is not None:
        arr1 = cv2_mod.resize(arr2, (w1, h1), interpolation=cv2_mod.INTER_AREA)
    else:
        arr1 = arr2.reshape(h1, 2, w1, 2, 4).mean(axis=(1, 3))
    arr1 = _editorial_ethereal_apply_grunge_matte(arr1, seed)
    return {"rgba": np.ascontiguousarray(arr1), "w": w1, "h": h1, "tw": tw, "cap_h": cap_h, "fs": fs}


def _editorial_ethereal_rasterize_word(
    text: str,
    is_rtl: bool,
    cap_h: float,
    char_colors: Optional[list],
    seed: int,
    fonts: dict,
    cv2_mod=None,
) -> dict:
    """Rasterizes All-Caps Road Rage (14° forward italic shear + ±2.5% baseline jitter) or Arabic Aref Ruqaa word."""
    from PIL import Image, ImageDraw
    import numpy as np

    disp = str(text or "").strip() if is_rtl else str(text or "").strip().upper()
    norm_cc = _editorial_sanitize_char_colors(char_colors, len(disp), default_hex="#FFFFFF")
    f_path = fonts["aref_ruqaa"] if is_rtl else fonts["road_rage"]
    fs = cap_h * (1.43 if is_rtl else 1.58)
    shear = 0.0 if is_rtl else math.tan(math.radians(14.0))

    raw_w = _editorial_ethereal_measure_text(disp, is_rtl, f_path, fs, ls_ratio=0.0)
    shear_extra = int(math.ceil(fs * shear * 0.65))
    pad_x = max(20, int(math.ceil(fs * 0.34 + shear_extra)))
    pad_y = max(20, int(math.ceil(fs * 0.45)))
    w1 = max(16, int(math.ceil(raw_w + pad_x * 2)))
    h1 = max(16, int(math.ceil(fs * 1.48 + pad_y * 2)))
    w2, h2 = w1 * 2, h1 * 2

    pil_2x = _xp_get_pil_font(f_path, max(12, int(round(fs * 2.0))))
    has_raqm = _xp_has_raqm()
    im2 = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    dr2 = ImageDraw.Draw(im2)

    if is_rtl:
        shaped = _xp_prepare_text_for_pil(disp, f_path)
        jy2 = (_editorial_style_hash01(seed * 3571 + 19) * 2.0 - 1.0) * (cap_h * 0.025 * 2.0)
        kw = {"direction": "rtl"} if has_raqm else {}
        try:
            bb = dr2.textbbox((0, 0), shaped, font=pil_2x, **kw)
            bw, bh = bb[2] - bb[0], bb[3] - bb[1]
            tx = (w2 - bw) * 0.5 - bb[0]
            ty = (h2 - bh) * 0.5 - bb[1] + jy2
            dr2.text((tx, ty), shaped, font=pil_2x, fill=(255, 255, 255, 255), **kw)
        except Exception:
            bb = dr2.textbbox((0, 0), shaped, font=pil_2x)
            bw, bh = bb[2] - bb[0], bb[3] - bb[1]
            tx = (w2 - bw) * 0.5 - bb[0]
            ty = (h2 - bh) * 0.5 - bb[1] + jy2
            dr2.text((tx, ty), shaped, font=pil_2x, fill=(255, 255, 255, 255))
        arr2 = np.asarray(im2, dtype=np.float32) * np.float32(1.0 / 255.0)
        if norm_cc is not None:
            word_x_right = tx + bb[2]
            drawn_bw = max(1.0, float(bb[2] - bb[0]))
            cum = _editorial_compute_char_x_bounds_pil(disp, True, pil_2x, drawn_bw, has_raqm)
            col_rgb = np.ones((h2, w2, 3), dtype=np.float32)
            vis_i = [i for i in range(len(disp)) if (cum[i + 1] - cum[i]) > 0.01] or ([0] if disp else [])
            first_v, last_v = (vis_i[0], vis_i[-1]) if vis_i else (0, 0)
            for i in vis_i:
                cr, cg, cb = _editorial_hex_to_rgb(norm_cc[i] or "#FFFFFF")
                ix0 = 0 if i == last_v else max(0, min(w2, int(round(word_x_right - cum[i + 1]))))
                ix1 = w2 if i == first_v else max(0, min(w2, int(round(word_x_right - cum[i]))))
                if ix1 > ix0:
                    col_rgb[:, ix0:ix1, 0] = cr / 255.0
                    col_rgb[:, ix0:ix1, 1] = cg / 255.0
                    col_rgb[:, ix0:ix1, 2] = cb / 255.0
            arr2[:, :, :3] = col_rgb * arr2[:, :, 3:4]
        else:
            arr2[:, :, :3] *= arr2[:, :, 3:4]
    else:
        # Latin All-Caps Dry-Brush with per-char deterministic baseline jitter (±2.5% CapH) + 14° forward italic shear
        bb_full = dr2.textbbox((0, 0), disp, font=pil_2x, anchor="ls")
        bh_full = bb_full[3] - bb_full[1]
        base_y2 = h2 * 0.52 + bh_full * 0.35
        advs = []
        for ch in disp:
            try:
                advs.append(max(2.0, float(pil_2x.getlength(ch))))
            except Exception:
                cbb = dr2.textbbox((0, 0), ch, font=pil_2x, anchor="ls")
                advs.append(max(2.0, float(cbb[2] - cbb[0])))
        tot_adv = sum(advs)
        x_cur = (w2 - tot_adv) * 0.5
        for i, ch in enumerate(disp):
            jy2 = (_editorial_style_hash01(seed * 5381 + i * 271 + 31) * 2.0 - 1.0) * (cap_h * 0.025 * 2.0)
            ch_hex = (norm_cc[i] if (norm_cc is not None and i < len(norm_cc) and norm_cc[i]) else "#FFFFFF")
            cr, cg, cb = _editorial_hex_to_rgb(ch_hex)
            dr2.text((x_cur, base_y2 + jy2), ch, font=pil_2x, fill=(cr, cg, cb, 255), anchor="ls")
            x_cur += advs[i]
        # 14° forward italic shear (top leans right) around vertical center h2*0.52
        cy2 = h2 * 0.52
        im2 = im2.transform(
            (w2, h2),
            Image.Transform.AFFINE,
            (1.0, shear, -shear * cy2, 0.0, 1.0, 0.0),
            resample=Image.Resampling.BICUBIC,
        )
        arr2 = np.asarray(im2, dtype=np.float32) * np.float32(1.0 / 255.0)
        arr2[:, :, :3] *= arr2[:, :, 3:4]

    if cv2_mod is not None:
        arr1 = cv2_mod.resize(arr2, (w1, h1), interpolation=cv2_mod.INTER_AREA)
    else:
        arr1 = arr2.reshape(h1, 2, w1, 2, 4).mean(axis=(1, 3))
    return {"rgba": np.ascontiguousarray(arr1), "w": w1, "h": h1, "raw_w": raw_w, "cap_h": cap_h, "fs": fs}


def _editorial_build_ethereal_layout(W: int, H: int, cues: list[dict], fonts: dict, cv2_mod=None) -> dict:
    """Computes Mode 5 (Ethereal Glow) Diagonal Stepped Cascade / Hook / Parenthetical layout & pre-rasterizes all sprites."""
    blocks = []
    word_cache = {}

    def _get_word_sp(txt, is_rtl, cap_h, cc, seed):
        norm_cc = _editorial_sanitize_char_colors(cc, len(txt.strip()), default_hex="#FFFFFF")
        ck = (txt.strip() if is_rtl else txt.strip().upper(), bool(is_rtl), int(round(cap_h * 2.0)), tuple(norm_cc) if norm_cc else None, int(seed))
        hit = word_cache.get(ck)
        if hit is not None:
            return hit
        sp = _editorial_ethereal_rasterize_word(txt, is_rtl, cap_h, cc, seed, fonts, cv2_mod=cv2_mod)
        word_cache[ck] = sp
        return sp

    for ci, cue in enumerate(cues):
        raw_words = cue.get("words") or _editorial_build_uniform_words(str(cue.get("text") or ""), float(cue["start"]), float(cue["end"]))
        if not raw_words:
            continue
        trimmed = str(cue.get("text") or " ".join(str(w.get("text") or "") for w in raw_words)).strip()
        is_rtl = bool(_XP_HAS_ARABIC_CHARS_RX.search(trimmed))
        is_paren = trimmed.startswith("(") and trimmed.endswith(")")
        is_hook = (not is_paren) and (str(cue.get("mode") or "roll").lower() == "interrupt" or len(raw_words) == 1)

        next_cue = cues[ci + 1] if (ci + 1 < len(cues)) else None
        gap_next = max(0.0, float(next_cue["start"]) - float(cue["end"])) if next_cue else 1.0
        exit_dur = max(0.16, min(0.26, 0.20 if gap_next < 0.22 else 0.22))

        placed_words = []
        kind = "cascade"

        if is_paren or is_hook:
            kind = "parenthetical" if is_paren else "hook"
            cap_h = (0.038 if is_paren else 0.110) * H
            max_w = (0.80 if is_paren else 0.82) * W
            fs_ratio = 1.43 if is_rtl else 1.58
            fs = cap_h * fs_ratio
            sp_w = fs * (0.28 if is_rtl else 0.30)
            f_path = fonts["aref_ruqaa"] if is_rtl else fonts["road_rage"]
            widths = []
            for w in raw_words:
                w_txt = str(w.get("text") or "").strip()
                w_rtl = bool(_XP_HAS_ARABIC_CHARS_RX.search(w_txt)) or (is_rtl and not re.search(r"[A-Za-z]", w_txt))
                d_txt = w_txt if w_rtl else w_txt.upper()
                wf = fonts["aref_ruqaa"] if w_rtl else fonts["road_rage"]
                widths.append(_editorial_ethereal_measure_text(d_txt, w_rtl, wf, cap_h * (1.43 if w_rtl else 1.58)))
            line_w = sum(widths) + sp_w * max(0, len(widths) - 1)
            if line_w > max_w and line_w > 1.0:
                sc = max_w / line_w
                cap_h *= sc
                fs *= sc
                sp_w = fs * (0.28 if is_rtl else 0.30)
                line_w *= sc
                widths = [ww * sc for ww in widths]
            cy = (0.80 if is_paren else 0.50) * H
            items = [(raw_words[i], widths[i], i) for i in range(len(raw_words))]
            order = list(reversed(items)) if is_rtl else items
            x_cur = W * 0.5 - line_w * 0.5
            for w_obj, ww, idx in order:
                w_txt = str(w_obj.get("text") or "").strip()
                w_rtl = bool(_XP_HAS_ARABIC_CHARS_RX.search(w_txt)) or (is_rtl and not re.search(r"[A-Za-z]", w_txt))
                w_start = float(w_obj.get("start", cue["start"]))
                w_end = float(w_obj.get("end", cue["end"]))
                w_dur = max(0.08, w_end - w_start)
                seed = ci * 97 + idx * 13 + 7
                sp = _get_word_sp(w_txt, w_rtl, cap_h, w_obj.get("char_colors"), seed)
                placed_words.append({
                    "text": w_txt,
                    "start": w_start,
                    "end": w_end,
                    "reveal_dur": max(0.15, min(0.25, w_dur * 0.80)),
                    "is_rtl": w_rtl,
                    "cx": x_cur + ww * 0.5,
                    "cy": cy,
                    "cap_h": cap_h,
                    "sprite": sp,
                })
                x_cur += ww + sp_w
        else:
            wc = len(raw_words)
            target_lines = 2 if wc <= 5 else (3 if wc <= 9 else 4)
            sub_lines = _editorial_style_split_words_balanced(raw_words, target_lines)
            num_l = len(sub_lines)
            cap_h = 0.085 * H
            lead_mul = 1.42 if is_rtl else 1.24
            fs_ratio = 1.43 if is_rtl else 1.58
            active_left = 0.08 * W
            active_right = 0.92 * W
            active_w = active_right - active_left
            active_top = 0.22 * H
            active_bot = 0.80 * H
            active_h = active_bot - active_top

            def _measure_sub(c_h):
                fs_l = c_h * fs_ratio
                sp_l = fs_l * (0.28 if is_rtl else 0.30)
                res = []
                for sl in sub_lines:
                    ws = []
                    for w in sl:
                        w_txt = str(w.get("text") or "").strip()
                        w_rtl = bool(_XP_HAS_ARABIC_CHARS_RX.search(w_txt)) or (is_rtl and not re.search(r"[A-Za-z]", w_txt))
                        d_txt = w_txt if w_rtl else w_txt.upper()
                        wf = fonts["aref_ruqaa"] if w_rtl else fonts["road_rage"]
                        ws.append(_editorial_ethereal_measure_text(d_txt, w_rtl, wf, c_h * (1.43 if w_rtl else 1.58)))
                    tot_w = sum(ws) + sp_l * max(0, len(ws) - 1)
                    res.append({"ws": ws, "total_w": tot_w, "sp_w": sp_l})
                return res

            meas = _measure_sub(cap_h)
            max_line_w = max((m["total_w"] for m in meas), default=1.0)
            max_allowed_w = active_w * (0.84 if num_l > 1 else 0.96)
            total_span_h = cap_h + (num_l - 1) * (cap_h * lead_mul)
            fit_sc = 1.0
            if max_line_w > max_allowed_w:
                fit_sc = min(fit_sc, max_allowed_w / max_line_w)
            if total_span_h > active_h * 0.92:
                fit_sc = min(fit_sc, (active_h * 0.92) / total_span_h)
            if fit_sc < 0.999:
                cap_h *= fit_sc
                meas = _measure_sub(cap_h)

            line_step_y = cap_h * lead_mul
            block_h = cap_h + (num_l - 1) * line_step_y
            top_center_y = active_top + (active_h - block_h) * 0.5 + cap_h * 0.5

            desired_step = 0.088 * W
            max_safe_step = desired_step
            for r in range(1, num_l):
                avail = max(0.0, active_w - meas[r]["total_w"] - 0.04 * W)
                max_safe_step = min(max_safe_step, avail / float(r))
            step_x = max(0.025 * W, min(desired_step, max_safe_step))
            min_span_l = float("inf")
            max_span_r = float("-inf")
            for r in range(num_l):
                x0 = (-(r * step_x) - meas[r]["total_w"]) if is_rtl else (r * step_x)
                min_span_l = min(min_span_l, x0)
                max_span_r = max(max_span_r, x0 + meas[r]["total_w"])
            stair_w = max_span_r - min_span_l
            base_origin_x = active_left + max(0.0, (active_w - stair_w) * 0.5) - min_span_l

            flat_wi = 0
            for r, sl in enumerate(sub_lines):
                lm = meas[r]
                cy = top_center_y + r * line_step_y
                raw_left = (base_origin_x - r * step_x - lm["total_w"]) if is_rtl else (base_origin_x + r * step_x)
                line_left = max(active_left, min(max(active_left, active_right - lm["total_w"]), raw_left))
                items = []
                for j, w_obj in enumerate(sl):
                    items.append((w_obj, lm["ws"][j], flat_wi))
                    flat_wi += 1
                order = list(reversed(items)) if is_rtl else items
                x_cur = line_left
                for w_obj, ww, idx in order:
                    w_txt = str(w_obj.get("text") or "").strip()
                    w_rtl = bool(_XP_HAS_ARABIC_CHARS_RX.search(w_txt)) or (is_rtl and not re.search(r"[A-Za-z]", w_txt))
                    w_start = float(w_obj.get("start", cue["start"]))
                    w_end = float(w_obj.get("end", cue["end"]))
                    w_dur = max(0.08, w_end - w_start)
                    seed = ci * 97 + idx * 13 + 7
                    sp = _get_word_sp(w_txt, w_rtl, cap_h, w_obj.get("char_colors"), seed)
                    placed_words.append({
                        "text": w_txt,
                        "start": w_start,
                        "end": w_end,
                        "reveal_dur": max(0.15, min(0.25, w_dur * 0.80)),
                        "is_rtl": w_rtl,
                        "cx": x_cur + ww * 0.5,
                        "cy": cy,
                        "cap_h": cap_h,
                        "sprite": sp,
                    })
                    x_cur += ww + lm["sp_w"]

        blocks.append({
            "cue_idx": ci,
            "kind": kind,
            "start": float(cue["start"]),
            "end": float(cue["end"]),
            "exit_dur": exit_dur,
            "text": trimmed,
            "words": placed_words,
        })

    return {"blocks": blocks}


def _editorial_ethereal_build_dissolve_noise() -> "np.ndarray":
    """Multi-octave deterministic 192x96 value noise grid matching JS _edEnsureEtherealDissolveNoise."""
    import numpy as np

    nw, nh = 192, 96
    yy, xx = np.mgrid[0:nh, 0:nw].astype(np.float32)

    def _oct(scale: float, seed: int) -> "np.ndarray":
        x = xx / np.float32(scale)
        y = yy / np.float32(scale)
        x0 = np.floor(x).astype(np.int64)
        y0 = np.floor(y).astype(np.int64)
        fx = x - x0
        fy = y - y0
        u = fx * fx * (np.float32(3.0) - np.float32(2.0) * fx)
        v = fy * fy * (np.float32(3.0) - np.float32(2.0) * fy)

        def _h(ix, iy):
            s = (ix * 374761 + iy * 668265 + seed * 144269).astype(np.uint64)
            z = ((s ^ np.uint64(0x9E3779B9)) * np.uint64(0x85EBCA6B)) & np.uint64(0xFFFFFFFF)
            z = ((z ^ (z >> np.uint64(13))) * np.uint64(0xC2B2AE35)) & np.uint64(0xFFFFFFFF)
            z = (z ^ (z >> np.uint64(16))) & np.uint64(0xFFFFFFFF)
            return (z.astype(np.float32) / np.float32(4294967296.0))

        a = _h(x0, y0)
        b = _h(x0 + 1, y0)
        c = _h(x0, y0 + 1)
        d = _h(x0 + 1, y0 + 1)
        return (a + (b - a) * u) * (np.float32(1.0) - v) + (c + (d - c) * u) * v

    grid = np.float32(0.55) * _oct(16.0, 1) + np.float32(0.30) * _oct(7.0, 2) + np.float32(0.15) * _oct(3.0, 3)
    return np.clip(grid, np.float32(0.0), np.float32(1.0))


def _editorial_ethereal_composite_turbulent_title(
    layer_rgba: "np.ndarray",
    sp: dict,
    cx: float,
    cy: float,
    u_rev: float,
    alpha: float,
    S: float,
    cv2_mod=None,
):
    """Composites Mode 5 Opening Title with 0.8s Turbulent UV Displacement Reveal."""
    import numpy as np

    if alpha <= 0.003:
        return
    arr = sp["rgba"]
    sh, sw = arr.shape[:2]
    if u_rev >= 0.995:
        _editorial_composite_premult_rgba_onto_rgba(
            layer_rgba, arr, int(round(cx - sw * 0.5)), int(round(cy - sh * 0.5)), alpha
        )
        return

    u_c = max(0.0, min(1.0, float(u_rev)))
    e = 1.0 - ((1.0 - u_c) ** 3.0)
    amp = ((1.0 - e) ** 2.0) * 86.0 * S
    blur_px = (1.0 - e) * 18.0 * S
    eff_a = alpha * _editorial_smoothstep(0.0, 0.55, u_c)
    if eff_a <= 0.003:
        return

    pad = int(math.ceil(amp * 1.45 + blur_px * 2.2)) + 6
    pw, ph = sw + pad * 2, sh + pad * 2
    padded = np.zeros((ph, pw, 4), dtype=np.float32)
    padded[pad:pad + sh, pad:pad + sw, :] = arr

    slices = 36
    row_y = np.arange(ph, dtype=np.float32)
    rel_idx = np.clip((row_y - pad) / max(1.0, float(sh)) * slices, 0.0, slices - 1.0)
    sl_i = np.floor(rel_idx).astype(np.int32)
    ny = (sl_i.astype(np.float32) / float(slices)) * (math.pi * 4.0)
    rn_x = np.array([_editorial_style_hash01(i * 409 + 77) * 2.0 - 1.0 for i in range(slices)], dtype=np.float32)[sl_i]
    rn_y = np.array([_editorial_style_hash01(i * 617 + 13) * 2.0 - 1.0 for i in range(slices)], dtype=np.float32)[sl_i]
    dx_row = (np.sin(ny + u_c * 8.0) * 0.6 + rn_x * 0.9) * np.float32(amp)
    dy_row = (np.cos(ny * 1.7 + u_c * 6.0) * 0.45 + rn_y * 0.55) * np.float32(amp * 0.48)

    if cv2_mod is not None:
        xg = np.broadcast_to(np.arange(pw, dtype=np.float32)[None, :], (ph, pw)) - dx_row[:, None]
        yg = np.broadcast_to(row_y[:, None], (ph, pw)) - dy_row[:, None]
        warped = cv2_mod.remap(
            padded, xg.astype(np.float32), yg.astype(np.float32),
            interpolation=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_CONSTANT, borderValue=(0.0, 0.0, 0.0, 0.0),
        )
    else:
        warped = np.zeros_like(padded)
        for y in range(ph):
            sy = int(round(y - dy_row[y]))
            if 0 <= sy < ph:
                sx = int(round(dx_row[y]))
                if sx >= 0:
                    if sx < pw:
                        warped[y, sx:, :] = padded[sy, :pw - sx, :]
                else:
                    if -sx < pw:
                        warped[y, :pw + sx, :] = padded[sy, -sx:, :]

    if blur_px > 0.45:
        warped = _editorial_style_gaussian_blur_f32(warped, blur_px, cv2_mod=cv2_mod)
    _editorial_composite_premult_rgba_onto_rgba(
        layer_rgba, warped, int(round(cx - pw * 0.5)), int(round(cy - ph * 0.5)), eff_a
    )


def _editorial_ethereal_composite_dissolve_title(
    layer_rgba: "np.ndarray",
    sp: dict,
    noise_grid: "np.ndarray",
    cx: float,
    cy: float,
    scale: float,
    dissolve_u: float,
    alpha: float,
    S: float,
    cv2_mod=None,
):
    """Composites Mode 5 escalating Closing Signature with non-uniform fractal value-noise dissolve."""
    import numpy as np

    if alpha <= 0.003:
        return
    dw = max(8, int(round(sp["w"] * scale)))
    dh = max(8, int(round(sp["h"] * scale)))
    arr = sp["rgba"]
    if dw != sp["w"] or dh != sp["h"]:
        if cv2_mod is not None:
            scaled = cv2_mod.resize(arr, (dw, dh), interpolation=cv2_mod.INTER_AREA if dw < sp["w"] else cv2_mod.INTER_LINEAR)
        else:
            from PIL import Image
            u8 = np.clip(arr * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
            scaled = np.asarray(Image.fromarray(u8, mode="RGBA").resize((dw, dh), Image.Resampling.BILINEAR), dtype=np.float32) * np.float32(1.0 / 255.0)
    else:
        scaled = arr

    if dissolve_u <= 0.002:
        _editorial_composite_premult_rgba_onto_rgba(
            layer_rgba, scaled, int(round(cx - dw * 0.5)), int(round(cy - dh * 0.5)), alpha
        )
        return

    if cv2_mod is not None:
        n_up = cv2_mod.resize(noise_grid, (dw, dh), interpolation=cv2_mod.INTER_LINEAR)
    else:
        from PIL import Image
        n_u8 = np.clip(noise_grid * 255.0, 0.0, 255.0).astype(np.uint8)
        n_up = np.asarray(Image.fromarray(n_u8, mode="L").resize((dw, dh), Image.Resampling.BILINEAR), dtype=np.float32) * np.float32(1.0 / 255.0)

    thresh = -0.12 + (1.15 - (-0.12)) * float(dissolve_u)
    feather = 0.16
    t_m = np.clip((n_up - np.float32(thresh - feather)) / np.float32(2.0 * feather), 0.0, 1.0)
    mask = t_m * t_m * (np.float32(3.0) - np.float32(2.0) * t_m)
    masked = scaled * mask[:, :, None]

    dis_blur = float(dissolve_u) * 14.0 * S
    if dis_blur > 0.45:
        pad = int(math.ceil(dis_blur * 2.2)) + 2
        buf = np.zeros((dh + pad * 2, dw + pad * 2, 4), dtype=np.float32)
        buf[pad:pad + dh, pad:pad + dw, :] = masked
        buf = _editorial_style_gaussian_blur_f32(buf, dis_blur, cv2_mod=cv2_mod)
        _editorial_composite_premult_rgba_onto_rgba(
            layer_rgba, buf, int(round(cx - buf.shape[1] * 0.5)), int(round(cy - buf.shape[0] * 0.5)), alpha * (1.0 - float(dissolve_u) * 0.35)
        )
    else:
        _editorial_composite_premult_rgba_onto_rgba(
            layer_rgba, masked, int(round(cx - dw * 0.5)), int(round(cy - dh * 0.5)), alpha * (1.0 - float(dissolve_u) * 0.35)
        )


def _editorial_ethereal_composite_word_kinetic(
    layer_rgba: "np.ndarray",
    sp: dict,
    cx: float,
    cy: float,
    scale: float,
    blur_px: float,
    alpha: float,
    cv2_mod=None,
):
    """Composites a Mode 5 word sprite with optional subtle scale and padded Gaussian un-blur / blur-out."""
    import numpy as np

    if alpha <= 0.004:
        return
    arr = sp["rgba"]
    sh, sw = arr.shape[:2]
    if abs(scale - 1.0) > 0.002:
        dw = max(4, int(round(sw * scale)))
        dh = max(4, int(round(sh * scale)))
        if cv2_mod is not None:
            work = cv2_mod.resize(arr, (dw, dh), interpolation=cv2_mod.INTER_AREA if dw < sw else cv2_mod.INTER_LINEAR)
        else:
            from PIL import Image
            u8 = np.clip(arr * 255.0 + 0.5, 0.0, 255.0).astype(np.uint8)
            work = np.asarray(Image.fromarray(u8, mode="RGBA").resize((dw, dh), Image.Resampling.BILINEAR), dtype=np.float32) * np.float32(1.0 / 255.0)
    else:
        work = arr
        dw, dh = sw, sh

    if blur_px > 0.45:
        pad = min(int(math.ceil(blur_px * 2.2)) + 2, 220)
        buf = np.zeros((dh + pad * 2, dw + pad * 2, 4), dtype=np.float32)
        buf[pad:pad + dh, pad:pad + dw, :] = work
        buf = _editorial_style_gaussian_blur_f32(buf, blur_px, cv2_mod=cv2_mod)
        _editorial_composite_premult_rgba_onto_rgba(
            layer_rgba, buf, int(round(cx - buf.shape[1] * 0.5)), int(round(cy - buf.shape[0] * 0.5)), alpha
        )
    else:
        _editorial_composite_premult_rgba_onto_rgba(
            layer_rgba, work, int(round(cx - dw * 0.5)), int(round(cy - dh * 0.5)), alpha
        )


def _editorial_ethereal_apply_dual_bloom_and_core(
    frame_f32: "np.ndarray",
    layer_rgba: "np.ndarray",
    S: float,
    cv2_mod=None,
):
    """Applies Mode 5 Dual-Tier Radial Bloom / Halation (screen blend) + crisp #FFFFFF core in-place on frame_f32 [0..255]."""
    import numpy as np

    H, W = frame_f32.shape[:2]
    src_rgb = layer_rgba[:, :, :3]
    if float(src_rgb.max()) <= 0.001:
        return

    hw, hh = max(32, W // 2), max(18, H // 2)
    qw, qh = max(16, W // 4), max(9, H // 4)
    if cv2_mod is not None:
        half = cv2_mod.resize(src_rgb, (hw, hh), interpolation=cv2_mod.INTER_AREA)
        t1_half = cv2_mod.GaussianBlur(half, (0, 0), sigmaX=7.0 * S, sigmaY=7.0 * S, borderType=cv2_mod.BORDER_CONSTANT)
        tier1 = np.clip(cv2_mod.resize(t1_half, (W, H), interpolation=cv2_mod.INTER_LINEAR) * np.float32(0.86), 0.0, 1.0)

        qtr = cv2_mod.resize(half, (qw, qh), interpolation=cv2_mod.INTER_AREA)
        q_w1 = cv2_mod.GaussianBlur(qtr, (0, 0), sigmaX=12.0 * S, sigmaY=12.0 * S, borderType=cv2_mod.BORDER_CONSTANT)
        q_w2 = cv2_mod.GaussianBlur(q_w1, (0, 0), sigmaX=4.5 * S, sigmaY=4.5 * S, borderType=cv2_mod.BORDER_CONSTANT)
        q_comb = np.clip(q_w1 * np.float32(0.68) + q_w2 * np.float32(0.34), 0.0, 1.0)
        tier2 = np.clip(cv2_mod.resize(q_comb, (W, H), interpolation=cv2_mod.INTER_LINEAR), 0.0, 1.0)
    else:
        tier1 = np.clip(_editorial_style_gaussian_blur_f32(src_rgb, 14.0 * S, cv2_mod=None) * np.float32(0.86), 0.0, 1.0)
        w1 = _editorial_style_gaussian_blur_f32(src_rgb, 48.0 * S, cv2_mod=None)
        w2 = _editorial_style_gaussian_blur_f32(w1, 18.0 * S, cv2_mod=None)
        tier2 = np.clip(w1 * np.float32(0.68) + w2 * np.float32(0.34), 0.0, 1.0)

    f01 = np.clip(frame_f32 * np.float32(1.0 / 255.0), 0.0, 1.0)
    f01 = np.float32(1.0) - (np.float32(1.0) - f01) * (np.float32(1.0) - tier2)
    f01 = np.float32(1.0) - (np.float32(1.0) - f01) * (np.float32(1.0) - tier1)
    a_core = layer_rgba[:, :, 3:4]
    f01 = f01 * (np.float32(1.0) - a_core) + src_rgb
    frame_f32[:, :, :] = np.clip(f01 * np.float32(255.0), 0.0, 255.0)


# --- Mode 6: Old — Monoline Crimson Handwritten Script Helpers ---
_EDITORIAL_OLD_CRIMSON_HEX = "#E52D3D"


def _editorial_old_format_phrase_words(words: list[dict], is_rtl: bool) -> list[str]:
    if is_rtl:
        return [str(w.get("text") or "").strip() for w in words]
    raw_list = [str(w.get("text") or "").strip() for w in words]
    joined = " ".join(raw_list)
    letters = re.sub(r"[^A-Za-z]", "", joined)
    is_all_caps = (len(letters) >= 2) and (letters == letters.upper()) and (letters != letters.lower())
    if not is_all_caps:
        return raw_list
    out = []
    for idx, tok in enumerate(raw_list):
        s = tok.lower()
        if re.match(r"^i($|['’](m|ll|ve|d)\b)", s, flags=re.IGNORECASE):
            s = "I" + s[1:]
        elif idx == 0 and s:
            s = re.sub(r"^([^a-z]*)([a-z])", lambda m: m.group(1) + m.group(2).upper(), s, count=1)
        out.append(s)
    return out


def _editorial_old_measure_text(disp: str, is_rtl: bool, fs_px: float, fonts: dict) -> float:
    from PIL import Image, ImageDraw

    f_path = fonts["aref_ruqaa"] if is_rtl else fonts["dawning"]
    pil_f = _xp_get_pil_font(f_path, max(10, int(round(fs_px))))
    has_raqm = _xp_has_raqm()
    shaped = _xp_prepare_text_for_pil(disp, f_path) if is_rtl else disp
    kw = {"direction": "rtl"} if (is_rtl and has_raqm) else {}
    try:
        adv = float(pil_f.getlength(shaped, **kw))
    except Exception:
        dd = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
        bb = dd.textbbox((0, 0), shaped, font=pil_f, anchor="ls")
        adv = float(bb[2] - bb[0])
    return max(6.0, adv)


def _editorial_old_rasterize_flat_text(
    disp: str,
    is_rtl: bool,
    fs_px: float,
    fonts: dict,
    char_colors: Optional[list] = None,
    cv2_mod=None,
) -> dict:
    """
    Rasterizes strictly flat vector crimson (#E52D3D or char_colors) text using Dawning of a New Day / Aref Ruqaa
    at 2x supersampling with exact alphabetic baseline tracking (origin_x, origin_y).
    ZERO stroke, ZERO shadow, ZERO glow, ZERO blur.
    """
    from PIL import Image, ImageDraw
    import numpy as np

    f_path = fonts["aref_ruqaa"] if is_rtl else fonts["dawning"]
    pil_2x = _xp_get_pil_font(f_path, max(12, int(round(fs_px * 2.0))))
    has_raqm = _xp_has_raqm()
    shaped = _xp_prepare_text_for_pil(disp, f_path) if is_rtl else disp
    kw = {"direction": "rtl"} if (is_rtl and has_raqm) else {}

    norm_cc = _editorial_sanitize_char_colors(char_colors, len(disp), default_hex=_EDITORIAL_OLD_CRIMSON_HEX)
    dr_m = ImageDraw.Draw(Image.new("RGBA", (4, 4), (0, 0, 0, 0)))
    try:
        adv2 = float(pil_2x.getlength(shaped, **kw))
        bb = dr_m.textbbox((0, 0), shaped, font=pil_2x, anchor="ls", **kw)
    except Exception:
        kw = {}
        bb = dr_m.textbbox((0, 0), shaped, font=pil_2x, anchor="ls")
        adv2 = max(8.0, float(bb[2] - bb[0]))

    pad_l = max(16, int(math.ceil(-min(0.0, float(bb[0])) + fs_px * 0.55)))
    pad_t = max(16, int(math.ceil(-min(0.0, float(bb[1])) + fs_px * 0.55)))
    pad_r = max(16, int(math.ceil(max(adv2, float(bb[2])) + fs_px * 0.65)))
    pad_b = max(16, int(math.ceil(max(0.0, float(bb[3])) + fs_px * 0.65)))

    # Ensure even 2x canvas dimensions so 1x downsample preserves exact half-coordinate baseline alignment
    ox2 = pad_l + (pad_l % 2)
    oy2 = pad_t + (pad_t % 2)
    w2 = ox2 + pad_r + ((ox2 + pad_r) % 2)
    h2 = oy2 + pad_b + ((oy2 + pad_b) % 2)
    w1, h1 = w2 // 2, h2 // 2

    im2 = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    dr2 = ImageDraw.Draw(im2)
    dr, dg, db = _editorial_hex_to_rgb(_EDITORIAL_OLD_CRIMSON_HEX)

    if norm_cc is None:
        dr2.text((ox2, oy2), shaped, font=pil_2x, fill=(dr, dg, db, 255), anchor="ls", **kw)
        arr2 = np.asarray(im2, dtype=np.float32) * np.float32(1.0 / 255.0)
        arr2[:, :, :3] *= arr2[:, :, 3:4]
    elif is_rtl:
        dr2.text((ox2, oy2), shaped, font=pil_2x, fill=(255, 255, 255, 255), anchor="ls", **kw)
        arr2 = np.asarray(im2, dtype=np.float32) * np.float32(1.0 / 255.0)
        word_x_right = ox2 + float(bb[2])
        drawn_bw = max(1.0, float(bb[2] - bb[0]))
        cum = _editorial_compute_char_x_bounds_pil(disp, True, pil_2x, drawn_bw, has_raqm)
        col_rgb = np.empty((h2, w2, 3), dtype=np.float32)
        col_rgb[:, :, 0] = dr / 255.0
        col_rgb[:, :, 1] = dg / 255.0
        col_rgb[:, :, 2] = db / 255.0
        vis_i = [i for i in range(len(disp)) if (cum[i + 1] - cum[i]) > 0.01] or ([0] if disp else [])
        first_v, last_v = (vis_i[0], vis_i[-1]) if vis_i else (0, 0)
        for i in vis_i:
            cr, cg, cb = _editorial_hex_to_rgb(norm_cc[i] or _EDITORIAL_OLD_CRIMSON_HEX)
            ix0 = 0 if i == last_v else max(0, min(w2, int(round(word_x_right - cum[i + 1]))))
            ix1 = w2 if i == first_v else max(0, min(w2, int(round(word_x_right - cum[i]))))
            if ix1 > ix0:
                col_rgb[:, ix0:ix1, 0] = cr / 255.0
                col_rgb[:, ix0:ix1, 1] = cg / 255.0
                col_rgb[:, ix0:ix1, 2] = cb / 255.0
        arr2[:, :, :3] = col_rgb * arr2[:, :, 3:4]
    else:
        xc = float(ox2)
        for i, ch in enumerate(disp):
            cr, cg, cb = _editorial_hex_to_rgb(norm_cc[i] or _EDITORIAL_OLD_CRIMSON_HEX)
            dr2.text((xc, oy2), ch, font=pil_2x, fill=(cr, cg, cb, 255), anchor="ls")
            try:
                xc += float(pil_2x.getlength(ch))
            except Exception:
                cbb = dr2.textbbox((0, 0), ch, font=pil_2x, anchor="ls")
                xc += float(cbb[2] - cbb[0])
        arr2 = np.asarray(im2, dtype=np.float32) * np.float32(1.0 / 255.0)
        arr2[:, :, :3] *= arr2[:, :, 3:4]

    if cv2_mod is not None:
        arr1 = cv2_mod.resize(arr2, (w1, h1), interpolation=cv2_mod.INTER_AREA)
    else:
        arr1 = arr2.reshape(h1, 2, w1, 2, 4).mean(axis=(1, 3))
    return {
        "rgba": np.ascontiguousarray(arr1),
        "w": w1,
        "h": h1,
        "ox": ox2 // 2,
        "oy": oy2 // 2,
        "adv": adv2 * 0.5,
    }


def _editorial_build_old_layout(W: int, H: int, cues: list[dict], fonts: dict, cv2_mod=None) -> dict:
    """Computes Mode 6 (Old Crimson Script) Two-Line Accumulation Static Grid (ZERO Reflow) & pre-rasterizes all sprites."""
    raw_groups = []
    ci = 0
    while ci < len(cues):
        c1 = cues[ci]
        w1 = c1.get("words") or _editorial_build_uniform_words(str(c1.get("text") or ""), float(c1["start"]), float(c1["end"]))
        if not w1:
            ci += 1
            continue
        rtl1 = bool(_XP_HAS_ARABIC_CHARS_RX.search(str(c1.get("text") or "")))
        m1 = str(c1.get("mode") or "roll").lower()

        if m1 != "interrupt" and len(w1) >= 6:
            pair = _editorial_style_split_words_balanced(w1, 2)
            raw_groups.append({
                "lines": [{"words": ln, "is_rtl": rtl1} for ln in pair],
                "start": float(c1["start"]),
                "end": float(c1["end"]),
                "is_rtl": rtl1,
            })
            ci += 1
            continue

        if m1 != "interrupt" and len(w1) <= 5 and (ci + 1) < len(cues):
            c2 = cues[ci + 1]
            w2 = c2.get("words") or _editorial_build_uniform_words(str(c2.get("text") or ""), float(c2["start"]), float(c2["end"]))
            rtl2 = bool(_XP_HAS_ARABIC_CHARS_RX.search(str(c2.get("text") or "")))
            m2 = str(c2.get("mode") or "roll").lower()
            gap = float(c2["start"]) - float(c1["end"])
            if w2 and m2 != "interrupt" and len(w2) <= 5 and rtl1 == rtl2 and gap <= 2.2:
                raw_groups.append({
                    "lines": [{"words": w1, "is_rtl": rtl1}, {"words": w2, "is_rtl": rtl2}],
                    "start": float(c1["start"]),
                    "end": max(float(c1["end"]), float(c2["end"])),
                    "is_rtl": rtl1,
                })
                ci += 2
                continue

        raw_groups.append({
            "lines": [{"words": w1, "is_rtl": rtl1}],
            "start": float(c1["start"]),
            "end": float(c1["end"]),
            "is_rtl": rtl1,
        })
        ci += 1

    blocks = []
    active_left_safe = 0.088 * W
    active_right_safe = 0.912 * W
    max_allowed_w = 0.78 * W
    sp_cache = {}

    for gi, grp in enumerate(raw_groups):
        next_grp = raw_groups[gi + 1] if (gi + 1 < len(raw_groups)) else None
        gap_next = max(0.0, float(next_grp["start"]) - float(grp["end"])) if next_grp else 1.0
        exit_dur = min(0.07, max(0.025, gap_next * 0.45))

        cap_h = 0.142 * H
        fs_ratio = 1.18 if grp["is_rtl"] else 1.15
        line_formatted = [
            {"is_rtl": ln["is_rtl"], "words": ln["words"], "disps": _editorial_old_format_phrase_words(ln["words"], ln["is_rtl"])}
            for ln in grp["lines"]
        ]

        def _meas_all(c_h):
            fs_l = c_h * fs_ratio
            sp_w = fs_l * (0.28 if grp["is_rtl"] else 0.24)
            out = []
            for lf in line_formatted:
                ws = [_editorial_old_measure_text(d, lf["is_rtl"], fs_l, fonts) for d in lf["disps"]]
                tot_w = sum(ws) + sp_w * max(0, len(ws) - 1)
                out.append({"ws": ws, "total_w": tot_w, "sp_w": sp_w, "fs": fs_l})
            return out

        meas = _meas_all(cap_h)
        max_line_w = max((m["total_w"] for m in meas), default=1.0)
        if max_line_w > max_allowed_w:
            cap_h *= (max_allowed_w / max_line_w)
            meas = _meas_all(cap_h)

        final_max_w = max((m["total_w"] for m in meas), default=1.0)
        anchor_left = 0.26 * W
        if (not grp["is_rtl"]) and (anchor_left + final_max_w > active_right_safe):
            anchor_left = max(active_left_safe, active_right_safe - final_max_w)
        anchor_right = 0.74 * W
        if grp["is_rtl"] and (anchor_right - final_max_w < active_left_safe):
            anchor_right = min(active_right_safe, active_left_safe + final_max_w)

        baselines = [0.43 * H, 0.64 * H] if len(line_formatted) >= 2 else [0.54 * H]
        placed_words = []

        for li, lf in enumerate(line_formatted):
            lm = meas[li]
            base_y = baselines[li]
            if lf["is_rtl"]:
                x_cur = anchor_right - (0.005 * W if li == 1 else 0.0)
                for wi, w_obj in enumerate(lf["words"]):
                    ww = lm["ws"][wi]
                    x_cur -= ww
                    disp = lf["disps"][wi]
                    w_start = float(w_obj.get("start", grp["start"]))
                    w_end = float(w_obj.get("end", grp["end"]))
                    w_dur = max(0.08, w_end - w_start)
                    cc = w_obj.get("char_colors")
                    norm_cc = _editorial_sanitize_char_colors(cc, len(disp), default_hex=_EDITORIAL_OLD_CRIMSON_HEX)
                    ck = (disp, True, int(round(lm["fs"] * 2.0)), tuple(norm_cc) if norm_cc else None)
                    sp = sp_cache.get(ck)
                    if sp is None:
                        sp = _editorial_old_rasterize_flat_text(disp, True, lm["fs"], fonts, char_colors=cc, cv2_mod=cv2_mod)
                        sp_cache[ck] = sp
                    placed_words.append({
                        "disp": disp,
                        "start": w_start,
                        "end": w_end,
                        "fade_dur": max(0.12, min(0.24, w_dur * 0.55)),
                        "x_left": x_cur,
                        "baseline_y": base_y,
                        "sprite": sp,
                    })
                    x_cur -= lm["sp_w"]
            else:
                x_cur = anchor_left + (0.005 * W if li == 1 else 0.0)
                for wi, w_obj in enumerate(lf["words"]):
                    ww = lm["ws"][wi]
                    disp = lf["disps"][wi]
                    w_start = float(w_obj.get("start", grp["start"]))
                    w_end = float(w_obj.get("end", grp["end"]))
                    w_dur = max(0.08, w_end - w_start)
                    cc = w_obj.get("char_colors")
                    norm_cc = _editorial_sanitize_char_colors(cc, len(disp), default_hex=_EDITORIAL_OLD_CRIMSON_HEX)
                    ck = (disp, False, int(round(lm["fs"] * 2.0)), tuple(norm_cc) if norm_cc else None)
                    sp = sp_cache.get(ck)
                    if sp is None:
                        sp = _editorial_old_rasterize_flat_text(disp, False, lm["fs"], fonts, char_colors=cc, cv2_mod=cv2_mod)
                        sp_cache[ck] = sp
                    placed_words.append({
                        "disp": disp,
                        "start": w_start,
                        "end": w_end,
                        "fade_dur": max(0.12, min(0.24, w_dur * 0.55)),
                        "x_left": x_cur,
                        "baseline_y": base_y,
                        "sprite": sp,
                    })
                    x_cur += ww + lm["sp_w"]

        blocks.append({
            "start": grp["start"],
            "end": grp["end"],
            "exit_dur": exit_dur,
            "line_count": len(line_formatted),
            "words": placed_words,
        })

    return {"blocks": blocks}


_EDITORIAL_MODES_11_18 = (
    "whip",
    "crayon",
    "kinescope",
    "chrome80",
    "holo3d",
    "botanical",
    "noir_rays",
    "void_shatter",
    "nebula_pts",
    "cli_lowpoly",
    "chalk_tunnel",
    "alien_crt",
)

_EDITORIAL_EXTENDED_STYLE_MODES = ("ethereal", "old") + _EDITORIAL_MODES_11_18

_EDITORIAL_STYLE_MODE_LABELS = {
    "ethereal": "Ethereal Glow (الوهج الغازي المتدرج)",
    "old": "Old (الخط اليدوي القرمزي)",
    "whip": "Whip-Pan (الخط اليدوي العفوي بحركة الكاميرا السريعة)",
    "crayon": "Crayon Cel (الرسم الشمعي الإطاري متعدد الخطوط)",
    "kinescope": "Kinescope (ترجمة التلفاز الكلاسيكي بالأبيض والأسود)",
    "chrome80": "Chrome VHS (الكروم الثمانيني وتوهج شريط VHS)",
    "holo3d": "Holo Brutalist 3D (الكولاج الهولوغرافي ثلاثي الأبعاد)",
    "botanical": "Cel-Botanical Datamosh (الكولاج النباتي والورق المقطوع)",
    "noir_rays": "Noir Volumetric Rays (الأشعة السينمائية والضباب الدخاني)",
    "void_shatter": "Monochrome Void Shatter (الفراغ الصناعي والتحطم المضلع)",
    "nebula_pts": "2.39:1 Volumetric Nebula (سحابة النقاط الكونية ثلاثية الأبعاد)",
    "cli_lowpoly": "CLI vs Brush Low-Poly (الطرفية مقابل الفرشاة في عالم مضلع)",
    "chalk_tunnel": "Pastel Chalkboard Tunnel (سبورة الباستيل ونفق المثلثات)",
    "alien_crt": "Alien CRT & Plasma Sphere (تلفاز الفضاء ومصفوفة ASCII)",
}

_EDITORIAL_STYLE_FONT_REMOTE_KEYS = (
    ("road_rage", "styleFontRoadRage"),
    ("bebas_neue", "styleFontBebasNeue"),
    ("dawning", "styleFontDawning"),
    ("aref_ruqaa", "styleFontArefRuqaa"),
    ("reenie_beanie", "styleFontReenieBeanie"),
    ("waiting_sunrise", "styleFontWaitingSunrise"),
    ("comic_bold", "styleFontComicBold"),
    ("ultra_cond_black", "styleFontUltraCondBlack"),
    ("wide_heavy", "styleFontWideHeavy"),
    ("condensed_bold", "styleFontCondensedBold"),
    ("noto_serif_bold", "styleFontNotoSerifBold"),
    ("tech_mono", "styleFontTechMono"),
    ("geo_monoline", "styleFontGeoMonoline"),
    ("art_deco_geo", "styleFontArtDecoGeo"),
    ("quicksand_bold", "styleFontQuicksandBold"),
    ("arabic_cond_bold", "styleFontArabicCondBold"),
    ("arabic_heavy", "styleFontArabicHeavy"),
)

_EDITORIAL_MODE_REQUIRED_STYLE_FONTS = {
    "ethereal": ("road_rage", "bebas_neue", "aref_ruqaa"),
    "old": ("dawning", "aref_ruqaa"),
    "whip": ("reenie_beanie", "waiting_sunrise", "aref_ruqaa"),
    "crayon": ("bebas_neue", "comic_bold", "noto_serif_bold", "road_rage", "quicksand_bold", "aref_ruqaa", "arabic_heavy"),
    "kinescope": ("condensed_bold", "bebas_neue", "arabic_cond_bold", "arabic_heavy"),
    "chrome80": ("wide_heavy", "road_rage", "arabic_heavy", "aref_ruqaa"),
    "holo3d": ("ultra_cond_black", "tech_mono", "condensed_bold", "arabic_cond_bold", "arabic_heavy"),
    "botanical": ("noto_serif_bold", "bebas_neue", "dawning", "aref_ruqaa", "arabic_heavy"),
    "noir_rays": ("art_deco_geo", "geo_monoline", "noto_serif_bold", "arabic_cond_bold", "arabic_heavy"),
    "void_shatter": ("wide_heavy", "condensed_bold", "tech_mono", "arabic_heavy", "arabic_cond_bold"),
    "nebula_pts": ("ultra_cond_black", "bebas_neue", "geo_monoline", "arabic_heavy", "arabic_cond_bold"),
    "cli_lowpoly": ("tech_mono", "road_rage", "condensed_bold", "aref_ruqaa", "arabic_cond_bold"),
    "chalk_tunnel": ("quicksand_bold", "ultra_cond_black", "bebas_neue", "geo_monoline", "arabic_heavy", "arabic_cond_bold"),
    "alien_crt": ("tech_mono", "wide_heavy", "ultra_cond_black", "condensed_bold", "arabic_heavy", "arabic_cond_bold"),
}



def _ed_py_clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else (hi if v > hi else float(v))


def _ed_py_lerp(a: float, b: float, u: float) -> float:
    return float(a) + (float(b) - float(a)) * float(u)


def _ed_py_cubic_bezier(x1: float, y1: float, x2: float, y2: float, u: float) -> float:
    x = _ed_py_clamp(u, 0.0, 1.0)
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    cx = 3.0 * x1
    bx = 3.0 * (x2 - x1) - cx
    ax = 1.0 - cx - bx
    cy = 3.0 * y1
    by = 3.0 * (y2 - y1) - cy
    ay = 1.0 - cy - by
    s = x
    for _ in range(6):
        xs = ((ax * s + bx) * s + cx) * s - x
        if abs(xs) < 1e-5:
            break
        dx = (3.0 * ax * s + 2.0 * bx) * s + cx
        if abs(dx) < 1e-6:
            break
        s = _ed_py_clamp(s - xs / dx, 0.0, 1.0)
    return ((ay * s + by) * s + cy) * s


def _ed_py_has_arabic(s: str) -> bool:
    return bool(_XP_HAS_ARABIC_CHARS_RX.search(str(s or "")))


def _ed_py_shape_text(text: str, is_rtl: bool, pil_f=None) -> tuple[str, dict]:
    raw = str(text or "")
    if not is_rtl:
        return raw, {}
    has_raqm = _xp_has_raqm()
    fpath = ""
    if not has_raqm and pil_f is not None:
        fpath = str(getattr(pil_f, "path", "") or "")
    shaped = _xp_prepare_text_for_pil(raw, fpath) if fpath else _xp_prepare_text_for_pil(raw)
    kw = {"direction": "rtl"} if has_raqm else {}
    return shaped, kw


def _ed_py_measure_text(dr, text: str, pil_f, is_rtl: bool) -> float:
    if not text:
        return 0.0
    shaped, kw = _ed_py_shape_text(text, is_rtl, pil_f)
    try:
        return max(1.0, float(pil_f.getlength(shaped, **kw)))
    except Exception:
        try:
            bb = dr.textbbox((0, 0), shaped, font=pil_f)
            return max(1.0, float(bb[2] - bb[0]))
        except Exception:
            return max(1.0, float(len(shaped) * 10))


def _ed_py_draw_text_aligned(
    dr,
    x: float,
    y: float,
    text: str,
    pil_f,
    fill,
    is_rtl: bool = False,
    align: str = "center",
    valign: str = "middle",
    stroke_width: int = 0,
    stroke_fill=None,
):
    if not text:
        return
    shaped, kw = _ed_py_shape_text(text, is_rtl, pil_f)
    sw = max(0, int(round(stroke_width)))
    if valign == "middle" and hasattr(pil_f, "getmetrics"):
        # Exact HTML5 Canvas parity: textBaseline='middle' centers the font em-box
        # ((ascent - descent) / 2) and textAlign uses the advance width — NOT the ink bbox.
        anchor = ("l" if align == "left" else ("r" if align == "right" else "m")) + "m"
        for _kw in (kw, {}):
            try:
                dr.text(
                    (float(x), float(y)),
                    shaped,
                    font=pil_f,
                    fill=fill,
                    stroke_width=sw,
                    stroke_fill=stroke_fill if sw > 0 else None,
                    anchor=anchor,
                    **_kw,
                )
                return
            except Exception:
                continue
    try:
        bb = dr.textbbox((0, 0), shaped, font=pil_f, stroke_width=sw, **kw)
    except Exception:
        kw = {}
        try:
            bb = dr.textbbox((0, 0), shaped, font=pil_f, stroke_width=sw)
        except Exception:
            return
    if align == "left":
        tx = float(x) - float(bb[0])
    elif align == "right":
        tx = float(x) - float(bb[2])
    else:
        tx = float(x) - (float(bb[0]) + float(bb[2])) * 0.5
    if valign == "top":
        ty = float(y) - float(bb[1])
    elif valign == "bottom":
        ty = float(y) - float(bb[3])
    else:
        ty = float(y) - (float(bb[1]) + float(bb[3])) * 0.5
    dr.text(
        (tx, ty),
        shaped,
        font=pil_f,
        fill=fill,
        stroke_width=sw,
        stroke_fill=stroke_fill if sw > 0 else None,
        **kw,
    )


def _ed_py_get_canvas(chunk_state: dict, key: str, w: int, h: int):
    from PIL import Image, ImageDraw

    im = chunk_state.get(key)
    if im is None or im.size != (w, h):
        im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        chunk_state[key] = im
    else:
        im.paste((0, 0, 0, 0), (0, 0, w, h))
    return im, ImageDraw.Draw(im)


def _ed_py_composite_pil_onto_f32(frame_f32: "np.ndarray", pil_im, alpha_mul: float = 1.0):
    import numpy as np

    if alpha_mul <= 0.002:
        return
    bb = pil_im.getbbox()
    if not bb:
        return
    dh, dw = frame_f32.shape[:2]
    x0 = max(0, min(dw, int(bb[0])))
    y0 = max(0, min(dh, int(bb[1])))
    x1 = max(0, min(dw, int(bb[2])))
    y1 = max(0, min(dh, int(bb[3])))
    if x1 <= x0 or y1 <= y0:
        return
    crop = pil_im if (x0 == 0 and y0 == 0 and x1 == dw and y1 == dh) else pil_im.crop((x0, y0, x1, y1))
    arr = np.asarray(crop, dtype=np.float32)
    a = arr[:, :, 3:4] * np.float32(float(alpha_mul) / 255.0)
    dst = frame_f32[y0:y1, x0:x1]
    dst *= (np.float32(1.0) - a)
    dst += arr[:, :, :3] * a


def _ed_py_sample_audio_reactive(t: float, ctx_obj: dict) -> dict:
    import numpy as np

    tt = max(0.0, float(t))
    cfg = ctx_obj["cfg"]
    gain = _ed_py_clamp(float(cfg.get("coverBeatIntensity", 1.0) or 1.0), 0.15, 2.40) if _xp_bool(cfg.get("coverBeatEnabled", False)) else 1.0
    beat_arrays = ctx_obj.get("beat_arrays")
    if beat_arrays is not None:
        sfps = float(beat_arrays["fps"])

        def _samp(arr: "np.ndarray", ts: float) -> float:
            n = arr.shape[0]
            if n < 2:
                return 0.0
            pos = max(0.0, ts * sfps)
            i0 = int(pos)
            if i0 >= n - 1:
                return _ed_py_clamp(float(arr[n - 1]), 0.0, 1.0)
            frac = pos - i0
            return _ed_py_clamp(float(arr[i0]) * (1.0 - frac) + float(arr[i0 + 1]) * frac, 0.0, 1.0)

        bass_r = _samp(beat_arrays["bass"], tt)
        rms_r = _samp(beat_arrays["rms"], tt)
        onset_r = _samp(beat_arrays["onset"], tt)
        flux_r = _samp(beat_arrays["flux"], tt)
        bass = _ed_py_clamp((max(0.0, (bass_r - 0.06) / 0.94) ** 1.18) * gain, 0.0, 1.35)
        rms = _ed_py_clamp(rms_r * (0.85 + 0.15 * gain), 0.0, 1.25)
        onset = _ed_py_clamp((max(0.0, (onset_r - 0.08) / 0.92) ** 1.15) * gain, 0.0, 1.35)
        flux = _ed_py_clamp(flux_r * gain, 0.0, 1.25)
        pulse = _ed_py_clamp(max(bass * 0.88, onset * 0.95, bass * 0.55 + flux * 0.45), 0.0, 1.25)
        energy = _ed_py_clamp(rms * 0.62 + pulse * 0.38, 0.0, 1.25)
        return {
            "has_audio": True,
            "bass": bass,
            "rms": rms,
            "onset": onset,
            "flux": flux,
            "pulse": pulse,
            "energy": energy,
            "on_beat": bool(pulse > 0.52 or onset > 0.48),
        }

    word_hit = 0.0
    vocal_env = 0.0
    for c in ctx_obj["cues"]:
        if tt < c["start"] - 0.05 or tt > c["end"] + 0.22:
            continue
        ve = _editorial_smoothstep(c["start"] - 0.04, c["start"] + 0.06, tt) * (
            1.0 - _editorial_smoothstep(c["end"] - 0.04, c["end"] + 0.18, tt)
        )
        if ve > vocal_env:
            vocal_env = ve
        ws = c.get("words") or []
        if ws:
            for w in ws:
                dt_w = tt - float(w.get("start", c["start"]))
                if 0.0 <= dt_w < 0.24:
                    wh = math.exp(-dt_w * 14.0)
                    if wh > word_hit:
                        word_hit = wh
        else:
            dt_w = tt - float(c["start"])
            if 0.0 <= dt_w < 0.28:
                wh = math.exp(-dt_w * 11.0)
                if wh > word_hit:
                    word_hit = wh
    beat_phase = (tt * 2.06) % 1.0
    kick = math.exp(-beat_phase * 6.5) * (0.42 + 0.58 * vocal_env)
    bass = _ed_py_clamp((kick * 0.72 + word_hit * 0.42) * gain, 0.0, 1.15)
    onset = _ed_py_clamp(max(word_hit * 0.92, kick * 0.55) * gain, 0.0, 1.15)
    rms = _ed_py_clamp((0.18 + 0.56 * vocal_env + 0.24 * kick) * gain, 0.0, 1.10)
    flux = _ed_py_clamp((0.14 + 0.48 * word_hit + 0.28 * abs(math.sin(tt * 9.5)) * vocal_env) * gain, 0.0, 1.10)
    pulse = _ed_py_clamp(max(bass, onset * 0.9), 0.0, 1.15)
    energy = _ed_py_clamp(rms * 0.62 + pulse * 0.38, 0.0, 1.15)
    return {
        "has_audio": False,
        "bass": bass,
        "rms": rms,
        "onset": onset,
        "flux": flux,
        "pulse": pulse,
        "energy": energy,
        "on_beat": bool(pulse > 0.52 or onset > 0.48),
    }


def _ed_py_get_cue_words(cue: dict) -> list[dict]:
    ws = cue.get("words")
    if isinstance(ws, list) and ws:
        return ws
    return _editorial_build_uniform_words(str(cue.get("text") or ""), float(cue["start"]), float(cue["end"]))


# ============================================================================
# PYTHON MP4 EXPORT — MODE 11: HOLOGRAPHIC BRUTALIST 3D (`holo3d`)
# ============================================================================
def _ed_py_holo_foil_u8(t: float, beat_pulse: float, sz: int = 160) -> "np.ndarray":
    import numpy as np

    u = np.linspace(0.0, 1.0, sz, dtype=np.float32)
    yy, xx = np.meshgrid(u, u, indexing="ij")
    ang = t * 0.95
    proj = xx * math.cos(ang) + yy * math.sin(ang) + t * 0.35 + beat_pulse * 0.18
    w1 = 0.5 + 0.5 * np.sin(proj * 7.5)
    w2 = 0.5 + 0.5 * np.cos((xx - yy) * 6.2 - t * 1.3)
    r = 164.0 * w1 + 234.0 * (1.0 - w1) * 0.72 + 55.0 * w2
    g = 244.0 * w1 + 168.0 * (1.0 - w1) * 0.78 + 38.0 * w2
    b = 255.0 * (0.82 + 0.18 * np.maximum(w1, w2))
    rgb = np.stack([np.clip(r, 0.0, 255.0), np.clip(g, 0.0, 255.0), np.clip(b, 0.0, 255.0)], axis=-1)
    return rgb.astype(np.uint8)


def _ed_py_holo_word_sprite(
    chunk_cache: dict,
    fonts: dict,
    raw_text: str,
    style_mode: str,
    fill_rgb: tuple[int, int, int],
    cap_h: float,
    is_rtl: bool,
    sx_override: float,
    foil_u8: "np.ndarray",
) -> dict:
    from PIL import Image, ImageDraw
    import numpy as np

    disp = str(raw_text or "").strip()
    if not is_rtl:
        disp = disp.upper()
    if not disp:
        disp = " "
    sx = sx_override if sx_override > 0.0 else (0.96 if is_rtl else 0.68)
    base_key = ("holo_mask", disp, style_mode == "hollow", int(round(cap_h)), round(sx, 2), is_rtl)
    mask_entry = chunk_cache.get(base_key)
    if mask_entry is None:
        fs = max(14, int(round(cap_h * (1.25 if is_rtl else 1.34))))
        f_path = fonts["arabic_cond_bold"] if is_rtl else fonts["ultra_cond_black"]
        pil_f = _xp_get_pil_font(f_path, fs)
        tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
        base_w = max(12.0, _ed_py_measure_text(tmp_dr, disp, pil_f, is_rtl))
        pad_x = int(math.ceil(fs * 0.28 + 10))
        pad_y = int(math.ceil(fs * 0.28 + 10))
        uw = max(24, int(math.ceil(base_w + pad_x * 2)))
        ch = max(24, int(math.ceil(fs * 1.28 + pad_y * 2)))
        im_un = Image.new("RGBA", (uw, ch), (0, 0, 0, 0))
        dr_un = ImageDraw.Draw(im_un)
        if style_mode == "hollow":
            sw = max(1, int(round(max(1.4, (cap_h / 220.0) * 2.1) / max(0.45, math.sqrt(sx)))))
            _ed_py_draw_text_aligned(
                dr_un, uw * 0.5, ch * 0.52, disp, pil_f,
                fill=(0, 0, 0, 0), is_rtl=is_rtl, stroke_width=sw, stroke_fill=(255, 255, 255, 255),
            )
        else:
            _ed_py_draw_text_aligned(dr_un, uw * 0.5, ch * 0.52, disp, pil_f, fill=(255, 255, 255, 255), is_rtl=is_rtl)
        cw = max(20, int(round(uw * sx)))
        im_scaled = im_un if abs(sx - 1.0) < 0.02 else im_un.resize((cw, ch), Image.Resampling.BILINEAR)
        alpha_arr = np.asarray(im_scaled, dtype=np.uint8)[:, :, 3].copy()
        mask_entry = {"alpha": alpha_arr, "w": cw, "h": ch, "raw_w": base_w * sx, "cap_h": cap_h, "disp": disp}
        if len(chunk_cache) > 280:
            chunk_cache.clear()
        chunk_cache[base_key] = mask_entry

    cw, ch = mask_entry["w"], mask_entry["h"]
    alpha_u8 = mask_entry["alpha"]
    rgba = np.zeros((ch, cw, 4), dtype=np.uint8)
    if style_mode == "holo":
        foil_im = Image.fromarray(foil_u8, mode="RGB").resize((cw, ch), Image.Resampling.BILINEAR)
        rgba[:, :, :3] = np.asarray(foil_im, dtype=np.uint8)
    else:
        rgba[:, :, 0] = fill_rgb[0]
        rgba[:, :, 1] = fill_rgb[1]
        rgba[:, :, 2] = fill_rgb[2]
    rgba[:, :, 3] = alpha_u8
    return {
        "im": Image.fromarray(rgba, mode="RGBA"),
        "w": cw,
        "h": ch,
        "raw_w": mask_entry["raw_w"],
        "cap_h": cap_h,
        "disp": disp,
    }


def _ed_py_draw_holo_hangul(dr, glyph_idx: int, cx: float, cy: float, sz: float, style_mode: str, col_rgba: tuple, stroke_w: float):
    hs = sz * 0.44
    st = max(2.0, sz * 0.13)
    sw = max(1, int(round(stroke_w)))

    def _rect(x0, y0, w, h):
        box = [cx + x0, cy + y0, cx + x0 + w, cy + y0 + h]
        if style_mode == "hollow":
            dr.rectangle(box, outline=col_rgba, width=sw)
        else:
            dr.rectangle(box, fill=col_rgba)

    g = glyph_idx % 6
    if g == 0:
        _rect(-st * 0.6, -hs, st * 1.2, st * 0.85)
        _rect(-hs * 0.82, -hs + st * 0.95, hs * 1.64, st * 0.9)
        pts = [
            (cx - st * 0.4, cy - hs + st * 1.8),
            (cx - hs * 0.78, cy + hs * 0.12),
            (cx - hs * 0.78 + st * 1.1, cy + hs * 0.12),
            (cx, cy - hs + st * 2.5),
            (cx + hs * 0.78 - st * 1.1, cy + hs * 0.12),
            (cx + hs * 0.78, cy + hs * 0.12),
            (cx + st * 0.4, cy - hs + st * 1.8),
        ]
        if style_mode == "hollow":
            dr.polygon(pts, outline=col_rgba, width=sw)
        else:
            dr.polygon(pts, fill=col_rgba)
        _rect(-st * 0.55, hs * 0.18, st * 1.1, hs * 0.46)
        _rect(-hs * 0.95, hs * 0.62, hs * 1.90, st * 0.95)
    elif g == 1:
        _rect(-hs * 0.92, -hs * 0.92, st * 0.9, hs * 0.95)
        _rect(-hs * 0.16, -hs * 0.92, st * 0.9, hs * 0.95)
        _rect(-hs * 0.92, -hs * 0.48, hs * 0.85, st * 0.75)
        _rect(-hs * 0.92, -st * 0.15, hs * 0.85, st * 0.75)
        _rect(hs * 0.52, -hs * 0.95, st * 1.05, hs * 1.08)
        _rect(-hs * 0.65, hs * 0.25, hs * 1.30, st * 0.75)
        _rect(-hs * 0.82, hs * 0.66, hs * 1.64, st * 0.82)
    elif g == 2:
        _rect(-hs * 0.92, -hs * 0.78, hs * 1.08, st * 0.95)
        _rect(-hs * 0.92, hs * 0.52, hs * 1.08, st * 0.95)
        _rect(-hs * 0.92, -hs * 0.78, st * 0.95, hs * 1.35)
        _rect(-hs * 0.92 + hs * 1.08 - st * 0.95, -hs * 0.78, st * 0.95, hs * 1.35)
        _rect(hs * 0.54, -hs * 0.95, st * 1.08, hs * 1.90)
    elif g == 3:
        _rect(-hs * 0.94, -hs * 0.82, hs * 0.92, st * 0.82)
        _rect(-hs * 0.94 + hs * 0.92 - st * 0.82, -hs * 0.82, st * 0.82, hs * 0.72)
        _rect(-hs * 0.94, -st * 0.35, hs * 0.92, st * 0.82)
        _rect(-hs * 0.94, -st * 0.35, st * 0.82, hs * 0.95)
        _rect(-hs * 0.94, hs * 0.55, hs * 0.92, st * 0.85)
        _rect(hs * 0.22, -hs * 0.94, st * 0.85, hs * 1.88)
        _rect(hs * 0.64, -hs * 0.94, st * 0.85, hs * 1.88)
    elif g == 4:
        _rect(-hs * 0.94, -hs * 0.76, hs * 1.05, st * 0.88)
        _rect(-hs * 0.94, hs * 0.52, hs * 1.05, st * 0.88)
        _rect(-hs * 0.72, -hs * 0.76, st * 0.82, hs * 1.32)
        _rect(-hs * 0.22, -hs * 0.76, st * 0.82, hs * 1.32)
        _rect(hs * 0.38, -hs * 0.95, st * 0.98, hs * 1.90)
        _rect(hs * 0.38 + st * 0.92, -st * 0.48, hs * 0.46, st * 0.90)
    else:
        _rect(-hs * 0.78, -hs * 0.96, hs * 1.56, st * 0.78)
        _rect(-hs * 0.78, -hs * 0.96, st * 0.88, hs * 0.68)
        _rect(-hs * 0.78, -hs * 0.34, hs * 1.56, st * 0.78)
        _rect(-hs * 0.94, hs * 0.14, hs * 1.88, st * 0.78)
        r_c = hs * 0.34
        dr.ellipse(
            [cx - r_c, cy + hs * 0.68 - r_c, cx + r_c, cy + hs * 0.68 + r_c],
            outline=col_rgba,
            width=sw if style_mode == "hollow" else max(2, int(round(st * 0.82))),
        )


def _ed_py_draw_holo_skull(dr, fonts: dict, cx: float, cy: float, scale_r: float, t: float, beat_pulse: float, active_word: str, S: float):
    ry = math.sin(t * 1.45) * 0.34
    rx = math.cos(t * 1.05) * 0.13 - beat_pulse * 0.08
    cy_r, sy_r = math.cos(ry), math.sin(ry)
    cx_r, sx_r = math.cos(rx), math.sin(rx)

    def _proj(vx, vy, vz):
        x1 = vx * cy_r + vz * sy_r
        z1 = -vx * sy_r + vz * cy_r
        y2 = vy * cx_r - z1 * sx_r
        z2 = vy * sx_r + z1 * cx_r
        p = 3.4 / max(1.2, 3.4 - z2)
        return (cx + x1 * scale_r * p, cy + y2 * scale_r * p, z2, x1, y2, z2)

    verts_raw = [
        (0.00, -1.05, 0.22), (-0.68, -0.78, 0.18), (0.68, -0.78, 0.18),
        (-0.86, -0.22, 0.25), (0.86, -0.22, 0.25), (0.00, -0.42, 0.72),
        (-0.52, -0.34, 0.64), (0.52, -0.34, 0.64), (-0.72, 0.18, 0.56),
        (0.72, 0.18, 0.56), (0.00, 0.16, 0.80), (-0.18, 0.36, 0.68),
        (0.18, 0.36, 0.68), (-0.48, 0.56, 0.48), (0.48, 0.56, 0.48),
        (0.00, 0.58, 0.62), (-0.38, 0.96, 0.38), (0.38, 0.96, 0.38),
        (0.00, 1.04, 0.52),
    ]
    P = [_proj(*v) for v in verts_raw]
    faces = [
        (0, 1, 6), (0, 6, 5), (0, 5, 7), (0, 7, 2),
        (1, 3, 6), (2, 7, 4), (3, 8, 6), (4, 7, 9),
        (6, 8, 10), (7, 10, 9), (6, 5, 10), (5, 7, 10),
        (8, 13, 11), (9, 12, 14), (10, 11, 12),
        (11, 13, 15), (12, 15, 14), (13, 16, 15), (14, 15, 17),
        (16, 18, 15), (15, 18, 17),
    ]
    sorted_faces = []
    for f in faces:
        a, b, c = P[f[0]], P[f[1]], P[f[2]]
        ux, uy, uz = b[3] - a[3], b[4] - a[4], b[5] - a[5]
        wx, wy, wz = c[3] - a[3], c[4] - a[4], c[5] - a[5]
        nx = uy * wz - uz * wy
        ny = uz * wx - ux * wz
        nz = ux * wy - uy * wx
        nl = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
        nx, ny, nz = nx / nl, ny / nl, nz / nl
        if nz < 0.0:
            nx, ny, nz = -nx, -ny, -nz
        lum = _ed_py_clamp(nx * (-0.35) + ny * (-0.45) + nz * 0.82, 0.05, 1.0)
        sorted_faces.append(((a[2] + b[2] + c[2]) / 3.0, f, lum))
    sorted_faces.sort(key=lambda it: it[0])

    for _, f, lum in sorted_faces:
        a, b, c = P[f[0]], P[f[1]], P[f[2]]
        rc = int(round(_ed_py_lerp(22, 68, lum)))
        gc = int(round(_ed_py_lerp(34, 102, lum)))
        bc = int(round(_ed_py_lerp(68, 156, lum)))
        dr.polygon([(a[0], a[1]), (b[0], b[1]), (c[0], c[1])], fill=(rc, gc, bc, 255), outline=(164, 244, 255, 65))
    dr.polygon([(P[10][0], P[10][1]), (P[11][0], P[11][1]), (P[12][0], P[12][1])], fill=(11, 12, 20, 255))

    l0 = _proj(-0.42, -0.14, 0.74)
    l1 = _proj(0.42, -0.14, 0.74)
    br = _proj(0.0, -0.18, 0.78)
    lw, lh = scale_r * 0.44, scale_r * 0.25
    dr.line([(l0[0], l0[1] - lh * 0.3), (br[0], br[1]), (l1[0], l1[1] - lh * 0.3)], fill=(7, 8, 13, 255), width=max(2, int(round(3.5 * S))))
    hud_f = _xp_get_pil_font(fonts["tech_mono"], max(8, int(round(lh * 0.38))))
    for li, lc in enumerate((l0, l1)):
        sgn = -1.0 if li == 0 else 1.0
        pts = [
            (lc[0] - lw * 0.56, lc[1] - lh * 0.48),
            (lc[0] + lw * 0.56, lc[1] - lh * 0.42),
            (lc[0] + lw * (0.48 * sgn + 0.04), lc[1] + lh * 0.52),
            (lc[0] - lw * 0.50, lc[1] + lh * 0.44),
        ]
        dr.polygon(pts, fill=(14, 22, 38, 248), outline=(234, 184, 255, 240))
        slide_u = ((t * 1.9 + li * 0.35) % 1.0)
        sx0 = lc[0] - lw * 0.35 + slide_u * lw * 0.70
        dr.polygon(
            [(sx0, lc[1] - lh * 0.42), (sx0 + lw * 0.16, lc[1] - lh * 0.42), (sx0 + lw * 0.06, lc[1] + lh * 0.42), (sx0 - lw * 0.10, lc[1] + lh * 0.42)],
            fill=(164, 244, 255, 135),
        )
        _ed_py_draw_text_aligned(dr, lc[0], lc[1], (active_word or "HOLO")[:7], hud_f, (247, 251, 255, 215), False)


def _ed_py_draw_holo_crystal(dr, cx: float, cy: float, rad: float, t: float, seed: int, S: float):
    rx = t * (1.2 + (seed % 3) * 0.45) + seed
    ry = t * (1.65 + (seed % 4) * 0.32) + seed * 1.7
    crx, srx = math.cos(rx), math.sin(rx)
    cry, sry = math.cos(ry), math.sin(ry)
    raw_v = [(0, -1.45, 0), (0, 1.45, 0), (-0.62, 0, -0.52), (0.62, 0, -0.52), (0.58, 0, 0.58), (-0.58, 0, 0.58)]
    verts = []
    for vx, vy, vz in raw_v:
        x1 = vx * cry + vz * sry
        z1 = -vx * sry + vz * cry
        y2 = vy * crx - z1 * srx
        z2 = vy * srx + z1 * crx
        verts.append((cx + x1 * rad, cy + y2 * rad, z2))
    tris = [(0, 2, 3), (0, 3, 4), (0, 4, 5), (0, 5, 2), (1, 3, 2), (1, 4, 3), (1, 5, 4), (1, 2, 5)]
    order = sorted(
        [( (verts[f[0]][2] + verts[f[1]][2] + verts[f[2]][2]) / 3.0, idx, f) for idx, f in enumerate(tris)],
        key=lambda x: x[0],
    )
    cols = [(18, 22, 34, 210), (164, 244, 255, 98), (157, 140, 255, 94), (234, 184, 255, 112)]
    for _, idx, f in order:
        pts = [(verts[f[0]][0], verts[f[0]][1]), (verts[f[1]][0], verts[f[1]][1]), (verts[f[2]][0], verts[f[2]][1])]
        out_c = (247, 251, 255, 224) if (idx % 2 == 0) else (164, 244, 255, 135)
        dr.polygon(pts, fill=cols[(idx + seed) % 4], outline=out_c)


def _ed_py_draw_holo_chains(dr, W: int, H: int, t: float, beat_pulse: float, S: float):
    link_w, link_h, step_x = 34.0 * S, 17.0 * S, max(8.0, 25.0 * S)
    sw_sh = max(2, int(round(5.4 * S)))
    sw_gd = max(2, int(round(4.2 * S)))
    for y_base, phase, dir_v in ((0.145 * H, 0.0, 1.0), (0.855 * H, math.pi, -1.0)):
        cnt = int(math.ceil(W / step_x)) + 3
        x_shift = (t * 90.0 * S * dir_v) % step_x
        for i in range(-1, cnt):
            lx = i * step_x + x_shift
            u = (lx / max(1.0, float(W))) * math.pi * 3.0 + t * 3.4 * dir_v + phase
            ly = y_base + math.sin(u) * (12.0 + beat_pulse * 14.0) * S
            box_s = [lx - link_w * 0.5 + 1.5 * S, ly - link_h * 0.5 + 2.0 * S, lx + link_w * 0.5 + 1.5 * S, ly + link_h * 0.5 + 2.0 * S]
            box_g = [lx - link_w * 0.5, ly - link_h * 0.5, lx + link_w * 0.5, ly + link_h * 0.5]
            rad = max(2, int(round(link_h * 0.48)))
            dr.rounded_rectangle(box_s, radius=rad, outline=(94, 61, 8, 240), width=sw_sh)
            gold_c = (255, 244, 186, 255) if (i % 2 == 0) else (242, 193, 78, 255)
            dr.rounded_rectangle(box_g, radius=rad, outline=gold_c, width=sw_gd)


def _ed_py_draw_holo_crest_stack(dr, cx: float, cy_center: float, crest_sz: float, foil_col: tuple, S: float):
    sw = max(1, int(round(2.0 * S)))
    for k, off in enumerate((-1.25, 0.0, 1.25)):
        cy = cy_center + off * crest_sz * 1.05
        r = crest_sz * 0.5
        for sgn in (-1.0, 1.0):
            pts = [
                (cx, cy - r * 0.92),
                (cx + sgn * r * 0.34, cy - r * 0.62),
                (cx + sgn * r * 1.18, cy - r * 0.84),
                (cx + sgn * r * 0.92, cy - r * 0.24),
                (cx + sgn * r * 1.08, cy - r * 0.06),
                (cx + sgn * r * 0.58, cy + r * 0.36),
                (cx, cy + r * 0.95),
            ]
            if k == 1:
                dr.polygon(pts, fill=foil_col, outline=(247, 251, 255, 220))
            else:
                dr.polygon(pts, outline=foil_col, width=sw)
        dr.line([(cx, cy - r), (cx, cy + r)], fill=(11, 12, 16, 255), width=sw)


def _ed_py_render_holo3d_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict):
    import numpy as np

    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    cfg, cues, fonts = ctx_obj["cfg"], ctx_obj["cues"], ctx_obj["fonts"]
    total_dur = ctx_obj["total_dur"]
    ar = _ed_py_sample_audio_reactive(t, ctx_obj)
    beat_pulse = ar["pulse"]

    active_cue, active_idx = None, -1
    for i, c in enumerate(cues):
        if c["start"] - 0.04 <= t <= c["end"] + 0.16:
            active_cue = c
            active_idx = i
            break

    is_aggro = bool(active_cue and (active_cue.get("mode") == "interrupt" or (active_idx % 5 == 4)))
    is_crimson = is_aggro and (beat_pulse > 0.42 or (int(t * 8.0) % 3 == 0))
    is_violet = is_aggro and (not is_crimson) and (int(t * 6.0) % 2 == 1)

    if is_crimson:
        frame_f32[:, :, 0] = 238.0
        frame_f32[:, :, 1] = 27.0
        frame_f32[:, :, 2] = 36.0
    elif is_violet:
        frame_f32[:, :, 0] = 75.0
        frame_f32[:, :, 1] = 20.0
        frame_f32[:, :, 2] = 156.0

    ht_mask = ctx_obj["holo_halftone"]
    frame_f32 *= (np.float32(1.0) - ht_mask)
    frame_f32 += np.array([247.0, 251.0, 255.0], dtype=np.float32)[None, None, :] * ht_mask

    foil_u8 = _ed_py_holo_foil_u8(t, beat_pulse, 144)
    foil_mid = tuple(int(v) for v in foil_u8[72, 72]) + (235,)
    im, dr = _ed_py_get_canvas(chunk_state, "holo_main", W, H)
    sp_cache = chunk_state.setdefault("holo_sp_cache", {})

    f_out = ctx_obj["fade_out_sec"]
    t_outro_start = ctx_obj["t_outro_start"]
    in_outro = bool(f_out > 0.05 and t >= t_outro_start)
    intro_win = ctx_obj["intro_win"]
    arch_idx = (active_idx % 4) if active_idx >= 0 else 0
    active_word_hud = "--"

    # Sinusoidal background text wall
    if (not is_crimson) and (arch_idx == 3 or active_cue is None):
        wall_w = str(active_cue["text"] if active_cue else "HOLOGRAPHIC // CYBER").upper()
        wf = _xp_get_pil_font(fonts["ultra_cond_black"], max(16, int(round(46 * S))))
        for r in range(8):
            wy = ((r + 0.5) / 8.0) * H
            dx = math.sin(t * 2.6 + r * 0.85) * 68.0 * S * (1.0 + beat_pulse * 0.6)
            _ed_py_draw_text_aligned(
                dr, W * 0.5 + dx, wy, f"{wall_w}   {wall_w}", wf,
                fill=(0, 0, 0, 0), is_rtl=False, stroke_width=max(1, int(round(1.3 * S))), stroke_fill=(164, 244, 255, 38),
            )

    _ed_py_draw_holo_chains(dr, W, H, t, beat_pulse, S)

    if arch_idx == 0 or active_cue is None:
        _ed_py_draw_holo_crest_stack(dr, W * 0.12, H * 0.50, 96.0 * S, foil_mid, S)
        _ed_py_draw_holo_crest_stack(dr, W * 0.88, H * 0.50, 96.0 * S, foil_mid, S)
    if arch_idx in (1, 3):
        sk_x = W * (0.80 if arch_idx == 1 else 0.50)
        sk_sc = (168.0 if arch_idx == 3 else 132.0) * S * (1.0 + beat_pulse * 0.06)
        tk_w = str(active_cue["text"]).split()[0].upper() if (active_cue and active_cue.get("text")) else "CYBER"
        _ed_py_draw_holo_skull(dr, fonts, sk_x, H * 0.50, sk_sc, t, beat_pulse, tk_w, S)
    if arch_idx == 2:
        px, py, pw, ph = W * 0.74, H * 0.24, W * 0.19, H * 0.50
        dr.rectangle([px, py, px + pw, py + ph], fill=(14, 16, 24, 224), outline=foil_mid, width=max(1, int(round(2.0 * S))))
        mx, my, mr = px + pw * 0.5, py + ph * 0.56, min(pw, ph) * 0.34
        sway = math.sin(t * 1.8) * mr * 0.10
        dr.ellipse([mx + sway - mr * 0.34, my - mr * 1.16, mx + sway + mr * 0.34, my - mr * 0.28], fill=foil_mid)
        dr.polygon(
            [
                (mx - mr * 0.16 + sway * 0.5, my - mr * 0.30),
                (mx + mr * 0.16 + sway * 0.5, my - mr * 0.30),
                (mx + mr * 0.98, my + mr * 0.16),
                (mx + mr * 0.78, my + mr * 0.92),
                (mx - mr * 0.78, my + mr * 0.92),
                (mx - mr * 0.98, my + mr * 0.16),
            ],
            fill=foil_mid,
        )
        hf_pip = _xp_get_pil_font(fonts["tech_mono"], max(8, int(round(10.5 * S))))
        _ed_py_draw_text_aligned(dr, px + 6 * S, py + 6 * S, "PIP//CHROME.04", hf_pip, (247, 251, 255, 245), False, align="left", valign="top")

    for sh in range(5):
        sx = W * (0.12 + 0.76 * _editorial_style_hash01(sh * 173 + 19)) + math.sin(t * 0.9 + sh * 2.1) * 34.0 * S
        sy = H * (0.22 + 0.56 * _editorial_style_hash01(sh * 281 + 43)) + math.cos(t * 1.1 + sh * 1.7) * 26.0 * S
        s_rad = (24.0 + (sh % 3) * 12.0) * S * (1.0 + beat_pulse * 0.14)
        _ed_py_draw_holo_crystal(dr, sx, sy, s_rad, t, sh + 1, S)

    # Opening Title Lockup
    if intro_win and intro_win["start"] <= t <= intro_win["end"]:
        u_in = _ed_py_cubic_bezier(0.9, 0.0, 0.1, 1.0, _ed_py_clamp((t - intro_win["start"]) / 0.38, 0.0, 1.0))
        u_out = _ed_py_clamp((t - (intro_win["end"] - 0.26)) / 0.26, 0.0, 1.0)
        is_rtl = _ed_py_has_arabic(intro_win["title"])
        cap_h = 0.24 * H
        sp = _ed_py_holo_word_sprite(sp_cache, fonts, intro_win["title"], "holo", (255, 255, 255), cap_h, is_rtl, 0.0, foil_u8)
        if sp["raw_w"] > W * 0.82:
            sp = _ed_py_holo_word_sprite(sp_cache, fonts, intro_win["title"], "holo", (255, 255, 255), cap_h * ((W * 0.82) / sp["raw_w"]), is_rtl, 0.0, foil_u8)
        gap_y = (1.0 - u_in + u_out) * 0.08 * H + 0.025 * H
        hh = sp["h"] // 2
        top_im = sp["im"].crop((0, 0, sp["w"], hh))
        bot_im = sp["im"].crop((0, hh, sp["w"], sp["h"]))
        im.alpha_composite(top_im, (int(round(W * 0.5 - sp["w"] * 0.5)), int(round(H * 0.5 - hh - gap_y))))
        im.alpha_composite(bot_im, (int(round(W * 0.5 - sp["w"] * 0.5)), int(round(H * 0.5 + gap_y))))
        _ed_py_draw_holo_hangul(dr, 0, W * 0.20, H * 0.42, 62.0 * S, "hollow", (164, 244, 255, 235), 2.0 * S)
        _ed_py_draw_holo_hangul(dr, 1, W * 0.20, H * 0.58, 62.0 * S, "solid", foil_mid, 2.0 * S)
        active_word_hud = sp["disp"]

    # Active Lyric Cue (4 Archetypes)
    if active_cue and not in_outro:
        raw_words = _ed_py_get_cue_words(active_cue)
        is_rtl = _ed_py_has_arabic(active_cue["text"])
        cur_w_idx = 0
        for i, w in enumerate(raw_words):
            if t >= float(w.get("start", active_cue["start"])) - 0.02:
                cur_w_idx = i
        cur_w = raw_words[cur_w_idx]
        cur_str = str(cur_w.get("text") or "").strip()
        active_word_hud = cur_str if is_rtl else cur_str.upper()

        fg_rgb = (11, 12, 16) if is_crimson else (247, 251, 255)
        st_rgb = (247, 251, 255) if is_crimson else (164, 244, 255)
        u_cue_in = _ed_py_clamp((t - active_cue["start"]) / 0.16, 0.0, 1.0)

        if 0.01 < u_cue_in < 0.98:
            x_sw = _ed_py_lerp(-0.12 * W, 1.12 * W, _ed_py_cubic_bezier(0.9, 0.0, 0.1, 1.0, u_cue_in))
            for ki in range(7):
                ky = ((ki + 0.5) / 7.0) * H
                kx = x_sw + ((ki % 2) * 32.0 - 16.0) * S
                kw_b, kh_b = 68.0 * S, 18.0 * S
                dr.polygon(
                    [(kx + kw_b * 0.65, ky), (kx - kw_b * 0.18, ky - kh_b * 0.55), (kx - kw_b * 0.38, ky), (kx - kw_b * 0.18, ky + kh_b * 0.55)],
                    fill=(230, 230, 235, 255), outline=(11, 12, 16, 255),
                )

        if arch_idx == 0:
            hero_txt = active_cue["text"] if len(raw_words) <= 2 else cur_str
            hero_ch = (0.42 if (len(raw_words) == 1 and len(hero_txt) <= 6) else 0.25) * H
            st_mode = "solid" if is_crimson else "holo"
            sp = _ed_py_holo_word_sprite(sp_cache, fonts, hero_txt, st_mode, fg_rgb, hero_ch, is_rtl, 0.0, foil_u8)
            if sp["raw_w"] > W * 0.80:
                hero_ch *= (W * 0.80) / sp["raw_w"]
                sp = _ed_py_holo_word_sprite(sp_cache, fonts, hero_txt, st_mode, fg_rgb, hero_ch, is_rtl, 0.0, foil_u8)
            w_dur = max(0.18, float(cur_w.get("end", active_cue["end"])) - float(cur_w.get("start", active_cue["start"])))
            u_word = _ed_py_clamp((t - float(cur_w.get("start", active_cue["start"]))) / w_dur, 0.0, 1.0)
            split_open = _ed_py_cubic_bezier(0.9, 0.0, 0.1, 1.0, _ed_py_clamp(u_word * 2.4, 0.0, 1.0))
            gap_half = split_open * (0.058 * H + beat_pulse * 12.0 * S)
            hh = sp["h"] // 2
            im.alpha_composite(sp["im"].crop((0, 0, sp["w"], hh)), (int(round(W * 0.5 - sp["w"] * 0.5)), int(round(H * 0.5 - hh - gap_half))))
            im.alpha_composite(sp["im"].crop((0, hh, sp["w"], sp["h"])), (int(round(W * 0.5 - sp["w"] * 0.5)), int(round(H * 0.5 + gap_half))))
            if split_open > 0.25:
                band_y0 = int(round(H * 0.5 - gap_half * 0.78))
                band_y1 = int(round(H * 0.5 + gap_half * 0.78))
                dr.rectangle([W * 0.18, band_y0, W * 0.82, band_y1], fill=(230, 230, 235, 240) if is_crimson else (11, 12, 16, 232))
                sub_sp = _ed_py_holo_word_sprite(
                    sp_cache, fonts, active_cue["text"], "solid",
                    (11, 12, 16) if is_crimson else (164, 244, 255),
                    max(22.0 * S, gap_half * 1.02), is_rtl, 1.0 if is_rtl else 0.92, foil_u8,
                )
                slide_dx = (1.0 - split_open) * 90.0 * S
                im.alpha_composite(sub_sp["im"], (int(round(W * 0.5 - sub_sp["w"] * 0.5 + slide_dx)), int(round(H * 0.5 - sub_sp["h"] * 0.5))))
            _ed_py_draw_holo_hangul(dr, active_idx + cur_w_idx, W * 0.24, H * 0.30, 56.0 * S, "hollow", st_rgb + (235,), 1.9 * S)
            _ed_py_draw_holo_hangul(dr, active_idx + cur_w_idx + 2, W * 0.76, H * 0.70, 56.0 * S, "solid", foil_mid, 1.9 * S)

        elif arch_idx == 1:
            col_ch = 0.105 * H
            sp_sol = _ed_py_holo_word_sprite(sp_cache, fonts, cur_str, "solid" if is_crimson else "holo", fg_rgb, col_ch, is_rtl, 0.0, foil_u8)
            if sp_sol["raw_w"] > W * 0.56:
                col_ch *= (W * 0.56) / sp_sol["raw_w"]
                sp_sol = _ed_py_holo_word_sprite(sp_cache, fonts, cur_str, "solid" if is_crimson else "holo", fg_rgb, col_ch, is_rtl, 0.0, foil_u8)
            sp_hol = _ed_py_holo_word_sprite(sp_cache, fonts, cur_str, "hollow", st_rgb, col_ch, is_rtl, 0.0, foil_u8)
            step_y = col_ch * 1.18
            for k in range(-3, 4):
                wy = H * 0.50 + k * step_y
                if k == 0:
                    im.alpha_composite(sp_sol["im"], (int(round(W * 0.42 - sp_sol["w"] * 0.5)), int(round(wy - sp_sol["h"] * 0.5))))
                else:
                    wx = W * 0.42 - sp_hol["w"] * 0.5 + math.sin(t * 5.0 + k * 0.9) * (8.0 + beat_pulse * 14.0) * S
                    im.alpha_composite(sp_hol["im"], (int(round(wx)), int(round(wy - sp_hol["h"] * 0.5))))
            for hk in range(4):
                _ed_py_draw_holo_hangul(
                    dr, active_idx + hk, W * 0.12, H * (0.26 + hk * 0.16), 48.0 * S,
                    "solid" if hk == (cur_w_idx % 4) else "hollow",
                    foil_mid if hk == (cur_w_idx % 4) else (st_rgb + (225,)), 1.8 * S,
                )

        elif arch_idx == 2:
            strip_ch = 0.115 * H
            dr.rectangle([W * 0.07, H * 0.41, W * 0.71, H * 0.59], fill=(11, 12, 16, 240) if is_crimson else (20, 21, 28, 236), outline=foil_mid, width=max(1, int(round(2.2 * S))))
            vis_words = raw_words[max(0, cur_w_idx - 1):min(len(raw_words), cur_w_idx + 3)]
            sps = []
            for w_it in vis_words:
                is_act = (w_it is cur_w)
                wt_s = str(w_it.get("text") or "")
                el_sx = (1.18 + beat_pulse * 0.25 if is_act else 0.88) if is_rtl else (min(2.65, (2.30 if len(wt_s) <= 3 else 1.45) + beat_pulse * 0.55) if is_act else 0.54)
                sps.append(_ed_py_holo_word_sprite(sp_cache, fonts, wt_s, "holo" if is_act else "hollow", (255, 255, 255) if is_act else st_rgb, strip_ch, is_rtl, el_sx, foil_u8))
            tot_w = sum(s["raw_w"] + 18.0 * S for s in sps)
            fit = (W * 0.58) / tot_w if tot_w > W * 0.58 else 1.0
            x_cur = W * 0.39 - (tot_w * fit) * 0.5
            for s in sps:
                s_im = s["im"] if fit >= 0.98 else s["im"].resize((max(4, int(round(s["w"] * fit))), max(4, int(round(s["h"] * fit)))), resample=2)
                rw = s["raw_w"] * fit
                im.alpha_composite(s_im, (int(round(x_cur + rw * 0.5 - s_im.width * 0.5)), int(round(H * 0.50 - s_im.height * 0.5))))
                x_cur += rw + 18.0 * S * fit
            for hk in range(3):
                _ed_py_draw_holo_hangul(dr, active_idx + hk, W * (0.14 + hk * 0.065), H * 0.66, 42.0 * S, "solid" if hk == 0 else "hollow", foil_mid, 1.8 * S)

        else:
            hero_ch = 0.27 * H
            sp_hol = _ed_py_holo_word_sprite(sp_cache, fonts, cur_str, "hollow", (247, 251, 255), hero_ch, is_rtl, 0.0, foil_u8)
            if sp_hol["raw_w"] > W * 0.82:
                hero_ch *= (W * 0.82) / sp_hol["raw_w"]
                sp_hol = _ed_py_holo_word_sprite(sp_cache, fonts, cur_str, "hollow", (247, 251, 255), hero_ch, is_rtl, 0.0, foil_u8)
            sp_blk = _ed_py_holo_word_sprite(sp_cache, fonts, cur_str, "solid", (11, 12, 16), hero_ch, is_rtl, 0.0, foil_u8)
            wx0 = int(round(W * 0.5 - sp_hol["w"] * 0.5))
            wy0 = int(round(H * 0.5 - sp_hol["h"] * 0.5))
            im.alpha_composite(sp_hol["im"], (wx0, wy0))

            sw_phase = (t * 1.35 + cur_w_idx * 0.31) % 1.0
            mw = int(round(max(W * 0.26, sp_hol["raw_w"] * (0.42 + beat_pulse * 0.22))))
            mh = int(round(sp_hol["cap_h"] * 1.36))
            mx = int(round(_ed_py_lerp(W * 0.5 - sp_hol["raw_w"] * 0.65 - mw * 0.5, W * 0.5 + sp_hol["raw_w"] * 0.65 - mw * 0.5, sw_phase)))
            my = int(round(H * 0.5 - mh * 0.5))
            dr.rectangle([mx, my, mx + mw, my + mh], fill=(230, 230, 235, 255) if is_crimson else foil_mid)
            # Clip sp_blk strictly inside [mx..mx+mw, my..my+mh]
            ix0, iy0 = max(mx, wx0), max(my, wy0)
            ix1, iy1 = min(mx + mw, wx0 + sp_blk["w"]), min(my + mh, wy0 + sp_blk["h"])
            if ix1 > ix0 and iy1 > iy0:
                sub_blk = sp_blk["im"].crop((ix0 - wx0, iy0 - wy0, ix1 - wx0, iy1 - wy0))
                im.alpha_composite(sub_blk, (ix0, iy0))

    if in_outro:
        u_out = _ed_py_clamp((t - t_outro_start) / max(0.1, f_out), 0.0, 1.0)
        sig_txt = ctx_obj["sig_text"]
        is_rtl = _ed_py_has_arabic(sig_txt)
        sp = _ed_py_holo_word_sprite(sp_cache, fonts, sig_txt, "holo", (255, 255, 255), 0.16 * H, is_rtl, 0.0, foil_u8)
        _ed_py_draw_holo_crest_stack(dr, W * 0.5, H * 0.5, 110.0 * S, foil_mid, S)
        im.alpha_composite(sp["im"], (int(round(W * 0.5 - sp["w"] * 0.5)), int(round(H * 0.5 - sp["h"] * 0.5))))
        active_word_hud = sp["disp"]

    # Swiss Brutalist Perimeter Micro-HUD
    hud_f = _xp_get_pil_font(fonts["tech_mono"], max(9, int(round(13.5 * S))))
    hud_c = (247, 251, 255, 230) if (is_crimson or is_violet) else (164, 244, 255, 190)
    f_str = f"{int(t * 24) % 1000:03d}"
    b_str = f"{int(round(beat_pulse * 100)):03d}"
    y_top, y_bot, x_l, x_r = 0.042 * H, 0.952 * H, 0.04 * W, 0.96 * W
    _ed_py_draw_text_aligned(dr, x_l, y_top, f"SYS//HOLO.BRUTAL // FRM:{f_str}", hud_f, hud_c, False, align="left")
    _ed_py_draw_text_aligned(dr, x_l, y_bot, f"PULSE//{b_str}% // TRACKING:LOCKED", hud_f, hud_c, False, align="left")
    _ed_py_draw_text_aligned(dr, W * 0.5, y_top, "// CYBER-EDITORIAL BILINGUAL MATRIX //", hud_f, hud_c, False, align="center")
    _ed_py_draw_text_aligned(dr, W * 0.5, y_bot, f"// {active_word_hud if active_word_hud != '--' else 'STANDBY'} // IOR:2.42 //", hud_f, hud_c, False, align="center")
    _ed_py_draw_text_aligned(dr, x_r, y_top, f"HOLO//SYSTEM // {H}P", hud_f, hud_c, False, align="right")
    _ed_py_draw_text_aligned(dr, x_r, y_bot, f"GRID//SWISS.90DEG // {t:.2f}S", hud_f, hud_c, False, align="right")

    _ed_py_composite_pil_onto_f32(frame_f32, im, 1.0)


# ============================================================================
# PYTHON MP4 EXPORT — MODE 12: CEL-BOTANICAL COLLAGE & DATAMOSH (`botanical`)
# ============================================================================
def _ed_py_draw_botanical_polygram(dr, cx: float, cy: float, radius: float, progress: float, rot_rad: float, S: float):
    sw = max(1, int(round(1.6 * S)))
    col = (255, 252, 246, 235)

    def _poly(n: int, step: int, r_sc: float, p_loc: float):
        if p_loc <= 0.005:
            return
        pts = []
        for i in range(n + 1):
            idx = (i * step) % n
            a = rot_rad - math.pi * 0.5 + (idx / float(n)) * math.pi * 2.0
            pts.append((cx + math.cos(a) * radius * r_sc, cy + math.sin(a) * radius * r_sc))
        tot = n * p_loc
        full = int(tot)
        rem = tot - full
        for i in range(min(full, n)):
            dr.line([pts[i], pts[i + 1]], fill=col, width=sw)
        if full < n and rem > 0.001:
            p0, p1 = pts[full], pts[full + 1]
            dr.line([p0, (_ed_py_lerp(p0[0], p1[0], rem), _ed_py_lerp(p0[1], p1[1], rem))], fill=col, width=sw)

    _poly(7, 3, 1.0, _ed_py_clamp(progress * 1.25, 0.0, 1.0))
    _poly(6, 2, 0.72, _ed_py_clamp((progress - 0.18) * 1.22, 0.0, 1.0))
    if progress > 0.35:
        arc_u = _ed_py_clamp((progress - 0.35) / 0.65, 0.0, 1.0)
        r_a = radius * 1.04
        dr.arc([cx - r_a, cy - r_a, cx + r_a, cy + r_a], start=-90.0, end=-90.0 + 360.0 * arc_u, fill=col, width=sw)


def _ed_py_draw_botanical_vine(dr, x0: float, y0: float, x1: float, y1: float, ctrl_bias: float, t_cel: float, seed: int, thickness: float, fill_rgb: tuple, S: float):
    steps = 18
    sway = math.sin(t_cel * 2.6 + seed * 1.37) * 26.0 * S
    mx = (x0 + x1) * 0.5 + ctrl_bias * 85.0 * S + sway
    my = (y0 + y1) * 0.5 - abs(ctrl_bias) * 42.0 * S + math.cos(t_cel * 2.1 + seed) * 18.0 * S
    spine = []
    for i in range(steps + 1):
        u = i / float(steps)
        iu = 1.0 - u
        bx = iu * iu * x0 + 2.0 * iu * u * mx + u * u * x1
        by = iu * iu * y0 + 2.0 * iu * u * my + u * u * y1
        wig = math.sin(u * math.pi * 3.0 + t_cel * 3.2 + seed * 2.1) * (8.5 * S * math.sin(u * math.pi))
        tx = 2.0 * iu * (mx - x0) + 2.0 * u * (x1 - mx)
        ty = 2.0 * iu * (my - y0) + 2.0 * u * (y1 - my)
        ln = math.hypot(tx, ty) or 1.0
        nx, ny = -ty / ln, tx / ln
        hw = thickness * (1.0 - 0.68 * u) * 0.5
        spine.append((bx + nx * wig, by + ny * wig, nx, ny, tx / ln, ty / ln, hw, u))

    left_pts = [(p[0] + p[2] * p[6], p[1] + p[3] * p[6]) for p in spine]
    right_pts = [(p[0] - p[2] * p[6], p[1] - p[3] * p[6]) for p in reversed(spine)]
    poly = left_pts + right_pts
    ink_w = max(2, int(round(2.6 * S)))
    dr.polygon(poly, fill=fill_rgb + (255,), outline=(10, 9, 9, 255))
    dr.line(poly + [poly[0]], fill=(10, 9, 9, 255), width=ink_w)

    for i in range(2, steps - 1, 2):
        px, py, nx, ny, tx, ty, hw, u = spine[i]
        side = 1.0 if ((i + seed) % 2 == 0) else -1.0
        th_len = (11.0 + (i % 3) * 4.5) * S * (1.0 - 0.35 * u)
        bw = max(3.2 * S, hw * 0.85)
        bx, by = px + nx * hw * side * 0.85, py + ny * hw * side * 0.85
        tip_x = bx + (nx * side * 0.86 + tx * 0.50) * th_len
        tip_y = by + (ny * side * 0.86 + ty * 0.50) * th_len
        t_pts = [(bx - tx * bw, by - ty * bw), (tip_x, tip_y), (bx + tx * bw, by + ty * bw)]
        dr.polygon(t_pts, fill=fill_rgb + (255,), outline=(10, 9, 9, 255))
        dr.line(t_pts + [t_pts[0]], fill=(10, 9, 9, 255), width=max(1, ink_w - 1))


def _ed_py_draw_botanical_lotus_bud(dr, cx: float, base_y: float, stem_h: float, bud_sc: float, t_cel: float, seed: int, beat_pulse: float, S: float):
    sway_x = math.sin(t_cel * 2.8 + seed * 1.9) * 16.0 * S
    top_x, top_y = cx + sway_x, base_y - stem_h
    r = bud_sc * (1.0 + math.sin(t_cel * 3.6 + seed * 1.3) * 0.08 + beat_pulse * 0.12)
    dr.line([(cx, base_y), (cx + sway_x * 0.45, base_y - stem_h * 0.52), (top_x, top_y)], fill=(10, 9, 9, 255), width=max(2, int(round(5.0 * S))))
    dr.line([(cx, base_y), (cx + sway_x * 0.45, base_y - stem_h * 0.52), (top_x, top_y)], fill=(107, 83, 56, 255), width=max(1, int(round(2.4 * S))))
    ink_w = max(1, int(round(2.4 * S)))
    for sgn in (-1.0, 1.0):
        sep = [(top_x, top_y + r * 0.15), (top_x + sgn * r * 0.84, top_y - r * 0.12), (top_x + sgn * r * 0.76, top_y - r * 0.62), (top_x + sgn * r * 0.25, top_y - r * 0.22)]
        dr.polygon(sep, fill=(199, 193, 158, 255), outline=(10, 9, 9, 255))
        dr.line(sep + [sep[0]], fill=(10, 9, 9, 255), width=ink_w)
    for sgn in (-1.0, 1.0):
        pet = [(top_x, top_y + r * 0.12), (top_x + sgn * r * 0.58, top_y - r * 0.36), (top_x + sgn * r * 0.44, top_y - r * 1.05), (top_x + sgn * r * 0.10, top_y - r * 0.65)]
        dr.polygon(pet, fill=(155, 28, 49, 255), outline=(10, 9, 9, 255))
        dr.line(pet + [pet[0]], fill=(10, 9, 9, 255), width=ink_w)
    ctr = [(top_x, top_y + r * 0.16), (top_x - r * 0.34, top_y - r * 0.48), (top_x, top_y - r * 1.28), (top_x + r * 0.34, top_y - r * 0.48)]
    dr.polygon(ctr, fill=(200, 46, 66, 255), outline=(10, 9, 9, 255))
    dr.line(ctr + [ctr[0]], fill=(10, 9, 9, 255), width=ink_w)


def _ed_py_draw_botanical_petal_or_moth(dr, W: int, H: int, t_cel: float, idx: int, is_front: bool, S: float):
    h1 = _editorial_style_hash01(idx * 137 + (901 if is_front else 17))
    h2 = _editorial_style_hash01(idx * 251 + (433 if is_front else 89))
    spd = (0.11 if is_front else 0.065) + h1 * 0.05
    u = (t_cel * spd + h2) % 1.0
    dir_v = 1.0 if (idx % 2 == 0) else -1.0
    x = (((h1 * 1.2 - 0.1 + dir_v * u * 0.42 + math.sin(u * math.pi * 3.0 + idx) * 0.05 + 2.0) % 1.2) - 0.1) * W
    y = (-0.08 + u * 1.16) * H
    sc = (1.28 if is_front else 0.82) * (10.0 + (idx % 4) * 3.5) * S
    ang = u * math.pi * 2.2 * dir_v + h1 * 3.1
    ca, sa = math.cos(ang), math.sin(ang)

    def _rt(px, py):
        return (x + px * ca - py * sa, y + px * sa + py * ca)

    if idx % 5 == 0:
        flap = 0.42 if ((int(t_cel * 12.0 + idx) % 3) == 0) else 1.0
        for sgn in (-1.0, 1.0):
            pts = [_rt(0, 0), _rt(sgn * sc * 1.15 * flap, -sc * 0.72), _rt(sgn * sc * 0.88 * flap, sc * 0.25), _rt(0, sc * 0.20)]
            dr.polygon(pts, fill=(199, 193, 158, 255), outline=(10, 9, 9, 255))
    else:
        pts = [_rt(-sc, 0), _rt(0, -sc * 0.65), _rt(sc, 0), _rt(0, -sc * 0.16)]
        col = (181, 114, 123, 255) if (idx % 2 == 0) else (155, 28, 49, 255)
        dr.polygon(pts, fill=col, outline=(10, 9, 9, 255))


def _ed_py_draw_botanical_paper_strip(
    pil_canvas,
    fonts: dict,
    text: str,
    cx: float,
    cy: float,
    cap_h: float,
    strip_h: float,
    tilt_rad: float,
    flip_theta: float,
    flip_axis: str,
    seed: int,
    S: float,
    W_ref: int,
    alpha_mul: float = 1.0,
):
    from PIL import Image, ImageDraw, ImageOps
    import numpy as np

    raw = str(text or "").strip()
    if not raw or alpha_mul <= 0.01:
        return
    is_rtl = _ed_py_has_arabic(raw)
    disp = raw if is_rtl else raw.upper()
    font_px = max(14, int(round(cap_h * (1.18 if is_rtl else 1.34))))
    pil_f = _xp_get_pil_font(fonts["arabic_heavy"] if is_rtl else fonts["wide_heavy"], font_px)
    tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    tw = min(W_ref * 0.78, _ed_py_measure_text(tmp_dr, disp, pil_f, is_rtl) * (1.0 if is_rtl else 1.06))
    pad_x = max(26.0 * S, 0.019 * W_ref)
    strip_w = tw + pad_x * 2.0

    cos_t = math.cos(flip_theta)
    abs_cos = max(0.06, abs(cos_t))
    is_backface = (cos_t < 0.0)

    cw = max(24, int(math.ceil(strip_w + 24.0 * S)))
    ch = max(24, int(math.ceil(strip_h + 24.0 * S)))
    card = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    cdr = ImageDraw.Draw(card)
    hw, hh = strip_w * 0.5, strip_h * 0.5
    ox, oy = cw * 0.5, ch * 0.5
    poly = []
    for i in range(13):
        u = i / 12.0
        jit = (_editorial_style_hash01(seed * 71 + i * 13) - 0.5) * 4.2 * S
        poly.append((ox - hw + u * strip_w, oy - hh + jit))
    for i in range(1, 5):
        u = i / 4.0
        jit = (_editorial_style_hash01(seed * 97 + i * 29) - 0.5) * 3.8 * S
        poly.append((ox + hw + jit, oy - hh + u * strip_h))
    for i in range(1, 13):
        u = 1.0 - i / 12.0
        jit = (_editorial_style_hash01(seed * 131 + i * 41) - 0.5) * 4.2 * S
        poly.append((ox - hw + u * strip_w, oy + hh + jit))
    for i in range(1, 4):
        u = 1.0 - i / 4.0
        jit = (_editorial_style_hash01(seed * 163 + i * 53) - 0.5) * 3.8 * S
        poly.append((ox - hw + jit, oy - hh + u * strip_h))

    sh_poly = [(px + 3.2 * S, py + 4.5 * S) for (px, py) in poly]
    cdr.polygon(sh_poly, fill=(20, 6, 4, int(round(108 * alpha_mul))))
    paper_rgb = (221, 212, 192, int(round(255 * alpha_mul))) if is_backface else (235, 229, 216, int(round(255 * alpha_mul)))
    cdr.polygon(poly, fill=paper_rgb, outline=(10, 9, 9, int(round(75 * alpha_mul))))

    txt_im = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    tdr = ImageDraw.Draw(txt_im)
    ink_a = int(round((102 if is_backface else 255) * alpha_mul))
    _ed_py_draw_text_aligned(tdr, ox, oy, disp, pil_f, (10, 9, 9, ink_a), is_rtl)
    if is_backface:
        txt_im = ImageOps.mirror(txt_im)
    card.alpha_composite(txt_im)

    if flip_axis == "x":
        nh = max(4, int(round(ch * abs_cos)))
        card = card.resize((cw, nh), Image.Resampling.BILINEAR)
    else:
        nw = max(4, int(round(cw * abs_cos)))
        card = card.resize((nw, ch), Image.Resampling.BILINEAR)
    if abs(tilt_rad) > 0.003:
        card = card.rotate(-math.degrees(tilt_rad), resample=Image.Resampling.BICUBIC, expand=True)

    pil_canvas.alpha_composite(card, (int(round(cx - card.width * 0.5)), int(round(cy - card.height * 0.5))))


def _ed_py_apply_botanical_datamosh(frame_f32: "np.ndarray", intensity: float, seed_base: int, S: float):
    import numpy as np

    if intensity <= 0.02:
        return
    H, W = frame_f32.shape[:2]
    src = frame_f32.copy()
    slice_cnt = int(round(6 + intensity * 18))
    for i in range(slice_cnt):
        h1 = _editorial_style_hash01(seed_base * 79 + i * 31)
        h2 = _editorial_style_hash01(seed_base * 113 + i * 59)
        h3 = _editorial_style_hash01(seed_base * 151 + i * 83)
        band_y = (h1 * H) if intensity > 0.65 else ((0.34 + h1 * 0.34) * H)
        bh = max(4, int(round((8.0 + h2 * 34.0) * S * (0.6 + intensity * 0.7))))
        sy = max(0, min(H - bh, int(round(band_y))))
        shift_x = int(round((h3 - 0.5) * 240.0 * S * intensity))
        if shift_x > 0 and shift_x < W:
            frame_f32[sy:sy + bh, shift_x:] = src[sy:sy + bh, :W - shift_x]
        elif shift_x < 0 and -shift_x < W:
            frame_f32[sy:sy + bh, :W + shift_x] = src[sy:sy + bh, -shift_x:]
        if i % 3 == 0:
            smear_x = max(0, min(W - 8, int(round((0.22 + h2 * 0.56) * W))))
            smear_w = max(4, int(round((45.0 + h3 * 220.0) * S * intensity)))
            dst_x0 = max(0, min(W - 1, int(round(smear_x + shift_x * 0.6))))
            dst_x1 = min(W, dst_x0 + smear_w)
            if dst_x1 > dst_x0:
                col_strip = np.mean(src[sy:sy + bh, smear_x:min(W, smear_x + max(2, int(round(5 * S))))], axis=1, keepdims=True)
                frame_f32[sy:sy + bh, dst_x0:dst_x1] = col_strip


def _ed_py_render_botanical_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict):
    import numpy as np

    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    cfg, cues, fonts = ctx_obj["cfg"], ctx_obj["cues"], ctx_obj["fonts"]
    total_dur = ctx_obj["total_dur"]
    ar = _ed_py_sample_audio_reactive(t, ctx_obj)
    beat_pulse = ar["pulse"]
    t_cel = math.floor(t * 12.0) / 12.0

    active_cue, active_idx = None, -1
    for i, c in enumerate(cues):
        if c["start"] - 0.06 <= t <= c["end"] + 0.18:
            active_cue = c
            active_idx = i
            break

    f_out = ctx_obj["fade_out_sec"]
    t_outro_start = ctx_obj["t_outro_start"]
    in_outro = bool(f_out > 0.05 and t >= t_outro_start)
    intro_win = ctx_obj["intro_win"]
    song_prog = _ed_py_clamp(t / max(1.0, total_dur), 0.0, 1.0)
    overgrowth = _ed_py_clamp(((song_prog - 0.78) / 0.22 if song_prog > 0.78 else 0.0) * 0.65 + beat_pulse * 0.25, 0.0, 1.0)

    im, dr = _ed_py_get_canvas(chunk_state, "botanical_main", W, H)

    poly_end = (intro_win["end"] + 0.6) if intro_win else min(3.2, (cues[0]["start"] if cues else 2.5) + 0.5)
    if t < poly_end:
        p_draw = _ed_py_clamp(t / max(0.8, poly_end * 0.65), 0.0, 1.0)
        _ed_py_draw_botanical_polygram(dr, W * 0.5, H * 0.5, 185.0 * S, p_draw, t * 0.22, S)

    # Pass 1: Back-Z Botanical Layer
    back_vines = [
        (-0.04 * W, 0.96 * H, 0.34 * W, 0.24 * H, -0.6, (107, 83, 56), 15.0 * S),
        (1.04 * W, 0.94 * H, 0.66 * W, 0.22 * H, 0.6, (166, 155, 120), 15.0 * S),
        (0.18 * W, 1.04 * H, 0.46 * W, 0.32 * H, -0.35, (166, 155, 120), 13.0 * S),
        (0.82 * W, 1.04 * H, 0.54 * W, 0.30 * H, 0.35, (107, 83, 56), 13.0 * S),
    ]
    for v_idx, bv in enumerate(back_vines):
        _ed_py_draw_botanical_vine(dr, bv[0], bv[1], bv[2], bv[3] - overgrowth * 90.0 * S, bv[4], t_cel, v_idx + 11, bv[6], bv[5], S)
    for b in range(11):
        bx = ((b + 0.5) / 11.0) * W + (_editorial_style_hash01(b * 43 + 7) - 0.5) * 38.0 * S
        stem_h = (125.0 + (b % 3) * 58.0 + overgrowth * 85.0) * S
        _ed_py_draw_botanical_lotus_bud(dr, bx, H + 18.0 * S, stem_h, (26.0 + (b % 2) * 8.0) * S, t_cel, b + 5, beat_pulse, S)
    for p_i in range(10):
        _ed_py_draw_botanical_petal_or_moth(dr, W, H, t_cel, p_i, False, S)

    # Pass 2: Mid-Z Cut-Paper Strip Typography + 3D Mirror-Backface Flip
    mosh_amt = 0.0
    mosh_seed = int(t * 24.0)

    if intro_win and intro_win["start"] <= t <= intro_win["end"]:
        u_in = _ed_py_clamp((t - intro_win["start"]) / 0.28, 0.0, 1.0)
        u_out = _ed_py_clamp((t - (intro_win["end"] - 0.24)) / 0.24, 0.0, 1.0)
        fl_th = (1.0 - _ed_py_cubic_bezier(0.2, 0.85, 0.3, 1.0, u_in)) * (-math.pi) + _ed_py_cubic_bezier(0.7, 0.0, 0.85, 0.4, u_out) * math.pi
        _ed_py_draw_botanical_paper_strip(im, fonts, intro_win["title"], W * 0.5, H * 0.5, 48.0 * S, 98.0 * S, -0.025, fl_th, "x", 101, S, W)
        if u_in < 0.42:
            mosh_amt = max(mosh_amt, (1.0 - u_in / 0.42) * 0.65)
        if u_out > 0.35:
            mosh_amt = max(mosh_amt, ((u_out - 0.35) / 0.65) * 0.72)

    if active_cue and not in_outro:
        raw_words = _ed_py_get_cue_words(active_cue)
        c_dur = max(0.25, active_cue["end"] - active_cue["start"])
        d_in = min(0.26, c_dur * 0.32)
        d_out = min(0.22, c_dur * 0.28)
        u_in = _ed_py_clamp((t - active_cue["start"]) / d_in, 0.0, 1.0)
        u_out = _ed_py_clamp((t - (active_cue["end"] - d_out)) / d_out, 0.0, 1.0)
        fl_th = (1.0 - _ed_py_cubic_bezier(0.22, 0.88, 0.28, 1.0, u_in)) * (-math.pi) + _ed_py_cubic_bezier(0.68, 0.0, 0.88, 0.35, u_out) * math.pi
        fl_ax = "x" if (active_idx % 2 == 0) else "y"
        is_esc = bool(active_cue.get("mode") == "interrupt" or ar["energy"] > 0.60 or (active_idx % 5 == 3))
        shk_x = math.sin(t * 58.0) * 8.5 * S * beat_pulse if is_esc else 0.0
        shk_y = math.cos(t * 51.0) * 6.5 * S * beat_pulse if is_esc else 0.0
        lines = _editorial_style_split_words_balanced(raw_words, 2) if len(raw_words) > 4 else [raw_words]
        cap_h, strip_h = 43.0 * S, 88.0 * S

        if is_esc and u_in > 0.5 and u_out < 0.4:
            full_t = " ".join(str(w.get("text") or "") for w in lines[0])
            for ec in (2, 1):
                ec_tilt = (1.0 if (active_idx + ec) % 2 == 0 else -1.0) * (0.035 + ec * 0.018)
                _ed_py_draw_botanical_paper_strip(
                    im, fonts, full_t,
                    W * 0.5 + shk_x * 0.5 + (18.0 if ec % 2 else -18.0) * S,
                    H * 0.5 - ec * 24.0 * S,
                    cap_h * (1.0 - ec * 0.05), strip_h * (1.0 - ec * 0.05),
                    ec_tilt, 0.0, "x", active_idx * 17 + ec, S, W, alpha_mul=0.55 - ec * 0.14,
                )

        if len(lines) == 1:
            tilt = ((_editorial_style_hash01(active_idx * 67 + 13) - 0.5) * 2.0) * math.radians(3.4)
            l_str = " ".join(str(w.get("text") or "") for w in lines[0])
            _ed_py_draw_botanical_paper_strip(im, fonts, l_str, W * 0.5 + shk_x, H * 0.5 + shk_y, cap_h, strip_h, tilt, fl_th, fl_ax, active_idx * 31 + 7, S, W)
        else:
            gap = 8.0 * S
            for li in range(2):
                l_str = " ".join(str(w.get("text") or "") for w in lines[li])
                tilt = ((_editorial_style_hash01(active_idx * 89 + li * 23) - 0.5) * 2.0) * math.radians(3.1)
                stag_x = (-16.0 if li == 0 else 16.0) * S
                del_in = _ed_py_clamp((t - (active_cue["start"] + li * 0.06)) / 0.24, 0.0, 1.0)
                th_li = (1.0 - _ed_py_cubic_bezier(0.22, 0.88, 0.28, 1.0, del_in)) * (-math.pi) + _ed_py_cubic_bezier(0.68, 0.0, 0.88, 0.35, u_out) * math.pi
                cy_l = H * 0.5 + (-(strip_h * 0.5 + gap * 0.5) if li == 0 else (strip_h * 0.5 + gap * 0.5))
                _ed_py_draw_botanical_paper_strip(im, fonts, l_str, W * 0.5 + stag_x + shk_x, cy_l + shk_y, cap_h, strip_h, tilt, th_li, fl_ax, active_idx * 47 + li * 13, S, W)

        if u_in < 0.38:
            mosh_amt = max(mosh_amt, (1.0 - u_in / 0.38) * 0.68)
        if u_out > 0.32:
            mosh_amt = max(mosh_amt, ((u_out - 0.32) / 0.68) * 0.78)
        if ar["on_beat"] and beat_pulse > 0.54:
            mosh_amt = max(mosh_amt, beat_pulse * 0.52)

    if in_outro:
        u_out = _ed_py_clamp((t - t_outro_start) / max(0.1, f_out), 0.0, 1.0)
        sig_txt = ctx_obj["sig_text"]
        fl_out = _ed_py_cubic_bezier(0.6, 0.0, 0.9, 0.5, (u_out - 0.62) / 0.26) * math.pi * 0.5 if u_out > 0.62 else 0.0
        if u_out < 0.88:
            _ed_py_draw_botanical_paper_strip(im, fonts, sig_txt, W * 0.5, H * 0.5, 46.0 * S, 94.0 * S, 0.02, fl_out, "x", 999, S, W)
        if 0.52 < u_out < 0.86:
            mosh_amt = max(mosh_amt, math.sin(((u_out - 0.52) / 0.34) * math.pi) * 0.95)

    # Pass 3: Front-Z Botanical Occlusion Layer passing OVER Paper Strip
    dr_front = dr
    _ed_py_draw_botanical_vine(dr_front, -0.03 * W, 0.76 * H, 0.33 * W, 0.44 * H, 0.32, t_cel, 301, 11.5 * S, (166, 155, 120), S)
    _ed_py_draw_botanical_vine(dr_front, 1.03 * W, 0.72 * H, 0.68 * W, 0.45 * H, -0.30, t_cel, 302, 11.5 * S, (107, 83, 56), S)
    if overgrowth > 0.18 or in_outro:
        _ed_py_draw_botanical_vine(dr_front, 0.08 * W, 1.02 * H, 0.62 * W, 0.36 * H, -0.22, t_cel, 303, 13.0 * S, (107, 83, 56), S)
    for fx in (0.11, 0.29, 0.72, 0.90):
        _ed_py_draw_botanical_lotus_bud(dr_front, fx * W, H + 24.0 * S, (180.0 + overgrowth * 130.0) * S, 33.0 * S, t_cel, int(fx * 100), beat_pulse, S)
    for p_i in range(6):
        _ed_py_draw_botanical_petal_or_moth(dr_front, W, H, t_cel, p_i + 40, True, S)

    _ed_py_composite_pil_onto_f32(frame_f32, im, 1.0)

    # Datamosh P-frame Slice Tear + Stepped Risograph Grain
    if mosh_amt > 0.02:
        _ed_py_apply_botanical_datamosh(frame_f32, mosh_amt, mosh_seed, S)

    riso = ctx_obj["botanical_riso"]
    r_step = int(t * 6.0)
    ry = np.roll(riso, shift=((r_step * 89) % 256, (r_step * 53) % 256), axis=(0, 1))
    tiled = np.tile(ry, (H // 256 + 1, W // 256 + 1, 1))[:H, :W]
    frame_f32 += tiled


# ============================================================================
# PYTHON MP4 EXPORT — MODE 13: NOIR VOLUMETRIC GOD-RAYS (`noir_rays`)
# ============================================================================
def _ed_py_draw_noir_spy_aperture(dr, fonts: dict, W: int, H: int, progress: float, is_closing: bool, t: float, S: float):
    cx, cy = W * 0.5, H * 0.5
    open_u = (1.0 - _ed_py_clamp(progress * 1.15, 0.0, 1.0)) if is_closing else _ed_py_cubic_bezier(0.22, 0.85, 0.30, 1.0, _ed_py_clamp((progress - 0.18) / 0.82, 0.0, 1.0))
    iris_r = _ed_py_lerp(155.0 * S, math.hypot(W, H) * 0.62, open_u)

    # Outer dark gun-barrel mask using 48-segment ring polygon around iris_r
    r_outer = math.hypot(W, H) * 0.82
    segs = 48
    outer_ring = [(cx + math.cos(i / segs * math.tau) * r_outer, cy + math.sin(i / segs * math.tau) * r_outer) for i in range(segs + 1)]
    inner_ring = [(cx + math.cos(i / segs * math.tau) * iris_r, cy + math.sin(i / segs * math.tau) * iris_r) for i in range(segs, -1, -1)]
    dr.polygon(outer_ring + inner_ring, fill=(4, 9, 11, 240))

    # Duotone Spy Silhouette inside iris when partially closed
    if open_u < 0.72:
        sil_a = int(round((1.0 - open_u / 0.72) * 215))
        sil_x = cx if is_closing else (cx + iris_r * 0.25)
        sil_y = cy + iris_r * 0.22
        sil_s = min(210.0 * S, iris_r * 0.58)
        dr.ellipse([sil_x - sil_s * 0.24, sil_y - sil_s * 0.78, sil_x + sil_s * 0.24, sil_y - sil_s * 0.30], fill=(4, 9, 11, sil_a))
        dr.polygon(
            [
                (sil_x - sil_s * 0.64, sil_y + sil_s * 0.68),
                (sil_x - sil_s * 0.48, sil_y - sil_s * 0.22),
                (sil_x + sil_s * 0.48, sil_y - sil_s * 0.22),
                (sil_x + sil_s * 0.64, sil_y + sil_s * 0.68),
            ],
            fill=(4, 9, 11, sil_a),
        )

    rot_base = t * 0.28 * (-1.0 if is_closing else 1.0)
    sw_b = max(1, int(round(2.3 * S)))
    for b in range(10):
        a0 = rot_base + (b / 10.0) * math.tau
        pts = []
        for s_i in range(9):
            u = s_i / 8.0
            ang = a0 + u * 0.72
            rr = _ed_py_lerp(iris_r, r_outer, u * u * 0.65 + u * 0.35)
            pts.append((cx + math.cos(ang) * rr, cy + math.sin(ang) * rr))
        dr.line(pts, fill=(180, 224, 230, 74), width=sw_b)
    dr.ellipse([cx - iris_r, cy - iris_r, cx + iris_r, cy + iris_r], outline=(196, 224, 228, 145), width=max(2, int(round(2.8 * S))))

    if is_closing and progress > 0.25:
        cf = _xp_get_pil_font(fonts["geo_monoline"], max(10, int(round(13 * S))))
        ca = int(round(_ed_py_clamp((progress - 0.25) / 0.4, 0.0, 1.0) * 150))
        _ed_py_draw_text_aligned(dr, W * 0.5, H * 0.92, "ORCHESTRAL CINEMATIC TITLE SEQUENCE  •  ANAMORPHIC OPTICS  •  LINEAR COMPOSITE", cf, (196, 224, 228, ca), False)


def _ed_py_draw_noir_tracked_line(
    dr,
    fonts: dict,
    words: list[dict],
    cx: float,
    cy: float,
    base_cap_h: float,
    pivotal_idx: int,
    reveal_prog: float,
    is_rtl: bool,
    tracking_em: float,
    S: float,
    max_allow_w: float,
    base_alpha: float = 1.0,
):
    if not words or base_alpha <= 0.005:
        return
    items = []
    word_gap = max(18.0 * S, base_cap_h * 0.72)
    total_w = 0.0
    for wi, w in enumerate(words):
        raw = str(w.get("text") or "").strip()
        disp = raw if is_rtl else raw.upper()
        is_piv = (wi == pivotal_idx)
        cap_h = base_cap_h * (1.58 if is_piv else 1.0)
        f_px = max(13, int(round(cap_h * (1.22 if is_rtl else 1.36))))
        pil_f = _xp_get_pil_font(fonts["arabic_cond_bold"] if is_rtl else fonts["geo_monoline"], f_px)
        trk = 0.0 if is_rtl else (f_px * (max(tracking_em, 0.30) if is_piv else tracking_em))
        if is_rtl:
            ww = _ed_py_measure_text(dr, disp, pil_f, True)
            chars, cws = [], []
        else:
            chars = list(disp)
            cws = [_ed_py_measure_text(dr, ch, pil_f, False) for ch in chars]
            ww = sum(cws) + max(0, len(chars) - 1) * trk
        items.append({"disp": disp, "f": pil_f, "trk": trk, "w": ww, "chars": chars, "cws": cws, "f_px": f_px})
        total_w += ww + (word_gap if wi < len(words) - 1 else 0.0)

    fit = (max_allow_w / total_w) if total_w > max_allow_w and total_w > 1.0 else 1.0
    if fit < 0.99:
        # Rebuild scaled fonts cleanly
        total_w = 0.0
        word_gap *= fit
        for it in items:
            nf_px = max(11, int(round(it["f_px"] * fit)))
            it["f"] = _xp_get_pil_font(fonts["arabic_cond_bold"] if is_rtl else fonts["geo_monoline"], nf_px)
            it["trk"] *= fit
            if is_rtl:
                it["w"] = _ed_py_measure_text(dr, it["disp"], it["f"], True)
            else:
                it["cws"] = [_ed_py_measure_text(dr, ch, it["f"], False) for ch in it["chars"]]
                it["w"] = sum(it["cws"]) + max(0, len(it["chars"]) - 1) * it["trk"]
            total_w += it["w"]
        total_w += max(0, len(items) - 1) * word_gap

    if is_rtl:
        x_right = cx + total_w * 0.5
        nw = len(items)
        for i, it in enumerate(items):
            u_c = _ed_py_clamp((reveal_prog * (nw + 0.8) - i) / 1.1, 0.0, 1.0)
            if u_c > 0.01:
                a_i = int(round(_editorial_smoothstep(0.0, 1.0, u_c) * base_alpha * 255.0))
                _ed_py_draw_text_aligned(dr, x_right, cy, it["disp"], it["f"], (255, 255, 255, a_i), True, align="right")
            x_right -= (it["w"] + word_gap)
    else:
        tot_chars = sum(len(it["chars"]) for it in items)
        g_idx = 0
        x_cur = cx - total_w * 0.5
        for it in items:
            for ci, ch in enumerate(it["chars"]):
                u_c = _ed_py_clamp((reveal_prog * (tot_chars + 3.5) - g_idx) / 3.5, 0.0, 1.0)
                if u_c > 0.01:
                    a_i = int(round(_editorial_smoothstep(0.0, 1.0, u_c) * base_alpha * 255.0))
                    _ed_py_draw_text_aligned(dr, x_cur, cy, ch, it["f"], (255, 255, 255, a_i), False, align="left")
                x_cur += it["cws"][ci] + (it["trk"] if ci < len(it["chars"]) - 1 else 0.0)
                g_idx += 1
            x_cur += word_gap


def _ed_py_apply_noir_volumetric_rays(
    frame_f32: "np.ndarray",
    text_alpha_u8: "np.ndarray",
    W: int,
    H: int,
    light_x: float,
    light_y: float,
    ray_strength: float,
    S: float,
    cv2_mod=None,
):
    import numpy as np

    if ray_strength <= 0.015:
        return
    rw, rh = max(120, W // 2), max(68, H // 2)
    lx, ly = (light_x / float(W)) * rw, (light_y / float(H)) * rh
    yy, xx = np.mgrid[0:rh, 0:rw].astype(np.float32)
    core_r = min(rw, rh) * 0.44
    dist = np.hypot(xx - lx, yy - ly)
    u = np.clip(dist / max(1.0, core_r), 0.0, 1.0)
    spot_i = ((1.0 - u) ** 1.85).astype(np.float32)

    ta_half = text_alpha_u8[::2, ::2][:rh, :rw].astype(np.float32) * np.float32(1.0 / 255.0)
    if ta_half.shape != (rh, rw):
        pad_a = np.zeros((rh, rw), dtype=np.float32)
        sh0, sw0 = min(rh, ta_half.shape[0]), min(rw, ta_half.shape[1])
        pad_a[:sh0, :sw0] = ta_half[:sh0, :sw0]
        ta_half = pad_a

    seed_buf = spot_i * (np.float32(1.0) - np.float32(0.88) * ta_half) + np.float32(0.26) * ta_half
    acc = np.zeros((rh, rw), dtype=np.float32)
    for i in range(12):
        sc = 1.0 + i * 0.048
        w = (0.86 ** i) * (0.20 * ray_strength)
        if cv2_mod is not None:
            m = np.array([[sc, 0.0, lx * (1.0 - sc)], [0.0, sc, ly * (1.0 - sc)]], dtype=np.float32)
            zoomed = cv2_mod.warpAffine(seed_buf, m, (rw, rh), flags=cv2_mod.INTER_LINEAR, borderMode=cv2_mod.BORDER_CONSTANT, borderValue=0.0)
        else:
            inv_s = 1.0 / sc
            sx_i = np.clip(np.rint((xx - lx) * inv_s + lx).astype(np.int32), 0, rw - 1)
            sy_i = np.clip(np.rint((yy - ly) * inv_s + ly).astype(np.int32), 0, rh - 1)
            zoomed = seed_buf[sy_i, sx_i]
        acc += zoomed * np.float32(w)

    acc = _editorial_style_gaussian_blur_f32(acc, max(1.2, 2.2 * S), cv2_mod=cv2_mod)
    if cv2_mod is not None:
        rays_full = cv2_mod.resize(acc, (W, H), interpolation=cv2_mod.INTER_LINEAR)
    else:
        from PIL import Image
        rays_full = np.asarray(Image.fromarray(acc).resize((W, H), Image.Resampling.BILINEAR), dtype=np.float32)

    ray_col = np.array([186.0, 228.0, 234.0], dtype=np.float32)[None, None, :]
    frame_f32 += rays_full[:, :, None] * ray_col * np.float32(_ed_py_clamp(ray_strength, 0.0, 1.0))
    np.clip(frame_f32, 0.0, 255.0, out=frame_f32)


def _ed_py_render_noir_rays_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict):
    import numpy as np

    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    cfg, cues, fonts, cv2_mod = ctx_obj["cfg"], ctx_obj["cues"], ctx_obj["fonts"], ctx_obj["cv2"]
    total_dur = ctx_obj["total_dur"]
    song_prog = _ed_py_clamp(t / max(1.0, total_dur), 0.0, 1.0)
    ar = _ed_py_sample_audio_reactive(t, ctx_obj)
    beat_pulse = ar["pulse"]

    # 3-Chapter Atmospheric Bokeh & Caustics
    w_aqua = 1.0 - _editorial_smoothstep(0.28, 0.44, song_prog)
    w_ember = _editorial_smoothstep(0.24, 0.40, song_prog) * (1.0 - _editorial_smoothstep(0.60, 0.74, song_prog))
    w_smoke = _editorial_smoothstep(0.56, 0.72, song_prog)

    atm_im, atm_dr = _ed_py_get_canvas(chunk_state, "noir_atm", W, H)
    if w_aqua > 0.01:
        for k in range(6):
            cy_c = H * (0.20 + k * 0.11) + math.sin(t * 0.7 + k * 1.4) * 22.0 * S
            cx_c = W * 0.5 + math.cos(t * 0.45 + k * 1.9) * W * 0.18
            rx_c, ry_c = W * (0.26 + (k % 3) * 0.09), 42.0 * S
            atm_dr.ellipse([cx_c - rx_c, cy_c - ry_c, cx_c + rx_c, cy_c + ry_c], fill=(196, 224, 228, int(round(26 * w_aqua))))
        atm_dr.rectangle([0, int(H * 0.76), W, H], fill=(140, 180, 186, int(round(24 * w_aqua))))

    if w_ember > 0.01:
        emb_cols = [(245, 168, 28), (219, 89, 16), (107, 35, 10)]
        for i in range(26):
            h1 = _editorial_style_hash01(i * 97 + 13)
            h2 = _editorial_style_hash01(i * 179 + 41)
            rise = (t * (0.045 + h1 * 0.05) + h2) % 1.0
            bx = (h1 * 1.08 - 0.04 + math.sin(t * 0.55 + i) * 0.035) * W
            by = (1.10 - rise * 1.20) * H
            rad = (32.0 + (i % 5) * 24.0) * S * (1.0 + beat_pulse * 0.16)
            c_rgb = emb_cols[i % 3]
            a_e = w_ember * (0.10 + (1.0 - abs(rise - 0.5) * 2.0) * 0.22) * (0.85 + ar["energy"] * 0.3)
            atm_dr.ellipse([bx - rad, by - rad, bx + rad, by + rad], fill=c_rgb + (int(round(a_e * 155)),), outline=c_rgb + (int(round(a_e * 230)),), width=max(1, int(round(2.2 * S))))

    mote_cnt = int(round(40 + w_smoke * 36))
    for m in range(mote_cnt):
        h1 = _editorial_style_hash01(m * 61 + 7)
        h2 = _editorial_style_hash01(m * 127 + 29)
        depth = 0.25 + _editorial_style_hash01(m * 193 + 3) * 0.75
        mx = ((h1 + t * 0.014 * depth + math.sin(t * 0.4 + m) * 0.018) % 1.0) * W
        my = ((h2 - t * 0.019 * depth + 10.0) % 1.0) * H
        mr = ((12.0 + (m % 4) * 7.0) if depth > 0.82 else (1.6 + depth * 3.8)) * S
        ma = int(round((0.11 if depth > 0.82 else 0.28) * (0.6 + 0.4 * math.sin(t * 1.8 + m * 1.3)) * 255))
        atm_dr.ellipse([mx - mr, my - mr, mx + mr, my + mr], fill=(210, 236, 240, ma))

    active_cue, active_idx = None, -1
    for i, c in enumerate(cues):
        if c["start"] - 0.05 <= t <= c["end"] + 0.25:
            active_cue = c
            active_idx = i
            break

    f_out = ctx_obj["fade_out_sec"]
    t_outro_start = ctx_obj["t_outro_start"]
    in_outro = bool(f_out > 0.05 and t >= t_outro_start)
    intro_win = ctx_obj["intro_win"]

    spy_end = (intro_win["end"] + 0.35) if intro_win else min(2.8, (cues[0]["start"] if cues else 2.2) + 0.2)
    if t < spy_end:
        _ed_py_draw_noir_spy_aperture(atm_dr, fonts, W, H, _ed_py_clamp(t / max(0.6, spy_end), 0.0, 1.0), False, t, S)

    if in_outro:
        u_out_ap = _ed_py_clamp((t - t_outro_start) / max(0.1, f_out), 0.0, 1.0)
        _ed_py_draw_noir_spy_aperture(atm_dr, fonts, W, H, u_out_ap, True, t, S)

    # Vocal-Echo Ghost from previous cue
    if active_idx > 0 and not in_outro:
        prev_c = cues[active_idx - 1]
        dt_after = t - prev_c["end"]
        if -0.25 <= dt_after <= 1.15:
            g_u = _ed_py_clamp((dt_after + 0.25) / 1.40, 0.0, 1.0)
            g_a = (1.0 - _editorial_smoothstep(0.15, 1.0, g_u)) * 0.24
            if g_a > 0.01:
                g_dy = (-1.0 if ((active_idx - 1) % 2 == 0) else 1.0) * _ed_py_lerp(24.0 * S, 56.0 * S, g_u)
                pw_list = _ed_py_get_cue_words(prev_c)[:6]
                _ed_py_draw_noir_tracked_line(atm_dr, fonts, pw_list, W * 0.5, H * 0.5 + g_dy, 33.0 * S, -1, 1.0, _ed_py_has_arabic(prev_c["text"]), 0.22, S, W * 0.84, base_alpha=g_a)

    _ed_py_composite_pil_onto_f32(frame_f32, atm_im, 1.0)

    # Offscreen Typography Canvas (for God-Ray Occlusion + Crisp Foreground)
    txt_im, txt_dr = _ed_py_get_canvas(chunk_state, "noir_txt", W, H)
    blur_txt_sigma = 0.0

    if intro_win and intro_win["start"] <= t <= intro_win["end"]:
        u_in = _ed_py_clamp((t - intro_win["start"]) / max(0.35, (intro_win["end"] - intro_win["start"]) * 0.45), 0.0, 1.0)
        u_out = _ed_py_clamp((t - (intro_win["end"] - 0.35)) / 0.35, 0.0, 1.0)
        t_al = 1.0 - _editorial_smoothstep(0.0, 1.0, u_out)
        _ed_py_draw_noir_tracked_line(txt_dr, fonts, [{"text": intro_win["title"]}], W * 0.5, H * 0.5, 92.0 * S, -1, u_in, _ed_py_has_arabic(intro_win["title"]), 0.35, S, W * 0.84, base_alpha=t_al)

    if active_cue and not in_outro:
        raw_words = _ed_py_get_cue_words(active_cue)
        is_rtl = _ed_py_has_arabic(active_cue["text"])
        longest_idx = max(range(len(raw_words)), key=lambda i: len(str(raw_words[i].get("text") or "")))
        c_dur = max(0.3, active_cue["end"] - active_cue["start"])
        u_rev = _ed_py_clamp((t - active_cue["start"]) / min(0.95, c_dur * 0.62), 0.0, 1.0)
        u_fo = _ed_py_clamp((t - (active_cue["end"] - 0.28)) / 0.52, 0.0, 1.0)
        z_creep = 1.0 + _ed_py_clamp((t - active_cue["start"]) / c_dur, 0.0, 1.0) * 0.035
        line_al = 1.0 - _editorial_smoothstep(0.0, 1.0, u_fo)
        blur_txt_sigma = u_fo * 10.0 * S
        lines = _editorial_style_split_words_balanced(raw_words, 2) if len(raw_words) > 6 else [raw_words]
        base_ch = (54.0 if len(raw_words) == 1 else 34.0) * S * z_creep
        if len(lines) == 1:
            piv = longest_idx if len(raw_words) >= 2 else 0
            _ed_py_draw_noir_tracked_line(txt_dr, fonts, lines[0], W * 0.5, H * 0.5, base_ch, piv, u_rev, is_rtl, 0.24, S, W * 0.84, base_alpha=line_al)
        else:
            lead = base_ch * 2.05
            _ed_py_draw_noir_tracked_line(txt_dr, fonts, lines[0], W * 0.5, H * 0.5 - lead * 0.5, base_ch, -1, _ed_py_clamp(u_rev * 1.45, 0.0, 1.0), is_rtl, 0.22, S, W * 0.84, base_alpha=line_al)
            _ed_py_draw_noir_tracked_line(txt_dr, fonts, lines[1], W * 0.5, H * 0.5 + lead * 0.5, base_ch, len(lines[1]) - 1, _ed_py_clamp((u_rev - 0.28) * 1.45, 0.0, 1.0), is_rtl, 0.22, S, W * 0.84, base_alpha=line_al)

    if in_outro:
        u_out = _ed_py_clamp((t - t_outro_start) / max(0.1, f_out), 0.0, 1.0)
        sig_txt = ctx_obj["sig_text"]
        grow_ch = _ed_py_lerp(54.0 * S, 136.0 * S, _editorial_smoothstep(0.0, 0.92, u_out))
        blur_txt_sigma = (_ed_py_clamp((u_out - 0.28) / 0.72, 0.0, 1.0) ** 1.7) * 32.0 * S
        sig_al = 1.0 - _editorial_smoothstep(0.55, 0.96, u_out)
        if sig_al > 0.005:
            _ed_py_draw_noir_tracked_line(txt_dr, fonts, [{"text": sig_txt}], W * 0.5, H * 0.5, grow_ch, -1, 1.0, _ed_py_has_arabic(sig_txt), 0.34, S, W * 0.86, base_alpha=sig_al)

    txt_arr = np.asarray(txt_im, dtype=np.uint8)
    light_x = W * 0.5 + math.cos(t * 0.44) * W * 0.19
    light_y = H * 0.46 + math.sin(t * 0.31) * H * 0.11
    ray_str = _ed_py_clamp(0.42 + _editorial_smoothstep(0.45, 0.75, song_prog) * 0.45 + beat_pulse * 0.22, 0.25, 0.98)
    _ed_py_apply_noir_volumetric_rays(frame_f32, txt_arr[:, :, 3], W, H, light_x, light_y, ray_str, S, cv2_mod=cv2_mod)

    if blur_txt_sigma > 0.6 and txt_im.getbbox():
        from PIL import ImageFilter
        txt_im = txt_im.filter(ImageFilter.GaussianBlur(radius=min(36.0, blur_txt_sigma)))
    _ed_py_composite_pil_onto_f32(frame_f32, txt_im, 1.0)

    # 1.5% Anti-Banding Dither
    dither = ctx_obj["noir_dither"]
    d_step = int(t * 24.0)
    dy = np.roll(dither, shift=((d_step * 61) % 192, (d_step * 37) % 192), axis=(0, 1))
    frame_f32 += np.tile(dy, (H // 192 + 1, W // 192 + 1, 1))[:H, :W]
    np.clip(frame_f32, 0.0, 255.0, out=frame_f32)


# ============================================================================
# PYTHON MP4 EXPORT — MODE 14: MONOCHROME VOID & 3D SHATTER (`void_shatter`)
# ============================================================================
def _ed_py_build_void_shards() -> list[dict]:
    shards = []
    for i in range(115):
        v_cnt = 3 + (i % 3)
        verts = []
        base_r = 6.0 + _editorial_style_hash01(i * 41 + 7) * 20.0
        st_x = 0.65 + _editorial_style_hash01(i * 73 + 19) * 1.15
        for v in range(v_cnt):
            a = (v / float(v_cnt)) * math.tau + (_editorial_style_hash01(i * 113 + v * 29) - 0.5) * 0.55
            r = base_r * (0.62 + _editorial_style_hash01(i * 157 + v * 43) * 0.68)
            verts.append((math.cos(a) * r * st_x, math.sin(a) * r))
        theta = (_editorial_style_hash01(i * 199 + 11) - 0.5) * math.tau
        sp_y = (_editorial_style_hash01(i * 233 + 37) - 0.5) * 2.0
        shards.append({
            "verts": verts,
            "ox": (_editorial_style_hash01(i * 53 + 3) - 0.5) * 2.0,
            "oy": (_editorial_style_hash01(i * 89 + 17) - 0.5) * 2.0,
            "vx": math.cos(theta) * (240.0 + _editorial_style_hash01(i * 271 + 5) * 580.0) * (1.25 if i % 2 == 0 else 0.85),
            "vy": sp_y * (130.0 + _editorial_style_hash01(i * 311 + 23) * 290.0),
            "vz": 180.0 + _editorial_style_hash01(i * 353 + 41) * 560.0,
            "rx0": _editorial_style_hash01(i * 397 + 7) * math.tau,
            "ry0": _editorial_style_hash01(i * 431 + 13) * math.tau,
            "rz0": _editorial_style_hash01(i * 467 + 29) * math.tau,
            "wrx": (_editorial_style_hash01(i * 503 + 3) - 0.5) * 11.5,
            "wry": (_editorial_style_hash01(i * 547 + 19) - 0.5) * 13.0,
            "wrz": (_editorial_style_hash01(i * 587 + 31) - 0.5) * 9.5,
        })
    return shards


def _ed_py_draw_void_3d_explosion(dr, W: int, H: int, ox: float, oy: float, span_w: float, span_h: float, dt_burst: float, burst_seed: int, tint_blue: float, shards: list[dict], S: float):
    if dt_burst <= 0.002 or dt_burst > 1.65:
        return
    fov = 760.0 * S
    drag_k = 2.35
    disp_f = (1.0 - math.exp(-drag_k * dt_burst)) / drag_k
    fade_out = 1.0 - _editorial_smoothstep(0.95, 1.62, dt_burst)
    if fade_out <= 0.005:
        return
    alpha_u8 = int(round(fade_out * 255.0))
    lx, ly, lz = 0.22, -0.45, 0.865
    n_sh = len(shards)
    draw_list = []
    for i in range(n_sh):
        sh = shards[(i + burst_seed * 7) % n_sh]
        px = ox + sh["ox"] * span_w * 0.5 + sh["vx"] * S * disp_f
        py = oy + sh["oy"] * span_h * 0.5 + sh["vy"] * S * disp_f
        pz = sh["vz"] * S * disp_f
        if pz > fov * 0.88:
            continue
        persp = fov / max(45.0 * S, fov - pz)
        rx = sh["rx0"] + sh["wrx"] * dt_burst
        ry = sh["ry0"] + sh["wry"] * dt_burst
        rz = sh["rz0"] + sh["wrz"] * dt_burst
        cx_r, sx_r = math.cos(rx), math.sin(rx)
        cy_r, sy_r = math.cos(ry), math.sin(ry)
        cz_r, sz_r = math.cos(rz), math.sin(rz)
        nx0, ny0, nz0 = sy_r * cx_r, -sx_r, cy_r * cx_r
        nx = nx0 * cz_r - ny0 * sz_r
        ny = nx0 * sz_r + ny0 * cz_r
        ndotl = abs(nx * lx + ny * ly + nz0 * lz)
        lum = min(255, int(round(52.0 + (ndotl ** 1.35) * 208.0)))
        pts = []
        for vx0_r, vy0_r in sh["verts"]:
            vx0, vy0 = vx0_r * S, vy0_r * S
            x1 = vx0 * cy_r + vy0 * sx_r * sy_r
            y1 = vy0 * cx_r
            x2 = x1 * cz_r - y1 * sz_r
            y2 = x1 * sz_r + y1 * cz_r
            pts.append((W * 0.5 + (px + x2 - W * 0.5) * persp, H * 0.5 + (py + y2 - H * 0.5) * persp))
        draw_list.append((pz, pts, lum))

    draw_list.sort(key=lambda it: it[0])
    for _, pts, lum in draw_list:
        if tint_blue > 0.02:
            rc = int(round(_ed_py_lerp(lum, lum * 0.08, tint_blue)))
            gc = int(round(_ed_py_lerp(lum, lum * 0.66, tint_blue)))
            bc = int(round(_ed_py_lerp(lum, min(255.0, 160.0 + lum * 0.4), tint_blue)))
            col = (rc, gc, bc, alpha_u8)
        else:
            col = (lum, lum, lum, alpha_u8)
        dr.polygon(pts, fill=col)


def _ed_py_erode_void_stencil(dr, cx: float, cy: float, span_w: float, span_h: float, erosion_amt: float, seed: int, S: float):
    if erosion_amt <= 0.01:
        return
    hole_cnt = int(round(10 + erosion_amt * 46))
    for i in range(hole_cnt):
        hx = cx + (_editorial_style_hash01(seed * 67 + i * 29) - 0.5) * span_w * 1.04
        hy = cy + (_editorial_style_hash01(seed * 103 + i * 47) - 0.5) * span_h * 1.12
        rad = (4.5 + _editorial_style_hash01(seed * 139 + i * 61) * 26.0) * S * erosion_amt
        sides = 3 + (i % 2)
        a0 = _editorial_style_hash01(seed * 173 + i * 19) * math.tau
        pts = []
        for k in range(sides):
            a = a0 + (k / float(sides)) * math.tau + (_editorial_style_hash01(i * 31 + k * 7) - 0.5) * 0.45
            r = rad * (0.65 + _editorial_style_hash01(i * 53 + k * 13) * 0.65)
            pts.append((hx + math.cos(a) * r, hy + math.sin(a) * r))
        dr.polygon(pts, fill=(0, 0, 0, 0))


def _ed_py_render_void_shatter_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict):
    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    cues, fonts, shards = ctx_obj["cues"], ctx_obj["fonts"], ctx_obj["void_shards"]
    ar = _ed_py_sample_audio_reactive(t, ctx_obj)
    beat_pulse = ar["pulse"]

    active_cue, active_idx = None, -1
    for i, c in enumerate(cues):
        if c["start"] - 0.03 <= t <= c["end"] + 0.04:
            active_cue = c
            active_idx = i
            break

    f_out = ctx_obj["fade_out_sec"]
    t_outro_start = ctx_obj["t_outro_start"]
    in_outro = bool(f_out > 0.05 and t >= t_outro_start)
    intro_win = ctx_obj["intro_win"]

    sh_im, sh_dr = _ed_py_get_canvas(chunk_state, "void_shards_im", W, H)
    txt_im, txt_dr = _ed_py_get_canvas(chunk_state, "void_txt_im", W, H)

    # Opening Title + Shatter
    if intro_win and intro_win["start"] <= t <= intro_win["end"] + 1.45:
        dt_out = t - (intro_win["end"] - 0.18)
        is_rtl = _ed_py_has_arabic(intro_win["title"])
        disp = intro_win["title"] if is_rtl else intro_win["title"].upper()
        f_px = max(20, int(round(112.0 * S * (0.92 if is_rtl else 1.18))))
        pil_f = _xp_get_pil_font(fonts["arabic_cond_bold"] if is_rtl else fonts["ultra_cond_black"], f_px)
        tw = min(W * 0.78, _ed_py_measure_text(txt_dr, disp, pil_f, is_rtl))
        if dt_out <= 0.04:
            u_in = _ed_py_clamp((t - intro_win["start"]) / 0.16, 0.0, 1.0)
            sl_y = 22.0 * S * ((1.0 - u_in) ** 3.0)
            _ed_py_draw_text_aligned(txt_dr, W * 0.5, H * 0.5 + sl_y, disp, pil_f, (255, 255, 255, int(round(u_in * 255))), is_rtl)
            er = _ed_py_clamp((t - intro_win["start"]) / max(0.4, intro_win["end"] - intro_win["start"]), 0.0, 1.0) * 0.45 + beat_pulse * 0.25
            _ed_py_erode_void_stencil(txt_dr, W * 0.5, H * 0.5, tw, 115.0 * S, er, 19, S)
        else:
            _ed_py_draw_void_3d_explosion(sh_dr, W, H, W * 0.5, H * 0.5, tw, 115.0 * S, dt_out, 19, 0.0, shards, S)

    # 3D Explosions from recently ended breakdown cues
    for ci, c in enumerate(cues):
        is_brk = bool(c.get("mode") == "interrupt" or (ci % 3 == 2) or ci == len(cues) - 1)
        if not is_brk:
            continue
        dt_b = t - (c["end"] - 0.06)
        if 0.0 < dt_b <= 1.60:
            sp_w = min(W * 0.65, max(180.0 * S, len(str(c.get("text") or "")) * 26.0 * S))
            was_blue = 0.85 if (len(cues) >= 3 and ci == int(len(cues) * 0.62)) else 0.0
            _ed_py_draw_void_3d_explosion(sh_dr, W, H, W * 0.5, H * 0.5, sp_w, 82.0 * S, dt_b, ci + 31, was_blue, shards, S)

    # Active Lyric Line
    if active_cue and not in_outro:
        raw_words = _ed_py_get_cue_words(active_cue)
        is_rtl = _ed_py_has_arabic(active_cue["text"])
        cur_w_idx = 0
        for i, w in enumerate(raw_words):
            if t >= float(w.get("start", active_cue["start"])) - 0.015:
                cur_w_idx = i
        is_brk = bool(active_cue.get("mode") == "interrupt" or ar["energy"] > 0.64 or (active_idx % 3 == 2))
        is_asym = (not is_brk) and len(raw_words) <= 3 and (active_idx % 5 == 1)
        is_blue_cue = (len(cues) >= 3 and active_idx == int(len(cues) * 0.62))

        cap_h = (82.0 if is_brk else (49.0 if is_asym else 43.0)) * S
        f_px = max(16, int(round(cap_h * (1.15 if is_rtl else 1.32))))
        pil_f = _xp_get_pil_font(fonts["arabic_cond_bold"] if is_rtl else fonts["ultra_cond_black"], f_px)
        anchor_x = (W * (0.32 if is_rtl else 0.68)) if is_asym else (W * 0.5)
        lines = _editorial_style_split_words_balanced(raw_words, 2) if ((not is_brk) and len(raw_words) > 6) else [raw_words]
        line_lead = cap_h * 1.38
        w_global = 0
        tot_span_w = 160.0 * S

        for li, l_words in enumerate(lines):
            ly = H * 0.5 + (0.0 if len(lines) == 1 else (-line_lead * 0.5 if li == 0 else line_lead * 0.5))
            gap_w = max(12.0 * S, f_px * 0.28)
            meas = []
            for idx, w in enumerate(l_words):
                d_s = str(w.get("text") or "").strip()
                if not is_rtl:
                    d_s = d_s.upper()
                meas.append({"w": w, "w_idx": w_global + idx, "disp": d_s, "width": _ed_py_measure_text(txt_dr, d_s, pil_f, is_rtl)})
            w_global += len(l_words)
            raw_lw = sum(m["width"] for m in meas) + max(0, len(meas) - 1) * gap_w
            max_w = W * (0.52 if is_asym else 0.84)
            fit = (max_w / raw_lw) if raw_lw > max_w and raw_lw > 1.0 else 1.0
            line_f = pil_f if fit >= 0.99 else _xp_get_pil_font(fonts["arabic_cond_bold"] if is_rtl else fonts["ultra_cond_black"], max(12, int(round(f_px * fit))))
            tot_span_w = max(tot_span_w, raw_lw * fit)
            eff_lw = raw_lw * fit
            eff_gap = gap_w * fit

            x_cur = anchor_x + (eff_lw * 0.5 if is_rtl else -eff_lw * 0.5)
            for item in meas:
                ww_f = item["width"] * fit
                w_start = float(item["w"].get("start", active_cue["start"]))
                w_end = float(item["w"].get("end", active_cue["end"]))
                dt_w = t - w_start
                if dt_w < -0.02:
                    x_cur += -(ww_f + eff_gap) if is_rtl else (ww_f + eff_gap)
                    continue
                u_sl = _ed_py_clamp(dt_w / 0.135, 0.0, 1.0)
                sl_dy = 20.0 * S * ((1.0 - u_sl) ** 3.0)
                is_cur = (item["w_idx"] == cur_w_idx)
                fill_rgb = (255, 255, 255) if is_cur else (97, 97, 97)
                if is_cur and is_blue_cue:
                    u_bl = _ed_py_clamp(dt_w / max(0.22, w_end - w_start), 0.0, 1.0)
                    fill_rgb = (int(round(_ed_py_lerp(0, 24, u_bl))), int(round(_ed_py_lerp(168, 34, u_bl))), int(round(_ed_py_lerp(255, 196, u_bl))))

                wx_c = (x_cur - ww_f * 0.5) if is_rtl else (x_cur + ww_f * 0.5)
                if is_cur and 0.0 <= dt_w < 0.34:
                    u_gh = dt_w / 0.34
                    _ed_py_draw_text_aligned(txt_dr, wx_c, ly + (16.0 + u_gh * 22.0) * S, item["disp"], line_f, (115, 115, 115, int(round((1.0 - u_gh) * 66))), is_rtl)

                use_strobe = (not is_rtl) and is_cur and (not is_blue_cue) and (len(raw_words) <= 2 or is_asym) and len(item["disp"]) >= 3
                if use_strobe:
                    chars = list(item["disp"])
                    hot_c = int(t * 14.0) % len(chars)
                    cx_ch = x_cur
                    for ci_c, ch_s in enumerate(chars):
                        cw_c = _ed_py_measure_text(txt_dr, ch_s, line_f, False)
                        is_hot = (ci_c == hot_c) or (ar["on_beat"] and ci_c == (hot_c + 1) % len(chars))
                        cc_rgb = (255, 255, 255) if is_hot else (74, 74, 74)
                        _ed_py_draw_text_aligned(txt_dr, cx_ch, ly + sl_dy, ch_s, line_f, cc_rgb + (int(round(u_sl * 255)),), False, align="left")
                        cx_ch += cw_c
                else:
                    if u_sl < 0.85:
                        _ed_py_draw_text_aligned(txt_dr, wx_c, ly + sl_dy + 7.0 * S, item["disp"], line_f, fill_rgb + (int(round(0.28 * u_sl * 255)),), is_rtl)
                    _ed_py_draw_text_aligned(txt_dr, wx_c, ly + sl_dy, item["disp"], line_f, fill_rgb + (int(round(_ed_py_clamp(u_sl * 1.35, 0.0, 1.0) * 255)),), is_rtl)

                x_cur += -(ww_f + eff_gap) if is_rtl else (ww_f + eff_gap)

        if is_brk:
            cue_u = _ed_py_clamp((t - active_cue["start"]) / max(0.25, active_cue["end"] - active_cue["start"]), 0.0, 1.0)
            er_amt = _ed_py_clamp((cue_u ** 1.45) * 0.72 + beat_pulse * 0.26, 0.0, 0.92)
            _ed_py_erode_void_stencil(txt_dr, anchor_x, H * 0.5, tot_span_w, cap_h * 1.4, er_amt, active_idx * 23 + int(t * 8.0), S)

    if in_outro:
        u_out = _ed_py_clamp((t - t_outro_start) / max(0.1, f_out), 0.0, 1.0)
        sig_txt = ctx_obj["sig_text"]
        is_rtl = _ed_py_has_arabic(sig_txt)
        disp = sig_txt if is_rtl else sig_txt.upper()
        if u_out < 0.46:
            pil_f = _xp_get_pil_font(fonts["arabic_cond_bold"] if is_rtl else fonts["ultra_cond_black"], max(20, int(round(96.0 * S))))
            _ed_py_draw_text_aligned(txt_dr, W * 0.5, H * 0.5, disp, pil_f, (255, 255, 255, 255), is_rtl)
            _ed_py_erode_void_stencil(txt_dr, W * 0.5, H * 0.5, W * 0.48, 100.0 * S, (u_out / 0.46) * 0.68, 777, S)
        else:
            _ed_py_draw_void_3d_explosion(sh_dr, W, H, W * 0.5, H * 0.5, W * 0.48, 100.0 * S, (u_out - 0.46) * max(1.2, f_out), 777, 0.0, shards, S)

    _ed_py_composite_pil_onto_f32(frame_f32, sh_im, 1.0)
    _ed_py_composite_pil_onto_f32(frame_f32, txt_im, 1.0)


# ============================================================================
# PYTHON MP4 EXPORT — MODE 15: 2.39:1 VOLUMETRIC NEBULA (`nebula_pts`)
# ============================================================================
def _ed_py_nebula_word_volume(chunk_cache: dict, fonts: dict, word_text: str, is_rtl: bool) -> Optional[dict]:
    from PIL import Image, ImageDraw
    import numpy as np

    raw = str(word_text or "").strip()
    if not raw:
        return None
    disp = raw if is_rtl else raw.upper()
    key = ("neb_vol", is_rtl, disp)
    hit = chunk_cache.get(key)
    if hit is not None:
        return hit

    gw = min(260, max(96, len(disp) * 34))
    gh = 86
    im = Image.new("RGBA", (gw, gh), (0, 0, 0, 0))
    dr = ImageDraw.Draw(im)
    pil_f = _xp_get_pil_font(fonts["arabic_heavy"] if is_rtl else fonts["wide_heavy"], 60)
    tw = _ed_py_measure_text(dr, disp, pil_f, is_rtl)
    if tw > gw * 0.92 and tw > 1.0:
        pil_f = _xp_get_pil_font(fonts["arabic_heavy"] if is_rtl else fonts["wide_heavy"], max(18, int(round(60.0 * (gw * 0.92) / tw))))
    _ed_py_draw_text_aligned(dr, gw * 0.5, gh * 0.52, disp, pil_f, (255, 255, 255, 255), is_rtl)
    a_arr = np.asarray(im, dtype=np.uint8)[:, :, 3]

    ys, xs = np.where(a_arr[1::2, 1::2] > 105)
    gx = xs * 2 + 1
    gy = ys * 2 + 1
    if gx.size == 0:
        return None
    min_x, max_x = int(gx.min()), int(gx.max())
    span_x = max(12.0, float(max_x - min_x))
    cx_g, cy_g = (min_x + max_x) * 0.5, gh * 0.5

    a_l = np.where(gx >= 2, a_arr[gy, np.maximum(0, gx - 2)], 0)
    a_r = np.where(gx + 2 < gw, a_arr[gy, np.minimum(gw - 1, gx + 2)], 0)
    is_rim = (a_l < 90) | (a_r < 90)
    idx_arr = np.arange(gx.size, dtype=np.int64)
    seeds = np.array([_editorial_style_hash01(int(k) * 59 + 17) for k in idx_arr], dtype=np.float32)

    if gx.size > 900:
        gx = gx[::2]
        gy = gy[::2]
        is_rim = is_rim[::2]
        seeds = seeds[::2]

    res = {
        "disp": disp,
        "aspect": span_x / float(gh),
        "nx": ((gx.astype(np.float32) - cx_g) / (span_x * 0.5)).astype(np.float32),
        "ny": ((gy.astype(np.float32) - cy_g) / (gh * 0.5)).astype(np.float32),
        "is_rim": is_rim,
        "seed": seeds,
    }
    if len(chunk_cache) > 120:
        chunk_cache.clear()
    chunk_cache[key] = res
    return res


def _ed_py_splat_nebula_sculpted_word(
    p_buf: "np.ndarray",
    vol: Optional[dict],
    W: int,
    H: int,
    t: float,
    u_morph_in: float,
    u_shock: float,
    beat_pulse: float,
    energy: float,
    is_crimson: bool,
    S: float,
    shrink: float = 1.0,
):
    import numpy as np

    if not vol or vol["nx"].size == 0 or shrink <= 0.02:
        return
    active_h = H * 0.76
    is_giant = len(vol["disp"]) <= 2
    target_h = active_h * (0.62 if is_giant else 0.36) * shrink
    target_w = target_h * vol["aspect"]
    if target_w > W * 0.80 * shrink:
        f = (W * 0.80 * shrink) / max(1.0, target_w)
        target_w *= f
        target_h *= f

    cam_yaw = math.sin(t * 0.52) * 0.27
    cam_pitch = math.cos(t * 0.37) * 0.11
    cy_w, sy_w = math.cos(cam_yaw), math.sin(cam_yaw)
    cp_w, sp_w = math.cos(cam_pitch), math.sin(cam_pitch)
    fov = 740.0 * S
    z_focus = math.sin(t * 0.85) * 28.0 * S
    z_thick = (32.0 if is_giant else 22.0) * S * shrink
    sub_amp = (10.0 + beat_pulse * 30.0 + energy * 14.0) * S * shrink

    nx = vol["nx"]
    ny = vol["ny"]
    seeds = vol["seed"]
    is_rim = vol["is_rim"]
    wave_phase = (nx + 1.0) * 0.5
    u_local = np.clip((u_morph_in * 1.55) - wave_phase * 0.52, 0.0, 1.0)
    valid_u = u_local > 0.01
    if not np.any(valid_u):
        return

    edge_mult = 0.75 + 1.45 * np.abs(nx)
    fade_shock = 1.0 - _editorial_smoothstep(0.55, 1.0, u_shock)
    u_sm = u_local * u_local * (3.0 - 2.0 * u_local)

    for zi, z_slice in enumerate((-2, -1, 0, 1, 2)):
        z_norm = zi / 4.0
        if z_slice == 0:
            base_c = np.array([255.0, 232.0, 255.0], dtype=np.float32)
        elif z_norm < 0.5:
            base_c = np.array([185.0, 24.0, 255.0] if is_crimson else [46.0, 92.0, 255.0], dtype=np.float32)
        else:
            base_c = np.array([255.0, 30.0, 200.0], dtype=np.float32)

        cf_x = nx * 3.8 + t * 2.1 + z_slice * 0.45
        cf_y = ny * 4.2 - t * 1.7 + seeds * 2.0
        c_dx = np.sin(cf_y) * (sub_amp * 0.65) * edge_mult
        c_dy = np.cos(cf_x) * (sub_amp * 0.85) * edge_mult
        c_dz = np.sin(cf_x + cf_y) * (sub_amp * 0.95) * edge_mult

        if u_shock > 0.005:
            r_len = np.sqrt(nx * nx + ny * ny + (z_slice * 0.35) ** 2) + 0.15
            sw_a = u_shock * 3.8 + seeds * 6.2831853
            burst = (u_shock ** 1.35) * 340.0 * S
            d_x = (nx / r_len * np.cos(sw_a) - ny / r_len * np.sin(sw_a) * 0.5) * burst
            d_y = (ny / r_len * np.cos(sw_a) + nx / r_len * np.sin(sw_a) * 0.5) * burst - u_shock * 55.0 * S
            d_z = (z_slice * 0.4 + np.sin(sw_a)) * burst * 0.85
        else:
            d_x = 0.0
            d_y = 0.0
            d_z = 0.0

        fold_z = (1.0 - u_sm) * 180.0 * S * (seeds - 0.5)
        x0 = nx * (target_w * 0.5) + c_dx + d_x
        y0 = ny * (target_h * 0.5) + c_dy + d_y
        z0 = z_slice * z_thick + c_dz + d_z + fold_z

        x1 = x0 * cy_w + z0 * sy_w
        z1 = -x0 * sy_w + z0 * cy_w
        y2 = y0 * cp_w - z1 * sp_w
        z2 = y0 * sp_w + z1 * cp_w

        vis = valid_u & (z2 <= fov * 0.86)
        if not np.any(vis):
            continue
        persp = fov / np.maximum(60.0 * S, fov - z2)
        sx = W * 0.5 + x1 * persp
        sy = H * 0.5 + y2 * persp
        ix = np.rint(sx).astype(np.int32)
        iy = np.rint(sy).astype(np.int32)
        in_b = vis & (ix >= 1) & (ix < W - 2) & (iy >= 1) & (iy < H - 2)
        if not np.any(in_b):
            continue

        ix_v = ix[in_b]
        iy_v = iy[in_b]
        pa = np.clip((0.88 if z_slice == 0 else 0.46) * fade_shock * u_local[in_b], 0.04, 0.95)[:, None]
        cols = np.broadcast_to(base_c[None, :], (ix_v.size, 3)).copy()
        if z_slice == 0:
            rim_m = is_rim[in_b]
            cols[rim_m] = 255.0
        contrib = cols * pa * np.float32(0.68)
        for dy_o in (0, 1):
            for dx_o in (0, 1):
                np.add.at(p_buf, (iy_v + dy_o, ix_v + dx_o), contrib)


def _ed_py_render_nebula_pts_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict):
    import numpy as np

    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    bar_h = ctx_obj["bar_h"]
    cues, fonts, cv2_mod = ctx_obj["cues"], ctx_obj["fonts"], ctx_obj["cv2"]
    total_dur = ctx_obj["total_dur"]
    song_prog = _ed_py_clamp(t / max(1.0, total_dur), 0.0, 1.0)
    ar = _ed_py_sample_audio_reactive(t, ctx_obj)
    beat_pulse = ar["pulse"]
    is_crimson = (song_prog >= 0.68)

    if is_crimson:
        w_cr = _editorial_smoothstep(0.68, 0.78, song_prog)
        act_slice = frame_f32[bar_h:H - bar_h, :, :]
        act_slice *= np.float32(1.0 - 0.55 * w_cr)
        act_slice += np.array([72.0, 6.0, 28.0], dtype=np.float32)[None, None, :] * np.float32(0.65 * w_cr)

    # Additive Volumetric Particle & Wireframe Buffer
    p_im, p_dr = _ed_py_get_canvas(chunk_state, "neb_wire_im", W, H)

    # 1. 3D Delaunay / Plexus Perspective Floor
    cols_g, rows_g = 15, 6
    fov_f = 620.0 * S
    grid = []
    for r in range(rows_g):
        z = (r / float(rows_g - 1)) * 520.0 * S - 120.0 * S
        persp = fov_f / max(90.0 * S, fov_f + z)
        row_arr = []
        for c in range(cols_g):
            u = (c / float(cols_g - 1)) - 0.5
            wx = u * W * 1.45
            wy = H * 0.31 + math.sin(u * 9.0 + t * 1.8 + r * 0.7) * (12.0 + beat_pulse * 18.0) * S
            row_arr.append((W * 0.5 + wx * persp, H * 0.54 + wy * persp))
        grid.append(row_arr)
    w_col = (255, 56, 180, 44) if is_crimson else (78, 124, 255, 44)
    lw_p = max(1, int(round(1.15 * S)))
    for r in range(rows_g - 1):
        for c in range(cols_g - 1):
            p00, p10, p01 = grid[r][c], grid[r][c + 1], grid[r + 1][c]
            p_dr.line([p00, p10], fill=w_col, width=lw_p)
            p_dr.line([p00, p01], fill=w_col, width=lw_p)
            p_dr.line([p10, p01], fill=w_col, width=lw_p)

    # 2. Ambient Curl-Noise Swarm + Shallow DOF Bokeh Discs
    swarm = ctx_obj["nebula_swarm"]
    fov_s = 700.0 * S
    for sp in swarm:
        ang = t * 0.28 + sp[4]
        wx = (sp[0] * math.cos(ang * 0.4) + math.sin(t * 0.7 + sp[1] * 3.0) * 0.18) * W * 0.52
        wy = (sp[1] + math.cos(t * 0.55 + sp[0] * 2.6) * 0.14) * H * 0.38
        wz = (((sp[2] + t * 0.16) % 2.0 + 2.0) % 2.0 - 1.0) * 480.0 * S
        persp = fov_s / max(65.0 * S, fov_s - wz)
        px, py = W * 0.5 + wx * persp, H * 0.5 + wy * persp
        if py < bar_h - 20.0 * S or py > H - bar_h + 20.0 * S or px < -20 or px > W + 20:
            continue
        hu = sp[3]
        rc, gc, bc = (46, 92, 255) if hu < 0.45 else ((140, 43, 255) if hu < 0.78 else (255, 30, 200))
        if wz > 210.0 * S:
            br = _ed_py_clamp((5.0 + (wz - 210.0 * S) * 0.045) * S, 4.0 * S, 18.0 * S)
            p_dr.ellipse([px - br, py - br, px + br, py + br], fill=(rc, gc, bc, 28))
        else:
            sz = max(1.0, 2.0 * S * persp)
            p_dr.rectangle([px - sz * 0.5, py - sz * 0.5, px + sz * 0.5, py + sz * 0.5], fill=(rc, gc, bc, 125))

    p_arr = np.asarray(p_im, dtype=np.float32)
    p_buf = p_arr[:, :, :3] * (p_arr[:, :, 3:4] * np.float32(1.0 / 255.0))

    # 3. Sculpted 3D Point-Strand Word Volume
    active_cue = None
    for c in cues:
        if c["start"] - 0.04 <= t <= c["end"] + 0.36:
            active_cue = c
            break

    f_out = ctx_obj["fade_out_sec"]
    t_outro_start = ctx_obj["t_outro_start"]
    in_outro = bool(f_out > 0.05 and t >= t_outro_start)
    intro_win = ctx_obj["intro_win"]
    vol_cache = chunk_state.setdefault("neb_vol_cache", {})

    if intro_win and intro_win["start"] <= t <= intro_win["end"] + 0.35:
        u_in = _ed_py_clamp((t - intro_win["start"]) / 0.55, 0.0, 1.0)
        u_sh = _ed_py_clamp((t - (intro_win["end"] - 0.25)) / 0.55, 0.0, 1.0)
        vol = _ed_py_nebula_word_volume(vol_cache, fonts, intro_win["title"], _ed_py_has_arabic(intro_win["title"]))
        _ed_py_splat_nebula_sculpted_word(p_buf, vol, W, H, t, u_in, u_sh, beat_pulse, ar["energy"], is_crimson, S)

    if active_cue and not in_outro:
        raw_words = _ed_py_get_cue_words(active_cue)
        is_rtl = _ed_py_has_arabic(active_cue["text"])
        cur_w_idx = 0
        for i, w in enumerate(raw_words):
            if t >= float(w.get("start", active_cue["start"])) - 0.04:
                cur_w_idx = i
        cur_w = raw_words[cur_w_idx]
        w_start = float(cur_w.get("start", active_cue["start"]))
        w_end = float(cur_w.get("end", active_cue["end"]))
        w_dur = max(0.22, w_end - w_start)
        u_morph = _ed_py_clamp((t - (w_start - 0.04)) / min(0.28, w_dur * 0.45), 0.0, 1.0)
        u_sh = _ed_py_clamp((t - (active_cue["end"] - 0.16)) / 0.50, 0.0, 1.0) if (cur_w_idx == len(raw_words) - 1) else 0.0

        if cur_w_idx > 0:
            prev_w = raw_words[cur_w_idx - 1]
            dt_prev = t - float(prev_w.get("end", w_start))
            if -0.08 <= dt_prev <= 0.34:
                p_vol = _ed_py_nebula_word_volume(vol_cache, fonts, str(prev_w.get("text") or ""), is_rtl)
                _ed_py_splat_nebula_sculpted_word(p_buf, p_vol, W, H, t, 1.0, _ed_py_clamp((dt_prev + 0.08) / 0.42, 0.0, 1.0), beat_pulse, ar["energy"], is_crimson, S)

        c_vol = _ed_py_nebula_word_volume(vol_cache, fonts, str(cur_w.get("text") or ""), is_rtl)
        _ed_py_splat_nebula_sculpted_word(p_buf, c_vol, W, H, t, u_morph, u_sh, beat_pulse, ar["energy"], is_crimson, S)

    if in_outro:
        u_out = _ed_py_clamp((t - t_outro_start) / max(0.1, f_out), 0.0, 1.0)
        sig_txt = ctx_obj["sig_text"]
        vol = _ed_py_nebula_word_volume(vol_cache, fonts, sig_txt, _ed_py_has_arabic(sig_txt))
        u_col = _ed_py_clamp((u_out - 0.45) / 0.50, 0.0, 1.0)
        shrink = 1.0 - _editorial_smoothstep(0.0, 1.0, u_col) * 0.92
        _ed_py_splat_nebula_sculpted_word(p_buf, vol, W, H, t, 1.0, u_col * 0.65, beat_pulse, ar["energy"], True, S, shrink=shrink)

    np.clip(p_buf, 0.0, 255.0, out=p_buf)

    # 4. Chromatic Dispersion Fringes + Additive Halation
    sh_px = max(1, int(round((2.8 + beat_pulse * 5.2) * S)))
    frame_f32[:, :W - sh_px, 1:] += p_buf[:, sh_px:, 1:] * np.float32(0.32)
    frame_f32[:, sh_px:, 0] += p_buf[:, :W - sh_px, 0] * np.float32(0.34)
    frame_f32[:, sh_px:, 2] += p_buf[:, :W - sh_px, 2] * np.float32(0.28)
    frame_f32 += p_buf
    bloom = _editorial_style_gaussian_blur_f32(p_buf, max(1.8, 4.5 * S), cv2_mod=cv2_mod)
    frame_f32 += bloom * np.float32(0.28 + beat_pulse * 0.18)
    np.clip(frame_f32, 0.0, 255.0, out=frame_f32)

    if bar_h > 0:
        frame_f32[:bar_h, :, :] = 0.0
        frame_f32[H - bar_h:, :, :] = 0.0


# ============================================================================
# PYTHON MP4 EXPORT — MODE 16: CLI TERMINAL VS BRUSH LOW-POLY (`cli_lowpoly`)
# ============================================================================
def _ed_py_draw_cli_platonic_solid(dr, cx: float, cy: float, rad: float, kind: int, t: float, seed: int):
    rx, ry = t * 0.55 + seed * 1.3, t * 0.72 + seed * 2.1
    cx_r, sx_r = math.cos(rx), math.sin(rx)
    cy_r, sy_r = math.cos(ry), math.sin(ry)

    def _rot(x, y, z):
        y1 = y * cx_r - z * sx_r
        z1 = y * sx_r + z * cx_r
        x2 = x * cy_r + z1 * sy_r
        z2 = -x * sy_r + z1 * cy_r
        return (cx + x2 * rad, cy + y1 * rad, z2)

    if kind == 0:
        v3 = [(0, -1, 0), (1, 0, 0), (0, 0, 1), (-1, 0, 0), (0, 0, -1), (0, 1, 0)]
        faces = [(0, 1, 2), (0, 2, 3), (0, 3, 4), (0, 4, 1), (5, 2, 1), (5, 3, 2), (5, 4, 3), (5, 1, 4)]
    else:
        v3 = [(0, -1.05, 0), (0.95, 0.65, 0.65), (-0.95, 0.65, 0.65), (0, 0.65, -0.98)]
        faces = [(0, 1, 2), (0, 2, 3), (0, 3, 1), (1, 3, 2)]
    pv = [_rot(*v) for v in v3]
    order = sorted([((pv[f[0]][2] + pv[f[1]][2] + pv[f[2]][2]) / 3.0, fi, f) for fi, f in enumerate(faces)], key=lambda it: it[0])
    cols = [(234, 234, 240, 198), (181, 120, 255, 160), (255, 217, 166, 184), (156, 158, 176, 175)]
    for _, fi, f in order:
        dr.polygon([(pv[f[0]][0], pv[f[0]][1]), (pv[f[1]][0], pv[f[1]][1]), (pv[f[2]][0], pv[f[2]][1])], fill=cols[fi % 4], outline=(20, 18, 36, 170))


def _ed_py_draw_cli_articulated_hand(dr, cx: float, base_y: float, scale_h: float, t: float, beat_pulse: float, mosaic_prog: float, is_far_hand: bool, S: float):
    breathe_y = math.sin(t * 2.1 + (1.5 if is_far_hand else 0.0)) * 8.0 * S
    ox, oy = cx, base_y + breathe_y
    sgn_rot = -1.0 if is_far_hand else 1.0
    u = scale_h / 480.0

    def _xf(px, py):
        return (ox + px * u * sgn_rot, oy + py * u * sgn_rot)

    if mosaic_prog < 0.98:
        blk = max(10.0 * S, (38.0 - mosaic_prog * 26.0) * S)
        by = -440.0 * u
        while by < 0.0:
            row_w = max(8.0, (1.0 - abs(by + 220.0 * u) / max(1.0, 280.0 * u)) * 185.0 * u)
            bx = -row_w
            while bx <= row_w:
                if _editorial_style_hash01(int(round(bx * 7 + by * 13))) < mosaic_prog * 1.15:
                    p0 = (ox + bx * sgn_rot, oy + by * sgn_rot)
                    p1 = (p0[0] + blk * 0.92 * sgn_rot, p0[1] + blk * 0.92 * sgn_rot)
                    dr.rectangle([min(p0[0], p1[0]), min(p0[1], p1[1]), max(p0[0], p1[0]), max(p0[1], p1[1])], fill=(255, 255, 255, 255))
                bx += blk
            by += blk
        if mosaic_prog < 0.72:
            return

    ink_w = max(1, int(round(2.3 * S)))

    def _facet(pts_local, rgb_t):
        poly = [_xf(p[0], p[1]) for p in pts_local]
        dr.polygon(poly, fill=rgb_t + (255,), outline=(17, 18, 26, 255))
        dr.line(poly + [poly[0]], fill=(17, 18, 26, 255), width=ink_w)

    _facet([(-62, 20), (0, -55), (-52, -135)], (156, 158, 176))
    _facet([(62, 20), (0, -55), (52, -135)], (75, 78, 98))
    _facet([(-62, 20), (62, 20), (0, -55)], (234, 234, 240))
    _facet([(-52, -135), (0, -55), (0, -155)], (234, 234, 240))
    _facet([(52, -135), (0, -55), (0, -155)], (156, 158, 176))
    _facet([(-52, -135), (0, -155), (-74, -248)], (234, 234, 240))
    _facet([(0, -155), (52, -135), (70, -242)], (156, 158, 176))
    _facet([(-74, -248), (0, -155), (0, -268)], (234, 234, 240))
    _facet([(0, -155), (70, -242), (0, -268)], (75, 78, 98))

    curl = math.sin(t * 2.4) * 5.0 + beat_pulse * 9.0
    fingers = [
        (-74, -222, -0.46, 118.0, 26.0),
        (-54, -258, -0.14, 158.0 - curl, 24.0),
        (-16, -268, -0.02, 178.0 - curl, 25.0),
        (22, -264, 0.09, 162.0 - curl, 24.0),
        (56, -248, 0.22, 128.0 - curl, 21.0),
    ]
    seam_w = max(2, int(round((2.8 + beat_pulse * 1.8) * S)))
    for bx_f, by_f, ang_f, ln_f, w_f in fingers:
        ca, sa = math.cos(ang_f), math.sin(ang_f)

        def _fpt(lx_p, ly_p):
            rx_p = bx_f + (lx_p * ca - ly_p * sa)
            ry_p = by_f + (lx_p * sa + ly_p * ca)
            return _xf(rx_p, ry_p)

        s1, s2, s3 = ln_f * 0.48, ln_f * 0.84, ln_f
        hw = w_f * 0.5
        for tri, col_t in (
            ([(-hw, 0), (0, -s1), (hw, 0)], (234, 234, 240)),
            ([(-hw, 0), (-hw * 0.82, -s1), (0, -s1)], (156, 158, 176)),
            ([(hw, 0), (0, -s1), (hw * 0.82, -s1)], (75, 78, 98)),
            ([(-hw * 0.82, -s1), (0, -s2), (hw * 0.82, -s1)], (234, 234, 240)),
            ([(hw * 0.82, -s1), (0, -s2), (hw * 0.65, -s2)], (75, 78, 98)),
            ([(-hw * 0.65, -s2), (0, -s3), (hw * 0.65, -s2)], (234, 234, 240)),
        ):
            fp = [_fpt(p[0], p[1]) for p in tri]
            dr.polygon(fp, fill=col_t + (255,))
            dr.line(fp + [fp[0]], fill=(17, 18, 26, 255), width=ink_w)
        dr.line([_fpt(-hw, 0), _fpt(hw, 0)], fill=(232, 106, 216, 255), width=seam_w)
        dr.line([_fpt(-hw * 0.82, -s1), _fpt(hw * 0.82, -s1)], fill=(232, 106, 216, 255), width=seam_w)
        dr.line([_fpt(-hw * 0.65, -s2), _fpt(hw * 0.65, -s2)], fill=(232, 106, 216, 255), width=seam_w)

    dr.line([_xf(-52, -135), _xf(0, -155), _xf(52, -135)], fill=(232, 106, 216, 255), width=seam_w + 1)
    dr.line([_xf(0, -55), _xf(0, -268)], fill=(232, 106, 216, 255), width=seam_w + 1)


def _ed_py_render_cli_lowpoly_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict):
    from PIL import Image, ImageDraw
    import numpy as np

    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    cues, fonts = ctx_obj["cues"], ctx_obj["fonts"]
    total_dur = ctx_obj["total_dur"]
    has_media = ctx_obj["has_bg_media"]
    song_prog = _ed_py_clamp(t / max(1.0, total_dur), 0.0, 1.0)
    ar = _ed_py_sample_audio_reactive(t, ctx_obj)
    beat_pulse = ar["pulse"]

    env_float = song_prog * 4.0
    env_idx = min(3, int(env_float))
    env_frac = env_float - int(env_float)
    vsync_u = (env_frac / 0.06) if (env_idx > 0 and env_frac < 0.06) else 0.0

    # 1. Sky Gradient for current Low-Poly World
    sky_stops = [
        ((196.0, 204.0, 98.0), (238.0, 123.0, 132.0), (29.0, 26.0, 61.0)),
        ((8.0, 17.0, 26.0), (40.0, 28.0, 77.0), (9.0, 10.0, 20.0)),
        ((255.0, 245.0, 196.0), (216.0, 214.0, 232.0), (46.0, 48.0, 72.0)),
        ((34.0, 146.0, 220.0), (229.0, 229.0, 124.0), (17.0, 46.0, 30.0)),
    ][env_idx]
    vy = ctx_obj["vy_col"]  # (H, 1, 1)
    c_top = np.array(sky_stops[0], dtype=np.float32)[None, None, :]
    c_mid = np.array(sky_stops[1], dtype=np.float32)[None, None, :]
    c_bot = np.array(sky_stops[2], dtype=np.float32)[None, None, :]
    u1 = np.clip(vy * np.float32(2.1), 0.0, 1.0)
    u2 = np.clip((vy - np.float32(0.476)) * np.float32(1.908), 0.0, 1.0)
    sky_f32 = np.where(vy < np.float32(0.476), c_top * (1.0 - u1) + c_mid * u1, c_mid * (1.0 - u2) + c_bot * u2).astype(np.float32)
    if has_media:
        frame_f32 *= np.float32(0.28)
        frame_f32 += sky_f32 * np.float32(0.72)
    else:
        frame_f32[:] = sky_f32

    im, dr = _ed_py_get_canvas(chunk_state, "cli_main", W, H)

    if env_idx == 1:
        mx, my, mr = W * 0.5, H * (0.37 - math.sin(t * 0.15) * 0.03), 54.0 * S
        dr.ellipse([mx - mr, my - mr, mx + mr, my + mr], fill=(255, 242, 166, 255))
        dr.ellipse([mx + mr * 0.34 - mr * 0.86, my - mr * 0.16 - mr * 0.86, mx + mr * 0.34 + mr * 0.86, my - mr * 0.16 + mr * 0.86], fill=(29, 24, 59, 255))

    for p_i in range(4):
        px = W * (0.14 + p_i * 0.24) + math.sin(t * 0.4 + p_i * 1.7) * 24.0 * S
        py = H * (0.16 + (p_i % 2) * 0.08) + math.cos(t * 0.5 + p_i) * 14.0 * S
        _ed_py_draw_cli_platonic_solid(dr, px, py, (22.0 + (p_i % 2) * 9.0) * S, p_i % 2, t, p_i + 3)

    # Rushing 3D Valley / Gorge Mesh
    rows_m, cols_m = 15, 17
    fov_m = 560.0 * S
    z_spd = 2.6
    z_frac = (t * z_spd) % 1.0
    z_row_base = int(t * z_spd)
    vp_x, vp_y = W * 0.5, H * 0.43
    grid = []
    for r in range(rows_m):
        z_norm = (rows_m - 1 - r + (1.0 - z_frac)) / float(rows_m)
        persp = fov_m / (fov_m + z_norm * 1150.0 * S)
        w_row_id = z_row_base + r
        row_pts = []
        for c in range(cols_m):
            u = (c / float(cols_m - 1)) * 2.0 - 1.0
            cliff_m = _ed_py_clamp((abs(u) - 0.14) / 0.86, 0.0, 1.0) ** 1.45
            n_val = _editorial_style_hash01(w_row_id * 73 + c * 31)
            elev = cliff_m * (190.0 + n_val * 210.0) * S * (1.0 + beat_pulse * 0.48 + ar["energy"] * 0.22) * (1.55 if env_idx >= 2 else 1.0)
            row_pts.append((vp_x + u * W * 1.32 * persp, vp_y + (235.0 * S - elev) * persp, n_val))
        grid.append(row_pts)

    for r in range(rows_m - 1):
        for c in range(cols_m - 1):
            p00, p10, p01, p11 = grid[r][c], grid[r][c + 1], grid[r + 1][c], grid[r + 1][c + 1]
            sh_u = (p00[2] + p10[2]) * 0.5
            if env_idx == 0:
                fa, fb = (43, 42, 90, 224), (31, 29, 71, 232)
                st_c = (181, 120, 255, 235) if c < cols_m // 2 else (255, 217, 166, 235)
            elif env_idx == 1:
                fa, fb = (14, 16, 34, 230), (22, 18, 46, 235)
                st_c = (255, 82, 168, 240) if (r % 2 == 0) else (255, 182, 107, 240)
            elif env_idx == 2:
                fa = (165, 166, 200, 255) if sh_u > 0.5 else (115, 118, 156, 255)
                fb = (88, 91, 125, 255) if sh_u > 0.5 else (61, 64, 91, 255)
                st_c = (28, 30, 46, 140)
            else:
                fa = (114, 188, 89, 255) if sh_u > 0.5 else (47, 130, 77, 255)
                fb = (38, 107, 63, 255) if sh_u > 0.5 else (23, 62, 41, 255)
                st_c = (12, 32, 20, 140)
            dr.polygon([(p00[0], p00[1]), (p10[0], p10[1]), (p01[0], p01[1])], fill=fa, outline=st_c)
            dr.polygon([(p10[0], p10[1]), (p11[0], p11[1]), (p01[0], p01[1])], fill=fb, outline=st_c)

    active_cue = None
    for c in cues:
        if c["start"] - 0.04 <= t <= c["end"] + 0.22:
            active_cue = c
            break

    f_out = ctx_obj["fade_out_sec"]
    t_outro_start = ctx_obj["t_outro_start"]
    in_outro = bool(f_out > 0.05 and t >= t_outro_start)
    intro_win = ctx_obj["intro_win"]

    if song_prog > 0.78 or in_outro:
        reach_u = 1.0 if in_outro else _editorial_smoothstep(0.78, 0.96, song_prog)
        _ed_py_draw_cli_articulated_hand(dr, W * 0.505, _ed_py_lerp(H * 0.43, H * 0.34, reach_u), _ed_py_lerp(120.0 * S, 410.0 * S, reach_u), t, beat_pulse, 1.0, True, S)

    mosaic_u = _ed_py_clamp((t - 0.15) / 1.85, 0.0, 1.0)
    _ed_py_draw_cli_articulated_hand(dr, W * 0.50, H * 1.02, 470.0 * S, t, beat_pulse, mosaic_u, False, S)

    if intro_win and intro_win["start"] <= t <= intro_win["end"]:
        u_out = _ed_py_clamp((t - (intro_win["end"] - 0.24)) / 0.24, 0.0, 1.0)
        al_i = int(round((1.0 - u_out) * 235))
        dr.rectangle([0, 0, W, H], fill=(5, 7, 12, al_i))
        _ed_py_draw_cli_platonic_solid(dr, W * 0.5, H * 0.38, 52.0 * S, 0, t * 1.4, 1)
        is_rtl = _ed_py_has_arabic(intro_win["title"])
        disp = intro_win["title"] if is_rtl else intro_win["title"].upper()
        n_ch = max(1, int(_ed_py_clamp((t - intro_win["start"]) / max(0.3, (intro_win["end"] - intro_win["start"]) * 0.7), 0.0, 1.0) * len(disp)))
        cur_ch = "|" if (int(t * 4.5) % 2 == 0) else " "
        tf = _xp_get_pil_font(fonts["arabic_cond_bold"] if is_rtl else fonts["tech_mono"], max(16, int(round(44.0 * S))))
        _ed_py_draw_text_aligned(dr, W * 0.5, H * 0.56, disp if is_rtl else f"> {disp[:n_ch]}{cur_ch}", tf, (255, 255, 255, min(255, int(round((1.0 - u_out) * 255)))), is_rtl)

    # Dual-Persona Lyrics Engine
    if (not in_outro) and cues:
        started = [(c, i) for i, c in enumerate(cues) if t >= c["start"] - 0.02]
        cli_hist = started[-5:]
        if cli_hist:
            box_x, box_y, box_w, box_h = W * 0.04, H * 0.46, W * 0.36, H * 0.32
            cli_px = max(13, int(round(22.0 * S)))
            line_step = max(18, int(round(36.0 * S)))
            y_row = max(box_y + 4.0 * S, box_y + box_h - len(cli_hist) * line_step)
            f_lat = _xp_get_pil_font(fonts["tech_mono"], cli_px)
            f_ar = _xp_get_pil_font(fonts["arabic_cond_bold"], cli_px)
            for h_i, (c_obj, _) in enumerate(cli_hist):
                is_lat_c = (h_i == len(cli_hist) - 1 and t <= c_obj["end"] + 0.6)
                is_rtl = _ed_py_has_arabic(c_obj["text"])
                full_t = str(c_obj["text"] or "").strip()
                if not is_rtl:
                    full_t = full_t.upper()
                c_dur = max(0.25, c_obj["end"] - c_obj["start"])
                u_t = _ed_py_clamp((t - c_obj["start"]) / (c_dur * 0.72), 0.0, 1.0) if is_lat_c else 1.0
                n_ch = max(1, int(u_t * len(full_t))) if is_lat_c else len(full_t)
                cur_ch = "|" if (is_lat_c and int(t * 5.0) % 2 == 0) else ""
                shown = full_t if is_rtl else f"> {full_t[:n_ch]}{cur_ch}"
                top_f = _ed_py_clamp((y_row - box_y) / (line_step * 1.4), 0.18, 1.0)
                age_f = 1.0 if is_lat_c else max(0.32, 0.85 - (len(cli_hist) - 1 - h_i) * 0.16)
                a_cli = int(round(top_f * age_f * 255))
                if y_row < box_y + box_h:
                    _ed_py_draw_text_aligned(
                        dr, (box_x + box_w) if is_rtl else box_x, y_row, shown,
                        f_ar if is_rtl else f_lat, (255, 255, 255, a_cli), is_rtl,
                        align="right" if is_rtl else "left", valign="top",
                    )
                y_row += line_step

        if active_cue:
            raw_words = _ed_py_get_cue_words(active_cue)
            is_rtl = _ed_py_has_arabic(active_cue["text"])
            u_bi = _ed_py_clamp((t - active_cue["start"]) / 0.30, 0.0, 1.0)
            u_bo = _ed_py_clamp((t - active_cue["end"]) / 0.24, 0.0, 1.0)
            br_al = _editorial_smoothstep(0.0, 1.0, u_bi) * (1.0 - _editorial_smoothstep(0.0, 1.0, u_bo))
            if br_al > 0.01:
                r_cx, r_cy = W * 0.775, H * 0.56 - (1.0 - u_bi) * 14.0 * S
                br_px = max(20, int(round(38.0 * S)))
                br_f = _xp_get_pil_font(fonts["aref_ruqaa"] if is_rtl else fonts["road_rage"], br_px)
                if len(raw_words) > 4:
                    lines_r = [" ".join((w["text"] if is_rtl else str(w["text"]).upper()) for w in lw) for lw in _editorial_style_split_words_balanced(raw_words, 2)]
                else:
                    lines_r = [str(active_cue["text"]).strip() if is_rtl else str(active_cue["text"]).strip().upper()]
                bw_c, bh_c = int(round(W * 0.38)), int(round(H * 0.32))
                br_im = Image.new("RGBA", (bw_c, bh_c), (0, 0, 0, 0))
                bdr = ImageDraw.Draw(br_im)
                for ec in (2, 1, 0):
                    ec_a = int(round(br_al * (1.0 if ec == 0 else (0.42 if ec == 1 else 0.20)) * 255))
                    for li, l_str in enumerate(lines_r):
                        ly = bh_c * 0.42 + (li - (len(lines_r) - 1) * 0.5) * br_px * 1.15 + ec * 28.0 * S
                        _ed_py_draw_text_aligned(bdr, bw_c * 0.5, ly, l_str, br_f, (255, 255, 255, ec_a), is_rtl)
                br_im = br_im.rotate(2.8 if not is_rtl else -2.2, resample=Image.Resampling.BICUBIC, expand=False)
                im.alpha_composite(br_im, (int(round(r_cx - bw_c * 0.5)), int(round(r_cy - bh_c * 0.45))))

    if in_outro:
        u_out = _ed_py_clamp((t - t_outro_start) / max(0.1, f_out), 0.0, 1.0)
        sig_txt = ctx_obj["sig_text"]
        is_rtl = _ed_py_has_arabic(sig_txt)
        fade_a = int(round((1.0 - _editorial_smoothstep(0.70, 0.96, u_out)) * 255))
        if fade_a > 2:
            f_cli = _xp_get_pil_font(fonts["tech_mono"], max(14, int(round(25.0 * S))))
            f_br = _xp_get_pil_font(fonts["aref_ruqaa"] if is_rtl else fonts["road_rage"], max(20, int(round(44.0 * S))))
            _ed_py_draw_text_aligned(dr, W * 0.06, H * 0.56, f"> {sig_txt.upper()}|", f_cli, (255, 255, 255, fade_a), False, align="left")
            _ed_py_draw_text_aligned(dr, W * 0.77, H * 0.56, sig_txt if is_rtl else sig_txt.upper(), f_br, (255, 255, 255, fade_a), is_rtl)

    _ed_py_composite_pil_onto_f32(frame_f32, im, 1.0)

    # Analog CRT V-Sync Roll Transition
    if 0.01 < vsync_u < 0.99:
        sh_y = int(round(_ed_py_cubic_bezier(0.4, 0.0, 0.2, 1.0, vsync_u) * H)) % H
        if sh_y > 0:
            frame_f32[:] = np.roll(frame_f32, shift=sh_y, axis=0)
        b0 = max(0, int(round(sh_y - 42.0 * S)))
        b1 = min(H, int(round(sh_y + 42.0 * S)))
        if b1 > b0:
            frame_f32[b0:b1] = frame_f32[b0:b1] * np.float32(0.45) + np.array([160.0, 168.0, 190.0], dtype=np.float32) * np.float32(0.55)
        c0 = max(0, int(round(sh_y - 18.0 * S)))
        c1 = min(H, int(round(sh_y + 18.0 * S)))
        if c1 > c0:
            frame_f32[c0:c1] = frame_f32[c0:c1] * np.float32(0.18) + np.float32(255.0 * 0.82)


# ============================================================================
# PYTHON MP4 EXPORT — MODE 17: PASTEL CHALKBOARD & 3D TUNNEL (`chalk_tunnel`)
# ============================================================================
def _ed_py_pastel_sunset_rgb(u: float) -> tuple[int, int, int]:
    uu = _ed_py_clamp(u, 0.0, 1.0)
    stops = [
        (0.00, (221, 217, 110)),
        (0.24, (227, 202, 114)),
        (0.54, (240, 153, 126)),
        (0.82, (233, 92, 162)),
        (1.00, (222, 74, 139)),
    ]
    for i in range(len(stops) - 1):
        u0, c0 = stops[i]
        u1, c1 = stops[i + 1]
        if uu <= u1:
            k = (uu - u0) / max(1e-5, u1 - u0)
            return (int(round(_ed_py_lerp(c0[0], c1[0], k))), int(round(_ed_py_lerp(c0[1], c1[1], k))), int(round(_ed_py_lerp(c0[2], c1[2], k))))
    return stops[-1][1]


def _ed_py_draw_chalk_deco_text(
    pil_canvas,
    chunk_cache: dict,
    fonts: dict,
    text: str,
    x: float,
    y: float,
    font_px: int,
    is_rtl: bool,
    mode: str,
    grad_span_w: float,
    S: float,
    heavy_grotesque: bool = False,
    ink_jitter_t: float = 0.0,
    rot_rad: float = 0.0,
    scale_xy: float = 1.0,
    alpha_mul: float = 1.0,
):
    from PIL import Image, ImageDraw
    import numpy as np

    if not text or alpha_mul <= 0.01:
        return
    eff_px = max(12, int(round(font_px * scale_xy)))
    ck = ("chalk_sp", text, eff_px, is_rtl, mode, heavy_grotesque, int(round(S * 100)))
    sp_im = chunk_cache.get(ck)
    if sp_im is None:
        if is_rtl:
            f_path = fonts["arabic_heavy"] if heavy_grotesque else fonts["arabic_cond_bold"]
            pil_f = _xp_get_pil_font(f_path, max(12, int(round(eff_px * 0.95))))
        else:
            f_path = fonts["wide_heavy"] if heavy_grotesque else fonts["art_deco_geo"]
            pil_f = _xp_get_pil_font(f_path, eff_px)
        tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
        tw = max(16.0, _ed_py_measure_text(tmp_dr, text, pil_f, is_rtl))
        pad = int(math.ceil(eff_px * 0.38 + 12))
        cw = max(24, int(math.ceil(tw + pad * 2)))
        ch = max(24, int(math.ceil(eff_px * 1.32 + pad * 2)))
        im_m = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        drm = ImageDraw.Draw(im_m)
        is_hollow = mode in ("hollow_grad", "hollow_charcoal")
        sw = max(2, int(round(4.0 * S * scale_xy))) if is_hollow else 0
        if is_hollow:
            _ed_py_draw_text_aligned(drm, cw * 0.5, ch * 0.5, text, pil_f, (0, 0, 0, 0), is_rtl, stroke_width=sw, stroke_fill=(255, 255, 255, 255))
        else:
            _ed_py_draw_text_aligned(drm, cw * 0.5, ch * 0.5, text, pil_f, (255, 255, 255, 255), is_rtl)

        arr = np.asarray(im_m, dtype=np.uint8).copy()
        if mode in ("hollow_grad", "solid_grad"):
            ux = np.linspace(0.0, 1.0, cw, dtype=np.float32)
            lut = np.array([_ed_py_pastel_sunset_rgb(float(v)) for v in ux], dtype=np.uint8)
            arr[:, :, :3] = lut[None, :, :]
        elif mode in ("solid_charcoal", "hollow_charcoal"):
            arr[:, :, 0] = 10
            arr[:, :, 1] = 10
            arr[:, :, 2] = 12
        else:
            arr[:, :, :3] = 255
        sp_im = Image.fromarray(arr, mode="RGBA")
        if len(chunk_cache) > 260:
            chunk_cache.clear()
        chunk_cache[ck] = sp_im

    cur_im = sp_im
    jx, jy = 0.0, 0.0
    if ink_jitter_t > 0.0:
        jb = int(ink_jitter_t * 18.0)
        jx = (_editorial_style_hash01(jb * 13 + len(text)) - 0.5) * 3.4 * S
        jy = (_editorial_style_hash01(jb * 29 + 7) - 0.5) * 2.8 * S
    if abs(rot_rad) > 0.004:
        cur_im = cur_im.rotate(-math.degrees(rot_rad), resample=Image.Resampling.BICUBIC, expand=True)
    if alpha_mul < 0.995:
        arr_a = np.asarray(cur_im, dtype=np.uint8).copy()
        arr_a[:, :, 3] = np.clip(arr_a[:, :, 3].astype(np.float32) * float(alpha_mul), 0.0, 255.0).astype(np.uint8)
        cur_im = Image.fromarray(arr_a, mode="RGBA")

    dx = int(round(x + jx - cur_im.width * 0.5))
    dy = int(round(y + jy - cur_im.height * 0.5))
    pw, ph = pil_canvas.size
    ix0, iy0 = max(0, dx), max(0, dy)
    ix1, iy1 = min(pw, dx + cur_im.width), min(ph, dy + cur_im.height)
    if ix1 > ix0 and iy1 > iy0:
        sub = cur_im if (ix0 == dx and iy0 == dy and ix1 == dx + cur_im.width and iy1 == dy + cur_im.height) else cur_im.crop((ix0 - dx, iy0 - dy, ix1 - dx, iy1 - dy))
        pil_canvas.alpha_composite(sub, (ix0, iy0))


def _ed_py_draw_chalk_triangle_tunnel(dr, W: int, H: int, t: float, S: float, ar: dict, alpha_mul: float = 1.0):
    if alpha_mul <= 0.01:
        return
    cx, cy = W * 0.5, H * 0.5
    max_r = math.hypot(W, H) * 0.68
    for i in range(26):
        h1 = _editorial_style_hash01(i * 37 + 11)
        h2 = _editorial_style_hash01(i * 59 + 23)
        h3 = _editorial_style_hash01(i * 83 + 7)
        z_d = (h1 + t * (0.28 + 0.22 * h2)) % 1.0
        persp = z_d ** 1.85
        ang_p = h3 * math.tau + t * (0.25 * (h2 - 0.5))
        rad_p = (0.12 + 0.78 * persp) * max_r * 0.85
        px, py = cx + math.cos(ang_p) * rad_p, cy + math.sin(ang_p) * rad_p * 0.68
        r_sh = (4.5 + 16.0 * persp) * S
        spin = t * (1.8 + h1 * 2.6) + i
        a_sh = int(round(math.sin(z_d * math.pi) * 0.78 * alpha_mul * 255))
        if a_sh <= 4:
            continue
        c_rgb = (221, 217, 110) if (i % 3 == 0) else ((240, 153, 126) if (i % 3 == 1) else (233, 92, 162))
        pts = [(px + math.cos(spin - math.pi * 0.5 + k * math.tau / 3.0) * r_sh, py + math.sin(spin - math.pi * 0.5 + k * math.tau / 3.0) * r_sh) for k in range(3)]
        if i % 4 == 0:
            dr.polygon(pts, fill=c_rgb + (a_sh,))
        else:
            dr.line(pts + [pts[0]], fill=c_rgb + (a_sh,), width=max(1, int(round(2.0 * S))))

    spd = 0.42 + 0.16 * ar["energy"]
    for i in range(18):
        z_f = ((i / 18.0) + t * spd) % 1.0
        p_sc = z_f ** 2.35
        r_tri = max(8.0 * S, p_sc * max_r * (1.0 + 0.06 * ar["pulse"]))
        rot = (1.0 - z_f) * 1.45 + math.sin(t * 0.65 + z_f * 3.1) * 0.22
        tri_a = int(round(_editorial_smoothstep(0.02, 0.18, z_f) * (1.0 - _editorial_smoothstep(0.88, 1.0, z_f)) * alpha_mul * 255))
        if tri_a <= 4:
            continue
        lw = max(1, int(round((1.8 + 4.2 * p_sc) * S)))
        pts = [(cx + math.cos(rot - math.pi * 0.5 + k * math.tau / 3.0) * r_tri, cy + math.sin(rot - math.pi * 0.5 + k * math.tau / 3.0) * r_tri) for k in range(3)]
        for k in range(3):
            c_edge = _ed_py_pastel_sunset_rgb(k / 2.0) + (tri_a,)
            dr.line([pts[k], pts[(k + 1) % 3]], fill=c_edge, width=lw)


def _ed_py_draw_chalk_oscilloscope_matrix(dr, W: int, H: int, t: float, S: float, ar: dict, alpha_mul: float = 1.0):
    if alpha_mul <= 0.01:
        return
    cy = H * 0.5
    dr.rectangle([0, 0, W, H], fill=(64, 32, 48, int(round(88 * alpha_mul))))
    for side in (-1.0, 1.0):
        for r in range(1, 8):
            u = (r - 0.5 + (t * 0.55) % 1.0) / 7.0
            persp = u ** 1.75
            y_row = cy + side * (58.0 * S + persp * H * 0.44)
            if y_row < -10 or y_row > H + 10:
                continue
            x_sp = W * (0.42 + 0.72 * persp)
            dot_r = max(1.0, (1.1 + 2.6 * persp) * S)
            a_row = int(round(_editorial_smoothstep(0.0, 0.25, u) * (1.0 - _editorial_smoothstep(0.85, 1.0, u)) * 0.78 * alpha_mul * 255))
            if a_row <= 3:
                continue
            for c in range(44):
                cu = (c / 43.0) - 0.5
                px = W * 0.5 + cu * x_sp
                if px < -10 or px > W + 10:
                    continue
                py = y_row + math.sin(cu * 9.0 + t * 3.4 + r) * (4.5 * S * ar["energy"])
                c_rgb = (221, 217, 110) if (cu + 0.5) < 0.35 else ((240, 153, 126) if (cu + 0.5) < 0.68 else (233, 92, 162))
                dr.ellipse([px - dot_r, py - dot_r, px + dot_r, py + dot_r], fill=c_rgb + (a_row,))

    amp = (22.0 + 96.0 * ar["energy"] + 44.0 * ar["bass"] + 28.0 * ar["pulse"]) * S
    pts = []
    for i in range(181):
        u = i / 180.0
        env = math.sin(u * math.pi) ** 0.65
        w_sum = math.sin(u * 26.0 - t * 11.5) + 0.55 * math.sin(u * 61.0 + t * 19.2) + 0.32 * math.cos(u * 113.0 - t * 27.0)
        pts.append((u * W, cy + w_sum * 0.54 * amp * env))
    dr.line(pts, fill=(233, 92, 162, int(round(158 * alpha_mul))), width=max(3, int(round(7.5 * S))))
    dr.line(pts, fill=(255, 244, 250, int(round(245 * alpha_mul))), width=max(2, int(round(3.0 * S))))


def _ed_py_render_chalk_tunnel_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict):
    from PIL import Image, ImageDraw
    import numpy as np

    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    cues, fonts = ctx_obj["cues"], ctx_obj["fonts"]
    ar = _ed_py_sample_audio_reactive(t, ctx_obj)
    f_out = ctx_obj["fade_out_sec"]
    t_outro_start = ctx_obj["t_outro_start"]
    in_outro = bool(f_out > 0.05 and t >= t_outro_start)
    intro_win = ctx_obj["intro_win"]
    in_intro = bool(intro_win and intro_win["start"] <= t < intro_win["end"] and not in_outro)

    active_cue, active_idx = None, -1
    for i, c in enumerate(cues):
        if c["start"] - 0.04 <= t <= c["end"] + 0.16:
            active_cue = c
            active_idx = i
            break

    im, dr = _ed_py_get_canvas(chunk_state, "chalk_main", W, H)
    sp_cache = chunk_state.setdefault("chalk_sp_cache", {})
    pastel_grad_h = ctx_obj["chalk_pastel_h"]  # (H, W, 3) float32 horizontal pastel sunset ramp

    if in_intro and intro_win:
        dur_i = max(0.35, intro_win["end"] - intro_win["start"])
        u_i = _ed_py_clamp((t - intro_win["start"]) / dur_i, 0.0, 1.0)
        env_i = _editorial_smoothstep(0.0, 0.16, u_i) * (1.0 - _editorial_smoothstep(0.84, 1.0, u_i))
        _ed_py_draw_chalk_triangle_tunnel(dr, W, H, t, S, ar, 0.85 * env_i)
        _ed_py_draw_chalk_oscilloscope_matrix(dr, W, H, t, S, ar, 0.45 * env_i)
        raw_t = str(intro_win["title"] or "").strip()
        if raw_t:
            is_rtl = _ed_py_has_arabic(raw_t)
            disp = raw_t if is_rtl else raw_t.upper()
            f_px = max(28, int(round(118.0 * S)))
            conv = 1.0 - _ed_py_cubic_bezier(0.22, 1.0, 0.36, 1.0, _ed_py_clamp(u_i / 0.58, 0.0, 1.0))
            for k in range(10, 0, -1):
                sc_k = 0.955 ** (k * (0.35 + 0.65 * conv))
                _ed_py_draw_chalk_deco_text(
                    im, sp_cache, fonts, disp,
                    W * 0.5 - k * 15.0 * S * conv, H * 0.5 - k * 9.0 * S * conv,
                    f_px, is_rtl, "hollow_grad", W * 0.68, S,
                    rot_rad=-k * 0.042 * conv, scale_xy=sc_k, alpha_mul=env_i * (0.84 ** k) * 0.78,
                )
            _ed_py_draw_chalk_deco_text(im, sp_cache, fonts, disp, W * 0.5, H * 0.5, f_px, is_rtl, "solid_white", W * 0.68, S, alpha_mul=env_i)

    elif (not in_outro) and active_cue:
        raw_words = _ed_py_get_cue_words(active_cue)
        is_rtl = _ed_py_has_arabic(active_cue["text"])
        cur_w_idx = 0
        for i, w in enumerate(raw_words):
            if t >= float(w.get("start", active_cue["start"])) - 0.02:
                cur_w_idx = i
        cur_w = raw_words[cur_w_idx]
        raw_wt = str(cur_w.get("text") or active_cue["text"] or "").strip()
        disp_w = raw_wt if is_rtl else raw_wt.upper()
        disp_c = str(active_cue["text"] or "").strip()
        if not is_rtl:
            disp_c = disp_c.upper()

        c_dur = max(0.28, active_cue["end"] - active_cue["start"])
        u_cue = _ed_py_clamp((t - active_cue["start"]) / c_dur, 0.0, 1.0)
        w_dur = max(0.16, float(cur_w.get("end", active_cue["end"])) - float(cur_w.get("start", active_cue["start"])))
        u_word = _ed_py_clamp((t - float(cur_w.get("start", active_cue["start"]))) / w_dur, 0.0, 1.0)
        layout_m = active_idx % 5

        if layout_m == 0:
            _ed_py_draw_chalk_triangle_tunnel(dr, W, H, t, S, ar, 1.0)
            f_px = max(30, int(round((112.0 if len(disp_w) > 9 else 146.0) * S)))
            fan_open = 1.0 - _ed_py_cubic_bezier(0.18, 0.95, 0.32, 1.0, _ed_py_clamp(u_word / 0.68, 0.0, 1.0))
            d_dir = 1.0 if (cur_w_idx & 1) else -1.0
            for k in range(12, 0, -1):
                dx = d_dir * k * (16.0 * S * (0.22 + 0.78 * fan_open))
                dy = -k * (10.5 * S * (0.22 + 0.78 * fan_open))
                _ed_py_draw_chalk_deco_text(
                    im, sp_cache, fonts, disp_w, W * 0.5 + dx, H * 0.5 + dy,
                    f_px, is_rtl, "hollow_grad", W * 0.6, S,
                    rot_rad=d_dir * k * 0.052 * (0.18 + 0.82 * fan_open), scale_xy=0.945 ** k, alpha_mul=(0.84 ** k) * 0.85,
                )
            _ed_py_draw_chalk_deco_text(im, sp_cache, fonts, disp_w, W * 0.5, H * 0.5, f_px, is_rtl, "solid_white", W * 0.62, S)
            if len(raw_words) > 1:
                _ed_py_draw_chalk_deco_text(im, sp_cache, fonts, disp_c, W * 0.5, H * 0.84, max(18, int(round(44.0 * S))), is_rtl, "solid_grad", W * 0.75, S, alpha_mul=0.78)

        elif layout_m == 1:
            clap_in = _ed_py_cubic_bezier(0.22, 1.0, 0.36, 1.0, _ed_py_clamp(u_cue / 0.18, 0.0, 1.0))
            whip_u = _editorial_smoothstep(0.80, 0.98, u_cue)
            shutter_h = int(round(H * (0.50 - 0.14 * clap_in)))
            if whip_u <= 0.02:
                frame_f32[:shutter_h] = pastel_grad_h[:shutter_h]
                frame_f32[H - shutter_h:] = pastel_grad_h[H - shutter_h:, ::-1]
            else:
                sh_im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
                sdr = ImageDraw.Draw(sh_im)
                sdr.rectangle([0, 0, W, shutter_h], fill=(240, 153, 126, 245))
                sdr.rectangle([0, H - shutter_h, W, H], fill=(233, 92, 162, 245))
                sh_im = sh_im.rotate(-math.degrees(whip_u * math.pi * 0.5), resample=Image.Resampling.BILINEAR, expand=False)
                im.alpha_composite(sh_im)
            f_px = max(28, int(round((108.0 if len(disp_c) > 16 else 142.0) * S)))
            _ed_py_draw_chalk_deco_text(
                im, sp_cache, fonts, disp_w if len(raw_words) > 4 else disp_c,
                W * 0.5, H * 0.5, f_px, is_rtl,
                "solid_grad" if (cur_w_idx % 2 == 0) else "hollow_grad", W * 0.76, S,
                rot_rad=whip_u * math.pi * 0.5,
            )

        elif layout_m == 2:
            mini_px = max(12, int(round(21.0 * S)))
            mf = _xp_get_pil_font(fonts["arabic_cond_bold"] if is_rtl else fonts["art_deco_geo"], mini_px)
            tile_t = f"{disp_w}   "
            tw = max(48.0 * S, _ed_py_measure_text(dr, tile_t, mf, is_rtl))
            row_h = max(20, int(round(32.0 * S)))
            for r in range(H // row_h + 2):
                dir_v = 1.0 if (r & 1) else -1.0
                x_sh = ((t * 58.0 * S * dir_v) % tw) - tw
                y_r = r * row_h + row_h * 0.5
                c_mp = _ed_py_pastel_sunset_rgb(r / max(1.0, float(H // row_h))) + (86 if (r & 1) else 56,)
                x_c = x_sh - tw
                while x_c < W + tw:
                    _ed_py_draw_text_aligned(dr, x_c, y_r, tile_t, mf, c_mp, is_rtl, align="left")
                    x_c += tw

            pop = 0.88 + 0.12 * _ed_py_cubic_bezier(0.2, 1.0, 0.3, 1.0, _ed_py_clamp(u_cue / 0.16, 0.0, 1.0))
            cw_c, ch_c = int(round(W * 0.56 * pop)), int(round(H * 0.50 * pop))
            cx0, cy0 = int(round(W * 0.5 - cw_c * 0.5)), int(round(H * 0.5 - ch_c * 0.5))
            frame_f32[max(0, cy0):min(H, cy0 + ch_c), max(0, cx0):min(W, cx0 + cw_c)] = pastel_grad_h[max(0, cy0):min(H, cy0 + ch_c), max(0, cx0):min(W, cx0 + cw_c)]
            # Re-open fresh canvas layer for sharp card keyline + charcoal ink OVER the pastel card!
            _ed_py_composite_pil_onto_f32(frame_f32, im, 1.0)
            im, dr = _ed_py_get_canvas(chunk_state, "chalk_main", W, H)
            pad = 14.0 * S * pop
            dr.rectangle([cx0 + pad, cy0 + pad, cx0 + cw_c - pad, cy0 + ch_c - pad], outline=(10, 10, 12, 255), width=max(2, int(round(2.8 * S))))
            f_px = max(30, int(round((112.0 if len(disp_w) > 9 else 148.0) * S * pop)))
            c_mode = "hollow_charcoal" if (ar["on_beat"] or (cur_w_idx & 1) == 1) else "solid_charcoal"
            _ed_py_draw_chalk_deco_text(im, sp_cache, fonts, disp_w, W * 0.5, H * 0.47, f_px, is_rtl, c_mode, cw_c * 0.86, S, heavy_grotesque=True, ink_jitter_t=t)
            if len(raw_words) > 1:
                _ed_py_draw_chalk_deco_text(im, sp_cache, fonts, disp_c, W * 0.5, cy0 + ch_c - 42.0 * S * pop, max(15, int(round(28.0 * S * pop))), is_rtl, "solid_charcoal", cw_c * 0.86, S)

        elif layout_m == 3:
            frame_f32[:H // 2] = pastel_grad_h[:H // 2]
            y_top, h_band = H * 0.5, H * 0.5
            for l_i in range(5):
                lu = l_i / 4.0
                base_y = y_top + h_band * (0.20 + 0.68 * lu)
                pts = [(0.0, float(H))]
                for s_i in range(73):
                    u = s_i / 72.0
                    crest = math.sin(u * (8.0 + l_i * 2.5) + t * (1.8 + l_i * 0.45) + l_i * 1.4) * (16.0 + 18.0 * ar["energy"]) * S + math.cos(u * 19.0 - t * 2.9 + l_i) * 7.5 * S
                    pts.append((u * W, max(y_top, base_y + crest)))
                pts.append((float(W), float(H)))
                w_col = _ed_py_pastel_sunset_rgb(lu) + (218,) if (l_i % 2 == 0) else ((255, 255, 255, 224) if l_i == 4 else (23, 23, 26, 235))
                dr.polygon(pts, fill=w_col)
            for f_i in range(60):
                u = ((f_i / 60.0) + t * 0.06) % 1.0
                px = u * W
                py = max(y_top + 4.0, y_top + h_band * (0.24 + 0.55 * _editorial_style_hash01(f_i * 23 + 5)) + math.sin(u * 12.0 + t * 2.4) * 14.0 * S)
                rr = (1.8 + 3.8 * _editorial_style_hash01(f_i * 41 + 9)) * S
                dr.ellipse([px - rr, py - rr, px + rr, py + rr], fill=(255, 255, 255, 185) if (f_i % 3 == 0) else (221, 217, 110, 185))

            f_px = max(26, int(round((88.0 if len(disp_c) > 16 else 112.0) * S)))
            d_txt = disp_w if len(raw_words) > 4 else disp_c
            spread = (1.0 - _ed_py_cubic_bezier(0.22, 1.0, 0.36, 1.0, _ed_py_clamp(u_word / 0.55, 0.0, 1.0)) * 0.32) * f_px * 0.96
            for k in (-2, -1, 1, 2):
                _ed_py_draw_chalk_deco_text(
                    im, sp_cache, fonts, d_txt, W * 0.5, H * 0.5 + k * spread, f_px, is_rtl,
                    "hollow_charcoal" if k < 0 else "hollow_grad", W * 0.8, S,
                    alpha_mul=0.52 if abs(k) == 1 else 0.24,
                )
            _ed_py_draw_chalk_deco_text(im, sp_cache, fonts, d_txt, W * 0.5, H * 0.5, f_px, is_rtl, "solid_charcoal", W * 0.82, S, heavy_grotesque=True, ink_jitter_t=t if ar["energy"] > 0.55 else 0.0)

        else:
            bx_l, bx_r = int(round(W * 0.20)), int(round(W * 0.80))
            frame_f32[:, :bx_l] = ctx_obj["chalk_bank_left"]
            frame_f32[:, bx_r:] = ctx_obj["chalk_bank_right"]
            dr.line([(bx_l, 0), (bx_l, H)], fill=(255, 255, 255, 140), width=max(1, int(round(2.5 * S))))
            dr.line([(bx_r, 0), (bx_r, H)], fill=(255, 255, 255, 140), width=max(1, int(round(2.5 * S))))
            f_px = max(24, int(round(92.0 * S)))
            row_step = f_px * 1.24
            sc_cy = H * 0.54 - (u_cue - 0.5) * 48.0 * S
            for wi, w_it in enumerate(raw_words):
                wt_s = str(w_it.get("text") or "").strip()
                if not is_rtl:
                    wt_s = wt_s.upper()
                rel_i = wi - cur_w_idx
                wy = sc_cy + rel_i * row_step
                if wy < -f_px or wy > H + f_px:
                    continue
                is_cur = (wi == cur_w_idx)
                _ed_py_draw_chalk_deco_text(
                    im, sp_cache, fonts, wt_s, W * 0.5, wy,
                    int(round(f_px * 1.08)) if is_cur else f_px, is_rtl,
                    "solid_grad" if is_cur else "hollow_grad", W * 0.54, S,
                    alpha_mul=1.0 if is_cur else max(0.24, 0.78 - abs(rel_i) * 0.22),
                )

    elif not in_outro:
        _ed_py_draw_chalk_oscilloscope_matrix(dr, W, H, t, S, ar, 1.0)

    if in_outro:
        u_out = _ed_py_clamp((t - t_outro_start) / max(0.1, f_out), 0.0, 1.0)
        fade_sig = 1.0 - _editorial_smoothstep(0.72, 0.96, u_out)
        _ed_py_draw_chalk_triangle_tunnel(dr, W, H, t, S, ar, 0.75 * fade_sig)
        _ed_py_draw_chalk_oscilloscope_matrix(dr, W, H, t, S, ar, 0.65 * fade_sig)
        sig_txt = ctx_obj["sig_text"]
        is_rtl = _ed_py_has_arabic(sig_txt)
        disp_s = sig_txt if is_rtl else sig_txt.upper()
        _ed_py_draw_chalk_deco_text(im, sp_cache, fonts, disp_s, W * 0.5, H * 0.48, max(26, int(round(96.0 * S))), is_rtl, "solid_grad", W * 0.60, S, alpha_mul=fade_sig)

    _ed_py_composite_pil_onto_f32(frame_f32, im, 1.0)

    # Global Ben-Day Chalkboard Halftone Screen + Soft Vignette
    ht_rgb = ctx_obj["chalk_halftone_rgb"]
    frame_f32[:] = 255.0 - (255.0 - np.clip(frame_f32, 0.0, 255.0)) * (1.0 - ht_rgb)
    frame_f32 *= ctx_obj["chalk_vignette"]


# ============================================================================
# PYTHON MP4 EXPORT — MODE 18: ALIEN CRT, ASCII & PLASMA SPHERE (`alien_crt`)
# ============================================================================
def _ed_py_draw_alien_rune(dr, rune_id: int, x: float, y: float, rad: float, core_rgb=(255, 255, 255), glow_rgb=(255, 60, 232), alpha: float = 1.0):
    if alpha <= 0.01 or rad <= 1.0:
        return
    k = rune_id % 12
    a0 = (k * 0.52) % math.tau
    span_deg = (1.05 + (k % 3) * 0.22) * 180.0
    start_deg = math.degrees(a0)
    for p_idx in (0, 1):
        col = (glow_rgb if p_idx == 0 else core_rgb) + (int(round((0.55 if p_idx == 0 else 1.0) * alpha * 255)),)
        lw = max(1, int(round(rad * (0.28 if p_idx == 0 else 0.11))))
        r_arc = rad * 0.72
        dr.arc([x - r_arc, y - r_arc, x + r_arc, y + r_arc], start=start_deg, end=start_deg + span_deg, fill=col, width=lw)
        if k % 3 == 0:
            pts = [(x - rad * 0.55, y - rad * 0.65), (x + rad * 0.15, y - rad * 0.05), (x - rad * 0.35, y + rad * 0.78), (x + rad * 0.48, y + rad * 0.42)]
        elif k % 3 == 1:
            pts = [(x + rad * 0.62, y - rad * 0.58), (x - rad * 0.40, y - rad * 0.15), (x + rad * 0.40, y + rad * 0.22), (x - rad * 0.48, y + rad * 0.72)]
        else:
            pts = [(x, y - rad * 0.85), (x + rad * 0.36, y + rad * 0.15), (x - rad * 0.42, y + rad * 0.15), (x + rad * 0.62, y + rad * 0.55)]
        dr.line(pts, fill=col, width=lw)
        d_ang = a0 + math.pi * 1.55
        dr_r = max(1.2, rad * (0.14 if p_idx == 0 else 0.08))
        dx_d, dy_d = x + math.cos(d_ang) * rad * 0.42, y + math.sin(d_ang) * rad * 0.42
        dr.ellipse([dx_d - dr_r, dy_d - dr_r, dx_d + dr_r, dy_d + dr_r], fill=col)


def _ed_py_draw_alien_gyro_rings(dr, cx: float, cy: float, base_r: float, t: float, S: float, alpha: float = 1.0):
    if alpha <= 0.01:
        return
    cr = base_r * 0.32
    dr.ellipse([cx - cr, cy - cr, cx + cr, cy + cr], fill=(255, 60, 232, int(round(135 * alpha))))
    dr.ellipse([cx - cr * 0.45, cy - cr * 0.45, cx + cr * 0.45, cy + cr * 0.45], fill=(255, 255, 255, int(round(240 * alpha))))
    rings = [
        (1.00, t * 1.45, t * 0.72, (255, 60, 232)),
        (0.88, t * -1.18 + 1.05, t * -0.95 + 0.6, (45, 245, 255)),
        (0.76, t * 1.82 + 2.10, t * 0.54 - 0.8, (255, 255, 255)),
    ]
    lw = max(2, int(round(3.0 * S)))
    a_u8 = int(round(alpha * 255))
    for rx_s, tilt_x, tilt_z, col_rgb in rings:
        r_maj = base_r * rx_s
        r_min = max(base_r * 0.12, abs(math.cos(tilt_x)) * r_maj)
        cz, sz = math.cos(tilt_z), math.sin(tilt_z)
        pts = []
        for s_i in range(49):
            a = (s_i / 48.0) * math.tau
            ex, ey = math.cos(a) * r_maj, math.sin(a) * r_min
            pts.append((cx + ex * cz - ey * sz, cy + ex * sz + ey * cz))
        dr.line(pts, fill=col_rgb + (a_u8,), width=lw)


def _ed_py_alien_plasma_im(chunk_state: dict, t: float, ar: dict):
    from PIL import Image
    import numpy as np

    bucket = int(t * 30.0)
    if chunk_state.get("plasma_bkt") == bucket and chunk_state.get("plasma_im") is not None:
        return chunk_state["plasma_im"]

    N = 136
    grid = chunk_state.get("plasma_grid")
    if grid is None:
        lin = np.linspace(-1.0, 1.0, N, dtype=np.float32)
        ny, nx = np.meshgrid(lin, lin, indexing="ij")
        r2 = nx * nx + ny * ny
        mask = r2 <= 1.0
        nz = np.sqrt(np.maximum(0.0, 1.0 - r2))
        lat_r = np.sqrt(np.maximum(0.0, 1.0 - ny * ny))
        base_lon = np.arctan2(nx, nz)
        ndh = np.maximum(0.0, nx * np.float32(-0.36) + ny * np.float32(-0.44) + nz * np.float32(0.822))
        spec = (ndh ** 36.0) * np.float32(235.0) + (ndh ** 8.0) * np.float32(38.0)
        fres = ((1.0 - nz) ** 2.85).astype(np.float32)
        edge_aa = np.clip((1.0 - np.sqrt(r2)) * (N * 0.42), 0.0, 1.0) * mask.astype(np.float32)
        grid = (ny, lat_r, base_lon, spec, fres, (edge_aa * 255.0).astype(np.uint8), mask)
        chunk_state["plasma_grid"] = grid

    ny, lat_r, base_lon, spec, fres, alpha_u8, mask = grid
    t_fl = float(t * (0.95 + 0.25 * ar["energy"]))
    rot_lon = base_lon + np.float32(t_fl * 0.55)
    u3 = np.cos(rot_lon) * lat_r
    v3 = ny
    w3 = np.sin(rot_lon) * lat_r

    q1 = np.sin(u3 * 3.8 + t_fl * 1.1) + np.cos(v3 * 4.2 - t_fl * 0.9)
    q2 = np.sin(v3 * 4.6 + w3 * 3.5 + t_fl * 1.3)
    warp = np.sin(u3 * 4.5 + q1 * 1.55 + t_fl * 0.7) * np.cos(v3 * 4.8 + q2 * 1.45 - t_fl * 0.8)
    swirl = 0.5 + 0.5 * np.sin((warp + q1 * 0.42 - q2 * 0.35) * 2.65)
    vein = (0.5 + 0.5 * np.cos(warp * 5.2 + q2 * 2.1)) ** 2.4

    k1 = np.clip(swirl / 0.48, 0.0, 1.0)
    k2 = np.clip((swirl - 0.48) / 0.52, 0.0, 1.0)
    low_m = swirl < 0.48
    rr = np.where(low_m, 66.0 + 189.0 * k1, 255.0 - 210.0 * k2) + vein * 72.0 + fres * 195.0 + spec
    gg = np.where(low_m, 14.0 + 28.0 * k1, 42.0 + 203.0 * k2) + vein * 135.0 + fres * 165.0 + spec
    bb = np.where(low_m, 120.0 + 96.0 * k1, 216.0 + 39.0 * k2) + vein * 155.0 + fres * 255.0 + spec

    rgba = np.zeros((N, N, 4), dtype=np.uint8)
    rgba[:, :, 0] = np.clip(rr, 0.0, 255.0).astype(np.uint8)
    rgba[:, :, 1] = np.clip(gg, 0.0, 255.0).astype(np.uint8)
    rgba[:, :, 2] = np.clip(bb, 0.0, 255.0).astype(np.uint8)
    rgba[:, :, 3] = alpha_u8
    im_p = Image.fromarray(rgba, mode="RGBA")
    chunk_state["plasma_bkt"] = bucket
    chunk_state["plasma_im"] = im_p
    return im_p


def _ed_py_draw_alien_rune_swarm(dr, cx: float, cy: float, sphere_r: float, t: float, S: float, ar: dict, formation_mode: int, morph_u: float, alpha_mul: float = 1.0):
    if alpha_mul <= 0.01:
        return
    n_runes = 28
    golden_ang = math.pi * (3.0 - math.sqrt(5.0))
    rot_y, rot_x = t * 0.78, math.sin(t * 0.42) * 0.28
    cy_r, sy_r = math.cos(rot_y), math.sin(rot_y)
    cx_r, sx_r = math.cos(rot_x), math.sin(rot_x)
    items = []
    for i in range(n_runes):
        y_fib = 1.0 - (i / float(n_runes - 1)) * 2.0
        r_fib = math.sqrt(max(0.0, 1.0 - y_fib * y_fib))
        th = golden_ang * i
        sx0, sy0, sz0 = math.cos(th) * r_fib, y_fib, math.sin(th) * r_fib
        x3 = sx0 * cy_r + sz0 * sy_r
        z_t = -sx0 * sy_r + sz0 * cy_r
        y3 = sy0 * cx_r - z_t * sx_r
        z3 = sy0 * sx_r + z_t * cx_r

        if formation_mode == 1 and morph_u > 0.01:
            burst = 1.0 + morph_u * (1.85 + 0.9 * _editorial_style_hash01(i * 19 + 5))
            x3 *= burst
            y3 *= burst
            z3 = _ed_py_lerp(z3, 1.25, morph_u * 0.65)
        elif formation_mode == 2 and morph_u > 0.01:
            u_h = (i / float(n_runes)) * math.tau + t * 0.55
            p_h = 1.0 + 0.09 * math.sin(t * 5.2) + 0.08 * ar["pulse"]
            hx = (16.0 * (math.sin(u_h) ** 3)) / 15.5 * p_h
            hy = -(13.0 * math.cos(u_h) - 5.0 * math.cos(2.0 * u_h) - 2.0 * math.cos(3.0 * u_h) - math.cos(4.0 * u_h)) / 15.5 * p_h
            hz = math.sin(u_h * 3.0 + t * 1.4) * 0.25
            x3, y3, z3 = _ed_py_lerp(x3, hx, morph_u), _ed_py_lerp(y3, hy, morph_u), _ed_py_lerp(z3, hz, morph_u)
        elif formation_mode == 3 and morph_u > 0.01:
            u_r = (i / float(n_runes)) * math.tau + t * 0.9
            r_sc = 1.18 + 0.55 * morph_u
            x3 = _ed_py_lerp(x3, math.cos(u_r) * r_sc, morph_u)
            y3 = _ed_py_lerp(y3, math.sin(u_r) * r_sc * 0.86, morph_u)
            z3 = _ed_py_lerp(z3, math.sin(u_r * 2.0 + t * 1.5) * 0.30, morph_u)

        persp = 2.6 / max(0.45, 2.6 - z3)
        items.append((z3, i, cx + x3 * sphere_r * persp * 0.86, cy + y3 * sphere_r * persp * 0.86, persp))

    items.sort(key=lambda it: it[0])
    for z3, i, px, py, persp in items:
        d_al = _ed_py_clamp(0.28 + (z3 + 1.0) * 0.42, 0.18, 1.0) * alpha_mul
        r_gl = max(7.0 * S, 22.0 * S * persp * (1.0 + 0.10 * ar["pulse"]))
        if formation_mode == 1 and morph_u > 0.12:
            dr.line([(cx + (px - cx) * 0.62, cy + (py - cy) * 0.62), (px, py)], fill=(255, 60, 232, 108), width=max(1, int(round(2.2 * S))))
        gl_rgb = (45, 245, 255) if (i % 5 == 0) else (255, 60, 232)
        _ed_py_draw_alien_rune(dr, i, px, py, r_gl, (255, 255, 255), gl_rgb, d_al)


def _ed_py_build_alien_ascii_art(art_kind: int, step_tick: int) -> list[str]:
    k = art_kind % 4
    if k == 0:
        arm = "\\  (O)  /" if (step_tick & 1) else "/  (0)  \\"
        return ["   .---.   ", f"  {arm} ", "   |=+=|   ", "   | | |   ", "  /_\\ /_\\  "]
    elif k == 1:
        sh = " " * (step_tick % 3)
        return [sh + "  /////", sh + " ////  ", sh + "  \\\\\\\\\\", sh + "    ///", sh + "   //* "]
    elif k == 2:
        return [" .:*@@@*:. ", ".* (o.o) *.", ": @ ( ) @ :", "'* .:::. *'", "  ':***:'  "] if (step_tick & 1) else [" .:*000*:. ", ".* (=+=) *.", ": 0 (*) 0 :", "'* .---. *'", "  ':===:'  "]
    off = step_tick % 4
    return ["///..///..///"[off:off + 10], ".///..///..//"[off:off + 10], "..///..///../"[off:off + 10], "\\\\\\..\\\\\\..\\\\\\"[off:off + 10]]


def _ed_py_draw_alien_chorus_ascii_banner(dr, chunk_cache: dict, fonts: dict, W: int, H: int, text: str, is_rtl: bool, t: float, unfold_u: float, S: float):
    from PIL import Image, ImageDraw
    import numpy as np

    if not text or unfold_u <= 0.02:
        return
    gw, gh = 84, 22
    ck = ("alien_ascii_m", is_rtl, text)
    mask_a = chunk_cache.get(ck)
    if mask_a is None:
        m_im = Image.new("RGBA", (gw, gh), (0, 0, 0, 0))
        mdr = ImageDraw.Draw(m_im)
        fit_px = max(10, min(18, int((gw * 1.15) / max(3, len(text)))))
        mf = _xp_get_pil_font(fonts["arabic_heavy"] if is_rtl else fonts["wide_heavy"], fit_px)
        _ed_py_draw_text_aligned(mdr, gw * 0.5, gh * 0.52, text, mf, (255, 255, 255, 255), is_rtl)
        mask_a = np.asarray(m_im, dtype=np.uint8)[:, :, 3].copy()
        if len(chunk_cache) > 120:
            chunk_cache.clear()
        chunk_cache[ck] = mask_a

    bx, bw = W * 0.13, W * 0.74
    full_bh = H * 0.23
    cur_bh = full_bh * (0.08 + 0.92 * _ed_py_cubic_bezier(0.18, 1.0, 0.32, 1.0, unfold_u))
    by = H * 0.50 - cur_bh * 0.5
    cell_w, cell_h = bw / float(gw), cur_bh / float(gh)
    pool = ("O", "|", "-", "=", "*", ":", "0", "+") if ((int(t * 1.5) & 1) == 1) else ("=", "0", "-", "/", "\\", "|", ".", "*", "O")
    f_tick = int(t * 18.0)
    tf = _xp_get_pil_font(fonts["tech_mono"], max(8, int(round(min(cell_w * 1.25, (full_bh / gh) * 1.02)))))

    ys, xs = np.where(mask_a >= 88)
    n_p = len( pool )
    for gy, gx in zip(ys.tolist(), xs.tolist()):
        a_v = int(mask_a[gy, gx])
        py = by + (gy + 0.5) * cell_h
        w_sh = math.sin(gy * 0.55 - t * 9.0) * (3.0 * S * (1.0 - unfold_u * 0.65))
        px = bx + (gx + 0.5) * cell_w + w_sh
        ch = pool[(gx * 3 + gy * 5 + f_tick) % n_p]
        is_cyan = (a_v < 165) or ((gx + gy + f_tick) % 9 == 0)
        col = (45, 245, 255, 245) if is_cyan else ((255, 255, 255, 248) if (gy & 1) else (255, 212, 250, 245))
        dr.text((px - cell_w * 0.35, py - cell_h * 0.48), ch, font=tf, fill=col)


def _ed_py_render_alien_crt_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict, raw_active_rgb=None):
    from PIL import Image
    import numpy as np

    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    cues, fonts, cv2_mod = ctx_obj["cues"], ctx_obj["fonts"], ctx_obj["cv2"]
    ar = _ed_py_sample_audio_reactive(t, ctx_obj)
    f_out = ctx_obj["fade_out_sec"]
    t_outro_start = ctx_obj["t_outro_start"]
    in_outro = bool(f_out > 0.05 and t >= t_outro_start)
    intro_win = ctx_obj["intro_win"]
    in_intro = bool(intro_win and intro_win["start"] <= t < intro_win["end"] and not in_outro)

    im, dr = _ed_py_get_canvas(chunk_state, "alien_main", W, H)
    sp_cache = chunk_state.setdefault("alien_sp_cache", {})

    # 1. Parallax Stars & Horizontal Speed Streaks
    for i in range(72):
        h1 = _editorial_style_hash01(i * 29 + 7)
        h2 = _editorial_style_hash01(i * 53 + 13)
        spd = (18.0 + 95.0 * h1) * S
        sx = W - (((h2 * W + t * spd) % (W + 80.0 * S)) - 40.0 * S)
        sy = _editorial_style_hash01(i * 71 + 3) * H
        a_s = int(round((0.22 + 0.55 * h1) * 255))
        if i % 4 == 0:
            ln = (14.0 + 38.0 * h1 * (1.0 + ar["energy"] * 0.8)) * S
            sc_rgb = (45, 245, 255, a_s) if (i % 8 == 0) else (184, 212, 255, a_s)
            dr.line([(sx, sy), (sx + ln, sy)], fill=sc_rgb, width=max(1, int(round(1.4 * S))))
        else:
            rs = max(1.0, (0.8 + 1.5 * h1) * S)
            dr.rectangle([sx, sy, sx + rs, sy + rs], fill=(232, 242, 255, a_s))

    active_cue, active_idx = None, -1
    started_cues = []
    for i, c in enumerate(cues):
        if t >= c["start"] - 0.03:
            started_cues.append((c, i))
        if active_cue is None and c["start"] - 0.04 <= t <= c["end"] + 0.16:
            active_cue = c
            active_idx = i

    # 2. Central 3D Focal Engine: Gyroscope -> Rune Constellation -> Fluid-Plasma Planet
    cx, cy = W * 0.50, H * 0.50
    base_sr = H * 0.23 * (1.0 + 0.05 * ar["bass"])

    if in_intro and intro_win:
        u_i = _ed_py_clamp((t - intro_win["start"]) / max(0.35, intro_win["end"] - intro_win["start"]), 0.0, 1.0)
        _ed_py_draw_alien_gyro_rings(dr, cx, cy, base_sr * (0.82 + 0.30 * u_i), t, S, 1.0 - _editorial_smoothstep(0.55, 0.92, u_i))
        r_in = _editorial_smoothstep(0.35, 0.88, u_i)
        _ed_py_draw_alien_rune_swarm(dr, cx, cy, base_sr, t, S, ar, 1, 1.0 - r_in, r_in)
    elif in_outro:
        u_out = _ed_py_clamp((t - t_outro_start) / max(0.1, f_out), 0.0, 1.0)
        r_fade = 1.0 - _editorial_smoothstep(0.15, 0.62, u_out)
        g_shr = 1.0 - _editorial_smoothstep(0.68, 0.96, u_out)
        _ed_py_draw_alien_rune_swarm(dr, cx, cy, base_sr * (1.0 - 0.35 * u_out), t, S, ar, 0, 0.0, r_fade)
        _ed_py_draw_alien_gyro_rings(dr, cx, cy, base_sr * 0.65 * g_shr, t, S, _editorial_smoothstep(0.18, 0.45, u_out) * g_shr)
    else:
        stage_idx = (active_idx % 6) if active_idx >= 0 else (int(t / 3.5) % 6)
        cue_u = _ed_py_clamp((t - active_cue["start"]) / max(0.3, active_cue["end"] - active_cue["start"]), 0.0, 1.0) if active_cue else ((t % 3.5) / 3.5)
        if stage_idx <= 3:
            _ed_py_draw_alien_rune_swarm(dr, cx, cy, base_sr, t, S, ar, stage_idx, math.sin(cue_u * math.pi), 1.0)
        else:
            plasma_im = _ed_py_alien_plasma_im(chunk_state, t, ar)
            fly_zoom = (1.0 + 2.35 * math.sin(cue_u * math.pi)) if stage_idx == 5 else 1.0
            p_rad = max(12, int(round(base_sr * fly_zoom)))
            wipe_u = _editorial_smoothstep(0.0, 0.42, cue_u) if stage_idx == 4 else 1.0
            if wipe_u < 0.99:
                _ed_py_draw_alien_rune_swarm(dr, cx, cy, base_sr, t, S, ar, 0, 0.0, 1.0 - wipe_u * 0.85)
            d_sz = p_rad * 2
            pl_scaled = plasma_im.resize((d_sz, d_sz), Image.Resampling.BILINEAR)
            vis_h = max(1, int(round(d_sz * wipe_u)))
            pl_crop = pl_scaled.crop((0, 0, d_sz, vis_h))
            dx_p, dy_p = int(round(cx - p_rad)), int(round(cy - p_rad))
            ix0, iy0 = max(0, dx_p), max(0, dy_p)
            ix1, iy1 = min(W, dx_p + d_sz), min(H, dy_p + vis_h)
            if ix1 > ix0 and iy1 > iy0:
                im.alpha_composite(pl_crop.crop((ix0 - dx_p, iy0 - dy_p, ix1 - dx_p, iy1 - dy_p)), (ix0, iy0))

    # 3. Slanted Trapezoid Alien Header + Left Monospace Telemetry Column
    col_x, col_y, col_w, col_h = W * 0.13, H * 0.22, W * 0.24, H * 0.53
    hy, hh = col_y - 40.0 * S, 30.0 * S
    hdr_pts = [(col_x, hy + hh), (col_x + 12.0 * S, hy), (col_x + col_w * 0.82, hy), (col_x + col_w * 0.76, hy + hh)]
    dr.polygon(hdr_pts, fill=(18, 6, 44, 185), outline=(255, 75, 232, 245))
    for r_i in range(6):
        _ed_py_draw_alien_rune(dr, r_i + 2, col_x + (28.0 + r_i * 32.0) * S, hy + hh * 0.5, 9.5 * S, (255, 255, 255), (255, 75, 232), 0.92)

    mono_px = max(12, int(round(19.0 * S)))
    row_step = max(16, int(round(25.0 * S)))
    f_mono = _xp_get_pil_font(fonts["tech_mono"], mono_px)
    f_ar = _xp_get_pil_font(fonts["arabic_cond_bold"], mono_px)
    cur_y = col_y + 6.0 * S

    if in_intro and intro_win and intro_win["title"]:
        ts_str = str(intro_win["title"]).strip()
        is_rtl_t = _ed_py_has_arabic(ts_str)
        _ed_py_draw_text_aligned(
            dr, (col_x + col_w) if is_rtl_t else col_x, cur_y,
            ts_str if is_rtl_t else f"// SIGNAL LOCK: {ts_str.upper()}",
            f_ar if is_rtl_t else f_mono, (255, 255, 255, 245), is_rtl_t,
            align="right" if is_rtl_t else "left", valign="top",
        )
        cur_y += row_step * 1.3

    recent_feed = started_cues[-4:]
    for hi, (c_obj, c_idx) in enumerate(recent_feed):
        is_cur = (active_cue is not None and c_obj is active_cue)
        is_rtl = _ed_py_has_arabic(c_obj["text"])
        raw_s = str(c_obj["text"] or "").strip()
        if not is_rtl:
            raw_s = raw_s.upper()
        c_dur = max(0.25, c_obj["end"] - c_obj["start"])
        u_t = _ed_py_clamp((t - c_obj["start"]) / (c_dur * 0.68), 0.0, 1.0) if is_cur else 1.0
        n_sh = max(1, int(u_t * len(raw_s))) if is_cur else len(raw_s)
        disp_s = (raw_s if is_rtl else raw_s[:n_sh])[:26]
        al_c = int(round((1.0 if is_cur else max(0.40, 0.82 - (len(recent_feed) - 1 - hi) * 0.16)) * 255))
        cur_blk = "█" if (is_cur and int(t * 6.0) % 2 == 0 and not is_rtl) else ""
        if cur_y < col_y + col_h - row_step:
            _ed_py_draw_text_aligned(
                dr, (col_x + col_w) if is_rtl else col_x, cur_y, f"{disp_s}{cur_blk}",
                f_ar if is_rtl else f_mono, (255, 255, 255, al_c), is_rtl,
                align="right" if is_rtl else "left", valign="top",
            )
            cur_y += row_step
        if (not is_rtl) and (c_idx % 3 == 1) and cur_y < col_y + col_h - row_step:
            _ed_py_draw_text_aligned(dr, col_x, cur_y, f"« {disp_s[::-1]}", f_mono, (255, 184, 246, int(round(al_c * 0.58))), False, align="left", valign="top")
            cur_y += row_step
        if (not is_cur) and cur_y < col_y + col_h - row_step:
            _ed_py_draw_text_aligned(dr, col_x, cur_y, "... ---- ...", f_mono, (45, 245, 255, 115), False, align="left", valign="top")
            cur_y += row_step * 0.85

    ascii_lines = _ed_py_build_alien_ascii_art(active_idx if active_idx >= 0 else int(t * 0.8), int(t * 5.0))
    f_art = _xp_get_pil_font(fonts["tech_mono"], max(11, int(round(16.0 * S))))
    art_y0 = max(cur_y + 6.0 * S, col_y + col_h - len(ascii_lines) * (mono_px * 1.08) - 6.0 * S)
    for ai, aln in enumerate(ascii_lines):
        ay = art_y0 + ai * (mono_px * 1.05)
        if ay < col_y + col_h:
            dr.text((col_x + 8.0 * S, ay), aln, font=f_art, fill=(255, 148, 242, 224))

    # 4. Full-Width Chorus ASCII / Dot-Matrix Banner
    if (not in_intro) and (not in_outro) and active_cue:
        raw_words = _ed_py_get_cue_words(active_cue)
        is_rtl = _ed_py_has_arabic(active_cue["text"])
        cur_w_idx = 0
        for i, w in enumerate(raw_words):
            if t >= float(w.get("start", active_cue["start"])) - 0.02:
                cur_w_idx = i
        cur_w = raw_words[cur_w_idx]
        w_raw = str(cur_w.get("text") or active_cue["text"] or "").strip()
        show_b = bool(active_cue.get("mode") == "interrupt" or ar["energy"] > 0.38 or (active_idx % 2 == 0))
        if show_b and w_raw:
            w_dur = max(0.18, float(cur_w.get("end", active_cue["end"])) - float(cur_w.get("start", active_cue["start"])))
            u_w = _ed_py_clamp((t - float(cur_w.get("start", active_cue["start"]))) / (w_dur * 0.42), 0.0, 1.0)
            _ed_py_draw_alien_chorus_ascii_banner(dr, sp_cache, fonts, W, H, w_raw if is_rtl else w_raw.upper(), is_rtl, t, u_w, S)
    elif in_outro:
        u_out = _ed_py_clamp((t - t_outro_start) / max(0.1, f_out), 0.0, 1.0)
        sig_txt = ctx_obj["sig_text"]
        is_rtl = _ed_py_has_arabic(sig_txt)
        _ed_py_draw_alien_chorus_ascii_banner(dr, sp_cache, fonts, W, H, sig_txt if is_rtl else sig_txt.upper(), is_rtl, t, 1.0 - _editorial_smoothstep(0.65, 0.94, u_out), S)

    _ed_py_composite_pil_onto_f32(frame_f32, im, 1.0)

    # 5. Top-Right Pink Duotone PiP CRT Monitor
    lock_st = (1.0 - t / 0.55) if t < 0.55 else (_editorial_smoothstep(0.72, 1.0, (t - t_outro_start) / max(0.1, f_out)) if in_outro else 0.0)
    jit_x = (math.sin(t * 67.0) * 6.0 * lock_st * S) if lock_st > 0.01 else (math.sin(t * 19.0) * 0.8 * S)
    px0 = max(0, min(W - 16, int(round(W * 0.80 + jit_x))))
    py0 = max(0, min(H - 16, int(round(H * 0.08))))
    pw = max(16, min(W - px0, int(round(W * 0.15))))
    ph = max(12, min(H - py0, int(round(H * 0.11))))

    if raw_active_rgb is not None:
        pip_rgb = _editorial_aspect_fill_rgb(raw_active_rgb, pw, ph, cv2_mod=cv2_mod).astype(np.float32)
        lum = np.clip((0.299 * pip_rgb[:, :, 0] + 0.587 * pip_rgb[:, :, 1] + 0.114 * pip_rgb[:, :, 2] - 128.0) * 1.45 + 122.0, 0.0, 255.0) * np.float32(1.0 / 255.0)
        pip_duo = np.stack([lum * 255.0, lum * 85.0, lum * 235.0], axis=-1) + np.array([45.0, 12.0, 40.0], dtype=np.float32)[None, None, :]
        frame_f32[py0:py0 + ph, px0:px0 + pw] = np.clip(pip_duo, 0.0, 255.0)
    else:
        frame_f32[py0:py0 + ph, px0:px0 + pw] = np.array([28.0, 6.0, 32.0], dtype=np.float32)

    pip_im, pip_dr = _ed_py_get_canvas(chunk_state, "alien_pip", W, H)
    if raw_active_rgb is None:
        for r_i in range(5):
            yy = py0 + ph * (0.36 + r_i * 0.14)
            pts = [(px0 + (s_i / 18.0) * pw, max(py0 + 1, min(py0 + ph - 1, yy - math.sin((s_i / 18.0) * 8.0 + t * 3.5 + r_i) * (7.0 + 10.0 * ar["energy"]) * S))) for s_i in range(19)]
            pip_dr.line(pts, fill=(255, 110, 240, 180), width=max(1, int(round(1.4 * S))))
        cr_p = ph * (0.20 + 0.06 * ar["pulse"])
        pip_dr.ellipse([px0 + pw * 0.5 - cr_p, py0 + ph * 0.42 - cr_p, px0 + pw * 0.5 + cr_p, py0 + ph * 0.42 + cr_p], outline=(255, 180, 250, 215), width=max(1, int(round(1.5 * S))))
    pip_dr.rectangle([px0, py0, px0 + pw, py0 + ph], outline=(255, 85, 235, 255), width=max(1, int(round(1.6 * S))))
    f_lbl = _xp_get_pil_font(fonts["tech_mono"], max(9, int(round(12.0 * S))))
    _ed_py_draw_text_aligned(pip_dr, px0 + 4.0 * S, py0 - 4.0 * S, "SAT-FEED // CH.88", f_lbl, (255, 216, 250, 245), False, align="left", valign="bottom")
    _ed_py_composite_pil_onto_f32(frame_f32, pip_im, 1.0)

    # 6. Global 1980s CRT Scanlines + VHS Tracking Ribbon + Signal Lock Static
    frame_f32 *= ctx_obj["alien_scan_mult"]
    trk_y = int(round(((t * 62.0 * S) % (H + 120.0 * S)) - 60.0 * S))
    ty0, ty1 = max(0, trk_y), min(H, int(round(trk_y + 26.0 * S)))
    if ty1 > ty0:
        frame_f32[ty0:ty1] = np.clip(frame_f32[ty0:ty1] + np.array([22.0, 6.0, 20.0], dtype=np.float32), 0.0, 255.0)
    if lock_st > 0.02:
        t_tick = int(t * 45.0)
        for b_i in range(24):
            by = int(_editorial_style_hash01(t_tick * 31 + b_i * 17) * H)
            bh = max(2, int(round((2.0 + 12.0 * _editorial_style_hash01(b_i * 43 + 9)) * S)))
            if by < H:
                by1 = min(H, by + bh)
                st_c = np.array([255.0, 255.0, 255.0] if (b_i & 1) else [255.0, 60.0, 232.0], dtype=np.float32)
                w_st = np.float32((0.34 if (b_i & 1) else 0.28) * lock_st)
                frame_f32[by:by1] = frame_f32[by:by1] * (np.float32(1.0) - w_st) + st_c * w_st


# ============================================================================
# SHARED SPRITE BLIT & TRANSFORM HELPER FOR MODES 7–10
# ============================================================================
def _ed_py_sanitize_char_colors(char_colors, n_chars: int) -> Optional[list]:
    if not isinstance(char_colors, (list, tuple)) or not char_colors:
        return None
    out = []
    any_ok = False
    for i in range(max(0, int(n_chars))):
        c = str(char_colors[i] or "").strip() if i < len(char_colors) else ""
        if re.match(r"^#[0-9a-fA-F]{6}$", c):
            out.append(c.upper())
            any_ok = True
        else:
            out.append("")
    return out if any_ok else None


_ED_SHARED_SPRITE_LOCK = threading.RLock()


def _ed_img_to_premult_f32(pil_rgba) -> "np.ndarray":
    """Converts a straight RGBA PIL image to contiguous premultiplied float32 (H, W, 4) with RGB in [0..255] and A in [0..1]."""
    import numpy as np

    arr = np.asarray(pil_rgba, dtype=np.float32)
    out = np.empty_like(arr)
    a01 = arr[:, :, 3:4] * np.float32(1.0 / 255.0)
    out[:, :, :3] = arr[:, :, :3] * a01
    out[:, :, 3:4] = a01
    return np.ascontiguousarray(out)


def _ed_py_paste_premult_roi_f32(
    dst_f32: "np.ndarray",
    prem_f32: "np.ndarray",
    cx: float,
    cy: float,
    dw: Optional[float] = None,
    dh: Optional[float] = None,
    alpha: float = 1.0,
    clip_frac_x: Optional[tuple[float, float]] = None,
    bar_w: int = 0,
    cv2_mod=None,
):
    """Fast direct ROI premultiplied float32 sprite composite onto `dst_f32` (H, W, 3) with zero full-frame PIL allocation."""
    import numpy as np

    a_mul = float(alpha)
    if a_mul <= 0.004 or prem_f32 is None:
        return
    sh, sw = prem_f32.shape[:2]
    tw = max(1, int(round(dw if dw is not None else sw)))
    th = max(1, int(round(dh if dh is not None else sh)))

    src = prem_f32
    if (tw != sw or th != sh) and cv2_mod is not None:
        interp = cv2_mod.INTER_AREA if (tw < sw or th < sh) else cv2_mod.INTER_LINEAR
        src = cv2_mod.resize(src, (tw, th), interpolation=interp)
    elif tw != sw or th != sh:
        ys = np.clip((np.arange(th, dtype=np.float32) * (sh / float(th))).astype(np.int32), 0, sh - 1)
        xs = np.clip((np.arange(tw, dtype=np.float32) * (sw / float(tw))).astype(np.int32), 0, sw - 1)
        src = src[ys][:, xs]

    c_min = 0
    c_max = tw
    if clip_frac_x is not None:
        f0 = _ed_py_clamp(clip_frac_x[0], 0.0, 1.0)
        f1 = _ed_py_clamp(clip_frac_x[1], 0.0, 1.0)
        if f1 <= f0 + 0.002:
            return
        c_min = max(0, min(tw, int(round(f0 * tw))))
        c_max = max(0, min(tw, int(round(f1 * tw))))
        if c_max <= c_min:
            return

    H, W = dst_f32.shape[:2]
    x_lo = int(bar_w) if bar_w > 0 else 0
    x_hi = (W - int(bar_w)) if bar_w > 0 else W

    x0 = int(round(cx - tw * 0.5))
    y0 = int(round(cy - th * 0.5))

    sx0 = max(c_min, x_lo - x0)
    sy0 = max(0, -y0)
    sx1 = min(c_max, x_hi - x0)
    sy1 = min(th, H - y0)
    if sx1 <= sx0 or sy1 <= sy0:
        return

    dx0 = x0 + sx0
    dy0 = y0 + sy0
    sub = src[sy0:sy1, sx0:sx1]
    roi = dst_f32[dy0:dy0 + (sy1 - sy0), dx0:dx0 + (sx1 - sx0)]
    if a_mul >= 0.998:
        a = sub[:, :, 3:4]
        roi *= (np.float32(1.0) - a)
        roi += sub[:, :, :3]
    else:
        af = np.float32(a_mul)
        a = sub[:, :, 3:4] * af
        roi *= (np.float32(1.0) - a)
        roi += sub[:, :, :3] * af


def _ed_py_paste_rgba_pil(
    dst_im,
    src_im,
    cx: float,
    cy: float,
    dw: Optional[float] = None,
    dh: Optional[float] = None,
    rot_rad: float = 0.0,
    alpha: float = 1.0,
    clip_frac_x: Optional[tuple[float, float]] = None,
):
    from PIL import Image

    if alpha <= 0.004:
        return
    im = src_im
    tw = max(1, int(round(dw if dw is not None else im.width)))
    th = max(1, int(round(dh if dh is not None else im.height)))

    if clip_frac_x is not None:
        f0 = _ed_py_clamp(clip_frac_x[0], 0.0, 1.0)
        f1 = _ed_py_clamp(clip_frac_x[1], 0.0, 1.0)
        if f1 <= f0 + 0.002:
            return
        if f0 > 0.002 or f1 < 0.998:
            im = im.copy()
            c0 = int(round(f0 * im.width))
            c1 = int(round(f1 * im.width))
            if c0 > 0:
                im.paste((0, 0, 0, 0), (0, 0, c0, im.height))
            if c1 < im.width:
                im.paste((0, 0, 0, 0), (c1, 0, im.width, im.height))

    def _rs(img, size):
        if size == img.size:
            return img
        shrink = size[0] < img.width or size[1] < img.height
        return img.resize(size, Image.Resampling.BILINEAR if max(size) > 900 else (Image.Resampling.LANCZOS if shrink else Image.Resampling.BICUBIC))

    if abs(rot_rad) > 0.0015:
        ss = 2 if (im.width >= tw * 1.4 or max(tw, th) <= 1600) else 1
        im2 = _rs(im, (tw * ss, th * ss))
        mode0 = im2.mode
        if mode0 == "RGBA":
            im2 = im2.convert("RGBa")
        im2 = im2.rotate(-math.degrees(rot_rad), resample=Image.Resampling.BICUBIC, expand=True)
        if ss > 1:
            im2 = im2.resize(
                (max(1, int(round(im2.width / ss))), max(1, int(round(im2.height / ss)))),
                Image.Resampling.BILINEAR,
            )
        im = im2.convert("RGBA") if mode0 == "RGBA" else im2
    else:
        im = _rs(im, (tw, th))

    if alpha < 0.996:
        if im is src_im:
            im = im.copy()
        a_band = im.getchannel("A")
        # 256-entry integer LUT table in C (25x faster than Python lambda per pixel!)
        a_lut = [int(v * alpha + 0.5) for v in range(256)]
        im.putalpha(a_band.point(a_lut))

    x0 = int(round(cx - im.width * 0.5))
    y0 = int(round(cy - im.height * 0.5))
    dw_dst, dh_dst = dst_im.size
    if x0 >= dw_dst or y0 >= dh_dst or (x0 + im.width) <= 0 or (y0 + im.height) <= 0:
        return
    sx0 = max(0, -x0)
    sy0 = max(0, -y0)
    sx1 = min(im.width, dw_dst - x0)
    sy1 = min(im.height, dh_dst - y0)
    if sx1 <= sx0 or sy1 <= sy0:
        return
    dx0 = max(0, x0)
    dy0 = max(0, y0)
    sub = im if (sx0 == 0 and sy0 == 0 and sx1 == im.width and sy1 == im.height) else im.crop((sx0, sy0, sx1, sy1))
    dst_im.alpha_composite(sub, dest=(dx0, dy0))


def _ed_py_shift_edge_f32(arr_f32: "np.ndarray", dx: float, dy: float) -> "np.ndarray":
    import numpy as np

    ix = int(round(dx))
    iy = int(round(dy))
    if ix == 0 and iy == 0:
        return arr_f32
    h, w = arr_f32.shape[:2]
    out = np.empty_like(arr_f32)
    # Shift Y with edge clamp (single contiguous pass, zero intermediate 25MB copy!)
    if iy > 0:
        iy_c = min(iy, h - 1)
        out[:iy_c] = arr_f32[0:1]
        out[iy_c:] = arr_f32[:h - iy_c]
    elif iy < 0:
        iy_c = min(-iy, h - 1)
        out[:h - iy_c] = arr_f32[iy_c:]
        out[h - iy_c:] = arr_f32[h - 1:h]
    else:
        out[:] = arr_f32
    if ix > 0:
        ix_c = min(ix, w - 1)
        out[:, ix_c:] = out[:, :w - ix_c].copy()
        out[:, :ix_c] = out[:, ix_c:ix_c + 1]
    elif ix < 0:
        ix_c = min(-ix, w - 1)
        out[:, :w - ix_c] = out[:, ix_c:].copy()
        out[:, w - ix_c:] = out[:, w - ix_c - 1:w - ix_c]
    return out


# ============================================================================
# PYTHON MP4 EXPORT — MODE 7: DUAL HAND-LETTERED KINETIC WHIP-PAN (`whip`)
# ============================================================================
def _ed_py_whip_format_token(raw_tok: str, persona: int, is_rtl: bool, seed: int) -> str:
    s = str(raw_tok or "").strip()
    if not s or is_rtl:
        return s
    if persona == 1:
        low = s.lower()
        chars = list(low)
        for idx, ch in enumerate(chars):
            if ch == "i":
                prev_ch = chars[idx - 1] if idx > 0 else ""
                nxt_ch = chars[idx + 1] if idx + 1 < len(chars) else ""
                if (not prev_ch or not prev_ch.isalnum()) and (not nxt_ch or nxt_ch in ("'", "’") or not nxt_ch.isalnum()):
                    chars[idx] = "I"
        return "".join(chars)
    expr_caps = {"A", "B", "D", "E", "H", "N", "R", "Y"}
    out = []
    for i, ch in enumerate(s):
        if ("A" <= ch <= "Z") or ("a" <= ch <= "z"):
            up = ch.upper()
            h = _editorial_style_hash01(seed * 977 + i * 131 + 19)
            if i == 0 and h < 0.72:
                out.append(up)
            elif up in expr_caps and h < 0.64:
                out.append(up)
            elif h > 0.88:
                out.append(up)
            else:
                out.append(ch.lower())
        else:
            out.append(ch)
    return "".join(out)


def _ed_py_whip_font_path(fonts: dict, persona: int, is_rtl: bool) -> str:
    if is_rtl:
        return fonts["aref_ruqaa"]
    return fonts["waiting_sunrise"] if persona == 1 else fonts["reenie_beanie"]


def _ed_py_whip_word_sprite(
    chunk_cache: dict,
    fonts: dict,
    raw_text: str,
    persona: int,
    is_rtl: bool,
    cap_h: float,
    char_colors,
    seed: int,
) -> dict:
    from PIL import Image, ImageDraw
    import numpy as np

    disp = _ed_py_whip_format_token(raw_text, persona, is_rtl, seed)
    if not disp:
        disp = " "
    norm_cc = _ed_py_sanitize_char_colors(char_colors, len(disp))
    cc_key = ",".join(norm_cc) if norm_cc else ""
    key = ("whip_sp", disp, persona, is_rtl, int(round(cap_h * 2.0)), cc_key, seed)
    hit = chunk_cache.get(key)
    if hit is not None:
        return hit

    fs = max(14, int(round(cap_h * (1.32 if is_rtl else (1.48 if persona == 1 else 1.72)))))
    f_path = _ed_py_whip_font_path(fonts, persona, is_rtl)
    pil_f = _xp_get_pil_font(f_path, fs)
    tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    raw_w = max(10.0, _ed_py_measure_text(tmp_dr, disp, pil_f, is_rtl) * (1.0 if is_rtl else 1.06))
    pad_x = int(math.ceil(fs * 0.34))
    pad_y = int(math.ceil(fs * 0.44))
    cw = max(20, int(math.ceil(raw_w + pad_x * 2)))
    ch = max(20, int(math.ceil(fs * 1.45 + pad_y * 2)))

    im = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    stroke_w = max(0, int(round(fs * (0.016 if persona == 1 else 0.028) * 0.5)))

    if is_rtl:
        rot_deg = (_editorial_style_hash01(seed * 313 + 7) * 2.0 - 1.0) * 3.2
        jy = (_editorial_style_hash01(seed * 571 + 23) * 2.0 - 1.0) * (cap_h * 0.035)
        tmp_im = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        tdr = ImageDraw.Draw(tmp_im)
        fill_rgb = _editorial_hex_to_rgb(next((c for c in (norm_cc or []) if c), "#FFFFFF"))
        _ed_py_draw_text_aligned(
            tdr, cw * 0.5, ch * 0.52 + jy, disp, pil_f,
            fill=(*fill_rgb, 255), is_rtl=True, stroke_width=stroke_w, stroke_fill=(*fill_rgb, 255),
        )
        if abs(rot_deg) > 0.15:
            tmp_im = tmp_im.rotate(-rot_deg, resample=Image.Resampling.BILINEAR, center=(cw * 0.5, ch * 0.52 + jy))
        im.alpha_composite(tmp_im)
    else:
        chars = list(disp)
        advs = []
        for idx, ch_s in enumerate(chars):
            kern_jit = 1.0 + (_editorial_style_hash01(seed * 613 + idx * 97 + 5) * 2.0 - 1.0) * 0.06
            advs.append(max(2.0, _ed_py_measure_text(tmp_dr, ch_s, pil_f, False) * kern_jit))
        tot_adv = sum(advs)
        x_cur = cw * 0.5 - tot_adv * 0.5
        box_sz = max(24, int(math.ceil(fs * 1.9)))
        for idx, ch_s in enumerate(chars):
            if ch_s.strip():
                h_ang = _editorial_style_hash01(seed * 733 + idx * 179 + 13)
                h_y = _editorial_style_hash01(seed * 829 + idx * 211 + 29)
                h_sc = _editorial_style_hash01(seed * 919 + idx * 251 + 43)
                deg = -5.5 + h_ang * 14.0
                jy = (h_y * 2.0 - 1.0) * (cap_h * 0.042)
                sc_x = 0.94 + h_sc * 0.13
                sc_y = 0.95 + _editorial_style_hash01(seed * 401 + idx * 157 + 71) * 0.12
                col_rgb = _editorial_hex_to_rgb(norm_cc[idx] if (norm_cc and norm_cc[idx]) else "#FFFFFF")
                c_im = Image.new("RGBA", (box_sz, box_sz), (0, 0, 0, 0))
                cdr = ImageDraw.Draw(c_im)
                _ed_py_draw_text_aligned(
                    cdr, box_sz * 0.5, box_sz * 0.5, ch_s, pil_f,
                    fill=(*col_rgb, 255), is_rtl=False, stroke_width=stroke_w, stroke_fill=(*col_rgb, 255),
                )
                rw = max(4, int(round(box_sz * sc_x)))
                rh = max(4, int(round(box_sz * sc_y)))
                if rw != box_sz or rh != box_sz:
                    c_im = c_im.resize((rw, rh), Image.Resampling.BILINEAR)
                _ed_py_paste_rgba_pil(im, c_im, x_cur + advs[idx] * 0.5, ch * 0.52 + jy, rot_rad=math.radians(deg))
            x_cur += advs[idx]

    # Subtle dry-marker micro-tooth on terminals
    arr = np.asarray(im, dtype=np.uint8).copy()
    n_nicks = max(12, int(round(cw * 0.07)))
    for k in range(n_nicks):
        rx = int(_editorial_style_hash01(seed * 1201 + k * 73 + 3) * cw)
        ry = int(_editorial_style_hash01(seed * 1201 + k * 73 + 19) * ch)
        rw_n = max(1, int(round(0.7 + _editorial_style_hash01(seed * 1201 + k * 73 + 41) * 1.4)))
        rh_n = max(1, int(round(0.7 + _editorial_style_hash01(seed * 1201 + k * 73 + 59) * 1.8)))
        arr[ry:min(ch, ry + rh_n), rx:min(cw, rx + rw_n), 3] = (
            arr[ry:min(ch, ry + rh_n), rx:min(cw, rx + rw_n), 3].astype(np.float32) * 0.84
        ).astype(np.uint8)
    im = Image.fromarray(arr, mode="RGBA")

    entry = {"im": im, "w": cw, "h": ch, "raw_w": raw_w, "cap_h": cap_h, "fs": fs, "disp": disp}
    if len(chunk_cache) > 420:
        chunk_cache.clear()
    chunk_cache[key] = entry
    return entry


def _ed_py_build_whip_layout(W: int, H: int, cues: list[dict], fonts: dict) -> dict:
    from PIL import Image, ImageDraw

    tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    whip_dirs = [
        (1.0, 0.0),
        (-1.0, 0.08),
        (0.0, 1.0),
        (0.92, -0.34),
        (-1.0, 0.0),
        (0.0, -1.0),
        (-0.90, 0.36),
    ]
    blocks = []

    for ci, cue in enumerate(cues):
        raw_words = _ed_py_get_cue_words(cue)
        if not raw_words:
            continue
        trimmed = str(cue.get("text") or " ".join(str(w.get("text") or "") for w in raw_words)).strip()
        is_rtl = _ed_py_has_arabic(trimmed)
        wc = len(raw_words)
        section_idx = ci // 4
        persona = 1 if (section_idx % 2 == 1 and str(cue.get("mode") or "") != "interrupt" and wc >= 3) else 0

        has_repeat = any(
            str(raw_words[wi].get("text") or "").lower() == str(raw_words[wi - 1].get("text") or "").lower()
            for wi in range(1, wc)
        )
        is_hook = (wc == 1) or (str(cue.get("mode") or "") == "interrupt" and wc <= 2)
        is_ribbon = (not is_hook) and (has_repeat or (wc >= 6 and (ci % 6 == 4)))

        nxt_cue = cues[ci + 1] if (ci + 1 < len(cues)) else None
        gap_next = max(0.0, float(nxt_cue["start"]) - float(cue["end"])) if nxt_cue else 1.0
        whip_in_dur = 0.175
        whip_out_dur = _ed_py_clamp(0.165 if gap_next < 0.20 else 0.185, 0.14, 0.21)
        dir_in = whip_dirs[ci % len(whip_dirs)]
        dir_out = whip_dirs[(ci + 1) % len(whip_dirs)] if nxt_cue else dir_in

        placed_words = []
        kind = "stack2"
        block_tilt_rad = 0.0
        fs_ratio = 1.32 if is_rtl else (1.48 if persona == 1 else 1.72)
        f_path = _ed_py_whip_font_path(fonts, persona, is_rtl)

        if is_hook:
            kind = "hook"
            cap_h = (0.28 if wc == 1 else 0.20) * H
            pil_f = _xp_get_pil_font(f_path, max(14, int(round(cap_h * fs_ratio))))
            sp_w = cap_h * fs_ratio * 0.26
            ws = []
            for idx, w in enumerate(raw_words):
                d = _ed_py_whip_format_token(w["text"], persona, is_rtl, ci * 131 + idx * 37 + 11)
                ws.append(max(12.0, _ed_py_measure_text(tmp_dr, d, pil_f, is_rtl) * 1.06))
            tot_w = sum(ws) + sp_w * max(0, wc - 1)
            if tot_w > 0.76 * W:
                sc = (0.76 * W) / tot_w
                cap_h *= sc
                tot_w *= sc
                ws = [x * sc for x in ws]
            sp_sc = cap_h * fs_ratio * 0.26
            items = [(raw_words[i], ws[i], i) for i in range(wc)]
            if is_rtl:
                items = list(reversed(items))
            x_cur = W * 0.5 - tot_w * 0.5
            for w_obj, ww, i_idx in items:
                w_txt = str(w_obj.get("text") or "")
                placed_words.append({
                    "text": w_txt,
                    "start": float(w_obj.get("start", cue["start"])),
                    "end": float(w_obj.get("end", cue["end"])),
                    "char_colors": w_obj.get("char_colors"),
                    "is_rtl": _ed_py_has_arabic(w_txt) or (is_rtl and not re.search(r"[A-Za-z]", w_txt)),
                    "persona": persona,
                    "cx": x_cur + ww * 0.5,
                    "cy": H * 0.50,
                    "cap_h": cap_h,
                    "seed": ci * 131 + i_idx * 37 + 11,
                })
                x_cur += ww + sp_sc
        elif is_ribbon:
            kind = "ribbon"
            cap_h = 0.152 * H
            fs = cap_h * fs_ratio
            pil_f = _xp_get_pil_font(f_path, max(14, int(round(fs))))
            sp_w = fs * 0.30
            x_cur = 0.0
            for idx, w_obj in enumerate(raw_words):
                w_txt = str(w_obj.get("text") or "")
                d = _ed_py_whip_format_token(w_txt, persona, is_rtl, ci * 131 + idx * 37 + 11)
                ww = max(12.0, _ed_py_measure_text(tmp_dr, d, pil_f, is_rtl) * 1.06)
                cx_loc = -(x_cur + ww * 0.5) if is_rtl else (x_cur + ww * 0.5)
                placed_words.append({
                    "text": w_txt,
                    "start": float(w_obj.get("start", cue["start"])),
                    "end": float(w_obj.get("end", cue["end"])),
                    "char_colors": w_obj.get("char_colors"),
                    "is_rtl": _ed_py_has_arabic(w_txt) or (is_rtl and not re.search(r"[A-Za-z]", w_txt)),
                    "persona": persona,
                    "cx": cx_loc,
                    "cy": H * 0.48 + (_editorial_style_hash01(ci * 71 + idx * 19) * 2.0 - 1.0) * (0.015 * H),
                    "cap_h": cap_h,
                    "seed": ci * 131 + idx * 37 + 11,
                })
                x_cur += ww + sp_w
        else:
            target_lines = 2 if wc <= 5 else 3
            kind = "stack2" if target_lines == 2 else "stack3"
            sub_lines = _editorial_style_split_words_balanced(raw_words, target_lines)
            num_l = len(sub_lines)
            cap_h = (0.132 if num_l <= 2 else 0.105) * H
            lead_mul = 1.24 if is_rtl else 1.12
            max_w = (0.76 if num_l <= 2 else 0.82) * W
            block_tilt_rad = math.radians((_editorial_style_hash01(ci * 293 + 17) * 2.0 - 1.0) * (2.4 if num_l >= 3 else 1.6))

            def _meas_lines(c_h: float):
                fs_l = c_h * fs_ratio
                sp_l = fs_l * 0.25
                res_m = []
                for li_m, sl in enumerate(sub_lines):
                    ws_l = []
                    for j_m, w_m in enumerate(sl):
                        w_boost = 1.14 if (num_l >= 3 and len(str(w_m.get("text") or "")) >= 5 and j_m == len(sl) - 1) else 1.0
                        d_m = _ed_py_whip_format_token(w_m.get("text") or "", persona, is_rtl, ci * 131 + (li_m * 10 + j_m) * 37 + 11)
                        pf_m = _xp_get_pil_font(f_path, max(12, int(round(fs_l * w_boost))))
                        ws_l.append((max(10.0, _ed_py_measure_text(tmp_dr, d_m, pf_m, is_rtl) * 1.06), w_boost))
                    tw_l = sum(x[0] for x in ws_l) + sp_l * max(0, len(ws_l) - 1)
                    res_m.append((ws_l, tw_l, sp_l))
                return res_m

            meas = _meas_lines(cap_h)
            widest = max((m[1] for m in meas), default=1.0)
            if widest > max_w:
                cap_h *= (max_w / widest)
                meas = _meas_lines(cap_h)

            step_y = cap_h * lead_mul * (1.18 if persona == 1 else 1.28)
            top_cy = H * 0.50 - ((num_l - 1) * step_y) * 0.5
            flat_idx = 0
            for li_m, sl in enumerate(sub_lines):
                ws_l, tw_l, sp_l = meas[li_m]
                org_sx = (_editorial_style_hash01(ci * 167 + li_m * 53 + 9) * 2.0 - 1.0) * (0.032 * W)
                cy_l = top_cy + li_m * step_y
                items = []
                for j_m, w_m in enumerate(sl):
                    items.append((w_m, ws_l[j_m][0], ws_l[j_m][1], flat_idx))
                    flat_idx += 1
                if is_rtl:
                    items = list(reversed(items))
                x_cur = W * 0.5 + org_sx - tw_l * 0.5
                for w_obj, ww, w_boost, f_i in items:
                    w_txt = str(w_obj.get("text") or "")
                    placed_words.append({
                        "text": w_txt,
                        "start": float(w_obj.get("start", cue["start"])),
                        "end": float(w_obj.get("end", cue["end"])),
                        "char_colors": w_obj.get("char_colors"),
                        "is_rtl": _ed_py_has_arabic(w_txt) or (is_rtl and not re.search(r"[A-Za-z]", w_txt)),
                        "persona": persona,
                        "cx": x_cur + ww * 0.5,
                        "cy": cy_l,
                        "cap_h": cap_h * w_boost,
                        "seed": ci * 131 + f_i * 37 + 11,
                    })
                    x_cur += ww + sp_l

        blocks.append({
            "cue_idx": ci,
            "kind": kind,
            "persona": persona,
            "is_rtl": is_rtl,
            "start": float(cue["start"]),
            "end": float(cue["end"]),
            "whip_in_dur": whip_in_dur,
            "whip_out_dur": whip_out_dur,
            "dir_in": dir_in,
            "dir_out": dir_out,
            "block_tilt_rad": block_tilt_rad,
            "drift_x": _editorial_style_hash01(ci * 431 + 3) * 2.0 - 1.0,
            "drift_y": _editorial_style_hash01(ci * 509 + 27) * 2.0 - 1.0,
            "words": placed_words,
        })
    return {"blocks": blocks}


def _ed_py_draw_whip_dir_blur(dst_im, src_im, cx: float, cy: float, dw: float, dh: float, rot_rad: float, blur_vx: float, blur_vy: float, base_alpha: float):
    if base_alpha <= 0.004:
        return
    mag = math.hypot(blur_vx, blur_vy)
    if mag < 2.2:
        _ed_py_paste_rgba_pil(dst_im, src_im, cx, cy, dw, dh, rot_rad=rot_rad, alpha=base_alpha)
        return
    taps = min(9, max(5, int(round(mag / 18.0))))
    tap_w = base_alpha / float(taps)
    for i in range(taps):
        u = (i / float(taps - 1)) - 0.5
        tx = cx + blur_vx * u
        ty = cy + blur_vy * u
        _ed_py_paste_rgba_pil(dst_im, src_im, tx, ty, dw, dh, rot_rad=rot_rad, alpha=tap_w * (1.0 - abs(u) * 0.35))


def _ed_py_render_whip_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict):
    import numpy as np

    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    fonts = ctx_obj["fonts"]
    cv2_mod = ctx_obj.get("cv2")
    layout = ctx_obj["whip_layout"]
    cache = chunk_state.setdefault("whip_cache", {})

    layer_im, _ = _ed_py_get_canvas(chunk_state, "whip_layer", W, H)

    f_out = max(1.0, ctx_obj["fade_out_sec"]) if ctx_obj["fade_enabled"] else 0.0
    t_outro = max(0.0, ctx_obj["total_dur"] - f_out) if f_out > 0.05 else (ctx_obj["total_dur"] + 10.0)
    in_outro = (f_out > 0.05 and t >= t_outro)
    lyric_gate = (1.0 - _editorial_smoothstep(t_outro, t_outro + 0.25, t)) if in_outro else 1.0

    # 1. Opening Title
    intro_win = ctx_obj["intro_win"]
    if intro_win and intro_win["start"] <= t <= intro_win["end"]:
        is_rtl = _ed_py_has_arabic(intro_win["title"])
        sp = _ed_py_whip_word_sprite(cache, fonts, intro_win["title"], 0, is_rtl, 0.22 * H, None, 701)
        fit_sc = (0.80 * W / sp["raw_w"]) if sp["raw_w"] > 0.80 * W else 1.0
        u_in = _ed_py_clamp((t - intro_win["start"]) / 0.19, 0.0, 1.0)
        e_in = _ed_py_cubic_bezier(0.16, 1.0, 0.30, 1.0, u_in)
        u_out = _ed_py_clamp((t - (intro_win["end"] - 0.18)) / 0.18, 0.0, 1.0)
        e_out = _ed_py_cubic_bezier(0.70, 0.0, 0.84, 0.0, u_out)
        creep = 1.0 + 0.055 * _ed_py_clamp((t - intro_win["start"]) / max(0.4, intro_win["end"] - intro_win["start"]), 0.0, 1.0)
        pan_x = (1.0 - e_in) * (W * 0.78) - e_out * (W * 0.78)
        vel_x = ((1.0 - e_in) * 140.0 + e_out * 140.0) * S
        alpha = _editorial_smoothstep(0.0, 0.25, u_in) * (1.0 - _editorial_smoothstep(0.55, 1.0, u_out))
        _ed_py_draw_whip_dir_blur(layer_im, sp["im"], W * 0.5 + pan_x, H * 0.5, sp["w"] * fit_sc * creep, sp["h"] * fit_sc * creep, -0.025, vel_x, 0.0, alpha)

    # 2. Phrases on 2.5D Virtual Camera Rig
    if lyric_gate > 0.004:
        for blk in layout["blocks"]:
            t_start = blk["start"] - blk["whip_in_dur"] * 0.35
            t_end = blk["end"] + blk["whip_out_dur"]
            if t < t_start or t > t_end:
                continue
            u_in = _ed_py_clamp((t - t_start) / blk["whip_in_dur"], 0.0, 1.0)
            e_in = _ed_py_cubic_bezier(0.16, 1.0, 0.30, 1.0, u_in)
            u_out = _ed_py_clamp((t - blk["end"]) / blk["whip_out_dur"], 0.0, 1.0) if t > blk["end"] else 0.0
            e_out = _ed_py_cubic_bezier(0.70, 0.0, 0.84, 0.0, u_out) if u_out > 0.0 else 0.0

            dix, diy = blk["dir_in"]
            dox, doy = blk["dir_out"]
            hold_u = _ed_py_clamp((t - blk["start"]) / max(0.25, blk["end"] - blk["start"]), 0.0, 1.0)
            slow_sc = 1.0 + 0.058 * hold_u
            cam_ox = (1.0 - e_in) * (dix * W * 0.82) + e_out * (-dox * W * 0.82) + blk["drift_x"] * (hold_u - 0.5) * 22.0 * S
            cam_oy = (1.0 - e_in) * (diy * H * 0.74) + e_out * (-doy * H * 0.74) + blk["drift_y"] * (hold_u - 0.5) * 14.0 * S

            v_in = (1.0 - e_in) * 4.2 * (1.0 if u_in < 0.99 else 0.0)
            v_out = e_out * 4.4 * (1.0 if u_out > 0.01 else 0.0)
            blur_vx = (dix * v_in + dox * v_out) * 34.0 * S
            blur_vy = (diy * v_in + doy * v_out) * 28.0 * S
            blk_a = _editorial_smoothstep(0.0, 0.22, u_in) * (1.0 - _editorial_smoothstep(0.68, 1.0, u_out)) * lyric_gate
            if blk_a <= 0.004:
                continue

            if blk["kind"] == "ribbon":
                target_x = blk["words"][0]["cx"]
                for i_w, w_obj in enumerate(blk["words"]):
                    if t >= w_obj["start"]:
                        nxt_w = blk["words"][i_w + 1] if (i_w + 1 < len(blk["words"])) else None
                        if nxt_w and t < nxt_w["start"]:
                            u_seg = _ed_py_clamp((t - w_obj["start"]) / max(0.04, nxt_w["start"] - w_obj["start"]), 0.0, 1.0)
                            target_x = _ed_py_lerp(w_obj["cx"], nxt_w["cx"], u_seg)
                        else:
                            target_x = w_obj["cx"]
                rib_sx = W * 0.5 - target_x + cam_ox * 0.45
                for w_obj in blk["words"]:
                    if t < w_obj["start"] - 0.14:
                        continue
                    u_pop = _ed_py_clamp((t - (w_obj["start"] - 0.06)) / 0.12, 0.0, 1.0)
                    e_pop = _ed_py_cubic_bezier(0.16, 1.0, 0.30, 1.0, u_pop)
                    sp = _ed_py_whip_word_sprite(cache, fonts, w_obj["text"], w_obj["persona"], w_obj["is_rtl"], w_obj["cap_h"], w_obj["char_colors"], w_obj["seed"])
                    sc = (0.84 + 0.16 * e_pop) * slow_sc
                    wx = w_obj["cx"] + rib_sx
                    wy = w_obj["cy"] + cam_oy * 0.35
                    if wx < -sp["w"] or wx > W + sp["w"]:
                        continue
                    _ed_py_draw_whip_dir_blur(layer_im, sp["im"], wx, wy, sp["w"] * sc, sp["h"] * sc, 0.0, blur_vx + (1.0 - e_pop) * 32.0 * S, blur_vy, blk_a * e_pop)
            else:
                ct = math.cos(blk["block_tilt_rad"])
                st = math.sin(blk["block_tilt_rad"])
                for w_obj in blk["words"]:
                    if t < w_obj["start"] - 0.04:
                        continue
                    u_pop = _ed_py_clamp((t - w_obj["start"]) / 0.11, 0.0, 1.0)
                    e_pop = 1.0 - ((1.0 - u_pop) ** 3.0)
                    pop_sc = (0.76 + 0.24 * e_pop) if blk["kind"] == "hook" else (0.88 + 0.12 * e_pop)
                    kick_y = (1.0 - e_pop) * 14.0 * S
                    sp = _ed_py_whip_word_sprite(cache, fonts, w_obj["text"], w_obj["persona"], w_obj["is_rtl"], w_obj["cap_h"], w_obj["char_colors"], w_obj["seed"])
                    lx = (w_obj["cx"] - W * 0.5) * slow_sc
                    ly = (w_obj["cy"] + kick_y - H * 0.5) * slow_sc
                    wx = W * 0.5 + cam_ox + lx * ct - ly * st
                    wy = H * 0.5 + cam_oy + lx * st + ly * ct
                    sc_tot = pop_sc * slow_sc
                    w_vx = blur_vx + (1.0 - e_pop) * dix * 24.0 * S
                    w_vy = blur_vy + (1.0 - e_pop) * 18.0 * S
                    _ed_py_draw_whip_dir_blur(layer_im, sp["im"], wx, wy, sp["w"] * sc_tot, sp["h"] * sc_tot, blk["block_tilt_rad"], w_vx, w_vy, blk_a * max(0.22, e_pop))

    # 3. Closing Signature
    if in_outro:
        u_out = _ed_py_clamp((t - t_outro) / max(0.1, f_out), 0.0, 1.0)
        blackout = _editorial_smoothstep(0.52, 1.0, u_out) * 0.88
        if blackout > 0.002:
            frame_f32 *= np.float32(1.0 - blackout)
        sig_txt = ctx_obj["sig_text"]
        sp = _ed_py_whip_word_sprite(cache, fonts, sig_txt, 0, _ed_py_has_arabic(sig_txt), 0.18 * H, None, 907)
        fit_sc = (0.72 * W / sp["raw_w"]) if sp["raw_w"] > 0.72 * W else 1.0
        u_in = _ed_py_clamp(u_out / 0.20, 0.0, 1.0)
        e_in = _ed_py_cubic_bezier(0.16, 1.0, 0.30, 1.0, u_in)
        sig_out = 1.0 - _editorial_smoothstep(0.72, 0.98, u_out)
        pan_x = (1.0 - e_in) * W * 0.65
        sc = fit_sc * (1.0 + 0.06 * u_out)
        _ed_py_draw_whip_dir_blur(layer_im, sp["im"], W * 0.5 + pan_x, H * 0.5, sp["w"] * sc, sp["h"] * sc, -0.02, (1.0 - e_in) * 95.0 * S, 0.0, e_in * sig_out)

    # 4. 3-Pass Optical Composite: Diffused Black Drop Shadow (0.24) -> Screen Halation (0.30) -> Crisp Core
    bb = layer_im.getbbox()
    if bb:
        pad_b = max(24, int(round(48.0 * S)))
        x0 = max(0, int(bb[0]) - pad_b)
        y0 = max(0, int(bb[1]) - pad_b)
        x1 = min(W, int(bb[2]) + pad_b)
        y1 = min(H, int(bb[3]) + pad_b)
        if x1 > x0 and y1 > y0:
            crop_arr = np.asarray(layer_im.crop((x0, y0, x1, y1)), dtype=np.float32)
            a_norm = crop_arr[:, :, 3:4] * np.float32(1.0 / 255.0)
            rgb_pre = crop_arr[:, :, :3] * a_norm

            # 4a. Wide diffused black drop shadow (α=0.24, offset +2*S Y, blur 22*S)
            sh_a = _editorial_style_gaussian_blur_f32(a_norm[:, :, 0], 18.0 * S, cv2_mod=cv2_mod)
            sh_off = max(1, int(round(2.0 * S)))
            if sh_off < sh_a.shape[0]:
                sh_shift = np.zeros_like(sh_a)
                sh_shift[sh_off:, :] = sh_a[:-sh_off, :]
            else:
                sh_shift = sh_a
            dst_roi = frame_f32[y0:y1, x0:x1]
            dst_roi *= (np.float32(1.0) - np.clip(sh_shift[:, :, None] * np.float32(0.24), 0.0, 0.40))

            # 4b. Soft Outer Screen Halation (α=0.30, blur 16*S)
            glow_rgb = _editorial_style_gaussian_blur_f32(rgb_pre, 16.0 * S, cv2_mod=cv2_mod) * np.float32(0.30 / 255.0)
            dst_01 = np.clip(dst_roi * np.float32(1.0 / 255.0), 0.0, 1.0)
            dst_01 = 1.0 - (1.0 - dst_01) * (1.0 - np.clip(glow_rgb, 0.0, 1.0))
            dst_roi[:] = dst_01 * np.float32(255.0)

            # 4c. Crisp core
            dst_roi *= (np.float32(1.0) - a_norm)
            dst_roi += rgb_pre

    if ctx_obj["fade_enabled"] and ctx_obj["fade_in_sec"] > 0.05:
        eff_fi = min(0.42, ctx_obj["fade_in_sec"] * 0.32) if intro_win else min(1.2, ctx_obj["fade_in_sec"])
        if t < eff_fi:
            frame_f32 *= np.float32(_editorial_smoothstep(0.0, eff_fi, t))


# ============================================================================
# PYTHON MP4 EXPORT — MODE 8: MULTI-STYLE 10FPS CRAYON CEL (`crayon`)
# ============================================================================
_ED_PY_CRAYON_PALETTE = ("#D8CA7C", "#CA8B64", "#8CAEC4", "#9B9689")


def _ed_py_crayon_font_path(fonts: dict, style_fam: str, is_rtl: bool) -> str:
    if is_rtl:
        return fonts["aref_ruqaa"] if style_fam == "casual" else fonts["arabic_heavy"]
    return {
        "title": fonts["bebas_neue"],
        "casual": fonts["comic_bold"],
        "hatched": fonts["noto_serif_bold"],
        "brush": fonts["road_rage"],
    }.get(style_fam, fonts["quicksand_bold"])


def _ed_py_crayon_apply_tooth(rgba_u8: "np.ndarray", seed: int, boil_var: int) -> "np.ndarray":
    from PIL import Image
    import numpy as np

    ch, cw = rgba_u8.shape[:2]
    gw = max(40, min(260, int(round(cw * 0.62))))
    gh = max(24, min(120, int(round(ch * 0.62))))
    sd = np.uint64(seed * 31 + boil_var * 997)
    xs = np.arange(gw, dtype=np.uint64)[None, :]
    ys = np.arange(gh, dtype=np.uint64)[:, None]

    def _vh(s_arr):
        x = ((s_arr & np.uint64(0xFFFFFFFF)) ^ np.uint64(0x9E3779B9)) * np.uint64(0x85EBCA6B)
        x = x & np.uint64(0xFFFFFFFF)
        x = ((x ^ (x >> np.uint64(13))) * np.uint64(0xC2B2AE35)) & np.uint64(0xFFFFFFFF)
        x = (x ^ (x >> np.uint64(16))) & np.uint64(0xFFFFFFFF)
        return x.astype(np.float32) * np.float32(1.0 / 4294967296.0)

    n_fine = _vh(xs * np.uint64(374761) + ys * np.uint64(668265) + sd * np.uint64(144269))
    bx = (xs.astype(np.float32) / 2.6).astype(np.uint64)
    by = (ys.astype(np.float32) / 2.2).astype(np.uint64)
    n_med = _vh(bx * np.uint64(224682) + by * np.uint64(326648) + sd * np.uint64(7919))
    tooth = n_fine * np.float32(0.58) + n_med * np.float32(0.42)
    keep_u8 = np.where(tooth < 0.24, 31, np.where(tooth < 0.40, 158, 255)).astype(np.uint8)
    mask_full = np.asarray(Image.fromarray(keep_u8, mode="L").resize((cw, ch), Image.Resampling.NEAREST), dtype=np.float32) * np.float32(1.0 / 255.0)
    out = rgba_u8.copy()
    out[:, :, 3] = np.clip(out[:, :, 3].astype(np.float32) * mask_full + 0.5, 0.0, 255.0).astype(np.uint8)
    return out


def _ed_py_crayon_word_sprite(
    chunk_cache: dict,
    fonts: dict,
    raw_text: str,
    style_fam: str,
    outlined_hatch: bool,
    is_rtl: bool,
    cap_h: float,
    color_hex: str,
    char_colors,
    seed: int,
    boil_var: int,
) -> dict:
    from PIL import Image, ImageDraw
    import numpy as np

    bv = int(boil_var) % 3
    force_caps = (not is_rtl) and (style_fam in ("chunky", "title", "brush", "hatched"))
    disp = str(raw_text or "").strip()
    if force_caps:
        disp = disp.upper()
    if not disp:
        disp = " "
    norm_cc = _ed_py_sanitize_char_colors(char_colors, len(disp))
    cc_key = ",".join(norm_cc) if norm_cc else ""
    key = ("cray_sp", disp, style_fam, outlined_hatch, is_rtl, int(round(cap_h)), color_hex, cc_key, seed, bv)
    hit = chunk_cache.get(key)
    if hit is not None:
        return hit

    fs_mul = 1.26 if is_rtl else (1.48 if style_fam == "brush" else (1.38 if style_fam == "title" else 1.24))
    fs = max(14, int(round(cap_h * fs_mul)))
    ls_px = (fs * 0.22) if (not is_rtl and style_fam == "title") else ((fs * 0.03) if (not is_rtl and style_fam == "chunky") else 0.0)
    pil_f = _xp_get_pil_font(_ed_py_crayon_font_path(fonts, style_fam, is_rtl), fs)
    tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    if is_rtl:
        raw_w = max(10.0, _ed_py_measure_text(tmp_dr, disp, pil_f, True))
    else:
        raw_w = max(10.0, sum(max(2.0, _ed_py_measure_text(tmp_dr, c, pil_f, False)) for c in disp) + ls_px * max(0, len(disp) - 1))
    pad_x = int(math.ceil(fs * 0.28))
    pad_y = int(math.ceil(fs * 0.36))
    cw = max(20, int(math.ceil(raw_w + pad_x * 2)))
    ch = max(20, int(math.ceil(fs * 1.38 + pad_y * 2)))
    base_rgb = _editorial_hex_to_rgb(color_hex)

    def _draw_glyphs(target_im, stroke_only: bool):
        tdr = ImageDraw.Draw(target_im)
        if is_rtl:
            sw = max(2, int(round(fs * 0.048 * 0.6))) if stroke_only else 0
            _ed_py_draw_text_aligned(
                tdr, cw * 0.5, ch * 0.52, disp, pil_f,
                fill=(0, 0, 0, 0) if stroke_only else (*base_rgb, 255),
                is_rtl=True, stroke_width=sw, stroke_fill=(*base_rgb, 255) if sw > 0 else None,
            )
            return
        chars = list(disp)
        advs = [max(2.0, _ed_py_measure_text(tmp_dr, c, pil_f, False)) for c in chars]
        tot = sum(advs) + ls_px * max(0, len(chars) - 1)
        x_cur = cw * 0.5 - tot * 0.5
        box_sz = max(24, int(math.ceil(fs * 1.8)))
        for idx, c_ch in enumerate(chars):
            if c_ch.strip():
                b_seed = seed * 463 + idx * 137 + bv * 59
                jy = (_editorial_style_hash01(b_seed + 7) * 2.0 - 1.0) * (cap_h * (0.055 if style_fam == "chunky" else 0.035))
                rot_rad = math.radians((_editorial_style_hash01(b_seed + 23) * 2.0 - 1.0) * (5.0 if style_fam == "title" else 3.2))
                c_rgb = _editorial_hex_to_rgb(norm_cc[idx]) if (norm_cc and norm_cc[idx]) else base_rgb
                cim = Image.new("RGBA", (box_sz, box_sz), (0, 0, 0, 0))
                cdr = ImageDraw.Draw(cim)
                if stroke_only:
                    sw = max(2, int(round(fs * 0.046 * 0.6)))
                    _ed_py_draw_text_aligned(cdr, box_sz * 0.5, box_sz * 0.5, c_ch, pil_f, fill=(0, 0, 0, 0), is_rtl=False, stroke_width=sw, stroke_fill=(*c_rgb, 255))
                else:
                    sw = max(1, int(round(fs * 0.055 * 0.45))) if style_fam == "chunky" else 0
                    _ed_py_draw_text_aligned(cdr, box_sz * 0.5, box_sz * 0.5, c_ch, pil_f, fill=(*c_rgb, 255), is_rtl=False, stroke_width=sw, stroke_fill=(*c_rgb, 255) if sw > 0 else None)
                _ed_py_paste_rgba_pil(target_im, cim, x_cur + advs[idx] * 0.5, ch * 0.52 + jy, rot_rad=rot_rad)
            x_cur += advs[idx] + ls_px

    im = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    if style_fam == "hatched" and outlined_hatch:
        mask_im = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        _draw_glyphs(mask_im, False)
        hatch_im = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        hdr = ImageDraw.Draw(hatch_im)
        lw_h = max(2, int(round(fs * 0.028)))
        step_h = max(5.5, fs * 0.115)
        xh = -float(ch)
        while xh < cw + ch:
            hdr.line([(xh, ch), (xh + ch * 0.78, 0)], fill=(*base_rgb, 255), width=lw_h)
            xh += step_h
        h_arr = np.asarray(hatch_im, dtype=np.uint8).copy()
        m_arr = np.asarray(mask_im, dtype=np.uint8)[:, :, 3].astype(np.float32) * np.float32(1.0 / 255.0)
        h_arr[:, :, 3] = np.clip(h_arr[:, :, 3].astype(np.float32) * m_arr + 0.5, 0.0, 255.0).astype(np.uint8)
        im.alpha_composite(Image.fromarray(h_arr, mode="RGBA"))
        _draw_glyphs(im, True)
    else:
        _draw_glyphs(im, False)

    im = Image.fromarray(_ed_py_crayon_apply_tooth(np.asarray(im, dtype=np.uint8), seed, bv), mode="RGBA")
    entry = {"im": im, "w": cw, "h": ch, "raw_w": raw_w, "cap_h": cap_h, "fs": fs, "disp": disp}
    if len(chunk_cache) > 520:
        chunk_cache.clear()
    chunk_cache[key] = entry
    return entry


def _ed_py_build_crayon_layout(W: int, H: int, cues: list[dict], fonts: dict) -> dict:
    from PIL import Image, ImageDraw

    tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    fam_cycle = ("chunky", "casual", "hatched", "chunky", "polar", "extrude", "banner")
    blocks = []

    for ci, cue in enumerate(cues):
        raw_words = _ed_py_get_cue_words(cue)
        if not raw_words:
            continue
        trimmed = str(cue.get("text") or " ".join(str(w.get("text") or "") for w in raw_words)).strip()
        is_rtl = _ed_py_has_arabic(trimmed)
        wc = len(raw_words)

        comp_type = fam_cycle[ci % len(fam_cycle)]
        if wc == 1 or str(cue.get("mode") or "") == "interrupt":
            comp_type = "extrude" if (ci % 2 == 0) else "brush_hook"
        if is_rtl and comp_type == "polar":
            comp_type = "banner"

        style_fam = (
            "casual" if comp_type == "casual"
            else ("hatched" if comp_type == "hatched" else ("brush" if comp_type == "brush_hook" else "chunky"))
        )
        placed = []

        if comp_type == "polar" and wc >= 2:
            ring_groups = _editorial_style_split_words_balanced(raw_words, 2) if wc >= 5 else [raw_words]
            radii = [0.23 * H, 0.37 * H] if len(ring_groups) >= 2 else [0.29 * H]
            flat_i = 0
            for ri, rg in enumerate(ring_groups):
                rad = radii[ri]
                cap_h = (0.088 if ri == 0 else 0.074) * H
                span_ang = min(math.pi * 0.78, max(0.45, len(rg) * 0.30))
                for j, w_obj in enumerate(rg):
                    u = 0.5 if len(rg) == 1 else (j / float(len(rg) - 1))
                    base_th = -math.pi * 0.5 + (u - 0.5) * span_ang + (math.pi if ri == 1 else 0.0)
                    placed.append({
                        "text": str(w_obj.get("text") or ""),
                        "start": float(w_obj.get("start", cue["start"])),
                        "end": float(w_obj.get("end", cue["end"])),
                        "char_colors": w_obj.get("char_colors"),
                        "is_rtl": False,
                        "style_fam": "chunky",
                        "outlined_hatch": False,
                        "color_hex": _ED_PY_CRAYON_PALETTE[(ci + flat_i) % 4],
                        "extrude_hex": _ED_PY_CRAYON_PALETTE[(ci + flat_i + 2) % 4],
                        "cx": W * 0.5,
                        "cy": H * 0.5,
                        "cap_h": cap_h,
                        "polar_r": rad,
                        "polar_theta": base_th,
                        "polar_dir": 1.0 if ri == 0 else -1.0,
                        "seed": ci * 149 + flat_i * 29 + 5,
                    })
                    flat_i += 1
        else:
            target_lines = 1 if wc <= 2 else (2 if wc <= 6 else 3)
            sub_lines = _editorial_style_split_words_balanced(raw_words, target_lines)
            num_l = len(sub_lines)
            base_cap_h = (0.082 if comp_type == "casual" else (0.175 if comp_type == "brush_hook" else (0.148 if num_l == 1 else 0.112))) * H
            max_w = 0.74 * W
            f_path = _ed_py_crayon_font_path(fonts, style_fam, is_rtl)

            def _meas(c_h: float):
                out_m = []
                for sl in sub_lines:
                    hero_idx = -1
                    if (style_fam == "chunky" or comp_type == "extrude") and len(sl) >= 2:
                        best_ln = 0
                        for idx_w, w_m in enumerate(sl):
                            ln = len(str(w_m.get("text") or ""))
                            if ln >= best_ln:
                                best_ln = ln
                                hero_idx = idx_w
                    ws_l = []
                    for j_w, w_m in enumerate(sl):
                        mult = 1.34 if (j_w == hero_idx and len(sl) <= 4) else 1.0
                        fs_l = c_h * mult * (1.26 if is_rtl else (1.48 if style_fam == "brush" else 1.24))
                        pf_l = _xp_get_pil_font(f_path, max(12, int(round(fs_l))))
                        d_m = str(w_m.get("text") or "").strip()
                        if not is_rtl and style_fam != "casual":
                            d_m = d_m.upper()
                        ls_l = (fs_l * 0.03) if (not is_rtl and style_fam == "chunky") else 0.0
                        ww = max(10.0, _ed_py_measure_text(tmp_dr, d_m, pf_l, is_rtl) + ls_l * max(0, len(d_m) - 1))
                        ws_l.append((ww, mult))
                    sp_w = c_h * 0.34
                    tw = sum(x[0] for x in ws_l) + sp_w * max(0, len(ws_l) - 1)
                    out_m.append((ws_l, tw, sp_w))
                return out_m

            meas = _meas(base_cap_h)
            widest = max((m[1] for m in meas), default=1.0)
            if widest > max_w:
                base_cap_h *= (max_w / widest)
                meas = _meas(base_cap_h)

            step_y = base_cap_h * (1.45 if comp_type == "casual" else 1.42)
            top_cy = H * 0.50 - ((num_l - 1) * step_y) * 0.5
            blk_slant = math.radians((_editorial_style_hash01(ci * 311 + 9) * 2.0 - 1.0) * 9.5) if comp_type == "casual" else 0.0
            flat_i = 0
            for li_m, sl in enumerate(sub_lines):
                ws_l, tw_l, sp_w = meas[li_m]
                cy_l = top_cy + li_m * step_y
                asym_x = ((_editorial_style_hash01(ci * 97 + li_m * 41) * 2.0 - 1.0) * 0.06 * W) if comp_type == "casual" else 0.0
                items = []
                for j_w, w_m in enumerate(sl):
                    items.append((w_m, ws_l[j_w][0], ws_l[j_w][1], flat_i))
                    flat_i += 1
                if is_rtl:
                    items = list(reversed(items))
                x_cur = W * 0.5 + asym_x - tw_l * 0.5
                for w_obj, ww, mult, f_i in items:
                    w_txt = str(w_obj.get("text") or "")
                    placed.append({
                        "text": w_txt,
                        "start": float(w_obj.get("start", cue["start"])),
                        "end": float(w_obj.get("end", cue["end"])),
                        "char_colors": w_obj.get("char_colors"),
                        "is_rtl": _ed_py_has_arabic(w_txt) or (is_rtl and not re.search(r"[A-Za-z]", w_txt)),
                        "style_fam": style_fam,
                        "outlined_hatch": (style_fam == "hatched") and (f_i % 2 == 1),
                        "color_hex": _ED_PY_CRAYON_PALETTE[(ci + li_m + f_i) % 4],
                        "extrude_hex": _ED_PY_CRAYON_PALETTE[(ci + li_m + f_i + 1) % 4],
                        "cx": x_cur + ww * 0.5,
                        "cy": cy_l,
                        "cap_h": base_cap_h * mult,
                        "block_slant": blk_slant,
                        "reveal_mode": "wipe" if (f_i % 3 == 1) else "pop",
                        "seed": ci * 149 + f_i * 29 + 5,
                    })
                    x_cur += ww + sp_w

        blocks.append({
            "cue_idx": ci,
            "comp_type": comp_type,
            "style_fam": style_fam,
            "start": float(cue["start"]),
            "end": float(cue["end"]),
            "words": placed,
        })
    return {"blocks": blocks}


def _ed_py_draw_crayon_diamond(dr, cx: float, cy: float, half_w: float, half_h: float, t_step: float, col_hex: str, S: float):
    col = (*_editorial_hex_to_rgb(col_hex), 235)
    lw = max(2, int(round(3.6 * S)))
    pts = [
        (cx, cy - half_h),
        (cx + half_w, cy),
        (cx, cy + half_h),
        (cx - half_w, cy),
        (cx, cy - half_h),
    ]
    segs = 24
    poly = []
    for e in range(4):
        x0, y0 = pts[e]
        x1, y1 = pts[e + 1]
        for s_i in range(segs):
            u = s_i / float(segs)
            px = _ed_py_lerp(x0, x1, u)
            py = _ed_py_lerp(y0, y1, u) + math.sin(px * 0.018 - t_step * 5.0) * 6.5 * S
            poly.append((px, py))
    poly.append(poly[0])
    # Dashed polyline matching setLineDash([14*S, 9*S]) with animated dash offset
    dash_on = max(4.0, 14.0 * S)
    dash_off = max(3.0, 9.0 * S)
    period = dash_on + dash_off
    acc = (t_step * 36.0 * S) % period
    for idx in range(len(poly) - 1):
        ax, ay = poly[idx]
        bx, by = poly[idx + 1]
        seg_l = math.hypot(bx - ax, by - ay)
        if (acc % period) < dash_on:
            dr.line([(ax, ay), (bx, by)], fill=col, width=lw)
        acc += seg_l


def _ed_py_render_crayon_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict):
    import numpy as np

    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    fonts = ctx_obj["fonts"]
    layout = ctx_obj["crayon_layout"]
    cache = chunk_state.setdefault("crayon_cache", {})

    cel_step = int(math.floor(max(0.0, t) * 10.0))
    t_step = cel_step / 10.0
    boil_var = cel_step % 3

    # 1. Matte Paper Grain overlay (alpha=0.55, 10fps offset)
    p_rgb = ctx_obj["crayon_paper_rgb"]
    p_a = ctx_obj["crayon_paper_a"]
    ox = (cel_step * 37) % 16
    oy = (cel_step * 23) % 12
    pa = p_a[oy:oy + H, ox:ox + W]
    frame_f32 *= (np.float32(1.0) - pa)
    frame_f32 += p_rgb[oy:oy + H, ox:ox + W] * pa

    layer_im, dr = _ed_py_get_canvas(chunk_state, "crayon_layer", W, H)

    f_out = max(1.0, ctx_obj["fade_out_sec"]) if ctx_obj["fade_enabled"] else 0.0
    t_outro = max(0.0, ctx_obj["total_dur"] - f_out) if f_out > 0.05 else (ctx_obj["total_dur"] + 10.0)
    in_outro = (f_out > 0.05 and t >= t_outro)

    # 2. Opening Title Card Display
    intro_win = ctx_obj["intro_win"]
    if intro_win and intro_win["start"] <= t <= intro_win["end"]:
        is_rtl = _ed_py_has_arabic(intro_win["title"])
        sp = _ed_py_crayon_word_sprite(cache, fonts, intro_win["title"], "title", False, is_rtl, 0.056 * H, "#D8CA7C", None, 301, boil_var)
        fit_sc = (0.72 * W / sp["raw_w"]) if sp["raw_w"] > 0.72 * W else 1.0
        u_wipe = _ed_py_clamp((t_step - intro_win["start"]) / 0.45, 0.0, 1.0)
        jx = (_editorial_style_hash01(cel_step * 131 + 11) * 2.0 - 1.0) * 2.0 * S
        jy = (_editorial_style_hash01(cel_step * 197 + 29) * 2.0 - 1.0) * 2.0 * S
        _ed_py_paste_rgba_pil(layer_im, sp["im"], W * 0.5 + jx, H * 0.5 + jy, sp["w"] * fit_sc, sp["h"] * fit_sc, clip_frac_x=(0.0, u_wipe))

    # 3. Multi-Typographic Cel Blocks (Hard Step Pop-On / Wipe + Boiling Line)
    if not in_outro:
        for blk in layout["blocks"]:
            if t < blk["start"] or t > blk["end"] + 0.04:
                continue
            if blk["comp_type"] == "banner":
                _ed_py_draw_crayon_diamond(dr, W * 0.5, H * 0.5, 0.41 * W, 0.32 * H, t_step, "#9B9689", S)
            elif blk["comp_type"] == "polar":
                rad_g = 0.23 * H
                n_d = 48
                lw_g = max(2, int(round(2.5 * S)))
                for k_d in range(0, n_d, 2):
                    a0 = (k_d / float(n_d)) * math.tau
                    a1 = ((k_d + 1.1) / float(n_d)) * math.tau
                    dr.line(
                        [(W * 0.5 + math.cos(a0) * rad_g, H * 0.5 + math.sin(a0) * rad_g),
                         (W * 0.5 + math.cos(a1) * rad_g, H * 0.5 + math.sin(a1) * rad_g)],
                        fill=(155, 150, 137, 115), width=lw_g,
                    )

            for w_idx, w_obj in enumerate(blk["words"]):
                if t < w_obj["start"]:
                    continue
                sp = _ed_py_crayon_word_sprite(
                    cache, fonts, w_obj["text"], w_obj["style_fam"], w_obj["outlined_hatch"],
                    w_obj["is_rtl"], w_obj["cap_h"], w_obj["color_hex"], w_obj["char_colors"], w_obj["seed"], boil_var,
                )
                b_hash = w_obj["seed"] * 73 + cel_step * 151
                boil_x = (_editorial_style_hash01(b_hash + 3) * 2.0 - 1.0) * 2.4 * S
                boil_y = (_editorial_style_hash01(b_hash + 17) * 2.0 - 1.0) * 2.4 * S
                boil_rot = math.radians((_editorial_style_hash01(b_hash + 43) * 2.0 - 1.0) * 1.6)

                if blk["comp_type"] == "polar":
                    ang = w_obj["polar_theta"] + (t_step - blk["start"]) * 0.42 * w_obj["polar_dir"]
                    px = W * 0.5 + math.cos(ang) * w_obj["polar_r"] + boil_x
                    py = H * 0.5 + math.sin(ang) * w_obj["polar_r"] + boil_y
                    _ed_py_paste_rgba_pil(layer_im, sp["im"], px, py, rot_rad=ang + math.pi * 0.5 + boil_rot)
                elif blk["comp_type"] == "extrude":
                    u_age = _ed_py_clamp((t_step - w_obj["start"]) / max(0.18, w_obj["end"] - w_obj["start"]), 0.0, 1.0)
                    if len(blk["words"]) == 1:
                        z_sc = _ed_py_lerp(0.72, 1.38, u_age)
                    else:
                        z_sc = _ed_py_lerp(0.86, 1.06, min(1.0, max(0.0, (t_step - w_obj["start"]) / 0.22)))
                    ext_sp = _ed_py_crayon_word_sprite(
                        cache, fonts, w_obj["text"], w_obj["style_fam"], False,
                        w_obj["is_rtl"], w_obj["cap_h"], w_obj["extrude_hex"], None, w_obj["seed"] + 3, boil_var,
                    )
                    vx = (w_obj["cx"] - W * 0.5) * 0.14
                    vy = (w_obj["cy"] - H * 0.5) * 0.14 + 14.0 * S
                    for k_e in range(5, 0, -1):
                        f_e = k_e / 5.0
                        ew = ext_sp["w"] * z_sc * (1.0 - f_e * 0.08)
                        eh = ext_sp["h"] * z_sc * (1.0 - f_e * 0.08)
                        _ed_py_paste_rgba_pil(layer_im, ext_sp["im"], w_obj["cx"] - vx * f_e + boil_x, w_obj["cy"] + vy * f_e + boil_y, ew, eh)
                    _ed_py_paste_rgba_pil(layer_im, sp["im"], w_obj["cx"] + boil_x, w_obj["cy"] + boil_y, sp["w"] * z_sc, sp["h"] * z_sc, rot_rad=boil_rot)
                else:
                    wave_y = math.sin(w_obj["cx"] * 0.016 - t_step * 5.0) * 11.0 * S if blk["comp_type"] == "banner" else 0.0
                    wipe_u = _ed_py_clamp((t_step - w_obj["start"]) / 0.20 + 0.34, 0.0, 1.0) if w_obj["reveal_mode"] == "wipe" else 1.0
                    sl_rad = w_obj["block_slant"]
                    lx = w_obj["cx"] - W * 0.5
                    ly = w_obj["cy"] + wave_y - H * 0.5
                    if abs(sl_rad) > 1e-4:
                        cs_s, sn_s = math.cos(sl_rad), math.sin(sl_rad)
                        wx = W * 0.5 + lx * cs_s - ly * sn_s + boil_x
                        wy = H * 0.5 + lx * sn_s + ly * cs_s + boil_y
                    else:
                        wx = w_obj["cx"] + boil_x
                        wy = w_obj["cy"] + wave_y + boil_y
                    clip_x = ((1.0 - wipe_u, 1.0) if w_obj["is_rtl"] else (0.0, wipe_u)) if wipe_u < 0.999 else None
                    _ed_py_paste_rgba_pil(layer_im, sp["im"], wx, wy, rot_rad=sl_rad + boil_rot, clip_frac_x=clip_x)

    # 4. Closing Crayon Signature + Matte Petrol Curtain (#132027)
    if in_outro:
        u_out = _ed_py_clamp((t_step - t_outro) / max(0.1, f_out), 0.0, 1.0)
        sig_txt = ctx_obj["sig_text"]
        sp = _ed_py_crayon_word_sprite(cache, fonts, sig_txt, "chunky", False, _ed_py_has_arabic(sig_txt), 0.11 * H, "#D8CA7C", None, 809, boil_var)
        fit_sc = (0.72 * W / sp["raw_w"]) if sp["raw_w"] > 0.72 * W else 1.0
        dw, dh = sp["w"] * fit_sc, sp["h"] * fit_sc
        wipe_in = _ed_py_clamp(u_out / 0.30 + 0.2, 0.0, 1.0)
        if u_out < 0.86:
            jx = (_editorial_style_hash01(cel_step * 173 + 5) * 2.0 - 1.0) * 2.2 * S
            jy = (_editorial_style_hash01(cel_step * 229 + 19) * 2.0 - 1.0) * 2.2 * S
            _ed_py_paste_rgba_pil(layer_im, sp["im"], W * 0.5 + jx, H * 0.5 + jy, dw, dh, clip_frac_x=(0.0, wipe_in))
            _ed_py_draw_crayon_diamond(dr, W * 0.5, H * 0.5, dw * 0.62 + 34.0 * S, dh * 0.85 + 24.0 * S, t_step, "#CA8B64", S)

    _ed_py_composite_pil_onto_f32(frame_f32, layer_im, 1.0)

    if in_outro:
        u_out = _ed_py_clamp((t_step - t_outro) / max(0.1, f_out), 0.0, 1.0)
        if u_out > 0.78:
            a_end = np.float32(_ed_py_clamp((u_out - 0.78) / 0.22, 0.0, 1.0))
            petrol = np.array([19.0, 32.0, 39.0], dtype=np.float32)
            frame_f32[:] = frame_f32 * (np.float32(1.0) - a_end) + petrol * a_end


# ============================================================================
# PYTHON MP4 EXPORT — MODE 9: 1950s MONOCHROME KINESCOPE CRT (`kinescope`)
# ============================================================================
def _ed_py_kinescope_format_line(raw_text: str, cue_mode: str) -> tuple[str, bool]:
    s = str(raw_text or "").strip()
    is_shout = (str(cue_mode or "") == "interrupt") or s.endswith("!")
    if not s or _ed_py_has_arabic(s):
        return s, is_shout
    return (s.upper() if is_shout else s.lower()), is_shout


def _ed_py_kinescope_line_sprite(chunk_cache: dict, fonts: dict, raw_text: str, cue_mode: str, max_w: float, H: int, cv2_mod=None) -> dict:
    from PIL import Image, ImageDraw
    import numpy as np

    is_rtl = _ed_py_has_arabic(raw_text)
    disp, is_shout = _ed_py_kinescope_format_line(raw_text, cue_mode)
    if not disp:
        disp = " "
    S = H / 1080.0
    key = ("kin_l", disp, is_shout, is_rtl, int(round(max_w)), H)
    hit = chunk_cache.get(key)
    if hit is not None:
        return hit

    cap_h = (0.050 if is_shout else 0.045) * H
    fs = cap_h * (1.30 if is_rtl else 1.36)
    f_path = fonts["arabic_cond_bold"] if is_rtl else fonts["condensed_bold"]
    pil_f = _xp_get_pil_font(f_path, max(12, int(round(fs))))
    tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    tw = max(12.0, _ed_py_measure_text(tmp_dr, disp, pil_f, is_rtl))
    if tw > max_w:
        sc = max_w / tw
        fs *= sc
        tw *= sc
        pil_f = _xp_get_pil_font(f_path, max(12, int(round(fs))))

    pad_x = int(math.ceil(fs * 0.45 + 14.0 * S))
    pad_y = int(math.ceil(fs * 0.45 + 12.0 * S))
    cw = max(24, int(math.ceil(tw + pad_x * 2)))
    ch = max(24, int(math.ceil(fs * 1.42 + pad_y * 2)))

    fg_im = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    fdr = ImageDraw.Draw(fg_im)
    _ed_py_draw_text_aligned(fdr, cw * 0.5, ch * 0.52, disp, pil_f, fill=(244, 244, 242, 255), is_rtl=is_rtl)

    if not is_rtl:
        shear = math.tan(math.radians(11.0))
        cy_c = ch * 0.52
        fg_im = fg_im.transform(
            (cw, ch), Image.Transform.AFFINE,
            (1.0, shear, -shear * cy_c, 0.0, 1.0, 0.0),
            resample=Image.Resampling.BILINEAR,
        )

    # Diffused Monochrome Drop Shadow (α=0.76, blur 7.5*S, offset 2*S, 3*S)
    fg_arr = np.asarray(fg_im, dtype=np.float32)
    sh_a = _editorial_style_gaussian_blur_f32(fg_arr[:, :, 3], 4.2 * S, cv2_mod=cv2_mod) * np.float32(0.76)
    ox = max(1, int(round(2.0 * S)))
    oy = max(1, int(round(3.0 * S)))
    sh_buf = np.zeros((ch, cw, 4), dtype=np.uint8)
    if oy < ch and ox < cw:
        sh_buf[oy:, ox:, 3] = np.clip(sh_a[:ch - oy, :cw - ox] + 0.5, 0.0, 255.0).astype(np.uint8)
    out_im = Image.fromarray(sh_buf, mode="RGBA")
    out_im.alpha_composite(fg_im)

    entry = {"im": out_im, "w": cw, "h": ch, "tw": tw, "disp": disp, "is_shout": is_shout}
    if len(chunk_cache) > 260:
        chunk_cache.clear()
    chunk_cache[key] = entry
    return entry


def _ed_py_kinescope_title_sprite(chunk_cache: dict, fonts: dict, raw_title: str, cap_h: float, max_w: float, bouncy: bool, H: int, cv2_mod=None) -> dict:
    from PIL import Image, ImageDraw
    import numpy as np

    is_rtl = _ed_py_has_arabic(raw_title)
    disp = str(raw_title or "").strip()
    if not is_rtl:
        disp = disp.upper()
    if not disp:
        disp = " "
    S = H / 1080.0
    key = ("kin_t", disp, int(round(cap_h)), int(round(max_w)), bouncy, H)
    hit = chunk_cache.get(key)
    if hit is not None:
        return hit

    fs = cap_h * (1.24 if is_rtl else 1.38)
    f_path = fonts["arabic_heavy"] if is_rtl else fonts["bebas_neue"]
    pil_f = _xp_get_pil_font(f_path, max(12, int(round(fs))))
    tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    ls_px = 0.0 if is_rtl else (fs * 0.045)
    tw = max(16.0, _ed_py_measure_text(tmp_dr, disp, pil_f, is_rtl) + ls_px * max(0, len(disp) - 1))
    if tw > max_w:
        sc = max_w / tw
        fs *= sc
        tw *= sc
        ls_px = 0.0 if is_rtl else (fs * 0.045)
        pil_f = _xp_get_pil_font(f_path, max(12, int(round(fs))))

    cw = max(32, int(math.ceil(tw + fs * 0.8 + 20.0 * S)))
    ch = max(32, int(math.ceil(fs * 1.55 + 20.0 * S)))

    def _render_pass(ox: float, oy: float, rgba_col: tuple[int, int, int, int], blur_px: float):
        pim = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        pdr = ImageDraw.Draw(pim)
        if is_rtl or not bouncy:
            _ed_py_draw_text_aligned(pdr, cw * 0.5 + ox, ch * 0.52 + oy, disp, pil_f, fill=rgba_col, is_rtl=is_rtl)
        else:
            chars = list(disp)
            advs = [max(3.0, _ed_py_measure_text(tmp_dr, c, pil_f, False)) for c in chars]
            tot = sum(advs) + ls_px * max(0, len(chars) - 1)
            x_cur = cw * 0.5 - tot * 0.5 + ox
            box_sz = max(24, int(math.ceil(fs * 1.8)))
            for i_c, c_ch in enumerate(chars):
                if c_ch.strip():
                    by = (_editorial_style_hash01(i_c * 193 + 31) * 2.0 - 1.0) * (fs * 0.032)
                    br = math.radians((_editorial_style_hash01(i_c * 277 + 13) * 2.0 - 1.0) * 2.2)
                    cim = Image.new("RGBA", (box_sz, box_sz), (0, 0, 0, 0))
                    _ed_py_draw_text_aligned(ImageDraw.Draw(cim), box_sz * 0.5, box_sz * 0.5, c_ch, pil_f, fill=rgba_col, is_rtl=False)
                    _ed_py_paste_rgba_pil(pim, cim, x_cur + advs[i_c] * 0.5, ch * 0.52 + oy + by, rot_rad=br)
                x_cur += advs[i_c] + ls_px
        if blur_px > 0.3:
            arr_p = np.asarray(pim, dtype=np.float32)
            arr_p[:, :, 3] = _editorial_style_gaussian_blur_f32(arr_p[:, :, 3], blur_px, cv2_mod=cv2_mod)
            pim = Image.fromarray(np.clip(arr_p + 0.5, 0.0, 255.0).astype(np.uint8), mode="RGBA")
        return pim

    out_im = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    out_im.alpha_composite(_render_pass(5.5 * S, 5.5 * S, (0, 0, 0, 140), 2.0 * S))
    out_im.alpha_composite(_render_pass(2.5 * S, 2.8 * S, (210, 210, 208, 56), 0.5 * S))
    out_im.alpha_composite(_render_pass(0.0, 0.0, (243, 243, 240, 255), 0.0))

    entry = {"im": out_im, "w": cw, "h": ch, "disp": disp}
    if len(chunk_cache) > 64:
        chunk_cache.clear()
    chunk_cache[key] = entry
    return entry


def _ed_py_render_kinescope_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict):
    import numpy as np

    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    bar_w = ctx_obj["bar_w"]
    active_w = W - bar_w * 2
    fonts = ctx_obj["fonts"]
    cues = ctx_obj["cues"]
    cfg = ctx_obj["cfg"]
    cv2_mod = ctx_obj.get("cv2")
    cache = chunk_state.setdefault("kin_cache", {})

    f24 = int(math.floor(max(0.0, t) * 24.0))
    gate_dx = ((_editorial_style_hash01(f24 * 173 + 7) * 2.0 - 1.0) * 0.9 + math.sin(t * 5.2) * 0.5) * S
    gate_dy = ((_editorial_style_hash01(f24 * 257 + 19) * 2.0 - 1.0) * 0.9 + math.cos(t * 4.1) * 0.45) * S
    flicker = 1.0 + (_editorial_style_hash01(f24 * 389 + 41) * 2.0 - 1.0) * 0.022

    f_out = max(1.8, ctx_obj["fade_out_sec"]) if ctx_obj["fade_enabled"] else 0.0
    t_outro = max(0.0, ctx_obj["total_dur"] - f_out) if f_out > 0.05 else (ctx_obj["total_dur"] + 10.0)
    in_outro = (f_out > 0.05 and t >= t_outro)
    lyric_gate = (1.0 - _editorial_smoothstep(t_outro, t_outro + 0.25, t)) if in_outro else 1.0

    layer_im, _ = _ed_py_get_canvas(chunk_state, "kin_layer", W, H)

    # 1. Opening Broadcast Title Card
    intro_win = ctx_obj["intro_win"]
    if intro_win and intro_win["start"] <= t <= intro_win["end"]:
        sp = _ed_py_kinescope_title_sprite(cache, fonts, intro_win["title"], 0.175 * H, 0.60 * W, True, H, cv2_mod=cv2_mod)
        fi = _editorial_smoothstep(intro_win["start"], intro_win["start"] + 0.35, t)
        fo = 1.0 - _editorial_smoothstep(intro_win["end"] - 0.35, intro_win["end"], t)
        _ed_py_paste_rgba_pil(layer_im, sp["im"], W * 0.5 + gate_dx, H * 0.38 + gate_dy, alpha=fi * fo)

    # 2. CEA-608 Roll-Up Teleprompter Window (Y: 78.5%..95.5% with 24*S feathered mask)
    if lyric_gate > 0.005 and cues:
        win_top = int(round(H * 0.785))
        win_bot = int(round(H * 0.955))
        win_h = max(24, win_bot - win_top)
        roll_im, _ = _ed_py_get_canvas(chunk_state, "kin_roll", W, win_h)
        max_sub_w = 0.64 * W
        hold_y = H * 0.875 - win_top
        roll_dist = 0.056 * H
        roll_dur = 0.20
        drew_any = False

        for ci, cue in enumerate(cues):
            c_start = float(cue["start"])
            nxt = cues[ci + 1] if (ci + 1 < len(cues)) else None
            c_hold_end = float(nxt["start"]) if (nxt and (float(nxt["start"]) - float(cue["end"])) < 1.2) else float(cue["end"])
            if t < c_start - 0.02 or t > c_hold_end + roll_dur + 0.02:
                continue
            e_in = _editorial_smoothstep(0.0, 1.0, _ed_py_clamp((t - c_start) / roll_dur, 0.0, 1.0))
            e_out = _editorial_smoothstep(0.0, 1.0, _ed_py_clamp((t - c_hold_end) / roll_dur, 0.0, 1.0)) if t > c_hold_end else 0.0
            y_loc = hold_y + (1.0 - e_in) * roll_dist - e_out * roll_dist
            alpha = e_in * (1.0 - e_out) * lyric_gate
            if alpha <= 0.004:
                continue
            sp = _ed_py_kinescope_line_sprite(cache, fonts, str(cue.get("text") or ""), str(cue.get("mode") or ""), max_sub_w, H, cv2_mod=cv2_mod)
            _ed_py_paste_rgba_pil(roll_im, sp["im"], W * 0.5 + gate_dx, y_loc + gate_dy, alpha=alpha)
            drew_any = True

        if drew_any:
            r_arr = np.asarray(roll_im, dtype=np.float32)
            mask_y = ctx_obj["kinescope_roll_mask"]
            a_m = (r_arr[:, :, 3:4] * np.float32(1.0 / 255.0)) * mask_y
            dst_win = frame_f32[win_top:win_top + win_h]
            dst_win *= (np.float32(1.0) - a_m)
            dst_win += r_arr[:, :, :3] * a_m

    # 3. End Credits Roll + Closing Card
    if in_outro:
        u_out = _ed_py_clamp((t - t_outro) / max(0.1, f_out), 0.0, 1.0)
        sig_txt = ctx_obj["sig_text"]
        song_lbl = str(cfg.get("songTitle") or "").strip()
        credits = [
            "BROADCAST TELEVISION TRANSCRIPTION",
            f"FEATURE PRESENTATION — {song_lbl.upper()}" if song_lbl else "KINESCOPE ARCHIVE RECORDING",
            f"DIRECTED & PRESENTED BY {sig_txt.upper()}",
        ]
        if u_out < 0.62:
            roll_u = u_out / 0.62
            base_ry = _ed_py_lerp(0.92 * H, 0.18 * H, roll_u)
            roll_a = _editorial_smoothstep(0.0, 0.14, roll_u) * (1.0 - _editorial_smoothstep(0.78, 1.0, roll_u))
            for i_c, ln_txt in enumerate(credits):
                csp = _ed_py_kinescope_title_sprite(cache, fonts, ln_txt, 0.048 * H, 0.60 * W, False, H, cv2_mod=cv2_mod)
                _ed_py_paste_rgba_pil(layer_im, csp["im"], W * 0.5 + gate_dx, base_ry + i_c * (0.078 * H) + gate_dy, alpha=roll_a)
        else:
            card_u = (u_out - 0.62) / 0.38
            fin_sp = _ed_py_kinescope_title_sprite(cache, fonts, sig_txt, 0.14 * H, 0.60 * W, False, H, cv2_mod=cv2_mod)
            card_a = _editorial_smoothstep(0.0, 0.22, card_u) * (1.0 - _editorial_smoothstep(0.72, 1.0, card_u))
            _ed_py_paste_rgba_pil(layer_im, fin_sp["im"], W * 0.5 + gate_dx, H * 0.50 + gate_dy, alpha=card_a)

    _ed_py_composite_pil_onto_f32(frame_f32, layer_im, 1.0)

    if in_outro:
        u_out = _ed_py_clamp((t - t_outro) / max(0.1, f_out), 0.0, 1.0)
        end_blk = _editorial_smoothstep(0.80, 1.0, u_out)
        if end_blk > 0.003:
            frame_f32 *= np.float32(1.0 - end_blk)

    # 4. POST-COMPOSITE KINESCOPE OPTICAL PASS (over active 4:3 region)
    act = frame_f32[:, bar_w:W - bar_w, :]
    # 4a. Strict Monochrome Grayscale + Cathode Phosphor Halation (0.14 screen of 8*S blur)
    luma = act[:, :, 0] * np.float32(0.299) + act[:, :, 1] * np.float32(0.587) + act[:, :, 2] * np.float32(0.114)
    halo = _editorial_style_gaussian_blur_f32(luma, 8.0 * S, cv2_mod=cv2_mod) * np.float32(0.14 / 255.0)
    l01 = np.clip(luma * np.float32(1.0 / 255.0), 0.0, 1.0)
    l01 = 1.0 - (1.0 - l01) * (1.0 - np.clip(halo, 0.0, 1.0))

    # 4b. 24fps Monochrome Archival Grain (overlay @ α=0.11)
    grain_tile = ctx_obj["kinescope_grain_01"]
    gh_t, gw_t = grain_tile.shape
    gox = (f24 * 67) % gw_t
    goy = (f24 * 43) % gh_t
    g_full = np.tile(np.roll(np.roll(grain_tile, -goy, axis=0), -gox, axis=1), (H // gh_t + 2, active_w // gw_t + 2))[:H, :active_w]
    ov = np.where(l01 < 0.5, 2.0 * l01 * g_full, 1.0 - 2.0 * (1.0 - l01) * (1.0 - g_full))
    l01 = l01 * np.float32(0.89) + ov * np.float32(0.11)

    # 4c. CRT Scanlines + Occasional Vertical Silver Scratch + Flicker
    l01 *= ctx_obj["kinescope_scan_mult"]
    if _editorial_style_hash01(f24 * 521 + 9) > 0.76:
        sx = int(_editorial_style_hash01(f24 * 613 + 31) * max(1, active_w - 2))
        sw_s = max(1, int(round(1.1 * S)))
        l01[:, sx:min(active_w, sx + sw_s)] = l01[:, sx:min(active_w, sx + sw_s)] * np.float32(0.87) + np.float32(0.13 * 0.92)
    if abs(flicker - 1.0) > 0.003:
        if flicker > 1.0:
            wf = np.float32(flicker - 1.0)
            l01 = l01 * (np.float32(1.0) - wf) + wf
        else:
            l01 *= np.float32(flicker)

    gray_255 = np.clip(l01 * np.float32(255.0), 0.0, 255.0)
    act[:, :, 0] = gray_255
    act[:, :, 1] = gray_255
    act[:, :, 2] = gray_255

    # 5. Superellipse 4:3 CRT Bezel Vignette Matte + Intro Black Fade
    frame_f32 *= ctx_obj["kinescope_bezel_keep"]
    if ctx_obj["fade_enabled"] and ctx_obj["fade_in_sec"] > 0.05:
        eff_fi = min(0.45, ctx_obj["fade_in_sec"] * 0.35) if intro_win else min(1.3, ctx_obj["fade_in_sec"])
        if t < eff_fi:
            frame_f32 *= np.float32(_editorial_smoothstep(0.0, eff_fi, t))


# ============================================================================
# PYTHON MP4 EXPORT — MODE 10: 1980s RETRO-FUTURISTIC CHROME & VHS (`chrome80`)
# ============================================================================
_ED_PY_CHROME80_STOPS = (
    (0.000, (232, 251, 255)),
    (0.220, (124, 226, 255)),
    (0.460, (20, 56, 122)),
    (0.495, (7, 14, 40)),
    (0.515, (255, 255, 255)),
    (0.570, (255, 62, 157)),
    (0.740, (245, 158, 11)),
    (0.920, (255, 232, 56)),
    (1.000, (255, 248, 200)),
)


def _ed_py_sample_gradient_lut(stops: tuple, n_rows: int) -> "np.ndarray":
    import numpy as np

    u = np.linspace(0.0, 1.0, max(2, int(n_rows)), dtype=np.float32)
    lut = np.zeros((u.shape[0], 3), dtype=np.float32)
    for k in range(len(stops) - 1):
        p0, c0 = stops[k]
        p1, c1 = stops[k + 1]
        m = (u >= p0) & (u <= p1 if k == len(stops) - 2 else u < p1)
        if np.any(m):
            f = (u[m] - p0) / max(1e-5, p1 - p0)
            for ch_i in range(3):
                lut[m, ch_i] = c0[ch_i] * (1.0 - f) + c1[ch_i] * f
    return np.clip(lut, 0.0, 255.0).astype(np.uint8)


def _ed_py_chrome80_word_sprite(chunk_cache: dict, fonts: dict, raw_text: str, is_hero_slats: bool, is_rtl: bool, cap_h: float) -> dict:
    from PIL import Image, ImageDraw
    import numpy as np

    disp = str(raw_text or "").strip()
    if not is_rtl:
        disp = disp.upper()
    if not disp:
        disp = " "
    key = ("ch80_w_v2", disp, is_hero_slats, is_rtl, int(round(cap_h)))
    hit = chunk_cache.get(key)
    if hit is not None:
        return hit

    fs = max(14.0, float(cap_h) * (1.24 if is_rtl else 1.32))
    scale_x = 1.05 if is_rtl else 1.32
    shear = math.tan(math.radians(9.0 if is_rtl else 16.0))
    f_path = fonts["arabic_heavy"] if is_rtl else fonts["wide_heavy"]
    pil_f1 = _xp_get_pil_font(f_path, max(14, int(round(fs))))
    tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    base_w = max(12.0, _ed_py_measure_text(tmp_dr, disp, pil_f1, is_rtl))
    raw_w = base_w * scale_x
    pad_x = int(math.ceil(fs * 0.55))
    pad_y = int(math.ceil(fs * 0.45))
    cw = max(28, int(math.ceil(raw_w + pad_x * 2)))
    ch = max(28, int(math.ceil(fs * 1.48 + pad_y * 2)))

    # 2x Supersampling (SSAA) for razor-sharp sheared glyphs, bevel rims, and Venetian slats
    SS = 2
    cw2, ch2 = cw * SS, ch * SS
    fs2 = max(28, int(round(fs * SS)))
    pil_f2 = _xp_get_pil_font(f_path, fs2)
    inv_sx = 1.0 / scale_x
    cx2, cy2 = cw2 * 0.5, ch2 * 0.52
    # Scale bevel offsets proportionally to preview 720p reference so 1080p/4K rims match 1:1
    bevel_s = max(0.5, fs / 115.0)

    def _draw_transformed_text_2x(ox_1x: float, oy_1x: float, rgba_col: tuple[int, int, int, int], lw_1x: float = 0.0):
        ox2, oy2 = ox_1x * SS, oy_1x * SS
        sw2 = max(1, int(round(lw_1x * 0.5 * SS))) if lw_1x > 0.0 else 0
        src_im = Image.new("RGBA", (cw2, ch2), (0, 0, 0, 0))
        _ed_py_draw_text_aligned(
            ImageDraw.Draw(src_im), cx2, cy2, disp, pil_f2,
            fill=rgba_col if sw2 == 0 else (0, 0, 0, 0), is_rtl=is_rtl,
            stroke_width=sw2, stroke_fill=rgba_col if sw2 > 0 else None,
        )
        c_off = cx2 - inv_sx * (cx2 + ox2) - (shear * inv_sx) * (cy2 + oy2)
        f_off = -oy2
        return src_im.transform(
            (cw2, ch2), Image.Transform.AFFINE,
            (inv_sx, shear * inv_sx, c_off, 0.0, 1.0, f_off),
            resample=Image.Resampling.BICUBIC,
        )

    # Interior Chrome Face at 2x
    face_mask2 = _draw_transformed_text_2x(0.0, 0.0, (255, 255, 255, 255), lw_1x=0.0)
    f_arr2 = np.asarray(face_mask2, dtype=np.uint8).copy()
    top_y2 = max(0, int(round(cy2 - fs2 * 0.54)))
    bot_y2 = min(ch2 - 1, int(round(cy2 + fs2 * 0.50)))
    span_y2 = max(2, bot_y2 - top_y2 + 1)
    lut = _ed_py_sample_gradient_lut(_ED_PY_CHROME80_STOPS, span_y2)
    rows2 = np.clip(np.arange(ch2) - top_y2, 0, span_y2 - 1)
    f_arr2[:, :, :3] = lut[rows2][:, None, :]

    if is_hero_slats:
        slat_pitch2 = max(4 * SS, int(round(fs * 0.055)) * SS)
        slat_cut2 = max(2, int(round(slat_pitch2 * 0.34)))
        mid_y2 = int(round(ch2 * 0.50))
        for sy in range(top_y2, mid_y2, slat_pitch2):
            f_arr2[sy:min(mid_y2, sy + slat_cut2), :, 3] = (
                f_arr2[sy:min(mid_y2, sy + slat_cut2), :, 3].astype(np.float32) * 0.18
            ).astype(np.uint8)
    face_im2 = Image.fromarray(f_arr2, mode="RGBA")

    # Composite at 2x: 3D Black Extrude + Specular Cyan Bevel + Deep Purple Rim + Chrome Face
    out_im2 = Image.new("RGBA", (cw2, ch2), (0, 0, 0, 0))
    extrude_d = max(3, int(round(fs * 0.075)))
    step_d = max(1, extrude_d // 4)
    lw_ext = max(2.0, fs * 0.04)
    for d in range(extrude_d, 0, -step_d):
        out_im2.alpha_composite(_draw_transformed_text_2x(d * 0.85, d * 1.0, (7, 4, 18, 255), lw_1x=lw_ext))
        out_im2.alpha_composite(_draw_transformed_text_2x(d * 0.85, d * 1.0, (7, 4, 18, 255), lw_1x=0.0))
    out_im2.alpha_composite(_draw_transformed_text_2x(-1.4 * bevel_s, -1.6 * bevel_s, (207, 249, 255, 255), lw_1x=max(1.6, fs * 0.028)))
    out_im2.alpha_composite(_draw_transformed_text_2x(1.2 * bevel_s, 1.4 * bevel_s, (42, 8, 59, 255), lw_1x=max(1.8, fs * 0.032)))
    out_im2.alpha_composite(face_im2)

    out_im = out_im2.resize((cw, ch), Image.Resampling.LANCZOS)
    prem_1x = _ed_img_to_premult_f32(out_im)
    prem_2x = _ed_img_to_premult_f32(out_im2)
    entry = {
        "im": out_im,
        "im_2x": out_im2,
        "prem_f32": prem_1x,
        "prem_2x_f32": prem_2x,
        "w": cw,
        "h": ch,
        "raw_w": raw_w,
        "cap_h": cap_h,
        "fs": fs,
        "disp": disp,
    }
    with _ED_SHARED_SPRITE_LOCK:
        if len(chunk_cache) > 512:
            chunk_cache.clear()
        chunk_cache[key] = entry
    return entry


def _ed_py_chrome80_sig_sprite(chunk_cache: dict, fonts: dict, raw_text: str, cap_h: float, max_w: float) -> dict:
    from PIL import Image, ImageDraw
    import numpy as np

    is_rtl = _ed_py_has_arabic(raw_text)
    disp = str(raw_text or "").strip() or " "
    key = ("ch80_sig_v3", disp, int(round(cap_h)), int(round(max_w)))
    with _ED_SHARED_SPRITE_LOCK:
        hit = chunk_cache.get(key)
    if hit is not None:
        return hit

    fs = float(cap_h) * (1.35 if is_rtl else 1.55)
    f_path = fonts["aref_ruqaa"] if is_rtl else fonts["road_rage"]
    pil_f1 = _xp_get_pil_font(f_path, max(14, int(round(fs))))
    tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    tw = max(16.0, _ed_py_measure_text(tmp_dr, disp, pil_f1, is_rtl))
    if tw > max_w:
        sc = max_w / tw
        fs *= sc
        tw *= sc

    cw = max(36, int(math.ceil(tw + fs * 0.8)))
    ch = max(36, int(math.ceil(fs * 1.7)))

    # 2x Supersampling (SSAA) so -14° diagonal rotation & Ruq'ah calligraphy curves stay crystal-sharp
    SS = 2
    cw2, ch2 = cw * SS, ch * SS
    fs2 = max(28, int(round(fs * SS)))
    pil_f2 = _xp_get_pil_font(f_path, fs2)

    face_im2 = Image.new("RGBA", (cw2, ch2), (0, 0, 0, 0))
    _ed_py_draw_text_aligned(ImageDraw.Draw(face_im2), cw2 * 0.5, ch2 * 0.52, disp, pil_f2, fill=(255, 255, 255, 255), is_rtl=is_rtl)
    f_arr2 = np.asarray(face_im2, dtype=np.uint8).copy()

    # Exact Canvas2D createLinearGradient(0, ch*0.2, cw, ch*0.8) Euclidean vector projection
    yy, xx = np.mgrid[0:ch2, 0:cw2].astype(np.float32)
    dx_g = float(cw2)
    dy_g = float(ch2) * 0.6
    denom_g = max(1.0, dx_g * dx_g + dy_g * dy_g)
    diag_u = np.clip((xx * dx_g + (yy - float(ch2) * 0.2) * dy_g) / denom_g, 0.0, 1.0)
    sig_stops = (
        (0.00, (156, 243, 255)),
        (0.35, (255, 255, 255)),
        (0.58, (255, 71, 163)),
        (0.85, (255, 232, 56)),
        (1.00, (255, 246, 184)),
    )
    lut_s = _ed_py_sample_gradient_lut(sig_stops, 512)
    f_arr2[:, :, :3] = lut_s[np.clip((diag_u * 511.0).astype(np.int32), 0, 511)]

    out_im2 = Image.new("RGBA", (cw2, ch2), (0, 0, 0, 0))
    sw_s2 = max(2, int(round(max(3.0, fs * 0.055) * 0.5 * SS)))
    _ed_py_draw_text_aligned(
        ImageDraw.Draw(out_im2), cw2 * 0.5 + fs2 * 0.055, ch2 * 0.52 + fs2 * 0.065, disp, pil_f2,
        fill=(7, 3, 16, 255), is_rtl=is_rtl, stroke_width=sw_s2, stroke_fill=(7, 3, 16, 255),
    )
    out_im2.alpha_composite(Image.fromarray(f_arr2, mode="RGBA"))
    out_im = out_im2.resize((cw, ch), Image.Resampling.LANCZOS)

    # Pre-rotate -14° ONCE at 2x SSAA + precompute source-space X coordinate map `rot14_ux`
    # so per-frame wipe clip_frac_x=(0, wipe_u) executes in 0.03ms instead of rotating every frame!
    rot_deg_pil = 14.0  # -(-14.0) clockwise Canvas2D = +14.0 CCW in PIL
    im2_p = out_im2.convert("RGBa").rotate(rot_deg_pil, resample=Image.Resampling.BICUBIC, expand=True)
    rw1 = max(1, int(round(im2_p.width / SS)))
    rh1 = max(1, int(round(im2_p.height / SS)))
    rot14_im = im2_p.resize((rw1, rh1), Image.Resampling.LANCZOS).convert("RGBA")
    prem_rot14 = _ed_img_to_premult_f32(rot14_im)
    ry_grid, rx_grid = np.mgrid[0:rh1, 0:rw1].astype(np.float32)
    ang = math.radians(-14.0)
    ca_r, sa_r = np.float32(math.cos(ang)), np.float32(math.sin(ang))
    orig_x = np.float32(cw * 0.5) + (rx_grid - np.float32(rw1 * 0.5)) * ca_r + (ry_grid - np.float32(rh1 * 0.5)) * sa_r
    rot14_ux = np.ascontiguousarray((orig_x / np.float32(max(1.0, float(cw)))).astype(np.float32))

    entry = {
        "im": out_im,
        "im_2x": out_im2,
        "prem_rot14_f32": prem_rot14,
        "rot14_ux": rot14_ux,
        "rw": rw1,
        "rh": rh1,
        "w": cw,
        "h": ch,
        "tw": tw,
        "disp": disp,
    }
    with _ED_SHARED_SPRITE_LOCK:
        chunk_cache[key] = entry
    return entry


def _ed_py_build_chrome80_layout(W: int, H: int, cues: list[dict], fonts: dict) -> dict:
    from PIL import Image, ImageDraw

    tmp_dr = ImageDraw.Draw(Image.new("RGBA", (4, 4)))
    bar_w = int(round(W * 0.125))
    active_w = W - bar_w * 2
    max_safe_w = active_w * 0.88
    blocks = []

    def _est_raw_w(txt: str, is_rtl: bool, cap_h: float) -> float:
        disp = txt.strip() if is_rtl else txt.strip().upper()
        fs = max(14, int(round(cap_h * (1.24 if is_rtl else 1.32))))
        pf = _xp_get_pil_font(fonts["arabic_heavy"] if is_rtl else fonts["wide_heavy"], fs)
        return max(12.0, _ed_py_measure_text(tmp_dr, disp or " ", pf, is_rtl)) * (1.05 if is_rtl else 1.32)

    for ci, cue in enumerate(cues):
        raw_words = _ed_py_get_cue_words(cue)
        if not raw_words:
            continue
        trimmed = str(cue.get("text") or " ".join(str(w.get("text") or "") for w in raw_words)).strip()
        is_rtl = _ed_py_has_arabic(trimmed)
        wc = len(raw_words)

        k_mode = "lockup"
        if wc <= 2 or str(cue.get("mode") or "") == "interrupt":
            k_mode = "fly"
        elif wc >= 7:
            k_mode = "crawl"
        elif ci % 5 == 3:
            k_mode = "marquee"

        items = []
        if k_mode == "fly":
            cap_h = 0.145 * H
            for w_obj in raw_words:
                w_txt = str(w_obj.get("text") or "")
                rw = _est_raw_w(w_txt, is_rtl, cap_h)
                fit_sc = (max_safe_w / rw) if rw > max_safe_w else 1.0
                items.append({
                    "text": w_txt, "is_rtl": is_rtl, "is_hero": True,
                    "cap_h": cap_h * fit_sc,
                    "start": float(w_obj.get("start", cue["start"])),
                    "end": float(w_obj.get("end", cue["end"])),
                    "cx": W * 0.5, "cy": H * 0.5,
                })
        elif k_mode == "marquee":
            cap_h = 0.115 * H
            x_cur = 0.0
            sp_gap = cap_h * 0.42
            for w_obj in raw_words:
                w_txt = str(w_obj.get("text") or "")
                rw = _est_raw_w(w_txt, is_rtl, cap_h)
                items.append({
                    "text": w_txt, "is_rtl": is_rtl, "is_hero": True,
                    "cap_h": cap_h,
                    "start": float(w_obj.get("start", cue["start"])),
                    "end": float(w_obj.get("end", cue["end"])),
                    "cx": -(x_cur + rw * 0.5) if is_rtl else (x_cur + rw * 0.5),
                    "cy": H * 0.50, "raw_w": rw,
                })
                x_cur += rw + sp_gap
        elif k_mode == "crawl":
            sub_lines = _editorial_style_split_words_balanced(raw_words, min(4, max(3, int(math.ceil(wc / 2.5)))))
            for li_m, sl in enumerate(sub_lines):
                l_str = " ".join(str(w.get("text") or "") for w in sl)
                is_hero = (li_m == len(sub_lines) - 1)
                cap_h = (0.095 if is_hero else 0.068) * H
                rw = _est_raw_w(l_str, is_rtl, cap_h)
                if rw > max_safe_w:
                    cap_h *= (max_safe_w / rw)
                items.append({
                    "text": l_str, "is_rtl": is_rtl, "is_hero": is_hero,
                    "cap_h": cap_h,
                    "start": float(sl[0].get("start", cue["start"])),
                    "end": float(sl[-1].get("end", cue["end"])),
                    "line_idx": li_m, "total_lines": len(sub_lines),
                    "hero_word": str(sl[-1].get("text") or l_str),
                })
        else:
            sub_lines = _editorial_style_split_words_balanced(raw_words, 3 if wc >= 5 else 2)
            hero_li = len(sub_lines) - 1
            l_meas = []
            for li_m, sl in enumerate(sub_lines):
                l_str = " ".join(str(w.get("text") or "") for w in sl)
                c_h = (0.152 if li_m == hero_li else 0.066) * H
                rw = _est_raw_w(l_str, is_rtl, c_h)
                if rw > max_safe_w:
                    c_h *= (max_safe_w / rw)
                l_meas.append((l_str, c_h, li_m == hero_li, float(sl[0].get("start", cue["start"])), float(sl[-1].get("end", cue["end"]))))
            tot_h = sum(m[1] * 1.42 for m in l_meas)
            y_cur = H * 0.50 - tot_h * 0.5
            for l_str, c_h, is_h, s0, e1 in l_meas:
                items.append({
                    "text": l_str, "is_rtl": is_rtl, "is_hero": is_h,
                    "cap_h": c_h, "start": s0, "end": e1,
                    "cx": W * 0.5, "cy": y_cur + c_h * 0.71,
                })
                y_cur += c_h * 1.42

        blocks.append({
            "cue_idx": ci, "k_mode": k_mode, "is_rtl": is_rtl,
            "start": float(cue["start"]), "end": float(cue["end"]),
            "star_wipe_out": (ci % 4 == 3), "items": items,
        })
    return {"blocks": blocks, "bar_w": bar_w, "active_w": active_w}


def _ed_py_blend_chrome80_star_flare_f32(
    frame_f32: "np.ndarray",
    x: float,
    y: float,
    radius: float,
    alpha: float,
    S: float,
    bar_w: int = 0,
):
    """Fast vectorized W3C Canvas2D `screen` composite of `_edDrawChrome80StarFlare` (zero boolean mask indexing)."""
    import numpy as np

    if alpha <= 0.01 or radius <= 0.5:
        return
    H, W = frame_f32.shape[:2]
    x_min_clip = max(0, int(bar_w))
    x_max_clip = min(W, W - int(bar_w)) if bar_w > 0 else W

    rx = float(radius) * 2.6 * 2.8
    ry = max(2.0, float(radius) * 2.6 * 0.14)
    sp_reach = float(radius) * 0.95 * 0.70710678 + 3.0 * S

    x0 = max(x_min_clip, int(math.floor(x - max(rx, sp_reach) - 2)))
    x1 = min(x_max_clip, int(math.ceil(x + max(rx, sp_reach) + 3)))
    y0 = max(0, int(math.floor(y - max(ry, sp_reach) - 2)))
    y1 = min(H, int(math.ceil(y + max(ry, sp_reach) + 3)))
    if x1 <= x0 or y1 <= y0:
        return

    dx = np.arange(x0, x1, dtype=np.float32)[None, :] - np.float32(x)
    dy = np.arange(y0, y1, dtype=np.float32)[:, None] - np.float32(y)

    inv_rx = np.float32(1.0 / max(1e-3, rx))
    inv_ry = np.float32(1.0 / max(1e-3, ry))
    u = np.sqrt((dx * inv_rx) ** 2 + (dy * inv_ry) ** 2)

    a_f = np.float32(alpha)
    p0 = np.array([255.0, 255.0, 255.0], dtype=np.float32) * (a_f * np.float32(0.95))
    p1 = np.array([120.0, 242.0, 255.0], dtype=np.float32) * (a_f * np.float32(0.62))
    p2 = np.array([255.0, 62.0, 157.0], dtype=np.float32) * (a_f * np.float32(0.22))

    # Vectorized branchless 3-segment piecewise linear ramp
    w01 = np.clip(u * np.float32(4.0), np.float32(0.0), np.float32(1.0))[:, :, None]
    w12 = np.clip((u - np.float32(0.25)) * np.float32(2.5), np.float32(0.0), np.float32(1.0))[:, :, None]
    w23 = np.clip((u - np.float32(0.65)) * np.float32(1.0 / 0.35), np.float32(0.0), np.float32(1.0))[:, :, None]
    c_s = p0 * (np.float32(1.0) - w01) + p1 * (w01 - w12) + p2 * (w12 - w23)

    roi = frame_f32[y0:y1, x0:x1]
    roi += c_s * (np.float32(1.0) - roi * np.float32(1.0 / 255.0))

    half_len = np.float32(float(radius) * 0.95)
    half_lw = np.float32(max(1.2, 2.2 * float(S)) * 0.5)
    inv_sqrt2 = np.float32(0.70710678)
    along1 = (dx + dy) * inv_sqrt2
    perp1 = np.abs(dx - dy) * inv_sqrt2
    cov1 = np.clip(half_lw + np.float32(0.5) - perp1, 0.0, 1.0) * np.clip(half_len + np.float32(0.5) - np.abs(along1), 0.0, 1.0)
    along2 = (dx - dy) * inv_sqrt2
    perp2 = np.abs(dx + dy) * inv_sqrt2
    cov2 = np.clip(half_lw + np.float32(0.5) - perp2, 0.0, 1.0) * np.clip(half_len + np.float32(0.5) - np.abs(along2), 0.0, 1.0)

    sp_cov = np.maximum(cov1, cov2)
    sp_col = np.array([235.0, 252.0, 255.0], dtype=np.float32) * (a_f * np.float32(0.85))
    c_sp = sp_cov[:, :, None] * sp_col[None, None, :]
    roi += c_sp * (np.float32(1.0) - roi * np.float32(1.0 / 255.0))
    np.clip(roi, 0.0, 255.0, out=roi)


def _ed_py_draw_chrome80_star_flare(dr, x: float, y: float, radius: float, alpha: float, S: float):
    """Legacy PIL compatibility wrapper; primary Chrome80 pipeline uses `_ed_py_blend_chrome80_star_flare_f32`."""
    if alpha <= 0.015:
        return
    lw = max(1, int(round(2.2 * S)))
    col = (235, 252, 255, int(round(alpha * 215)))
    d_sp = radius * 0.67
    dr.line([(x - d_sp, y - d_sp), (x + d_sp, y + d_sp)], fill=col, width=lw)
    dr.line([(x - d_sp, y + d_sp), (x + d_sp, y - d_sp)], fill=col, width=lw)


def _ed_py_draw_chrome80_star_iris(dr, cx: float, cy: float, outer_r: float, rgba_fill: tuple[int, int, int, int]):
    if outer_r < 2.0:
        return
    pts = []
    inner_r = outer_r * 0.42
    for i in range(10):
        r = outer_r if (i % 2 == 0) else inner_r
        a = -math.pi * 0.5 + (i * math.pi) / 5.0
        pts.append((cx + math.cos(a) * r, cy + math.sin(a) * r))
    dr.polygon(pts, fill=rgba_fill)


def _ed_py_blend_star_iris_f32(dst_f32: "np.ndarray", cx: float, cy: float, outer_r: float, rgba_fill: tuple[int, int, int, int], bar_w: int = 0, cv2_mod=None):
    """Fast cv2.fillPoly star iris overlay directly onto `dst_f32` without a full-frame PIL canvas."""
    import numpy as np

    if outer_r < 2.0 or rgba_fill[3] <= 1:
        return
    H, W = dst_f32.shape[:2]
    x_lo = int(bar_w) if bar_w > 0 else 0
    x_hi = (W - int(bar_w)) if bar_w > 0 else W
    if x_hi <= x_lo:
        return
    pts = []
    inner_r = outer_r * 0.42
    for i in range(10):
        r = outer_r if (i % 2 == 0) else inner_r
        a = -math.pi * 0.5 + (i * math.pi) / 5.0
        pts.append((cx + math.cos(a) * r - x_lo, cy + math.sin(a) * r))
    af = np.float32(rgba_fill[3] / 255.0)
    col = np.array([rgba_fill[0], rgba_fill[1], rgba_fill[2]], dtype=np.float32)
    act = dst_f32[:, x_lo:x_hi]
    if cv2_mod is not None:
        mask = np.zeros((H, x_hi - x_lo), dtype=np.uint8)
        pts_i = np.array([[int(round(px * 16.0)), int(round(py * 16.0))] for (px, py) in pts], dtype=np.int32)
        cv2_mod.fillPoly(mask, [pts_i], 255, lineType=cv2_mod.LINE_AA, shift=4)
        ma = (mask.astype(np.float32) * np.float32(af / 255.0))[:, :, None]
        act[:] = act * (np.float32(1.0) - ma) + col * ma
    else:
        from PIL import Image, ImageDraw
        m_im = Image.new("L", (x_hi - x_lo, H), 0)
        ImageDraw.Draw(m_im).polygon(pts, fill=255)
        ma = (np.asarray(m_im, dtype=np.float32) * np.float32(af / 255.0))[:, :, None]
        act[:] = act * (np.float32(1.0) - ma) + col * ma


def _ed_cuda_render_chrome80_frame(
    bg_frame_f32: "np.ndarray",
    t: float,
    ctx_obj: dict,
    cuda_state: dict,
) -> "np.ndarray":
    """
    True PyTorch CUDA GPU Synthesizer for Mode 10 (`chrome80` — 80s Chrome & VHS Glow):
    Runs background, starfield, horizon glow, perspective floor grid, `F.interpolate` sprite scaling,
    pre-rotated diagonal signature wipes, anamorphic star flares, separable Gaussian blur + NTSC chroma
    bleed + VHS tracking tear + scanlines + static specks + uint8 cast 100% on `cuda:0`!
    """
    import numpy as np
    import torch
    import torch.nn.functional as F

    dev = cuda_state["device"]
    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    layout = ctx_obj["chrome80_layout"]
    bar_w, active_w = layout["bar_w"], layout["active_w"]
    fonts = ctx_obj["fonts"]
    has_media = ctx_obj["has_bg_media"]
    cv2_mod = ctx_obj.get("cv2")
    cache = ctx_obj["shared_sprite_cache"]

    with torch.no_grad():
        if cuda_state.get("static_bg_gpu") is not None and bg_frame_f32 is cuda_state.get("static_bg_ref"):
            frame_g = cuda_state["static_bg_gpu"].clone()
        else:
            frame_g = torch.from_numpy(bg_frame_f32).to(device=dev, dtype=torch.float32)

        hor_y = H * 0.54
        act_full = frame_g[:, bar_w:W - bar_w, :]
        star_col = cuda_state["star_col"]
        stars_meta = ctx_obj["chrome80_stars"]
        star_mul = 0.45 if has_media else 0.90
        for sx, sy, freq, i_s, sz in stars_meta:
            twk = (0.45 + 0.55 * math.sin(t * freq + i_s)) * star_mul
            if twk > 0.01:
                a_st = min(1.0, twk)
                st_sl = act_full[sy:min(H, sy + sz), sx:min(active_w, sx + sz)]
                st_sl.mul_(1.0 - a_st).add_(star_col, alpha=a_st)

        hy0, hy1 = ctx_obj["chrome80_hy0"], ctx_obj["chrome80_hy1"]
        if hy1 > hy0 and cuda_state.get("hor_keep_gpu") is not None:
            act_h = frame_g[hy0:hy1, bar_w:W - bar_w, :]
            act_h.mul_(cuda_state["hor_keep_gpu"]).add_(cuda_state["hor_prem_gpu"])

        # Sub-pixel anti-aliased Synthwave floor grid
        grid_a = 0.20 if has_media else 0.36
        floor_y0 = max(0, int(math.floor(hor_y)))
        floor_h_px = H - floor_y0
        if floor_h_px > 2 and cv2_mod is not None:
            scroll_ph = (t * 0.85) % 1.0
            floor_span = H - hor_y
            grid_mask = cuda_state.get("grid_mask_buf")
            if grid_mask is None or grid_mask.shape != (floor_h_px, active_w):
                grid_mask = np.zeros((floor_h_px, active_w), dtype=np.uint8)
                cuda_state["grid_mask_buf"] = grid_mask
            else:
                grid_mask.fill(0)
            glw = max(1, int(round(1.6 * S)))
            cx_loc = active_w * 0.5
            y_top_loc = int(round((hor_y - floor_y0) * 16.0))
            y_bot_loc = int(round((H - floor_y0) * 16.0))
            for k_g in range(-7, 8):
                x0_s = int(round((cx_loc + k_g * (active_w * 0.032)) * 16.0))
                x1_s = int(round((cx_loc + k_g * (active_w * 0.22)) * 16.0))
                cv2_mod.line(grid_mask, (x0_s, y_top_loc), (x1_s, y_bot_loc), 255, thickness=glw, lineType=cv2_mod.LINE_AA, shift=4)
            for r_g in range(8):
                ug = ((r_g + scroll_ph) / 8.0) ** 1.9
                yg_s = int(round((hor_y + ug * floor_span - floor_y0) * 16.0))
                cv2_mod.line(grid_mask, (0, yg_s), (active_w * 16, yg_s), 255, thickness=glw, lineType=cv2_mod.LINE_AA, shift=4)
            ga = torch.from_numpy(grid_mask).to(device=dev, dtype=torch.float32).unsqueeze(-1) * (grid_a / 255.0)
            fl_slice = frame_g[floor_y0:H, bar_w:W - bar_w, :]
            fl_slice.mul_(1.0 - ga).add_(cuda_state["grid_col"] * ga)

        def _get_sp_gpu(sp_dict: dict, key_arr: str) -> torch.Tensor:
            gk = f"_gpu_{key_arr}_{dev.index or 0}"
            gt = sp_dict.get(gk)
            if gt is None:
                with _ED_SHARED_SPRITE_LOCK:
                    gt = sp_dict.get(gk)
                    if gt is None:
                        # Store as NCHW (1, 4, H, W) for instant F.interpolate on CUDA!
                        arr = sp_dict[key_arr]
                        gt = torch.from_numpy(arr).to(device=dev, dtype=torch.float32).permute(2, 0, 1).unsqueeze(0).contiguous()
                        sp_dict[gk] = gt
            return gt

        def _paste_gpu(sp_nchw: torch.Tensor, cx: float, cy: float, dw: float, dh: float, alpha_v: float, ux_mask=None, wipe_hi: float = 1.0):
            if alpha_v <= 0.004:
                return
            _, _, sh, sw = sp_nchw.shape
            tw = max(1, int(round(dw)))
            th = max(1, int(round(dh)))
            if tw != sw or th != sh:
                scaled = F.interpolate(sp_nchw, size=(th, tw), mode="bilinear", align_corners=False)[0]
            else:
                scaled = sp_nchw[0]  # (4, th, tw)

            x_lo = bar_w if bar_w > 0 else 0
            x_hi = (W - bar_w) if bar_w > 0 else W
            x0 = int(round(cx - tw * 0.5))
            y0 = int(round(cy - th * 0.5))
            sx0 = max(0, x_lo - x0)
            sy0 = max(0, -y0)
            sx1 = min(tw, x_hi - x0)
            sy1 = min(th, H - y0)
            if sx1 <= sx0 or sy1 <= sy0:
                return
            dx0 = x0 + sx0
            dy0 = y0 + sy0
            sub = scaled[:, sy0:sy1, sx0:sx1].permute(1, 2, 0)  # (rh, rw, 4)
            roi = frame_g[dy0:dy0 + (sy1 - sy0), dx0:dx0 + (sx1 - sx0)]
            if ux_mask is not None and wipe_hi < 0.998:
                if wipe_hi <= 0.002:
                    return
                m_sub = (ux_mask[sy0:sy1, sx0:sx1] <= wipe_hi).to(dtype=torch.float32).unsqueeze(-1)
                eff_a = sub[:, :, 3:4] * (alpha_v * m_sub)
                roi.mul_(1.0 - eff_a).add_(sub[:, :, :3] * (alpha_v * m_sub))
            elif alpha_v >= 0.998:
                a_ch = sub[:, :, 3:4]
                roi.mul_(1.0 - a_ch).add_(sub[:, :, :3])
            else:
                a_ch = sub[:, :, 3:4] * alpha_v
                roi.mul_(1.0 - a_ch).add_(sub[:, :, :3] * alpha_v)

        def _iris_gpu(outer_r: float, rgba_fill: tuple[int, int, int, int]):
            if outer_r < 2.0 or rgba_fill[3] <= 1 or cv2_mod is None:
                return
            pts = []
            inner_r = outer_r * 0.42
            for i in range(10):
                r = outer_r if (i % 2 == 0) else inner_r
                a = -math.pi * 0.5 + (i * math.pi) / 5.0
                pts.append([int(round((W * 0.5 + math.cos(a) * r - bar_w) * 16.0)), int(round((H * 0.5 + math.sin(a) * r) * 16.0))])
            m_buf = np.zeros((H, active_w), dtype=np.uint8)
            cv2_mod.fillPoly(m_buf, [np.array(pts, dtype=np.int32)], 255, lineType=cv2_mod.LINE_AA, shift=4)
            ma = torch.from_numpy(m_buf).to(device=dev, dtype=torch.float32).unsqueeze(-1) * ((rgba_fill[3] / 255.0) / 255.0)
            col_t = torch.tensor([rgba_fill[0], rgba_fill[1], rgba_fill[2]], device=dev, dtype=torch.float32)
            act_s = frame_g[:, bar_w:W - bar_w, :]
            act_s.mul_(1.0 - ma).add_(col_t * ma)

        ar = _ed_py_sample_audio_reactive(t, ctx_obj)
        beat_tr = ar["pulse"] if ar["has_audio"] else 0.0
        f_out = max(1.2, ctx_obj["fade_out_sec"]) if ctx_obj["fade_enabled"] else 0.0
        t_outro = max(0.0, ctx_obj["total_dur"] - f_out) if f_out > 0.05 else (ctx_obj["total_dur"] + 10.0)
        in_outro = (f_out > 0.05 and t >= t_outro)
        lyric_gate = (1.0 - _editorial_smoothstep(t_outro, t_outro + 0.25, t)) if in_outro else 1.0
        pending_flares = []

        # 2. Opening Diagonal Brush Signature + Star Iris Wipe
        intro_win = ctx_obj["intro_win"]
        if intro_win and intro_win["start"] <= t <= intro_win["end"]:
            sp = _ed_py_chrome80_sig_sprite(cache, fonts, intro_win["title"], 0.22 * H, active_w * 0.76)
            u_in = _ed_py_clamp((t - intro_win["start"]) / 0.55, 0.0, 1.0)
            u_out = _ed_py_clamp((t - (intro_win["end"] - 0.34)) / 0.34, 0.0, 1.0)
            sig_a = 1.0 - _editorial_smoothstep(0.45, 1.0, u_out)
            ux_g = sp.get("_gpu_ux")
            if ux_g is None:
                ux_g = torch.from_numpy(sp["rot14_ux"]).to(device=dev, dtype=torch.float32)
                sp["_gpu_ux"] = ux_g
            _paste_gpu(
                _get_sp_gpu(sp, "prem_rot14_f32"), W * 0.5, H * 0.5, sp["rw"], sp["rh"],
                sig_a, ux_mask=ux_g, wipe_hi=_editorial_smoothstep(0.0, 1.0, u_in),
            )
            if u_in > 0.2 and u_out < 0.7:
                pending_flares.append((W * 0.5 + sp["tw"] * 0.28 * u_in, H * 0.5 - sp["tw"] * 0.08, 48.0 * S, (1.0 - u_out) * 0.85))
            if u_out > 0.05:
                _iris_gpu((u_out ** 1.8) * active_w * 0.9, (255, 232, 56, 56))

        # 3. High-Energy Chrome Kinetic Blocks
        flash_add = 0.0
        if lyric_gate > 0.005:
            for blk in layout["blocks"]:
                if t < blk["start"] - 0.02 or t > blk["end"] + 0.16:
                    continue
                u_bo = _ed_py_clamp((t - blk["end"]) / 0.16, 0.0, 1.0) if t > blk["end"] else 0.0
                blk_a = (1.0 - u_bo) * lyric_gate
                if blk_a <= 0.004:
                    continue
                km = blk["k_mode"]
                if km == "fly":
                    for it in blk["items"]:
                        if t < it["start"]:
                            continue
                        dur = max(0.18, it["end"] - it["start"])
                        u = _ed_py_clamp((t - it["start"]) / (dur + 0.12), 0.0, 1.0)
                        z_sc = 0.18 * (13.0 ** (u ** 1.35))
                        fl_a = _editorial_smoothstep(0.76, 0.95, u) * (1.0 - _editorial_smoothstep(0.95, 1.0, u))
                        sp_a = _editorial_smoothstep(0.0, 0.12, u) * (1.0 - _editorial_smoothstep(0.80, 1.0, u)) * blk_a
                        if u < 0.25:
                            beat_tr = max(beat_tr, 1.0 - u / 0.25)
                        if sp_a > 0.005:
                            sp = _ed_py_chrome80_word_sprite(cache, fonts, it["text"], True, it["is_rtl"], it["cap_h"])
                            sp_1x_g = _get_sp_gpu(sp, "prem_f32")
                            sp_hi_g = _get_sp_gpu(sp, "prem_2x_f32" if z_sc > 1.05 else "prem_f32")
                            for ec in (2, 1):
                                esc = z_sc * (1.0 - ec * 0.16)
                                _paste_gpu(sp_1x_g, it["cx"], it["cy"], sp["w"] * esc, sp["h"] * esc, sp_a * 0.24)
                            dw, dh = sp["w"] * z_sc, sp["h"] * z_sc
                            _paste_gpu(sp_hi_g, it["cx"], it["cy"], dw, dh, sp_a)
                            pending_flares.append((it["cx"] + dw * 0.26, it["cy"] - dh * 0.18, 54.0 * S * min(1.5, z_sc), sp_a * 0.85))
                        if fl_a > 0.01:
                            flash_add = max(flash_add, fl_a * 0.34)
                elif km == "marquee":
                    focus_x = blk["items"][0]["cx"]
                    for i_m, it in enumerate(blk["items"]):
                        if t >= it["start"]:
                            nx = blk["items"][i_m + 1] if (i_m + 1 < len(blk["items"])) else None
                            if nx and t < nx["start"]:
                                focus_x = _ed_py_lerp(it["cx"], nx["cx"], _ed_py_clamp((t - it["start"]) / max(0.04, nx["start"] - it["start"]), 0.0, 1.0))
                            else:
                                focus_x = it["cx"]
                    for it in blk["items"]:
                        if t < it["start"] - 0.18:
                            continue
                        sp = _ed_py_chrome80_word_sprite(cache, fonts, it["text"], True, it["is_rtl"], it["cap_h"])
                        wx = W * 0.5 + (it["cx"] - focus_x)
                        if wx < bar_w - sp["w"] or wx > bar_w + active_w + sp["w"]:
                            continue
                        u_pop = _ed_py_clamp((t - it["start"]) / 0.12, 0.0, 1.0)
                        if 0.0 < u_pop < 0.5:
                            beat_tr = max(beat_tr, 1.0 - u_pop * 2.0)
                        _paste_gpu(_get_sp_gpu(sp, "prem_f32"), wx, it["cy"], sp["w"], sp["h"], blk_a)
                        if abs(wx - W * 0.5) < sp["w"] * 0.6:
                            pending_flares.append((wx + sp["raw_w"] * 0.32, it["cy"] - sp["cap_h"] * 0.35, 42.0 * S, blk_a * 0.75))
                elif km == "crawl":
                    u_cr = _ed_py_clamp((t - blk["start"]) / max(0.25, blk["end"] - blk["start"]), 0.0, 1.0)
                    hero_it = blk["items"][-1]
                    g_sp = _ed_py_chrome80_word_sprite(cache, fonts, hero_it["hero_word"], True, blk["is_rtl"], 0.22 * H)
                    g_pulse = 1.0 + 0.08 * math.sin(t * 9.0) + 0.06 * beat_tr
                    _paste_gpu(_get_sp_gpu(g_sp, "prem_f32"), W * 0.5, H * 0.50, g_sp["w"] * g_pulse, g_sp["h"] * g_pulse, 0.15 * blk_a)
                    step_y = 0.118 * H
                    base_cy = _ed_py_lerp(0.76 * H, 0.30 * H, u_cr)
                    for it in blk["items"]:
                        if t < it["start"] - 0.15:
                            continue
                        sp = _ed_py_chrome80_word_sprite(cache, fonts, it["text"], it["is_hero"], it["is_rtl"], it["cap_h"])
                        ly = base_cy + it["line_idx"] * step_y
                        ef = _editorial_smoothstep(0.10 * H, 0.24 * H, ly) * (1.0 - _editorial_smoothstep(0.78 * H, 0.92 * H, ly))
                        _paste_gpu(_get_sp_gpu(sp, "prem_f32"), W * 0.5, ly, sp["w"], sp["h"], blk_a * ef)
                else:
                    for it in blk["items"]:
                        if t < it["start"] - 0.03:
                            continue
                        u_in = _ed_py_clamp((t - it["start"]) / 0.14, 0.0, 1.0)
                        e_in = _ed_py_cubic_bezier(0.16, 1.0, 0.30, 1.0, u_in)
                        if u_in < 0.45:
                            beat_tr = max(beat_tr, 1.0 - u_in / 0.45)
                        sp = _ed_py_chrome80_word_sprite(cache, fonts, it["text"], it["is_hero"], it["is_rtl"], it["cap_h"])
                        sc = (0.74 + 0.26 * e_in) if it["is_hero"] else (0.90 + 0.10 * e_in)
                        _paste_gpu(_get_sp_gpu(sp, "prem_f32"), it["cx"], it["cy"], sp["w"] * sc, sp["h"] * sc, blk_a * _editorial_smoothstep(0.0, 0.3, u_in))
                        if it["is_hero"] and u_in > 0.15:
                            pending_flares.append((
                                it["cx"] + sp["raw_w"] * 0.36, it["cy"] - sp["cap_h"] * 0.38,
                                52.0 * S, blk_a * 0.82 * (0.65 + 0.35 * math.sin(t * 7.0)),
                            ))
                if blk["star_wipe_out"] and u_bo > 0.02:
                    _iris_gpu(u_bo * active_w * 0.85, (0, 240, 255, 51))

        # 4. Closing Diagonal Brush Signature
        if in_outro:
            u_out = _ed_py_clamp((t - t_outro) / max(0.1, f_out), 0.0, 1.0)
            sp = _ed_py_chrome80_sig_sprite(cache, fonts, ctx_obj["sig_text"], 0.22 * H, active_w * 0.76)
            u_wipe = _ed_py_clamp(u_out / 0.34, 0.0, 1.0)
            sig_out = 1.0 - _editorial_smoothstep(0.74, 0.98, u_out)
            ux_g = sp.get("_gpu_ux")
            if ux_g is None:
                ux_g = torch.from_numpy(sp["rot14_ux"]).to(device=dev, dtype=torch.float32)
                sp["_gpu_ux"] = ux_g
            _paste_gpu(
                _get_sp_gpu(sp, "prem_rot14_f32"), W * 0.5, H * 0.5, sp["rw"], sp["rh"],
                sig_out, ux_mask=ux_g, wipe_hi=_editorial_smoothstep(0.0, 1.0, u_wipe),
            )
            pending_flares.append((W * 0.5 + sp["tw"] * 0.25, H * 0.5 - sp["tw"] * 0.08, 52.0 * S, sig_out * 0.85))

        # Screen-blend Anamorphic Radial Star Flares on GPU
        x_min_clip = max(0, bar_w)
        x_max_clip = min(W, W - bar_w) if bar_w > 0 else W
        for fx, fy, frad, falpha in pending_flares:
            if falpha <= 0.01 or frad <= 0.5:
                continue
            rx = float(frad) * 2.6 * 2.8
            ry = max(2.0, float(frad) * 2.6 * 0.14)
            sp_reach = float(frad) * 0.95 * 0.70710678 + 3.0 * S
            x0 = max(x_min_clip, int(math.floor(fx - max(rx, sp_reach) - 2)))
            x1 = min(x_max_clip, int(math.ceil(fx + max(rx, sp_reach) + 3)))
            y0 = max(0, int(math.floor(fy - max(ry, sp_reach) - 2)))
            y1 = min(H, int(math.ceil(fy + max(ry, sp_reach) + 3)))
            if x1 <= x0 or y1 <= y0:
                continue
            dx_t = cuda_state["x_coords"][x0:x1].unsqueeze(0) - float(fx)
            dy_t = cuda_state["y_coords"][y0:y1].unsqueeze(1) - float(fy)
            u_t = torch.sqrt((dx_t / max(1e-3, rx)) ** 2 + (dy_t / max(1e-3, ry)) ** 2)
            w01 = torch.clamp(u_t * 4.0, 0.0, 1.0).unsqueeze(-1)
            w12 = torch.clamp((u_t - 0.25) * 2.5, 0.0, 1.0).unsqueeze(-1)
            w23 = torch.clamp((u_t - 0.65) * (1.0 / 0.35), 0.0, 1.0).unsqueeze(-1)
            c_s = (
                cuda_state["fl_p0"] * (falpha * (1.0 - w01))
                + cuda_state["fl_p1"] * (falpha * (w01 - w12))
                + cuda_state["fl_p2"] * (falpha * (w12 - w23))
            )
            roi = frame_g[y0:y1, x0:x1]
            roi.add_(c_s * (1.0 - roi * (1.0 / 255.0)))
            half_len = float(frad) * 0.95
            half_lw = max(1.2, 2.2 * float(S)) * 0.5
            along1 = (dx_t + dy_t) * 0.70710678
            perp1 = torch.abs(dx_t - dy_t) * 0.70710678
            cov1 = torch.clamp(half_lw + 0.5 - perp1, 0.0, 1.0) * torch.clamp(half_len + 0.5 - torch.abs(along1), 0.0, 1.0)
            along2 = (dx_t - dy_t) * 0.70710678
            perp2 = torch.abs(dx_t + dy_t) * 0.70710678
            cov2 = torch.clamp(half_lw + 0.5 - perp2, 0.0, 1.0) * torch.clamp(half_len + 0.5 - torch.abs(along2), 0.0, 1.0)
            sp_cov = torch.maximum(cov1, cov2).unsqueeze(-1)
            c_sp = sp_cov * (cuda_state["fl_sp"] * falpha)
            roi.add_(c_sp * (1.0 - roi * (1.0 / 255.0)))
            roi.clamp_(0.0, 255.0)

        if flash_add > 0.005:
            act_fl = frame_g[:, bar_w:W - bar_w, :]
            act_fl.mul_(1.0 - flash_add).add_(cuda_state["flash_col"] * flash_add)

        if in_outro:
            u_out = _ed_py_clamp((t - t_outro) / max(0.1, f_out), 0.0, 1.0)
            end_blk = _editorial_smoothstep(0.76, 1.0, u_out)
            if end_blk > 0.003:
                frame_g[:, bar_w:W - bar_w, :].mul_(1.0 - end_blk)

        # 5. GLOBAL VHS ANALOG PASS on CUDA: Separable Gaussian Blur + NTSC Chroma Bleed + Tracking Tear + Scanlines + Specks
        act = frame_g[:, bar_w:W - bar_w, :]
        act_snap = act.clone()
        rgb_shift = max(1, int(round((3.2 + beat_tr * 3.8) * S)))
        bleed_a = 0.20 + beat_tr * 0.12
        # Fast GPU separable Gaussian blur
        k_1d = cuda_state["blur_k1d"]
        pad_r = k_1d.shape[-1] // 2
        t_nchw = act_snap.permute(2, 0, 1).unsqueeze(0)
        t_bh = F.conv2d(F.pad(t_nchw, (pad_r, pad_r, 0, 0), mode="replicate"), cuda_state["blur_kx"], groups=3)
        bl_snap = F.conv2d(F.pad(t_bh, (0, 0, pad_r, pad_r), mode="replicate"), cuda_state["blur_ky"], groups=3)[0].permute(1, 2, 0)

        if rgb_shift < active_w:
            act[:, :-rgb_shift, 0].add_(bl_snap[:, rgb_shift:, 0], alpha=bleed_a * 1.15)
            act[:, :-rgb_shift, 1].add_(bl_snap[:, rgb_shift:, 1], alpha=bleed_a * 0.82)
            act[:, :-rgb_shift, 2].add_(bl_snap[:, rgb_shift:, 2], alpha=bleed_a * 0.82)
            act[:, rgb_shift:, 0].add_(bl_snap[:, :-rgb_shift, 0], alpha=bleed_a * 0.82)
            act[:, rgb_shift:, 1].add_(bl_snap[:, :-rgb_shift, 1], alpha=bleed_a * 1.05)
            act[:, rgb_shift:, 2].add_(bl_snap[:, :-rgb_shift, 2], alpha=bleed_a * 1.15)
            act.clamp_(0.0, 255.0)

        f30 = int(math.floor(max(0.0, t) * 30.0))
        track_y = int(round(((t * 145.0 * S) % (H * 1.3)) - H * 0.15))
        if 0 <= track_y < H:
            band_h = max(4, int(round(14.0 * S)))
            by1 = min(H, track_y + band_h)
            tear_dx = int(round((_editorial_style_hash01(f30 * 197 + 13) * 2.0 - 1.0) * 10.0 * S))
            if tear_dx != 0:
                act[track_y:by1] = torch.roll(act_snap[track_y:by1], shifts=tear_dx, dims=1)
            lh = max(1, int(round(2.0 * S)))
            act[track_y:min(H, track_y + lh)].mul_(0.92).add_(20.4).clamp_(0.0, 255.0)

        act.mul_(cuda_state["scan_mult_gpu"])
        sh_sp = max(1, int(round(1.4 * S)))
        speck_col = cuda_state["speck_col"]
        for s_i in range(18):
            sx = int(_editorial_style_hash01(f30 * 409 + s_i * 67 + 5) * max(1, active_w - 4))
            sy = int(_editorial_style_hash01(f30 * 409 + s_i * 67 + 29) * max(1, H - 2))
            sw_sp = max(2, int(round((4.0 + _editorial_style_hash01(f30 * 409 + s_i * 67 + 53) * 22.0) * S)))
            sl_sp = act[sy:min(H, sy + sh_sp), sx:min(active_w, sx + sw_sp)]
            sl_sp.mul_(0.86).add_(speck_col)

        if ctx_obj["fade_enabled"] and ctx_obj["fade_in_sec"] > 0.05:
            eff_fi = min(0.42, ctx_obj["fade_in_sec"] * 0.32) if intro_win else min(1.2, ctx_obj["fade_in_sec"])
            if t < eff_fi:
                act.mul_(_editorial_smoothstep(0.0, eff_fi, t))

        if bar_w > 0:
            frame_g[:, :bar_w, :].zero_()
            frame_g[:, W - bar_w:, :].zero_()

        return frame_g.add_(0.5).clamp_(0.0, 255.0).to(dtype=torch.uint8).cpu().numpy()


def _ed_py_render_chrome80_frame(frame_f32: "np.ndarray", t: float, ctx_obj: dict, chunk_state: dict):
    import numpy as np

    W, H, S = ctx_obj["W"], ctx_obj["H"], ctx_obj["S"]
    layout = ctx_obj["chrome80_layout"]
    bar_w, active_w = layout["bar_w"], layout["active_w"]
    fonts = ctx_obj["fonts"]
    has_media = ctx_obj["has_bg_media"]
    cv2_mod = ctx_obj.get("cv2")
    cache = ctx_obj.get("shared_sprite_cache")
    if cache is None:
        cache = chunk_state.setdefault("ch80_cache", {})

    # 1. Cosmic Synthwave Starfield + Precomputed 4-Stop Horizon Neon Glow + Anti-Aliased Perspective Floor Grid
    hor_y = H * 0.54
    act_full = frame_f32[:, bar_w:W - bar_w, :]
    star_mul = 0.45 if has_media else 0.90
    star_rgb = np.array([215.0, 248.0, 255.0], dtype=np.float32)
    for sx, sy, freq, i_s, sz in ctx_obj["chrome80_stars"]:
        twk = (0.45 + 0.55 * math.sin(t * freq + i_s)) * star_mul
        if twk > 0.01:
            st_sl = act_full[sy:min(H, sy + sz), sx:min(active_w, sx + sz)]
            a_st = np.float32(min(1.0, twk))
            st_sl[:] = st_sl * (np.float32(1.0) - a_st) + star_rgb * a_st

    hy0, hy1 = ctx_obj["chrome80_hy0"], ctx_obj["chrome80_hy1"]
    if hy1 > hy0 and ctx_obj.get("chrome80_hor_keep") is not None:
        act_h = frame_f32[hy0:hy1, bar_w:W - bar_w, :]
        act_h *= ctx_obj["chrome80_hor_keep"]
        act_h += ctx_obj["chrome80_hor_prem"]

    grid_a = 0.20 if has_media else 0.36
    floor_y0 = max(0, int(math.floor(hor_y)))
    floor_h_px = H - floor_y0
    if floor_h_px > 2:
        scroll_ph = (t * 0.85) % 1.0
        floor_span = H - hor_y
        if cv2_mod is not None:
            grid_mask = chunk_state.get("ch80_grid_mask")
            if grid_mask is None or grid_mask.shape != (floor_h_px, active_w):
                grid_mask = np.zeros((floor_h_px, active_w), dtype=np.uint8)
                chunk_state["ch80_grid_mask"] = grid_mask
            else:
                grid_mask.fill(0)
            glw = max(1, int(round(1.6 * S)))
            cx_loc = active_w * 0.5
            y_top_loc = int(round((hor_y - floor_y0) * 16.0))
            y_bot_loc = int(round((H - floor_y0) * 16.0))
            for k_g in range(-7, 8):
                x0_s = int(round((cx_loc + k_g * (active_w * 0.032)) * 16.0))
                x1_s = int(round((cx_loc + k_g * (active_w * 0.22)) * 16.0))
                cv2_mod.line(grid_mask, (x0_s, y_top_loc), (x1_s, y_bot_loc), 255, thickness=glw, lineType=cv2_mod.LINE_AA, shift=4)
            for r_g in range(8):
                ug = ((r_g + scroll_ph) / 8.0) ** 1.9
                yg_s = int(round((hor_y + ug * floor_span - floor_y0) * 16.0))
                cv2_mod.line(grid_mask, (0, yg_s), (active_w * 16, yg_s), 255, thickness=glw, lineType=cv2_mod.LINE_AA, shift=4)
            ga = (grid_mask.astype(np.float32) * np.float32(grid_a / 255.0))[:, :, None]
            fl_slice = frame_f32[floor_y0:H, bar_w:W - bar_w, :]
            fl_slice[:] = fl_slice * (np.float32(1.0) - ga) + np.array([255.0, 42.0, 145.0], dtype=np.float32) * ga
        else:
            bg_im, bdr = _ed_py_get_canvas(chunk_state, "ch80_bg", W, H)
            grid_col = (255, 42, 145, int(round(grid_a * 255)))
            glw = max(1, int(round(1.6 * S)))
            cx_a = bar_w + active_w * 0.5
            for k_g in range(-7, 8):
                bdr.line([(cx_a + k_g * (active_w * 0.032), hor_y), (cx_a + k_g * (active_w * 0.22), H)], fill=grid_col, width=glw)
            for r_g in range(8):
                ug = ((r_g + scroll_ph) / 8.0) ** 1.9
                yg = hor_y + ug * floor_span
                bdr.line([(bar_w, yg), (bar_w + active_w, yg)], fill=grid_col, width=glw)
            _ed_py_composite_pil_onto_f32(frame_f32, bg_im, 1.0)

    ar = _ed_py_sample_audio_reactive(t, ctx_obj)
    beat_tr = ar["pulse"] if ar["has_audio"] else 0.0

    f_out = max(1.2, ctx_obj["fade_out_sec"]) if ctx_obj["fade_enabled"] else 0.0
    t_outro = max(0.0, ctx_obj["total_dur"] - f_out) if f_out > 0.05 else (ctx_obj["total_dur"] + 10.0)
    in_outro = (f_out > 0.05 and t >= t_outro)
    lyric_gate = (1.0 - _editorial_smoothstep(t_outro, t_outro + 0.25, t)) if in_outro else 1.0
    pending_flares = []

    def _paste_rot_sig(sp_sig: dict, alpha_s: float, wipe_hi: float):
        if alpha_s <= 0.004 or wipe_hi <= 0.002:
            return
        prem = sp_sig["prem_rot14_f32"]
        if wipe_hi < 0.998:
            m = (sp_sig["rot14_ux"] <= np.float32(wipe_hi)).astype(np.float32)[:, :, None]
            prem = prem * m
        _ed_py_paste_premult_roi_f32(frame_f32, prem, W * 0.5, H * 0.5, sp_sig["rw"], sp_sig["rh"], alpha=alpha_s, bar_w=bar_w, cv2_mod=cv2_mod)

    # 2. Opening Diagonal Brush Signature + Star Iris Wipe (Direct ROI Composite — ZERO Full-Frame PIL Canvas!)
    intro_win = ctx_obj["intro_win"]
    if intro_win and intro_win["start"] <= t <= intro_win["end"]:
        sp = _ed_py_chrome80_sig_sprite(cache, fonts, intro_win["title"], 0.22 * H, active_w * 0.76)
        u_in = _ed_py_clamp((t - intro_win["start"]) / 0.55, 0.0, 1.0)
        u_out = _ed_py_clamp((t - (intro_win["end"] - 0.34)) / 0.34, 0.0, 1.0)
        sig_a = 1.0 - _editorial_smoothstep(0.45, 1.0, u_out)
        _paste_rot_sig(sp, sig_a, _editorial_smoothstep(0.0, 1.0, u_in))
        if u_in > 0.2 and u_out < 0.7:
            pending_flares.append((W * 0.5 + sp["tw"] * 0.28 * u_in, H * 0.5 - sp["tw"] * 0.08, 48.0 * S, (1.0 - u_out) * 0.85))
        if u_out > 0.05:
            _ed_py_blend_star_iris_f32(frame_f32, W * 0.5, H * 0.5, (u_out ** 1.8) * active_w * 0.9, (255, 232, 56, 56), bar_w=bar_w, cv2_mod=cv2_mod)

    # 3. High-Energy Chrome Kinetic Blocks (Direct ROI Premultiplied Composite!)
    flash_add = 0.0
    if lyric_gate > 0.005:
        for blk in layout["blocks"]:
            if t < blk["start"] - 0.02 or t > blk["end"] + 0.16:
                continue
            u_bo = _ed_py_clamp((t - blk["end"]) / 0.16, 0.0, 1.0) if t > blk["end"] else 0.0
            blk_a = (1.0 - u_bo) * lyric_gate
            if blk_a <= 0.004:
                continue

            km = blk["k_mode"]
            if km == "fly":
                for it in blk["items"]:
                    if t < it["start"]:
                        continue
                    dur = max(0.18, it["end"] - it["start"])
                    u = _ed_py_clamp((t - it["start"]) / (dur + 0.12), 0.0, 1.0)
                    z_sc = 0.18 * (13.0 ** (u ** 1.35))
                    fl_a = _editorial_smoothstep(0.76, 0.95, u) * (1.0 - _editorial_smoothstep(0.95, 1.0, u))
                    sp_a = _editorial_smoothstep(0.0, 0.12, u) * (1.0 - _editorial_smoothstep(0.80, 1.0, u)) * blk_a
                    if u < 0.25:
                        beat_tr = max(beat_tr, 1.0 - u / 0.25)
                    if sp_a > 0.005:
                        sp = _ed_py_chrome80_word_sprite(cache, fonts, it["text"], True, it["is_rtl"], it["cap_h"])
                        src_hi = sp["prem_2x_f32"] if z_sc > 1.05 else sp["prem_f32"]
                        for ec in (2, 1):
                            esc = z_sc * (1.0 - ec * 0.16)
                            _ed_py_paste_premult_roi_f32(frame_f32, sp["prem_f32"], it["cx"], it["cy"], sp["w"] * esc, sp["h"] * esc, alpha=sp_a * 0.24, bar_w=bar_w, cv2_mod=cv2_mod)
                        dw, dh = sp["w"] * z_sc, sp["h"] * z_sc
                        _ed_py_paste_premult_roi_f32(frame_f32, src_hi, it["cx"], it["cy"], dw, dh, alpha=sp_a, bar_w=bar_w, cv2_mod=cv2_mod)
                        pending_flares.append((it["cx"] + dw * 0.26, it["cy"] - dh * 0.18, 54.0 * S * min(1.5, z_sc), sp_a * 0.85))
                    if fl_a > 0.01:
                        flash_add = max(flash_add, fl_a * 0.34)
            elif km == "marquee":
                focus_x = blk["items"][0]["cx"]
                for i_m, it in enumerate(blk["items"]):
                    if t >= it["start"]:
                        nx = blk["items"][i_m + 1] if (i_m + 1 < len(blk["items"])) else None
                        if nx and t < nx["start"]:
                            focus_x = _ed_py_lerp(it["cx"], nx["cx"], _ed_py_clamp((t - it["start"]) / max(0.04, nx["start"] - it["start"]), 0.0, 1.0))
                        else:
                            focus_x = it["cx"]
                for it in blk["items"]:
                    if t < it["start"] - 0.18:
                        continue
                    sp = _ed_py_chrome80_word_sprite(cache, fonts, it["text"], True, it["is_rtl"], it["cap_h"])
                    wx = W * 0.5 + (it["cx"] - focus_x)
                    if wx < bar_w - sp["w"] or wx > bar_w + active_w + sp["w"]:
                        continue
                    u_pop = _ed_py_clamp((t - it["start"]) / 0.12, 0.0, 1.0)
                    if 0.0 < u_pop < 0.5:
                        beat_tr = max(beat_tr, 1.0 - u_pop * 2.0)
                    _ed_py_paste_premult_roi_f32(frame_f32, sp["prem_f32"], wx, it["cy"], sp["w"], sp["h"], alpha=blk_a, bar_w=bar_w, cv2_mod=cv2_mod)
                    if abs(wx - W * 0.5) < sp["w"] * 0.6:
                        pending_flares.append((wx + sp["raw_w"] * 0.32, it["cy"] - sp["cap_h"] * 0.35, 42.0 * S, blk_a * 0.75))
            elif km == "crawl":
                u_cr = _ed_py_clamp((t - blk["start"]) / max(0.25, blk["end"] - blk["start"]), 0.0, 1.0)
                hero_it = blk["items"][-1]
                g_sp = _ed_py_chrome80_word_sprite(cache, fonts, hero_it["hero_word"], True, blk["is_rtl"], 0.22 * H)
                g_pulse = 1.0 + 0.08 * math.sin(t * 9.0) + 0.06 * beat_tr
                _ed_py_paste_premult_roi_f32(frame_f32, g_sp["prem_f32"], W * 0.5, H * 0.50, g_sp["w"] * g_pulse, g_sp["h"] * g_pulse, alpha=0.15 * blk_a, bar_w=bar_w, cv2_mod=cv2_mod)
                step_y = 0.118 * H
                base_cy = _ed_py_lerp(0.76 * H, 0.30 * H, u_cr)
                for it in blk["items"]:
                    if t < it["start"] - 0.15:
                        continue
                    sp = _ed_py_chrome80_word_sprite(cache, fonts, it["text"], it["is_hero"], it["is_rtl"], it["cap_h"])
                    ly = base_cy + it["line_idx"] * step_y
                    ef = _editorial_smoothstep(0.10 * H, 0.24 * H, ly) * (1.0 - _editorial_smoothstep(0.78 * H, 0.92 * H, ly))
                    _ed_py_paste_premult_roi_f32(frame_f32, sp["prem_f32"], W * 0.5, ly, sp["w"], sp["h"], alpha=blk_a * ef, bar_w=bar_w, cv2_mod=cv2_mod)
            else:
                for it in blk["items"]:
                    if t < it["start"] - 0.03:
                        continue
                    u_in = _ed_py_clamp((t - it["start"]) / 0.14, 0.0, 1.0)
                    e_in = _ed_py_cubic_bezier(0.16, 1.0, 0.30, 1.0, u_in)
                    if u_in < 0.45:
                        beat_tr = max(beat_tr, 1.0 - u_in / 0.45)
                    sp = _ed_py_chrome80_word_sprite(cache, fonts, it["text"], it["is_hero"], it["is_rtl"], it["cap_h"])
                    sc = (0.74 + 0.26 * e_in) if it["is_hero"] else (0.90 + 0.10 * e_in)
                    _ed_py_paste_premult_roi_f32(frame_f32, sp["prem_f32"], it["cx"], it["cy"], sp["w"] * sc, sp["h"] * sc, alpha=blk_a * _editorial_smoothstep(0.0, 0.3, u_in), bar_w=bar_w, cv2_mod=cv2_mod)
                    if it["is_hero"] and u_in > 0.15:
                        pending_flares.append((
                            it["cx"] + sp["raw_w"] * 0.36, it["cy"] - sp["cap_h"] * 0.38,
                            52.0 * S, blk_a * 0.82 * (0.65 + 0.35 * math.sin(t * 7.0)),
                        ))
            if blk["star_wipe_out"] and u_bo > 0.02:
                _ed_py_blend_star_iris_f32(frame_f32, W * 0.5, H * 0.5, u_bo * active_w * 0.85, (0, 240, 255, 51), bar_w=bar_w, cv2_mod=cv2_mod)

    # 4. Closing Diagonal Brush Signature
    if in_outro:
        u_out = _ed_py_clamp((t - t_outro) / max(0.1, f_out), 0.0, 1.0)
        sp = _ed_py_chrome80_sig_sprite(cache, fonts, ctx_obj["sig_text"], 0.22 * H, active_w * 0.76)
        u_wipe = _ed_py_clamp(u_out / 0.34, 0.0, 1.0)
        sig_out = 1.0 - _editorial_smoothstep(0.74, 0.98, u_out)
        _paste_rot_sig(sp, sig_out, _editorial_smoothstep(0.0, 1.0, u_wipe))
        pending_flares.append((W * 0.5 + sp["tw"] * 0.25, H * 0.5 - sp["tw"] * 0.08, 52.0 * S, sig_out * 0.85))

    # Screen-blend all anamorphic radial star flares directly over the composited scene
    for fx, fy, frad, falpha in pending_flares:
        _ed_py_blend_chrome80_star_flare_f32(frame_f32, fx, fy, frad, falpha, S, bar_w=bar_w)

    if flash_add > 0.005:
        act_fl = frame_f32[:, bar_w:W - bar_w, :]
        wf = np.float32(flash_add)
        act_fl[:] = act_fl * (np.float32(1.0) - wf) + np.array([255.0, 244.0, 140.0], dtype=np.float32) * wf

    if in_outro:
        u_out = _ed_py_clamp((t - t_outro) / max(0.1, f_out), 0.0, 1.0)
        end_blk = _editorial_smoothstep(0.76, 1.0, u_out)
        if end_blk > 0.003:
            frame_f32[:, bar_w:W - bar_w, :] *= np.float32(1.0 - end_blk)

    # 5. GLOBAL VHS ANALOG PASS over Active 4:3 Viewport
    act = frame_f32[:, bar_w:W - bar_w, :]
    act_snap = act.copy()
    rgb_shift = max(1, int(round((3.2 + beat_tr * 3.8) * S)))
    bleed_a = np.float32(0.20 + beat_tr * 0.12)
    bl_snap = _editorial_style_gaussian_blur_f32(act_snap, 1.2 * S, cv2_mod=cv2_mod)
    if rgb_shift < active_w:
        act[:, :-rgb_shift, 0] += bl_snap[:, rgb_shift:, 0] * bleed_a * np.float32(1.15)
        act[:, :-rgb_shift, 1] += bl_snap[:, rgb_shift:, 1] * bleed_a * np.float32(0.82)
        act[:, :-rgb_shift, 2] += bl_snap[:, rgb_shift:, 2] * bleed_a * np.float32(0.82)
        act[:, rgb_shift:, 0] += bl_snap[:, :-rgb_shift, 0] * bleed_a * np.float32(0.82)
        act[:, rgb_shift:, 1] += bl_snap[:, :-rgb_shift, 1] * bleed_a * np.float32(1.05)
        act[:, rgb_shift:, 2] += bl_snap[:, :-rgb_shift, 2] * bleed_a * np.float32(1.15)
        np.clip(act, 0.0, 255.0, out=act)

    f30 = int(math.floor(max(0.0, t) * 30.0))
    track_y = int(round(((t * 145.0 * S) % (H * 1.3)) - H * 0.15))
    if 0 <= track_y < H:
        band_h = max(4, int(round(14.0 * S)))
        by1 = min(H, track_y + band_h)
        tear_dx = int(round((_editorial_style_hash01(f30 * 197 + 13) * 2.0 - 1.0) * 10.0 * S))
        if tear_dx != 0:
            act[track_y:by1] = np.roll(act_snap[track_y:by1], tear_dx, axis=1)
        lh = max(1, int(round(2.0 * S)))
        act[track_y:min(H, track_y + lh)] = np.clip(act[track_y:min(H, track_y + lh)] * np.float32(0.92) + np.float32(20.4), 0.0, 255.0)

    act *= ctx_obj["chrome80_scan_mult"]
    sh_sp = max(1, int(round(1.4 * S)))
    for s_i in range(18):
        sx = int(_editorial_style_hash01(f30 * 409 + s_i * 67 + 5) * max(1, active_w - 4))
        sy = int(_editorial_style_hash01(f30 * 409 + s_i * 67 + 29) * max(1, H - 2))
        sw_sp = max(2, int(round((4.0 + _editorial_style_hash01(f30 * 409 + s_i * 67 + 53) * 22.0) * S)))
        sl_sp = act[sy:min(H, sy + sh_sp), sx:min(active_w, sx + sw_sp)]
        sl_sp[:] = sl_sp * np.float32(0.86) + np.array([220.0, 245.0, 255.0], dtype=np.float32) * np.float32(0.14)

    if ctx_obj["fade_enabled"] and ctx_obj["fade_in_sec"] > 0.05:
        eff_fi = min(0.42, ctx_obj["fade_in_sec"] * 0.32) if intro_win else min(1.2, ctx_obj["fade_in_sec"])
        if t < eff_fi:
            act *= np.float32(_editorial_smoothstep(0.0, eff_fi, t))


# ============================================================================
# SHARED MODES 7–18 CONTEXT BUILDER & PER-FRAME DISPATCHER
# ============================================================================
def _editorial_py_build_modes11_18_context(
    liquid_mode: str,
    W_out: int,
    H_out: int,
    bar_w: int,
    bar_h: int,
    cues: list[dict],
    cfg: dict,
    fonts: dict,
    audio_path: str,
    total_dur: float,
    fade_enabled: bool,
    fade_in_sec: float,
    fade_out_sec: float,
    t_outro_start: float,
    sig_text: str,
    intro_win: Optional[dict],
    has_bg_media: bool,
    use_cuda: bool = False,
    cv2_mod=None,
) -> dict:
    import numpy as np

    S = H_out / 1080.0
    beat_arrays = None
    if audio_path and Path(audio_path).is_file():
        try:
            bd = _editorial_analyze_audio_beats(audio_path, sample_fps=60, use_cuda=use_cuda)
            if isinstance(bd, dict) and bd.get("ok") and isinstance(bd.get("methods"), dict):
                m = bd["methods"]
                beat_arrays = {
                    "fps": float(bd.get("fps") or 60.0),
                    "bass": np.asarray(m.get("bass") or [0.0, 0.0], dtype=np.float32),
                    "rms": np.asarray(m.get("rms") or [0.0, 0.0], dtype=np.float32),
                    "onset": np.asarray(m.get("onset") or [0.0, 0.0], dtype=np.float32),
                    "flux": np.asarray(m.get("spectral_flux") or [0.0, 0.0], dtype=np.float32),
                }
        except Exception:
            beat_arrays = None

    ctx_obj = {
        "mode": liquid_mode,
        "W": W_out,
        "H": H_out,
        "S": S,
        "bar_w": bar_w,
        "bar_h": bar_h,
        "cues": cues,
        "cfg": cfg,
        "fonts": fonts,
        "total_dur": max(1.0, float(total_dur)),
        "fade_enabled": fade_enabled,
        "fade_in_sec": fade_in_sec,
        "fade_out_sec": fade_out_sec,
        "t_outro_start": t_outro_start,
        "sig_text": sig_text,
        "intro_win": intro_win,
        "has_bg_media": has_bg_media,
        "beat_arrays": beat_arrays,
        "cv2": cv2_mod,
        "use_cuda": bool(use_cuda),
        "shared_sprite_cache": {},
    }

    if liquid_mode == "whip":
        ctx_obj["whip_layout"] = _ed_py_build_whip_layout(W_out, H_out, cues, fonts)

    elif liquid_mode == "crayon":
        from PIL import Image

        ctx_obj["crayon_layout"] = _ed_py_build_crayon_layout(W_out, H_out, cues, fonts)
        gw = max(160, int(round(W_out * 0.35)))
        gh = max(90, int(round(H_out * 0.35)))
        idx_p = np.arange(gw * gh, dtype=np.uint64)
        x_p = ((idx_p * np.uint64(196613) + np.uint64(47)) & np.uint64(0xFFFFFFFF)) ^ np.uint64(0x9E3779B9)
        x_p = (x_p * np.uint64(0x85EBCA6B)) & np.uint64(0xFFFFFFFF)
        x_p = ((x_p ^ (x_p >> np.uint64(13))) * np.uint64(0xC2B2AE35)) & np.uint64(0xFFFFFFFF)
        r_p = ((x_p ^ (x_p >> np.uint64(16))) & np.uint64(0xFFFFFFFF)).astype(np.float32) * np.float32(1.0 / 4294967296.0)
        r_p = r_p.reshape((gh, gw))
        v_p = np.where(r_p > 0.55, 235, 8).astype(np.uint8)
        b_p = np.where(r_p > 0.55, 220, 8).astype(np.uint8)
        a_p = np.clip(np.abs(r_p - 0.5) * 26.0 + 0.5, 0.0, 255.0).astype(np.uint8)
        sm_rgba = np.stack([v_p, v_p, b_p, a_p], axis=-1)
        big_im = Image.fromarray(sm_rgba, mode="RGBA").resize((W_out + 16, H_out + 12), Image.Resampling.NEAREST)
        big_arr = np.asarray(big_im, dtype=np.float32)
        ctx_obj["crayon_paper_rgb"] = big_arr[:, :, :3].copy()
        ctx_obj["crayon_paper_a"] = (big_arr[:, :, 3:4] * np.float32(0.55 / 255.0)).copy()

    elif liquid_mode == "kinescope":
        win_h = max(24, int(round(H_out * 0.955)) - int(round(H_out * 0.785)))
        f_frac = _ed_py_clamp((24.0 * S) / float(win_h), 0.08, 0.28)
        uy = np.linspace(0.0, 1.0, win_h, dtype=np.float32)
        m_top = np.clip(uy / max(1e-4, f_frac), 0.0, 1.0)
        m_bot = np.clip((1.0 - uy) / max(1e-4, f_frac), 0.0, 1.0)
        ctx_obj["kinescope_roll_mask"] = np.minimum(m_top, m_bot)[:, None, None].astype(np.float32)

        idx_g = np.arange(256 * 192, dtype=np.int64)
        g_vals = np.array(
            [(_editorial_style_hash01(int(i) * 265443 + 17) + _editorial_style_hash01(int(i) * 97431 + 83)) * 0.5 for i in idx_g],
            dtype=np.float32,
        ).reshape((192, 256))
        ctx_obj["kinescope_grain_01"] = g_vals

        scan_step = max(2, int(round(3.0 * S)))
        sc_k = np.ones((H_out, 1), dtype=np.float32)
        sc_k[::scan_step, 0] = np.float32(0.89)
        ctx_obj["kinescope_scan_mult"] = sc_k

        yy, xx = np.mgrid[0:H_out, 0:W_out].astype(np.float32)
        nx = np.abs((xx - W_out * 0.5) / max(1.0, W_out * 0.372))
        ny = np.abs((yy - H_out * 0.5) / max(1.0, H_out * 0.462))
        r_se = np.power(np.power(nx, 5.0) + np.power(ny, 5.0), 0.2)
        ub = np.clip((r_se - 0.955) / (1.015 - 0.955), 0.0, 1.0)
        bezel_blk = ub * ub * (3.0 - 2.0 * ub)
        uv = np.clip((r_se - 0.62) / (0.98 - 0.62), 0.0, 1.0)
        inner_vig = (uv * uv * (3.0 - 2.0 * uv)) * np.float32(0.34)
        dark_a = np.clip(bezel_blk + (1.0 - bezel_blk) * inner_vig, 0.0, 1.0)
        ctx_obj["kinescope_bezel_keep"] = (1.0 - dark_a)[:, :, None].astype(np.float32)

    elif liquid_mode == "chrome80":
        ch_lay = _ed_py_build_chrome80_layout(W_out, H_out, cues, fonts)
        ctx_obj["chrome80_layout"] = ch_lay
        vhs_pitch = max(2, int(round(3.0 * S)))
        sc_v = np.ones((H_out, 1, 1), dtype=np.float32)
        sc_v[::vhs_pitch, 0, 0] = np.float32(0.84)
        ctx_obj["chrome80_scan_mult"] = sc_v

        # Precompute starfield coordinates + static 4-stop Horizon Neon Glow ONCE!
        hor_y = H_out * 0.54
        act_w_c = ch_lay["active_w"]
        stars_list = []
        for i_s in range(46):
            sx = int(round(_editorial_style_hash01(i_s * 317 + 11) * max(1, act_w_c - 2)))
            sy = int(round(_editorial_style_hash01(i_s * 491 + 29) * (hor_y * 0.94)))
            freq = 2.2 + (i_s % 5) * 0.7
            sz = max(1, int(round((1.1 + (i_s % 3) * 0.8) * S)))
            if 0 <= sy < H_out and 0 <= sx < act_w_c:
                stars_list.append((sx, sy, freq, i_s, sz))
        ctx_obj["chrome80_stars"] = stars_list

        hy0 = max(0, int(round(hor_y - 46.0 * S)))
        hy1 = min(H_out, int(round(hor_y + 64.0 * S)))
        ctx_obj["chrome80_hy0"] = hy0
        ctx_obj["chrome80_hy1"] = hy1
        if hy1 > hy0:
            u_h = np.linspace(0.0, 1.0, hy1 - hy0, dtype=np.float32)
            a_mag_max = 0.22 if has_bg_media else 0.42
            a_cyn_max = 0.26 if has_bg_media else 0.48
            p_mag = np.array([255.0, 42.0, 133.0], dtype=np.float32) * np.float32(a_mag_max)
            p_cyn = np.array([0.0, 240.0, 255.0], dtype=np.float32) * np.float32(a_cyn_max)
            h_prem = np.zeros((hy1 - hy0, 3), dtype=np.float32)
            h_alpha = np.zeros((hy1 - hy0, 1), dtype=np.float32)
            m1 = u_h < 0.48
            if np.any(m1):
                f1 = (u_h[m1] / np.float32(0.48))[:, None]
                h_prem[m1] = p_mag * f1
                h_alpha[m1] = np.float32(a_mag_max) * f1
            m2 = (u_h >= 0.48) & (u_h < 0.54)
            if np.any(m2):
                f2 = ((u_h[m2] - np.float32(0.48)) / np.float32(0.06))[:, None]
                h_prem[m2] = p_mag * (np.float32(1.0) - f2) + p_cyn * f2
                h_alpha[m2] = np.float32(a_mag_max) * (np.float32(1.0) - f2) + np.float32(a_cyn_max) * f2
            m3 = u_h >= 0.54
            if np.any(m3):
                f3 = (np.float32(1.0) - (u_h[m3] - np.float32(0.54)) / np.float32(0.46))[:, None]
                h_prem[m3] = p_cyn * f3
                h_alpha[m3] = np.float32(a_cyn_max) * f3
            ctx_obj["chrome80_hor_keep"] = (np.float32(1.0) - h_alpha[:, None, :]).astype(np.float32)
            ctx_obj["chrome80_hor_prem"] = h_prem[:, None, :].astype(np.float32)
        else:
            ctx_obj["chrome80_hor_keep"] = None
            ctx_obj["chrome80_hor_prem"] = None

    elif liquid_mode == "holo3d":
        pitch = max(8, int(round(14.0 * S)))
        rad = max(1, int(round(1.35 * S)))
        ht = np.zeros((H_out, W_out, 1), dtype=np.float32)
        for y in range(pitch // 2, H_out, pitch):
            for x in range(pitch // 2, W_out, pitch):
                ht[max(0, y - rad):min(H_out, y + rad), max(0, x - rad):min(W_out, x + rad), 0] = np.float32(0.065)
        ctx_obj["holo_halftone"] = ht

    elif liquid_mode == "botanical":
        riso = np.zeros((256, 256, 3), dtype=np.float32)
        idx_a = np.arange(256 * 256, dtype=np.int64)
        h1 = np.array([_editorial_style_hash01(int(i) * 19 + 73) for i in idx_a], dtype=np.float32).reshape((256, 256))
        speck = np.where(h1 > 0.72, 11.0, np.where(h1 < 0.24, -10.0, 0.0)).astype(np.float32)
        riso[:, :, 0] = speck
        riso[:, :, 1] = speck * 0.9
        riso[:, :, 2] = speck * 0.75
        ctx_obj["botanical_riso"] = riso

    elif liquid_mode == "noir_rays":
        idx_d = np.arange(192 * 192, dtype=np.int64)
        hd = np.array([(_editorial_style_hash01(int(i) * 37 + 11) - 0.5) * 4.2 for i in idx_d], dtype=np.float32).reshape((192, 192, 1))
        ctx_obj["noir_dither"] = np.repeat(hd, 3, axis=2)

    elif liquid_mode == "void_shatter":
        ctx_obj["void_shards"] = _ed_py_build_void_shards()

    elif liquid_mode == "nebula_pts":
        ctx_obj["nebula_swarm"] = [
            (
                (_editorial_style_hash01(i * 37 + 5) - 0.5) * 2.2,
                (_editorial_style_hash01(i * 73 + 19) - 0.5) * 1.3,
                (_editorial_style_hash01(i * 113 + 41) - 0.5) * 2.0,
                _editorial_style_hash01(i * 157 + 7),
                _editorial_style_hash01(i * 199 + 23) * math.tau,
            )
            for i in range(380)
        ]

    elif liquid_mode == "cli_lowpoly":
        ctx_obj["vy_col"] = np.linspace(0.0, 1.0, H_out, dtype=np.float32)[:, None, None]

    elif liquid_mode == "chalk_tunnel":
        ux = np.linspace(0.0, 1.0, W_out, dtype=np.float32)
        lut = np.array([_ed_py_pastel_sunset_rgb(float(v)) for v in ux], dtype=np.float32)
        ctx_obj["chalk_pastel_h"] = np.broadcast_to(lut[None, :, :], (H_out, W_out, 3)).copy()

        vy = np.linspace(0.0, 1.0, H_out, dtype=np.float32)[:, None, None]
        bx_l = int(round(W_out * 0.20))
        w_r = W_out - int(round(W_out * 0.80))
        c_y0 = np.array([221.0, 217.0, 110.0], dtype=np.float32)[None, None, :]
        c_p0 = np.array([240.0, 153.0, 126.0], dtype=np.float32)[None, None, :]
        c_m0 = np.array([233.0, 92.0, 162.0], dtype=np.float32)[None, None, :]
        ctx_obj["chalk_bank_left"] = np.broadcast_to(c_y0 * (1.0 - vy) + c_p0 * vy, (H_out, bx_l, 3)).copy()
        ctx_obj["chalk_bank_right"] = np.broadcast_to(c_p0 * (1.0 - vy) + c_m0 * vy, (H_out, w_r, 3)).copy()

        # Precompute Chalkboard Ben-Day Halftone Screen + Vignette
        from PIL import Image, ImageDraw
        tw_h, th_h = max(64, W_out // 2), max(36, H_out // 2)
        ht_im = Image.new("RGBA", (tw_h, th_h), (0, 0, 0, 0))
        hdr = ImageDraw.Draw(ht_im)
        step_d = max(5.0, 7.5 * S)
        row_d, yd = 0, 0.0
        while yd < th_h + step_d:
            xd = (step_d * 0.5) if (row_d & 1) else 0.0
            while xd < tw_h + step_d:
                n1 = math.sin(xd * 0.032 + yd * 0.021) * math.cos(xd * 0.019 - yd * 0.029)
                n2 = _editorial_style_hash01((int(xd) * 73856093) ^ (int(yd) * 19349663))
                cl = 0.5 + 0.5 * n1
                if cl * 0.72 + n2 * 0.28 > 0.44:
                    rd = max(0.65, (0.7 + cl * 1.25) * max(0.55, S * 0.55))
                    ad = int(round((0.045 + 0.095 * cl * n2) * 0.85 * 255))
                    dc = (240, 198, 162, ad) if n2 > 0.52 else (232, 228, 238, ad)
                    hdr.ellipse([xd - rd, yd - rd, xd + rd, yd + rd], fill=dc)
                xd += step_d
            yd += step_d * 0.866
            row_d += 1
        ht_full = ht_im.resize((W_out, H_out), Image.Resampling.BILINEAR)
        ht_arr = np.asarray(ht_full, dtype=np.float32) * np.float32(1.0 / 255.0)
        ctx_obj["chalk_halftone_rgb"] = (ht_arr[:, :, :3] * ht_arr[:, :, 3:4]).astype(np.float32)

        yy, xx = np.mgrid[0:H_out, 0:W_out].astype(np.float32)
        dist_v = np.hypot(xx - W_out * 0.5, yy - H_out * 0.5)
        r0_v, r1_v = H_out * 0.30, math.hypot(W_out, H_out) * 0.60
        uv = np.clip((dist_v - r0_v) / max(1.0, r1_v - r0_v), 0.0, 1.0)
        ctx_obj["chalk_vignette"] = (1.0 - 0.50 * (uv ** 1.6))[:, :, None].astype(np.float32)

    elif liquid_mode == "alien_crt":
        scan_step = max(2, int(round(3.0 * S)))
        scan_m = np.ones((H_out, 1, 1), dtype=np.float32)
        for sy in range(0, H_out, scan_step * 2):
            scan_m[sy:min(H_out, sy + scan_step), 0, 0] = np.float32(0.78)
        ctx_obj["alien_scan_mult"] = scan_m

    return ctx_obj


def _editorial_py_render_mode11_18_frame(
    liquid_mode: str,
    frame_f32: "np.ndarray",
    t: float,
    ctx_obj: dict,
    chunk_state: dict,
    raw_active_rgb=None,
):
    import numpy as np

    if liquid_mode == "whip":
        _ed_py_render_whip_frame(frame_f32, t, ctx_obj, chunk_state)
    elif liquid_mode == "crayon":
        _ed_py_render_crayon_frame(frame_f32, t, ctx_obj, chunk_state)
    elif liquid_mode == "kinescope":
        _ed_py_render_kinescope_frame(frame_f32, t, ctx_obj, chunk_state)
    elif liquid_mode == "chrome80":
        _ed_py_render_chrome80_frame(frame_f32, t, ctx_obj, chunk_state)
    elif liquid_mode == "holo3d":
        _ed_py_render_holo3d_frame(frame_f32, t, ctx_obj, chunk_state)
    elif liquid_mode == "botanical":
        _ed_py_render_botanical_frame(frame_f32, t, ctx_obj, chunk_state)
    elif liquid_mode == "noir_rays":
        _ed_py_render_noir_rays_frame(frame_f32, t, ctx_obj, chunk_state)
    elif liquid_mode == "void_shatter":
        _ed_py_render_void_shatter_frame(frame_f32, t, ctx_obj, chunk_state)
    elif liquid_mode == "nebula_pts":
        _ed_py_render_nebula_pts_frame(frame_f32, t, ctx_obj, chunk_state)
    elif liquid_mode == "cli_lowpoly":
        _ed_py_render_cli_lowpoly_frame(frame_f32, t, ctx_obj, chunk_state)
    elif liquid_mode == "chalk_tunnel":
        _ed_py_render_chalk_tunnel_frame(frame_f32, t, ctx_obj, chunk_state)
    elif liquid_mode == "alien_crt":
        _ed_py_render_alien_crt_frame(frame_f32, t, ctx_obj, chunk_state, raw_active_rgb=raw_active_rgb)

    # Unified Master Fade-In & Outro Fade-to-Black for Modes 11-18 (Modes 7-10 handle custom fades internally)
    if liquid_mode not in ("whip", "crayon", "kinescope", "chrome80"):
        if ctx_obj["fade_enabled"] and ctx_obj["fade_in_sec"] > 0.05:
            eff_fi = min(0.42, ctx_obj["fade_in_sec"] * 0.32) if ctx_obj["intro_win"] else min(1.0, ctx_obj["fade_in_sec"])
            if t < eff_fi:
                frame_f32 *= np.float32(_editorial_smoothstep(0.0, eff_fi, t))
        f_out = ctx_obj["fade_out_sec"]
        if ctx_obj["fade_enabled"] and f_out > 0.05 and t >= ctx_obj["t_outro_start"]:
            u_out = _ed_py_clamp((t - ctx_obj["t_outro_start"]) / max(0.1, f_out), 0.0, 1.0)
            blk = _editorial_smoothstep(0.82 if liquid_mode != "holo3d" else 0.76, 1.0, u_out)
            if blk > 0.002:
                frame_f32 *= np.float32(1.0 - blk)

    bar_w, bar_h = ctx_obj["bar_w"], ctx_obj["bar_h"]
    H, W = ctx_obj["H"], ctx_obj["W"]
    if bar_w > 0:
        frame_f32[:, :bar_w, :] = 0.0
        frame_f32[:, W - bar_w:, :] = 0.0
    if bar_h > 0:
        frame_f32[:bar_h, :, :] = 0.0
        frame_f32[H - bar_h:, :, :] = 0.0


def _render_editorial_fullframe_style_video(
    job: dict,
    p: dict,
    cfg: dict,
    liquid_mode: str,
    W_out: int,
    H_out: int,
    fps: int,
    cues: list[dict],
    audio_path: str,
    norm_wav: Path,
    total_dur: float,
    slice_f0: int,
    slice_f1: int,
    slice_frames_count: int,
    is_cluster_slice: bool,
    out_name: str,
    quality: str,
    use_cuda: bool,
    _cv2,
) -> str:
    """
    Renders ALL 14 Full-Frame Cinematic Style Modes (Modes 5–18: 'ethereal', 'old', 'whip', 'crayon',
    'kinescope', 'chrome80', 'holo3d', 'botanical', 'noir_rays', 'void_shatter', 'nebula_pts',
    'cli_lowpoly', 'chalk_tunnel', 'alien_crt') with full-frame aspect-fill photo/video background
    (NO 1:1 square cover box), multi-chunk parallel CPU/NVENC encoding, and Multi-Colab Cluster slice support.
    """
    import numpy as np

    job_id = str(job["id"])
    S = H_out / 1080.0
    is_ethereal = (liquid_mode == "ethereal")
    is_old = (liquid_mode == "old")
    is_ext_mode = (liquid_mode in _EDITORIAL_MODES_11_18)
    mode_lbl = _EDITORIAL_STYLE_MODE_LABELS.get(liquid_mode, liquid_mode)
    fonts = _editorial_resolve_style_fonts(cfg)

    job["stage"] = f"✨ تجهيز المسرح السينمائي الكامل لنمط {mode_lbl}..."
    emit_ass_tel(job_id=job_id, stage=job["stage"], pct=6.0, frame=0, total_frames=slice_frames_count)

    # Active viewport geometry per mode (pillarbox for old/kinescope/chrome80, 2.39:1 letterbox for nebula_pts)
    if is_old:
        bar_w = int(round(W_out * 0.058))
    elif liquid_mode == "kinescope":
        bar_w = int(round(W_out * 0.122))
    elif liquid_mode == "chrome80":
        bar_w = int(round(W_out * 0.125))
    else:
        bar_w = 0
    bar_h = int(round(H_out * 0.12)) if (liquid_mode == "nebula_pts") else 0
    active_w = max(16, W_out - bar_w * 2)
    active_h = max(16, H_out - bar_h * 2)

    # 1. Full-Frame Media Resolution (uncropped video/GIF OR uncropped static cover image OR custom bgTexture OR dark gradient fallback)
    cover_spec = str(cfg.get("coverImage") or p.get("visual") or "").strip()
    cover_vid_spec = str(cfg.get("coverVideo") or "").strip()
    cover_vid_local = _editorial_resolve_media_path(cover_vid_spec) if cover_vid_spec else ""
    cover_img_local = _editorial_resolve_media_path(cover_spec) if cover_spec else ""
    cover_media_probe = None
    if cover_vid_local:
        cover_media_probe = _editorial_probe_cover_media(cover_vid_local)
        if cover_media_probe.get("kind") == "image":
            cover_img_local = cover_vid_local
            cover_spec = cover_vid_spec
            cover_vid_local = ""
    elif cover_img_local:
        cand_probe = _editorial_probe_cover_media(cover_img_local)
        if cand_probe.get("kind") in ("video", "animated_image"):
            cover_vid_local = cover_img_local
            cover_vid_spec = cover_spec
            cover_media_probe = cand_probe

    scrim_mult, scrim_add, fallback_active_f32 = _editorial_style_build_scrim_and_fallback(active_w, active_h, liquid_mode)

    bg_vid_prepared_path = ""
    bg_vid_tmp_files = []
    bg_vid_first_rgb = None
    if cover_vid_local:
        cov_vid_speed = float(_xp_num(cfg.get("coverVideoSpeed"), 1.0, 0.20, 4.00))
        cov_vid_bright = float(_xp_num(cfg.get("coverVideoBrightness"), 1.0, 0.25, 2.00))
        cov_vid_contrast = float(_xp_num(cfg.get("coverVideoContrast"), 1.0, 0.40, 2.00))
        cov_vid_sat = float(_xp_num(cfg.get("coverVideoSaturation"), 1.0, 0.00, 2.20))
        bg_vid_prepared_path, bg_vid_first_rgb, bg_vid_tmp_files = _editorial_prepare_fullframe_video_asset(
            cover_vid_local, active_w, active_h, fps, total_dur, job_id, job,
            probe_info=cover_media_probe, speed=cov_vid_speed,
            brightness=cov_vid_bright, contrast=cov_vid_contrast, saturation=cov_vid_sat,
        )
    use_bg_video = bool(bg_vid_prepared_path and Path(bg_vid_prepared_path).is_file())
    bg_vid_w = int(bg_vid_first_rgb.shape[1]) if (bg_vid_first_rgb is not None) else max(16, int(round(active_w / 2.0) * 2))
    bg_vid_h = int(bg_vid_first_rgb.shape[0]) if (bg_vid_first_rgb is not None) else max(16, int(round(active_h / 2.0) * 2))

    def _fit_and_grade_active(rgb_u8: "np.ndarray") -> "np.ndarray":
        if rgb_u8.shape[0] != active_h or rgb_u8.shape[1] != active_w:
            rgb_u8 = _editorial_aspect_fill_rgb(rgb_u8, active_w, active_h, cv2_mod=_cv2)
        graded = _editorial_style_grade_bg_rgb_f32(rgb_u8, liquid_mode, S, cv2_mod=_cv2)
        return np.clip(graded * scrim_mult + scrim_add, 0.0, 255.0)

    static_bg_frame_f32 = np.zeros((H_out, W_out, 3), dtype=np.float32)
    static_active_bg_f32 = fallback_active_f32
    static_raw_active_rgb = None
    if not use_bg_video:
        bg_img_raw = None
        if cover_img_local or cover_spec:
            bg_img_raw = _editorial_load_image_rgb(cover_img_local or cover_spec)
        if bg_img_raw is None and str(cfg.get("bgTextureMode") or "").strip().lower() == "custom_image":
            bgt_spec = str(cfg.get("bgTexture") or "").strip()
            if bgt_spec:
                bg_img_raw = _editorial_load_image_rgb(bgt_spec)
        if bg_img_raw is not None:
            static_raw_active_rgb = _editorial_aspect_fill_rgb(bg_img_raw, active_w, active_h, cv2_mod=_cv2)
            static_active_bg_f32 = _fit_and_grade_active(static_raw_active_rgb)
        else:
            static_active_bg_f32 = fallback_active_f32
        static_bg_frame_f32[bar_h:H_out - bar_h, bar_w:W_out - bar_w, :] = static_active_bg_f32
    elif bg_vid_first_rgb is not None:
        static_active_bg_f32 = _fit_and_grade_active(bg_vid_first_rgb)
        static_bg_frame_f32[bar_h:H_out - bar_h, bar_w:W_out - bar_w, :] = static_active_bg_f32
    else:
        static_bg_frame_f32[bar_h:H_out - bar_h, bar_w:W_out - bar_w, :] = fallback_active_f32
    has_bg_media = bool(use_bg_video or static_raw_active_rgb is not None)

    # 2. Pre-build Layout, Opening Title, Closing Signature, and Mode Context ONCE
    fade_enabled = _xp_bool(cfg.get("fadeEnabled", True))
    auto_in_s, auto_out_s = _editorial_compute_smart_fade_durations(cues, total_dur)
    fade_in_sec = float(_xp_num(cfg.get("fadeInSec"), auto_in_s, 0.0, 12.0)) if fade_enabled else 0.0
    min_fo = 1.8 if liquid_mode == "kinescope" else (1.2 if liquid_mode in ("ethereal", "chrome80") else (1.4 if liquid_mode in ("holo3d", "botanical", "noir_rays", "void_shatter", "nebula_pts", "cli_lowpoly", "chalk_tunnel", "alien_crt") else 1.0))
    fade_out_sec = max(min_fo, float(_xp_num(cfg.get("fadeOutSec"), auto_out_s, 0.0, 12.0))) if fade_enabled else 0.0
    t_outro_start = max(0.0, total_dur - fade_out_sec) if (fade_enabled and fade_out_sec > 0.05) else (total_dur + 10.0)
    sig_text = str(cfg.get("fadeOutSignature") or "Nordine GB").strip() or "Nordine GB"
    intro_win = _editorial_style_compute_intro_window(cfg, cues)

    layout = None
    intro_sp = None
    outro_sp = None
    dissolve_noise = None
    old_intro_lines = None
    old_outro_sp = None
    modes_ext_ctx = None

    if is_ethereal:
        layout = _editorial_build_ethereal_layout(W_out, H_out, cues, fonts, cv2_mod=_cv2)
        intro_sp = _editorial_ethereal_rasterize_title(intro_win["title"], 0.18 * H_out, 0.78 * W_out, 101, fonts, cv2_mod=_cv2) if intro_win else None
        outro_sp = _editorial_ethereal_rasterize_title(sig_text, 0.25 * H_out, 0.68 * W_out, 307, fonts, cv2_mod=_cv2) if fade_enabled else None
        dissolve_noise = _editorial_ethereal_build_dissolve_noise()
    elif is_old:
        layout = _editorial_build_old_layout(W_out, H_out, cues, fonts, cv2_mod=_cv2)
        if intro_win:
            t_words = [{"text": tok} for tok in intro_win["title"].split() if tok]
            t_rtl = bool(_XP_HAS_ARABIC_CHARS_RX.search(intro_win["title"]))
            t_lines = _editorial_style_split_words_balanced(t_words, 2) if len(t_words) >= 2 else [t_words]
            line_strs = [" ".join(_editorial_old_format_phrase_words(ln, t_rtl)) for ln in t_lines]
            t_cap_h = 0.122 * H_out
            t_fs = t_cap_h * (1.18 if t_rtl else 1.15)
            max_tw = max((_editorial_old_measure_text(s, t_rtl, t_fs, fonts) for s in line_strs), default=1.0)
            if max_tw > 0.62 * W_out:
                t_fs *= (0.62 * W_out) / max_tw
            y_bases = [0.37 * H_out, 0.54 * H_out] if len(line_strs) >= 2 else [0.46 * H_out]
            old_intro_lines = []
            for li, lstr in enumerate(line_strs):
                lsp = _editorial_old_rasterize_flat_text(lstr, t_rtl, t_fs, fonts, cv2_mod=_cv2)
                x_left = ((0.83 - li * 0.012) * W_out - lsp["adv"]) if t_rtl else ((0.17 + li * 0.012) * W_out)
                old_intro_lines.append({"sp": lsp, "x_left": x_left, "base_y": y_bases[li]})
        if fade_enabled:
            o_rtl = bool(_XP_HAS_ARABIC_CHARS_RX.search(sig_text))
            o_fs = 0.132 * H_out * (1.18 if o_rtl else 1.15)
            o_w = _editorial_old_measure_text(sig_text, o_rtl, o_fs, fonts)
            if o_w > 0.62 * W_out and o_w > 1.0:
                o_fs *= (0.62 * W_out) / o_w
            old_outro_sp = _editorial_old_rasterize_flat_text(sig_text, o_rtl, o_fs, fonts, cv2_mod=_cv2)
    else:
        modes_ext_ctx = _editorial_py_build_modes11_18_context(
            liquid_mode=liquid_mode,
            W_out=W_out,
            H_out=H_out,
            bar_w=bar_w,
            bar_h=bar_h,
            cues=cues,
            cfg=cfg,
            fonts=fonts,
            audio_path=audio_path,
            total_dur=total_dur,
            fade_enabled=fade_enabled,
            fade_in_sec=fade_in_sec,
            fade_out_sec=fade_out_sec,
            t_outro_start=t_outro_start,
            sig_text=sig_text,
            intro_win=intro_win,
            has_bg_media=has_bg_media,
            use_cuda=use_cuda,
            cv2_mod=_cv2,
        )

    tmp_vid = TMP_DIR / f"ed_vid_only_{job_id}.mp4"
    out_dest = OUTPUTS / out_name
    out_dest.parent.mkdir(parents=True, exist_ok=True)
    concat_txt = TMP_DIR / f"ed_concat_{job_id}.txt"

    base_cuda_state = None
    is_pure_cuda_style = False
    if use_cuda and liquid_mode == "chrome80" and modes_ext_ctx is not None:
        try:
            import torch
            if torch.cuda.is_available():
                _dev = torch.device("cuda:0")
                _sig = max(0.5, 2.2 * S)
                _rad = max(1, int(math.ceil(_sig * 3.0)))
                _xs = torch.arange(-_rad, _rad + 1, device=_dev, dtype=torch.float32)
                _k1d = torch.exp(-0.5 * (_xs / _sig) ** 2)
                _k1d = (_k1d / _k1d.sum()).contiguous()
                _hor_k = modes_ext_ctx.get("chrome80_hor_keep")
                _hor_p = modes_ext_ctx.get("chrome80_hor_prem")
                base_cuda_state = {
                    "device": _dev,
                    "static_bg_ref": static_bg_frame_f32 if (not use_bg_video) else None,
                    "static_bg_gpu": (
                        torch.from_numpy(static_bg_frame_f32).to(device=_dev, dtype=torch.float32).contiguous()
                        if (not use_bg_video and static_bg_frame_f32 is not None)
                        else None
                    ),
                    "star_col": torch.tensor([215.0, 248.0, 255.0], device=_dev, dtype=torch.float32),
                    "hor_keep_gpu": (
                        torch.from_numpy(_hor_k).to(device=_dev, dtype=torch.float32).contiguous()
                        if _hor_k is not None
                        else None
                    ),
                    "hor_prem_gpu": (
                        torch.from_numpy(_hor_p).to(device=_dev, dtype=torch.float32).contiguous()
                        if _hor_p is not None
                        else None
                    ),
                    "grid_col": torch.tensor([255.0, 62.0, 157.0], device=_dev, dtype=torch.float32),
                    "x_coords": torch.arange(W_out, device=_dev, dtype=torch.float32),
                    "y_coords": torch.arange(H_out, device=_dev, dtype=torch.float32),
                    "fl_p0": torch.tensor([255.0, 255.0, 255.0], device=_dev, dtype=torch.float32) * 0.95,
                    "fl_p1": torch.tensor([120.0, 242.0, 255.0], device=_dev, dtype=torch.float32) * 0.62,
                    "fl_p2": torch.tensor([255.0, 62.0, 157.0], device=_dev, dtype=torch.float32) * 0.22,
                    "fl_sp": torch.tensor([235.0, 252.0, 255.0], device=_dev, dtype=torch.float32) * 0.85,
                    "flash_col": torch.tensor([232.0, 252.0, 255.0], device=_dev, dtype=torch.float32),
                    "blur_k1d": _k1d,
                    "blur_kx": _k1d.view(1, 1, 1, -1).expand(3, 1, 1, -1).contiguous(),
                    "blur_ky": _k1d.view(1, 1, -1, 1).expand(3, 1, -1, 1).contiguous(),
                    "scan_mult_gpu": torch.from_numpy(modes_ext_ctx["chrome80_scan_mult"]).to(device=_dev, dtype=torch.float32).contiguous(),
                    "speck_col": torch.tensor([235.0 * 0.14, 248.0 * 0.14, 255.0 * 0.14], device=_dev, dtype=torch.float32),
                }
                is_pure_cuda_style = True
        except Exception as _ce:
            base_cuda_state = None
            is_pure_cuda_style = False

    req_chunks = int(round(_xp_num(cfg.get("parallelChunks") or p.get("parallel_chunks"), 6.0, 1.0, 15.0)))
    cpu_cnt = max(1, int(os.cpu_count() or 2))
    if slice_frames_count < 40 or req_chunks <= 1:
        num_chunks = 1
    elif is_pure_cuda_style:
        # Pure PyTorch CUDA + NVENC saturates Tesla T4 cleanly with 2 streams without 2-vCPU thread thrashing
        num_chunks = max(1, min(2, req_chunks, slice_frames_count // 24))
    elif IS_COLAB or cpu_cnt <= 2:
        # Prevent 6-worker + 6-FFmpeg context-switching storm on 2-vCPU Colab VMs
        num_chunks = max(1, min(2, req_chunks, slice_frames_count // 24))
    else:
        num_chunks = max(1, min(15, req_chunks, cpu_cnt, slice_frames_count // 18))

    if num_chunks > 1 and _cv2 is not None:
        try:
            _cv2.setNumThreads(1)
        except Exception:
            pass

    v_enc = _get_verified_h264_encoder_args(quality=quality, fast_preset=True, gop=fps, log_fn=lambda msg: job["log"].append(msg))
    uses_nvenc = any("nvenc" in str(x) for x in v_enc)
    nvenc_sem = threading.Semaphore(max(2, int(os.environ.get("ASS_NVENC_MAX_SESSIONS", "5"))))

    chunk_ranges = []
    base_len = slice_frames_count // num_chunks
    rem = slice_frames_count % num_chunks
    cur_f = slice_f0
    for k in range(num_chunks):
        cnt = base_len + (1 if k < rem else 0)
        if cnt > 0:
            chunk_ranges.append((k, cur_f, cur_f + cnt))
            cur_f += cnt

    chunk_files = {}
    chunk_done = [0] * len(chunk_ranges)
    prog_lock = threading.Lock()
    last_tel_t = [0.0]
    t0_render = time.time()
    dt = 1.0 / float(fps)
    job["total_chunks"] = len(chunk_ranges)
    hw_desc = "GPU PyTorch CUDA + NVENC" if is_pure_cuda_style else ("GPU NVENC" if (use_cuda or uses_nvenc) else "Local Multi-Core CPU")
    job["log"].append(
        f"✨ بدء رندرة {mode_lbl} ({W_out}x{H_out} @ {fps}fps | نمط={liquid_mode} | خلفية كاملة بدون مربع 1:1 | الأسطر={len(cues)} | {len(chunk_ranges)} أجزاء | {hw_desc})"
    )

    def _render_style_chunk(chunk_idx: int, f_start: int, f_end: int):
        c_mp4 = tmp_vid if len(chunk_ranges) == 1 else (TMP_DIR / f"ed_chunk_{job_id}_{chunk_idx:02d}.mp4")
        acq_nv = False
        eff_enc_args = list(v_enc)
        if uses_nvenc:
            acq_nv = nvenc_sem.acquire(blocking=False)
            if not acq_nv:
                eff_enc_args = get_smart_gpu_encoder_args(codec="h264", quality=quality, force_cpu=True, fast_preset=True, gop=fps, threads=2)

        vf_args = [] if acq_nv else ["-vf", "scale=out_color_matrix=bt709"]
        c_cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{W_out}x{H_out}", "-r", str(fps), "-i", "-",
            *vf_args,
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "iec61966-2-1",
            "-an", *eff_enc_args,
            "-bf", "0", "-sc_threshold", "0", "-video_track_timescale", "90000",
            "-movflags", "+faststart", str(c_mp4),
        ]
        c_proc, c_err_chunks, c_err_thread = _spawn_ffmpeg_pipe_session(c_cmd)
        c_closed = False

        bg_vid_proc = None
        bg_frame_bytes = bg_vid_w * bg_vid_h * 3
        bg_last_rgb = bg_vid_first_rgb
        if use_bg_video:
            ss_sec = max(0.0, float(f_start) * dt)
            n_need = max(1, int(f_end - f_start))
            bg_vid_proc = subprocess.Popen(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-ss", f"{ss_sec:.6f}", "-i", str(bg_vid_prepared_path),
                    "-an", "-sn", "-dn", "-frames:v", str(n_need),
                    "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
                ],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=bg_frame_bytes * 2,
            )

        def _read_bg_frame():
            if bg_vid_proc is None or bg_vid_proc.stdout is None:
                return None
            buf = bytearray()
            while len(buf) < bg_frame_bytes:
                ch = bg_vid_proc.stdout.read(bg_frame_bytes - len(buf))
                if not ch:
                    return None
                buf.extend(ch)
            return bytes(buf)

        lyric_layer = np.zeros((H_out, W_out, 4), dtype=np.float32) if is_ethereal else None
        chunk_state = {}
        chunk_cuda_state = dict(base_cuda_state) if (is_pure_cuda_style and base_cuda_state is not None) else None

        try:
            for f_idx in range(f_start, f_end):
                if _is_job_cancelled(job):
                    raise ClusterCancelledError("تم إيقاف عملية الرندرة بواسطة المستخدم")
                t = f_idx * dt

                if chunk_cuda_state is not None:
                    if use_bg_video:
                        raw_b = _read_bg_frame()
                        if raw_b and len(raw_b) == bg_frame_bytes:
                            bg_last_rgb = np.frombuffer(raw_b, dtype=np.uint8).reshape((bg_vid_h, bg_vid_w, 3))
                        active_f32 = _fit_and_grade_active(bg_last_rgb) if (bg_last_rgb is not None) else fallback_active_f32
                        bg_src = np.zeros((H_out, W_out, 3), dtype=np.float32)
                        bg_src[bar_h:H_out - bar_h, bar_w:W_out - bar_w, :] = active_f32
                    else:
                        bg_src = static_bg_frame_f32
                    frame_u8 = _ed_cuda_render_chrome80_frame(bg_src, t, modes_ext_ctx, chunk_cuda_state)
                else:
                    # 1. Base Full-Frame Background (with mode optical media grading + camera float/gate weave)
                    cur_raw_rgb = static_raw_active_rgb
                    if use_bg_video:
                        raw_b = _read_bg_frame()
                        if raw_b and len(raw_b) == bg_frame_bytes:
                            bg_last_rgb = np.frombuffer(raw_b, dtype=np.uint8).reshape((bg_vid_h, bg_vid_w, 3))
                        cur_raw_rgb = bg_last_rgb
                        active_f32 = _fit_and_grade_active(bg_last_rgb) if (bg_last_rgb is not None) else fallback_active_f32
                        frame_f32 = np.zeros((H_out, W_out, 3), dtype=np.float32)
                    else:
                        active_f32 = static_active_bg_f32
                        frame_f32 = np.zeros((H_out, W_out, 3), dtype=np.float32) if (liquid_mode in ("whip", "kinescope")) else static_bg_frame_f32.copy()

                    if liquid_mode == "whip":
                        cam_dx = (math.sin(t * 1.35) * 2.8 + math.cos(t * 2.7) * 1.1) * S
                        cam_dy = (math.cos(t * 1.12) * 2.4 + math.sin(t * 2.3) * 0.9) * S
                        frame_f32[bar_h:H_out - bar_h, bar_w:W_out - bar_w, :] = _ed_py_shift_edge_f32(active_f32, cam_dx, cam_dy)
                    elif liquid_mode == "kinescope":
                        f24_bg = int(math.floor(max(0.0, t) * 24.0))
                        gdx = ((_editorial_style_hash01(f24_bg * 173 + 7) * 2.0 - 1.0) * 0.9 + math.sin(t * 5.2) * 0.5) * S
                        gdy = ((_editorial_style_hash01(f24_bg * 257 + 19) * 2.0 - 1.0) * 0.9 + math.cos(t * 4.1) * 0.45) * S
                        frame_f32[bar_h:H_out - bar_h, bar_w:W_out - bar_w, :] = _ed_py_shift_edge_f32(active_f32, gdx, gdy)
                    elif use_bg_video:
                        frame_f32[bar_h:H_out - bar_h, bar_w:W_out - bar_w, :] = active_f32

                    in_outro = bool(fade_enabled and fade_out_sec > 0.05 and t >= t_outro_start)

                    if is_ethereal:
                        lyric_layer.fill(0.0)
                        lyric_outro_gate = (1.0 - _editorial_smoothstep(t_outro_start, t_outro_start + 0.32, t)) if in_outro else 1.0

                        # Opening Title (0.8s Turbulent UV Displacement Reveal)
                        if intro_win and intro_sp is not None and intro_win["start"] <= t <= intro_win["end"]:
                            u_rev = max(0.0, min(1.0, (t - intro_win["start"]) / 0.80))
                            fo_d = min(0.35, (intro_win["end"] - intro_win["start"]) * 0.28)
                            out_a = 1.0 - _editorial_smoothstep(intro_win["end"] - fo_d, intro_win["end"], t)
                            _editorial_ethereal_composite_turbulent_title(
                                lyric_layer, intro_sp, W_out * 0.5, H_out * 0.5, u_rev, out_a, S, cv2_mod=_cv2
                            )

                        # Word-by-Word Un-Blur + Phrase Hold + Simultaneous Blur-Out (Cross-Dissolve Overlap)
                        if lyric_outro_gate > 0.005:
                            for blk in layout["blocks"]:
                                if t < blk["start"] - 0.01 or t > blk["end"] + blk["exit_dur"] + 0.02:
                                    continue
                                exit_u = max(0.0, min(1.0, (t - blk["end"]) / max(0.05, blk["exit_dur"]))) if t > blk["end"] else 0.0
                                exit_ease = exit_u * exit_u * (3.0 - 2.0 * exit_u)
                                exit_alpha = (1.0 - exit_ease) * lyric_outro_gate
                                if exit_alpha <= 0.004:
                                    continue
                                exit_blur = exit_ease * 44.0 * S
                                exit_scale = 1.0 + 0.03 * exit_ease
                                for w in blk["words"]:
                                    if t < w["start"]:
                                        continue
                                    u_in = max(0.0, min(1.0, (t - w["start"]) / max(0.05, w["reveal_dur"])))
                                    e_in = 1.0 - ((1.0 - u_in) ** 3.0)
                                    in_blur = (1.0 - e_in) * 42.0 * S
                                    blur_px = max(in_blur, exit_blur)
                                    w_alpha = e_in * exit_alpha
                                    if w_alpha <= 0.004:
                                        continue
                                    w_scale = (0.96 + 0.04 * e_in) * exit_scale
                                    dy = (1.0 - e_in) * 8.0 * S
                                    _editorial_ethereal_composite_word_kinetic(
                                        lyric_layer, w["sprite"], w["cx"], w["cy"] + dy, w_scale, blur_px, w_alpha, cv2_mod=_cv2
                                    )

                        # Closing Escalating Signature ("NORDINE GB": 4% -> 25% CapH, Y: 80% -> 50% + Fractal Noise Dissolve)
                        if in_outro and outro_sp is not None:
                            u_out = max(0.0, min(1.0, (t - t_outro_start) / max(0.1, fade_out_sec)))
                            u_grow = max(0.0, min(1.0, u_out / 0.62))
                            e_grow = 1.0 - ((1.0 - u_grow) ** 2.4)
                            cur_cap_h = 0.04 * H_out + (outro_sp["cap_h"] - 0.04 * H_out) * e_grow
                            sc_out = max(0.12, min(1.0, cur_cap_h / max(1.0, outro_sp["cap_h"])))
                            cy_out = 0.80 * H_out + (0.50 * H_out - 0.80 * H_out) * e_grow
                            in_a = _editorial_smoothstep(0.0, 0.16, u_out)
                            dis_u = max(0.0, min(1.0, (u_out - 0.65) / 0.35))
                            outro_blackout = _editorial_smoothstep(0.55, 1.0, u_out) * 0.88
                            if outro_blackout > 0.002:
                                frame_f32 *= np.float32(1.0 - outro_blackout)
                            _editorial_ethereal_composite_dissolve_title(
                                lyric_layer, outro_sp, dissolve_noise, W_out * 0.5, cy_out, sc_out, dis_u, in_a, S, cv2_mod=_cv2
                            )

                        # Dual-Tier Radial Bloom / Halation + Crisp Core
                        _editorial_ethereal_apply_dual_bloom_and_core(frame_f32, lyric_layer, S, cv2_mod=_cv2)

                        # Gentle intro fade-in from black
                        if fade_enabled and fade_in_sec > 0.05:
                            eff_fi = min(0.45, fade_in_sec * 0.35) if intro_win else min(1.6, fade_in_sec)
                            if t < eff_fi:
                                frame_f32 *= np.float32(_editorial_smoothstep(0.0, eff_fi, t))
                    elif is_old:
                        # Mode 6: Old — Strictly Flat Vector Crimson (#E52D3D), Pure Linear Opacity, ZERO Reflow/Blur/Glow/Scale
                        lyric_outro_gate = max(0.0, min(1.0, 1.0 - (t - t_outro_start) / 0.22)) if in_outro else 1.0

                        # Opening Title (2-line upper-left block, pure linear fade-in & fade-out)
                        if intro_win and old_intro_lines and intro_win["start"] <= t <= intro_win["end"]:
                            win_d = intro_win["end"] - intro_win["start"]
                            fi_d = min(0.45, win_d * 0.28)
                            fo_d = min(0.40, win_d * 0.28)
                            t_alpha = min(
                                max(0.0, min(1.0, (t - intro_win["start"]) / max(0.05, fi_d))),
                                max(0.0, min(1.0, (intro_win["end"] - t) / max(0.05, fo_d))),
                            )
                            if t_alpha > 0.004:
                                for ln_item in old_intro_lines:
                                    lsp = ln_item["sp"]
                                    _editorial_composite_premult_rgba_onto_rgb(
                                        frame_f32, lsp["rgba"],
                                        int(round(ln_item["x_left"] - lsp["ox"])),
                                        int(round(ln_item["base_y"] - lsp["oy"])),
                                        alpha_mul=t_alpha,
                                    )

                        # Two-Line Accumulation Flush-Left Static Grid (Pure Linear Opacity Word Reveal)
                        if lyric_outro_gate > 0.004:
                            for blk in layout["blocks"]:
                                if t < blk["start"] - 0.005 or t > blk["end"] + blk["exit_dur"] + 0.01:
                                    continue
                                exit_a = max(0.0, min(1.0, 1.0 - (t - blk["end"]) / max(0.015, blk["exit_dur"]))) if t > blk["end"] else 1.0
                                exit_a *= lyric_outro_gate
                                if exit_a <= 0.004:
                                    continue
                                for w in blk["words"]:
                                    if t < w["start"]:
                                        continue
                                    lin_in = max(0.0, min(1.0, (t - w["start"]) / max(0.04, w["fade_dur"])))
                                    w_a = lin_in * exit_a
                                    if w_a <= 0.004:
                                        continue
                                    sp = w["sprite"]
                                    _editorial_composite_premult_rgba_onto_rgb(
                                        frame_f32, sp["rgba"],
                                        int(round(w["x_left"] - sp["ox"])),
                                        int(round(w["baseline_y"] - sp["oy"])),
                                        alpha_mul=w_a,
                                    )

                        # Closing Crimson Signature (pure linear alpha, unified Dawning of a New Day font)
                        if in_outro and old_outro_sp is not None:
                            u_out = max(0.0, min(1.0, (t - t_outro_start) / max(0.1, fade_out_sec)))
                            bg_dim = max(0.0, min(1.0, (u_out - 0.50) / 0.50)) * 0.85
                            if bg_dim > 0.002:
                                frame_f32[:, bar_w:W_out - bar_w, :] *= np.float32(1.0 - bg_dim)
                            sig_a = min(
                                max(0.0, min(1.0, u_out / 0.28)),
                                max(0.0, min(1.0, (1.0 - u_out) / 0.22)),
                            )
                            if sig_a > 0.004:
                                sx = int(round(W_out * 0.5 - old_outro_sp["adv"] * 0.5 - old_outro_sp["ox"]))
                                sy = int(round(H_out * 0.54 - old_outro_sp["oy"]))
                                _editorial_composite_premult_rgba_onto_rgb(frame_f32, old_outro_sp["rgba"], sx, sy, alpha_mul=sig_a)

                        # Clean linear intro fade-in from black (ZERO blur)
                        if fade_enabled and fade_in_sec > 0.05:
                            eff_fi = min(0.45, fade_in_sec * 0.30) if intro_win else min(1.2, fade_in_sec)
                            if t < eff_fi:
                                frame_f32[:, bar_w:W_out - bar_w, :] *= np.float32(max(0.0, min(1.0, t / eff_fi)))

                        # Pure #000000 symmetrical 5.8% pillarboxes painted LAST (always razor-crisp pure black)
                        if bar_w > 0:
                            frame_f32[:, :bar_w, :] = 0.0
                            frame_f32[:, W_out - bar_w:, :] = 0.0
                    else:
                        # Modes 7–18: whip, crayon, kinescope, chrome80, holo3d, botanical, noir_rays, void_shatter, nebula_pts, cli_lowpoly, chalk_tunnel, alien_crt
                        _editorial_py_render_mode11_18_frame(
                            liquid_mode=liquid_mode,
                            frame_f32=frame_f32,
                            t=t,
                            ctx_obj=modes_ext_ctx,
                            chunk_state=chunk_state,
                            raw_active_rgb=cur_raw_rgb,
                        )

                    frame_u8 = np.clip(frame_f32 + np.float32(0.5), 0.0, 255.0).astype(np.uint8)

                c_proc.stdin.write(np.ascontiguousarray(frame_u8).tobytes())
                chunk_done[chunk_idx] = (f_idx - f_start) + 1

                if chunk_idx == 0 or (f_idx - f_start) % max(4, fps // 3) == 0 or f_idx == f_end - 1:
                    with prog_lock:
                        now_t = time.time()
                        if now_t - last_tel_t[0] >= 0.40 or sum(chunk_done) >= slice_frames_count:
                            last_tel_t[0] = now_t
                            tot_d = sum(chunk_done)
                            el = max(0.05, now_t - t0_render)
                            cfps = round(tot_d / el, 1)
                            pct = round(6.0 + (tot_d / float(slice_frames_count)) * 88.0, 1)
                            eta_s = round(max(0.0, (slice_frames_count - tot_d) / max(0.3, cfps)), 1)
                            job["pct"] = pct
                            job["current_fps"] = cfps
                            job["eta_sec"] = eta_s
                            job["stage"] = f"✨ رندرة {mode_lbl} ({len(chunk_ranges)} أجزاء | {tot_d}/{slice_frames_count}) — {cfps} FPS"
                            try:
                                emit_ass_tel(
                                    job_id=job_id, pct=pct, stage=job["stage"], current_fps=cfps,
                                    frame=tot_d, total_frames=slice_frames_count,
                                    active_chunk=chunk_idx + 1, total_chunks=len(chunk_ranges),
                                    elapsed_sec=round(el, 1), eta_sec=eta_s,
                                )
                            except Exception:
                                pass

            rc_c, err_c = _close_ffmpeg_pipe_session(c_proc, c_err_chunks, c_err_thread, cancel_kill=False, timeout=180)
            c_closed = True
            if rc_c != 0 or not c_mp4.is_file():
                raise RuntimeError(f"فشل ترميز جزء {mode_lbl} #{chunk_idx} (code={rc_c}): {err_c[-300:]}")
            chunk_files[chunk_idx] = c_mp4
        finally:
            if acq_nv:
                try:
                    nvenc_sem.release()
                except Exception:
                    pass
            if bg_vid_proc is not None:
                try:
                    if bg_vid_proc.stdout is not None:
                        bg_vid_proc.stdout.close()
                except Exception:
                    pass
                try:
                    bg_vid_proc.terminate()
                    bg_vid_proc.wait(timeout=3)
                except Exception:
                    try:
                        bg_vid_proc.kill()
                    except Exception:
                        pass
            if not c_closed:
                _close_ffmpeg_pipe_session(c_proc, c_err_chunks, c_err_thread, cancel_kill=True, timeout=10)

    try:
        if len(chunk_ranges) == 1:
            _render_style_chunk(0, slice_f0, slice_f1)
        else:
            with ThreadPoolExecutor(max_workers=len(chunk_ranges)) as st_pool:
                futs = [st_pool.submit(_render_style_chunk, ci, fs_i, fe_i) for (ci, fs_i, fe_i) in chunk_ranges]
                for fut in futs:
                    fut.result()
            if _is_job_cancelled(job):
                raise ClusterCancelledError("تم إيقاف عملية الرندرة بواسطة المستخدم")
            job["stage"] = f"🔗 تجميع أجزاء {mode_lbl} الـ {len(chunk_ranges)} بدون إعادة ضغط..."
            job["pct"] = 95.0
            with open(concat_txt, "w", encoding="utf-8") as cf:
                for ci in sorted(chunk_files.keys()):
                    cf.write(f"file '{str(chunk_files[ci].resolve())}'\n")
            rc_st, err_st = _run_cancellable_ffmpeg([
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-fflags", "+genpts", "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                "-c:v", "copy", "-an", "-movflags", "+faststart", str(tmp_vid),
            ], job=job, timeout=180.0)
            if _is_job_cancelled(job):
                raise ClusterCancelledError("تم إيقاف عملية الرندرة بواسطة المستخدم")
            if rc_st != 0 or not tmp_vid.is_file():
                raise RuntimeError(f"Style concat stitch failed: {(err_st or '')[-350:]}")

        if _is_job_cancelled(job):
            raise ClusterCancelledError("تم إيقاف عملية الرندرة بواسطة المستخدم")

        if bool(p.get("_cluster_video_only")) and is_cluster_slice:
            shutil.copy2(tmp_vid, out_dest)
        else:
            silent_wav = TMP_DIR / f"ed_silent_{job_id}.wav"
            mux_audio = audio_path
            if not mux_audio:
                rc_sw, err_sw = _run_cancellable_ffmpeg(
                    ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", f"{total_dur:.3f}", str(silent_wav)],
                    job=job, timeout=30.0,
                )
                if rc_sw != 0 or not silent_wav.is_file():
                    raise RuntimeError(f"Editorial silent wav failed: {(err_sw or '')[-250:]}")
                mux_audio = str(silent_wav)
            xp_finalize_mux(tmp_vid, mux_audio, out_dest, target_dur=total_dur, copy_video=True, job=job)
    finally:
        for cf_p in chunk_files.values():
            try:
                if Path(cf_p) != tmp_vid:
                    Path(cf_p).unlink(missing_ok=True)
            except Exception:
                pass
        for clean_f in (tmp_vid, concat_txt, norm_wav, TMP_DIR / f"ed_silent_{job_id}.wav", *bg_vid_tmp_files):
            try:
                Path(clean_f).unlink(missing_ok=True)
            except Exception:
                pass

    mirror_output_file(out_dest, out_name)
    rel_out = rel(out_dest)
    if rel_out not in job["files"]:
        job["files"].append(rel_out)
    job["output"] = rel_out
    job["pct"] = 100
    job["status"] = "done"
    total_elapsed = round(max(0.05, time.time() - t0_render), 1)
    avg_fps = round(slice_frames_count / total_elapsed, 1)
    job["stage"] = f"اكتملت رندرة {mode_lbl} بنجاح ✓ ({avg_fps} FPS)"
    job["log"].append(f"✓ تم إنتاج فيديو {mode_lbl}: {out_name} في {total_elapsed}s بمعدل {avg_fps} FPS")
    return str(out_dest)


def render_editorial_liquid_video(job: dict, p: dict) -> str:
    """
    Renders the Minimalist Editorial Lyric Video + Liquid Glass template with 1:1 visual parity:
    - Customizable background color/shade + blurred Cover Art / custom texture
    - 1:1 Square Cover Art Intro State Machine (Center Reveal 0.92->1.0 -> Split-Screen Shift 50%->74%)
    - Dual-Script Editorial Serif Typography (Latin letter-spacing + Arabic RTL ligatures with letter-spacing=0)
    - Deterministic Critically-Damped Vertical Roll + 0%->18%->82%->100% Vertical Alpha Mask
    - Kinetic Pattern Interrupts (Hard Cut 1.6x + symmetrical *******)
    - 2x Supersampled Active-Word Liquid Glass Shader (lens sweep + organic Simplex noise + CA + specular sheen)
    - Calibrated 35mm Post-FX (Halation >0.85 @ 0.10 + 24fps Monochromatic Luma Grain + 12% Optical Vignette)
    - Full-Frame Cinematic Style Modes (Modes 5–18): ethereal, old, whip, crayon, kinescope, chrome80,
      holo3d, botanical, noir_rays, void_shatter, nebula_pts, cli_lowpoly, chalk_tunnel, alien_crt
    Supports Local Multi-Core CPU, Google Colab GPU (PyTorch CUDA + NVENC), and Multi-Colab Cluster slices.
    """
    import numpy as np

    job_id = str(job.get("id") or ("ed_" + uuid.uuid4().hex[:8]))
    job["id"] = job_id
    job.setdefault("files", [])
    job.setdefault("log", [])

    cfg = dict(p.get("editorial_config") or {})
    quality = str(p.get("quality") or cfg.get("quality") or "1080p").lower()
    res_map = {
        "720p": (1280, 720),
        "1080p": (1920, 1080),
        "1440p": (2560, 1440),
        "4k": (3840, 2160),
    }
    W_out, H_out = res_map.get(quality, (1920, 1080))
    S = H_out / 1080.0
    fps = int(round(_xp_num(p.get("fps") if p.get("fps") is not None else cfg.get("fps"), 60.0, 24.0, 60.0)))
    preview = _xp_bool(p.get("preview", False))
    preview_sec = float(_xp_num(p.get("preview_sec") if p.get("preview_sec") is not None else cfg.get("previewSec"), 30.0, 1.0, 600.0))

    cues = _parse_editorial_cues(p, cfg)
    if cfg.get("autoVocalEntry", True) and cues:
        cfg["tVocalEntry"] = float(cues[0]["start"])

    # Resolve dual-script Editorial Serif fonts
    latin_font_path, arabic_font_path = _editorial_resolve_font_pair(cfg)
    job["log"].append(
        f"🔤 خطوط القالب: لاتيني={Path(latin_font_path).name if latin_font_path else 'default'} | عربي={Path(arabic_font_path).name if arabic_font_path else 'default'}"
    )

    # Resolve audio
    req_audio = str(p.get("audio") or p.get("audio_path") or cfg.get("audioFile") or "").strip()
    raw_audio_path = ""
    if req_audio:
        try:
            raw_audio_path = xp_resolve_exact_asset(req_audio) or ""
        except Exception:
            raw_audio_path = ""
        if not raw_audio_path:
            cand_rf = resolve_file(req_audio)
            if cand_rf and Path(cand_rf).is_file():
                raw_audio_path = cand_rf
            else:
                try:
                    cand_exp = Path(req_audio).expanduser()
                    if cand_exp.is_file():
                        raw_audio_path = str(cand_exp.resolve())
                except Exception:
                    pass
    if req_audio and (not raw_audio_path or not Path(raw_audio_path).is_file()):
        raise FileNotFoundError(f"الملف الصوتي المحدد غير موجود: {req_audio}")

    max_cue_end = max((float(c.get("end") or 0.0) for c in cues), default=6.0) + 1.0
    aud_dur = 0.0
    norm_wav = TMP_DIR / f"ed_aud_{job_id}.wav"
    norm_wav.parent.mkdir(parents=True, exist_ok=True)
    audio_path = ""
    if raw_audio_path and Path(raw_audio_path).is_file():
        res_a = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(raw_audio_path), "-vn", "-acodec", "pcm_s16le", "-ar", "48000", "-ac", "2", str(norm_wav)],
            capture_output=True, text=True, timeout=90,
        )
        if res_a.returncode == 0 and norm_wav.is_file():
            audio_path = str(norm_wav)
            aud_dur = float(xp_probe_media(norm_wav).get("duration") or 0.0)

    total_dur = max(max_cue_end, aud_dur)
    if preview:
        total_dur = max(1.0, min(total_dur, preview_sec))
    global_total_frames = max(1, int(round(total_dur * fps)))

    cluster_f_start = p.get("_cluster_frame_start")
    cluster_f_end = p.get("_cluster_frame_end")
    is_cluster_slice = (cluster_f_start is not None and cluster_f_end is not None)
    if is_cluster_slice:
        slice_f0 = max(0, min(global_total_frames - 1, int(cluster_f_start)))
        slice_f1 = max(slice_f0 + 1, min(global_total_frames, int(cluster_f_end)))
        slice_frames_count = slice_f1 - slice_f0
        c_idx_tag = int(p.get("_cluster_node_index") or 0)
        out_name = f"EditorialLiquid_{job_id}_cnode_{c_idx_tag:02d}.mp4"
    else:
        slice_f0 = 0
        slice_f1 = global_total_frames
        slice_frames_count = global_total_frames
        out_name = f"EditorialLiquid_{job_id}.mp4"

    try:
        import cv2 as _cv2
    except Exception:
        _cv2 = None

    use_cuda = False
    torch_mod = None
    try:
        import torch as _t
        if _t.cuda.is_available():
            use_cuda = True
            torch_mod = _t
    except Exception:
        pass

    # Dispatch ALL 14 dedicated full-frame cinematic style modes (Modes 5–18)
    req_liquid_mode = str(cfg.get("liquidMode") or p.get("liquid_mode") or "webgl").strip().lower()
    cfg["liquidMode"] = req_liquid_mode
    job["log"].append(
        f"🎨 النمط المحدد للرندرة: {req_liquid_mode}"
        + (f" — {_EDITORIAL_STYLE_MODE_LABELS[req_liquid_mode]}" if req_liquid_mode in _EDITORIAL_STYLE_MODE_LABELS else " (Editorial Split-Screen)")
    )
    if req_liquid_mode in _EDITORIAL_EXTENDED_STYLE_MODES:
        return _render_editorial_fullframe_style_video(
            job=job,
            p=p,
            cfg=cfg,
            liquid_mode=req_liquid_mode,
            W_out=W_out,
            H_out=H_out,
            fps=fps,
            cues=cues,
            audio_path=audio_path,
            norm_wav=norm_wav,
            total_dur=total_dur,
            slice_f0=slice_f0,
            slice_f1=slice_f1,
            slice_frames_count=slice_frames_count,
            is_cluster_slice=is_cluster_slice,
            out_name=out_name,
            quality=quality,
            use_cuda=use_cuda,
            _cv2=_cv2,
        )

    job["stage"] = "✨ تجهيز المسرح التحريري، الغلاف المربع 1:1، وتخطيط الكلمات..."
    emit_ass_tel(job_id=job_id, stage=job["stage"], pct=6.0, frame=0, total_frames=slice_frames_count)

    # Prepare square 1:1 Cover Art (Static Image OR Muted Video OR Animated Image: GIF/WebP/APNG/AVIF) + Background Layer
    cover_spec = str(cfg.get("coverImage") or p.get("visual") or "").strip()
    cover_vid_spec = str(cfg.get("coverVideo") or "").strip()
    cover_vid_local = _editorial_resolve_media_path(cover_vid_spec) if cover_vid_spec else ""
    cover_img_local = _editorial_resolve_media_path(cover_spec) if cover_spec else ""
    cover_media_probe = None
    if cover_vid_local:
        cover_media_probe = _editorial_probe_cover_media(cover_vid_local)
        if cover_media_probe.get("kind") == "image":
            # Static image mistakenly passed in coverVideo -> treat cleanly as static image
            cover_img_local = cover_vid_local
            cover_spec = cover_vid_spec
            cover_vid_local = ""
    elif cover_img_local:
        cand_probe = _editorial_probe_cover_media(cover_img_local)
        if cand_probe.get("kind") in ("video", "animated_image"):
            cover_vid_local = cover_img_local
            cover_vid_spec = cover_spec
            cover_media_probe = cand_probe
    cov_vid_prepared_path = ""
    cov_vid_tmp_files = []
    cov_vid_side = max(16, int(round(H_out * 0.58 / 2.0) * 2))
    cov_base_side_px = max(512, int(round(H_out * 0.62)))
    cover_sq_rgb = None
    cov_vid_speed = float(_xp_num(cfg.get("coverVideoSpeed"), 1.0, 0.20, 4.00))
    cov_vid_bright = float(_xp_num(cfg.get("coverVideoBrightness"), 1.0, 0.25, 2.00))
    cov_vid_contrast = float(_xp_num(cfg.get("coverVideoContrast"), 1.0, 0.40, 2.00))
    cov_vid_sat = float(_xp_num(cfg.get("coverVideoSaturation"), 1.0, 0.00, 2.20))
    if cover_vid_local:
        cov_vid_prepared_path, cov_vid_first_rgb, cov_vid_tmp_files = _editorial_prepare_cover_video_asset(
            cover_vid_local,
            cov_vid_side,
            fps,
            total_dur,
            job_id,
            job,
            probe_info=cover_media_probe,
            speed=cov_vid_speed,
            brightness=cov_vid_bright,
            contrast=cov_vid_contrast,
            saturation=cov_vid_sat,
        )
        if cov_vid_first_rgb is not None:
            cover_sq_rgb = _editorial_crop_square_rgb(cov_vid_first_rgb, cov_base_side_px)
    if cover_sq_rgb is None:
        cover_raw = _editorial_load_image_rgb(cover_img_local or cover_spec) if (cover_img_local or cover_spec) else None
        if cover_raw is not None:
            cover_sq_rgb = _editorial_crop_square_rgb(cover_raw, cov_base_side_px)
        else:
            cover_sq_rgb = _editorial_create_default_cover(cov_base_side_px, latin_font_path=latin_font_path)
    use_cover_video = bool(cov_vid_prepared_path and Path(cov_vid_prepared_path).is_file())

    # Build ambient background from clean cover (unaffected by square overlay/frame or cover video grading)
    bg_source_rgb = cover_sq_rgb
    if use_cover_video and (abs(cov_vid_bright - 1.0) > 1e-3 or abs(cov_vid_contrast - 1.0) > 1e-3 or abs(cov_vid_sat - 1.0) > 1e-3):
        raw_bg_cov = _editorial_load_image_rgb(cover_vid_local)
        if raw_bg_cov is not None:
            bg_source_rgb = _editorial_crop_square_rgb(raw_bg_cov, cov_base_side_px)

    custom_bg_spec = str(cfg.get("bgTexture") or "").strip()
    custom_bg_rgb = _editorial_load_image_rgb(custom_bg_spec) if custom_bg_spec else None
    bg_rgb_u8 = _editorial_build_background(W_out, H_out, cfg, bg_source_rgb, custom_bg_rgb)
    bg_rgb_f32 = bg_rgb_u8.astype(np.float32)

    bg_hex = _editorial_normalize_hex(cfg.get("bgColor") or "#050507", "#050507")
    bg_luma = _editorial_rel_luma(bg_hex)
    cov_shadow_str = float(_xp_num(cfg.get("coverShadowStrength"), 1.0, 0.0, 1.5))

    # Optional Real Glass / Plastic Cover Overlay (OFF by default when coverOverlayId == 'none')
    cov_overlay_id = str(cfg.get("coverOverlayId") or "none").strip()
    cov_overlay_file = str(cfg.get("coverOverlayFile") or "").strip()
    cov_overlay_op = float(_xp_num(cfg.get("coverOverlayOpacity"), 0.72, 0.0, 1.0))
    cov_overlay_blend = str(cfg.get("coverOverlayBlend") or "auto").strip().lower()
    cov_overlay_rgba = None
    if cov_overlay_id.lower() not in ("", "none") and cov_overlay_op > 0.005:
        ov_resolved_file, ov_default_blend = _editorial_resolve_overlay_spec(cov_overlay_id, cov_overlay_file)
        if cov_overlay_blend in ("", "auto"):
            cov_overlay_blend = ov_default_blend
        if ov_resolved_file:
            cov_overlay_rgba = _editorial_load_overlay_rgba(ov_resolved_file)
            if cov_overlay_rgba is not None:
                job["log"].append(
                    f"✨ غلاف الغلاف الزجاجي/البلاستيكي: {cov_overlay_id} (مزج={cov_overlay_blend} • شفافية={int(round(cov_overlay_op * 100))}%)"
                )

    # Optional Luxury / Animated Physics Square Cover Frame (OFF by default when coverFrameStyle == 'none')
    cov_frame_style = str(cfg.get("coverFrameStyle") or "none").strip()
    has_cover_frame = cov_frame_style.lower() not in ("", "none")
    is_anim_physics_frame = has_cover_frame and _editorial_is_animated_physics_frame(cov_frame_style)
    cov_frame_asset_rgba = None
    cov_frame_anim_seq = None
    if has_cover_frame:
        cov_frame_file = str(cfg.get("coverFrameFile") or "").strip()
        if (not is_anim_physics_frame) and (cov_frame_style.startswith("asset_") or cov_frame_style == "custom" or cov_frame_file):
            fr_resolved_file = _editorial_resolve_frame_spec(cov_frame_style, cov_frame_file)
            if fr_resolved_file:
                cov_frame_anim_seq = _editorial_load_animated_frame_sequence(fr_resolved_file)
                if cov_frame_anim_seq is None:
                    cov_frame_asset_rgba = _editorial_load_overlay_rgba(fr_resolved_file)
        if is_anim_physics_frame:
            job["log"].append(
                f"🌊 إطار الغلاف الفيزيائي المتحرك: {cov_frame_style} (لون={cfg.get('coverFrameColor', '#CBD5E1')} • سماكة={float(_xp_num(cfg.get('coverFrameWidth'), 1.0, 0.5, 2.2)):.2f}x • سرعة={float(_xp_num(cfg.get('coverFrameSpeed'), 1.0, 0.25, 2.5)):.2f}x • كثافة={int(round(float(_xp_num(cfg.get('coverFrameDensity'), 1.0, 0.3, 2.0)) * 100))}% • امتداد الجدار={int(round(float(_xp_num(cfg.get('coverFrameWallReach'), 1.0, 0.2, 1.0)) * 100))}%)"
            )
        elif cov_frame_anim_seq is not None:
            job["log"].append(
                f"🎞️ إطار الغلاف المتحرك المخصص: {cov_frame_style} ({len(cov_frame_anim_seq[0])} إطار @ {cov_frame_anim_seq[1]:.1f}fps)"
            )
        else:
            job["log"].append(
                f"🖼️ إطار الغلاف المربع: {cov_frame_style} (لون={cfg.get('coverFrameColor', '#D4AF37')} • سماكة={float(_xp_num(cfg.get('coverFrameWidth'), 1.0, 0.5, 2.2)):.2f}x • توهج={int(round(float(_xp_num(cfg.get('coverFrameGlow'), 0.85, 0.0, 1.5)) * 100))}%)"
            )
    has_dynamic_cover_frame = bool(is_anim_physics_frame or cov_frame_anim_seq is not None)

    # Optional Audio-Reactive Cover Unit FX (Avee Engine — OFF by default; affects ONLY the 1:1 cover square + overlay + frame)
    cover_beat_req = _xp_bool(cfg.get("coverBeatEnabled", False))
    cover_beat_on = False
    beat_shaped_curve = None
    beat_sample_fps = 60
    cover_beat_aura_cache = {}
    beat_aura_hex = _editorial_normalize_hex(
        cfg.get("coverFrameColor") if has_cover_frame else (cfg.get("coverBeatGlowColor") or "#D6B882"),
        "#D6B882",
    )
    if cover_beat_req:
        beat_src_audio = (
            raw_audio_path
            if (raw_audio_path and Path(raw_audio_path).is_file())
            else audio_path
        )
        if beat_src_audio and Path(beat_src_audio).is_file():
            try:
                beat_data = _editorial_analyze_audio_beats(
                    beat_src_audio, sample_fps=60, use_cuda=use_cuda, torch_mod=torch_mod
                )
                if (not beat_data or not beat_data.get("ok")) and audio_path and audio_path != beat_src_audio and Path(audio_path).is_file():
                    beat_data = _editorial_analyze_audio_beats(
                        audio_path, sample_fps=60, use_cuda=use_cuda, torch_mod=torch_mod
                    )
                if beat_data and beat_data.get("ok"):
                    beat_shaped_curve = _editorial_build_beat_shaped_curve(beat_data, cfg)
                    beat_sample_fps = int(beat_data.get("fps") or 60)
                    cover_beat_on = bool(beat_shaped_curve is not None and len(beat_shaped_curve) > 1)
                    if cover_beat_on:
                        b_meth = str(cfg.get("coverBeatMethod") or "bass").strip().lower()
                        b_int = float(_xp_num(cfg.get("coverBeatIntensity"), 1.0, 0.05, 2.50))
                        b_zmode = str(cfg.get("coverBeatZoomMode") or "unit").strip().lower()
                        b_eng = "CUDA GPU STFT" if (use_cuda and torch_mod is not None) else "NumPy CPU STFT"
                        job["log"].append(
                            f"⚡ [Beat-Reactive Cover] تفعيل التفاعل الإيقاعي لمربع الغلاف 1:1 فقط ({b_eng} | النمط={b_meth} | الشدة={b_int:.2f}x | التكبير={b_zmode})"
                        )
            except Exception as ex_beat:
                job["log"].append(f"⚠ تعذر تحليل إيقاع الصوت لمربع الغلاف (سيستمر الغلاف بدون نبض): {ex_beat}")
        else:
            job["log"].append("ℹ تأثيرات إيقاع الغلاف مفعّلة ولكن لا يوجد ملف صوتي محدد — سيتم الرندرة بدون نبض إيقاعي.")

    cover_sq_display_rgb = cover_sq_rgb
    if (not use_cover_video) and cov_overlay_rgba is not None:
        ov_disp_f32 = _editorial_resize_overlay_f32(cov_overlay_rgba, cover_sq_rgb.shape[0], cv2_mod=_cv2)
        cover_sq_display_rgb = _editorial_apply_cover_overlay(cover_sq_rgb, ov_disp_f32, cov_overlay_blend, cov_overlay_op)

    # Pre-bake steady-state background + final right-positioned Cover Art (used for 95%+ of song frames when beat FX is OFF)
    steady_t = max(
        total_dur,
        float(_xp_num(cfg.get("tIntroStart"), 0.0, 0.0, 30.0)) + float(_xp_num(cfg.get("revealDuration"), 1.2, 0.15, 5.0)) + 10.0,
        float(_xp_num(cfg.get("tVocalEntry"), 2.4, 0.0, 120.0)) + 10.0,
        60.0,
    )
    final_sm = _editorial_state_machine(steady_t, cfg)
    final_side = max(16, int(round(H_out * 0.58 * final_sm["cover_scale"])))
    final_cov_cx = int(round(final_sm["cover_x_norm"] * W_out))
    final_cov_cy = int(round(final_sm["cover_y_norm"] * H_out))
    final_cov_x0 = final_cov_cx - final_side // 2
    final_cov_y0 = final_cov_cy - final_side // 2
    final_vid_rim_sp = None
    cover_vid_layer_cache = {}
    cover_overlay_size_cache = {}
    cover_frame_size_cache = {}
    final_overlay_f32 = (
        _editorial_resize_overlay_f32(cov_overlay_rgba, final_side, cv2_mod=_cv2)
        if (use_cover_video and cov_overlay_rgba is not None)
        else None
    )
    final_frame_tuple = (
        _editorial_render_cover_frame_layer(final_side, cfg, bg_luma, S, cov_frame_asset_rgba)
        if (has_cover_frame and not has_dynamic_cover_frame)
        else None
    )
    if cover_beat_on:
        steady_stage_f32 = bg_rgb_f32
    elif use_cover_video:
        f_sh_sp, final_vid_rim_sp, f_sh_ox, f_sh_oy = _editorial_render_cover_shadow_rim_layers(
            final_side, cov_shadow_str, bg_luma, S
        )
        steady_stage_f32 = bg_rgb_f32.copy()
        _editorial_composite_premult_rgba_onto_rgb(
            steady_stage_f32, f_sh_sp, final_cov_cx - f_sh_ox, final_cov_cy - f_sh_oy, alpha_mul=1.0
        )
    else:
        final_cov_sp, final_ox, final_oy = _editorial_render_cover_sprite(cover_sq_display_rgb, final_side, cov_shadow_str, bg_luma, S)
        steady_stage_f32 = bg_rgb_f32.copy()
        _editorial_composite_premult_rgba_onto_rgb(
            steady_stage_f32,
            final_cov_sp,
            final_cov_cx - final_ox,
            final_cov_cy - final_oy,
            alpha_mul=1.0,
        )
        if final_frame_tuple is not None:
            fb_sp, fg_sp, f_ox, f_oy = final_frame_tuple
            if fg_sp is None and fb_sp is not None:
                _editorial_composite_premult_rgba_onto_rgb(
                    steady_stage_f32, fb_sp, final_cov_cx - f_ox, final_cov_cy - f_oy, alpha_mul=1.0
                )

    # Pre-build Word-Level Layout + 2x Sprites + Deterministic Critically-Damped Spring Scroll Table
    sprite_cache = {}
    sprite_lock = threading.Lock()
    layout = _editorial_build_roll_layout(
        W_out, H_out, cues, cfg, latin_font_path, arabic_font_path, sprite_cache, sprite_lock, cv2_mod=_cv2
    )
    scroll_table = _editorial_build_scroll_table(layout["roll_lines"], total_dur, cfg)
    roll_lines = layout["roll_lines"]
    half_w = layout["half_w"]
    fs = layout["fs"]
    col_w = layout["col_w"]

    # Pre-rasterize Interrupt cues & flanking marker sprite once
    interrupt_cues = [c for c in cues if str(c.get("mode") or "roll").lower() == "interrupt"]
    lat_upper = _xp_bool(cfg.get("latinUppercase", True))
    int_scale = float(_xp_num(cfg.get("interruptScale"), 1.6, 1.1, 2.4))
    int_fs = fs * int_scale
    marker_txt = str(cfg.get("interruptMarker") if cfg.get("interruptMarker") is not None else "*******").strip()
    marker_cfg = dict(cfg)
    marker_cfg["latinLetterSpacingEm"] = 0.08
    marker_sp = None
    if marker_txt:
        marker_sp = _editorial_measure_and_rasterize_word(
            marker_txt, False, max(14.0, int_fs * 0.42), marker_cfg, latin_font_path, arabic_font_path, sprite_cache, sprite_lock, cv2_mod=_cv2
        )

    interrupt_prepared = []
    for ic in interrupt_cues:
        i_rtl = bool(_XP_HAS_ARABIC_CHARS_RX.search(str(ic.get("text") or "")))
        i_disp = str(ic.get("text") or "").strip()
        if (not i_rtl) and lat_upper:
            i_disp = i_disp.upper()
        i_cc = _editorial_get_interrupt_char_colors(ic, i_disp)
        i_sp = _editorial_measure_and_rasterize_word(
            i_disp, i_rtl, int_fs, cfg, latin_font_path, arabic_font_path, sprite_cache, sprite_lock, cv2_mod=_cv2, char_colors=i_cc
        )
        fit_sc = (col_w / float(i_sp["tw"])) if i_sp["tw"] > col_w else 1.0
        interrupt_prepared.append({
            "start": float(ic["start"]),
            "end": float(ic["end"]),
            "is_rtl": i_rtl,
            "disp": i_disp,
            "sprite": i_sp,
            "fit_scale": fit_sc,
        })

    # Precompute 1D Vertical Alpha Gradient Mask: 0%->18% (0->1), 18%->82% (1), 82%->100% (1->0)
    y_norm = np.linspace(0.0, 1.0, H_out, dtype=np.float32)
    v_mask = np.ones(H_out, dtype=np.float32)
    top_sel = y_norm < np.float32(0.18)
    bot_sel = y_norm > np.float32(0.82)
    v_mask[top_sel] = y_norm[top_sel] / np.float32(0.18)
    v_mask[bot_sel] = (np.float32(1.0) - y_norm[bot_sel]) / np.float32(0.18)
    v_mask_3d = v_mask[:, None, None]

    # Precompute Vignette & 35mm Monochromatic Luma Grain Sheet
    vig_str = float(_xp_num(cfg.get("vignetteStrength"), 0.12, 0.0, 0.55))
    vig_map, grain_sheet = _editorial_build_post_fx_tables(W_out, H_out, vig_str)

    # Resolve Master Fade In / Fade Out timing & pre-render 'Nordine GB' outro signature master
    fade_enabled = _xp_bool(cfg.get("fadeEnabled", True))
    if fade_enabled:
        auto_in_s, auto_out_s = _editorial_compute_smart_fade_durations(cues, total_dur)
        if cfg.get("fadeInSec") is None:
            cfg["fadeInSec"] = auto_in_s
        if cfg.get("fadeOutSec") is None:
            cfg["fadeOutSec"] = auto_out_s
        outro_sig_master = _editorial_build_outro_signature_master(
            W_out, H_out, cfg, latin_font_path, cv2_mod=_cv2
        )
        job["log"].append(
            f"🌓 تلاشي الدخول والخروج الشامل: دخول={float(_xp_num(cfg.get('fadeInSec'), auto_in_s, 0.0, 12.0)):.2f}s (Blur {float(_xp_num(cfg.get('fadeInBlurPx'), 32.0, 0.0, 80.0)):.0f}px ➔ 0px) | خروج={float(_xp_num(cfg.get('fadeOutSec'), auto_out_s, 0.0, 12.0)):.2f}s (شاشة بيضاء + Nordine GB)"
        )
    else:
        outro_sig_master = None

    # Pre-stage Post-FX tables to GPU VRAM if CUDA is available (Colab T4 / A100)
    vig_gpu = None
    grain_sheet_gpu = None
    outro_sig_gpu = None
    if use_cuda and torch_mod is not None:
        try:
            dev_gpu = torch_mod.device("cuda:0")
            vig_gpu = torch_mod.from_numpy(vig_map[:, :, 0].copy()).to(device=dev_gpu, dtype=torch_mod.float32).unsqueeze(0)
            grain_sheet_gpu = torch_mod.from_numpy(grain_sheet.copy()).to(device=dev_gpu, dtype=torch_mod.float32)
            if outro_sig_master is not None:
                outro_sig_gpu = torch_mod.from_numpy(outro_sig_master["mask_3d"][:, :, 0].copy()).to(device=dev_gpu, dtype=torch_mod.float32).unsqueeze(0)
            job["log"].append("⚡ [GPU Post-FX] تم تفعيل تسريع GPU CUDA لمعالجة Halation + 35mm Grain + Vignette")
        except Exception:
            vig_gpu = None
            grain_sheet_gpu = None
            outro_sig_gpu = None

    cover_sprite_cache = {}
    cover_cache_lock = threading.Lock()
    title_master = _editorial_build_song_title_master(
        W_out, H_out, cfg, latin_font_path, arabic_font_path, cv2_mod=_cv2
    )
    title_scale_cache = {}
    title_cache_lock = threading.Lock()
    steady_title_pair = (
        _editorial_get_scaled_song_title(
            title_master, final_sm["cover_scale"], title_scale_cache, title_cache_lock, cv2_mod=_cv2
        )
        if title_master is not None
        else None
    )
    inactive_op = float(_xp_num(cfg.get("inactiveOpacity"), 0.35, 0.08, 0.90))
    liquid_on = _xp_bool(cfg.get("liquidEnabled", True))
    liquid_mode = str(cfg.get("liquidMode") or "webgl").strip().lower()
    is_organic_liquid = (liquid_mode == "organic")
    is_crystal_liquid = (liquid_mode == "crystal")
    text_hex_norm = _editorial_normalize_hex(cfg.get("textColor") or "#F2EFE9", "#F2EFE9")
    tr_u8, tg_u8, tb_u8 = _editorial_hex_to_rgb(text_hex_norm)
    text_rgb_f32 = (tr_u8 / 255.0, tg_u8 / 255.0, tb_u8 / 255.0)
    radius_scale = float(_xp_num(cfg.get("liquidRadius"), 0.48, 0.15, 0.95)) / 0.48
    op_scale = inactive_op / 0.35
    op_inactive_line = max(0.05, min(0.90, 0.28 * op_scale))
    op_active_future = max(0.08, min(0.92, 0.42 * op_scale))
    op_active_past = max(0.10, min(0.95, 0.62 * op_scale))
    crys_op_inactive_line = max(0.05, min(0.90, 0.26 * op_scale))
    crys_op_active_future = max(0.08, min(0.92, 0.40 * op_scale))
    crys_op_active_past = max(0.10, min(0.95, 0.62 * op_scale))

    tmp_vid = TMP_DIR / f"ed_vid_only_{job_id}.mp4"
    out_dest = OUTPUTS / out_name
    out_dest.parent.mkdir(parents=True, exist_ok=True)
    concat_txt = TMP_DIR / f"ed_concat_{job_id}.txt"

    req_chunks = int(round(_xp_num(cfg.get("parallelChunks") or p.get("parallel_chunks"), 6.0, 1.0, 15.0)))
    cpu_cnt = max(1, int(os.cpu_count() or 2))
    if slice_frames_count < 40 or req_chunks <= 1:
        num_chunks = 1
    elif IS_COLAB or cpu_cnt <= 2:
        num_chunks = max(1, min(2, req_chunks, slice_frames_count // 24))
    else:
        num_chunks = max(1, min(15, req_chunks, cpu_cnt, slice_frames_count // 18))

    if num_chunks > 1 and _cv2 is not None:
        try:
            _cv2.setNumThreads(1)
        except Exception:
            pass

    v_enc = _get_verified_h264_encoder_args(
        quality=quality,
        fast_preset=True,
        gop=fps,
        log_fn=lambda msg: job["log"].append(msg),
    )
    uses_nvenc = any("nvenc" in str(x) for x in v_enc)
    nvenc_sem = threading.Semaphore(max(2, int(os.environ.get("ASS_NVENC_MAX_SESSIONS", "5"))))

    chunk_ranges = []
    base_len = slice_frames_count // num_chunks
    rem = slice_frames_count % num_chunks
    cur_f = slice_f0
    for k in range(num_chunks):
        cnt = base_len + (1 if k < rem else 0)
        if cnt > 0:
            chunk_ranges.append((k, cur_f, cur_f + cnt))
            cur_f += cnt

    chunk_files = {}
    chunk_done = [0] * len(chunk_ranges)
    prog_lock = threading.Lock()
    last_tel_t = [0.0]
    t0_render = time.time()
    dt = 1.0 / float(fps)

    job["total_chunks"] = len(chunk_ranges)
    liquid_mode_lbl = (
        "Crystal Meniscus (Drop)"
        if is_crystal_liquid
        else ("Organic Lens" if is_organic_liquid else ("SVG Filter" if liquid_mode == "svg" else "WebGL GLSL 2x"))
    )
    job["log"].append(
        f"✨ بدء رندرة Minimalist Editorial + Liquid Glass ({W_out}x{H_out} @ {fps}fps | النمط={liquid_mode_lbl} | الخلفية={bg_hex} | النص={cfg.get('textColor', '#F2EFE9')} | الأسطر={len(cues)} | {len(chunk_ranges)} أجزاء | {'GPU CUDA + NVENC' if (use_cuda or uses_nvenc) else 'Local Multi-Core CPU'})"
    )

    def _draw_dynamic_cover_frame(
        dst_f32: "np.ndarray",
        t_cur: float,
        cx_px: float,
        cy_px: float,
        side_px: int,
        op_mul: float,
        glow_breath: float,
        b_energy: float = 0.0,
    ):
        if op_mul <= 0.002:
            return
        if is_anim_physics_frame:
            _editorial_render_animated_physics_frame_onto_rgb(
                dst_f32, t_cur, cx_px, cy_px, side_px, cfg, bg_luma, S,
                alpha_mul=op_mul, beat_energy=b_energy, cv2_mod=_cv2,
            )
        elif cov_frame_anim_seq is not None:
            seq_frames, seq_fps = cov_frame_anim_seq
            if not seq_frames:
                return
            fr_idx = int(math.floor(max(0.0, t_cur) * seq_fps)) % len(seq_frames)
            ckey = ("animseq", side_px, fr_idx)
            with cover_cache_lock:
                fr_q = cover_frame_size_cache.get(ckey)
            if fr_q is None:
                fr_q = _editorial_render_cover_frame_layer(side_px, cfg, bg_luma, S, seq_frames[fr_idx])
                with cover_cache_lock:
                    if len(cover_frame_size_cache) > 192:
                        cover_frame_size_cache.clear()
                    cover_frame_size_cache[ckey] = fr_q
            fb_sp, fg_sp, f_ox, f_oy = fr_q
            if fg_sp is not None:
                _editorial_composite_premult_rgba_onto_rgb(
                    dst_f32, fg_sp, int(round(cx_px)) - f_ox, int(round(cy_px)) - f_oy,
                    alpha_mul=op_mul * min(1.0, glow_breath * (1.0 + b_energy * 0.65)),
                )
            if fb_sp is not None:
                _editorial_composite_premult_rgba_onto_rgb(
                    dst_f32, fb_sp, int(round(cx_px)) - f_ox, int(round(cy_px)) - f_oy,
                    alpha_mul=op_mul,
                )

    def _render_editorial_chunk(chunk_idx: int, f_start: int, f_end: int):
        c_mp4 = tmp_vid if len(chunk_ranges) == 1 else (TMP_DIR / f"ed_chunk_{job_id}_{chunk_idx:02d}.mp4")
        acq_nv = False
        eff_enc_args = list(v_enc)
        if uses_nvenc:
            acq_nv = nvenc_sem.acquire(blocking=False)
            if not acq_nv:
                eff_enc_args = get_smart_gpu_encoder_args(codec="h264", quality=quality, force_cpu=True, fast_preset=True, gop=fps, threads=2)

        vf_args = [] if acq_nv else ["-vf", "scale=out_color_matrix=bt709"]
        c_cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-vcodec", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{W_out}x{H_out}", "-r", str(fps), "-i", "-",
            *vf_args,
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "iec61966-2-1",
            "-an", *eff_enc_args,
            "-bf", "0", "-sc_threshold", "0", "-video_track_timescale", "90000",
            "-movflags", "+faststart", str(c_mp4),
        ]
        c_proc, c_err_chunks, c_err_thread = _spawn_ffmpeg_pipe_session(c_cmd)
        c_closed = False
        lyric_buf = np.zeros((H_out, half_w, 4), dtype=np.float32)

        cov_vid_proc = None
        cov_vid_frame_bytes = cov_vid_side * cov_vid_side * 3
        cov_vid_last_rgb = None
        if use_cover_video:
            ss_sec = max(0.0, float(f_start) * dt)
            n_need = max(1, int(f_end - f_start))
            cv_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-ss", f"{ss_sec:.6f}", "-i", str(cov_vid_prepared_path),
                "-an", "-sn", "-dn", "-frames:v", str(n_need),
                "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
            ]
            cov_vid_proc = subprocess.Popen(
                cv_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=cov_vid_frame_bytes * 2
            )

        def _read_exact_cover_frame(stream_obj, n_bytes: int):
            if stream_obj is None:
                return None
            buf = bytearray()
            while len(buf) < n_bytes:
                chunk = stream_obj.read(n_bytes - len(buf))
                if not chunk:
                    return None
                buf.extend(chunk)
            return bytes(buf)

        # Optional CUDA stream for GPU Post-FX
        gpu_stream = None
        if use_cuda and torch_mod is not None and vig_gpu is not None and grain_sheet_gpu is not None:
            gpu_stream = torch_mod.cuda.Stream(device=torch_mod.device("cuda:0"))

        bloom_int = float(_xp_num(cfg.get("bloomIntensity"), 0.10, 0.0, 0.6))
        bloom_thr = float(_xp_num(cfg.get("bloomThreshold"), 0.85, 0.5, 0.99))
        grain_op = float(_xp_num(cfg.get("grainOpacity"), 0.045, 0.0, 0.20))
        grain_fps = max(1, int(round(_xp_num(cfg.get("grainFps"), 24.0, 12.0, 60.0))))
        g_soft = str(cfg.get("grainBlendMode") or "overlay").strip().lower() == "soft_light"

        try:
            for f_idx in range(f_start, f_end):
                if _is_job_cancelled(job):
                    raise ClusterCancelledError("تم إيقاف عملية الرندرة بواسطة المستخدم")

                t = f_idx * dt
                sm = _editorial_state_machine(t, cfg)
                fade_st = _editorial_compute_master_fade_state(t, total_dur, cfg) if fade_enabled else None

                # 1. Base Background + Square Cover Art (Image OR Muted Cover Video / Animated Image)
                #    + Optional Audio-Reactive Beat FX strictly isolated to the 1:1 Cover Unit (Cover + Overlay + Frame)
                frame_glow_breath = (0.86 + 0.14 * math.sin(t * 2.2)) if has_cover_frame else 1.0
                beat_st = (
                    _editorial_sample_beat_state(t, beat_shaped_curve, beat_sample_fps, cfg, H_out)
                    if cover_beat_on
                    else None
                )
                cov_frame_rgb = None
                if use_cover_video:
                    if cov_vid_proc is not None and cov_vid_proc.stdout is not None:
                        raw_b = _read_exact_cover_frame(cov_vid_proc.stdout, cov_vid_frame_bytes)
                        if raw_b and len(raw_b) == cov_vid_frame_bytes:
                            cov_frame_rgb = np.frombuffer(raw_b, dtype=np.uint8).reshape((cov_vid_side, cov_vid_side, 3))
                            cov_vid_last_rgb = cov_frame_rgb
                    if cov_frame_rgb is None:
                        cov_frame_rgb = cov_vid_last_rgb if cov_vid_last_rgb is not None else cover_sq_rgb

                if beat_st is not None:
                    # Beat-reactive cover unit path: background remains completely untouched;
                    # ONLY the 1:1 cover square (artwork/video + overlay + luxury frame + aura) reacts.
                    frame_f32 = bg_rgb_f32.copy()
                    if sm["cover_opacity"] > 0.002:
                        eff_cov_scale = sm["cover_scale"] * beat_st["unit_scale"]
                        side_q = max(16, int(round(H_out * 0.58 * eff_cov_scale / 2.0) * 2))
                        c_cx = int(round(sm["cover_x_norm"] * W_out + beat_st["dx_px"]))
                        c_cy = int(round(sm["cover_y_norm"] * H_out + beat_st["dy_px"]))
                        c_x0 = c_cx - side_q // 2
                        c_y0 = c_cy - side_q // 2

                        # A) Reactive beat aura halo strictly behind the cover square
                        if beat_st["glow_strength"] > 0.008:
                            with cover_cache_lock:
                                au_hit = cover_beat_aura_cache.get(side_q)
                            if au_hit is None:
                                au_hit = _editorial_render_beat_aura_sprite(side_q, beat_aura_hex, S)
                                with cover_cache_lock:
                                    if len(cover_beat_aura_cache) > 96:
                                        cover_beat_aura_cache.clear()
                                    cover_beat_aura_cache[side_q] = au_hit
                            au_sp, au_ox, au_oy = au_hit
                            au_alpha = min(1.0, sm["cover_opacity"] * min(1.0, beat_st["glow_strength"]))
                            _editorial_composite_premult_rgba_onto_rgb(
                                frame_f32, au_sp, c_cx - au_ox, c_cy - au_oy, alpha_mul=au_alpha
                            )
                            if beat_st["glow_strength"] > 0.95:
                                extra_au = min(0.55, (beat_st["glow_strength"] - 0.95) * 0.65) * sm["cover_opacity"]
                                if extra_au > 0.01:
                                    _editorial_composite_premult_rgba_onto_rgb(
                                        frame_f32, au_sp, c_cx - au_ox, c_cy - au_oy, alpha_mul=extra_au
                                    )

                        # B) Cover drop shadow & default 1px rim layers
                        with cover_cache_lock:
                            v_hit = cover_vid_layer_cache.get(side_q)
                        if v_hit is None:
                            v_hit = _editorial_render_cover_shadow_rim_layers(side_q, cov_shadow_str, bg_luma, S)
                            with cover_cache_lock:
                                if len(cover_vid_layer_cache) > 96:
                                    cover_vid_layer_cache.clear()
                                cover_vid_layer_cache[side_q] = v_hit
                        sh_sp, rim_sp, sh_ox, sh_oy = v_hit
                        _editorial_composite_premult_rgba_onto_rgb(
                            frame_f32, sh_sp, c_cx - sh_ox, c_cy - sh_oy, alpha_mul=sm["cover_opacity"]
                        )

                        # C) Cover image/video with optional inner beat zoom + active overlay + beat brightness/saturation pulse
                        src_cov_rgb = cov_frame_rgb if use_cover_video else cover_sq_rgb
                        if cov_overlay_rgba is not None:
                            cov_resized = _editorial_apply_cover_beat_zoom_and_grade(
                                src_cov_rgb,
                                side_q,
                                inner_zoom=beat_st["inner_zoom"],
                                bright_mul=1.0,
                                sat_mul=1.0,
                                cv2_mod=_cv2,
                                use_cuda=bool(gpu_stream is not None),
                                torch_mod=torch_mod if gpu_stream is not None else None,
                            )
                            with cover_cache_lock:
                                ov_q = cover_overlay_size_cache.get(side_q)
                            if ov_q is None:
                                ov_q = _editorial_resize_overlay_f32(cov_overlay_rgba, side_q, cv2_mod=_cv2)
                                with cover_cache_lock:
                                    if len(cover_overlay_size_cache) > 96:
                                        cover_overlay_size_cache.clear()
                                    cover_overlay_size_cache[side_q] = ov_q
                            cov_resized = _editorial_apply_cover_overlay(cov_resized, ov_q, cov_overlay_blend, cov_overlay_op)
                            if beat_st["bright_mul"] > 1.002 or beat_st["sat_mul"] > 1.002:
                                cov_resized = _editorial_apply_cover_beat_zoom_and_grade(
                                    cov_resized,
                                    side_q,
                                    inner_zoom=1.0,
                                    bright_mul=beat_st["bright_mul"],
                                    sat_mul=beat_st["sat_mul"],
                                    cv2_mod=_cv2,
                                    use_cuda=bool(gpu_stream is not None),
                                    torch_mod=torch_mod if gpu_stream is not None else None,
                                )
                        else:
                            cov_resized = _editorial_apply_cover_beat_zoom_and_grade(
                                src_cov_rgb,
                                side_q,
                                inner_zoom=beat_st["inner_zoom"],
                                bright_mul=beat_st["bright_mul"],
                                sat_mul=beat_st["sat_mul"],
                                cv2_mod=_cv2,
                                use_cuda=bool(gpu_stream is not None),
                                torch_mod=torch_mod if gpu_stream is not None else None,
                            )
                        _editorial_composite_cover_rgb_onto_frame(frame_f32, cov_resized, c_x0, c_y0, alpha_mul=sm["cover_opacity"])

                        # D) Luxury / Animated Physics cover frame (or 1px rim) pulsing & glowing in lockstep with the cover square
                        if not has_cover_frame:
                            _editorial_composite_premult_rgba_onto_rgb(frame_f32, rim_sp, c_x0, c_y0, alpha_mul=sm["cover_opacity"])
                        elif has_dynamic_cover_frame:
                            _draw_dynamic_cover_frame(
                                frame_f32, t, c_cx, c_cy, side_q, sm["cover_opacity"], frame_glow_breath,
                                b_energy=float(beat_st.get("energy", beat_st.get("glow_strength", 0.0))),
                            )
                        else:
                            with cover_cache_lock:
                                fr_q = cover_frame_size_cache.get(side_q)
                            if fr_q is None:
                                fr_q = _editorial_render_cover_frame_layer(side_q, cfg, bg_luma, S, cov_frame_asset_rgba)
                                with cover_cache_lock:
                                    if len(cover_frame_size_cache) > 96:
                                        cover_frame_size_cache.clear()
                                    cover_frame_size_cache[side_q] = fr_q
                            fb_sp, fg_sp, f_ox, f_oy = fr_q
                            if fg_sp is not None:
                                fg_boost = frame_glow_breath * (1.0 + beat_st["glow_strength"] * 0.85)
                                _editorial_composite_premult_rgba_onto_rgb(
                                    frame_f32, fg_sp, c_cx - f_ox, c_cy - f_oy, alpha_mul=sm["cover_opacity"] * min(1.0, fg_boost)
                                )
                                if fg_boost > 1.02:
                                    _editorial_composite_premult_rgba_onto_rgb(
                                        frame_f32, fg_sp, c_cx - f_ox, c_cy - f_oy, alpha_mul=sm["cover_opacity"] * min(0.75, fg_boost - 1.0)
                                    )
                            if fb_sp is not None:
                                _editorial_composite_premult_rgba_onto_rgb(
                                    frame_f32, fb_sp, c_cx - f_ox, c_cy - f_oy, alpha_mul=sm["cover_opacity"]
                                )
                elif use_cover_video:
                    if sm["is_steady"]:
                        frame_f32 = steady_stage_f32.copy()
                        if cov_frame_rgb.shape[0] != final_side or cov_frame_rgb.shape[1] != final_side:
                            if _cv2 is not None:
                                cov_resized = _cv2.resize(cov_frame_rgb, (final_side, final_side), interpolation=_cv2.INTER_AREA if final_side < cov_frame_rgb.shape[0] else _cv2.INTER_LINEAR)
                            else:
                                from PIL import Image as _PILImg
                                cov_resized = np.asarray(_PILImg.fromarray(cov_frame_rgb, mode="RGB").resize((final_side, final_side), _PILImg.Resampling.BILINEAR), dtype=np.uint8)
                        else:
                            cov_resized = cov_frame_rgb
                        if final_overlay_f32 is not None:
                            cov_resized = _editorial_apply_cover_overlay(cov_resized, final_overlay_f32, cov_overlay_blend, cov_overlay_op)
                        _editorial_composite_cover_rgb_onto_frame(frame_f32, cov_resized, final_cov_x0, final_cov_y0, alpha_mul=1.0)
                        if final_vid_rim_sp is not None and not has_cover_frame:
                            _editorial_composite_premult_rgba_onto_rgb(frame_f32, final_vid_rim_sp, final_cov_x0, final_cov_y0, alpha_mul=1.0)
                        if has_dynamic_cover_frame:
                            _draw_dynamic_cover_frame(frame_f32, t, final_cov_cx, final_cov_cy, final_side, 1.0, frame_glow_breath, b_energy=0.0)
                        elif final_frame_tuple is not None:
                            fb_sp, fg_sp, f_ox, f_oy = final_frame_tuple
                            if fg_sp is not None:
                                _editorial_composite_premult_rgba_onto_rgb(frame_f32, fg_sp, final_cov_cx - f_ox, final_cov_cy - f_oy, alpha_mul=frame_glow_breath)
                            if fb_sp is not None:
                                _editorial_composite_premult_rgba_onto_rgb(frame_f32, fb_sp, final_cov_cx - f_ox, final_cov_cy - f_oy, alpha_mul=1.0)
                    else:
                        frame_f32 = bg_rgb_f32.copy()
                        if sm["cover_opacity"] > 0.002:
                            side_q = max(16, int(round(H_out * 0.58 * sm["cover_scale"] / 2.0) * 2))
                            with cover_cache_lock:
                                v_hit = cover_vid_layer_cache.get(side_q)
                            if v_hit is None:
                                v_hit = _editorial_render_cover_shadow_rim_layers(side_q, cov_shadow_str, bg_luma, S)
                                with cover_cache_lock:
                                    if len(cover_vid_layer_cache) > 96:
                                        cover_vid_layer_cache.clear()
                                    cover_vid_layer_cache[side_q] = v_hit
                            sh_sp, rim_sp, sh_ox, sh_oy = v_hit
                            c_cx = int(round(sm["cover_x_norm"] * W_out))
                            c_cy = int(round(sm["cover_y_norm"] * H_out))
                            c_x0 = c_cx - side_q // 2
                            c_y0 = c_cy - side_q // 2
                            _editorial_composite_premult_rgba_onto_rgb(
                                frame_f32, sh_sp, c_cx - sh_ox, c_cy - sh_oy, alpha_mul=sm["cover_opacity"]
                            )
                            if cov_frame_rgb.shape[0] != side_q or cov_frame_rgb.shape[1] != side_q:
                                if _cv2 is not None:
                                    cov_resized = _cv2.resize(cov_frame_rgb, (side_q, side_q), interpolation=_cv2.INTER_AREA if side_q < cov_frame_rgb.shape[0] else _cv2.INTER_LINEAR)
                                else:
                                    from PIL import Image as _PILImg
                                    cov_resized = np.asarray(_PILImg.fromarray(cov_frame_rgb, mode="RGB").resize((side_q, side_q), _PILImg.Resampling.BILINEAR), dtype=np.uint8)
                            else:
                                cov_resized = cov_frame_rgb
                            if cov_overlay_rgba is not None:
                                with cover_cache_lock:
                                    ov_q = cover_overlay_size_cache.get(side_q)
                                if ov_q is None:
                                    ov_q = _editorial_resize_overlay_f32(cov_overlay_rgba, side_q, cv2_mod=_cv2)
                                    with cover_cache_lock:
                                        if len(cover_overlay_size_cache) > 64:
                                            cover_overlay_size_cache.clear()
                                        cover_overlay_size_cache[side_q] = ov_q
                                cov_resized = _editorial_apply_cover_overlay(cov_resized, ov_q, cov_overlay_blend, cov_overlay_op)
                            _editorial_composite_cover_rgb_onto_frame(frame_f32, cov_resized, c_x0, c_y0, alpha_mul=sm["cover_opacity"])
                            if not has_cover_frame:
                                _editorial_composite_premult_rgba_onto_rgb(frame_f32, rim_sp, c_x0, c_y0, alpha_mul=sm["cover_opacity"])
                            elif has_dynamic_cover_frame:
                                _draw_dynamic_cover_frame(frame_f32, t, c_cx, c_cy, side_q, sm["cover_opacity"], frame_glow_breath, b_energy=0.0)
                            else:
                                with cover_cache_lock:
                                    fr_q = cover_frame_size_cache.get(side_q)
                                if fr_q is None:
                                    fr_q = _editorial_render_cover_frame_layer(side_q, cfg, bg_luma, S, cov_frame_asset_rgba)
                                    with cover_cache_lock:
                                        if len(cover_frame_size_cache) > 64:
                                            cover_frame_size_cache.clear()
                                        cover_frame_size_cache[side_q] = fr_q
                                fb_sp, fg_sp, f_ox, f_oy = fr_q
                                if fg_sp is not None:
                                    _editorial_composite_premult_rgba_onto_rgb(frame_f32, fg_sp, c_cx - f_ox, c_cy - f_oy, alpha_mul=sm["cover_opacity"] * frame_glow_breath)
                                if fb_sp is not None:
                                    _editorial_composite_premult_rgba_onto_rgb(frame_f32, fb_sp, c_cx - f_ox, c_cy - f_oy, alpha_mul=sm["cover_opacity"])
                elif sm["is_steady"]:
                    frame_f32 = steady_stage_f32.copy()
                    if has_dynamic_cover_frame:
                        _draw_dynamic_cover_frame(frame_f32, t, final_cov_cx, final_cov_cy, final_side, 1.0, frame_glow_breath, b_energy=0.0)
                    elif final_frame_tuple is not None:
                        fb_sp, fg_sp, f_ox, f_oy = final_frame_tuple
                        if fg_sp is not None:
                            _editorial_composite_premult_rgba_onto_rgb(frame_f32, fg_sp, final_cov_cx - f_ox, final_cov_cy - f_oy, alpha_mul=frame_glow_breath)
                        if fb_sp is not None and fg_sp is not None:
                            _editorial_composite_premult_rgba_onto_rgb(frame_f32, fb_sp, final_cov_cx - f_ox, final_cov_cy - f_oy, alpha_mul=1.0)
                else:
                    frame_f32 = bg_rgb_f32.copy()
                    if sm["cover_opacity"] > 0.002:
                        side_q = max(16, int(round(H_out * 0.58 * sm["cover_scale"] / 2.0) * 2))
                        with cover_cache_lock:
                            c_hit = cover_sprite_cache.get(side_q)
                        if c_hit is None:
                            c_hit = _editorial_render_cover_sprite(cover_sq_display_rgb, side_q, cov_shadow_str, bg_luma, S)
                            with cover_cache_lock:
                                if len(cover_sprite_cache) > 96:
                                    cover_sprite_cache.clear()
                                cover_sprite_cache[side_q] = c_hit
                        c_sp, ox, oy = c_hit
                        c_cx = int(round(sm["cover_x_norm"] * W_out))
                        c_cy = int(round(sm["cover_y_norm"] * H_out))
                        _editorial_composite_premult_rgba_onto_rgb(
                            frame_f32,
                            c_sp,
                            c_cx - ox,
                            c_cy - oy,
                            alpha_mul=sm["cover_opacity"],
                        )
                        if has_dynamic_cover_frame:
                            _draw_dynamic_cover_frame(frame_f32, t, c_cx, c_cy, side_q, sm["cover_opacity"], frame_glow_breath, b_energy=0.0)
                        elif has_cover_frame:
                            with cover_cache_lock:
                                fr_q = cover_frame_size_cache.get(side_q)
                            if fr_q is None:
                                fr_q = _editorial_render_cover_frame_layer(side_q, cfg, bg_luma, S, cov_frame_asset_rgba)
                                with cover_cache_lock:
                                    if len(cover_frame_size_cache) > 64:
                                        cover_frame_size_cache.clear()
                                    cover_frame_size_cache[side_q] = fr_q
                            fb_sp, fg_sp, f_ox, f_oy = fr_q
                            if fg_sp is not None:
                                _editorial_composite_premult_rgba_onto_rgb(frame_f32, fg_sp, c_cx - f_ox, c_cy - f_oy, alpha_mul=sm["cover_opacity"] * frame_glow_breath)
                            if fb_sp is not None:
                                _editorial_composite_premult_rgba_onto_rgb(frame_f32, fb_sp, c_cx - f_ox, c_cy - f_oy, alpha_mul=sm["cover_opacity"])

                # 1b. Song Title beneath Cover Art (moves & scales 1:1 with Cover Art + continuous 3-zone breathing glow, zero liquid glass)
                if title_master is not None and sm["cover_opacity"] > 0.002:
                    breath_phase = 0.5 - 0.5 * math.cos((t * math.pi * 2.0) / 3.2)
                    glow_env = (max(0.0, min(1.0, breath_phase))) ** 1.25
                    t_pair = (
                        steady_title_pair
                        if sm["is_steady"]
                        else _editorial_get_scaled_song_title(
                            title_master, sm["cover_scale"], title_scale_cache, title_cache_lock, cv2_mod=_cv2
                        )
                    )
                    if t_pair is not None:
                        t_crisp, t_glow, t_dw, t_dh = t_pair
                        base_side_f = H_out * 0.58
                        cov_cx_f = sm["cover_x_norm"] * W_out
                        cov_cy_f = sm["cover_y_norm"] * H_out
                        beat_push = (1.0 + (beat_st["unit_scale"] - 1.0) * 0.48) if beat_st is not None else 1.0
                        title_cy_f = cov_cy_f + (base_side_f * 0.582) * sm["cover_scale"] * beat_push
                        tx0 = int(round(cov_cx_f - t_dw * 0.5))
                        ty0 = int(round(title_cy_f - t_dh * 0.5))
                        _editorial_composite_premult_rgba_onto_rgb(
                            frame_f32,
                            t_glow,
                            tx0,
                            ty0,
                            alpha_mul=sm["cover_opacity"] * (0.06 + 0.94 * glow_env),
                        )
                        _editorial_composite_premult_rgba_onto_rgb(
                            frame_f32,
                            t_crisp,
                            tx0,
                            ty0,
                            alpha_mul=sm["cover_opacity"] * (0.88 + 0.12 * glow_env),
                        )

                # 2. Left Lyric Viewport (0%..50%)
                if sm["lyric_alpha"] > 0.004 and (roll_lines or interrupt_prepared):
                    lyric_buf.fill(0.0)
                    active_int = None
                    for ic in interrupt_prepared:
                        if ic["start"] <= t <= ic["end"]:
                            active_int = ic
                            break

                    if active_int is not None:
                        # Hard Cut Kinetic Pattern Interrupt (1.6x + symmetrical *******)
                        p_int = max(0.0, min(1.0, (t - active_int["start"]) / max(0.01, active_int["end"] - active_int["start"])))
                        sp = active_int["sprite"]
                        fit_sc = active_int["fit_scale"]
                        cx_l = half_w * 0.5
                        cy_l = H_out * 0.5

                        if is_crystal_liquid or is_organic_liquid:
                            word_rgba = sp["sprite_1x"]
                            if fit_sc < 0.995:
                                dw = max(4, int(round(sp["w1"] * fit_sc)))
                                dh = max(4, int(round(sp["h1"] * fit_sc)))
                                if _cv2 is not None:
                                    word_rgba = _cv2.resize(word_rgba, (dw, dh), interpolation=_cv2.INTER_AREA)
                                else:
                                    from PIL import Image as _EdPilImg
                                    _im_tmp = _EdPilImg.fromarray(np.clip(word_rgba * 255.0, 0, 255).astype(np.uint8), mode="RGBA").resize((dw, dh), _EdPilImg.Resampling.LANCZOS)
                                    word_rgba = np.asarray(_im_tmp, dtype=np.float32) * (1.0 / 255.0)
                            else:
                                dw, dh = word_rgba.shape[1], word_rgba.shape[0]
                            _editorial_composite_premult_rgba_onto_rgba(
                                lyric_buf, word_rgba, int(round(cx_l - dw * 0.5)), int(round(cy_l - dh * 0.5)), 1.0
                            )
                            span_w = float(sp["tw"] * fit_sc)
                            if marker_sp is not None:
                                m_w = float(marker_sp["tw"])
                                gap = int_fs * 0.45
                                m_arr = marker_sp["sprite_1x"]
                                mw1, mh1 = marker_sp["w1"], marker_sp["h1"]
                                if (sp["tw"] * fit_sc + 2.0 * (m_w + gap)) <= col_w:
                                    span_w = float(sp["tw"] * fit_sc + 2.0 * (m_w + gap))
                                    lx = cx_l - sp["tw"] * fit_sc * 0.5 - gap - m_w * 0.5
                                    rx = cx_l + sp["tw"] * fit_sc * 0.5 + gap + m_w * 0.5
                                    my = cy_l + int_fs * 0.05
                                    _editorial_composite_premult_rgba_onto_rgba(lyric_buf, m_arr, int(round(lx - mw1 * 0.5)), int(round(my - mh1 * 0.5)), 0.62)
                                    _editorial_composite_premult_rgba_onto_rgba(lyric_buf, m_arr, int(round(rx - mw1 * 0.5)), int(round(my - mh1 * 0.5)), 0.62)
                                else:
                                    _editorial_composite_premult_rgba_onto_rgba(lyric_buf, m_arr, int(round(cx_l - mw1 * 0.5)), int(round(cy_l - int_fs * 0.92 - mh1 * 0.5)), 0.62)
                                    _editorial_composite_premult_rgba_onto_rgba(lyric_buf, m_arr, int(round(cx_l - mw1 * 0.5)), int(round(cy_l + int_fs * 0.98 - mh1 * 0.5)), 0.62)
                            if liquid_on:
                                start_x = cx_l - span_w * 0.5
                                if is_crystal_liquid:
                                    in_env = _editorial_smoothstep(active_int["start"], active_int["start"] + 0.09, t)
                                    out_env = 1.0 - _editorial_smoothstep(active_int["end"] - 0.10, active_int["end"], t)
                                    env_int = float(in_env * out_env)
                                    sweep_p = (0.88 - 0.76 * p_int) if active_int["is_rtl"] else (0.12 + 0.76 * p_int)
                                    _editorial_apply_crystal_meniscus_viewport(
                                        lyric_buf,
                                        0.5,
                                        0.5,
                                        min(0.47, ((span_w * 0.5 + int_fs * 0.85 * fit_sc) / float(half_w)) * radius_scale),
                                        ((int_fs * 1.25 * fit_sc) / float(H_out)) * radius_scale,
                                        (start_x + span_w * sweep_p) / float(half_w),
                                        0.5,
                                        p_int,
                                        float(math.sin(p_int * math.pi) * 0.5),
                                        env_int,
                                        t,
                                        cfg,
                                        text_rgb_f32,
                                        cv2_mod=_cv2,
                                    )
                                else:
                                    env_int = float(math.sin(p_int * math.pi))
                                    sweep_p = (0.8 - 0.6 * p_int) if active_int["is_rtl"] else (0.2 + 0.6 * p_int)
                                    _editorial_apply_organic_liquid_lens_viewport(
                                        lyric_buf,
                                        (start_x + span_w * sweep_p) / float(half_w),
                                        0.5,
                                        ((span_w * 0.34) / float(half_w)) * radius_scale,
                                        ((int_fs * 1.45) / float(H_out)) * radius_scale,
                                        env_int,
                                        t,
                                        cfg,
                                        text_rgb_f32,
                                        cv2_mod=_cv2,
                                    )
                        else:
                            if liquid_on:
                                word_rgba = _editorial_apply_liquid_glass_2x(
                                    sp["sprite_2x"], sp["w1"], sp["h1"], p_int, t, active_int["is_rtl"], cfg, cv2_mod=_cv2
                                )
                            else:
                                word_rgba = sp["sprite_1x"]
                            if fit_sc < 0.995:
                                dw = max(4, int(round(sp["w1"] * fit_sc)))
                                dh = max(4, int(round(sp["h1"] * fit_sc)))
                                if _cv2 is not None:
                                    word_rgba = _cv2.resize(word_rgba, (dw, dh), interpolation=_cv2.INTER_AREA)
                                else:
                                    from PIL import Image as _EdPilImg
                                    _im_tmp = _EdPilImg.fromarray(np.clip(word_rgba * 255.0, 0, 255).astype(np.uint8), mode="RGBA").resize((dw, dh), _EdPilImg.Resampling.LANCZOS)
                                    word_rgba = np.asarray(_im_tmp, dtype=np.float32) * (1.0 / 255.0)
                            else:
                                dw, dh = word_rgba.shape[1], word_rgba.shape[0]
                            _editorial_composite_premult_rgba_onto_rgba(
                                lyric_buf, word_rgba, int(round(cx_l - dw * 0.5)), int(round(cy_l - dh * 0.5)), 1.0
                            )
                            if marker_sp is not None:
                                m_w = float(marker_sp["tw"])
                                gap = int_fs * 0.45
                                m_arr = marker_sp["sprite_1x"]
                                mw1, mh1 = marker_sp["w1"], marker_sp["h1"]
                                if (sp["tw"] * fit_sc + 2.0 * (m_w + gap)) <= col_w:
                                    lx = cx_l - sp["tw"] * fit_sc * 0.5 - gap - m_w * 0.5
                                    rx = cx_l + sp["tw"] * fit_sc * 0.5 + gap + m_w * 0.5
                                    my = cy_l + int_fs * 0.05
                                    _editorial_composite_premult_rgba_onto_rgba(lyric_buf, m_arr, int(round(lx - mw1 * 0.5)), int(round(my - mh1 * 0.5)), 0.62)
                                    _editorial_composite_premult_rgba_onto_rgba(lyric_buf, m_arr, int(round(rx - mw1 * 0.5)), int(round(my - mh1 * 0.5)), 0.62)
                                else:
                                    _editorial_composite_premult_rgba_onto_rgba(lyric_buf, m_arr, int(round(cx_l - mw1 * 0.5)), int(round(cy_l - int_fs * 0.92 - mh1 * 0.5)), 0.62)
                                    _editorial_composite_premult_rgba_onto_rgba(lyric_buf, m_arr, int(round(cx_l - mw1 * 0.5)), int(round(cy_l + int_fs * 0.98 - mh1 * 0.5)), 0.62)
                    else:
                        # Continuous Critically-Damped Vertical Roll
                        f_fl = max(0.0, min(float(len(scroll_table) - 1), t * 60.0))
                        fi0 = int(f_fl)
                        fi1 = min(len(scroll_table) - 1, fi0 + 1)
                        scroll_y = float(scroll_table[fi0]) + (float(scroll_table[fi1]) - float(scroll_table[fi0])) * (f_fl - fi0)

                        if is_crystal_liquid:
                            active_line_boxes = None
                            for L in roll_lines:
                                is_line_in_win = (t >= (L["start"] - 0.15) and t <= (L["end"] + 0.22))
                                boxes = []
                                for w in L["words"]:
                                    sy = (H_out * 0.5) + (w["doc_y"] - scroll_y)
                                    if sy < -fs * 2.5 or sy > H_out + fs * 2.5:
                                        continue
                                    sp = w["sprite"]
                                    boxes.append(
                                        {
                                            "cx": w["x_center"] / float(half_w),
                                            "cy": sy / float(H_out),
                                            "hw": ((w["width"] * 0.5 + fs * 0.90) / float(half_w)) * radius_scale,
                                            "hh": ((fs * 1.12) / float(H_out)) * radius_scale,
                                            "left_u": (w["x_center"] - w["width"] * 0.5) / float(half_w),
                                            "right_u": (w["x_center"] + w["width"] * 0.5) / float(half_w),
                                            "start": float(w["start"]),
                                            "end": float(w["end"]),
                                            "is_rtl": bool(w["is_rtl"]),
                                        }
                                    )
                                    spoken_in = _editorial_smoothstep(w["start"] - 0.05, w["start"] + 0.06, t)
                                    spoken_out = 1.0 - _editorial_smoothstep(w["end"] - 0.04, w["end"] + 0.10, t)
                                    spoken_weight = spoken_in * spoken_out
                                    base_a = (crys_op_active_past if t > w["end"] else crys_op_active_future) if is_line_in_win else crys_op_inactive_line
                                    final_a = base_a + (1.0 - base_a) * spoken_weight
                                    x_draw = int(round(w["x_center"] - sp["w1"] * 0.5))
                                    y_draw = int(round(sy - sp["h1"] * 0.5))
                                    _editorial_composite_premult_rgba_onto_rgba(lyric_buf, sp["sprite_1x"], x_draw, y_draw, final_a)
                                if is_line_in_win and boxes:
                                    active_line_boxes = boxes

                            if liquid_on and active_line_boxes:
                                active_line_boxes.sort(key=lambda b: b["start"])
                                first_w = active_line_boxes[0]
                                last_w = active_line_boxes[-1]
                                line_in = _editorial_smoothstep(first_w["start"] - 0.12, first_w["start"] + 0.08, t)
                                line_out = 1.0 - _editorial_smoothstep(last_w["end"] - 0.05, last_w["end"] + 0.18, t)
                                env_c = float(line_in * line_out)
                                if env_c > 0.002:
                                    curr_idx = 0
                                    for k_i, bx in enumerate(active_line_boxes):
                                        if t >= bx["start"] - 0.04:
                                            curr_idx = k_i
                                    curr_b = active_line_boxes[curr_idx]
                                    prev_b = active_line_boxes[curr_idx - 1] if curr_idx > 0 else None

                                    glide_u = 1.0
                                    if prev_b is not None and (curr_b["start"] - prev_b["end"]) < 0.45:
                                        g_start = max(prev_b["start"] + (prev_b["end"] - prev_b["start"]) * 0.62, curr_b["start"] - 0.05)
                                        g_end = min(curr_b["end"], curr_b["start"] + 0.13)
                                        u_g = max(0.0, min(1.0, (t - g_start) / max(0.01, g_end - g_start)))
                                        glide_u = (4.0 * u_g * u_g * u_g) if u_g < 0.5 else (1.0 - ((-2.0 * u_g + 2.0) ** 3) * 0.5)

                                    stretch_curve = float(math.sin(glide_u * math.pi))
                                    vel_stretch = stretch_curve if prev_b is not None else 0.0
                                    if prev_b is not None and glide_u < 1.0:
                                        lcx = prev_b["cx"] + (curr_b["cx"] - prev_b["cx"]) * glide_u
                                        lcy = prev_b["cy"] + (curr_b["cy"] - prev_b["cy"]) * glide_u
                                        lhw = prev_b["hw"] + (curr_b["hw"] - prev_b["hw"]) * glide_u + stretch_curve * abs(curr_b["cx"] - prev_b["cx"]) * 0.20
                                        lhh = (prev_b["hh"] + (curr_b["hh"] - prev_b["hh"]) * glide_u) * (1.0 - 0.08 * stretch_curve)
                                    else:
                                        lcx, lcy, lhw, lhh = curr_b["cx"], curr_b["cy"], curr_b["hw"], curr_b["hh"]

                                    w_prog = max(0.0, min(1.0, (t - curr_b["start"]) / max(0.01, curr_b["end"] - curr_b["start"])))
                                    if curr_b["is_rtl"]:
                                        sw_x = curr_b["right_u"] + (curr_b["left_u"] - curr_b["right_u"]) * w_prog
                                    else:
                                        sw_x = curr_b["left_u"] + (curr_b["right_u"] - curr_b["left_u"]) * w_prog
                                    sw_y = lcy

                                    _editorial_apply_crystal_meniscus_viewport(
                                        lyric_buf,
                                        lcx,
                                        lcy,
                                        lhw,
                                        lhh,
                                        sw_x,
                                        sw_y,
                                        w_prog,
                                        vel_stretch,
                                        env_c,
                                        t,
                                        cfg,
                                        text_rgb_f32,
                                        cv2_mod=_cv2,
                                    )
                        elif is_organic_liquid:
                            active_lens = None
                            for L in roll_lines:
                                is_line_active = (t >= (L["start"] - 0.05) and t <= (L["end"] + 0.15))
                                for w in L["words"]:
                                    sy = (H_out * 0.5) + (w["doc_y"] - scroll_y)
                                    if sy < -fs * 2.5 or sy > H_out + fs * 2.5:
                                        continue
                                    sp = w["sprite"]
                                    if w["start"] <= t <= w["end"]:
                                        p_w = max(0.0, min(1.0, (t - w["start"]) / max(0.04, w["end"] - w["start"])))
                                        env_w = float(math.sin(p_w * math.pi))
                                        if liquid_on and env_w > 0.002:
                                            s_w = 1.0 + 0.055 * env_w
                                            dw = max(4, int(round(sp["w1"] * s_w)))
                                            dh = max(4, int(round(sp["h1"] * s_w)))
                                            if _cv2 is not None:
                                                scaled_sp = _cv2.resize(sp["sprite_2x"], (dw, dh), interpolation=_cv2.INTER_AREA)
                                            else:
                                                from PIL import Image as _EdPilImg
                                                _im_tmp = _EdPilImg.fromarray(np.clip(sp["sprite_2x"] * 255.0, 0, 255).astype(np.uint8), mode="RGBA").resize((dw, dh), _EdPilImg.Resampling.BILINEAR)
                                                scaled_sp = np.asarray(_im_tmp, dtype=np.float32) * (1.0 / 255.0)
                                            _editorial_composite_premult_rgba_onto_rgba(
                                                lyric_buf, scaled_sp, int(round(w["x_center"] - dw * 0.5)), int(round(sy - dh * 0.5)), 1.0
                                            )
                                            sweep_p = (0.85 - 0.7 * p_w) if w["is_rtl"] else (0.15 + 0.7 * p_w)
                                            w_left = w["x_center"] - w["width"] * 0.5
                                            lcx = (w_left + w["width"] * sweep_p) / float(half_w)
                                            lcy = sy / float(H_out)
                                            lrx = (max(w["width"] * 0.62, fs * 1.8) / float(half_w)) * radius_scale
                                            lry = ((fs * 1.35) / float(H_out)) * radius_scale
                                            if active_lens is None or env_w >= active_lens[4]:
                                                active_lens = (lcx, lcy, lrx, lry, env_w)
                                        else:
                                            x_draw = int(round(w["x_center"] - sp["w1"] * 0.5))
                                            y_draw = int(round(sy - sp["h1"] * 0.5))
                                            _editorial_composite_premult_rgba_onto_rgba(lyric_buf, sp["sprite_1x"], x_draw, y_draw, 1.0)
                                    else:
                                        x_draw = int(round(w["x_center"] - sp["w1"] * 0.5))
                                        y_draw = int(round(sy - sp["h1"] * 0.5))
                                        w_alpha = (op_active_past if t > w["end"] else op_active_future) if is_line_active else op_inactive_line
                                        _editorial_composite_premult_rgba_onto_rgba(lyric_buf, sp["sprite_1x"], x_draw, y_draw, w_alpha)

                            if liquid_on and active_lens is not None:
                                _editorial_apply_organic_liquid_lens_viewport(
                                    lyric_buf,
                                    active_lens[0],
                                    active_lens[1],
                                    active_lens[2],
                                    active_lens[3],
                                    active_lens[4],
                                    t,
                                    cfg,
                                    text_rgb_f32,
                                    cv2_mod=_cv2,
                                )
                        else:
                            for L in roll_lines:
                                for w in L["words"]:
                                    sy = (H_out * 0.5) + (w["doc_y"] - scroll_y)
                                    if sy < -fs * 2.5 or sy > H_out + fs * 2.5:
                                        continue
                                    sp = w["sprite"]
                                    x_draw = int(round(w["x_center"] - sp["w1"] * 0.5))
                                    y_draw = int(round(sy - sp["h1"] * 0.5))
                                    if w["start"] <= t <= w["end"]:
                                        p_w = max(0.0, min(1.0, (t - w["start"]) / max(0.04, w["end"] - w["start"])))
                                        if liquid_on:
                                            lg_rgba = _editorial_apply_liquid_glass_2x(
                                                sp["sprite_2x"], sp["w1"], sp["h1"], p_w, t, w["is_rtl"], cfg, cv2_mod=_cv2
                                            )
                                            _editorial_composite_premult_rgba_onto_rgba(lyric_buf, lg_rgba, x_draw, y_draw, 1.0)
                                        else:
                                            _editorial_composite_premult_rgba_onto_rgba(lyric_buf, sp["sprite_1x"], x_draw, y_draw, 1.0)
                                    else:
                                        # Sharp crisp inactive word at 0.35 opacity — ZERO blur/distortion
                                        _editorial_composite_premult_rgba_onto_rgba(lyric_buf, sp["sprite_1x"], x_draw, y_draw, inactive_op)

                        # Vertical Alpha Gradient Mask: 0%->18% (0->1), 18%->82% (1), 82%->100% (1->0)
                        lyric_buf *= v_mask_3d

                    # Blend left-half lyric layer onto scene respecting sm["lyric_alpha"]
                    la = float(sm["lyric_alpha"])
                    left_dst = frame_f32[:, :half_w, :]
                    a_eff = lyric_buf[:, :, 3:4] * la
                    left_dst *= (1.0 - a_eff)
                    left_dst += lyric_buf[:, :, :3] * (255.0 * la)

                # 2b. Master Fade In Blur-to-Clear across the entire composited frame
                if fade_st is not None and fade_st["in_active"] and fade_st["in_blur_px"] > 0.20:
                    frame_f32 = _editorial_apply_fade_in_blur(frame_f32, fade_st["in_blur_px"] * S, cv2_mod=_cv2)

                # 3. Calibrated 35mm Post-Processing (GPU CUDA fast path on Colab, or vectorized OpenCV/NumPy on Local CPU)
                if gpu_stream is not None:
                    with torch_mod.cuda.stream(gpu_stream), torch_mod.inference_mode():
                        dev_g = torch_mod.device("cuda:0")
                        t_col = torch_mod.from_numpy(frame_f32).to(device=dev_g, dtype=torch_mod.float32).permute(2, 0, 1).mul_(1.0 / 255.0)
                        if bloom_int > 0.001:
                            luma_t = t_col[0] * 0.2126 + t_col[1] * 0.7152 + t_col[2] * 0.0722
                            fac_t = torch_mod.clamp(luma_t - bloom_thr, min=0.0) / max(0.001, 1.0 - bloom_thr)
                            br_t = (t_col * fac_t.unsqueeze(0)).unsqueeze(0)
                            bh_t, bw_t = max(36, H_out // 4), max(64, W_out // 4)
                            br_sm = torch_mod.nn.functional.interpolate(br_t, size=(bh_t, bw_t), mode="bilinear", align_corners=False)
                            br_sm = torch_mod.nn.functional.avg_pool2d(br_sm, kernel_size=9, stride=1, padding=4)
                            br_sm = torch_mod.nn.functional.avg_pool2d(br_sm, kernel_size=9, stride=1, padding=4)
                            br_up = torch_mod.nn.functional.interpolate(br_sm, size=(H_out, W_out), mode="bilinear", align_corners=False).squeeze(0)
                            t_col = torch_mod.clamp(t_col + br_up * (bloom_int * 2.2), 0.0, 1.0)
                        if grain_op > 0.0005:
                            g_step = int(math.floor(max(0.0, t) * grain_fps))
                            ox = (g_step * 97 + 13) % 512
                            oy = (g_step * 53 + 29) % 512
                            g_t = grain_sheet_gpu[oy:oy + H_out, ox:ox + W_out].unsqueeze(0)
                            if g_soft:
                                bl_t = (1.0 - 2.0 * g_t) * t_col * t_col + 2.0 * g_t * t_col
                            else:
                                bl_t = torch_mod.where(t_col < 0.5, 2.0 * t_col * g_t, 1.0 - 2.0 * (1.0 - t_col) * (1.0 - g_t))
                            ld_t = (g_t - 0.5) * 0.36
                            go_t = bl_t * 0.65 + torch_mod.clamp(t_col + ld_t, 0.0, 1.0) * 0.35
                            t_col = t_col * (1.0 - grain_op) + go_t * grain_op
                        if vig_str > 0.001:
                            t_col = t_col * vig_gpu
                        if fade_st is not None:
                            in_blk = float(fade_st.get("in_black_alpha", 0.0))
                            if in_blk > 0.0005:
                                t_col = t_col * max(0.0, 1.0 - in_blk)
                            out_wht = float(fade_st.get("out_white_alpha", 0.0))
                            if out_wht > 0.0005:
                                w_f = min(1.0, out_wht)
                                t_col = t_col * (1.0 - w_f) + w_f
                            out_sig = float(fade_st.get("out_sig_alpha", 0.0))
                            if out_sig > 0.0005 and outro_sig_master is not None and outro_sig_gpu is not None:
                                sx0, sy0 = outro_sig_master["x0"], outro_sig_master["y0"]
                                sx1, sy1 = outro_sig_master["x1"], outro_sig_master["y1"]
                                t_col[:, sy0:sy1, sx0:sx1] = t_col[:, sy0:sy1, sx0:sx1] * (1.0 - outro_sig_gpu * min(1.0, out_sig))
                        out_u8_t = torch_mod.clamp(t_col * 255.0 + 0.5, 0.0, 255.0).to(torch_mod.uint8).permute(1, 2, 0).contiguous()
                        frame_out = out_u8_t.cpu().numpy()
                else:
                    frame_out = _editorial_apply_post_fx_cpu(
                        frame_f32, t, cfg, vig_map, grain_sheet, cv2_mod=_cv2, fade_st=fade_st, outro_sig_master=outro_sig_master
                    )

                c_proc.stdin.write(np.ascontiguousarray(frame_out).tobytes())
                chunk_done[chunk_idx] = (f_idx - f_start) + 1

                if chunk_idx == 0 or (f_idx - f_start) % max(4, fps // 3) == 0 or f_idx == f_end - 1:
                    with prog_lock:
                        now_t = time.time()
                        if now_t - last_tel_t[0] >= 0.40 or sum(chunk_done) >= slice_frames_count:
                            last_tel_t[0] = now_t
                            tot_d = sum(chunk_done)
                            el = max(0.05, now_t - t0_render)
                            cfps = round(tot_d / el, 1)
                            pct = round(6.0 + (tot_d / float(slice_frames_count)) * 88.0, 1)
                            eta_s = round(max(0.0, (slice_frames_count - tot_d) / max(0.3, cfps)), 1)
                            job["pct"] = pct
                            job["current_fps"] = cfps
                            job["eta_sec"] = eta_s
                            mode_tag = "GPU" if (use_cuda or uses_nvenc) else "CPU"
                            job["stage"] = f"✨ رندرة Editorial Liquid Glass {mode_tag} ({len(chunk_ranges)} أجزاء | {tot_d}/{slice_frames_count}) — {cfps} FPS"
                            try:
                                emit_ass_tel(
                                    job_id=job_id, pct=pct, stage=job["stage"], current_fps=cfps,
                                    frame=tot_d, total_frames=slice_frames_count,
                                    active_chunk=chunk_idx + 1, total_chunks=len(chunk_ranges),
                                    elapsed_sec=round(el, 1), eta_sec=eta_s,
                                )
                            except Exception:
                                pass

            rc_c, err_c = _close_ffmpeg_pipe_session(c_proc, c_err_chunks, c_err_thread, cancel_kill=False, timeout=180)
            c_closed = True
            if rc_c != 0 or not c_mp4.is_file():
                raise RuntimeError(f"فشل ترميز جزء Editorial {chunk_idx} (code={rc_c}): {err_c[-300:]}")
            chunk_files[chunk_idx] = c_mp4
        finally:
            if acq_nv:
                try:
                    nvenc_sem.release()
                except Exception:
                    pass
            if cov_vid_proc is not None:
                try:
                    if cov_vid_proc.stdout is not None:
                        cov_vid_proc.stdout.close()
                except Exception:
                    pass
                try:
                    cov_vid_proc.terminate()
                    cov_vid_proc.wait(timeout=3)
                except Exception:
                    try:
                        cov_vid_proc.kill()
                    except Exception:
                        pass
            if not c_closed:
                _close_ffmpeg_pipe_session(c_proc, c_err_chunks, c_err_thread, cancel_kill=True, timeout=10)

    try:
        if len(chunk_ranges) == 1:
            _render_editorial_chunk(0, slice_f0, slice_f1)
        else:
            with ThreadPoolExecutor(max_workers=len(chunk_ranges)) as ed_pool:
                futs = [ed_pool.submit(_render_editorial_chunk, ci, fs_i, fe_i) for (ci, fs_i, fe_i) in chunk_ranges]
                for fut in futs:
                    fut.result()
            if _is_job_cancelled(job):
                raise ClusterCancelledError("تم إيقاف عملية الرندرة بواسطة المستخدم")
            job["stage"] = f"🔗 تجميع أجزاء Editorial الـ {len(chunk_ranges)} بدون إعادة ضغط..."
            job["pct"] = 95.0
            with open(concat_txt, "w", encoding="utf-8") as cf:
                for ci in sorted(chunk_files.keys()):
                    cf.write(f"file '{str(chunk_files[ci].resolve())}'\n")
            stitch_cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-fflags", "+genpts",
                "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                "-c:v", "copy", "-an",
                "-movflags", "+faststart",
                str(tmp_vid),
            ]
            rc_st, err_st = _run_cancellable_ffmpeg(stitch_cmd, job=job, timeout=180.0)
            if _is_job_cancelled(job):
                raise ClusterCancelledError("تم إيقاف عملية الرندرة بواسطة المستخدم")
            if rc_st != 0 or not tmp_vid.is_file():
                raise RuntimeError(f"Editorial concat stitch failed: {(err_st or '')[-350:]}")

        if _is_job_cancelled(job):
            raise ClusterCancelledError("تم إيقاف عملية الرندرة بواسطة المستخدم")

        if bool(p.get("_cluster_video_only")) and is_cluster_slice:
            shutil.copy2(tmp_vid, out_dest)
        else:
            silent_wav = TMP_DIR / f"ed_silent_{job_id}.wav"
            mux_audio = audio_path
            if not mux_audio:
                rc_sw, err_sw = _run_cancellable_ffmpeg(
                    ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", f"{total_dur:.3f}", str(silent_wav)],
                    job=job,
                    timeout=30.0,
                )
                if rc_sw != 0 or not silent_wav.is_file():
                    raise RuntimeError(f"Editorial silent wav failed: {(err_sw or '')[-250:]}")
                mux_audio = str(silent_wav)
            xp_finalize_mux(tmp_vid, mux_audio, out_dest, target_dur=total_dur, copy_video=True, job=job)
    finally:
        for cf_p in chunk_files.values():
            try:
                if Path(cf_p) != tmp_vid:
                    Path(cf_p).unlink(missing_ok=True)
            except Exception:
                pass
        for clean_f in (tmp_vid, concat_txt, norm_wav, TMP_DIR / f"ed_silent_{job_id}.wav", *cov_vid_tmp_files):
            try:
                Path(clean_f).unlink(missing_ok=True)
            except Exception:
                pass

    mirror_output_file(out_dest, out_name)
    rel_out = rel(out_dest)
    if rel_out not in job["files"]:
        job["files"].append(rel_out)
    job["output"] = rel_out
    job["pct"] = 100
    job["status"] = "done"
    total_elapsed = round(max(0.05, time.time() - t0_render), 1)
    avg_fps = round(slice_frames_count / total_elapsed, 1)
    job["stage"] = f"اكتملت رندرة Minimalist Editorial + Liquid Glass بنجاح ✓ ({avg_fps} FPS)"
    job["log"].append(f"✓ تم إنتاج فيديو Editorial Liquid Glass: {out_name} في {total_elapsed}s بمعدل {avg_fps} FPS")
    return str(out_dest)


__all__ = ['_editorial_normalize_hex', '_editorial_hex_to_rgb', '_editorial_rel_luma', '_editorial_smoothstep', '_editorial_cubic_bezier', '_editorial_extract_interrupt_tag', '_editorial_build_uniform_words', '_editorial_sanitize_char_colors', '_parse_editorial_cues', '_editorial_find_system_serif_font', '_editorial_resolve_font_pair', '_editorial_create_default_cover', '_editorial_load_image_rgb', '_editorial_crop_square_rgb', '_editorial_gaussian_blur_rgb', '_editorial_build_background', '_editorial_render_cover_sprite', '_EDITORIAL_COVER_VIDEO_EXTS', '_EDITORIAL_COVER_ANIM_IMG_EXTS', '_EDITORIAL_COVER_STATIC_IMG_EXTS', '_EDITORIAL_BROWSER_NATIVE_IMG_EXTS', '_EDITORIAL_COVER_PREVIEW_LOCKS_GUARD', '_editorial_get_preview_key_lock', '_editorial_is_video_path', '_editorial_resolve_media_path', '_editorial_render_cover_shadow_rim_layers', '_EDITORIAL_ASSETS_CACHE_LOCK', '_editorial_load_assets_manifest', '_editorial_list_curated_assets', '_editorial_resolve_overlay_spec', '_editorial_resolve_frame_spec', '_editorial_load_overlay_rgba', '_editorial_resize_overlay_f32', '_editorial_apply_cover_overlay', '_editorial_render_cover_frame_layer', '_EDITORIAL_ANIM_LIQUID_FRAME_IDS', '_EDITORIAL_ANIM_LUMINOUS_FRAME_IDS', '_EDITORIAL_ANIM_PHYSICS_FRAME_IDS', '_EDITORIAL_WENDLAND_KERN_LOCK', '_editorial_is_animated_physics_frame', '_editorial_is_liquid_physics_frame', '_editorial_load_animated_frame_sequence', '_editorial_anim_hash_u32', '_editorial_anim_rand01', '_editorial_anim_smoothstep', '_editorial_get_wendland_kern', '_editorial_stamp_fluid_blob', '_editorial_stamp_fluid_capsule', '_editorial_stamp_fluid_teardrop', '_editorial_render_physics_liquid_frame_onto_rgb', '_editorial_perim_point', '_editorial_hsv_to_rgb255', '_editorial_render_physics_luminous_frame_onto_rgb', '_editorial_render_animated_physics_frame_onto_rgb', '_editorial_composite_cover_rgb_onto_frame', '_EDITORIAL_BEAT_CACHE_LOCK', '_editorial_analyze_audio_beats', '_editorial_build_beat_shaped_curve', '_editorial_sample_beat_state', '_editorial_apply_cover_beat_zoom_and_grade', '_editorial_render_beat_aura_sprite', '_editorial_parse_rate', '_editorial_probe_cover_media', '_editorial_grade_rgb_u8', '_editorial_render_anim_image_to_mp4', '_editorial_build_square_vf', '_editorial_prepare_cover_preview_for_spec', '_editorial_probe_video_duration_and_frames', '_editorial_prepare_cover_video_asset', '_editorial_composite_premult_rgba_onto_rgb', '_editorial_composite_premult_rgba_onto_rgba', '_editorial_snoise2d', '_editorial_apply_liquid_glass_2x', '_editorial_apply_organic_liquid_lens_viewport', '_EDITORIAL_CRYSTAL_ENV_CACHE', '_editorial_get_crystal_studio_env_map', '_editorial_apply_crystal_meniscus_viewport', '_EDITORIAL_AR_NON_LEFT_JOIN', '_EDITORIAL_AR_LAM_ALEF_RIGHT', '_editorial_is_arabic_char', '_editorial_is_combining_mark', '_editorial_compute_char_x_bounds_pil', '_editorial_get_interrupt_char_colors', '_editorial_measure_and_rasterize_word', '_editorial_build_song_title_master', '_editorial_get_scaled_song_title', '_editorial_build_roll_layout', '_editorial_build_scroll_table', '_editorial_state_machine', '_editorial_compute_smart_fade_durations', '_editorial_compute_master_fade_state', '_editorial_build_outro_signature_master', '_editorial_apply_fade_in_blur', '_editorial_build_post_fx_tables', '_editorial_apply_post_fx_cpu', '_editorial_style_hash01', '_editorial_resolve_style_fonts', '_editorial_style_split_words_balanced', '_editorial_style_compute_intro_window', '_editorial_aspect_fill_rgb', '_editorial_style_build_scrim_and_fallback', '_editorial_style_grade_bg_rgb_f32', '_editorial_build_aspect_fill_vf', '_editorial_render_anim_image_aspect_fill_to_mp4', '_editorial_prepare_fullframe_video_asset', '_editorial_style_gaussian_blur_f32', '_editorial_ethereal_apply_grunge_matte', '_editorial_ethereal_measure_text', '_editorial_ethereal_rasterize_title', '_editorial_ethereal_rasterize_word', '_editorial_build_ethereal_layout', '_editorial_ethereal_build_dissolve_noise', '_editorial_ethereal_composite_turbulent_title', '_editorial_ethereal_composite_dissolve_title', '_editorial_ethereal_composite_word_kinetic', '_editorial_ethereal_apply_dual_bloom_and_core', '_EDITORIAL_OLD_CRIMSON_HEX', '_editorial_old_format_phrase_words', '_editorial_old_measure_text', '_editorial_old_rasterize_flat_text', '_editorial_build_old_layout', '_EDITORIAL_MODES_11_18', '_EDITORIAL_EXTENDED_STYLE_MODES', '_EDITORIAL_STYLE_MODE_LABELS', '_EDITORIAL_STYLE_FONT_REMOTE_KEYS', '_EDITORIAL_MODE_REQUIRED_STYLE_FONTS', '_ed_py_clamp', '_ed_py_lerp', '_ed_py_cubic_bezier', '_ed_py_has_arabic', '_ed_py_shape_text', '_ed_py_measure_text', '_ed_py_draw_text_aligned', '_ed_py_get_canvas', '_ed_py_composite_pil_onto_f32', '_ed_py_sample_audio_reactive', '_ed_py_get_cue_words', '_ed_py_holo_foil_u8', '_ed_py_holo_word_sprite', '_ed_py_draw_holo_hangul', '_ed_py_draw_holo_skull', '_ed_py_draw_holo_crystal', '_ed_py_draw_holo_chains', '_ed_py_draw_holo_crest_stack', '_ed_py_render_holo3d_frame', '_ed_py_draw_botanical_polygram', '_ed_py_draw_botanical_vine', '_ed_py_draw_botanical_lotus_bud', '_ed_py_draw_botanical_petal_or_moth', '_ed_py_draw_botanical_paper_strip', '_ed_py_apply_botanical_datamosh', '_ed_py_render_botanical_frame', '_ed_py_draw_noir_spy_aperture', '_ed_py_draw_noir_tracked_line', '_ed_py_apply_noir_volumetric_rays', '_ed_py_render_noir_rays_frame', '_ed_py_build_void_shards', '_ed_py_draw_void_3d_explosion', '_ed_py_erode_void_stencil', '_ed_py_render_void_shatter_frame', '_ed_py_nebula_word_volume', '_ed_py_splat_nebula_sculpted_word', '_ed_py_render_nebula_pts_frame', '_ed_py_draw_cli_platonic_solid', '_ed_py_draw_cli_articulated_hand', '_ed_py_render_cli_lowpoly_frame', '_ed_py_pastel_sunset_rgb', '_ed_py_draw_chalk_deco_text', '_ed_py_draw_chalk_triangle_tunnel', '_ed_py_draw_chalk_oscilloscope_matrix', '_ed_py_render_chalk_tunnel_frame', '_ed_py_draw_alien_rune', '_ed_py_draw_alien_gyro_rings', '_ed_py_alien_plasma_im', '_ed_py_draw_alien_rune_swarm', '_ed_py_build_alien_ascii_art', '_ed_py_draw_alien_chorus_ascii_banner', '_ed_py_render_alien_crt_frame', '_ed_py_sanitize_char_colors', '_ed_py_paste_rgba_pil', '_ed_py_shift_edge_f32', '_ed_py_whip_format_token', '_ed_py_whip_font_path', '_ed_py_whip_word_sprite', '_ed_py_build_whip_layout', '_ed_py_draw_whip_dir_blur', '_ed_py_render_whip_frame', '_ED_PY_CRAYON_PALETTE', '_ed_py_crayon_font_path', '_ed_py_crayon_apply_tooth', '_ed_py_crayon_word_sprite', '_ed_py_build_crayon_layout', '_ed_py_draw_crayon_diamond', '_ed_py_render_crayon_frame', '_ed_py_kinescope_format_line', '_ed_py_kinescope_line_sprite', '_ed_py_kinescope_title_sprite', '_ed_py_render_kinescope_frame', '_ED_PY_CHROME80_STOPS', '_ed_py_sample_gradient_lut', '_ed_py_chrome80_word_sprite', '_ed_py_chrome80_sig_sprite', '_ed_py_build_chrome80_layout', '_ed_py_draw_chrome80_star_flare', '_ed_py_blend_chrome80_star_flare_f32', '_ed_py_draw_chrome80_star_iris', '_ed_py_render_chrome80_frame', '_editorial_py_build_modes11_18_context', '_editorial_py_render_mode11_18_frame', '_render_editorial_fullframe_style_video', 'render_editorial_liquid_video']
