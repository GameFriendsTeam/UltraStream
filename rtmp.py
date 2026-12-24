from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Optional

from util.encoder import get_available_encoders
from util.helper import get_bitrate, preset_for

# ==================== НАСТРОЙКИ ====================
STREAM_ROOT = "static/stream"
RECONNECT_DELAY = 1.0

# Максимальное разрешение выходных вариантов по умолчанию (используется в start_rtmp,
# в т.ч. при вызове из srv.py без аргументов). Например: 1080, "1080p", "1920x1080",
# (1920, 1080). None или False — без ограничения (выше разрешения самого потока
# варианты всё равно не создаются).
MAX_RESOLUTION = None

# Доля бит/пиксель для расчёта среднего битрейта варианта
BITRATE_BPP = 0.07
# На сколько процентов maxrate выше среднего битрейта
MAXRATE_PERCENT = 10
# Множитель буфера VBV: bufsize = средний битрейт * BUFSIZE_MULTIPLIER
BUFSIZE_MULTIPLIER = 2

# Длительность HLS-сегмента в секундах (меньше — меньше задержка,
# но чаще ключевые кадры и больше нагрузка на кодер).
# Не ставьте меньше 0.6: при 0.5 ffmpeg пишет EXT-X-TARGETDURATION:0 (невалидный HLS).
HLS_SEGMENT_TIME = 0.6
# Сколько сегментов держать в плейлисте (окно ~HLS_SEGMENT_TIME * HLS_LIST_SIZE)
HLS_LIST_SIZE = 6

# Перекодировать звук в AAC. Если в потоке нет аудио — поставьте False
WITH_AUDIO = True

# Проба входа (байты / микросекунды). Меньше — быстрее старт эфира.
INPUT_PROBESIZE = "200000"
INPUT_ANALYZEDURATION = "200000"

raw_q = [
	(2160, int(2160/9*16), [60]),
	(1440, int(1440/9*16), [60]),
	(1080, int(1080/9*16), [60, 30]),
	(720, int(720/9*16), [60, 30]),
	(480, int(480/3*4), [30]),
	(360, int(360/3*4), [30]),
]
bitrates = [int(get_bitrate(height, width, fpss[0], BITRATE_BPP)) for height, width, fpss in raw_q]
QUALITIES = [
	(f"{raw_q[i][0]}p", raw_q[i][1], raw_q[i][0], bitrates[i],
	 int(bitrates[i] * (1 + MAXRATE_PERCENT / 100)), int(bitrates[i] * BUFSIZE_MULTIPLIER))
	for i in range(len(bitrates))
]


_available = get_available_encoders()
VIDEO_ENCODER = "h264_nvenc" if "h264_nvenc" in _available else "libx264"
if "nvenc" in VIDEO_ENCODER:
	# forced-idr нужен, чтобы h264_nvenc реально вставлял IDR-кадры по -force_key_frames
	VIDEO_ENCODER_ARGS = [
		*preset_for(VIDEO_ENCODER), "-tune", "ll", "-zerolatency", "1",
		"-rc", "cbr", "-forced-idr", "1", "-pix_fmt", "yuv420p",
	]
else:
	VIDEO_ENCODER_ARGS = ["-preset", "veryfast", "-tune", "zerolatency", "-pix_fmt", "yuv420p"]


@dataclass
class RtmpStream:
	stream_id: str
	stream_key: str
	port: int = 1935
	host: str = "0.0.0.0"
	max_resolution: object = None
	process: Optional[subprocess.Popen] = None
	ingest_process: Optional[subprocess.Popen] = None
	thread: Optional[threading.Thread] = None
	stop_flag: threading.Event = field(default_factory=threading.Event)
	input_width: Optional[int] = None
	input_height: Optional[int] = None
	input_fps: Optional[float] = None

	@property
	def hls_dir(self) -> str:
		return os.path.join(STREAM_ROOT, self.stream_id)

	@property
	def hls_path(self) -> str:
		return os.path.join(self.hls_dir, "master.m3u8")

	@property
	def hls_url(self) -> str:
		return "/" + self.hls_path.replace("\\", "/")

	@property
	def rtmp_url(self) -> str:
		return f"rtmp://{self.host}:{self.port}/live/{self.stream_id}"

	@property
	def is_running(self) -> bool:
		return any(
			p is not None and p.poll() is None
			for p in (self.ingest_process, self.process)
		)


