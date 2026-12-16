"""Random-access mzML reader for gzip-compressed files using rapidgzip."""

import io
import json
import logging
from collections import OrderedDict
from io import TextIOWrapper
from pathlib import Path
from re import Pattern
from typing import TYPE_CHECKING, BinaryIO, TextIO, cast

if TYPE_CHECKING:
    # Type checkers see the class (typings/rapidgzip.pyi); at runtime it is None without the extra.
    from rapidgzip import RapidgzipFile
else:
    try:
        from rapidgzip import RapidgzipFile
    except ImportError:
        RapidgzipFile = None

from ..errors import MzmlOffsetIndexError
from ..util import (
    atomic_write_path,
    cache_is_current,
    rapidgzip_threads,
    source_signature,
    write_cache_signature,
)
from .standardMzml import AbstractRandomAccessMzml

logger = logging.getLogger(__name__)


def has_cached_indexes(path: str) -> bool:
    """Return whether rapidgzip and mzML sidecars are installed, complete, and current."""
    if RapidgzipFile is None or not path.endswith((".gz", ".igz")):
        return False
    gzip_index_path = path + "idx"
    mzml_index_path = str(Path(path).with_suffix("")) + "idx"
    return cache_is_current(gzip_index_path, path) and cache_is_current(mzml_index_path, path)


class _NonClosingBinaryWrapper(io.RawIOBase):
    """Wrapper around a binary file handle that ignores close().

    Used to share a single RapidgzipFile across multiple callers that
    each expect to close their own handle.
    """

    def __init__(self, fh: io.RawIOBase) -> None:
        self._fh = fh

    def read(self, size: int = -1) -> bytes:
        return self._fh.read(size)

    # Narrower than RawIOBase.readinto (any writable buffer): only bytearray slicing is used here.
    def readinto(self, b: bytearray) -> int:  # ty: ignore[incompatible-method-override]
        data = self._fh.read(len(b))
        n = len(data)
        b[:n] = data
        return n

    def readline(self, size: int | None = -1, /) -> bytes:
        return self._fh.readline(-1 if size is None else size)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, pos: int, whence: int = 0) -> int:
        return self._fh.seek(pos, whence)

    def tell(self) -> int:
        return self._fh.tell()

    def close(self) -> None:
        pass  # Don't close the shared handle


