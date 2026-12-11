import os
import re
import shutil
import subprocess
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from threading import Condition, Lock
from time import monotonic
from urllib.parse import parse_qs, quote, urlsplit
from uuid import uuid4

from flask import Flask, Response, jsonify, redirect, request, send_file, send_from_directory, url_for
from yt_dlp import YoutubeDL
from yt_dlp.version import __version__ as YT_DLP_VERSION
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import RequestError
from yt_dlp.utils import DownloadError, filesize_from_tbr, sanitize_filename

from streaming import streaming_command

ROOT = Path(__file__).resolve().parent
app = Flask(__name__, static_folder=ROOT / "dist" / "assets", static_url_path="/assets")
render_host = os.environ.get("RENDER_EXTERNAL_HOSTNAME")
trusted_hosts = ["127.0.0.1", "localhost"]
if render_host:
    trusted_hosts.append(render_host)
app.config.update(MAX_CONTENT_LENGTH=4096, TRUSTED_HOSTS=trusted_hosts)
lock = Lock()
job_changed = Condition(lock)
workers = ThreadPoolExecutor(max_workers=2)
inspections = {}
media_cache = {}
preview_cache = {}
size_workers = ThreadPoolExecutor(max_workers=8)
jobs = {}
PREVIEW_MEDIA_TTL = 5 * 60
LARGE_DOWNLOAD_BYTES = 512 * 1024 * 1024
MP3_RATES = (128, 192, 256, 320)
MP4_VIDEO_CODECS = ("avc", "h264", "av01", "av1", "vp9", "vp09", "hev", "hvc", "h265")


def youtube_url(value):
    if isinstance(value, str):
        try:
            url = urlsplit(value.strip())
            host = url.hostname
            path = url.path.strip("/").split("/")
            if url.scheme in ("https", "http") and url.netloc.lower() == host:
                video_id = None
                if host == "youtu.be" and len(path) == 1:
                    video_id = path[0]
                elif host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
                    if path == ["watch"]:
                        video_id = parse_qs(url.query).get("v", [""])[0]
                    elif len(path) == 2 and path[0] == "shorts":
                        video_id = path[1]
                if video_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                    return f"https://www.youtube.com/watch?v={video_id}"
        except ValueError:
            pass
    raise ValueError("Enter a YouTube watch, Shorts, or youtu.be link for one video.")


def has_video(fmt):
    return fmt.get("vcodec") not in (None, "none")


def has_audio(fmt):
    return fmt.get("acodec") not in (None, "none")


def positive_number(value):
    return value if isinstance(value, (int, float)) and isfinite(value) and value > 0 else None


def bitrate_size(kbps, duration):
    if positive_number(kbps) and positive_number(duration):
        # yt-dlp bitrates are decimal kilobits per second, and duration is in seconds.
        return filesize_from_tbr(kbps, duration)
    return None


def direct_stream_length(downloader, fmt):
    if fmt.get("protocol") not in ("http", "https") or fmt.get("fragments"):
        return None
    headers = dict(fmt.get("http_headers") or {})
    headers["Accept-Encoding"] = "identity"
    try:
        with downloader.urlopen(Request(fmt["url"], method="HEAD", headers=headers,
                                        extensions={"timeout": 2})) as response:
            if response.status == 200 and response.headers.get("Content-Encoding", "identity") == "identity":
                return positive_number(int(response.headers.get("Content-Length", "")))
    except (RequestError, ValueError):
        pass
    return None


def stream_size(fmt, duration, measure):
    exact = positive_number(fmt.get("filesize")) or (measure(fmt) if measure else None)
    if exact:
        return int(exact), False
    approximate = positive_number(fmt.get("filesize_approx"))
    if approximate:
        return round(approximate), True

    total = positive_number(fmt.get("tbr"))
    video = positive_number(fmt.get("vbr"))
    audio = positive_number(fmt.get("abr"))
    if has_video(fmt) and has_audio(fmt):
        rate = total or (video + audio if video and audio else None)
    else:
        rate = (video if has_video(fmt) else audio) or total
    return bitrate_size(rate, duration), True


def format_identity(fmt):
    return tuple(fmt.get(key) for key in
                 ("format_id", "width", "height", "fps", "vcodec", "acodec", "dynamic_range"))