_streams: dict[str, RtmpStream] = {}
_used_ports: set[int] = set()
_lock = threading.Lock()


def _allocate_port() -> int:
	port = 1935
	while port in _used_ports:
		port += 1
	_used_ports.add(port)
	return port


# ==================== РАЗРЕШЕНИЯ ====================

def _even(value: float) -> int:
	"""Округлить к ближайшему чётному вниз (требование H.264)."""
	v = int(value) // 2 * 2
	return v if v >= 2 else 2


def _parse_max_height(max_resolution) -> Optional[int]:
	"""Превращает max_resolution в ограничение по высоте кадра.

	None / False — без ограничения.
	Поддерживается: 1080, "1080", "1080p", "1080p60", "1920x1080", (1920, 1080).
	"""
	if max_resolution is None or max_resolution is False:
		return None
	if max_resolution is True:
		return None
	if isinstance(max_resolution, (int, float)):
		height = int(max_resolution)
	elif isinstance(max_resolution, str):
		text = max_resolution.strip().lower().replace(" ", "")
		if text in ("", "none", "false", "off", "unlimited"):
			return None
		if "x" in text:
			m = re.match(r"^(\d+)x(\d+)$", text)
			height = int(m.group(2)) if m else 0
		else:
			m = re.match(r"^(\d+)(?:p\d*)?$", text)
			height = int(m.group(1)) if m else 0
	elif isinstance(max_resolution, (tuple, list)) and len(max_resolution) == 2:
		height = int(max_resolution[1])
	else:
		height = 0
	if height <= 0:
		raise ValueError(
			f"Неверное max_resolution={max_resolution!r}: "
			"укажите '1080p', 1080, (1920, 1080), None или False"
		)
	return height


def _fps_label(fps: float) -> str:
	"""Суффикс fps для названия качества: 60 → '60', 30/25 → ''."""
	if fps and fps > 30.5:
		return str(int(round(fps)))
	return ""


def _quality_name(height: int, fps: float) -> str:
	return f"{height}p{_fps_label(fps)}"


def _make_quality(name: str, width: int, height: int, fps: float):
	width = _even(width)
	height = _even(height)
	bitrate = int(get_bitrate(height, width, fps, BITRATE_BPP))
	return (
		name, width, height, bitrate,
		int(bitrate * (1 + MAXRATE_PERCENT / 100)),
		int(bitrate * BUFSIZE_MULTIPLIER),
	)


def _target_fps(fpss: list, input_fps) -> float:
	"""Максимальный fps варианта из raw_q, не превышающий fps входного потока."""
	if not input_fps or input_fps <= 0:
		return fpss[0]
	allowed = [f for f in fpss if f <= input_fps + 0.5]
	if allowed:
		return max(allowed)
	# Вход медленнее минимального fps из raw_q — не ускоряем, оставляем как есть
	return input_fps


def _qualities_for_stream(input_width: int, input_height: int, input_fps, max_resolution=None):
	"""Варианты для конкретного входного потока: без апскейла и не выше лимита.

	Разрешение не больше входного, fps — не больше входного (из списка
	допустимых fps в raw_q), имя содержит fps при > 30: '1080p60', '720p60', '480p'.
	"""
	max_height = _parse_max_height(max_resolution)
	limit_height = input_height if max_height is None else min(input_height, max_height)
	qualities = []
	for height, width, fpss in raw_q:
		if height > limit_height:
			continue
		fps = _target_fps(fpss, input_fps)
		qualities.append(_make_quality(_quality_name(height, fps), width, height, fps))
	if qualities:
		return qualities

	# Поток меньше самого маленького готового варианта (или лимит ниже 360p):
	# делаем один вариант ровно по размеру потока, без увеличения.
	target_height = _even(limit_height)
	target_width = _even(target_height * input_width / input_height) if input_height else 2
	fps = min(input_fps, 60) if input_fps and input_fps > 0 else 30
	return [_make_quality(_quality_name(target_height, fps), target_width, target_height, fps)]


def _all_qualities():
	"""Канонические варианты из raw_q (fps по умолчанию, fpss[0])."""
	return [
		_make_quality(_quality_name(height, fpss[0]), width, height, fpss[0])
		for height, width, fpss in raw_q
	]


