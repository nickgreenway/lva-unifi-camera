"""Make announcements with several media files play reliably.

Home Assistant can send an announcement as two files: a chime, then the
spoken message. Linux Voice Assistant plays them one after another and only
asks for the second file when the first has finished, a couple of seconds
after the announcement arrived. In the field that late request failed, and the
player's error message hid why.

So when a list of files arrives, the files after the first are fetched
straight away, in the background, into a temporary directory. When their turn
comes the player is given the local copy. Every step is logged with the exact
URL and the HTTP result. If a fetch fails or is not ready in time, the player
gets the original URL, exactly as before.

Nothing here imports Linux Voice Assistant.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import urlsplit

_LOGGER = logging.getLogger("ucv.media")

# Longer than any spoken message should take to arrive, short enough not to hang a conversation.
DEFAULT_WAIT_S = 20.0
SOCKET_TIMEOUT_S = 10.0
MAX_BYTES = 50 * 1024 * 1024
_CHUNK = 64 * 1024


def is_http(url: str) -> bool:
    return urlsplit(url).scheme in ("http", "https")


def resolve_urls(urls: Sequence[str]) -> List[str]:
    """Turn site-relative paths into full URLs, using the address of another file in the same list.

    Home Assistant normally sends full URLs. A path such as `/api/tts_proxy/x.mp3`
    means "on Home Assistant", and the only address for that at hand is the one
    a sibling URL carries. Anything else is returned unchanged, including a
    path that names a file on this machine (LVA's own sounds).
    """
    base = None
    for url in urls:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.netloc:
            base = f"{parts.scheme}://{parts.netloc}"
            break

    resolved = []
    for url in urls:
        if base is not None and url.startswith("/") and not url.startswith("//") and not os.path.exists(url):
            resolved.append(base + url)
        else:
            resolved.append(url)
    return resolved


class _Fetch:
    def __init__(self, url: str, path: str, position: int) -> None:
        self.url = url
        self.path = path
        self.position = position
        self.done = threading.Event()
        self.ok = False
        self.detail = "not started"


class MediaPrefetcher:
    """Fetches the later files of a playlist ahead of time and hands out local copies."""

    def __init__(
        self,
        label: str,
        opener: Callable[..., Any] = urllib.request.urlopen,
        wait_s: float = DEFAULT_WAIT_S,
        start_thread: Optional[Callable[[Callable[[], None]], None]] = None,
    ) -> None:
        self._label = label
        self._opener = opener
        self._wait_s = wait_s
        self._start_thread = start_thread or (lambda target: threading.Thread(target=target, name="ucv-media", daemon=True).start())
        self._lock = threading.Lock()
        self._fetches: Dict[str, _Fetch] = {}
        self._directory: Optional[str] = None

    def on_playlist(self, urls: Sequence[str]) -> List[str]:
        """A list of files is about to be played. Returns the URLs to play, relative paths resolved."""
        resolved = resolve_urls(urls)
        self._forget()
        if len(resolved) < 2:
            return resolved

        listing = "; ".join(f"[{index}] {url}" for index, url in enumerate(urls, start=1))
        _LOGGER.info("Announcement on %s has %d files: %s", self._label, len(urls), listing)
        for index, (original, url) in enumerate(zip(urls, resolved), start=1):
            if original != url:
                _LOGGER.info("File %d on %s was a relative path; using %s", index, self._label, url)
            elif not is_http(url) and not os.path.isabs(url):
                _LOGGER.warning("File %d on %s is not a web address or a file the player can open: %s", index, self._label, url)

        directory = tempfile.mkdtemp(prefix="ucv-media-")
        with self._lock:
            self._directory = directory
            for position, url in enumerate(resolved[1:], start=2):
                if not is_http(url) or url in self._fetches:
                    continue
                suffix = os.path.splitext(urlsplit(url).path)[1][:8]
                fetch = _Fetch(url, os.path.join(directory, f"file-{position}{suffix}"), position)
                self._fetches[url] = fetch
                self._start_thread(lambda fetch=fetch: self._download(fetch))

        return resolved

    def source_for(self, url: str) -> str:
        """What the player should open for this URL: a local copy if one was fetched, else the URL."""
        with self._lock:
            fetch = self._fetches.get(url)
        if fetch is None:
            return url

        if not fetch.done.wait(self._wait_s):
            _LOGGER.warning("File %d on %s was not fetched within %.0f s; letting the player fetch %s itself.", fetch.position, self._label, self._wait_s, url)
            return url
        if not fetch.ok:
            _LOGGER.warning("File %d on %s could not be fetched (%s); letting the player try %s itself.", fetch.position, self._label, fetch.detail, url)
            return url

        _LOGGER.info("Playing file %d on %s from a local copy (%s).", fetch.position, self._label, fetch.detail)
        return fetch.path

    # ------------------------------------------------------------------

    def _download(self, fetch: _Fetch) -> None:
        started = time.monotonic()
        try:
            request = urllib.request.Request(fetch.url, headers={"User-Agent": "unifi-camera-voice"})
            with self._opener(request, timeout=SOCKET_TIMEOUT_S) as response:
                status = getattr(response, "status", 200)
                content_type = response.headers.get("Content-Type", "unknown type") if getattr(response, "headers", None) is not None else "unknown type"
                size = 0
                with open(fetch.path, "wb") as target:
                    while True:
                        chunk = response.read(_CHUNK)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise ValueError(f"larger than {MAX_BYTES // (1024 * 1024)} MB")
                        target.write(chunk)

            if size == 0:
                fetch.detail = f"HTTP {status} with an empty body"
            else:
                fetch.ok = True
                fetch.detail = f"{size / 1024:.0f} kB in {time.monotonic() - started:.1f} s, HTTP {status}, {content_type}"
        except urllib.error.HTTPError as error:
            fetch.detail = f"HTTP {error.code} {error.reason}"
        except urllib.error.URLError as error:
            fetch.detail = f"connection failed: {error.reason}"
        except Exception as error:  # pylint: disable=broad-except
            fetch.detail = f"{type(error).__name__}: {error}"
        finally:
            fetch.done.set()

    def _forget(self) -> None:
        """Drop the previous playlist's copies."""
        with self._lock:
            directory, self._directory = self._directory, None
            self._fetches = {}
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)


