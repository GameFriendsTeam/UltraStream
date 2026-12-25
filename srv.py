import atexit
from pathlib import Path
import tempfile
from urllib.request import urlopen
from email.utils import parsedate_to_datetime
from flask import Flask, abort, render_template, request, redirect, url_for, flash, Response, send_file, jsonify
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from rtmp import list_streams, start_rtmp, stop_rtmp, stop_all
from werkzeug.utils import secure_filename
from loader import get_videos, upload_video
from dotenv import load_dotenv
from anyascii import anyascii

from util.advancement import get_AD_path, check_ad_available
from util.helper import chance
import mimetypes
import uuid
import thumbnail
import sqlite3
import os
import traceback
import hashlib
import threading
import time

mimetypes.add_type("application/vnd.apple.mpegurl", ".m3u8")
mimetypes.add_type("video/mp2t", ".ts")

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", "MUST-BE-FILLED")

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

with urlopen("https://www.google.com", timeout=5) as response:
	utc_time = parsedate_to_datetime(response.headers["Date"])
local_time = utc_time.astimezone()


@app.after_request
def _no_cache_hls(response):
	# live-HLS не должен кэшироваться браузером: плейлисты обновляются каждые ~0.6с
	if request.path.startswith("/static/stream/"):
		response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
		response.headers["Pragma"] = "no-cache"
		response.headers["Expires"] = "0"
	return response

VERSION = "1.4.0b1"
NO_VIDEOS = False
NO_STREAMS = False
ENABLE_PRANK = False
ENABLE_ADVANCEMENT = False
AD_DIR = "advancement/"
PM = False

def get_version():
	return VERSION



def get_db():
	conn = sqlite3.connect('users.db')
	conn.row_factory = sqlite3.Row
	return conn


def init_db():
	conn = get_db()
	# Users
	conn.execute('''
		CREATE TABLE IF NOT EXISTS users (
			id INTEGER PRIMARY KEY AUTOINCREMENT,
			username TEXT UNIQUE NOT NULL,
			password TEXT NOT NULL
		)
	''')
	# Comments
	conn.execute('''
		CREATE TABLE IF NOT EXISTS comments (
			id INTEGER PRIMARY KEY AUTOINCREMENT,
			video_id TEXT NOT NULL,
			user_id INTEGER NOT NULL,
			username TEXT NOT NULL,
			text TEXT NOT NULL,
			created_at DATETIME DEFAULT CURRENT_TIMESTAMP
		)
	''')
	# Views history
	conn.execute('''
		CREATE TABLE IF NOT EXISTS watch_history (
			id INTEGER PRIMARY KEY AUTOINCREMENT,
			user_id INTEGER NOT NULL,
			video_id TEXT NOT NULL,
			watched_at DATETIME DEFAULT CURRENT_TIMESTAMP,
			UNIQUE(user_id, video_id)
		)
	''')
	# Views counter
	conn.execute('''
		CREATE TABLE IF NOT EXISTS video_views (
			video_id TEXT PRIMARY KEY,
			views INTEGER DEFAULT 0
		)
	''')
	# Videos on channels
	conn.execute('''
		CREATE TABLE IF NOT EXISTS video_owners (
			video_id TEXT PRIMARY KEY,
			user_id INTEGER NOT NULL,
			username TEXT NOT NULL
		)
	''')
	conn.commit()
	conn.close()


init_db()


class User(UserMixin):
	def __init__(self, id, username):
		self.id = id
		self.username = username


@login_manager.user_loader
def load_user(user_id):
	conn = get_db()
	user = conn.execute('SELECT * FROM users WHERE id = ?',
						(user_id,)).fetchone()
	conn.close()
	if user:
		return User(user['id'], user['username'])
	return None


# ==================== ВИДЕО ====================
VIDEOS_DIR = 'videos'
VIDEOS = get_videos(VIDEOS_DIR)


