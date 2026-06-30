"""Read the same catalog stamps in batches on filesystems that support it."""

import ctypes
import os
import struct
import sys
from time import monotonic


# Darwin sys/attr.h and sys/vnode.h. These records are packed on 4-byte boundaries.
_NAME = 0x00000001
_OBJTYPE = 0x00000008
_MODTIME = 0x00000400
_RETURNED_ATTRS = 0x80000000
_DATALENGTH = 0x00000200
_VREG = 1
_ATTRLIST = struct.pack("=HH5I", 5, 0, _NAME | _OBJTYPE | _MODTIME | _RETURNED_ATTRS, 0, 0, _DATALENGTH, 0)


def _bulk_stamps(directory, stamp):
    """Use one APFS directory read for names, mtimes and sizes of regular files."""
    bulk = ctypes.CDLL(None, use_errno=True).getattrlistbulk
    bulk.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong]
    bulk.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(128 * 1024)
    rows = []
    stat_seconds = 0.0
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        while True:
            count = bulk(fd, _ATTRLIST, buffer, len(buffer), 0)
            if count < 0:
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error), directory)
            if count == 0:
                return rows, stat_seconds
            offset = 0
            for _ in range(count):
                length, common, _, _, files, _ = struct.unpack_from("=6I", buffer, offset)
                if not length or not common & _NAME:
                    raise ValueError("Incomplete bulk directory entry")
                name_ref = offset + 24
                relative, size = struct.unpack_from("=iI", buffer, name_ref)
                name = os.fsdecode(buffer[name_ref + relative:name_ref + relative + size - 1])
                offset += length
                if not name.endswith(".json"):
                    continue
                path = directory / name
                if common & (_OBJTYPE | _MODTIME) == (_OBJTYPE | _MODTIME) and files & _DATALENGTH:
                    kind, seconds, nanos, file_bytes = struct.unpack_from("=Iqqq", buffer, name_ref + 8)
                    if kind == _VREG:
                        rows.append((str(path), seconds * 1_000_000_000 + nanos, file_bytes))
                        continue
                started = monotonic()
                rows.append(stamp(path))
                stat_seconds += monotonic() - started
    finally:
        os.close(fd)


def directory_stamps(directory, stamp):
    started = monotonic()
    if sys.platform == "darwin" and sys.maxsize > 2**32:
        try:
            rows, stat_seconds = _bulk_stamps(directory, stamp)
        except (OSError, ValueError, AttributeError):
            pass
        else:
            return rows, {"paths": len(rows), "bulk_seconds": round(monotonic() - started - stat_seconds, 3),
                          "stat_seconds": round(stat_seconds, 3)}
    paths = list(directory.glob("*.json"))
    listed = monotonic()
    rows = [stamp(path) for path in paths]
    return rows, {"paths": len(rows), "glob_seconds": round(listed - started, 3),
                  "stat_seconds": round(monotonic() - listed, 3)}