def install(media_player_class: Any, lib_player_class: Any, label: str, prefetcher: Optional[MediaPrefetcher] = None) -> Optional[MediaPrefetcher]:
    """Wrap LVA's two player classes. Returns None, changing nothing, if they do not look as expected."""
    if not callable(getattr(media_player_class, "play", None)) or not callable(getattr(lib_player_class, "play", None)):
        return None

    media = prefetcher or MediaPrefetcher(label)
    play_list = media_player_class.play
    play_one = lib_player_class.play

    def play(player: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(url, (list, tuple)):
            try:
                url = media.on_playlist(list(url))
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Could not prepare the announcement's files; playing them as received.")
        return play_list(player, url, *args, **kwargs)

    def play_file(player: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            _disable_youtube_fallback(player)
            if isinstance(url, str):
                url = media.source_for(url)
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Could not look up a local copy; playing the file as received.")
        return play_one(player, url, *args, **kwargs)

    media_player_class.play = play
    lib_player_class.play = play_file
    return media


def _disable_youtube_fallback(player: Any) -> None:
    """Stop mpv retrying failed web addresses through youtube-dl.

    The helper is not installed, so the retry always fails and its message
    replaces the real reason (such as an HTTP error) in the log.
    """
    if getattr(player, "_ucv_ytdl_off", False):
        return
    mpv = getattr(player, "_mpv", None)
    if mpv is not None:
        try:
            mpv["ytdl"] = False
        except Exception:  # pylint: disable=broad-except
            pass
    try:
        player._ucv_ytdl_off = True  # pylint: disable=protected-access
    except Exception:  # pylint: disable=broad-except
        pass