def get_video_path(video_id, quality):
	if video_id not in VIDEOS:
		return None
	if quality not in VIDEOS[video_id]["files"]:
		return None
	filename = str(VIDEOS[video_id]["files"][quality])
	return filename


def generate_chunks(path, start_byte=0, end_byte=None):
	with open(path, 'rb') as f:
		f.seek(start_byte)
		chunk_size = 1024 * 1024
		remaining = end_byte - start_byte + 1 if end_byte is not None else None
		while True:
			if remaining is not None and remaining <= 0:
				break
			read_size = min(
				chunk_size,
				remaining) if remaining is not None else chunk_size
			chunk = f.read(read_size)
			if not chunk:
				break
			if remaining is not None:
				remaining -= len(chunk)
			yield chunk


def get_video_views(video_id):
	conn = get_db()
	row = conn.execute('SELECT views FROM video_views WHERE video_id = ?', (video_id,)).fetchone()
	conn.close()
	return row['views'] if row else 0


def increment_views(video_id):
	conn = get_db()
	conn.execute('''
		INSERT INTO video_views (video_id, views) VALUES (?, 1)
		ON CONFLICT(video_id) DO UPDATE SET views = views + 1
	''', (video_id,))
	conn.commit()
	conn.close()


def add_to_history(user_id, video_id):
	conn = get_db()
	conn.execute('''
		INSERT INTO watch_history (user_id, video_id, watched_at)
		VALUES (?, ?, CURRENT_TIMESTAMP)
		ON CONFLICT(user_id, video_id) DO UPDATE SET watched_at = CURRENT_TIMESTAMP
	''', (user_id, video_id))
	conn.commit()
	conn.close()


def get_video_owner(video_id):
	conn = get_db()
	row = conn.execute('SELECT username, user_id FROM video_owners WHERE video_id = ?', (video_id,)).fetchone()
	conn.close()
	return dict(row) if row else None


def format_views(n):
	if n >= 1_000_000:
		return f"{n/1_000_000:.1f}M"
	elif n >= 1_000:
		return f"{n/1_000:.1f}K"
	return str(n)


# ==================== МАРШРУТЫ ====================


@app.route('/test/<test_name>')
def tests(test_name):
	from util.helper import get_top_level_functions
	tests = get_top_level_functions("util/http_test.py")
	print(tests)
	return (tests[test_name])() if test_name in tests else Response(status=404)

@app.route('/')
def index():
	query = request.args.get('q', '').strip().lower()
	videos = VIDEOS
	if query:
		videos = {vid_id: v for vid_id, v in VIDEOS.items()
				  if query in v['title'].lower() or query in v.get('description', '').lower()}
	# Добавляем просмотры и владельцев к видео
	conn = get_db()
	enriched = {}
	for vid_id, v in videos.items():
		row = conn.execute('SELECT views FROM video_views WHERE video_id = ?', (vid_id,)).fetchone()
		owner = conn.execute('SELECT username FROM video_owners WHERE video_id = ?', (vid_id,)).fetchone()
		enriched[vid_id] = dict(v)
		enriched[vid_id]['views'] = row['views'] if row else 0
		enriched[vid_id]['views_fmt'] = format_views(enriched[vid_id]['views'])
		enriched[vid_id]['owner'] = owner['username'] if owner else None
	conn.close()
	return render_template('index.html', videos=enriched, user=current_user, query=query)


@app.route('/favicon.ico')
def icon():
	b = bytes()
	with open("64x64.ico", 'rb') as f:
		b = f.read()
	etag = f'"{hashlib.md5(b).hexdigest()}"'
	if request.headers.get('If-None-Match') == etag:
		return Response(status=304)
	response = Response(b, status=200, mimetype="image/x-icon")
	response.headers['Cache-Control'] = 'public, max-age=2592000'
	response.headers['ETag'] = etag
	return response


