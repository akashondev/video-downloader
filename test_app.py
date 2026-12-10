import functools
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from uuid import uuid4
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from werkzeug.serving import make_server
from yt_dlp import YoutubeDL

import app as downloader

VIDEO_ID = "0123456789a"
WATCH_URL = f"https://www.youtube.com/watch?v={VIDEO_ID}"


def metadata(base="https://example.test"):
    return {
        "id": VIDEO_ID, "title": "Local fixture", "duration": 2,
        "formats": [
            {"format_id": "1", "url": f"{base}/audio.m4a", "ext": "m4a",
             "vcodec": "none", "acodec": "mp4a.40.2", "abr": 128},
            {"format_id": "2", "url": f"{base}/video.mp4", "ext": "mp4",
             "height": 360, "width": 640, "fps": 30, "vcodec": "avc1.640015",
             "acodec": "none", "filesize": 5000},
        ],
    }


class DownloaderTests(unittest.TestCase):
    def setUp(self):
        downloader.media_cache.clear()
        downloader.preview_cache.clear()
        self.client = downloader.app.test_client()

    def test_link_normalization(self):
        for url in (WATCH_URL + "&list=example", f"https://youtu.be/{VIDEO_ID}?si=abc",
                    f"https://www.youtube.com/shorts/{VIDEO_ID}"):
            self.assertEqual(downloader.youtube_url(url), WATCH_URL)
        for url in ("https://www.youtube.com/playlist?list=example",
                    f"https://youtube.com@example.test/watch?v={VIDEO_ID}",
                    f"https://youtube.com.example.test/watch?v={VIDEO_ID}", None):
            with self.assertRaises(ValueError):
                downloader.youtube_url(url)

    def test_real_quality_and_estimates(self):
        info = metadata()
        info["formats"] += [
            {"format_id": "3", "url": "https://example.test/high", "height": 2160,
             "width": 3840, "vcodec": "vp9.2", "acodec": "none", "tbr": 8000,
             "fps": 60, "dynamic_range": "HDR10"},
            {"format_id": "4", "url": "https://example.test/portrait", "height": 7680,
             "width": 4320, "vcodec": "av01", "acodec": "none", "filesize_approx": 5000000},
            {"format_id": "5", "url": "https://example.test/drm", "height": 1080,
             "vcodec": "av01", "acodec": "none", "has_drm": True},
        ]
        info["formats"].append({
            **info["formats"][1], "format_id": "240p", "height": 240, "width": 426,
        })
        video = downloader.make_options(info, "video")
        self.assertEqual([option["quality"] for option in video], [4320, 2160, 360])
        self.assertEqual(video[1]["bytes"], 2032000)
        self.assertTrue(video[1]["hdr"])
        self.assertTrue(video[0]["prepareFirst"])  # 8K
        self.assertTrue(video[1]["prepareFirst"])  # 4K
        self.assertFalse(video[2]["prepareFirst"])
        audio = downloader.make_options(info, "audio")
        self.assertEqual([option["quality"] for option in audio], [128, 192, 256, 320])
        self.assertEqual(audio[-1]["bytes"], 80000)
        self.assertEqual(audio[-1]["selector"], "1")

    def test_stream_size_sources_and_units(self):
        audio = {"vcodec": "none", "acodec": "opus", "tbr": 512, "abr": 128}
        self.assertEqual(downloader.stream_size(audio, 60, None), (960000, True))
        video = {"vcodec": "avc1", "acodec": "none", "tbr": 8000, "vbr": 2000}
        self.assertEqual(downloader.stream_size(video, 60, None), (15000000, True))
        video.update(acodec="mp4a", abr=128)
        self.assertEqual(downloader.stream_size(video, 60, None), (60000000, True))
        video["tbr"] = None
        self.assertEqual(downloader.stream_size(video, 60, None), (15960000, True))
        video["filesize_approx"] = 551810000
        self.assertEqual(downloader.stream_size(video, 60, None), (551810000, True))
        self.assertEqual(downloader.stream_size(video, 60, lambda fmt: 138000000),
                         (138000000, False))
        video["filesize"] = 2 ** 20
        self.assertEqual(downloader.stream_size(video, 60, None), (1048576, False))
        self.assertEqual(downloader.stream_size({}, None, None), (None, True))

    def test_api_validation(self):
        self.assertEqual(self.client.post("/api/inspect", json={"url": "bad"}).status_code, 400)
        self.assertEqual(self.client.post("/api/download", json={"id": "missing", "quality": 240}).status_code, 404)
        self.assertEqual(self.client.get("/api/jobs/missing").status_code, 404)
        self.assertEqual(self.client.get("/api/jobs/missing/file").status_code, 404)
        key = uuid4().hex
        downloader.jobs[key] = {"state": "processing", "transfers": 0}
        try:
            self.assertEqual(self.client.head(f"/api/jobs/{key}/file").status_code, 409)
        finally:
            del downloader.jobs[key]
        with patch.object(YoutubeDL, "extract_info", return_value=metadata()):
            response = self.client.post("/api/inspect", json={"url": WATCH_URL, "kind": "video"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["options"])
        self.assertNotIn("selector", response.json["options"][0])
        selection = {"id": response.json["id"], "quality": 720}
        self.assertEqual(self.client.post("/api/download", json=selection).status_code, 400)
        selection["quality"] = 240
        self.assertEqual(self.client.post("/api/download", json=selection).status_code, 400)
        selection["quality"] = 360
        with patch.object(shutil, "which", return_value=None):
            self.assertEqual(self.client.post("/api/download", json=selection).status_code, 503)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and FFprobe required")
    def test_downloads_with_local_media(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            media, output = root / "media", root / "output"
            media.mkdir()
            output.mkdir()
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=c=blue:s=640x360:r=30:d=2", "-c:v", "libx264",
                            str(media / "video.mp4")], check=True)
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=2", "-c:a", "aac",
                            str(media / "audio.m4a")], check=True)
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=c=teal:s=1280x720:r=60:d=2", "-c:v", "libx264",
                            str(media / "720.mp4")], check=True)
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=c=red:s=854x480:r=24:d=2", "-i", str(media / "audio.m4a"),
                            "-c:v", "libx264", "-c:a", "copy", str(media / "480.mp4")], check=True)
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=c=blue:s=3840x2160:r=2:d=2", "-c:v", "libx264",
                            "-preset", "ultrafast", "-threads", "2", str(media / "4k.mp4")], check=True)
            interruption = threading.Event()

            class MediaHandler(SimpleHTTPRequestHandler):
                def do_GET(self):
                    if self.path == "/4k.mp4" and not interruption.is_set():
                        interruption.set()
                        self.send_error(503, "Simulated temporary upstream failure")
                        return
                    super().do_GET()

            handler = functools.partial(MediaHandler, directory=media)
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                base = f"http://127.0.0.1:{server.server_port}"

                def local_extract(ydl, url, download=True, process=True):
                    info = metadata(base)
                    info["formats"][1]["filesize"] = (media / "video.mp4").stat().st_size
                    info["formats"] += [
                        {"format_id": "3", "url": f"{base}/720.mp4", "ext": "mp4",
                         "height": 720, "width": 1280, "fps": 60, "vcodec": "avc1",
                         "acodec": "none", "filesize_approx": 4 * (media / "720.mp4").stat().st_size},
                        {"format_id": "4", "url": f"{base}/480.mp4", "ext": "mp4",
                         "height": 480, "width": 854, "fps": 24, "vcodec": "avc1",
                         "acodec": "mp4a.40.2", "filesize": (media / "480.mp4").stat().st_size},
                    ]
                    info["formats"].append({
                        "format_id": "6", "url": f"{base}/4k.mp4", "ext": "mp4",
                        "height": 2160, "width": 3840, "fps": 2, "vcodec": "avc1",
                        "acodec": "none", "filesize": (media / "4k.mp4").stat().st_size,
                    })
                    return ydl.process_ie_result(info, download=download) if process else info

                def wait_for_download(kind, quality):
                    preview = self.client.post("/api/inspect", json={"url": WATCH_URL, "kind": kind})
                    self.assertEqual(preview.status_code, 200, preview.get_data(as_text=True))
                    option = next(row for row in preview.json["options"] if row["quality"] == quality)
                    started = self.client.post("/api/download", json={"id": preview.json["id"], "quality": quality})
                    self.assertEqual(started.status_code, 202, started.get_data(as_text=True))
                    for _ in range(200):
                        status = self.client.get("/api/jobs/" + started.json["id"]).json
                        if status["state"] in ("ready", "error"):
                            self.assertEqual(status["state"], "ready", status)
                            self.assertIsNone(status["percent"])
                            repeated = self.client.get("/api/download", query_string={
                                "id": preview.json["id"], "quality": quality,
                            })
                            self.assertEqual(repeated.status_code, 303)
                            self.assertEqual(repeated.location, f"/api/jobs/{started.json['id']}/file")
                            route = f"/api/jobs/{started.json['id']}/file"
                            response = self.client.get(route, buffered=False)
                            with response:
                                self.assertTrue(response.is_streamed)
                                self.assertEqual(response.status_code, 200)
                                self.assertTrue(response.headers["Content-Disposition"].startswith("attachment;"))
                                saved = output / status["filename"]
                                with saved.open("wb") as stream:
                                    for chunk in response.response:
                                        stream.write(chunk)
                                self.assertEqual(saved.stat().st_size, response.content_length)
                            self.assertEqual(status["actualBytes"], saved.stat().st_size)
                            self.assertEqual(status["predictedBytes"], option["bytes"])
                            if option["estimated"]:
                                self.assertAlmostEqual(option["bytes"] / status["actualBytes"], 1, delta=.07)
                            else:
                                self.assertEqual(option["bytes"], status["actualBytes"])
                            return saved, option
                        time.sleep(.05)
                    self.fail("The fixture download did not finish")

                try:
                    with patch.object(YoutubeDL, "extract_info", local_extract):
                        mp4, option = wait_for_download("video", 360)
                        self.assertEqual(option["fps"], 30)
                        mp4_480, option_480 = wait_for_download("video", 480)
                        self.assertEqual(option_480["fps"], 24)
                        self.assertFalse(option_480["estimated"])
                        mp4_720, option_720 = wait_for_download("video", 720)
                        self.assertEqual(option_720["fps"], 60)
                        self.assertEqual(option_720["bytes"], (media / "720.mp4").stat().st_size
                                         + (media / "audio.m4a").stat().st_size)
                        if not os.getenv("DOWNLOADER_BROWSER_TEST"):
                            mp4_4k, option_4k = wait_for_download("video", 2160)
                            self.assertTrue(option_4k["prepareFirst"])
                            self.assertTrue(interruption.is_set())
                        mp3_files = {rate: wait_for_download("audio", rate)[0]
                                     for rate in downloader.MP3_RATES}
                        self.verify_large_attachment(mp4, output)
                finally:
                    server.shutdown()
                    thread.join()

            def probe(path, stream):
                return subprocess.check_output([
                    "ffprobe", "-v", "error", "-select_streams", stream,
                    "-show_entries", "stream=codec_name,bit_rate", "-of", "csv=p=0", str(path)
                ], text=True).strip()

            def packet_hash(path):
                return subprocess.check_output([
                    "ffmpeg", "-loglevel", "error", "-i", str(path), "-map", "0:v:0",
                    "-c", "copy", "-f", "hash", "-"
                ])

            if os.getenv("DOWNLOADER_BROWSER_TEST"):
                mp4_4k = output / "browser-4k.mp4"
            self.assertTrue(interruption.is_set())
            self.assertEqual(packet_hash(mp4_4k), packet_hash(media / "4k.mp4"))
            browser_mp4 = output / "browser.mp4"
            if browser_mp4.exists():
                self.assertEqual(packet_hash(browser_mp4), packet_hash(media / "video.mp4"))
                starts = subprocess.check_output([
                    "ffprobe", "-v", "error", "-show_entries", "stream=start_time",
                    "-of", "csv=p=0", str(browser_mp4),
                ], text=True).split()
                self.assertEqual(len(starts), 2)
                self.assertLess(abs(float(starts[0]) - float(starts[1])), .05)
            self.assertEqual(mp4.suffix, ".mp4")
            self.assertEqual(packet_hash(mp4), packet_hash(media / "video.mp4"))
            self.assertTrue(probe(mp4, "a:0").startswith("aac,"))
            self.assertEqual(packet_hash(mp4_480), packet_hash(media / "480.mp4"))
            self.assertEqual(packet_hash(mp4_720), packet_hash(media / "720.mp4"))
            for file, expected in ((mp4, "360,30/1"), (mp4_480, "480,24/1"), (mp4_720, "720,60/1")):
                summary = subprocess.check_output([
                    "ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=height,r_frame_rate", "-of", "csv=p=0", str(file)
                ], text=True).strip()
                self.assertEqual(summary, expected)
            for rate, mp3 in mp3_files.items():
                self.assertEqual(mp3.suffix, ".mp3")
                self.assertEqual(probe(mp3, "a:0"), f"mp3,{rate * 1000}")
                self.assertEqual(probe(mp3, "v:0"), "")


    def test_progressive_attachment_yields_before_completion(self):
        key = uuid4().hex
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / "growing.mp4"
            file.write_bytes(b"first")
            downloader.jobs[key] = {
                "state": "streaming", "written": 5, "filename": file.name, "transfers": 0,
                "workspace": type("FixtureWorkspace", (), {"name": directory})(),
            }
            route = f"/api/jobs/{key}/file"
            try:
                with self.client.get(route, buffered=False) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.headers["Content-Disposition"].startswith("attachment;"))
                    self.assertIsNone(response.content_length)
                    body = iter(response.response)
                    self.assertEqual(next(body), b"first")
                    self.assertEqual(downloader.jobs[key]["state"], "streaming")
                    with file.open("ab") as spool:
                        spool.write(b"second")
                    downloader.update_job(key, written=11, state="ready", finished=time.monotonic())
                    self.assertEqual(b"".join(body), b"second")
                self.assertEqual(downloader.jobs[key]["transfers"], 0)
            finally:
                del downloader.jobs[key]

    def verify_large_attachment(self, mp4, output):
        key = uuid4().hex
        route = f"/api/jobs/{key}/file"
        size = 128 * 2 ** 20
        with tempfile.TemporaryDirectory() as directory:
            padded = Path(directory) / "large.mp4"
            shutil.copyfile(mp4, padded)
            with padded.open("r+b") as stream:
                length = stream.seek(0, 2)
                stream.write((size - length).to_bytes(4, "big") + b"free")
                stream.truncate(size)
            downloader.jobs[key] = {
                "state": "ready", "workspace": type("FixtureWorkspace", (), {"name": directory})(),
                "filename": padded.name, "transfers": 0, "finished": time.monotonic(),
            }
            try:
                with self.client.get(route, headers={"Range": "bytes=-64"}) as part:
                    self.assertEqual(part.status_code, 206)
                    self.assertEqual(part.headers["Content-Range"], f"bytes {size - 64}-{size - 1}/{size}")
                    self.assertEqual(part.data, bytes(64))
                with self.client.get(route, headers={"Range": f"bytes={size}-"}) as invalid:
                    self.assertEqual(invalid.status_code, 416)
                with self.client.get(route, buffered=False) as response:
                    self.assertEqual(response.content_length, size)
                    with downloader.lock:
                        downloader.jobs[key]["finished"] -= 3601
                        downloader.prune()
                        self.assertIn(key, downloader.jobs)
                    self.assertEqual(len(next(iter(response.response))), 8192)
                self.assertEqual(downloader.jobs[key]["transfers"], 0)

                browser_test = os.getenv("DOWNLOADER_BROWSER_TEST")
                if browser_test:
                    server = make_server("127.0.0.1", 0, downloader.app, threaded=True)
                    thread = threading.Thread(target=server.serve_forever, daemon=True)
                    thread.start()
                    try:
                        subprocess.run(["node", browser_test, f"http://127.0.0.1:{server.server_port}",
                                        str(output), route], check=True, timeout=90)
                    finally:
                        server.shutdown()
                        thread.join()
                        server.server_close()
                    for file in (output / "browser.mp4", output / "browser.mp3"):
                        subprocess.run(["ffprobe", "-v", "error", "-show_format", str(file)],
                                       stdout=subprocess.DEVNULL, check=True)
            finally:
                del downloader.jobs[key]


if __name__ == "__main__":
    unittest.main()
