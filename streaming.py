"""Build FFmpeg commands for progressively downloadable YouTube media."""

import subprocess
from functools import lru_cache
from urllib.parse import urlsplit


@lru_cache(maxsize=4)
def supports_request_size(ffmpeg):
    try:
        help_text = subprocess.check_output(
            [ffmpeg, "-hide_banner", "-h", "protocol=http"], stderr=subprocess.STDOUT, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return b"-request_size " in help_text


def streaming_command(ffmpeg, streams, kind, quality):
    if not streams or any(
        stream.get("protocol") not in ("http", "https", "m3u8_native", "m3u8")
        or urlsplit(stream["url"]).scheme not in ("http", "https")
        for stream in streams
    ):
        return None

    command = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror"]
    for stream in streams:
        headers = [
            f"{name}: {value}\r\n"
            for name, value in (stream.get("http_headers") or {}).items()
            if name.lower() not in ("accept-encoding", "range", "connection", "content-length")
            and not any(char in f"{name}{value}" for char in "\r\n")
        ]
        command.extend([
            "-protocol_whitelist", "http,https,tcp,tls,crypto",
            "-rw_timeout", "10000000", "-probesize", "1000000", "-analyzeduration", "1500000",
        ])
        if headers:
            command.extend(["-headers", "".join(headers)])
        chunk_size = (stream.get("downloader_options") or {}).get("http_chunk_size")
        if chunk_size and supports_request_size(ffmpeg):
            command.extend(["-request_size", str(chunk_size), "-multiple_requests", "1"])
        command.extend(["-i", stream["url"]])

    if kind == "audio":
        command.extend(["-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", f"{quality}k",
                        "-write_xing", "0", "-f", "mp3"])
    else:
        audio_input = 1 if len(streams) == 2 else 0
        command.extend(["-map", "0:v:0", "-map", f"{audio_input}:a:0", "-c", "copy",
                        "-movflags", "+delay_moov+default_base_moof+frag_keyframe",
                        "-frag_duration", "1000000", "-f", "mp4"])
    return command + ["-flush_packets", "1", "pipe:1"]