@app.route('/watch/<video_id>')
def watch(video_id):
	if video_id not in VIDEOS:
		return "Видео не найдено", 404

	increment_views(video_id)

	if current_user.is_authenticated:
		add_to_history(current_user.id, video_id)

	views = get_video_views(video_id)
	owner = get_video_owner(video_id)

	# Загружаем комментарии
	conn = get_db()
	comments = conn.execute(
		'SELECT * FROM comments WHERE video_id = ? ORDER BY created_at DESC',
		(video_id,)
	).fetchall()
	conn.close()

	video_data = dict(VIDEOS[video_id])
	video_data['views'] = views
	video_data['views_fmt'] = format_views(views)

	# Полный URL для превью (эмбеддинг)
	base_url = request.host_url.rstrip('/')
	thumbnail_url = f"{base_url}/{video_data.get('thumbnail', '')}" if video_data.get('thumbnail') else ''

	return render_template(
		'watch.html',
		video=video_data,
		video_id=video_id,
		user=current_user,
		comments=comments,
		owner=owner,
		thumbnail_url=thumbnail_url,
		base_url=base_url
	)


@app.route('/comment/<video_id>', methods=['POST'])
@login_required
def add_comment(video_id):
	if video_id not in VIDEOS:
		abort(404)
	text = request.form.get('text', '').strip()
	if not text:
		flash('Комментарий не может быть пустым', 'error')
		return redirect(url_for('watch', video_id=video_id))
	if len(text) > 1000:
		flash('Комментарий слишком длинный (максимум 1000 символов)', 'error')
		return redirect(url_for('watch', video_id=video_id))

	conn = get_db()
	conn.execute(
		'INSERT INTO comments (video_id, user_id, username, text) VALUES (?, ?, ?, ?)',
		(video_id, current_user.id, current_user.username, text)
	)
	conn.commit()
	conn.close()
	return redirect(url_for('watch', video_id=video_id) + '#comments')


@app.route('/comment/delete/<int:comment_id>', methods=['POST'])
@login_required
def delete_comment(comment_id):
	conn = get_db()
	comment = conn.execute('SELECT * FROM comments WHERE id = ?', (comment_id,)).fetchone()
	if not comment:
		conn.close()
		abort(404)
	if comment['user_id'] != current_user.id:
		conn.close()
		abort(403)
	video_id = comment['video_id']
	conn.execute('DELETE FROM comments WHERE id = ?', (comment_id,))
	conn.commit()
	conn.close()
	return redirect(url_for('watch', video_id=video_id) + '#comments')


@app.route('/history')
@login_required
def history():
	conn = get_db()
	rows = conn.execute('''
		SELECT video_id, watched_at FROM watch_history
		WHERE user_id = ?
		ORDER BY watched_at DESC
		LIMIT 100
	''', (current_user.id,)).fetchall()
	conn.close()

	history_videos = []
	for row in rows:
		vid_id = row['video_id']
		if vid_id in VIDEOS:
			v = dict(VIDEOS[vid_id])
			v['video_id'] = vid_id
			v['watched_at'] = row['watched_at']
			history_videos.append(v)

	return render_template('history.html', videos=history_videos, user=current_user)


@app.route('/profile/<username>')
def profile(username):
	conn = get_db()
	user_row = conn.execute('SELECT id, username FROM users WHERE username = ?', (username,)).fetchone()
	if not user_row:
		conn.close()
		return "Пользователь не найден", 404

	owned = conn.execute('SELECT video_id FROM video_owners WHERE user_id = ?', (user_row['id'],)).fetchall()
	conn.close()

	user_videos = {}
	for row in owned:
		vid_id = row['video_id']
		if vid_id in VIDEOS:
			user_videos[vid_id] = dict(VIDEOS[vid_id])
			user_videos[vid_id]['views'] = get_video_views(vid_id)
			user_videos[vid_id]['views_fmt'] = format_views(user_videos[vid_id]['views'])

	return render_template('profile.html', profile_user=dict(user_row), videos=user_videos, user=current_user)