def make_options(info, kind, measure=None):
    duration = info.get("duration")
    formats = [
        fmt for fmt in info.get("formats", [])
        if fmt.get("url") and not fmt.get("has_drm")
        and re.fullmatch(r"[A-Za-z0-9_.-]+", fmt.get("format_id") or "")
    ]
    audio = [fmt for fmt in formats if has_audio(fmt) and not has_video(fmt)]
    if kind == "audio":
        if not audio:
            return []
        # yt-dlp supplies formats ordered by preference, with the best last.
        source = audio[-1]
        source_size, _ = stream_size(source, duration, measure)
        return [
            {"quality": kbps, "label": f"{kbps} kbps",
             "bytes": bitrate_size(kbps, duration), "estimated": True,
             "selector": source["format_id"], "sizes": [source_size],
             "formats": (format_identity(source),), "streams": (source,)}
            for kbps in MP3_RATES
        ]

    compatible_audio = [fmt for fmt in audio if fmt["acodec"].startswith(("mp4a", "aac", "opus"))]
    merge_audio = next(
        (fmt for fmt in reversed(compatible_audio) if fmt["acodec"].startswith(("mp4a", "aac"))),
        compatible_audio[-1] if compatible_audio else None,
    )
    alternatives = {}
    for fmt in formats:
        height = fmt.get("height") or 0
        width = fmt.get("width") or height
        resolution = min(height, width)
        if resolution == 240 or not 240 <= resolution <= 4320 or not has_video(fmt):
            continue
        if not fmt["vcodec"].startswith(MP4_VIDEO_CODECS):
            continue
        if has_audio(fmt):
            if fmt.get("ext") != "mp4" or not fmt["acodec"].startswith(("mp4a", "aac")):
                continue
            streams = [fmt]
        elif merge_audio:
            streams = [fmt, merge_audio]
        else:
            continue
        fps = fmt.get("fps") or 0
        dynamic_range = fmt.get("dynamic_range")
        hdr = bool(dynamic_range and dynamic_range != "SDR")
        option = {
            "quality": resolution,
            "label": {2160: "2160p (4K)", 4320: "4320p (8K)"}.get(resolution, f"{resolution}p"),
            "fps": fps,
            "hdr": hdr,
            "selector": "+".join(stream["format_id"] for stream in streams),
        }
        preference = (hdr, fps, fmt.get("quality") or 0, fmt.get("vbr") or fmt.get("tbr") or 0)
        previous = alternatives.get(resolution)
        if previous is None or preference >= previous[0]:
            alternatives[resolution] = preference, option, streams

    options = []
    measured = {}
    for resolution in sorted(alternatives, reverse=True):
        _, option, streams = alternatives[resolution]
        for stream in streams:
            key = stream["format_id"]
            if key not in measured:
                measured[key] = stream_size(stream, duration, measure)
        sizes, estimates = zip(*(measured[stream["format_id"]] for stream in streams))
        option.update(bytes=sum(sizes) if all(sizes) else None, sizes=sizes,
                      estimated=any(estimates) or len(streams) > 1,
                      formats=tuple(format_identity(stream) for stream in streams), streams=tuple(streams))
        options.append(option)
    for option in options:
        option["prepareFirst"] = option["quality"] >= 2160 or (
            option["bytes"] is not None and option["bytes"] >= LARGE_DOWNLOAD_BYTES
        )
    return options


class QuietLogger:
    def __init__(self):
        self.incomplete_formats = False

    def debug(self, message):
        pass

    def warning(self, message):
        if 'challenge solving failed' in message.lower():
            self.incomplete_formats = True
        app.logger.warning("%s", message)

    def error(self, message):
        app.logger.error("%s", message)


def ydl_settings():
    return {"noplaylist": True, "socket_timeout": 20, "quiet": True,
            "windowsfilenames": True, "logger": QuietLogger(),
            "js_runtimes": {"deno": {}, "node": {}}}


def payload():
    data = request.get_json(silent=True)
    if not request.is_json:
        raise ValueError("Send a JSON request.")
    if not isinstance(data, dict):
        raise ValueError("Invalid request.")
    return data


def api_error(message, status):
    return jsonify(error=message), status


def prune():
    now = monotonic()
    for cache in (preview_cache, media_cache):
        for key, (created, _) in list(cache.items()):
            if now - created > PREVIEW_MEDIA_TTL:
                del cache[key]
    for key in list(inspections):
        if now - inspections[key]["created"] > 3600:
            del inspections[key]
    for key in list(jobs):
        finished = jobs[key].get("finished")
        if (jobs[key]["state"] in ("ready", "error") and finished is not None
                and now - finished > 3600 and not jobs[key].get("transfers")):
            job = jobs.pop(key)
            if "workspace" in job:
                job["workspace"].cleanup()


@app.get("/favicon.ico")
def favicon():
    return "", 204


