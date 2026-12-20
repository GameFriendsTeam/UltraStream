import datetime
import json
import os
import subprocess
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional
from thumbnail import generate_thumbnail_from_video
from util.encoder import get_available_encoders
from util.helper import energy_effective, preset_for, add_suffix_to_filename

# Порядок предпочтения энкодеров для каждого кодека.
# Сначала идут энкодеры, принимающие обычные (software) кадры,
# затем энкодеры с загрузкой кадров в GPU (hwupload).
CODEC_ENCODER_CANDIDATES: dict[str, list[str]] = {
    'h264': ['h264_nvenc', 'h264_qsv', 'h264_amf', 'h264_d3d12va', 'h264_vaapi', 'h264_vulkan', 'libx264'],
    'hevc': ['hevc_nvenc', 'hevc_qsv', 'hevc_amf', 'hevc_d3d12va', 'hevc_vaapi', 'hevc_vulkan', 'libx265'],
    'av1': ['av1_nvenc', 'av1_qsv', 'av1_amf', 'av1_d3d12va', 'av1_vaapi', 'av1_vulkan', 'libsvtav1', 'libaom-av1'],
    'vp9': ['vp9_qsv', 'vp9_vaapi', 'libvpx-vp9'],
    'vp8': ['vp8_vaapi', 'libvpx'],
    'mpeg2video': ['mpeg2_qsv', 'mpeg2_vaapi', 'mpeg2video'],
    'mpeg4': ['mpeg4'],
}

SOFTWARE_ENCODERS = {'libx264', 'libx265', 'libsvtav1', 'libaom-av1', 'libvpx-vp9', 'libvpx', 'mpeg2video', 'mpeg4'}


def pick_video_encoder(codec_name: str, available_encoders: list[str]) -> str:
    codec = (codec_name or 'h264').lower()
    if codec == 'h265':
        codec = 'hevc'
    candidates = CODEC_ENCODER_CANDIDATES.get(codec, ['libx264'])
    available = set(available_encoders)
    for encoder in candidates:
        if encoder in available:
            return encoder
    return candidates[-1]


def encoder_hw_setup(encoder: str) -> tuple[list[str], str]:
    """Глобальные аргументы и суффикс видеофильтра для конкретного GPU-энкодера."""
    if 'vulkan' in encoder:
        return ['-init_hw_device', 'vulkan=hw'], 'format=nv12,hwupload'
    if 'vaapi' in encoder:
        return (['-init_hw_device', 'vaapi=hw:/dev/dri/renderD128', '-filter_hw_device', 'hw'],
                'format=nv12,hwupload')
    if 'd3d12va' in encoder:
        return ['-init_hw_device', 'd3d12va=hw'], 'format=nv12,hwupload'
    if 'qsv' in encoder:
        return ['-init_hw_device', 'qsv=hw', '-filter_hw_device', 'hw'], 'format=nv12,hwupload'
    if 'nvenc' in encoder or 'amf' in encoder:
        return [], 'format=nv12'
    return [], ''

_gpu_available_cache: Optional[bool] = None


def in_B_not_in_A(A: list, B: list) -> list:
    return [x for x in B if x not in set(A)]


def resolution_sorts(ls: list) -> list:
    return sorted(ls, key=lambda x: int(x.rstrip('p')), reverse=True)


def get_aspect_ratio(width: int, height: int) -> str:
    if width == height:
        return 'square'
    elif height > width:
        return 'vertical'
    else:
        return 'horizontal'


def calculate_resolution_for_format(height: int, aspect_ratio: str) -> tuple[int, int]:
    if aspect_ratio == 'vertical':
        width = int(height * 9 / 16)
    elif aspect_ratio == 'square':
        width = height
    else:
        width = int(height * 16 / 9)
    # Выравниваем до чётного (требование большинства кодеков)
    width = width if width % 2 == 0 else width + 1
    height = height if height % 2 == 0 else height + 1
    return (width, height)