@app.route('/login', methods=['GET', 'POST'])
def login():
	if local_time.day == 1 and local_time.month == 4:
		if chance(1, 2**10) and ENABLE_PRANK:
			abort(Response("Not luck", status=418))
	if request.method == 'POST':
		username = request.form['username']
		password = request.form['password']
		conn = get_db()
		user = conn.execute(
			'SELECT * FROM users WHERE username = ?', (username,)).fetchone()
		conn.close()
		if user and check_password_hash(user['password'], password):
			user_obj = User(user['id'], user['username'])
			login_user(user_obj)
			return redirect(url_for('index'))
		else:
			flash('Неверный логин или пароль', 'error')
	return render_template('login.html')


@app.route('/register', methods=['GET', 'POST'])
def register():
	if request.method == 'POST':
		username = request.form['username']
		password = request.form['password']
		if not username or not password:
			flash('Заполните все поля', 'error')
			return redirect(url_for('register'))
		hashed_password = generate_password_hash(password)
		try:
			conn = get_db()
			user = conn.execute(
				'SELECT * FROM users WHERE username = ?', (username,)).fetchone()
			if user:
				flash('Такой пользователь уже существует', 'error')
				return redirect(url_for('register'))
			conn.execute(
				'INSERT INTO users (username, password) VALUES (?, ?)',
				(username, hashed_password))
			conn.commit()
			conn.close()
			flash('Регистрация успешна! Теперь войдите.', 'success')
			return redirect(url_for('login'))
		except sqlite3.IntegrityError:
			flash('Такой пользователь уже существует', 'error')
	return render_template('register.html')


# ==================== ПРОГРЕСС ЗАГРУЗКИ ====================
UPLOAD_PROGRESS = {}
UPLOAD_PROGRESS_LOCK = threading.Lock()
UPLOAD_PROGRESS_TTL = 3600


def _cleanup_upload_progress(now: float = None):
	now = now or time.time()
	expired = [
		job_id for job_id, state in UPLOAD_PROGRESS.items()
		if now - state.get('updated', 0) > UPLOAD_PROGRESS_TTL
	]
	for job_id in expired:
		UPLOAD_PROGRESS.pop(job_id, None)


def set_upload_progress(job_id: str, **fields):
	if not job_id:
		return
	fields['updated'] = time.time()
	with UPLOAD_PROGRESS_LOCK:
		_cleanup_upload_progress()
		state = UPLOAD_PROGRESS.setdefault(job_id, {})
		state.update(fields)


@app.route('/upload/progress/<job_id>')
@login_required
def upload_progress(job_id):
	with UPLOAD_PROGRESS_LOCK:
		_cleanup_upload_progress()
		state = UPLOAD_PROGRESS.get(job_id)
		if not state or state.get('user_id') != current_user.id:
			return jsonify({'stage': 'unknown', 'percent': 0, 'done': False}), 404
		return jsonify({
			'stage': state.get('stage', 'processing'),
			'percent': state.get('percent', 0),
			'done': state.get('done', False),
			'error': state.get('error'),
		})


