"""GPU/CPU video renderer service — 100% exact implementation of render_chia_2_gpu.py."""
import glob
import json
import logging
import os
import random
import subprocess
import tempfile
from pathlib import Path
from django.conf import settings

logger = logging.getLogger(__name__)


def check_gpu_support() -> dict:
    """Kiểm tra GPU support cho encoding"""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"], 
            capture_output=True, text=True
        )
        encoders = result.stdout
        return {
            'nvenc': 'h264_nvenc' in encoders,
            'qsv': 'h264_qsv' in encoders,
            'videotoolbox': 'h264_videotoolbox' in encoders
        }
    except Exception:
        return {'nvenc': False, 'qsv': False, 'videotoolbox': False}


def get_best_encoder() -> tuple[str, list[str]]:
    """Chọn encoder tốt nhất có sẵn"""
    gpu_support = check_gpu_support()
    
    if gpu_support['nvenc']:
        return 'h264_nvenc', ['-preset', 'p1']
    elif gpu_support['qsv']:
        return 'h264_qsv', ['-preset', 'veryfast']
    elif gpu_support['videotoolbox']:
        return 'h264_videotoolbox', ['-allow_sw', '1']
    else:
        return 'libx264', ['-preset', 'ultrafast']


def run_ffmpeg(cmd: list[str], silent: bool = False):
    if not silent:
        logger.info("▶️ Running: %s", ' '.join(cmd))
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL if silent else None)


def get_video_duration(path: str) -> float:
    """Cache video duration với persistent cache"""
    cache_file = os.path.join(settings.BASE_DIR, "duration_cache.json")
    
    if os.path.exists(cache_file):
        try:
            with open(cache_file, 'r') as f:
                cache = json.load(f)
        except Exception:
            cache = {}
    else:
        cache = {}
    
    if path in cache:
        return cache[path]
    
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
         "default=noprint_wrappers=1:nokey=1", path],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    duration = float(result.stdout.strip())
    
    cache[path] = duration
    try:
        with open(cache_file, 'w') as f:
            json.dump(cache, f)
    except Exception:
        pass
    
    return duration


def create_background_loop_optimized(bg_video: str, target_duration: float, temp_dir: str, encoder: str, encoder_args: list[str]) -> str:
    """Tạo background loop với tối ưu hóa"""
    temp_bg_loop = os.path.join(temp_dir, "bg_loop.mp4")
    
    run_ffmpeg([
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", bg_video,
        "-t", str(target_duration),
        "-c:v", encoder, *encoder_args,
        "-an", "-avoid_negative_ts", "make_zero",
        temp_bg_loop
    ], silent=True)
    
    return temp_bg_loop


def render_shorts_gpu(main_video_path: str, output_path: str, bg_video_dir: str | None = None) -> str:
    """
    Exact implementation of render_single_gpu_optimized from render_chia_2_gpu.py
    """
    if bg_video_dir is None:
        bg_video_dir = os.path.join(settings.BASE_DIR, "video_chia_2")

    os.makedirs(bg_video_dir, exist_ok=True)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    bg_files = sorted(glob.glob(os.path.join(bg_video_dir, "*.mp4")))
    if not bg_files:
        logger.warning("No background videos found in %s. Using main video as background.", bg_video_dir)
        bg_video = main_video_path
    else:
        bg_video = random.choice(bg_files)

    encoder, encoder_args = get_best_encoder()
    logger.info("🎯 Sử dụng encoder: %s", encoder)

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_main = os.path.join(temp_dir, "main_speed.mp4")
        temp_bg_loop = os.path.join(temp_dir, "bg_loop.mp4")
        
        # Bước 1: Tăng tốc video chính với encoder tối ưu
        run_ffmpeg([
            "ffmpeg", "-y", "-i", main_video_path, 
            "-filter_complex", "[0:v]setpts=PTS/1[v];[0:a]atempo=1[a]",
            "-map", "[v]", "-map", "[a]", 
            "-c:v", encoder, *encoder_args,
            "-c:a", "aac", "-threads", "0",
            temp_main
        ], silent=True)
        
        main_duration = get_video_duration(temp_main)
        
        # Bước 2: Tạo background loop tối ưu
        temp_bg_loop = create_background_loop_optimized(
            bg_video, main_duration, temp_dir, encoder, *encoder_args
        )
        
        # Bước 3: Render cuối cùng với tối ưu hóa cao
        run_ffmpeg([
            "ffmpeg", "-y",
            "-i", temp_main,
            "-i", temp_bg_loop,
            "-filter_complex",
            "[0:v]scale=540:1080:flags=lanczos[left]; "
            "[1:v]scale=540:1080:flags=lanczos[right]; "
            "[left][right]hstack=inputs=2[v]",
            "-map", "[v]", "-map", "0:a",
            "-c:v", encoder, *encoder_args,
            "-crf", "20" if encoder == 'libx264' else "23",
            "-c:a", "aac", "-b:a", "128k",
            "-shortest", "-threads", "0",
            output_path
        ])

    logger.info("✅ Render xong: %s", output_path)
    return output_path
