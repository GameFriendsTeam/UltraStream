# UltraStream

A standalone video hosting platform built with Flask: features video uploading,
automatic transcoding into multiple resolutions (with optional GPU acceleration),
video streaming with support for `Range` requests, and basic user authorization.

## Possibilities

- User registration and authentication (Flask-Login; passwords hashed using Werkzeug)
- Video and cover image uploads via a web form
- Automatic transcoding of uploaded videos into multiple resolutions (from 360p down to 2160p, with no upscaling beyond the original quality) using **FFmpeg** on GPU/CPU
- Detection of video orientation (landscape, portrait, or square) to determine appropriate output resolutions
- Automatic thumbnail generation from a video frame using **ffprobe/FFmpeg** (if no cover image is provided)
- Video streaming with `HTTP Range` support (enabling seeking/scrubbing without requiring the entire file to be downloaded)
- On-the-fly quality switching during playback, without losing the current playback position
- Caching of static assets (favicon, thumbnails) using `ETag`

## Roadmap
 - [x] Support intel/amd (not tested normally)
 - [ ] Filters
 - [ ] Advancement
 - [ ] Fix stopping while try yo show panel (for touch-enabled devices)
 - [ ] Fix for video display on pages with a list of videos
 - [x] If the video format cannot be determined, do not attempt to render other resolutions; additionally, if a video has only one resolution and it is too large/heavy, add a warning to it.

## Stack

- **Backend:** Python, Flask, Flask-Login, Werkzeug, SQLite
- **Frontend:** Jinja2-шаблоны, Tailwind CSS (CDN), Font Awesome
- **Video:** ffmpeg / ffprobe

## Requirements

- Python 3.10+
- **ffmpeg** & **ffprobe**
- Recommented: Video card with support video decoding & encoding

## Installing

```bash
git clone https://github.com/GameFriendsTeam/UltraStream.git
cd UltraStream

python3 -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate

pip install -r requirements.txt
```

Check ffmpeg available:

```bash
ffmpeg -version
ffprobe -version
```

## Setting

Before run you should (must for production) create `.env`:

```.env
SECRET_KEY='CHANGE-ME'
```

## Run

```bash
python srv.py
```

Get available arguments:
```bash
python srv.py -h
```


Example run with args:

```bash
python srv.py --host 127.0.0.1 --port 8000 --video_dir /data/videos
```

After run, site can be opened on url: `http://<host>:<port>/`.

Every video saves in subdir in path: `videos/<video_id>/` with files like `<q>.mp4` and data file `data.json` .

## Limitation

- Project not intended for production — recommented use reverse proxy (like nginx and other) and use WSGI-server (gunicorn/uwsgi), not `app.run()`