@app.route('/upload', methods=['GET', 'POST'])
@login_required
def upload_page():
	global VIDEOS

	if NO_VIDEOS:
		abort(Response("Videos disabled. Contact with server admin for request unblock.", status=405))

	if request.method == 'POST':
		is_ajax = bool(request.headers.get('X-Upload-Id')) or \
			request.headers.get('X-Requested-With') == 'XMLHttpRequest'
		job_id = (request.headers.get('X-Upload-Id') or '').strip()
		if job_id and (len(job_id) > 64 or not all(c.isalnum() or c in '-_' for c in job_id)):
			job_id = ''
		if is_ajax and not job_id:
			job_id = uuid.uuid4().hex
		if job_id:
			set_upload_progress(
				job_id,
				user_id=current_user.id,
				stage='uploading',
				percent=0,
				done=False,
				error=None,
			)

		def upload_error(message: str, status: int):
			flash(message, 'error')
			if job_id:
				set_upload_progress(job_id, stage='error', error=message, done=True)
			if is_ajax:
				return jsonify({'error': message}), status
			return Response(status=status)

		if 'video' not in request.files:
			return upload_error('Видео не найдено', 400)

		video_file = request.files['video']
		cover_file = request.files.get('cover', None)
		if video_file.filename == '':
			return upload_error('Видео не выбрано', 400)

		if (video_file.content_length or 0) > 10 * 1024 * 1024 * 1024:
			return upload_error('Видео слишком большое (максимум 10 ГБ)', 400)
		if cover_file and (cover_file.content_length or 0) > 5 * 1024 * 1024:
			return upload_error('Обложка слишком большая (максимум 5 МБ)', 400)

		title = request.form.get('title', '')
		description = request.form.get('description', '')
		if len(title) >= 64:
			return upload_error('Название слишком длинное (максимум 64 символов)', 400)
		if len(description) >= 400:
			return upload_error('Описание слишком длинное (максимум 400 символов)', 400)
		if not title.strip():
			return upload_error('Название обязательно', 400)

		video_id = str(uuid.uuid4())[:24]
		target_dir = str(Path(VIDEOS_DIR) / video_id)
		r = 0
		while os.path.exists(str(target_dir)):
			uuid_slice = 24 if r < 15 else 32
			video_id = str(uuid.uuid4())[:uuid_slice]
			target_dir = str(Path(VIDEOS_DIR) / video_id)
			r += 1
		os.makedirs(target_dir, exist_ok=False)

		cover_path = ''
		if cover_file and not cover_file.filename == '':
			cover_filename = video_id + \
				str(Path(secure_filename(anyascii(cover_file.filename))).suffix)
			thumbnail.load_thumbnail(cover_filename, cover_file.read())
			cover_path = "thumbnail/" + cover_filename

		success = True
		error_message = 'Ошибка при обработке видео'
		if job_id:
			set_upload_progress(job_id, stage='processing', percent=0)
		with tempfile.TemporaryDirectory() as tmp_dir:
			source_suffix = Path(secure_filename(anyascii(video_file.filename or ''))).suffix.lower()
			if not source_suffix or len(source_suffix) > 10:
				source_suffix = ".mp4"
			filename = video_id + source_suffix
			file_path = Path(tmp_dir) / filename
			video_file.save(str(file_path))

			def transcode_progress(percent: float):
				set_upload_progress(
					job_id,
					stage='transcoding',
					percent=round(float(percent), 1),
				)

			try:
				upload_video(
					target_dir,
					str(file_path),
					title,
					description,
					cover_path,
					PM,
					progress_callback=transcode_progress)
			except Exception as e:
				traceback.print_exc()
				success = False
				error_message = str(e) or error_message

		if not success:
			if job_id:
				set_upload_progress(job_id, stage='error', error=error_message, done=True)
			if is_ajax:
				return jsonify({'error': error_message}), 500
			return Response(status=500)

		# Привязываем видео к пользователю
		conn = get_db()
		conn.execute(
			'INSERT OR REPLACE INTO video_owners (video_id, user_id, username) VALUES (?, ?, ?)',
			(video_id, current_user.id, current_user.username)
		)
		conn.commit()
		conn.close()

		VIDEOS = get_videos(VIDEOS_DIR)
		if job_id:
			set_upload_progress(job_id, stage='done', percent=100, done=True)
		if is_ajax:
			return jsonify({
				'video_id': video_id,
				'redirect': url_for('watch', video_id=video_id),
			})
		return redirect(url_for('watch', video_id=video_id))
	return render_template('upload.html', user=current_user)