@app.get("/")
def index():
    if not (ROOT / "dist" / "index.html").exists():
        return "Run npm run build, or use the Vite development server.", 503
    return send_from_directory(ROOT / "dist", "index.html")


def cached_media(url):
    with lock:
        prune()
        cached = media_cache.get(url)
        result = cached[1] if cached else Future()
        if not cached:
            media_cache[url] = monotonic(), result
    if cached:
        return result.result()

    try:
        settings = ydl_settings()
        with YoutubeDL(settings) as downloader:
            raw_info = downloader.extract_info(url, download=False, process=False)
            info = downloader.process_ie_result(deepcopy(raw_info), download=False)
        if info.get("live_status") in ("is_live", "is_upcoming", "post_live") or info.get("entries"):
            raise ValueError("Use a single finished video.")
        media = raw_info, info, settings["logger"].incomplete_formats
    except Exception as exc:
        result.set_exception(exc)
        with lock:
            if media_cache.get(url, (None, None))[1] is result:
                del media_cache[url]
        raise

    result.set_result(media)
    return media


def measure_streams(options):
    streams = {
        fmt["format_id"]: fmt for option in options for fmt in option["streams"]
        if not positive_number(fmt.get("filesize"))
        and fmt.get("protocol") in ("http", "https") and not fmt.get("fragments")
    }
    if not streams:
        return {}

    def inspect_stream(fmt):
        with YoutubeDL(ydl_settings(), auto_init=False) as downloader:
            return direct_stream_length(downloader, fmt)

    return dict(zip(streams, size_workers.map(inspect_stream, streams.values())))


@app.post("/api/inspect")
def inspect_video():
    try:
        data = payload()
        url = youtube_url(data.get("url"))
        kind = data.get("kind")
        if kind not in ("video", "audio"):
            raise ValueError("Select video or audio.")
        with lock:
            prune()
            cached = preview_cache.get((url, kind))
        if cached:
            return jsonify(cached[1])

        raw_info, info, incomplete = cached_media(url)
        options = make_options(info, kind)
        measured = measure_streams(options)
        if measured:
            options = make_options(info, kind, lambda fmt: measured.get(fmt["format_id"]))
    except ValueError as exc:
        return api_error(str(exc), 400)
    except DownloadError as exc:
        message = str(exc)
        if "not a bot" in message.lower():
            return api_error("YouTube asked this server to sign in before it would return video information.", 502)
        if "failed to extract any player response" in message.lower():
            return api_error("YouTube did not return video information to the downloader.", 502)
        return api_error(message, 502)
    key = uuid4().hex
    preview = {
        "id": key, "title": info.get("title"), "thumbnail": info.get("thumbnail"),
        "duration": info.get("duration"), "incompleteFormats": incomplete,
        "options": [
            {k: v for k, v in option.items() if k not in ("selector", "sizes", "formats", "streams")}
            for option in options
        ],
    }
    with lock:
        timestamp = monotonic()
        media_created = media_cache.get(url, (timestamp, None))[0]
        inspections[key] = {"created": timestamp, "media_created": media_created, "url": url,
                            "kind": kind, "raw_info": raw_info, "title": info.get("title") or "YouTube",
                            "options": {option["quality"]: option for option in options}}
        preview_cache[url, kind] = media_created, preview
    return jsonify(preview)


def update_job(key, **values):
    with job_changed:
        jobs[key].update(values)
        job_changed.notify_all()


