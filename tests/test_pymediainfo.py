import ctypes
import functools
import http.server
import io
import json
import os
import pickle
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

import pymediainfo
from pymediainfo import MediaInfo

data_dir = Path(__file__).parent / "data"
test_media_files = [
    "sample.mkv",
    "sample.mp4",
    "sample_with_cover.mp3",
    "mpeg4.mp4",
    "mp3.mp3",
    "mp4-with-audio.mp4",
    # The header is after the data, which makes MediaInfo ask to seek to it
    "moov_at_end.mp4",
]


def _get_library_version() -> tuple[str, tuple[int, ...]]:
    lib_version_str = MediaInfo.get_library_version()
    return lib_version_str, tuple(int(_) for _ in lib_version_str.split("."))


class MediaInfoTest(unittest.TestCase):
    def setUp(self) -> None:
        self.xml_data = (data_dir / "sample.xml").read_text(encoding="utf-8")
        self.media_info = MediaInfo(self.xml_data)

    def test_populate_tracks(self) -> None:
        assert len(self.media_info.tracks) == 4

    def test_valid_video_track(self) -> None:
        for track in self.media_info.tracks:
            if track.track_type == "Video":
                assert track.codec == "DV"
                assert track.scan_type == "Interlaced"
                break

    def test_track_integer_attributes(self) -> None:
        for track in self.media_info.tracks:
            if track.track_type == "Audio":
                assert isinstance(track.duration, int)
                assert isinstance(track.bit_rate, int)
                assert isinstance(track.sampling_rate, int)
                break

    def test_track_other_attributes(self) -> None:
        general_tracks = [
            track for track in self.media_info.tracks if track.track_type == "General"
        ]
        general_track = general_tracks[0]
        assert len(general_track.other_file_size) == 5
        assert general_track.other_duration == ["1mn 1s", "1mn 1s 394ms", "1mn 1s", "00:01:01.394"]

    def test_track_existing_other_attributes(self) -> None:
        media_info = MediaInfo((data_dir / "issue100.xml").read_text(encoding="utf-8"))
        general_tracks = [track for track in media_info.tracks if track.track_type == "General"]
        general_track = general_tracks[0]
        assert general_track.other_format_list == "RTP / RTP"

    def test_load_mediainfo_from_string(self) -> None:
        assert len(self.media_info.tracks) == 4

    def test_getting_attribute_that_doesnot_exist(self) -> None:
        assert self.media_info.tracks[0].does_not_exist is None


class MediaInfoInvalidXMLTest(unittest.TestCase):
    def setUp(self) -> None:
        self.xml_data = (data_dir / "invalid.xml").read_text(encoding="utf-8")

    def test_parse_invalid_xml(self) -> None:
        with pytest.raises(ET.ParseError):
            MediaInfo(self.xml_data)


