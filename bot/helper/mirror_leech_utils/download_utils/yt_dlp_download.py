from json import loads as json_loads
from logging import getLogger
from os import path as ospath, listdir, remove as os_remove, replace as os_replace
from re import search as re_search
from contextlib import suppress
from secrets import token_hex
from subprocess import run as sp_run
from yt_dlp import YoutubeDL, DownloadError
from yt_dlp.utils import download_range_func

from .... import task_dict_lock, task_dict
from ....core.config_manager import BinConfig
from ...ext_utils.bot_utils import sync_to_async, async_to_sync
from ...ext_utils.task_manager import (
    check_running_tasks,
    stop_duplicate_check,
    limit_checker,
)
from ...mirror_leech_utils.status_utils.queue_status import QueueStatus
from ...telegram_helper.message_utils import send_message, send_status_message
from ..status_utils.yt_dlp_status import YtDlpStatus

LOGGER = getLogger(__name__)


def get_cookie_file(user_dict):
    if not user_dict.get("USE_DEFAULT_COOKIE", False):
        usr_cookie = user_dict.get("USER_COOKIE_FILE", "")
        if usr_cookie and ospath.exists(usr_cookie):
            return usr_cookie
    return "cookies.txt"


class MyLogger:
    def __init__(self, obj, listener):
        self._obj = obj
        self._listener = listener

    def debug(self, msg):
        # Hack to fix changing extension
        if not self._obj.is_playlist:
            if match := re_search(
                r".Merger..Merging formats into..(.*?).$", msg
            ) or re_search(r".ExtractAudio..Destination..(.*?)$", msg):
                LOGGER.info(msg)
                newname = match.group(1)
                newname = newname.rsplit("/", 1)[-1]
                self._listener.name = newname

    @staticmethod
    def warning(msg):
        LOGGER.warning(msg)

    @staticmethod
    def error(msg):
        if msg != "ERROR: Cancelling...":
            LOGGER.error(msg)


