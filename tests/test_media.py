"""Multi-file announcements: later files are fetched ahead and played from local copies."""

import io
import logging
import os
import urllib.error

import pytest

from ucv import media
from ucv.media import MediaPrefetcher, resolve_urls

HA = "http://HOME_ASSISTANT:8123"
CHIME = f"{HA}/api/assist_satellite/static/preannounce.mp3"
SPEECH = f"{HA}/api/tts_proxy/TOKEN.mp3"


class Response(io.BytesIO):
    def __init__(self, body, status=200, content_type="audio/mpeg"):
        super().__init__(body)
        self.status = status
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Web:
    """Stands in for urllib.request.urlopen."""

    def __init__(self, pages):
        self.pages = pages
        self.requested = []

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.requested.append(url)
        page = self.pages[url]
        if isinstance(page, Exception):
            raise page
        return page() if callable(page) else Response(page)


def prefetcher(pages, wait_s=1.0, run_now=True):
    """A prefetcher whose downloads run immediately, or are held back when run_now is False."""
    web = Web(pages)
    held = []
    start = (lambda target: target()) if run_now else held.append
    return MediaPrefetcher("camera_2 (Kitchen)", opener=web, wait_s=wait_s, start_thread=start), web, held


def messages(caplog):
    return [record.getMessage() for record in caplog.records]


# --- addresses ---------------------------------------------------------------


def test_full_urls_are_left_alone():
    assert resolve_urls([CHIME, SPEECH]) == [CHIME, SPEECH]


def test_a_relative_path_is_resolved_against_a_sibling_url():
    assert resolve_urls([CHIME, "/api/tts_proxy/TOKEN.mp3"]) == [CHIME, SPEECH]
    assert resolve_urls(["/api/tts_proxy/TOKEN.mp3", CHIME]) == [SPEECH, CHIME]


def test_what_cannot_be_resolved_is_returned_unchanged():
    assert resolve_urls(["/api/tts_proxy/TOKEN.mp3"]) == ["/api/tts_proxy/TOKEN.mp3"]
    assert resolve_urls([CHIME, "media-source://tts/x", "//other-host/x.mp3"]) == [CHIME, "media-source://tts/x", "//other-host/x.mp3"]


# --- fetching ahead ----------------------------------------------------------


def test_the_second_file_is_fetched_at_once_and_played_from_a_local_copy(caplog):
    fetcher, web, _ = prefetcher({SPEECH: b"spoken message"})

    with caplog.at_level(logging.INFO):
        urls = fetcher.on_playlist([CHIME, SPEECH])
        assert web.requested == [SPEECH], "fetched when the list arrives, not when its turn comes"
        first, second = fetcher.source_for(urls[0]), fetcher.source_for(urls[1])

    assert first == CHIME, "the first file is played straight from its URL"
    assert second != SPEECH and second.endswith(".mp3")
    with open(second, "rb") as copy:
        assert copy.read() == b"spoken message"

    log = messages(caplog)
    assert f"Announcement on camera_2 (Kitchen) has 2 files: [1] {CHIME}; [2] {SPEECH}" in log
    assert any(line.startswith("Playing file 2 on camera_2 (Kitchen) from a local copy (0 kB in ") and "HTTP 200, audio/mpeg" in line for line in log)


def test_a_relative_second_file_is_resolved_then_fetched(caplog):
    fetcher, web, _ = prefetcher({SPEECH: b"spoken message"})

    with caplog.at_level(logging.INFO):
        urls = fetcher.on_playlist([CHIME, "/api/tts_proxy/TOKEN.mp3"])

    assert urls == [CHIME, SPEECH]
    assert web.requested == [SPEECH]
    assert f"File 2 on camera_2 (Kitchen) was a relative path; using {SPEECH}" in messages(caplog)


@pytest.mark.parametrize(
    "page, reason",
    [
        (urllib.error.HTTPError(SPEECH, 404, "Not Found", {}, None), "HTTP 404 Not Found"),
        (urllib.error.URLError("timed out"), "connection failed: timed out"),
        (b"", "HTTP 200 with an empty body"),
        (OSError("disk full"), "OSError: disk full"),
    ],
)
def test_a_failed_fetch_says_why_and_falls_back_to_the_url(page, reason, caplog):
    fetcher, _, _ = prefetcher({SPEECH: page})
    urls = fetcher.on_playlist([CHIME, SPEECH])

    with caplog.at_level(logging.WARNING):
        source = fetcher.source_for(urls[1])

    assert source == SPEECH
    assert f"File 2 on camera_2 (Kitchen) could not be fetched ({reason}); letting the player try {SPEECH} itself." in messages(caplog)


def test_a_fetch_that_is_not_ready_in_time_falls_back_to_the_url(caplog):
    fetcher, _, held = prefetcher({SPEECH: b"spoken message"}, wait_s=0.05, run_now=False)
    urls = fetcher.on_playlist([CHIME, SPEECH])
    assert len(held) == 1  # the download has not run

    with caplog.at_level(logging.WARNING):
        assert fetcher.source_for(urls[1]) == SPEECH

    assert any("was not fetched within 0 s" in line for line in messages(caplog))