def get_video_metadata_ffprobe(video_path: str) -> dict[str, Any]:
    cmd = [
        'ffprobe',
        '-v', 'quiet',
        '-print_format', 'json',
        '-show_format',
        '-show_streams',
        video_path
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe error: {result.stderr}")

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"Ошибка парсинга JSON от ffprobe: {e}")

    video_stream = next((s for s in data.get('streams', []) if s.get('codec_type') == 'video'), None)
    audio_stream = next((s for s in data.get('streams', []) if s.get('codec_type') == 'audio'), None)
    fmt = data.get('format', {})

    def parse_fps(r_frame_rate: str) -> float:
        try:
            if '/' in r_frame_rate:
                num, den = map(int, r_frame_rate.split('/'))
                return round(num / den, 3) if den != 0 else 0.0
            return float(r_frame_rate)
        except (ValueError, ZeroDivisionError):
            return 0.0

    def get_bit_depth(stream: Optional[dict]) -> Optional[int]:
        if not stream:
            return None
        bits = stream.get('bits_per_raw_sample')
        if bits:
            return int(bits)
        pix_fmt = stream.get('pix_fmt', '')
        if '10' in pix_fmt:
            return 10
        if '12' in pix_fmt:
            return 12
        if '16' in pix_fmt:
            return 16
        return 8

    pix_fmt = video_stream.get('pix_fmt') if video_stream else None
    bit_depth = get_bit_depth(video_stream)

    metadata = {
        'duration': float(fmt.get('duration', 0)),
        'size_bytes': int(fmt.get('size', 0)),
        'bitrate': int(fmt.get('bit_rate', 0)),
        'format_name': fmt.get('format_name'),
        'video_codec': video_stream.get('codec_name') if video_stream else None,
        'width': int(video_stream.get('width', 0)) if video_stream else None,
        'height': int(video_stream.get('height', 0)) if video_stream else None,
        'fps': parse_fps(video_stream.get('r_frame_rate', '0/1')) if video_stream else None,
        'pix_fmt': pix_fmt,
        'bit_depth': bit_depth,
        'is_10bit': bit_depth == 10,
        'audio_codec': audio_stream.get('codec_name') if audio_stream else None,
        'sample_rate': int(audio_stream.get('sample_rate', 0)) if audio_stream else None,
        'audio_channels': int(audio_stream.get('channels', 0)) if audio_stream else None,
    }
    return metadata


cache = {}


def get_videos(dir: str = './videos') -> dict[str, dict[str, Any]]:
    videos = {}
    if not Path(dir).exists():
        return videos
    for item in Path(dir).iterdir():
        if not item.is_dir():
            continue
        v_name = item.name
        if v_name in cache:
            videos[v_name] = cache[v_name]
            continue

        data_file = item / 'data.json'
        if not data_file.exists():
            continue

        v_data = {}
        with open(data_file, 'r', encoding='utf-8') as f:
            v_data = json.load(f)

        qualities = {}
        for q_item in item.iterdir():
            if not q_item.is_file():
                continue
            if q_item.name == 'data.json':
                continue
            q_name = q_item.stem
            qualities[q_name] = f"{dir}/{v_name}/{q_name}.mp4"

        videos[v_name] = {
            'title': v_data.get('title', ''),
            'description': v_data.get('description', ''),
            'year': v_data.get('year', 0),
            'thumbnail': v_data.get('thumbnail', ''),
            'format': v_data.get('format', 'horizontal'),
            'qualities': list(resolution_sorts(qualities.keys())),
            'files': qualities
        }
        cache[v_name] = videos[v_name]

    return videos


def get_bitrate(height: int, width: int, fps: int, bpp: float):
    return height * width * fps * bpp