class MediaInfoLibraryTest(unittest.TestCase):
    def setUp(self) -> None:
        # Paths are passed as str here, most other tests use pathlib.Path
        path = os.fspath(data_dir / "sample.mp4")
        self.media_info = MediaInfo.parse(path)
        self.non_full_mi = MediaInfo.parse(path, full=False)

    def test_can_parse_true(self) -> None:
        assert MediaInfo.can_parse()

    def test_get_library_version(self) -> None:
        assert re.fullmatch(r"\d+(\.\d+)+", MediaInfo.get_library_version())

    def test_get_library_path(self) -> None:
        library_path = Path(MediaInfo.get_library_path())
        # Path of the bundled library, which wheels include and pymediainfo prefers
        bundled_library = Path(pymediainfo.__file__).parent / library_path.name
        if bundled_library.is_file():
            assert library_path == bundled_library
        else:
            assert library_path == Path(library_path.name)

    def test_track_count(self) -> None:
        assert len(self.media_info.tracks) == 3

    def test_track_types(self) -> None:
        assert self.media_info.tracks[1].track_type == "Video"
        assert self.media_info.tracks[2].track_type == "Audio"

    def test_track_details(self) -> None:
        assert self.media_info.tracks[1].format == "AVC"
        assert self.media_info.tracks[2].format == "AAC"
        assert self.media_info.tracks[1].duration == 958
        assert self.media_info.tracks[2].duration == 980

    def test_full_option(self) -> None:
        assert self.media_info.tracks[0].footersize == "59"
        assert self.non_full_mi.tracks[0].footersize is None

    def test_raises_on_nonexistent_library(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            nonexistent_library = os.fspath(Path(tmp_dir) / "nonexistent-libmediainfo.so")
            with pytest.raises(OSError) as exc:  # noqa: PT011
                MediaInfo.parse(data_dir / "sample.mp4", library_file=nonexistent_library)
            assert rf"Failed to load library from {nonexistent_library}" in str(exc.value)


class MediaInfoFileLikeTest(unittest.TestCase):
    def test_can_parse(self) -> None:
        with (data_dir / "sample.mp4").open("rb") as f:
            MediaInfo.parse(f)
            # Check that parse() leaves the stream open, so that the caller can keep using it
            assert not f.closed

    def test_raises_on_text_mode_even_with_text(self) -> None:
        path = data_dir / "sample.xml"
        with path.open(encoding="utf-8") as f, pytest.raises(ValueError):  # noqa: PT011
            MediaInfo.parse(f)  # type: ignore[call-overload]

    def test_raises_on_text_mode(self) -> None:
        path = data_dir / "sample.mkv"
        with path.open(encoding="utf-8") as f, pytest.raises(ValueError):  # noqa: PT011
            MediaInfo.parse(f)  # type: ignore[call-overload]


@pytest.mark.parametrize("mediainfo_options", [None, {"Language": "raw"}])
def test_parse_filelike_read_error(
    monkeypatch: pytest.MonkeyPatch, mediainfo_options: dict[str, str] | None
) -> None:
    # When reading fails, parse() should delete the handle and reset custom options
    lib, handle, lib_version_str, lib_version = MediaInfo._get_library()  # noqa: SLF001
    wrapped_lib = Mock(wraps=lib)

    def get_wrapped_library(
        _library_file: str | None = None,
    ) -> tuple[Mock, Any, str, tuple[int, ...]]:
        return wrapped_lib, handle, lib_version_str, lib_version

    monkeypatch.setattr(MediaInfo, "_get_library", staticmethod(get_wrapped_library))

    error = OSError("read failed")

    class FailingStream(io.BytesIO):
        def read(self, _size: int | None = -1, /) -> bytes:
            raise error

    # MediaInfo libraries older than 19.09 don't support the Reset option
    expected_resets = 1 if mediainfo_options is not None and lib_version >= (19, 9) else 0
    try:
        with pytest.raises(OSError, match="read failed") as caught:
            MediaInfo.parse(FailingStream(), mediainfo_options=mediainfo_options)
        # Check that parse() keeps the original exception, which the cleanup could replace
        assert caught.value is error
        wrapped_lib.MediaInfo_Close.assert_called_once_with(handle)
        wrapped_lib.MediaInfo_Delete.assert_called_once_with(handle)
        reset_count = sum(
            call.args[1] == "Reset" for call in wrapped_lib.MediaInfo_Option.call_args_list
        )
        assert reset_count == expected_resets
    finally:
        # If parse() leaks the handle, it also leaves the custom options set, which would make
        # other tests fail
        if not wrapped_lib.MediaInfo_Delete.called:
            if expected_resets:
                lib.MediaInfo_Option(handle, "Reset", "")
            lib.MediaInfo_Close(handle)
            lib.MediaInfo_Delete(handle)


class MediaInfoUnicodeXMLTest(unittest.TestCase):
    def setUp(self) -> None:
        self.media_info = MediaInfo.parse(data_dir / "sample.mkv")

    def test_parse_file_with_unicode_tags(self) -> None:
        expected = (
            "Dès Noël où un zéphyr haï me vêt de glaçons "
            "würmiens je dîne d’exquis rôtis de bœuf au kir à "  # noqa: RUF001
            "l’aÿ d’âge mûr & cætera !"  # noqa: RUF001
        )
        assert self.media_info.tracks[0].title == expected


class MediaInfoUnicodeFileNameTest(unittest.TestCase):
    def setUp(self) -> None:
        self.media_info = MediaInfo.parse(data_dir / "accentué.txt")

    def test_parse_unicode_file(self) -> None:
        assert len(self.media_info.tracks) == 1


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="The bundled Windows library needs a separate libcurl DLL to open URLs",
)
class MediaInfoURLTest(unittest.TestCase):
    def setUp(self) -> None:
        handler_class = functools.partial(
            http.server.SimpleHTTPRequestHandler,
            directory=data_dir,
        )
        # Pick a random port so that parallel tests (e.g. via 'tox -p') do not clash
        self.httpd = http.server.HTTPServer(("", 0), handler_class)
        port = self.httpd.socket.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/sample.mkv"
        threading.Thread(target=self.httpd.serve_forever).start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_parse_url(self) -> None:
        media_info = MediaInfo.parse(self.url)
        assert len(media_info.tracks) == 3