def _quality_fps_filter(name: str, input_fps) -> Optional[int]:
	"""Какой fps принудительно выставить варианту (None — не менять)."""
	if not input_fps or input_fps <= 0:
		return None
	m = re.search(r"p(\d+)$", name)
	target = int(m.group(1)) if m else (30 if input_fps > 30.5 else input_fps)
	if abs(input_fps - target) > 0.5:
		return int(round(target))
	return None


def _possible_quality_names(max_resolution=None) -> list[str]:
	"""Какие варианты вообще возможны с учётом лимита (без учёта размера входа)."""
	max_height = _parse_max_height(max_resolution)
	names = [q[0] for q in QUALITIES if max_height is None or q[2] <= max_height]
	if not names and max_height is not None:
		names = [f"{_even(max_height)}p"]
	return names


# ==================== КОМАНДЫ FFMPEG ====================

def _build_ingest_cmd(stream: RtmpStream) -> list[str]:
	"""Первый ffmpeg: принимает RTMP, копирует поток во FLV-pipe для второго."""
	return [
		"ffmpeg", "-y", "-hide_banner", "-loglevel", "info", "-nostats",
		"-flags", "low_delay",
		"-probesize", INPUT_PROBESIZE, "-analyzeduration", INPUT_ANALYZEDURATION,
		"-f", "flv", "-listen", "1", "-i", stream.rtmp_url,
		"-map", "0:v:0", "-map", "0:a:0?",
		"-c", "copy",
		"-flush_packets", "1",
		"-f", "flv", "pipe:1",
	]


def _build_hls_cmd(stream: RtmpStream, qualities=None) -> list[str]:
	"""Второй ffmpeg: читает FLV из pipe и кодирует выбранные HLS-варианты."""
	if qualities is None:
		qualities = _all_qualities()
	hls_dir = stream.hls_dir.replace("\\", "/")
	count = len(qualities)

	chains = []
	for i, (name, width, height, *_) in enumerate(qualities):
		fps_filter = _quality_fps_filter(name, stream.input_fps)
		prefix = f"fps={fps_filter}," if fps_filter else ""
		chains.append(
			f"[v{i}]{prefix}scale={width}:{height}:force_original_aspect_ratio=decrease,"
			f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2[v{i}o]"
		)
	scales = ";".join(chains)
	if count == 1:
		filter_complex = scales
	else:
		split_labels = "".join(f"[v{i}]" for i in range(count))
		filter_complex = f"[0:v]split={count}{split_labels};{scales}"

	maps: list[str] = []
	video_args: list[str] = ["-c:v", VIDEO_ENCODER, *VIDEO_ENCODER_ARGS]
	for i, (_, _, _, bitrate, maxrate, bufsize) in enumerate(qualities):
		maps += ["-map", f"[v{i}o]"]
		if WITH_AUDIO:
			maps += ["-map", "0:a:0?"]
		video_args += [
			f"-b:v:{i}", f"{bitrate // 1000}k",
			f"-maxrate:v:{i}", f"{maxrate // 1000}k",
			f"-bufsize:v:{i}", f"{bufsize // 1000}k",
			f"-force_key_frames:v:{i}", f"expr:gte(t,n_forced*{HLS_SEGMENT_TIME})",
		]

	if WITH_AUDIO:
		var_stream_map = " ".join(
			f"v:{i},a:{i},name:{name}" for i, (name, *_) in enumerate(qualities)
		)
		audio_args = ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
	else:
		var_stream_map = " ".join(
			f"v:{i},name:{name}" for i, (name, *_) in enumerate(qualities)
		)
		audio_args = []

	return [
		"ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
		"-flags", "low_delay",
		"-probesize", INPUT_PROBESIZE, "-analyzeduration", INPUT_ANALYZEDURATION,
		"-f", "flv", "-i", "pipe:0",

		"-filter_complex", filter_complex,
		*maps,
		*video_args,
		*audio_args,

		"-f", "hls",
		"-hls_time", str(HLS_SEGMENT_TIME),
		"-hls_list_size", str(HLS_LIST_SIZE),
		"-hls_flags", "delete_segments+independent_segments+omit_endlist+temp_file",
		"-master_pl_name", "master.m3u8",
		"-var_stream_map", var_stream_map,
		"-hls_segment_filename", f"{hls_dir}/%v/seg_%03d.ts",
		f"{hls_dir}/%v/index.m3u8",
	]


