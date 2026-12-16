"""Type stub for the part of rapidgzip that mzmlpy uses.

rapidgzip ships only a compiled extension module, with no ``.pyi`` stub and no ``py.typed``, so a
type checker cannot see inside it. This declares the one class mzmlpy uses, with only the
members it calls. At runtime ``RapidgzipFile`` subclasses ``io.RawIOBase`` (rapidgzip 0.16.2).
"""

import io
import os
from typing import IO

class RapidgzipFile(io.RawIOBase):
    def __init__(self, filename: str | os.PathLike[str] | IO[bytes], parallelization: int = ...) -> None: ...
    def import_index(self, file: str | IO[bytes]) -> None: ...
    def export_index(self, file: str | IO[bytes]) -> None: ...
