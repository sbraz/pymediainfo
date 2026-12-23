"""This module is a wrapper for the MediaInfo library."""

from __future__ import annotations

import ctypes
import json
import os
import re
import sys
import threading
import warnings
import xml.etree.ElementTree as ET
from importlib import metadata
from pathlib import Path
from typing import Any, BinaryIO, Protocol, TypeAlias, cast, overload


# Replace with io.Reader[bytes] once Python 3.14 is the minimum
class SupportsRead(Protocol):
    """
    Protocol matched by any object with a ``read()`` method that returns bytes.

    This includes files opened in binary mode.
    """

    def read(self, size: int, /) -> bytes:
        """Read at most ``size`` bytes, or until EOF if ``size`` is -1."""
        ...


#: Types accepted by :meth:`MediaInfo.parse`: a path or a :class:`SupportsRead`
FileLike: TypeAlias = str | os.PathLike[str] | SupportsRead

try:
    __version__ = metadata.version("pymediainfo")
except metadata.PackageNotFoundError:
    __version__ = ""

# The output options are shared by all threads, so hold this lock when setting them and
# until MediaInfo_Inform() has used them
_output_lock = threading.Lock()


# Instances are mutable, so they are deliberately left unhashable
class Track:  # noqa: PLW1641
    """
    An object associated with a media file track.

    Each :class:`Track` attribute corresponds to attributes parsed from MediaInfo's output.
    All attributes are lower case. Repeated attributes yield a second attribute starting with
    ``other_``, which is a list of all alternative attribute values. For example, ``duration``
    comes with ``other_duration``.

    When one of the values of a repeated attribute is an integer, pymediainfo makes it the main
    attribute, as an :class:`int`. No other value is converted. Integers that appear once, such
    as ``frame_count``, stay strings, as do decimal values such as ``frame_rate`` or a
    ``duration`` of ``7040.000000``. With ``full=False``, attributes aren't repeated, so none are
    converted.

    When a non-existing attribute is accessed, ``None`` is returned.

    Example:
        >>> t = mi.tracks[0]
        >>> t
        <Track track_id='None', track_type='General'>
        >>> t.duration
        3000
        >>> t.other_duration
        ['3 s 0 ms', '3 s 0 ms', '3 s 0 ms',
            '00:00:03.000', '00:00:03.000']
        >>> type(t.non_existing)
        NoneType

    All available attributes can be obtained by calling :func:`to_data`.
    """

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Track):
            return False
        return self.__dict__ == other.__dict__

    def __getattribute__(self, name: str) -> Any:  # noqa: ANN401
        try:
            return object.__getattribute__(self, name)
        except AttributeError:
            pass
        return None

    def __getstate__(self) -> dict[str, Any]:
        return self.__dict__

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.__dict__ = state

    def __init__(self, xml_dom_fragment: ET.Element) -> None:
        self.track_type = xml_dom_fragment.attrib["type"]
        repeated_attributes = []
        for elem in xml_dom_fragment:
            node_name = elem.tag.lower().strip().strip("_")
            if node_name == "id":
                node_name = "track_id"
            node_value = elem.text
            if getattr(self, node_name) is None:
                setattr(self, node_name, node_value)
            else:
                other_node_name = f"other_{node_name}"
                repeated_attributes.append((node_name, other_node_name))
                if getattr(self, other_node_name) is None:
                    setattr(self, other_node_name, [node_value])
                else:
                    getattr(self, other_node_name).append(node_value)

        for primary_key, other_key in repeated_attributes:
            try:
                # Attempt to convert the main value to int
                # Usually, if an attribute is repeated, one of its values
                # is an int and others are human-readable formats
                setattr(self, primary_key, int(getattr(self, primary_key)))
            except ValueError:
                # If it fails, try to find a secondary value
                # that is an int and swap it with the main value
                for other_value in getattr(self, other_key):
                    try:
                        current = getattr(self, primary_key)
                        # Set the main value to an int
                        setattr(self, primary_key, int(other_value))
                        # Append its previous value to other values
                        getattr(self, other_key).append(current)
                        break
                    except ValueError:
                        pass

    def __repr__(self) -> str:
        return f"<Track track_id='{self.track_id}', track_type='{self.track_type}'>"

    def to_data(self) -> dict[str, Any]:
        """
        Return a dict representation of the track attributes.

        Example:
            >>> sorted(track.to_data().keys())[:3]
            ['codec', 'codec_extensions_usually_used', 'codec_url']
            >>> t.to_data()["file_size"]
            5988

        :rtype: dict
        """
        return self.__dict__