# ==================== ПРИЁМ И ПЕРЕКОДИРОВАНИЕ ====================

def _forward_stderr_line(raw: bytes) -> None:
	try:
		sys.stderr.write(raw.decode("utf-8", "replace"))
		sys.stderr.flush()
	except Exception:
		pass


def _drain_stderr(proc: subprocess.Popen) -> None:
	try:
		for line in iter(proc.stderr.readline, b""):
			_forward_stderr_line(line)
	except Exception:
		pass
	finally:
		try:
			proc.stderr.close()
		except Exception:
			pass


_RESOLUTION_RE = re.compile(r"(?<!\d)(\d{2,5})x(\d{2,5})(?!\d)")
_FPS_RE = re.compile(r"([\d.]+)\s+fps")
_TBR_RE = re.compile(r"([\d.]+)\s+tbr")


def _parse_video_line(line: str):
	"""Достаёт (width, height, fps) из строки ffmpeg 'Stream #0:0: Video: ...'."""
	if "Video:" not in line or "Stream #" not in line:
		return None
	size = _RESOLUTION_RE.search(line)
	if not size:
		return None
	width, height = int(size.group(1)), int(size.group(2))
	if width <= 0 or height <= 0:
		return None
	fps_match = _FPS_RE.search(line) or _TBR_RE.search(line)
	fps = None
	if fps_match:
		try:
			fps = float(fps_match.group(1))
		except ValueError:
			fps = None
	return width, height, fps


def _read_input_info(ingest: subprocess.Popen):
	"""Читает stderr первого ffmpeg, пока не узнает разрешение входа."""
	while True:
		raw = ingest.stderr.readline()
		if not raw:
			return None
		_forward_stderr_line(raw)
		info = _parse_video_line(raw.decode("utf-8", "replace"))
		if info:
			return info


def _terminate_process(proc: Optional[subprocess.Popen]) -> None:
	if proc is None or proc.poll() is not None:
		return
	try:
		proc.terminate()
	except OSError:
		pass


def _ingest_once(stream: RtmpStream) -> None:
	ingest = subprocess.Popen(
		_build_ingest_cmd(stream),
		stdin=subprocess.DEVNULL,
		stdout=subprocess.PIPE,
		stderr=subprocess.PIPE,
	)
	stream.ingest_process = ingest
	transcode: Optional[subprocess.Popen] = None
	drain_thread: Optional[threading.Thread] = None
	try:
		if stream.stop_flag.is_set():
			return

		video = _read_input_info(ingest)
		if video is None:
			return
		width, height, fps = video
		stream.input_width, stream.input_height, stream.input_fps = width, height, fps
		qualities = _qualities_for_stream(width, height, fps, stream.max_resolution)
		if not qualities or stream.stop_flag.is_set():
			return

		# чистим хвосты прошлого подключения (набор качеств мог измениться)
		shutil.rmtree(stream.hls_dir, ignore_errors=True)
		os.makedirs(stream.hls_dir, exist_ok=True)

		drain_thread = threading.Thread(target=_drain_stderr, args=(ingest,), daemon=True)
		drain_thread.start()

		transcode = subprocess.Popen(
			_build_hls_cmd(stream, qualities),
			stdin=ingest.stdout,
			stdout=sys.stdout,
			stderr=sys.stderr,
		)
		stream.process = transcode
		# родительский конец pipe закрываем, чтобы transcode получил EOF при выходе ingest
		ingest.stdout.close()
		if stream.stop_flag.is_set():
			_terminate_process(transcode)
			_terminate_process(ingest)

		transcode.wait()
		# если перекодировщик упал раньше — рвём приём, чтобы OBS переподключился
		if ingest.poll() is None:
			_terminate_process(ingest)
	finally:
		try:
			ingest.stdout.close()
		except Exception:
			pass
		_terminate_process(transcode)
		_terminate_process(ingest)
		for proc in (transcode, ingest):
			if proc is None:
				continue
			try:
				proc.wait(timeout=3)
			except subprocess.TimeoutExpired:
				try:
					proc.kill()
					proc.wait(timeout=2)
				except Exception:
					pass
		if drain_thread is not None:
			drain_thread.join(timeout=2)
		else:
			try:
				ingest.stderr.close()
			except Exception:
				pass
		if stream.process is transcode:
			stream.process = None
		if stream.ingest_process is ingest:
			stream.ingest_process = None