def download_worker(key, inspection, option):
    sizes = option["sizes"]
    totals = dict(zip(option["selector"].split("+"), sizes))
    transferred = dict.fromkeys(totals, 0)

    last_update = 0

    def progress(event):
        nonlocal last_update
        now = monotonic()
        fmt = event.get("info_dict", {}).get("format_id")
        if fmt not in totals:
            return
        total = event.get("total_bytes") or event.get("total_bytes_estimate") or totals[fmt]
        amount = event.get("downloaded_bytes") or 0
        if event["status"] == "finished":
            total = amount or total
            amount = total or amount
        totals[fmt] = total
        transferred[fmt] = amount
        if event["status"] != "finished" and now - last_update < .25:
            return
        last_update = now
        speed = event.get("speed")
        percent = eta = None
        if all(totals.values()):
            expected = sum(totals.values())
            remaining = max(0, expected - sum(transferred.values()))
            percent = min(99, 100 * sum(transferred.values()) / expected)
            eta = remaining / speed if speed else None
        update_job(key, state="downloading", percent=percent, speed=speed, eta=eta)

    def postprocess(event):
        if event["status"] in ("started", "processing"):
            update_job(key, state="processing", speed=None, eta=None)

    workspace = None
    try:
        kind = inspection["kind"]
        ext = "mp3" if kind == "audio" else "mp4"
        workspace = TemporaryDirectory(prefix="youtube-downloader-")
        folder = Path(workspace.name)
        settings = ydl_settings()
        settings.update({
            "format": option["selector"],
            "outtmpl": str(folder / f"%(title).90B [%(id)s] {option['quality']}{'k' if kind == 'audio' else 'p'}.%(ext)s"),
            "concurrent_fragment_downloads": 8 if option.get("prepareFirst") else 4,
            "socket_timeout": 30,
            "retries": 10,
            "fragment_retries": 10,
            "skip_unavailable_fragments": False,
            "retry_sleep_functions": {
                "http": lambda n: min(2 ** min(n, 4), 10),
                "fragment": lambda n: min(2 ** min(n, 4), 10),
            },
            "progress_hooks": [progress],
            "postprocessor_hooks": [postprocess],
            "fixup": "never",
        })
        if kind == "audio":
            settings["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                           "preferredquality": str(option["quality"])}]
        else:
            # yt-dlp's FFmpegMerger uses -c copy for each input stream.
            settings["merge_output_format"] = "mp4"
        update_job(key, state="preparing")
        with YoutubeDL(settings) as downloader:
            select = downloader.format_selector

            def select_previewed_formats(context):
                for selected in select(context):
                    streams = selected.get("requested_formats") or [selected]
                    if tuple(format_identity(fmt) for fmt in streams) != option["formats"]:
                        raise DownloadError("The selected streams changed. Check the link again.")
                    yield selected

            downloader.format_selector = select_previewed_formats
            if monotonic() - inspection["media_created"] < PREVIEW_MEDIA_TTL:
                downloader.process_ie_result(deepcopy(inspection["raw_info"]), download=True)
            else:
                downloader.extract_info(inspection["url"], download=True)
        outputs = list(folder.glob(f"*.{ext}"))
        actual_bytes = outputs[0].stat().st_size if len(outputs) == 1 else 0
        if not actual_bytes:
            raise RuntimeError(f"No complete {ext.upper()} file was produced.")
        update_job(key, state="ready", percent=None, speed=None, eta=None,
                   filename=outputs[0].name, actualBytes=actual_bytes, predictedBytes=option["bytes"],
                   workspace=workspace, finished=monotonic())
    except Exception as exc:
        if workspace is not None:
            workspace.cleanup()
        app.logger.exception("Download failed")
        update_job(key, state="error", error=str(exc), speed=None, eta=None, finished=monotonic())


def stream_worker(key, inspection, option, command):
    kind = inspection["kind"]
    ext, unit = ("mp3", "k") if kind == "audio" else ("mp4", "p")
    title = sanitize_filename(inspection["title"])[:80]
    video_id = inspection["url"].rsplit("=", 1)[-1]
    filename = f"{title} [{video_id}] {option['quality']}{unit}.{ext}"
    workspace = None
    written = 0
    try:
        workspace = TemporaryDirectory(prefix="youtube-stream-")
        path = Path(workspace.name) / filename
        with TemporaryFile() as errors, path.open("wb", buffering=0) as output:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errors)
            try:
                while chunk := process.stdout.read1(128 * 1024):
                    if output.write(chunk) != len(chunk):
                        raise OSError("Could not write the media to the temporary folder.")
                    written += len(chunk)
                    update_job(key, state="streaming", written=written, filename=filename,
                               workspace=workspace)
                if process.wait() or not written:
                    raise RuntimeError("FFmpeg could not stream the selected media.")
            finally:
                process.stdout.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()
        update_job(key, state="ready", percent=None, actualBytes=written, predictedBytes=option["bytes"],
                   finished=monotonic())
    except Exception as exc:
        if not written:
            if workspace is not None:
                workspace.cleanup()
            app.logger.info("Progressive input unavailable. Preparing a regular attachment.")
            download_worker(key, inspection, option)
            return
        app.logger.exception("Progressive download failed")
        update_job(key, state="error", error=str(exc), finished=monotonic())


def read_growing_file(path, job):
    position = 0
    with path.open("rb") as media:
        while True:
            with job_changed:
                job_changed.wait_for(lambda: job["written"] > position or job["state"] != "streaming")
                available = job["written"] - position
                state = job["state"]
            if state == "error":
                # Abort the chunked response so the browser marks it as incomplete.
                raise OSError("The upstream media stream ended early.")
            if not available:
                return
            chunk = media.read(min(available, 128 * 1024))
            if not chunk:
                raise OSError("The prepared media is incomplete.")
            position += len(chunk)
            yield chunk


