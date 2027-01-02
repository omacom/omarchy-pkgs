#!/usr/bin/env python3
"""Pure-Python zero-dependency ASAR reader/patcher/writer for Granola.

Reads an Electron ASAR archive, applies Granola's Linux compatibility patches
to packed entries with strict match-count assertions, updates offsets, sizes,
and SHA-256 block integrity metadata, and writes a spec-compliant 4-byte-aligned
Pickle ASAR archive atomically.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import sys
import tempfile
from pathlib import Path

BLOCK_SIZE = 4 * 1024 * 1024

RENDERER_PLATFORM_OLD = "?`Windows`:window.electron.platform"
RENDERER_PLATFORM_NEW = "?`Windows`:`Windows`"

MAIN_PLATFORM_OLD = 'process.platform === "win32" ? "Windows" : process.platform;'
MAIN_PLATFORM_NEW = 'process.platform === "win32" ? "Windows" : "Windows";'

LOOPBACK_OLD = (
    ': t({ audio: {\n'
    '\t\t\tname: "All loopback devices",\n'
    '\t\t\tid: "loopbackAllDevices"\n'
    '\t\t} });'
)
LOOPBACK_NEW = ': t({ audio: "loopback" });'

ICON_OLD = 'O(Tre, "favicon.ico")'
ICON_NEW = 'O(yQ, "mac-icon.png")'

START_HIDDEN_OLD = '!q.isPackaged && process.env.GRANOLA_START_WINDOW_HIDDEN === "1"'
START_HIDDEN_NEW = (
    '(process.env.GRANOLA_START_HIDDEN === "1" || '
    'process.env.GRANOLA_START_WINDOW_HIDDEN === "1")'
)

SECOND_INSTANCE_ANCHOR = (
    'q.on("second-instance", async (e, t) => {\n'
    '\tif (fLt(t)) return;\n'
    '\tlet n = WPt(t), r = n && lLt(n) ? n : null;\n'
    '\tG("info", "second-instance", { has_deep_link: !!r }), await P$();\n'
    '\tlet i = Kr();\n'
    '\ti?.isMinimized() && i.restore(), r && NQ(r);\n'
    '});'
)

STARTUP_DEEPLINK_OLD = "fLt(process.argv),"
STARTUP_DEEPLINK_NEW = (
    "(fLt(process.argv) || (() => { "
    "let e = WPt(process.argv); "
    "e && lLt(e) && ("
    "yr && !yr.isDestroyed() && (yr.isVisible() ? P$() : yr.once(\"ready-to-show\", () => P$())), "
    "NQ(e)); "
    "})()),"
)

_ID = r"[A-Za-z_$][\w$]*"
OAUTH_GUARD_RE = re.compile(
    rf"(case[`'\"]login-complete[`'\"]:\{{[^;\n]{{1,200}};)"
    rf"if\((!{_ID}\({_ID},\{{isLoginInProgressRoute:{_ID},calendarError:{_ID}\}}\))\)"
    rf"(\{{[^\n]{{1,200}}[`'\"]login-complete-ignored-not-on-login-in-progress[`'\"][^\n]{{1,120}}break\}}"
    rf"[^\n]{{1,200}}\({_ID}\|\|{_ID}\.data\.inAppCalendarLinking\|\|!({_ID})\|\|{_ID}\))"
)


def _replace_oauth_guard(match: re.Match[str]) -> str:
    prefix, cond, suffix, user_var = match.groups()
    return f"{prefix}if({user_var}&&{cond}){suffix}"

NUB_DRAG_PRELUDE = (
    'import { createRequire as __omarchyCreateRequire } from "node:module"; '
    '__omarchyCreateRequire(import.meta.url)("/usr/lib/granola/nub-drag.js");\n'
)


def compute_integrity(content: bytes) -> dict:
    file_hash = hashlib.sha256(content).hexdigest()
    if not content:
        blocks = [file_hash]
    else:
        blocks = [
            hashlib.sha256(content[i : i + BLOCK_SIZE]).hexdigest()
            for i in range(0, len(content), BLOCK_SIZE)
        ]
    return {
        "algorithm": "SHA256",
        "hash": file_hash,
        "blockSize": BLOCK_SIZE,
        "blocks": blocks,
    }


def read_asar(path: Path) -> tuple[dict, bytes, int]:
    raw = path.read_bytes()
    if len(raw) < 16:
        raise RuntimeError(f"{path}: truncated ASAR header ({len(raw)} bytes)")
    outer_size, header_size, payload_size, json_len = struct.unpack_from("<4I", raw, 0)
    if outer_size != 4:
        raise RuntimeError(f"{path}: unexpected outer pickle size {outer_size}")
    if header_size != payload_size + 4:
        raise RuntimeError(
            f"{path}: inconsistent pickle sizes (header={header_size}, payload={payload_size})"
        )
    data_offset = 8 + header_size
    if data_offset > len(raw) or 16 + json_len > data_offset:
        raise RuntimeError(f"{path}: header extends past archive bounds")
    meta = json.loads(raw[16 : 16 + json_len].decode("utf-8"))
    return meta, raw, data_offset


def write_asar(path: Path, meta: dict, chunks: list[bytes]) -> None:
    json_bytes = json.dumps(meta, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    json_len = len(json_bytes)
    padded_len = (json_len + 3) & ~3
    padding = b"\x00" * (padded_len - json_len)
    payload_size = 4 + padded_len
    header_size = 4 + payload_size
    header = struct.pack("<4I", 4, header_size, payload_size, json_len)

    fd, tmp_name = tempfile.mkstemp(prefix=".patch-asar-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(header)
            f.write(json_bytes)
            f.write(padding)
            for chunk in chunks:
                f.write(chunk)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def iter_packed_files(node: dict, prefix: str = ""):
    for name, entry in node.get("files", {}).items():
        rel = f"{prefix}/{name}" if prefix else name
        if "files" in entry:
            yield from iter_packed_files(entry, rel)
        elif "link" in entry or entry.get("unpacked"):
            continue
        else:
            yield rel, entry


def replace_exact(text: str, old: str, new: str, expected: int, label: str) -> str:
    count = text.count(old)
    if count != expected:
        raise RuntimeError(
            f"{label}: expected {expected} match(es), found {count}; "
            "Granola's bundler output may have changed"
        )
    return text.replace(old, new)


def patch_asar(asar_path: Path) -> None:
    meta, raw, data_offset = read_asar(asar_path)

    counts = {
        "renderer_platform_total": 0,
        "renderer_platform_primary": 0,
        "renderer_platform_brief_email": 0,
        "main_platform": 0,
        "loopback": 0,
        "main_icon": 0,
        "start_hidden": 0,
        "startup_deeplink": 0,
        "oauth_guard": 0,
        "nub_drag_prelude": 0,
    }
    renderer_platform_files: dict[str, int] = {}
    saw_main = False

    new_chunks: list[bytes] = []
    offset = 0

    for rel, entry in iter_packed_files(meta):
        old_off = int(entry["offset"])
        old_size = int(entry["size"])
        start = data_offset + old_off
        end = start + old_size
        if end > len(raw):
            raise RuntimeError(f"{rel}: packed range [{start}:{end}] exceeds archive size {len(raw)}")
        content = raw[start:end]
        modified = False

        if rel == "dist-electron/main/index.js":
            saw_main = True
            text = content.decode("utf-8")

            if "__omarchyCreateRequire" in text:
                raise RuntimeError(f"{rel}: nub-drag prelude already present")

            text = replace_exact(
                text, MAIN_PLATFORM_OLD, MAIN_PLATFORM_NEW, 1, "main platform fallback"
            )
            counts["main_platform"] += 1

            text = replace_exact(
                text, LOOPBACK_OLD, LOOPBACK_NEW, 1, "Linux loopback audio fallback"
            )
            counts["loopback"] += 1

            text = replace_exact(
                text, ICON_OLD, ICON_NEW, 1, "main window icon path"
            )
            counts["main_icon"] += 1

            text = replace_exact(
                text, START_HIDDEN_OLD, START_HIDDEN_NEW, 1, "packaged start-hidden flag"
            )
            counts["start_hidden"] += 1

            if text.count(SECOND_INSTANCE_ANCHOR) != 1:
                raise RuntimeError(
                    "second-instance deep-link anchor not found once; "
                    "Granola's bundler output may have changed"
                )
            text = replace_exact(
                text, STARTUP_DEEPLINK_OLD, STARTUP_DEEPLINK_NEW, 1, "startup deep-link handler"
            )
            counts["startup_deeplink"] += 1

            text = NUB_DRAG_PRELUDE + text
            counts["nub_drag_prelude"] += 1

            content = text.encode("utf-8")
            modified = True

        elif rel.startswith("dist-app/assets/") and rel.endswith(".js"):
            fname = rel.rsplit("/", 1)[-1]
            text = content.decode("utf-8")
            changed = False

            n_plat = text.count(RENDERER_PLATFORM_OLD)
            if n_plat:
                text = text.replace(RENDERER_PLATFORM_OLD, RENDERER_PLATFORM_NEW)
                counts["renderer_platform_total"] += n_plat
                renderer_platform_files[fname] = n_plat
                if fname.startswith("primary-"):
                    counts["renderer_platform_primary"] += n_plat
                elif fname.startswith("useBriefEmailConnector-"):
                    counts["renderer_platform_brief_email"] += n_plat
                changed = True

            if fname.startswith("primary-"):
                text, n_oauth = OAUTH_GUARD_RE.subn(_replace_oauth_guard, text)
                if n_oauth:
                    counts["oauth_guard"] += n_oauth
                    changed = True

            if changed:
                content = text.encode("utf-8")
                modified = True

        entry["offset"] = str(offset)
        entry["size"] = len(content)
        if modified:
            entry["integrity"] = compute_integrity(content)
        new_chunks.append(content)
        offset += len(content)

    if not saw_main:
        raise RuntimeError("dist-electron/main/index.js not found in ASAR archive")

    if (
        counts["renderer_platform_total"] != 3
        or counts["renderer_platform_primary"] != 2
        or counts["renderer_platform_brief_email"] != 1
    ):
        raise RuntimeError(
            "renderer platform fallback mismatch: expected 3 total "
            "(2 in primary-*.js, 1 in useBriefEmailConnector-*.js), "
            f"got {counts['renderer_platform_total']} across {renderer_platform_files}"
        )

    if counts["oauth_guard"] != 1:
        raise RuntimeError(
            f"OAuth login-complete route guard: expected 1 match in dist-app/assets/primary-*.js, "
            f"found {counts['oauth_guard']}"
        )

    write_asar(asar_path, meta, new_chunks)
    print(
        "patched app.asar: "
        f"renderer_platform={counts['renderer_platform_total']} {renderer_platform_files}, "
        f"main_platform={counts['main_platform']}, "
        f"loopback={counts['loopback']}, "
        f"main_icon={counts['main_icon']}, "
        f"start_hidden={counts['start_hidden']}, "
        f"startup_deeplink={counts['startup_deeplink']}, "
        f"oauth_guard={counts['oauth_guard']}, "
        f"nub_drag_prelude={counts['nub_drag_prelude']}"
    )


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {argv[0]} <path/to/app.asar>", file=sys.stderr)
        return 2
    try:
        patch_asar(Path(argv[1]))
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