streams = {}
keys = {}
cuids = {}
@app.route('/stream', methods=['GET'])
@login_required
def account_stream():

	if NO_STREAMS:
		abort(Response("Streams disabled. Contact with server admin for request enabling.", status=405))
	if current_user.id in keys:
		key = keys.get(current_user.id)
	else:
		key = str(uuid.uuid8())
		keys[current_user.id] = key
	cuids[key] = current_user.id

	if key in streams:
		stream_info = streams.get(key)
	else:
		stream_info = start_rtmp(key)
		streams[key] = stream_info

	for current in list_streams():
		if current.get("stream_id") == stream_info.get("stream_id") and current.get("input_width"):
			stream_info = {
				**stream_info,
				"qualities": current.get("qualities") or stream_info.get("qualities"),
				"input_width": current.get("input_width"),
				"input_height": current.get("input_height"),
				"input_fps": current.get("input_fps"),
			}
			break

	host = request.host.split(":")[0]
	if host == "localhost":
		host = "127.0.0.1"
	rtmp_url = str(stream_info.get("rtmp_url", "")).replace("0.0.0.0", host)
	obs_server, _, obs_key = rtmp_url.rpartition("/")

	return render_template(
		"stream.html",
		stream_info=stream_info,
		stream_id=stream_info.get("stream_id"),
		obs_server=obs_server,
		obs_key=obs_key,
		stop_key=key,
		watch_url=url_for("watch_stream", stream_id=stream_info.get("stream_id")),
		hls_url=stream_info.get("hls_url"),
	)


@app.route('/stream/<stream_id>')
def watch_stream(stream_id):
	return render_template(
		"stream.html",
		stream_id=stream_id,
		hls_url=f"/static/stream/{stream_id}/master.m3u8",
	)


@app.route('/stop/<stream_id>', methods=['POST'])
def get_stream(stream_id):
	key = (request.get_json(silent=True) or {}).get("stream_key")
	if not key or key not in streams or key not in cuids:
		abort(Response("STREAM KEY DOESN'T EXISTS", 404))
	if streams[key].get("stream_id") != stream_id:
		abort(Response("STREAM DOESN'T EXISTS", 404))

	del keys[cuids[key]]
	del cuids[key]
	del streams[key]
	if not stop_rtmp(stream_id):
		abort(Response("STREAM DOESN'T EXISTS", 404))
	return Response(status=200)


@app.route("/streams/ls", methods=['GET'])
def stream_ls():
	return list(list_streams())


@app.route('/logout')
@login_required
def logout():
	logout_user()
	return redirect(url_for('login'))

# ==================== STREAMING ====================


@app.route('/video/<video_id>/<quality>')
def serve_video(video_id, quality):
	path = get_video_path(video_id, quality)
	if not path:
		abort(404)
	if not os.path.exists(path):
		abort(404)

	file_size = os.path.getsize(path)
	range_header = request.headers.get('Range')

	if range_header:
		parts = range_header.replace('bytes=', '').split('-')
		start = int(parts[0]) if parts[0] else 0
		end = int(parts[1]) if len(parts) > 1 and parts[1] else file_size - 1
		if end >= file_size:
			end = file_size - 1
		content_length = end - start + 1

		r0 = Response(
			generate_chunks(path, start, end),
			status=206,
			mimetype='video/mp4',
			direct_passthrough=True)
		r0.headers['Content-Range'] = f'bytes {start}-{end}/{file_size}'
		r0.headers['Accept-Ranges'] = 'bytes'
		r0.headers['Content-Length'] = str(content_length)
		return r0
	else:
		abort(Response("Range-request support required. Please check update of your browser or turn off something extensions", 400))