class MediaInfoPathlibTest(unittest.TestCase):
    def test_parse_pathlib_path(self) -> None:
        path = data_dir / "sample.mp4"
        media_info = MediaInfo.parse(path)
        assert len(media_info.tracks) == 3

    def test_parse_non_existent_path_pathlib(self) -> None:
        path = data_dir / "this file does not exist"
        with pytest.raises(FileNotFoundError):
            MediaInfo.parse(path)

    def test_parse_pathlike(self) -> None:
        class PathLikeObject(os.PathLike[str]):
            def __fspath__(self) -> str:
                return os.fspath(data_dir / "sample.mp4")

        media_info = MediaInfo.parse(PathLikeObject())
        assert len(media_info.tracks) == 3


class MediaInfoTestParseNonExistentFile(unittest.TestCase):
    def test_parse_non_existent_path(self) -> None:
        path = os.fspath(data_dir / "this file does not exist")
        with pytest.raises(FileNotFoundError):
            MediaInfo.parse(path)


class MediaInfoCoverDataTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cover_mi = MediaInfo.parse(data_dir / "sample_with_cover.mp3", cover_data=True)
        self.no_cover_mi = MediaInfo.parse(data_dir / "sample_with_cover.mp3")

    def test_parse_cover_data(self) -> None:
        lib_version_str, lib_version = _get_library_version()
        if lib_version == (26, 10):
            pytest.skip(
                f"MediaInfo v{lib_version_str} doesn't recognize this file, see "
                "https://github.com/MediaArea/MediaInfoLib/pull/2744"
            )
        expected = (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACXBIWXMAAAAAAA"
            "AAAQCEeRdzAAAADUlEQVR4nGP4x8DwHwAE/AH+QSRCQgAAAABJRU5ErkJggg=="
        )
        assert self.cover_mi.tracks[0].cover_data == expected

    def test_parse_no_cover_data(self) -> None:
        lib_version_str, lib_version = _get_library_version()
        if lib_version < (18, 3):
            pytest.skip(
                "The Cover_Data option is not supported by this library version "
                f"(v{lib_version_str} detected, v18.03 required)"
            )
        assert self.no_cover_mi.tracks[0].cover_data is None


class MediaInfoTrackParsingTest(unittest.TestCase):
    def test_track_parsing(self) -> None:
        media_info = MediaInfo.parse(data_dir / "issue55.flv")
        assert len(media_info.tracks) == 2


class MediaInfoRuntimeErrorTest(unittest.TestCase):
    def test_parse_invalid_url(self) -> None:
        # This is the easiest way to cause a parsing error
        # since non-existent files return a different exception
        with pytest.raises(RuntimeError):
            MediaInfo.parse("unsupportedscheme://")


class MediaInfoSlowParseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.media_info = MediaInfo.parse(data_dir / "vbr_requires_parsespeed_1.mp4", parse_speed=1)

    def test_slow_parse_speed(self) -> None:
        assert self.media_info.tracks[2].stream_size == "3353 / 45"


class MediaInfoEqTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mp3_mi = MediaInfo.parse(data_dir / "sample_with_cover.mp3")
        self.mp3_other_mi = MediaInfo.parse(data_dir / "sample_with_cover.mp3")
        self.mp4_mi = MediaInfo.parse(data_dir / "sample.mp4")

    def test_eq(self) -> None:
        assert self.mp3_mi.tracks[0] == self.mp3_other_mi.tracks[0]
        assert self.mp3_mi == self.mp3_other_mi
        assert self.mp3_mi.tracks[0] != self.mp4_mi.tracks[0]
        assert self.mp3_mi != self.mp4_mi

    def test_pickle_unpickle(self) -> None:
        pickled_track = pickle.dumps(self.mp4_mi.tracks[0])
        assert self.mp4_mi.tracks[0] == pickle.loads(pickled_track)  # noqa: S301
        pickled_mi = pickle.dumps(self.mp4_mi)
        assert self.mp4_mi == pickle.loads(pickled_mi)  # noqa: S301


class MediaInfoLegacyStreamDisplayTest(unittest.TestCase):
    def setUp(self) -> None:
        self.media_info = MediaInfo.parse(data_dir / "aac_he_v2.aac")
        self.legacy_mi = MediaInfo.parse(data_dir / "aac_he_v2.aac", legacy_stream_display=True)

    def test_legacy_stream_display(self) -> None:
        assert self.media_info.tracks[1].channel_s == 2
        assert self.legacy_mi.tracks[1].channel_s == "2 / 1 / 1"