@app.route("/api/download", methods=["GET", "POST"])
def start_download():
    if request.method == "HEAD":
        return api_error("Use GET or POST to request a download.", 405)
    browser_download = request.method == "GET"
    if browser_download:
        inspection_id = request.args.get("id")
        quality = request.args.get("quality", type=int)
    else:
        try:
            data = payload()
        except ValueError as exc:
            return api_error(str(exc), 400)
        inspection_id, quality = data.get("id"), data.get("quality")
    if not isinstance(inspection_id, str) or type(quality) is not int:
        return api_error("Invalid download selection.", 400)
    with lock:
        prune()
        inspection = inspections.get(inspection_id)
        if inspection is None:
            return api_error("This preview expired. Check the link again.", 404)
        option = inspection["options"].get(quality)
        if option is None:
            return api_error("This quality is unavailable.", 400)
        selection = (inspection["url"], inspection["kind"], quality, option["formats"])
        existing = next(((key, job) for key, job in jobs.items()
                         if job.get("selection") == selection and job["state"] != "error"), None)
        if existing:
            key, _ = existing
        else:
            if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
                return api_error("Install FFmpeg and FFprobe on PATH, then restart the app.", 503)
            if sum(job["state"] not in ("ready", "error") for job in jobs.values()) >= 8:
                return api_error("The download queue is full. Try again after a download finishes.", 429)
            key = uuid4().hex
            job = jobs[key] = {"state": "queued", "percent": None, "speed": None, "eta": None,
                               "selection": selection, "transfers": 0}
            command = None
            if (browser_download and not option.get("prepareFirst")
                    and monotonic() - inspection["media_created"] < PREVIEW_MEDIA_TTL):
                command = streaming_command(shutil.which("ffmpeg"), option["streams"], inspection["kind"], quality)
            app.logger.info("Preparing %s download at %s", inspection["kind"], option["label"])
            if command:
                workers.submit(stream_worker, key, inspection, option, command)
            else:
                workers.submit(download_worker, key, inspection, option)
    if browser_download:
        return redirect(url_for("get_download", key=key), code=303)
    return jsonify(id=key), 202


@app.get("/api/jobs/<key>")
def get_job(key):
    with lock:
        job = jobs.get(key)
        if job is None:
            return api_error("Download status is no longer available.", 404)
        return jsonify({k: v for k, v in job.items() if k not in ("finished", "workspace", "transfers", "selection", "written")})


@app.get("/api/jobs/<key>/file")
def get_download(key):
    with job_changed:
        prune()
        job = jobs.get(key)
        if job is None:
            return api_error("The download expired. Prepare the file again.", 404)
        if request.method == "HEAD" and job["state"] not in ("ready", "error"):
            return api_error("The file is still being prepared.", 409)

        job["transfers"] += 1
        response = None
        try:
            # A resume at an offset needs the completed file's byte ranges.
            byte_range = request.headers.get("Range")
            states = ("ready", "error") if byte_range not in (None, "bytes=0-") else ("streaming", "ready", "error")
            if not job_changed.wait_for(lambda: job["state"] in states, timeout=120):
                return api_error("Preparation is taking longer than expected. Try the download again.", 504)
            if job["state"] == "error":
                return api_error(job["error"], 502)
            path = Path(job["workspace"].name) / job["filename"]
            mime = "video/mp4" if path.suffix == ".mp4" else "audio/mpeg"
            if job["state"] == "streaming":
                filename = quote(path.name, safe="")
                response = Response(read_growing_file(path, job), mimetype=mime,
                                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})
            else:
                response = send_file(path, as_attachment=True, download_name=path.name,
                                     conditional=True, mimetype=mime)
        except FileNotFoundError:
            return api_error("The download file is missing. Prepare it again.", 404)
        finally:
            if response is None:
                job["transfers"] -= 1

    # Keep the file open and its workspace leased until WSGI closes the stream.
    response.direct_passthrough = False
    response.headers["Cache-Control"] = "private, no-store"

    @response.call_on_close
    def release():
        with lock:
            job["transfers"] -= 1
            if job["state"] in ("ready", "error"):
                job["finished"] = monotonic()

    return response


if __name__ == "__main__":
    from waitress import serve

    app.logger.setLevel("INFO")
    host = "0.0.0.0" if render_host else "127.0.0.1"
    port = int(os.environ.get("PORT", "5000"))
    print(f"YouTube Downloader is listening on {host}:{port} (yt-dlp {YT_DLP_VERSION})", flush=True)
    serve(app, host=host, port=port, threads=12)