class IndexedGzip(AbstractRandomAccessMzml):
    """Random-access mzML reader for gzip files using rapidgzip.

    Uses the ``rapidgzip`` library to provide seekable access to the
    decompressed content of a ``.mzML.gz`` file without extracting to disk.
    Rapidgzip supports parallel decompression for faster index building.

    With ``write_sidecars=True`` (``gzip_mode="indexed"``) two index files are cached alongside the
    ``.gz`` file:

    - ``.gzidx`` — the gzip seek-point index (for seeking in compressed data)
    - ``.mzidx`` — the mzML spectrum/chromatogram byte-offset index

    On first open both indices are built and saved. On subsequent opens they
    are loaded directly, making startup nearly instant with no file parsing.

    With ``write_sidecars=False`` (``gzip_mode="auto"``) nothing is written: current sidecars are
    read if they exist, and any missing index is built in memory for this reader only.

    A persistent binary file handle is reused for all random-access
    operations to avoid the overhead of repeatedly opening handles.

    Args:
        path: Path to the gzip-compressed mzML file.
        encoding: Character encoding of the XML content.
        build_index_from_scratch: Build the mzML index by scanning the file
            instead of reading the footer index section.
        index_regex: Optional regex for custom index building.
        write_sidecars: Save built indexes next to the file. When False, never write any file.
    """

    def __init__(
        self,
        path: str,
        encoding: str,
        build_index_from_scratch: bool = False,
        index_regex: Pattern[bytes] | None = None,
        write_sidecars: bool = True,
    ) -> None:
        if RapidgzipFile is None:
            raise ImportError(
                "rapidgzip is required for gzip_mode='indexed'. Install it with: pip install mzmlpy[rapidgzip]"
            )
        self.path: str = path
        self._write_sidecars: bool = write_sidecars
        # Seek-point index kept in memory when sidecars are not written (None: use the file).
        self._gzip_index_bytes: bytes | None = None
        self._gzip_index_path: str = path + "idx"  # e.g. data.mzML.gzidx
        self._mzml_index_path: str = str(Path(path).with_suffix("")) + "idx"  # e.g. data.mzMLidx

        self._ensure_gzip_index()

        # Persistent binary handle reused by get_binary_file_handler().
        self._binary_fh: RapidgzipFile = self._open_indexed()

        # If base construction (opening the text handle / building the index) fails, close the
        # persistent binary handle so its rapidgzip worker threads do not linger until shutdown.
        try:
            super().__init__(encoding, build_index_from_scratch, index_regex)
        except BaseException:
            self._binary_fh.close()
            raise

    # -- gzip seek index ---------------------------------------------------

    def _ensure_gzip_index(self, force: bool = False) -> None:
        """Load existing .gzidx or build and save one."""
        if not force and cache_is_current(self._gzip_index_path, self.path):
            logger.debug("Using cached gzip index: %s", self._gzip_index_path)
            return

        logger.debug("Building gzip index for: %s", self.path)
        if not self._write_sidecars:
            with RapidgzipFile(self.path, parallelization=rapidgzip_threads()) as f:
                f.seek(0, 2)
                buffer = io.BytesIO()
                f.export_index(buffer)
            self._gzip_index_bytes = buffer.getvalue()
            return
        # Atomic write so an interrupted build never leaves a truncated index that the currency
        # check would later trust.
        signature = source_signature(self.path)
        with atomic_write_path(self._gzip_index_path) as tmp_path:
            with RapidgzipFile(self.path, parallelization=rapidgzip_threads()) as f:
                # Seek to end to force full decompression and index building
                f.seek(0, 2)
                f.export_index(tmp_path)
        write_cache_signature(self._gzip_index_path, self.path, signature)
        logger.debug("Saved gzip index to: %s", self._gzip_index_path)

    def _import_index(self, fh: RapidgzipFile) -> None:
        if self._gzip_index_bytes is not None:
            fh.import_index(io.BytesIO(self._gzip_index_bytes))
        else:
            fh.import_index(self._gzip_index_path)

    def _open_indexed(self) -> RapidgzipFile:
        """Open a new RapidgzipFile with the seek index (sidecar or in memory)."""
        fh = RapidgzipFile(self.path, parallelization=rapidgzip_threads())
        try:
            self._import_index(fh)
        except Exception:
            fh.close()
            self._ensure_gzip_index(force=True)
            fh = RapidgzipFile(self.path, parallelization=rapidgzip_threads())
            try:
                self._import_index(fh)
            except BaseException:
                fh.close()
                raise
        return fh

    # -- mzML spectrum/chromatogram index ----------------------------------

    def _build_index(self, from_scratch: bool = False) -> None:
        """Build or load the mzML spectrum/chromatogram offset index.

        Overrides the base class to check for a cached ``.mzidx`` JSON file
        first. If present and current, loads offsets directly. Otherwise
        delegates to the base class to parse the file, then caches the result.
        """
        if not from_scratch and cache_is_current(self._mzml_index_path, self.path):
            try:
                self._load_mzml_index()
                self._finalize_index()
                return
            except (OSError, ValueError, KeyError, TypeError):
                logger.warning("Rebuilding invalid mzML sidecar for %s", self.path)
                self.spectrum_offsets.clear()
                self.chromatogram_offsets.clear()

        # Delegate to base class to parse offsets from the file
        signature = source_signature(self.path)
        super()._build_index(from_scratch=from_scratch)
        if self._write_sidecars:
            self._save_mzml_index(signature)

    def _load_mzml_index(self) -> None:
        """Load cached mzML offsets from the .mzidx JSON file."""
        logger.debug("Using cached mzML index: %s", self._mzml_index_path)
        with open(self._mzml_index_path) as f:
            data = json.load(f)

        self.spectrum_offsets = OrderedDict(data["spectrum_offsets"])
        self.chromatogram_offsets = OrderedDict(data["chromatogram_offsets"])
        if len(self.spectrum_offsets) != len(data["spectrum_offsets"]) or len(self.chromatogram_offsets) != len(
            data["chromatogram_offsets"]
        ):
            raise MzmlOffsetIndexError("Duplicate IDs in cached mzML index")
        expected_spectra = self._header[1]
        if expected_spectra is not None and len(self.spectrum_offsets) != expected_spectra:
            raise MzmlOffsetIndexError("Cached spectrum count does not match the file")

    def _save_mzml_index(self, expected_source: str | None = None) -> None:
        """Save mzML offsets to the .mzidx JSON file."""
        data = {
            "spectrum_offsets": list(self.spectrum_offsets.items()),
            "chromatogram_offsets": list(self.chromatogram_offsets.items()),
        }
        with atomic_write_path(self._mzml_index_path) as tmp_path, open(tmp_path, "w") as f:
            json.dump(data, f)
        write_cache_signature(self._mzml_index_path, self.path, expected_source)
        logger.debug("Saved mzML index to: %s", self._mzml_index_path)

    # -- file handlers -----------------------------------------------------

    def get_binary_file_handler(self) -> BinaryIO:
        """Return a seekable binary view over the persistent decompressed handle."""
        return cast(BinaryIO, _NonClosingBinaryWrapper(self._binary_fh))

    def get_file_handler(self, encoding: str) -> TextIO:
        """Return a seekable text file handler over the decompressed gzip content."""
        return TextIOWrapper(cast(BinaryIO, self._open_indexed()), encoding=encoding)

    def close(self) -> None:
        """Close file handlers."""
        super().close()
        self._binary_fh.close()