class MediaInfoOptionsTest(unittest.TestCase):
    def setUp(self) -> None:
        lib_version_str, lib_version = _get_library_version()
        if lib_version < (19, 9):
            pytest.skip(
                "The Reset option is not supported by this library version "
                f"(v{lib_version_str} detected, v19.09 required)"
            )
        self.raw_language_mi = MediaInfo.parse(
            data_dir / "sample.mkv",
            mediainfo_options={"Language": "raw"},
        )
        # Parsing the file without the custom options afterwards
        # allows us to check that the "Reset" option worked
        # https://github.com/MediaArea/MediaInfoLib/issues/1128
        self.normal_mi = MediaInfo.parse(
            data_dir / "sample.mkv",
        )

    def test_mediainfo_options(self) -> None:
        assert self.normal_mi.tracks[1].other_language[0] == "English"
        assert self.raw_language_mi.tracks[1].language == "en"


def test_old_library_warning_location(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pretend that the library is too old to reset options, which makes parse() warn
    get_library = MediaInfo._get_library  # noqa: SLF001

    def get_old_library(
        library_file: str | None = None,
    ) -> tuple[ctypes.CDLL, Any, str, tuple[int, ...]]:
        lib, handle, _, _ = get_library(library_file)
        return lib, handle, "19.08", (19, 8)

    monkeypatch.setattr(MediaInfo, "_get_library", staticmethod(get_old_library))
    with pytest.warns(RuntimeWarning, match="does not support resetting") as record:
        # The fake version stops parse() from resetting the options afterwards, but every
        # parse() call sets ParseSpeed, so this can't affect later parses in the same process
        MediaInfo.parse(data_dir / "sample.mkv", mediainfo_options={"ParseSpeed": "0.5"})
    # The warning must point at the code calling parse(), not at pymediainfo
    assert record[0].filename == __file__


def test_android_library_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "android")
    library_paths = MediaInfo._get_library_paths(os_is_nt=False)  # noqa: SLF001
    assert library_paths == ("libmediainfo.so",)