def _ingest_loop(stream: RtmpStream) -> None:
	while not stream.stop_flag.is_set():
		os.makedirs(stream.hls_dir, exist_ok=True)
		try:
			_ingest_once(stream)
		except Exception:
			traceback.print_exc()
		# после ухода OBS убираем устаревшие HLS-файлы, чтобы плеер ждал эфир
		if not stream.stop_flag.is_set():
			shutil.rmtree(stream.hls_dir, ignore_errors=True)
		if stream.stop_flag.wait(RECONNECT_DELAY):
			break


# ==================== ПУБЛИЧНОЕ API ====================

def start_rtmp(stream_key: str, max_resolution=MAX_RESOLUTION) -> dict:
	_parse_max_height(max_resolution)
	with _lock:
		stream_id = uuid.uuid4().hex[:8]
		port = _allocate_port()
		stream = RtmpStream(
			stream_id=stream_id,
			stream_key=stream_key,
			port=port,
			max_resolution=max_resolution,
		)
		_streams[stream_id] = stream
		os.makedirs(stream.hls_dir, exist_ok=True)

	thread = threading.Thread(target=_ingest_loop, args=(stream,), daemon=True)
	stream.thread = thread
	thread.start()

	return {
		"stream_id": stream.stream_id,
		"stream_key": stream.stream_key,
		"port": stream.port,
		"rtmp_url": stream.rtmp_url,
		"hls_path": stream.hls_path,
		"hls_url": stream.hls_url,
		"encoder": VIDEO_ENCODER,
		"qualities": _possible_quality_names(max_resolution),
		"max_resolution": max_resolution,
	}


def stop_rtmp(stream_id: str, cleanup_files: bool = True) -> bool:
	with _lock:
		stream = _streams.pop(stream_id, None)
		if stream is not None:
			_used_ports.discard(stream.port)

	if stream is None:
		return False

	stream.stop_flag.set()
	_terminate_process(stream.ingest_process)
	_terminate_process(stream.process)
	if stream.thread is not None and stream.thread is not threading.current_thread():
		stream.thread.join(timeout=8)
	_terminate_process(stream.ingest_process)
	_terminate_process(stream.process)
	if stream.process is not None and stream.process.poll() is None:
		try:
			stream.process.kill()
		except OSError:
			pass
	if stream.ingest_process is not None and stream.ingest_process.poll() is None:
		try:
			stream.ingest_process.kill()
		except OSError:
			pass

	if cleanup_files:
		shutil.rmtree(stream.hls_dir, ignore_errors=True)
	return True


def _quality_names_for(s: RtmpStream) -> list[str]:
	if s.input_width and s.input_height:
		try:
			return [q[0] for q in _qualities_for_stream(s.input_width, s.input_height, s.input_fps, s.max_resolution)]
		except Exception:
			pass
	return _possible_quality_names(s.max_resolution)


def list_streams() -> list[dict]:
	with _lock:
		snapshot = list(_streams.values())
	return [
		{
			"stream_id": s.stream_id,
			"stream_key": s.stream_key,
			"port": s.port,
			"running": s.is_running,
			"hls_url": s.hls_url,
			"qualities": _quality_names_for(s),
			"max_resolution": s.max_resolution,
			"input_width": s.input_width,
			"input_height": s.input_height,
			"input_fps": s.input_fps,
		}
		for s in snapshot
	]


def stop_all() -> None:
	for stream_id in list(_streams.keys()):
		stop_rtmp(stream_id)


if __name__ == "__main__":
	info = start_rtmp("test")
	print("RTMP url   :", info["rtmp_url"])
	print("OBS Server :", info["rtmp_url"].replace("0.0.0.0", "127.0.0.1").rsplit("/", 1)[0])
	print("OBS Key    :", info["stream_id"])
	print("HLS master :", info["hls_path"])
	print("Варианты   :", ", ".join(info["qualities"]))
	try:
		while True:
			time.sleep(1)
	except KeyboardInterrupt:
		pass
	finally:
		stop_all()
