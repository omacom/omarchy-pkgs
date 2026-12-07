#!/usr/bin/env python3
"""Print the ECMA-182 CRC-64 (Alibaba OSS x-oss-hash-crc64ecma) of a file."""
import ctypes
import ctypes.util
import sys

lib = ctypes.CDLL(ctypes.util.find_library("lzma") or "liblzma.so.5")
lib.lzma_crc64.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint64]
lib.lzma_crc64.restype = ctypes.c_uint64

crc = 0
with open(sys.argv[1], "rb") as fh:
    while chunk := fh.read(1 << 20):
        crc = lib.lzma_crc64(chunk, len(chunk), crc)
print(crc)