def test_library_file_keywords(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    # Pretend that pymediainfo is installed in an empty directory
    monkeypatch.setattr(pymediainfo, "__file__", os.fspath(tmp_path / "__init__.py"))
    get_library_paths = MediaInfo._get_library_paths  # noqa: SLF001
    # Without a bundled library, "bundled" raises instead of falling back to the system one
    with pytest.raises(FileNotFoundError):
        MediaInfo.get_library_path(library_file="bundled")
    # Add a fake bundled library
    bundled_library = tmp_path / "libmediainfo.so.0"
    bundled_library.touch()
    # "bundled" finds it
    assert get_library_paths(os_is_nt=False, library_file="bundled") == (
        os.fspath(bundled_library),
    )
    # "system" ignores it and lets the dynamic loader search the standard paths
    assert get_library_paths(os_is_nt=False, library_file="system") == ("libmediainfo.so.0",)


# Unittests can't be parametrized
# https://github.com/pytest-dev/pytest/issues/541
@pytest.mark.parametrize("test_file", test_media_files)
def test_thread_safety(test_file: str) -> None:
    lib_version_str, lib_version = _get_library_version()
    if lib_version < (20, 3):
        pytest.skip(
            "This version of the library is not thread-safe "
            f"(v{lib_version_str} detected, v20.03 required)"
        )
    expected_result = MediaInfo.parse(data_dir / test_file)
    results = []
    lock = threading.Lock()

    def target() -> None:
        try:
            result = MediaInfo.parse(data_dir / test_file)
            with lock:
                results.append(result)
        except Exception:  # noqa: BLE001, S110
            pass

    threads = []
    thread_count = 100
    for _ in range(thread_count):
        thread = threading.Thread(target=target)
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join()
    # Each thread should have produced a result
    assert len(results) == thread_count
    for res in results:
        # Test dicts first because they will show a diff
        # in case they don't match
        assert res.to_data() == expected_result.to_data()
        assert res == expected_result


@pytest.mark.parametrize("test_file", test_media_files)
def test_filelike_returns_the_same(test_file: str) -> None:
    path = data_dir / test_file
    mi_from_filename = MediaInfo.parse(path)
    with path.open("rb") as f:
        mi_from_file = MediaInfo.parse(f)
    assert len(mi_from_file.tracks) == len(mi_from_filename.tracks)
    for track_from_file, track_from_filename in zip(
        mi_from_file.tracks, mi_from_filename.tracks, strict=True
    ):
        # The General track will differ, typically not giving the file name
        if track_from_file.track_type != "General":
            # Test dicts first because they will produce a diff
            assert track_from_file.to_data() == track_from_filename.to_data()
            assert track_from_file == track_from_filename


class NonSeekableFile(io.RawIOBase):
    """A file that can't seek, like a pipe."""

    def __init__(self, path: Path) -> None:
        self._file = io.BytesIO(path.read_bytes())

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:  # noqa: ANN401
        return self._file.readinto(buffer)


# None reads the whole file at once. 4096 splits the larger files into
# several chunks, which tests seek requests on non-seekable files.
@pytest.mark.parametrize("buffer_size", [None, 4096])
@pytest.mark.parametrize("test_file", test_media_files)
def test_non_seekable_finds_the_same_tracks(
    test_file: str, buffer_size: int | None, request: pytest.FixtureRequest
) -> None:
    path = data_dir / test_file
    lib_version_str, lib_version = _get_library_version()
    # Our MP3 files are a single frame each
    if path.suffix == ".mp3" and lib_version < (26, 12):
        request.applymarker(
            pytest.mark.xfail(
                reason=f"MediaInfo v{lib_version_str} needs the size to detect a single MP3 "
                "frame, see https://github.com/MediaArea/MediaInfoLib/commit/d7f5c2211",
                raises=AssertionError,
            )
        )
    mi_from_filename = MediaInfo.parse(path)
    # Sizes and bit rates can differ without a known size, so only compare formats
    mi_from_pipe = MediaInfo.parse(
        io.BufferedReader(NonSeekableFile(path)), buffer_size=buffer_size
    )
    assert [(track.track_type, track.format) for track in mi_from_pipe.tracks] == [
        (track.track_type, track.format) for track in mi_from_filename.tracks
    ]


class MediaInfoOutputTest(unittest.TestCase):
    def test_text_output(self) -> None:
        media_info = MediaInfo.parse(data_dir / "sample.mp4", output="")
        assert re.search(r"Stream size\s+: 373836\b", media_info)

    def test_json_output(self) -> None:
        lib_version_str, lib_version = _get_library_version()
        if lib_version < (18, 3):
            pytest.skip(
                "This version of the library does not support JSON output "
                f"(v{lib_version_str} detected, v18.03 required)"
            )
        media_info = MediaInfo.parse(data_dir / "sample.mp4", output="JSON")
        parsed = json.loads(media_info)
        assert parsed["media"]["track"][0]["FileSize"] == "404567"

    def test_parameter_output(self) -> None:
        media_info = MediaInfo.parse(data_dir / "sample.mp4", output="General;%FileSize%")
        assert media_info == "404567"


class MediaInfoTrackShortcutsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.mi_audio = MediaInfo.parse(data_dir / "sample.mp4")
        self.mi_text = MediaInfo.parse(data_dir / "sample.mkv")
        self.mi_image = MediaInfo.parse(data_dir / "empty.gif")
        self.mi_other = MediaInfo((data_dir / "other_track.xml").read_text(encoding="utf-8"))

    def test_empty_list(self) -> None:
        assert self.mi_audio.text_tracks == []

    def test_general_tracks(self) -> None:
        assert len(self.mi_audio.general_tracks) == 1
        assert self.mi_audio.general_tracks[0].file_name is not None

    def test_video_tracks(self) -> None:
        assert len(self.mi_audio.video_tracks) == 1
        assert self.mi_audio.video_tracks[0].display_aspect_ratio is not None

    def test_audio_tracks(self) -> None:
        assert len(self.mi_audio.audio_tracks) == 1
        assert self.mi_audio.audio_tracks[0].sampling_rate is not None

    def test_text_tracks(self) -> None:
        assert len(self.mi_text.text_tracks) == 1
        assert self.mi_text.text_tracks[0].kind_of_stream == "Text"

    def test_other_tracks(self) -> None:
        assert len(self.mi_other.other_tracks) == 2
        assert self.mi_other.other_tracks[0].type == "Time code"

    def test_image_tracks(self) -> None:
        assert len(self.mi_image.image_tracks) == 1
        assert self.mi_image.image_tracks[0].width == 1

    def test_menu_tracks(self) -> None:
        assert len(self.mi_text.menu_tracks) == 1
        assert self.mi_text.menu_tracks[0].kind_of_stream == "Menu"
