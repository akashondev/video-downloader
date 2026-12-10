# Local YouTube Downloader

Download individual videos you own or have permission to download. The launcher serves the production build on localhost using Waitress. The Vite development server is optional. YouTube metadata, thumbnails and media require an internet connection.

## Windows startup

Install Python 3.11 or newer, Node.js 22.12 or newer, and FFmpeg with FFprobe. Put both FFmpeg binaries on PATH, or extract a Windows FFmpeg build into a project-local folder named `.tools\ffmpeg-<version>\bin` with both executables in `bin`. The app uses Node for YouTube's JavaScript challenges. Installing Deno is optional. See the [yt-dlp runtime instructions](https://github.com/yt-dlp/yt-dlp/wiki/ejs) for details.

Open PowerShell in the project folder and run:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
npm.cmd ci
npm.cmd run build
.\start.cmd
```

Open http://127.0.0.1:5000. On later runs, only the last command is needed. Keep the terminal open during downloads. Press Ctrl+C to stop the server.

For frontend development, start Flask as above and run `npm.cmd run dev` in a second terminal. Open http://127.0.0.1:5173. Vite proxies API requests to Flask.

## Download behavior

- Watch, Shorts and youtu.be URLs are normalized to a single YouTube video. Playlist parameters on watch links are ignored.
- Video choices reflect available streams up to 4320p, excluding 240p, that can be saved as MP4 with AAC or Opus audio. For Shorts, the shorter dimension determines the quality label. At a given resolution the picker favors HDR, higher frame rates and higher-quality streams. FFmpeg stream-copies separate video and audio streams into MP4.
- MP3 choices are target output bitrates. Each job uses only the best available audio-only stream. A higher target bitrate increases output size without restoring detail absent from the source.
- Video sizes use the selected streams' byte counts, reported size estimates, or bitrate times duration, in that order. Exact byte counts can come from yt-dlp metadata or the direct stream's HTTP Content-Length. MP3 estimates use the encoded output bitrate and video duration. Merged files and approximate sizes are marked with an approximation symbol.
- Previews share recent YouTube metadata. Repeated clicks for the same format share a single download and reuse its finished file.
- 4K, 8K, and video downloads estimated at 512 MiB or larger are prepared with upstream retries before the browser starts saving them. Completed attachments support byte-range resumption while the server remains running and the file is cached.
- Click Download to request the attachment directly in your browser. Compatible sources start transferring as FFmpeg copies video and audio into a fragmented MP4 or encodes audio to MP3. Sources that cannot stream use a prepared attachment. Resuming from a byte offset requires a completed file. Your browser handles transfer progress, filenames, and the save location. The server keeps each prepared file available for retry for up to an hour of inactivity while it is running.

If YouTube stops returning formats or downloads start failing, update the downloader with `.\.venv\Scripts\python.exe -m pip install --upgrade "yt-dlp[default]"` and restart Flask. If you are using the existing Python 3.14 environment, run the same command with `.venv314` in place of `.venv`. The launcher prefers `.venv314` when present. Check the FFmpeg installation and restart if the app reports either binary missing.

## Tests

With FFmpeg and FFprobe on PATH, run `.\.venv\Scripts\python.exe -m unittest -v`. The tests create their own audio and video locally. They exercise the Flask API, yt-dlp, FFmpeg stream copy, MP3 conversion and attachment delivery and byte-range streaming.