@app.route("/ad/<ad_id>")
def serve_ad(ad_id):
	if not ENABLE_ADVANCEMENT:
		abort(Response("Advancement disabled", 403))
	path = get_AD_path(ad_id, Path(AD_DIR))
	if not path:
		abort(404)
	if not check_ad_available(ad_id):
		abort(500)
	path = str(path)

	file_size = os.path.getsize(path)
	range_header = request.headers.get('Range')

	if range_header:
		parts = range_header.replace('bytes=', '').split('-')
		start = int(parts[0]) if parts[0] else 0
		end = int(parts[1]) if len(parts) > 1 and parts[1] else file_size - 1
		if end >= file_size:
			end = file_size - 1
		content_length = end - start + 1

		r1 = Response(
			generate_chunks(path, start, end),
			status=206,
			mimetype='video/mp4',
			direct_passthrough=True
		)
		r1.headers['Content-Range'] = f'bytes {start}-{end}/{file_size}'
		r1.headers['Accept-Ranges'] = 'bytes'
		r1.headers['Content-Length'] = str(content_length)
		return r1
	else:
		abort(Response("Range-request support required. Please check update of your browser or turn off something extensions", 400))

# ==================== thumbnail ====================


@app.route('/thumbnail/<thumbnail_name>')
def thumbnail_serve(thumbnail_name):
	path = thumbnail.get_thumbnail_path(thumbnail_name)
	if not os.path.exists(path):
		return Response(status=404)

	mt = mimetypes.guess_type(path)[0]
	stat_info = os.stat(path)
	etag = f'"{stat_info.st_mtime}-{stat_info.st_size}"'

	if request.headers.get('If-None-Match') == etag:
		return Response(status=304)

	response = send_file(path, mimetype=mt)
	response.headers['Cache-Control'] = 'public, max-age=2592000'
	response.headers['ETag'] = etag
	return response


if __name__ == '__main__':
	import argparse
	parser = argparse.ArgumentParser(
		description='Start UltraStream')
	parser.add_argument('--host', '-H', default='0.0.0.0')
	parser.add_argument('--port', '-P', type=int, default=5000)
	parser.add_argument('--debug', '-D', action='store_true')
	parser.add_argument('--video-dir', '-I', default='videos')
	parser.add_argument('--thumbnail-dir', '-T', default='thumbnail')
	parser.add_argument("--advancement-dir", "-d", default=AD_DIR)
	parser.add_argument('--version', '-v', action='store_true')
	parser.add_argument('--no-update', '-N', action='store_true')
	parser.add_argument('--disable-videos', "-V", action="store_true")
	parser.add_argument('--disable-streams', '-S', action='store_true')
	parser.add_argument("--cert-file", "-C", default=None)
	parser.add_argument("--key-file", "-K", default=None)
	parser.add_argument("--use-adhoc", "-A", action="store_true")
	parser.add_argument("--performance_mode", "-p", action="store_true", default=False)
	parser.add_argument("--enable-prank", "-R", action="store_true", default=False)
	parser.add_argument("--enable-advancement", "-a", action="store_true", default=False, help="NOW NOT WORK")

	args = parser.parse_args()

	NO_VIDEOS = args.disable_videos
	NO_STREAMS = args.disable_streams
	ENABLE_PRANK = args.enable_prank
	ENABLE_ADVANCEMENT = args.enable_advancement
	PM = args.performance_mode
	atexit.register(stop_all)

	if args.version:
		print(f"UltraStream {get_version()}")
		exit()

	check_upd = not args.no_update
	if check_upd:
		try:
			from updater import check_update, get_latest_release, update
			if check_update():
				print("Update available!")
				i = True if input("Do you want to update now? (y/n): ").lower() == 'y' else False
				print("User selection: ", i)
				if i:
					update(get_latest_release())
			else:
				print("No update available.")
		except Exception:
			print("Not updated.")

	VIDEOS_DIR = args.video_dir
	AD_DIR = args.advancement_dir
	os.makedirs(VIDEOS_DIR, mode=775, exist_ok=True)

	VIDEOS = get_videos(args.video_dir)
	thumbnail.standard_dir = args.thumbnail_dir

	context = None
	if args.cert_file and args.key_file:
		context = (args.cert_file, args.key_file)
	if not context and args.use_adhoc:
		context = "adhoc"

	app.run(host=args.host, port=args.port, debug=args.debug, threaded=True, ssl_context=context)