# Instances are mutable, so they are deliberately left unhashable
class MediaInfo:  # noqa: PLW1641
    """
    An object containing information about a media file.

    :class:`MediaInfo` objects can be created by directly calling code from
    libmediainfo (in this case, the library must be present on the system):

    >>> pymediainfo.MediaInfo.parse("/path/to/file.mp4")

    Alternatively, objects may be created from MediaInfo's XML output.
    Such output can be obtained using the ``XML`` output format on versions older than v17.10
    and the ``OLDXML`` format on newer versions.

    Using such an XML file, we can create a :class:`MediaInfo` object:

    >>> with open("output.xml") as f:
    ...     mi = pymediainfo.MediaInfo(f.read())

    :param str xml: XML output obtained from MediaInfo.
    :param str encoding_errors: option to pass to :func:`str.encode`'s ``errors``
        parameter before parsing ``xml``.
    :raises xml.etree.ElementTree.ParseError: if passed invalid XML.
    :var tracks: A list of :py:class:`Track` objects which the media file contains.
        For instance:

        >>> mi = pymediainfo.MediaInfo.parse("/path/to/file.mp4")
        >>> for t in mi.tracks:
        ...     print(t)
        <Track track_id='None', track_type='General'>
        <Track track_id='1', track_type='Text'>
    """

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, MediaInfo):
            return False
        return self.tracks == other.tracks

    def __init__(self, xml: str, encoding_errors: str = "strict") -> None:
        xml_dom = ET.fromstring(xml.encode("utf-8", encoding_errors))  # noqa: S314
        self.tracks = []
        # This is the case for libmediainfo < 18.03
        # https://github.com/sbraz/pymediainfo/issues/57
        # https://github.com/MediaArea/MediaInfoLib/commit/575a9a32e6960ea34adb3bc982c64edfa06e95eb
        xpath = "track" if xml_dom.tag == "File" else "File/track"
        for xml_track in xml_dom.iterfind(xpath):
            self.tracks.append(Track(xml_track))

    def _tracks(self, track_type: str) -> list[Track]:
        return [track for track in self.tracks if track.track_type == track_type]

    @property
    def general_tracks(self) -> list[Track]:
        r"""
        General tracks.

        :return: All :class:`Track`\s of type ``General``.
        :rtype: list of :class:`Track`\s
        """
        return self._tracks("General")

    @property
    def video_tracks(self) -> list[Track]:
        r"""
        Video tracks.

        :return: All :class:`Track`\s of type ``Video``.
        :rtype: list of :class:`Track`\s
        """
        return self._tracks("Video")

    @property
    def audio_tracks(self) -> list[Track]:
        r"""
        Audio tracks.

        :return: All :class:`Track`\s of type ``Audio``.
        :rtype: list of :class:`Track`\s
        """
        return self._tracks("Audio")

    @property
    def text_tracks(self) -> list[Track]:
        r"""
        Text tracks.

        :return: All :class:`Track`\s of type ``Text``.
        :rtype: list of :class:`Track`\s
        """
        return self._tracks("Text")

    @property
    def other_tracks(self) -> list[Track]:
        r"""
        Other tracks.

        :return: All :class:`Track`\s of type ``Other``.
        :rtype: list of :class:`Track`\s
        """
        return self._tracks("Other")

    @property
    def image_tracks(self) -> list[Track]:
        r"""
        Image tracks.

        :return: All :class:`Track`\s of type ``Image``.
        :rtype: list of :class:`Track`\s
        """
        return self._tracks("Image")

    @property
    def menu_tracks(self) -> list[Track]:
        r"""
        Menu tracks.

        :return: All :class:`Track`\s of type ``Menu``.
        :rtype: list of :class:`Track`\s
        """
        return self._tracks("Menu")

    @classmethod
    def _define_library_prototypes(cls, lib: ctypes.CDLL) -> None:
        lib.MediaInfo_Inform.restype = ctypes.c_wchar_p
        lib.MediaInfo_New.argtypes = []
        lib.MediaInfo_New.restype = ctypes.c_void_p
        lib.MediaInfo_Option.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
        ]
        lib.MediaInfo_Option.restype = ctypes.c_wchar_p
        lib.MediaInfo_Inform.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        lib.MediaInfo_Inform.restype = ctypes.c_wchar_p
        lib.MediaInfo_Open.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        lib.MediaInfo_Open.restype = ctypes.c_size_t
        lib.MediaInfo_Open_Buffer_Init.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint64,
            ctypes.c_uint64,
        ]
        lib.MediaInfo_Open_Buffer_Init.restype = ctypes.c_size_t
        lib.MediaInfo_Open_Buffer_Continue.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_size_t,
        ]
        lib.MediaInfo_Open_Buffer_Continue.restype = ctypes.c_size_t
        lib.MediaInfo_Open_Buffer_Continue_GoTo_Get.argtypes = [ctypes.c_void_p]
        lib.MediaInfo_Open_Buffer_Continue_GoTo_Get.restype = ctypes.c_uint64
        lib.MediaInfo_Open_Buffer_Finalize.argtypes = [ctypes.c_void_p]
        lib.MediaInfo_Open_Buffer_Finalize.restype = ctypes.c_size_t
        lib.MediaInfo_Delete.argtypes = [ctypes.c_void_p]
        lib.MediaInfo_Delete.restype = None
        lib.MediaInfo_Close.argtypes = [ctypes.c_void_p]
        lib.MediaInfo_Close.restype = None

    @staticmethod
    def _get_library_paths(*, os_is_nt: bool, library_file: str | None = None) -> tuple[str, ...]:
        library_paths: tuple[str, ...]
        if os_is_nt:
            library_paths = ("MediaInfo.dll",)
        elif sys.platform == "darwin":
            library_paths = ("libmediainfo.0.dylib", "libmediainfo.dylib")
        elif sys.platform == "android":
            # Shared libraries have no version suffix on Android
            library_paths = ("libmediainfo.so",)
        else:
            library_paths = ("libmediainfo.so.0",)
        if library_file == "system":
            return library_paths
        script_dir = Path(__file__).parent
        # Look for the library file in the script folder
        for library in library_paths:
            absolute_library_path = script_dir / library
            if absolute_library_path.is_file():
                # If we find it, don't try any other filename
                return (os.fspath(absolute_library_path),)
        if library_file == "bundled":
            msg = f"No bundled library found in {script_dir}"
            raise FileNotFoundError(msg)
        return library_paths

    @classmethod
    def _get_library(
        cls,
        library_file: str | None = None,
    ) -> tuple[ctypes.CDLL, Any, str, tuple[int, ...]]:
        os_is_nt = os.name in ("nt", "dos", "os2", "ce")
        lib_type = ctypes.WinDLL if os_is_nt else ctypes.CDLL  # type: ignore[attr-defined]
        if library_file in (None, "bundled", "system"):
            library_paths = cls._get_library_paths(os_is_nt=os_is_nt, library_file=library_file)
        else:
            library_paths = (library_file,)
        exceptions = []
        for library_path in library_paths:
            try:
                lib = lib_type(library_path)
                cls._define_library_prototypes(lib)
                # Without a handle, there might be problems when using concurrent threads
                # https://github.com/sbraz/pymediainfo/issues/76#issuecomment-574759621
                handle = lib.MediaInfo_New()
                version = lib.MediaInfo_Option(handle, "Info_Version", "")
                match = re.search(r"^MediaInfoLib - v(\S+)", version)
                if match:
                    lib_version_str = match.group(1)
                    lib_version = tuple(int(_) for _ in lib_version_str.split("."))
                else:
                    lib.MediaInfo_Close(handle)
                    lib.MediaInfo_Delete(handle)
                    msg = "Could not determine library version"
                    raise RuntimeError(msg)
            except OSError as exc:
                exceptions.append(str(exc))
            else:
                return (lib, handle, lib_version_str, lib_version)

        library_paths_str = ", ".join(library_paths)
        exceptions_str = ", ".join(exceptions)
        msg = f"Failed to load library from {library_paths_str} - {exceptions_str}"
        raise OSError(msg)

    @classmethod
    def can_parse(cls, library_file: str | None = None) -> bool:
        """
        Check whether media files can be analyzed using libmediainfo.

        :param str library_file: path to the libmediainfo library, ``"system"`` to only use
            the system library or ``"bundled"`` to only use the one bundled in the wheels.
            See :ref:`library_autodetection`.
        :rtype: bool
        """
        try:
            lib, handle = cls._get_library(library_file)[:2]
            lib.MediaInfo_Close(handle)
            lib.MediaInfo_Delete(handle)
        except Exception:  # noqa: BLE001
            return False
        return True

    @classmethod
    def get_library_version(cls, library_file: str | None = None) -> str:
        """
        Get the version of libmediainfo.

        :param str library_file: path to the libmediainfo library, ``"system"`` to only use
            the system library or ``"bundled"`` to only use the one bundled in the wheels.
            See :ref:`library_autodetection`.
        :rtype: str
        :raises OSError: if the library file could not be loaded.

        Examples:
            >>> pymediainfo.MediaInfo.get_library_version()
            '26.12'

        """
        lib, handle, lib_version_str = cls._get_library(library_file)[:3]
        lib.MediaInfo_Close(handle)
        lib.MediaInfo_Delete(handle)
        return lib_version_str

    @classmethod
    def get_library_path(cls, library_file: str | None = None) -> str:
        """
        Get the path of libmediainfo, as passed to :mod:`ctypes`.

        For the library bundled in the wheels, this is an absolute path. If ``library_file``
        is a path, this is that value. For a system library, this is only the file name, since
        the dynamic loader searches the standard paths for it.

        :param str library_file: path to the libmediainfo library, ``"system"`` to only use
            the system library or ``"bundled"`` to only use the one bundled in the wheels.
            See :ref:`library_autodetection`.
        :rtype: str
        :raises OSError: if the library file could not be loaded.

        Examples:
            By default, the bundled library is preferred over the system one:

            >>> pymediainfo.MediaInfo.get_library_path()  # if the bundled library exists
            '/home/user/.venv/lib/python3.14/site-packages/pymediainfo/libmediainfo.so.0'
            >>> pymediainfo.MediaInfo.get_library_path()  # if it doesn't
            'libmediainfo.so.0'

            To only use the bundled library or the system one:

            >>> pymediainfo.MediaInfo.get_library_path(library_file="bundled")
            '/home/user/.venv/lib/python3.14/site-packages/pymediainfo/libmediainfo.so.0'
            >>> pymediainfo.MediaInfo.get_library_path(library_file="system")
            'libmediainfo.so.0'

        """
        lib, handle = cls._get_library(library_file)[:2]
        lib.MediaInfo_Close(handle)
        lib.MediaInfo_Delete(handle)
        # _name is public: the underscore avoids clashes with the library's functions
        return lib._name  # noqa: SLF001

    # The method may be called with output=<str>, in which case it returns a str
    @overload
    @classmethod
    def parse(
        cls,
        filename: FileLike,
        *,
        library_file: str | None = None,
        cover_data: bool = False,
        encoding_errors: str = "strict",
        parse_speed: float = 0.5,
        full: bool = True,
        legacy_stream_display: bool = False,
        mediainfo_options: dict[str, str] | None = None,
        output: str,
        buffer_size: int | None = 64 * 1024,
    ) -> str: ...

    # Or it may be called with output=None, in which case it returns a MediaInfo object
    @overload
    @classmethod
    def parse(
        cls,
        filename: FileLike,
        *,
        library_file: str | None = None,
        cover_data: bool = False,
        encoding_errors: str = "strict",
        parse_speed: float = 0.5,
        full: bool = True,
        legacy_stream_display: bool = False,
        mediainfo_options: dict[str, str] | None = None,
        output: None = None,
        buffer_size: int | None = 64 * 1024,
    ) -> MediaInfo: ...

    @classmethod
    def parse(  # noqa: C901, PLR0912, PLR0913, PLR0915
        cls,
        filename: FileLike,
        *,
        library_file: str | None = None,
        cover_data: bool = False,
        encoding_errors: str = "strict",
        parse_speed: float = 0.5,
        full: bool = True,
        legacy_stream_display: bool = False,
        mediainfo_options: dict[str, str] | None = None,
        output: str | None = None,
        buffer_size: int | None = 64 * 1024,
    ) -> MediaInfo | str:
        """
        Analyze a media file using libmediainfo.

        .. note::
            Because of the way the underlying library works, this method should not
            be called simultaneously from multiple threads *with different parameters*.
            Doing so will cause inconsistencies or failures by changing
            library options that are shared across threads.

            ``output`` and ``full`` are exceptions and can differ between threads, unless
            ``output`` is ``"TimeCodeXML"`` or ``"Details"``, which also affect parsing.

        :param filename: path to the media file or file-like object which will be analyzed.
            A URL can also be used if libmediainfo was compiled with curl support. The library
            bundled in the Windows wheels also needs a ``libcurl.dll`` (or ``libcurl-x64.dll``
            with 64-bit Python) for the same architecture as Python, for example in a directory
            listed in ``PATH``. File-like objects don't need to be seekable, so pipes work too,
            but some information may be missing or wrong since MediaInfo can't seek or know the
            size.
        :param str library_file: path to the libmediainfo library, ``"system"`` to only use
            the system library or ``"bundled"`` to only use the one bundled in the wheels.
            See :ref:`library_autodetection`.
        :param bool cover_data: whether to retrieve cover data as base64.
        :param str encoding_errors: option to pass to :func:`str.encode`'s ``errors``
            parameter before parsing MediaInfo's XML output.
        :param float parse_speed: passed to the library as ``ParseSpeed``,
            this option takes values between 0 and 1.
            A higher value will yield more precise results in some cases
            but will also increase parsing time.
        :param bool full: display additional tags, including computer-readable values
            for sizes and durations, corresponds to the CLI's ``--Full``/``-f`` parameter.
        :param bool legacy_stream_display: display additional information about streams.
        :param dict mediainfo_options: additional options that will be passed to the
            ``MediaInfo_Option`` function, for example: ``{"Language": "raw"}``.
            Do not use this parameter when running the method simultaneously from multiple threads,
            it will trigger a reset of all options which will cause inconsistencies or failures.
        :param str output: custom output format for MediaInfo, corresponds to the CLI's
            ``--Output`` parameter. Setting this causes the method to
            return a ``str`` instead of a :class:`MediaInfo` object.

            Useful values include:
                * the empty ``str`` ``""`` (corresponds to the default
                  text output, obtained when running ``mediainfo`` with no
                  additional parameters)

                * ``"XML"``

                * ``"JSON"``

                * ``%``-delimited templates (see ``mediainfo --Info-Parameters``)
        :param int buffer_size: size of the buffer used to read the file, in bytes. This is only
            used when ``filename`` is a file-like object.
        :type filename: str, os.PathLike or an object with a ``read()`` method, see :data:`FileLike`
        :rtype: str if ``output`` is set.
        :rtype: :class:`MediaInfo` otherwise.
        :raises FileNotFoundError: if passed a non-existent file.
        :raises ValueError: if passed a file-like object opened in text mode.
        :raises OSError: if the library file could not be loaded.
        :raises RuntimeError: if parsing fails, this should not
            happen unless libmediainfo itself fails.

        Examples:
            >>> pymediainfo.MediaInfo.parse("tests/data/sample.mkv")
            <pymediainfo.MediaInfo object at 0x7fa83a3db240>

            >>> import json
            >>> mi = pymediainfo.MediaInfo.parse("tests/data/sample.mkv", output="JSON")
            >>> json.loads(mi)["media"]["track"][0]
            {'@type': 'General', 'TextCount': '1', 'FileExtension': 'mkv',
                'FileSize': '5904',  … }

        """
        lib, handle, lib_version_str, lib_version = cls._get_library(library_file)
        # The XML option was renamed starting with version 17.10
        xml_option = "OLDXML" if lib_version >= (17, 10) else "XML"
        # Cover_Data is not extracted by default since version 18.03
        # See https://github.com/MediaArea/MediaInfoLib/commit/d8fd88a1
        if lib_version >= (18, 3):
            lib.MediaInfo_Option(handle, "Cover_Data", "base64" if cover_data else "")
        lib.MediaInfo_Option(handle, "CharSet", "UTF-8")
        output_options = {
            "Inform": xml_option if output is None else output,
            "Complete": "1" if full else "",
        }
        # Some outputs, such as TimeCodeXML, must be set before parsing
        with _output_lock:
            for option_name, option_value in output_options.items():
                lib.MediaInfo_Option(handle, option_name, option_value)
        lib.MediaInfo_Option(handle, "ParseSpeed", str(parse_speed))
        lib.MediaInfo_Option(handle, "LegacyStreamDisplay", "1" if legacy_stream_display else "")
        if mediainfo_options is not None:
            if lib_version < (19, 9):
                warnings.warn(
                    f"This version of MediaInfo (v{lib_version_str}) does not support resetting "
                    "all options to their default values, passing it custom options is not "
                    "recommended and may result in unpredictable behavior, see "
                    "https://github.com/MediaArea/MediaInfoLib/issues/1128",
                    RuntimeWarning,
                    # Report the warning at the caller of parse(), which only works as long as
                    # it is raised here, see test_old_library_warning_location(). Once Python
                    # 3.12 is the oldest supported version, use skip_file_prefixes instead.
                    stacklevel=2,
                )
            for option_name, option_value in mediainfo_options.items():
                lib.MediaInfo_Option(handle, option_name, option_value)
        if hasattr(filename, "read"):  # We have a file-like object, use the buffer protocol:
            # mypy can't rule out a str or PathLike with a read() method, and we can't use
            # SupportsRead because it has no seek() or tell(), which are tried below. This
            # cast is only for mypy: FileLike doesn't actually require a BinaryIO.
            filename = cast("BinaryIO", filename)
            # Some file-like objects do not have a mode
            if "b" not in getattr(filename, "mode", "b"):
                msg = "File should be opened in binary mode"
                raise ValueError(msg)
            try:
                filename.seek(0, 2)
                file_size = filename.tell()
                filename.seek(0)
                seekable = True
            # Streams such as pipes raise io.UnsupportedOperation, an OSError
            except (AttributeError, OSError):
                # Tell MediaInfo that the size is unknown, like the default size it uses
                # when it reads stdin
                # https://github.com/MediaArea/MediaInfoLib/blob/v26.10/Source/MediaInfo/MediaInfo_Internal.h#L63
                file_size = ctypes.c_uint64(-1).value
                seekable = False
            if buffer_size is None:
                # read() takes an int, and -1 reads until EOF
                buffer_size = -1
            lib.MediaInfo_Open_Buffer_Init(handle, file_size, 0)
            while True:
                buffer = filename.read(buffer_size)
                if buffer:
                    # https://github.com/MediaArea/MediaInfoLib/blob/v20.09/Source/MediaInfo/File__Analyze.h#L1429
                    # 4th bit = finished
                    if lib.MediaInfo_Open_Buffer_Continue(handle, buffer, len(buffer)) & 0x08:
                        break
                    # Like MediaInfo when it reads stdin, ignore seek requests from
                    # non-seekable streams: it skips data until the requested position, or
                    # drops the rest after a backward seek request
                    # https://github.com/MediaArea/MediaInfoLib/blob/v26.10/Source/MediaInfo/MediaInfo_Internal.cpp#L1473
                    # https://github.com/MediaArea/MediaInfoLib/blob/v26.10/Source/MediaInfo/File__Analyze.cpp#L1070-L1079
                    if not seekable:
                        continue
                    # Ask MediaInfo if we need to seek
                    seek = lib.MediaInfo_Open_Buffer_Continue_GoTo_Get(handle)
                    # https://github.com/MediaArea/MediaInfoLib/blob/v20.09/Source/MediaInfoDLL/MediaInfoJNI.cpp#L127
                    if seek != ctypes.c_uint64(-1).value:
                        filename.seek(seek)
                        # Inform MediaInfo we have sought
                        lib.MediaInfo_Open_Buffer_Init(handle, file_size, filename.tell())
                else:
                    break
            lib.MediaInfo_Open_Buffer_Finalize(handle)
        else:  # We have a filename, simply pass it:
            filename = os.fspath(filename)
            # If an error occurred
            if lib.MediaInfo_Open(handle, filename) == 0:
                lib.MediaInfo_Close(handle)
                lib.MediaInfo_Delete(handle)
                # If filename doesn't look like a URL and doesn't exist
                # os.path.exists() is used since Path.exists() raises PermissionError
                # before Python 3.14 instead of returning False
                if "://" not in filename and not os.path.exists(filename):  # noqa: PTH110
                    raise FileNotFoundError(filename)
                # We ran into another kind of error
                msg = f"An error occurred while opening {filename} with libmediainfo"
                raise RuntimeError(msg)
        with _output_lock:
            # Another thread may have changed the output options during parsing, so set them
            # again. Don't do it with mediainfo_options, which can override them.
            if mediainfo_options is None:
                for option_name, option_value in output_options.items():
                    lib.MediaInfo_Option(handle, option_name, option_value)
            info: str = lib.MediaInfo_Inform(handle, 0)
        # Reset all options to their defaults so that they aren't
        # retained when the parse method is called several times
        # https://github.com/MediaArea/MediaInfoLib/issues/1128
        # Do not call it when it is not required because it breaks threads
        # https://github.com/sbraz/pymediainfo/issues/76#issuecomment-575245093
        if mediainfo_options is not None and lib_version >= (19, 9):
            lib.MediaInfo_Option(handle, "Reset", "")
        # Delete the handle
        lib.MediaInfo_Close(handle)
        lib.MediaInfo_Delete(handle)
        if output is None:
            return cls(info, encoding_errors)
        return info

    def to_data(self) -> dict[str, Any]:
        """
        Return a dict representation of the object's :py:class:`Tracks <Track>`.

        :rtype: dict
        """
        return {"tracks": [_.to_data() for _ in self.tracks]}

    def to_json(self) -> str:
        """
        Return a JSON representation of the object's :py:class:`Tracks <Track>`.

        :rtype: str
        """
        return json.dumps(self.to_data())