def run_ffmpeg_with_progress(
        cmd: list[str],
        duration: float,
        progress_callback: Optional[Callable[[float], None]] = None
        ) -> None:
    run_cmd = [cmd[0], '-progress', 'pipe:1', '-nostats', *cmd[1:]]
    logs = deque(maxlen=200)
    proc = subprocess.Popen(
        run_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding='utf-8',
        errors='replace',
        bufsize=1,
    )
    last_us = 0
    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        logs.append(line)
        if line.startswith('out_time_us=') or line.startswith('out_time_ms='):
            value = line.split('=', 1)[1].strip()
            if value.isdigit():
                last_us = int(value)
        elif line.startswith('progress='):
            if progress_callback and duration and duration > 0:
                percent = min(99.0, max(0.0, last_us / 1_000_000.0 / duration * 100.0))
                progress_callback(percent)
    proc.stdout.close()
    returncode = proc.wait()
    if returncode != 0:
        tail = '\n'.join(list(logs)[-60:])
        raise RuntimeError(f"ffmpeg завершился с кодом {returncode}:\n{tail}")
    if progress_callback:
        progress_callback(100.0)


def make_multi_output_cmd(
        video_file: str,
        target_dir: str,
        resolutions: list,
        video_meta: dict,
        aspect_ratio: str = 'horizontal',
        no_effective: bool = False,
        target_codec: str = 'h264'
        ) -> tuple[list[str], list[str]]:
    # Выход всегда перекодируется в target_codec (по умолчанию H.264/AAC для MP4
    # и совместимости с браузерами), независимо от исходного кодека видео.
    available_encoders = get_available_encoders()
    eff_encoders, _ = energy_effective(available_encoders, [])
    encoders = eff_encoders if len(eff_encoders) > 0 and not no_effective else available_encoders
    encoder = pick_video_encoder(target_codec, encoders)
    use_gpu = encoder not in SOFTWARE_ENCODERS

    hw_global_args, hw_filter_suffix = encoder_hw_setup(encoder) if use_gpu else ([], '')
    cmd = [
        'ffmpeg',
        "-hide_banner",
        *hw_global_args,
        '-i', video_file,
    ]
    if not use_gpu:
        print("GPU not be used — используется программный декодер/энкодер.")
    else:
        print(f"Используется GPU-энкодер: {encoder}")

    original_height = video_meta.get('height', 0)
    original_width = video_meta.get('width', 0)
    fps = video_meta.get('fps') or 30
    if fps <= 0:
        fps = 30

    for res in resolutions:
        target_height = int(res[:-1])
        actual_height = min(target_height, original_height)
        width, actual_height = calculate_resolution_for_format(actual_height, aspect_ratio)

        if use_gpu:
            actual_height = max(actual_height, 180)
            width = max(width, 320)

        target_br = get_bitrate(actual_height, width, int(fps), 0.1)
        video_filter = f'scale={width}:{actual_height}:flags=lanczos'
        if use_gpu:
            if hw_filter_suffix:
                video_filter += f',{hw_filter_suffix}'
        else:
            video_filter += ',format=yuv420p'

        common_output_args = [
            '-map', '0:v:0',
            '-map', '0:a:0?',
            '-sn',
            '-dn',
            '-c:a', 'aac',
            '-b:a', '128k',
            '-movflags', '+faststart',
        ]
        if use_gpu:
            cmd += [
                '-vf', video_filter,
                '-c:v', encoder,
                '-b:v', str(int(target_br / 1000)) + 'k',
                *preset_for(encoder),
                *common_output_args,
                f'{target_dir}/{res}.mp4',
            ]
        else:
            if encoder in ('libx264', 'libx265'):
                software_quality_args = ['-crf', '23', '-preset', 'medium']
            elif encoder == 'libsvtav1':
                software_quality_args = ['-crf', '32', '-preset', '8']
            elif encoder in ('libaom-av1', 'libvpx-vp9'):
                software_quality_args = ['-crf', '32', '-b:v', '0']
            else:
                software_quality_args = []
            cmd += [
                '-vf', video_filter,
                '-c:v', encoder,
                '-b:v', str(int(target_br / 1000)) + 'k',
                *software_quality_args,
                *common_output_args,
                f'{target_dir}/{res}.mp4',
            ]

    video_files = [f'{target_dir}/{res}.mp4' for res in resolutions]
    return cmd, video_files