def test_only_web_addresses_after_the_first_are_fetched(caplog, tmp_path):
    local_sound = tmp_path / "chime.flac"
    local_sound.write_bytes(b"a sound file on this machine")
    fetcher, web, _ = prefetcher({SPEECH: b"spoken message"})

    with caplog.at_level(logging.WARNING):
        urls = fetcher.on_playlist([CHIME, "media-source://tts/x", str(local_sound), SPEECH])

    assert web.requested == [SPEECH]
    assert fetcher.source_for(urls[1]) == "media-source://tts/x"
    assert fetcher.source_for(urls[2]) == str(local_sound), "an existing local file is not mistaken for a relative URL"
    assert "File 2 on camera_2 (Kitchen) is not a web address or a file the player can open: media-source://tts/x" in messages(caplog)


def test_a_single_file_is_not_touched(caplog):
    fetcher, web, _ = prefetcher({})

    with caplog.at_level(logging.INFO):
        assert fetcher.on_playlist([SPEECH]) == [SPEECH]
        assert fetcher.source_for(SPEECH) == SPEECH

    assert web.requested == []
    assert messages(caplog) == []


def test_the_previous_announcements_copies_are_removed():
    fetcher, _, _ = prefetcher({SPEECH: b"one", f"{HA}/api/tts_proxy/OTHER.mp3": b"two"})
    first = fetcher.source_for(fetcher.on_playlist([CHIME, SPEECH])[1])
    assert os.path.exists(first)

    second = fetcher.source_for(fetcher.on_playlist([CHIME, f"{HA}/api/tts_proxy/OTHER.mp3"])[1])

    assert not os.path.exists(first)
    assert not os.path.exists(os.path.dirname(first))
    assert os.path.exists(second)
    # The earlier URL is no longer mapped to a deleted file.
    assert fetcher.source_for(SPEECH) == SPEECH


def test_an_oversized_file_is_abandoned(monkeypatch, caplog):
    monkeypatch.setattr(media, "MAX_BYTES", 10)
    fetcher, _, _ = prefetcher({SPEECH: b"x" * 64})
    urls = fetcher.on_playlist([CHIME, SPEECH])

    with caplog.at_level(logging.WARNING):
        assert fetcher.source_for(urls[1]) == SPEECH

    assert any("larger than" in line for line in messages(caplog))


# --- wrapping the players ----------------------------------------------------


def fake_players():
    """Classes shaped like LVA's MpvMediaPlayer and LibMpvPlayer."""

    class LibPlayer:
        def __init__(self):
            self.opened = []
            self._mpv = {}

        def play(self, url, done_callback=None, stop_first=True):
            self.opened.append(url)

    class MediaPlayer:
        def __init__(self):
            self._player = LibPlayer()
            self._playlist = []

        def play(self, url, done_callback=None, stop_first=False):
            self._playlist = [url] if isinstance(url, str) else list(url)
            self._player.play(self._playlist.pop(0), done_callback=self.next_track, stop_first=stop_first)

        def next_track(self):
            if self._playlist:
                self._player.play(self._playlist.pop(0), done_callback=self.next_track, stop_first=False)

    return MediaPlayer, LibPlayer


def test_installed_players_open_the_chime_by_url_and_the_message_from_a_copy():
    media_class, lib_class = fake_players()
    fetcher, web, _ = prefetcher({SPEECH: b"spoken message"})
    assert media.install(media_class, lib_class, "camera_2", fetcher) is fetcher

    player = media_class()
    player.play([CHIME, SPEECH], done_callback=lambda: None)
    player.next_track()

    chime, message = player._player.opened
    assert chime == CHIME
    assert message != SPEECH and os.path.exists(message)
    assert web.requested == [SPEECH]
    assert player._player._mpv == {"ytdl": False}


def test_a_single_reply_goes_straight_to_the_player():
    media_class, lib_class = fake_players()
    fetcher, web, _ = prefetcher({})
    media.install(media_class, lib_class, "camera_2", fetcher)

    player = media_class()
    player.play(SPEECH)

    assert player._player.opened == [SPEECH]
    assert web.requested == []


def test_a_failure_in_the_wrapper_never_stops_playback(caplog):
    media_class, lib_class = fake_players()
    fetcher, _, _ = prefetcher({})
    media.install(media_class, lib_class, "camera_2", fetcher)
    fetcher.on_playlist = lambda urls: 1 / 0
    fetcher.source_for = lambda url: 1 / 0

    player = media_class()
    with caplog.at_level(logging.ERROR):
        player.play([CHIME, SPEECH])
        player.next_track()

    assert player._player.opened == [CHIME, SPEECH]


def test_unexpected_player_classes_are_left_untouched():
    class NoPlay:
        pass

    media_class, lib_class = fake_players()
    original = media_class.play

    assert media.install(media_class, NoPlay, "camera_2") is None
    assert media_class.play is original