class YoutubeDLHelper:
    def __init__(self, listener):
        self._last_downloaded = 0
        self._progress = 0
        self._downloaded_bytes = 0
        self._download_speed = 0
        self._eta = "-"
        self._listener = listener
        self._gid = ""
        self._ext = ""
        self.is_playlist = False
        self.keep_thumb = False
        self.playlist_count = 0
        self.is_clipping = False
        self.opts = {
            "progress_hooks": [self._on_download_progress],
            "logger": MyLogger(self, self._listener),
            "usenetrc": True,
            "allow_multiple_video_streams": True,
            "allow_multiple_audio_streams": True,
            "noprogress": True,
            "allow_playlist_files": True,
            "overwrites": True,
            "writethumbnail": True,
            "trim_file_name": 220,
            "ffmpeg_location": f"/bin/{BinConfig.FFMPEG_NAME}",
            "fragment_retries": 10,
            "retries": 10,
            "retry_sleep_functions": {
                "http": lambda n: 3,
                "fragment": lambda n: 3,
                "file_access": lambda n: 3,
                "extractor": lambda n: 3,
            },
        }
        cookie_to_use = get_cookie_file(self._listener.user_dict)
        self.opts["cookiefile"] = cookie_to_use
        LOGGER.info(
            f"Using cookies.txt file: {cookie_to_use} | User ID : {self._listener.user_id}"
        )

    @property
    def download_speed(self):
        return self._download_speed

    @property
    def downloaded_bytes(self):
        return self._downloaded_bytes

    @property
    def size(self):
        return self._listener.size

    @property
    def progress(self):
        return self._progress

    @property
    def eta(self):
        return self._eta

    def _on_download_progress(self, d):
        if self._listener.is_cancelled:
            raise ValueError("Cancelling...")
        if d["status"] == "finished":
            if self.is_playlist:
                self._last_downloaded = 0
        elif d["status"] == "downloading":
            self._download_speed = d["speed"] or 0
            if self.is_playlist:
                downloadedBytes = d["downloaded_bytes"] or 0
                chunk_size = downloadedBytes - self._last_downloaded
                self._last_downloaded = downloadedBytes
                self._downloaded_bytes += chunk_size
            else:
                if d.get("total_bytes"):
                    self._listener.size = d["total_bytes"] or 0
                elif d.get("total_bytes_estimate"):
                    self._listener.size = d["total_bytes_estimate"] or 0
                self._downloaded_bytes = d["downloaded_bytes"] or 0
                self._eta = d.get("eta", "-") or "-"
            try:
                self._progress = (self._downloaded_bytes / self._listener.size) * 100
            except ZeroDivisionError:
                pass

    async def _on_download_start(self, from_queue=False):
        async with task_dict_lock:
            task_dict[self._listener.mid] = YtDlpStatus(self._listener, self, self._gid)
        if not from_queue:
            await self._listener.on_download_start()
            if self._listener.multi <= 1 and not self._listener.is_rss:
                await send_status_message(self._listener.message)

    def _on_download_error(self, error):
        self._listener.is_cancelled = True
        async_to_sync(self._listener.on_download_error, error)

    def _extract_meta_data(self, pre_info=None):
        meta_opts = {
            k: v
            for k, v in self.opts.items()
            if k not in ("download_ranges", "force_keyframes_at_cuts")
        }
        with YoutubeDL(meta_opts) as ydl:
            try:
                if isinstance(pre_info, dict) and "entries" not in pre_info:
                    result = pre_info
                else:
                    result = ydl.extract_info(self._listener.link, download=False)
                if result is None:
                    raise ValueError("Info result is None")
            except Exception as e:
                return self._on_download_error(str(e))
            if self.is_playlist:
                self.playlist_count = result.get("playlist_count", 0)
            if "entries" in result:
                for entry in result["entries"]:
                    if not entry:
                        continue
                    if entry.get("ext") == "unknown_video":
                        entry["ext"] = "mp4"
                    if "filesize_approx" in entry:
                        self._listener.size += entry.get("filesize_approx", 0) or 0
                    elif "filesize" in entry:
                        self._listener.size += entry.get("filesize", 0) or 0
                    if not self._listener.name:
                        outtmpl_ = "%(series,playlist_title,channel)s%(season_number& |)s%(season_number&S|)s%(season_number|)02d.%(ext)s"
                        self._listener.name, ext = ospath.splitext(
                            ydl.prepare_filename(entry, outtmpl=outtmpl_)
                        )
                        if not self._ext:
                            self._ext = ext
            else:
                if result.get("ext") == "unknown_video":
                    result["ext"] = "mp4"
                outtmpl_ = "%(title,fulltitle,alt_title)s%(season_number& |)s%(season_number&S|)s%(season_number|)02d%(episode_number&E|)s%(episode_number|)02d%(height& |)s%(height|)s%(height&p|)s%(fps|)s%(fps&fps|)s%(tbr& |)s%(tbr|)d.%(ext)s"
                realName = ydl.prepare_filename(result, outtmpl=outtmpl_)
                ext = ospath.splitext(realName)[-1]
                self._listener.name = (
                    f"{self._listener.name}{ext}" if self._listener.name else realName
                )
                if not self._ext:
                    self._ext = ext

    def _download(self, path):
        with suppress(Exception):
            with YoutubeDL(self.opts) as ydl:
                try:
                    ydl.download([self._listener.link])
                except DownloadError as e:
                    err_s = str(e)
                    err_l = err_s.lower()
                    if (
                        "subtitle" in err_l
                        or "timedtext" in err_l
                        or "ffmpegembedsubtitle" in err_l
                    ) and (
                        self.opts.get("writesubtitles")
                        or self.opts.get("writeautomaticsub")
                        or self.opts.get("embedsubtitles")
                    ):
                        LOGGER.warning(
                            f"Subtitle download/embed failed ({err_s}), retrying without subtitles"
                        )
                        self.opts["writesubtitles"] = False
                        self.opts["writeautomaticsub"] = False
                        self.opts["embedsubtitles"] = False
                        if isinstance(self.opts.get("postprocessors"), list):
                            self.opts["postprocessors"] = [
                                pp
                                for pp in self.opts["postprocessors"]
                                if pp.get("key")
                                not in ("FFmpegEmbedSubtitle", "FFmpegSubtitlesConvertor")
                            ]
                        async_to_sync(
                            send_message,
                            self._listener.message,
                            "⚠️ <b>Не удалось скачать/встроить субтитры.</b> Скачиваю видео без них...",
                        )
                        try:
                            with YoutubeDL(self.opts) as ydl_retry:
                                ydl_retry.download([self._listener.link])
                        except DownloadError as e2:
                            if not self._listener.is_cancelled:
                                self._on_download_error(str(e2))
                            return
                    else:
                        if not self._listener.is_cancelled:
                            self._on_download_error(err_s)
                        return
            if self.is_playlist and (
                not ospath.exists(path) or len(listdir(path)) == 0
            ):
                self._on_download_error(
                    "No video available to download from this playlist. Check logs for more details"
                )
                return
            if self._listener.is_cancelled:
                return
            if (
                self._listener.is_leech
                and not self.is_playlist
                and self._listener.user_dict.get("IOS_H264", False)
            ):
                self._ensure_ios_compatible_mp4(path)
            async_to_sync(self._listener.on_download_complete)
        return

    def _ensure_ios_compatible_mp4(self, path):
        if not ospath.isdir(path):
            return
        video_exts = (".mp4", ".mkv", ".webm", ".mov", ".m4v")
        target_file = None
        for fname in listdir(path):
            if fname.lower().endswith(video_exts):
                fpath = ospath.join(path, fname)
                if ospath.isfile(fpath) and ospath.getsize(fpath) < 150 * 1024 * 1024:
                    target_file = fpath
                    break
        if not target_file:
            return
        try:
            probe = sp_run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-print_format",
                    "json",
                    "-show_streams",
                    target_file,
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if probe.returncode != 0 or not probe.stdout:
                return
            streams = json_loads(probe.stdout).get("streams", [])
            v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
            if not v_stream:
                return
            a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
            v_ok = (
                v_stream.get("codec_name") == "h264"
                and v_stream.get("pix_fmt") == "yuv420p"
            )
            a_ok = a_stream is None or a_stream.get("codec_name") == "aac"
            if v_ok and a_ok and target_file.lower().endswith(".mp4"):
                return

            stem = ospath.splitext(target_file)[0]
            out_file = f"{stem}_ios.mp4"
            ff_bin = f"/bin/{BinConfig.FFMPEG_NAME}"
            if not ospath.exists(ff_bin):
                ff_bin = "ffmpeg"
            cmd = [
                ff_bin,
                "-y",
                "-i",
                target_file,
                "-c:v",
                "libx264" if not v_ok else "copy",
            ]
            if not v_ok:
                cmd.extend(["-preset", "veryfast", "-crf", "22", "-pix_fmt", "yuv420p"])
            if a_stream is not None:
                cmd.extend(["-c:a", "aac" if not a_ok else "copy"])
                if not a_ok:
                    cmd.extend(["-b:a", "128k"])
            cmd.extend(["-movflags", "+faststart", out_file])
            res = sp_run(cmd, capture_output=True, timeout=180)
            if res.returncode == 0 and ospath.exists(out_file) and ospath.getsize(out_file) > 0:
                os_remove(target_file)
                final_file = f"{stem}.mp4"
                os_replace(out_file, final_file)
                self._listener.name = ospath.basename(final_file)
                LOGGER.info(f"Normalized video for iOS Photos: {self._listener.name}")
            elif ospath.exists(out_file):
                os_remove(out_file)
        except Exception as e:
            LOGGER.warning(f"iOS mp4 normalize skipped: {e}")

    async def add_download(self, path, qual, playlist, options, pre_info=None):
        if playlist:
            self.opts["ignoreerrors"] = True
            self.is_playlist = True

        self._gid = token_hex(5)

        await self._on_download_start()

        self.opts["postprocessors"] = [
            {
                "add_chapters": True,
                "add_infojson": "if_exists",
                "add_metadata": True,
                "key": "FFmpegMetadata",
            }
        ]

        if qual.startswith("ba/b-"):
            audio_info = qual.split("-")
            qual = audio_info[0]
            audio_format = audio_info[1]
            rate = audio_info[2]
            self.opts["postprocessors"].append(
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": audio_format,
                    "preferredquality": rate,
                }
            )
            if audio_format == "vorbis":
                self._ext = ".ogg"
            elif audio_format == "alac":
                self._ext = ".m4a"
            else:
                self._ext = f".{audio_format}"

        if not self._listener.is_leech or self._listener.thumbnail_layout:
            self.opts["writethumbnail"] = False

        if options:
            self._set_options(options)

        if self._listener.user_dict.get("SUBS_MODE", False):
            try:
                from yt_dlp.networking.impersonate import ImpersonateTarget

                self.opts["impersonate"] = ImpersonateTarget.from_str("chrome")
            except Exception:
                pass

        self.opts["format"] = qual

        await sync_to_async(self._extract_meta_data, pre_info)
        if self._listener.is_cancelled:
            return

        base_name, ext = ospath.splitext(self._listener.name)
        trim_name = self._listener.name if self.is_playlist else base_name
        if len(trim_name.encode()) > 200:
            self._listener.name = (
                self._listener.name[:200]
                if self.is_playlist
                else f"{base_name[:200]}{ext}"
            )
            base_name = ospath.splitext(self._listener.name)[0]

        start_path = path if self.keep_thumb else f"{path}/yt-dlp-thumb"
        if self.is_playlist:
            self.opts["outtmpl"] = {
                "default": f"{path}/{self._listener.name}/%(title,fulltitle,alt_title)s%(season_number& |)s%(season_number&S|)s%(season_number|)02d%(episode_number&E|)s%(episode_number|)02d%(height& |)s%(height|)s%(height&p|)s%(fps|)s%(fps&fps|)s%(tbr& |)s%(tbr|)d.%(ext)s",
                "thumbnail": f"{start_path}/%(title,fulltitle,alt_title)s%(season_number& |)s%(season_number&S|)s%(season_number|)02d%(episode_number&E|)s%(episode_number|)02d%(height& |)s%(height|)s%(height&p|)s%(fps|)s%(fps&fps|)s%(tbr& |)s%(tbr|)d.%(ext)s",
            }
        elif "download_ranges" in options:
            self.opts["outtmpl"] = {
                "default": f"{path}/{base_name}/%(section_number|)s%(section_number&.|)s%(section_title|)s%(section_title&-|)s%(title,fulltitle,alt_title)s %(section_start)s to %(section_end)s.%(ext)s",
                "thumbnail": f"{start_path}/%(section_number|)s%(section_number&.|)s%(section_title|)s%(section_title&-|)s%(title,fulltitle,alt_title)s %(section_start)s to %(section_end)s.%(ext)s",
            }
        elif any(
            key in options
            for key in [
                "writedescription",
                "writeinfojson",
                "writeannotations",
                "writedesktoplink",
                "writewebloclink",
                "writelink",
                "writeurllink",
                "writesubtitles",
                "write_all_thumbnails",
            ]
        ):
            self.opts["outtmpl"] = {
                "default": f"{path}/{base_name}/{self._listener.name}",
                "thumbnail": f"{start_path}/{base_name}.%(ext)s",
            }
        else:
            self.opts["outtmpl"] = {
                "default": f"{path}/{self._listener.name}",
                "thumbnail": f"{start_path}/{base_name}.%(ext)s",
            }

        if qual.startswith("ba/b"):
            self._listener.name = f"{base_name}{self._ext}"

        if self.opts["writethumbnail"]:
            self.opts["postprocessors"].append(
                {
                    "format": "jpg",
                    "key": "FFmpegThumbnailsConvertor",
                    "when": "before_dl",
                }
            )
        if self._ext in [
            ".mp3",
            ".mkv",
            ".mka",
            ".ogg",
            ".opus",
            ".flac",
            ".m4a",
            ".mp4",
            ".mov",
            ".m4v",
        ]:
            self.opts["postprocessors"].append(
                {
                    "already_have_thumbnail": self.opts["writethumbnail"],
                    "key": "EmbedThumbnail",
                }
            )

        msg, button = await stop_duplicate_check(self._listener)
        if msg:
            await self._listener.on_download_error(msg, button)
            return

        if limit_exceeded := await limit_checker(self._listener, self.playlist_count):
            await self._listener.on_download_error(limit_exceeded, is_limit=True)
            return

        add_to_queue, event = await check_running_tasks(self._listener)
        if add_to_queue:
            LOGGER.info(f"Added to Queue/Download: {self._listener.name}")
            async with task_dict_lock:
                task_dict[self._listener.mid] = QueueStatus(
                    self._listener, self._gid, "dl"
                )
            await event.wait()
            if self._listener.is_cancelled:
                return
            LOGGER.info(f"Start Queued Download from YT_DLP: {self._listener.name}")
            await self._on_download_start(True)

        if not add_to_queue:
            LOGGER.info(f"Download with YT_DLP: {self._listener.name}")

        await sync_to_async(self._download, path)

    async def cancel_task(self):
        self._listener.is_cancelled = True
        LOGGER.info(f"Cancelling Download: {self._listener.name}")
        await self._listener.on_download_error("Stopped by User!")

    def _set_options(self, options):
        for key, value in options.items():
            if key == "postprocessors":
                if isinstance(value, list):
                    self.opts[key].extend(tuple(value))
                elif isinstance(value, dict):
                    self.opts[key].append(value)
            elif key == "download_ranges":
                if isinstance(value, list):
                    ranges = [
                        (float(r["start_time"]), float(r["end_time"]))
                        for r in value
                        if isinstance(r, dict)
                        and "start_time" in r
                        and "end_time" in r
                    ]
                    if ranges:
                        self.opts[key] = download_range_func(None, ranges)
                        self.is_clipping = True
            else:
                if key == "writethumbnail" and value is True:
                    self.keep_thumb = True
                self.opts[key] = value