def upload_video(
        target_dir: str,
        video_file: str,
        title: str,
        description: str = '',
        thumbnail: str = '',
        no_effective: bool = False,
        progress_callback: Optional[Callable[[float], None]] = None,
        target_codec: str = 'h264'
        ) -> None:
    if not os.path.exists(video_file):
        raise Exception(f"Видео файл \"{video_file}\" не найден")

    if progress_callback:
        progress_callback(0)

    video_meta = get_video_metadata_ffprobe(video_file)

    video_width = video_meta.get('width', 0)
    video_height = video_meta.get('height', 0)
    aspect_ratio = get_aspect_ratio(video_width, video_height)

    original_scale = f"{video_height}p" if aspect_ratio == 'horizontal' else f"{video_width}p"

    if original_scale == '0p' or original_scale == '0':
        raise Exception('Не удалось получить метаданные видео')
    print(f"Original video scale: {original_scale}")
    print(f"Aspect ratio: {aspect_ratio} ({video_width}x{video_height})")

    resolutions = ['2160p', '1440p', '1080p', '720p', '480p', '360p']
    resolutions = [r for r in resolutions if int(r[:-1]) <= int(original_scale[:-1])]

    if len(resolutions) < 1:
        resolutions = [str(original_scale)+"p"]

    cmd, video_files = make_multi_output_cmd(
        video_file, target_dir, resolutions, video_meta, aspect_ratio, no_effective, target_codec)
    print("Resolutions:", resolutions)

    os.makedirs(target_dir, exist_ok=True)

    final_thumbnail = ""
    if thumbnail != "":
        final_thumbnail = add_suffix_to_filename(thumbnail, "_scaled")
        thumbnail_cmd = [
            "ffmpeg", "-y", "-i", thumbnail,
            "-vf", "scale=360:202:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2:black",
            final_thumbnail,
        ]
        subprocess.run(thumbnail_cmd, check=True, text=True, encoding='utf-8')
        os.unlink(thumbnail)

    if not final_thumbnail or not os.path.exists(final_thumbnail):
        video_id = Path(target_dir).name
        try:
            final_thumbnail = generate_thumbnail_from_video(video_file, video_id, size="360:202")
        except Exception as e:
            print(e)
            final_thumbnail = ''

    try:
        print("FFmpeg cmd:", cmd)
        run_ffmpeg_with_progress(cmd, video_meta.get('duration', 0), progress_callback)

        with open(f'{target_dir}/data.json', 'w', encoding='utf-8') as f:
            json.dump({
                'title': title,
                'description': description,
                'year': datetime.date.today().year,
                'thumbnail': final_thumbnail,
                'format': aspect_ratio,
                'codec': target_codec,
                'qualities': resolutions,
                'files': {res: str(Path(target_dir) / Path(res + '.mp4')) for res in resolutions}
            }, f, ensure_ascii=False, indent="\t")
    except Exception as e:
        print(e)
        raise


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Video manager')
    parser.add_argument('--upload', "-ul", action='store_true')
    parser.add_argument('--target-dir', '-td', type=str)
    parser.add_argument('--video-file', "-v", type=str)
    parser.add_argument('--title', "-ti", type=str)
    parser.add_argument('--description', "-d", type=str, default='')
    parser.add_argument('--thumbnail', "-th", type=str, default='')
    parser.add_argument('--codec', "-c", type=str, default='h264')
    args = parser.parse_args()
    if args.upload:
        if not all([args.target_dir, args.video_file, args.title]):
            parser.error('--target-dir, --video-file, --title обязательны при --upload')
        upload_video(args.target_dir, args.video_file, args.title, args.description, args.thumbnail,
                     target_codec=args.codec)