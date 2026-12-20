from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Callable, Optional

import httpx

from .config import BIN_DIR, BUNDLED_BIN_DIR, TOOL_META_FILE
from .models import EncoderProbeResult

FFMPEG_RELEASE_ZIP_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

_cached_probe: Optional[EncoderProbeResult] = None


def ensure_ffmpeg_in_path() -> Optional[str]:
    """Ensure the active ffmpeg/ffprobe directory is prepended to PATH for yt-dlp FFmpegFD."""
    ff = find_ffmpeg()
    if ff:
        ff_dir = str(Path(ff).parent)
        cur_path = os.environ.get("PATH", "")
        parts = cur_path.split(os.pathsep) if cur_path else []
        if ff_dir not in parts:
            os.environ["PATH"] = ff_dir + os.pathsep + cur_path
    return ff


def find_ffmpeg() -> Optional[str]:
    # Prefer user BIN_DIR (auto-updated) over bundled BUNDLED_BIN_DIR
    for d in (BIN_DIR, BUNDLED_BIN_DIR):
        cand = d / "ffmpeg.exe"
        if cand.exists():
            return str(cand)
    which = shutil.which("ffmpeg")
    if which:
        return which
    for candidate in (
        Path("C:/ffmpeg/bin/ffmpeg.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Links/ffmpeg.exe",
    ):
        if candidate.exists():
            return str(candidate)
    return None


def find_ffprobe() -> Optional[str]:
    for d in (BIN_DIR, BUNDLED_BIN_DIR):
        cand = d / "ffprobe.exe"
        if cand.exists():
            return str(cand)
    which = shutil.which("ffprobe")
    if which:
        return which
    for candidate in (
        Path("C:/ffmpeg/bin/ffprobe.exe"),
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/WinGet/Links/ffprobe.exe",
    ):
        if candidate.exists():
            return str(candidate)
    return None


def get_ffmpeg_version() -> str:
    ff = find_ffmpeg()
    if not ff:
        return "未導入"
    try:
        res = subprocess.run(
            [ff, "-version"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        first = (res.stdout or "").splitlines()[0] if res.stdout else ""
        m = re.search(r"ffmpeg version\s+([^\s-]+)", first)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "導入済み"


def _test_encoder(ffmpeg_path: str, encoder: str) -> bool:
    """Actually initialize the encoder on a 1-frame dummy input to verify GPU driver support."""
    try:
        cmd = [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=640x360:r=30:d=0.2",
            "-pix_fmt",
            "yuv420p",
            "-frames:v",
            "1",
            "-c:v",
            encoder,
            "-f",
            "null",
            "-",
        ]
        res = subprocess.run(
            cmd,
            capture_output=True,
            timeout=12,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return res.returncode == 0
    except Exception:
        return False


def probe_encoders(force: bool = False) -> EncoderProbeResult:
    global _cached_probe
    if _cached_probe is not None and not force:
        return _cached_probe

    ffmpeg_path = ensure_ffmpeg_in_path()
    ffprobe_path = find_ffprobe()
    if not ffmpeg_path:
        _cached_probe = EncoderProbeResult(
            ffmpeg_found=False,
            ffmpeg_path=None,
            ffprobe_path=ffprobe_path,
            available_hw=[],
            encoders_by_codec={},
            recommended_hw="cpu",
        )
        return _cached_probe

    candidates = {
        "h264": ["h264_nvenc", "h264_qsv", "h264_amf", "libx264"],
        "h265": ["hevc_nvenc", "hevc_qsv", "hevc_amf", "libx265"],
        "av1": ["av1_nvenc", "av1_qsv", "av1_amf", "libsvtav1"],
    }

    try:
        listed = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=6,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    except Exception:
        listed = ""

    encoders_by_codec: dict[str, list[str]] = {"h264": [], "h265": [], "av1": []}
    hw_found: set[str] = set()

    for codec, enc_list in candidates.items():
        for enc in enc_list:
            if enc not in listed:
                continue
            if enc.startswith(("libx", "libsvt")):
                encoders_by_codec[codec].append(enc)
            elif _test_encoder(ffmpeg_path, enc):
                encoders_by_codec[codec].append(enc)
                if "nvenc" in enc:
                    hw_found.add("nvenc")
                elif "qsv" in enc:
                    hw_found.add("qsv")
                elif "amf" in enc:
                    hw_found.add("amf")

    ordered_hw = [h for h in ("nvenc", "qsv", "amf") if h in hw_found]
    recommended = ordered_hw[0] if ordered_hw else "cpu"

    _cached_probe = EncoderProbeResult(
        ffmpeg_found=True,
        ffmpeg_path=ffmpeg_path,
        ffprobe_path=ffprobe_path,
        available_hw=ordered_hw,
        encoders_by_codec=encoders_by_codec,
        recommended_hw=recommended,
    )
    return _cached_probe


async def download_ffmpeg(
    progress_cb: Optional[Callable[[float, str], None]] = None,
    version_tag: Optional[str] = None,
) -> EncoderProbeResult:
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    tmp_zip = BIN_DIR / "ffmpeg_download.zip"

    if progress_cb:
        progress_cb(0.02, "FFmpegビルドをダウンロード中...")

    async with httpx.AsyncClient(
        follow_redirects=True,
        timeout=httpx.Timeout(120.0, connect=15.0, read=30.0),
        headers={"User-Agent": "NicoTubeStudio/1.0"},
    ) as client:
        async with client.stream("GET", FFMPEG_RELEASE_ZIP_URL) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or 0)
            downloaded = 0
            with open(tmp_zip, "wb") as f:
                async for chunk in resp.aiter_bytes(chunk_size=1024 * 256):
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total > 0 and progress_cb:
                        pct = min(0.85, 0.05 + 0.80 * (downloaded / total))
                        progress_cb(pct, f"FFmpegをダウンロード中... ({downloaded // (1024*1024)} MB)")

    if progress_cb:
        progress_cb(0.88, "FFmpegを展開中...")

    def _extract_binaries() -> None:
        with zipfile.ZipFile(tmp_zip, "r") as zf:
            for member in zf.namelist():
                low = member.lower()
                if low.endswith("/bin/ffmpeg.exe") or low.endswith("/bin/ffprobe.exe"):
                    filename = Path(member).name
                    target = BIN_DIR / filename
                    tmp_target = BIN_DIR / f"{filename}.new"
                    with zf.open(member) as src, open(tmp_target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    tmp_target.replace(target)

    await asyncio.to_thread(_extract_binaries)

    try:
        tmp_zip.unlink(missing_ok=True)
    except Exception:
        pass

    if version_tag:
        try:
            meta = json.loads(TOOL_META_FILE.read_text(encoding="utf-8")) if TOOL_META_FILE.exists() else {}
            meta["ffmpeg_version"] = version_tag
            TOOL_META_FILE.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        except Exception:
            pass

    if progress_cb:
        progress_cb(0.95, "ハードウェアエンコーダを検証中...")

    ensure_ffmpeg_in_path()
    result = await asyncio.to_thread(probe_encoders, True)
    if progress_cb:
        progress_cb(1.0, "FFmpegの準備が完了しました")
    return result


def get_video_metadata(video_path: str) -> tuple[int, int, float, float]:
    """Return (width, height, fps, duration_sec) using ffprobe."""
    ffprobe = find_ffprobe()
    if not ffprobe:
        return 1920, 1080, 30.0, 0.0

    cmd = [
        ffprobe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        video_path,
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    data = json.loads(res.stdout or "{}")
    width, height, fps, duration = 1920, 1080, 30.0, 0.0

    fmt = data.get("format") or {}
    if fmt.get("duration"):
        try:
            duration = float(fmt["duration"])
        except Exception:
            pass

    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            width = int(stream.get("width") or 1920)
            height = int(stream.get("height") or 1080)
            r_fps = stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "30/1"
            try:
                num, den = r_fps.split("/")
                val = float(num) / max(1.0, float(den))
                if 1.0 <= val <= 240.0:
                    fps = val
            except Exception:
                pass
            if not duration and stream.get("duration"):
                try:
                    duration = float(stream["duration"])
                except Exception:
                    pass
            break

    return width, height, fps, duration


def get_audio_codec(video_path: str) -> str:
    """Return the first audio stream codec_name (lowercase), or empty string."""
    ffprobe = find_ffprobe()
    if not ffprobe:
        return ""
    cmd = [
        ffprobe,
        "-v",
        "quiet",
        "-select_streams",
        "a:0",
        "-show_entries",
        "stream=codec_name",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        video_path,
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return (res.stdout or "").strip().lower()
    except Exception:
        return ""


def get_video_codec(video_path: str) -> str:
    """Return the first video stream codec_name (lowercase), or empty string."""
    ffprobe = find_ffprobe()
    if not ffprobe:
        return ""
    cmd = [
        ffprobe,
        "-v",
        "quiet",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_name",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        video_path,
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return (res.stdout or "").strip().lower()
    except Exception:
        return ""


def get_video_stream_start_time(video_path: str) -> Optional[float]:
    """Return video stream start_time in seconds if available."""
    ffprobe = find_ffprobe()
    if not ffprobe:
        return None
    cmd = [
        ffprobe,
        "-v",
        "quiet",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=start_time",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        video_path,
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        val = (res.stdout or "").strip()
        if not val or val.upper() == "N/A":
            return None
        return float(val)
    except Exception:
        return None


def resolve_hw_decode_args(
    hw_encoder: str,
    probe: EncoderProbeResult,
    cuda_resident: bool = False,
) -> list[str]:
    """Use zero-copy CUDA decode only when the entire filter/encode chain stays on GPU.

    Plain `-hwaccel auto` forces DXVA GPU->RAM readback and slows NVENC transcoding by >2x
    compared to multi-threaded CPU decode.
    """
    chosen = probe.recommended_hw if hw_encoder == "auto" else hw_encoder
    if cuda_resident and chosen == "nvenc" and "nvenc" in probe.available_hw:
        return ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    return []


def get_media_start_time(video_path: str) -> float:
    """Return container format start_time in seconds (useful after -c copy -copyts)."""
    ffprobe = find_ffprobe()
    if not ffprobe:
        return 0.0
    cmd = [
        ffprobe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        video_path,
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        data = json.loads(res.stdout or "{}")
        st = (data.get("format") or {}).get("start_time")
        return float(st) if st is not None else 0.0
    except Exception:
        return 0.0


def resolve_ffmpeg_video_args(
    codec: str,
    hw_encoder: str,
    quality_cq: int,
    preset_speed: str,
    probe: EncoderProbeResult,
) -> list[str]:
    """Build hardware/software video encoder flags for FFmpeg."""
    chosen_hw = hw_encoder
    if chosen_hw == "auto":
        chosen_hw = probe.recommended_hw

    def _pick_for_codec(target_codec: str) -> Optional[str]:
        c_avail = probe.encoders_by_codec.get(target_codec, [])
        if not c_avail:
            return None
        if target_codec == "h264":
            prefix_map = {"nvenc": "h264_nvenc", "qsv": "h264_qsv", "amf": "h264_amf"}
            sw_fb = "libx264"
        elif target_codec == "h265":
            prefix_map = {"nvenc": "hevc_nvenc", "qsv": "hevc_qsv", "amf": "hevc_amf"}
            sw_fb = "libx265"
        else:
            prefix_map = {"nvenc": "av1_nvenc", "qsv": "av1_qsv", "amf": "av1_amf"}
            sw_fb = "libsvtav1"
        if chosen_hw == "cpu":
            if sw_fb in c_avail:
                return sw_fb
            return next((cand for cand in c_avail if cand.startswith("lib")), None)
        target = prefix_map.get(chosen_hw)
        if target and target in c_avail:
            return target
        return c_avail[0]

    # Never fall back to an encoder absent from the active FFmpeg build (e.g. libsvtav1 on essentials).
    fallback_chain = {
        "av1": ("av1", "h265", "h264"),
        "h265": ("h265", "h264"),
        "h264": ("h264",),
    }.get(codec, ("h264",))

    enc: Optional[str] = None
    for cand_codec in fallback_chain:
        enc = _pick_for_codec(cand_codec)
        if enc:
            break
    if not enc:
        enc = "libx264"

    if "nvenc" in enc:
        p_map = {"fast": "p1", "medium": "p4", "slow": "p6"}
        extra = (
            ["-rc-lookahead", "0", "-spatial-aq", "0", "-multipass", "disabled"]
            if preset_speed == "fast"
            else []
        )
        return [
            "-c:v", enc,
            "-preset", p_map.get(preset_speed, "p4"),
            "-rc", "vbr",
            "-cq", str(quality_cq),
            "-b:v", "0",
            *extra,
            "-pix_fmt", "yuv420p",
        ]
    if "qsv" in enc:
        p_map = {"fast": "veryfast", "medium": "faster", "slow": "medium"}
        extra = ["-look_ahead", "0"] if preset_speed == "fast" else []
        return [
            "-c:v", enc,
            "-preset", p_map.get(preset_speed, "faster"),
            "-global_quality", str(quality_cq),
            *extra,
            "-pix_fmt", "yuv420p",
        ]
    if "amf" in enc:
        q_map = {"fast": "speed", "medium": "balanced", "slow": "quality"}
        extra = ["-preanalysis", "false"] if preset_speed == "fast" else []
        return [
            "-c:v", enc,
            "-quality", q_map.get(preset_speed, "balanced"),
            "-rc", "qvbr",
            "-qvbr_quality_level", str(quality_cq),
            *extra,
            "-pix_fmt", "yuv420p",
        ]

    # CPU fallback
    if enc == "libsvtav1":
        p_map = {"fast": "8", "medium": "6", "slow": "4"}
        return ["-c:v", enc, "-preset", p_map.get(preset_speed, "6"), "-crf", str(quality_cq), "-pix_fmt", "yuv420p"]
    return ["-c:v", enc, "-preset", preset_speed, "-crf", str(quality_cq), "-pix_fmt", "yuv420p"]
