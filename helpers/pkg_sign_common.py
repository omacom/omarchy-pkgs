"""Shared stdlib helpers for detached package signing (EFI and kernel modules)."""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

SIZE_LINE_RE = re.compile(r"^size = ([0-9]+)$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SHA512_RE = re.compile(r"^[0-9a-f]{128}$")
MD5_RE = re.compile(r"^[0-9a-f]{32}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
PAX_STANDARD_FIELDS = frozenset({"path", "linkpath", "size", "uid", "gid", "uname", "gname"})
TAR_EOF_BYTES = 1024
SIGNER_AUDIENCE = "omarchy-signer"
BUILD_PR_WORKFLOW = ".github/workflows/build-pr.yml"
PUBLISH_WORKFLOW = ".github/workflows/publish.yml"
SIGNING_TARGETS_PATH = Path(__file__).resolve().parent / "signing-targets.json"


class VerifyError(Exception):
    """Raised when a package, payload, or detached signature fails verification."""


def _require_nonempty_str_fields(path: Path, section: str, entry: object, fields: tuple[str, ...]) -> dict[str, str]:
    if not isinstance(entry, dict):
        raise VerifyError(f"{path}: invalid {section} entry {entry!r}")
    out: dict[str, str] = {}
    for field in fields:
        val = entry.get(field)
        if not isinstance(val, str) or not val:
            raise VerifyError(f"{path}: invalid {section} entry {entry!r}")
        out[field] = val
    return out


def load_signing_targets(
    path: Path = SIGNING_TARGETS_PATH,
) -> tuple[dict[tuple[str, str], re.Pattern[str]], dict[tuple[str, str], dict[str, str]]]:
    """Load and validate EFI and kernel module signing targets from signing-targets.json."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VerifyError(f"failed to load signing targets {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise VerifyError(f"{path}: expected JSON object")

    for section in ("efi", "aarch64_efi_chain", "modules"):
        if not isinstance(raw.get(section), list) or not raw[section]:
            raise VerifyError(f"{path}: {section} must be a non-empty list")

    chain: set[str] = set()
    for pkg in raw["aarch64_efi_chain"]:
        if not isinstance(pkg, str) or not pkg or pkg in chain:
            raise VerifyError(f"{path}: invalid or duplicate aarch64_efi_chain entry {pkg!r}")
        chain.add(pkg)

    efi: dict[tuple[str, str], re.Pattern[str]] = {}
    for entry in raw["efi"]:
        rec = _require_nonempty_str_fields(path, "efi", entry, ("package", "arch", "path_re"))
        key = (rec["package"], rec["arch"])
        if key in efi:
            raise VerifyError(f"{path}: duplicate efi target {key!r}")
        try:
            efi[key] = re.compile(rec["path_re"])
        except re.error as exc:
            raise VerifyError(f"{path}: invalid efi regex {rec['path_re']!r}: {exc}") from exc

    modules: dict[tuple[str, str], dict[str, str]] = {}
    for entry in raw["modules"]:
        rec = _require_nonempty_str_fields(
            path, "modules", entry, ("package", "arch", "kernel_dir", "kernel_pkg", "headers_pkg")
        )
        key = (rec["package"], rec["arch"])
        if key in modules:
            raise VerifyError(f"{path}: duplicate modules target {key!r}")
        modules[key] = {k: rec[k] for k in ("kernel_dir", "kernel_pkg", "headers_pkg")}

    return efi, modules

def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha512_hex(data: bytes) -> str:
    return hashlib.sha512(data).hexdigest()


def md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


def update_pkginfo(raw_pkginfo: bytes, size_delta: int) -> bytes:
    try:
        text = raw_pkginfo.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerifyError(f"invalid UTF-8 in .PKGINFO: {exc}") from exc
    lines = text.splitlines(keepends=True)
    size_lines = [i for i, line in enumerate(lines) if "=" in line and line.split("=", 1)[0].strip() == "size"]
    if len(size_lines) != 1:
        raise VerifyError(f"expected exactly 1 size line in .PKGINFO, found {len(size_lines)}")
    idx = size_lines[0]
    m = SIZE_LINE_RE.match(lines[idx].rstrip("\n"))
    if not m:
        raise VerifyError(f"malformed size line in .PKGINFO: {lines[idx]!r}")
    new_size = int(m.group(1)) + size_delta
    if new_size < 0:
        raise VerifyError("negative size in .PKGINFO")
    ending = "\n" if lines[idx].endswith("\n") else ""
    lines[idx] = f"size = {new_size}{ending}"
    return "".join(lines).encode("utf-8")


def update_mtree(
    raw_mtree_gz: bytes,
    updates: dict[str, tuple[int, str, str, int, str, str]],
) -> bytes:
    """Update exact ./<path> size, sha256digest, and optional md5digest lines in gzipped .MTREE."""
    try:
        text = gzip.decompress(raw_mtree_gz).decode("utf-8")
    except Exception as exc:
        raise VerifyError(f"cannot decompress/decode .MTREE: {exc}") from exc

    seen: set[str] = set()
    out_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        ending = line[len(body) :]
        parts = re.split(r"([ \t]+)", body) if body else []
        entry = parts[0] if parts else ""
        if entry.startswith("./") and entry[2:] in updates:
            rel = entry[2:]
            if rel in seen:
                raise VerifyError(f"duplicate .MTREE entry for {rel}")
            seen.add(rel)
            old_sz, old_sha, old_md5, new_sz, new_sha, new_md5 = updates[rel]

            size_idxs: list[int] = []
            sha_idxs: list[int] = []
            md5_idxs: list[int] = []
            for idx in range(2, len(parts), 2):
                tok = parts[idx]
                if not tok:
                    continue
                key, sep, _ = tok.partition("=")
                if key in ("size", "sha256digest", "md5digest") and not sep:
                    raise VerifyError(f"malformed .MTREE attribute {tok!r} for {rel}")
                if not sep:
                    continue
                if key == "size":
                    size_idxs.append(idx)
                elif key == "sha256digest":
                    sha_idxs.append(idx)
                elif key == "md5digest":
                    md5_idxs.append(idx)

            if len(size_idxs) != 1 or parts[size_idxs[0]] != f"size={old_sz}":
                raise VerifyError(f".MTREE size attribute invalid or mismatched for {rel}")
            if len(sha_idxs) != 1:
                raise VerifyError(f".MTREE sha256digest attribute missing or duplicated for {rel}")
            sha_val = parts[sha_idxs[0]].partition("=")[2]
            if not SHA256_RE.match(sha_val) or sha_val != old_sha:
                raise VerifyError(f".MTREE sha256digest invalid or mismatched for {rel}")
            if len(md5_idxs) > 1:
                raise VerifyError(f".MTREE duplicate md5digest attribute for {rel}")
            if len(md5_idxs) == 1:
                md5_val = parts[md5_idxs[0]].partition("=")[2]
                if not MD5_RE.match(md5_val) or md5_val != old_md5:
                    raise VerifyError(f".MTREE md5digest invalid or mismatched for {rel}")
                parts[md5_idxs[0]] = f"md5digest={new_md5}"

            parts[size_idxs[0]] = f"size={new_sz}"
            parts[sha_idxs[0]] = f"sha256digest={new_sha}"
            out_lines.append("".join(parts) + ending)
        else:
            out_lines.append(line)

    missing = set(updates) - seen
    if missing:
        raise VerifyError(f"missing .MTREE entries: {sorted(missing)}")
    return gzip.compress("".join(out_lines).encode("utf-8"), mtime=0)


def tar_meta(m: tarfile.TarInfo) -> tuple[Any, ...]:
    pax = tuple(sorted((k, v) for k, v in m.pax_headers.items() if k not in PAX_STANDARD_FIELDS))
    return (
        m.name,
        m.type,
        m.mode,
        m.uid,
        m.gid,
        m.uname,
        m.gname,
        m.mtime,
        m.linkname,
        m.devmajor,
        m.devminor,
        pax,
    )


class TailTrackingReader:
    """Tracks the highest non-zero byte offset in a sequential stream with O(1) memory."""

    def __init__(self, stream: io.BufferedReader) -> None:
        self._stream = stream
        self.total_bytes = 0
        self._tail: deque[bytes] = deque()
        self._tail_len = 0

    def read(self, n: int = -1) -> bytes:
        data = self._stream.read(n)
        if data:
            self.total_bytes += len(data)
            self._tail.append(data)
            self._tail_len += len(data)
            while self._tail_len - len(self._tail[0]) >= 65536:
                self._tail_len -= len(self._tail.popleft())
        return data

    def has_nonzero_after(self, offset: int) -> bool:
        buf = b"".join(self._tail)
        buf_start = self.total_bytes - len(buf)
        if offset < buf_start:
            raise VerifyError(f"tar EOF buffer underrun: offset={offset} < buf_start={buf_start}")
        if any(buf[offset - buf_start :]):
            return True
        while True:
            chunk = self._stream.read(65536)
            if not chunk:
                return False
            self.total_bytes += len(chunk)
            if any(chunk):
                return True


@contextmanager
def zstd_tar_read(path: Path, *, verify_complete: bool = True):
    """Stream-read a .pkg.tar.zst through zstd -dc with guaranteed child cleanup."""
    err_f = tempfile.TemporaryFile()
    proc: subprocess.Popen[bytes] | None = None
    tf: tarfile.TarFile | None = None
    completed = False
    try:
        proc = subprocess.Popen(["zstd", "-dc", str(path)], stdout=subprocess.PIPE, stderr=err_f)
        assert proc.stdout is not None
        reader = TailTrackingReader(proc.stdout)
        try:
            tf = tarfile.open(fileobj=reader, mode="r|")
        except Exception as exc:
            raise VerifyError(f"invalid tar stream in {path.name}: {exc}") from exc
        yield tf
        completed = True
        if verify_complete:
            if reader.has_nonzero_after(tf.offset):
                raise VerifyError(f"trailing non-zero bytes after tar EOF in {path.name}")
            if reader.total_bytes - tf.offset < TAR_EOF_BYTES:
                raise VerifyError(
                    f"incomplete tar EOF trailer in {path.name}: {reader.total_bytes - tf.offset} < {TAR_EOF_BYTES}"
                )
            tf.close()
            tf = None
            proc.stdout.close()
            if proc.wait() != 0:
                err_f.seek(0)
                detail = err_f.read().decode("utf-8", errors="replace").strip()
                raise VerifyError(f"zstd decompression failed for {path.name}: {detail}")
    finally:
        if tf is not None:
            try:
                tf.close()
            except Exception:
                pass
        if proc is not None:
            if proc.stdout is not None and not proc.stdout.closed:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            if proc.poll() is None:
                try:
                    if not completed or not verify_complete:
                        proc.terminate()
                    proc.wait(timeout=5)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=5)
                    except Exception:
                        pass
        err_f.close()


@contextmanager
def zstd_tar_write(tmp_path: Path, *, level: int | None = None):
    """Stream-write a deterministic PAX tar through zstd -T1 with guaranteed child cleanup."""
    err_f = tempfile.TemporaryFile()
    proc: subprocess.Popen[bytes] | None = None
    tf: tarfile.TarFile | None = None
    cmd = ["zstd", "-c", "-z", "-q", "-T1"]
    if level is not None:
        cmd.append(f"-{level}")
    cmd.extend(["-f", "-o", str(tmp_path)])
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=err_f)
        assert proc.stdin is not None
        tf = tarfile.open(fileobj=proc.stdin, mode="w|", format=tarfile.PAX_FORMAT)
        yield tf
        tf.close()
        tf = None
        proc.stdin.close()
        if proc.wait() != 0:
            err_f.seek(0)
            detail = err_f.read().decode("utf-8", errors="replace").strip()
            raise VerifyError(f"zstd compression failed for {tmp_path.name}: {detail}")
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
        if tf is not None:
            try:
                tf.close()
            except Exception:
                pass
        if proc is not None and proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except Exception:
                pass
        err_f.close()


def _parse_pkginfo_required(pkginfo_bytes: bytes, label: str, keys: tuple[str, ...]) -> tuple[str, ...]:
    try:
        text = pkginfo_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise VerifyError(f"invalid UTF-8 in .PKGINFO of {label}: {exc}") from exc

    found: dict[str, list[str]] = {k: [] for k in keys}
    for line in text.splitlines():
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key in found:
            found[key].append(val.strip())
    result: list[str] = []
    for key in keys:
        vals = found[key]
        if len(vals) != 1 or not vals[0]:
            raise VerifyError(f"invalid {key} field in .PKGINFO of {label}")
        result.append(vals[0])
    return tuple(result)


def parse_pkginfo_fields(pkginfo_bytes: bytes, label: str) -> tuple[str, str]:
    pkgname, arch = _parse_pkginfo_required(pkginfo_bytes, label, ("pkgname", "arch"))
    return pkgname, arch


def parse_pkginfo_with_pkgbase(pkginfo_bytes: bytes, label: str) -> tuple[str, str, str]:
    pkgname, pkgbase, arch = _parse_pkginfo_required(pkginfo_bytes, label, ("pkgname", "pkgbase", "arch"))
    return pkgname, pkgbase, arch


def validate_der_sequence(der: bytes) -> None:
    if len(der) < 2 or der[0] != 0x30:
        raise VerifyError("detached signature is not an ASN.1 DER SEQUENCE")
    first_len = der[1]
    if first_len < 0x80:
        tlv_len = 2 + first_len
    else:
        nbytes = first_len & 0x7F
        if nbytes == 0 or nbytes > 4 or len(der) < 2 + nbytes or der[2] == 0:
            raise VerifyError("invalid ASN.1 DER SEQUENCE length in detached signature")
        content_len = int.from_bytes(der[2 : 2 + nbytes], "big")
        if content_len < 0x80:
            raise VerifyError("non-minimal ASN.1 DER SEQUENCE length in detached signature")
        tlv_len = 2 + nbytes + content_len
    if tlv_len != len(der):
        raise VerifyError(f"detached signature DER length {tlv_len} != payload length {len(der)}")


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


_RETRY_STATUSES = {408, 429, 500, 502, 503, 504}


def _retry_delay(attempt: int, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            secs = float(retry_after.strip())
            if secs > 0:
                return min(secs, 60.0)
        except ValueError:
            pass
    return float(min(2**attempt, 8))


def http_req(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: float = 60.0,
    ua: str = "omarchy-pkgs-sign",
) -> tuple[int, bytes]:
    hdrs = {"User-Agent": ua, **(headers or {})}
    attempts = 5 if method == "GET" else 1
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
                code = exc.code
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
            finally:
                exc.close()
            if code in _RETRY_STATUSES and attempt + 1 < attempts:
                time.sleep(_retry_delay(attempt, retry_after))
                continue
            return code, body
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt + 1 < attempts:
                time.sleep(min(2**attempt, 8))
                continue
            raise VerifyError(f"{method} {url}: {exc}") from exc
    raise VerifyError(f"{method} {url}: exhausted retries")


def gh_json(path: str, token: str, *, github_api: str, ua: str) -> Any:
    url = f"{github_api.rstrip('/')}/{path.lstrip('/')}"
    hdrs = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    status, body = http_req(url, headers=hdrs, timeout=60.0, ua=ua)
    if status != 200:
        detail = body.decode("utf-8", "replace")[:300]
        raise VerifyError(f"GitHub API {path}: HTTP {status}: {detail}")
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise VerifyError(f"GitHub API {path}: invalid JSON: {exc}") from exc


def gh_is_ancestor(
    repo: str, token: str, base: str, head: str, *, github_api: str, ua: str
) -> bool:
    if base == head:
        return True
    if subprocess.run(["git", "merge-base", "--is-ancestor", "--", base, head], stderr=subprocess.DEVNULL, check=False).returncode == 0:
        return True
    url = f"{github_api.rstrip('/')}/repos/{repo}/compare/{urllib.parse.quote(base)}...{urllib.parse.quote(head)}?per_page=1"
    status, body = http_req(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        timeout=60.0,
        ua=ua,
    )
    if status == 404:
        return False
    if status != 200:
        detail = body.decode("utf-8", "replace")[:300]
        raise VerifyError(f"GitHub compare {base}...{head}: HTTP {status}: {detail}")
    return json.loads(body).get("status") in ("ahead", "identical")


def oidc_token(audience: str, *, ua: str) -> str:
    req_url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
    req_tok = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    if not req_url or not req_tok:
        raise VerifyError("ACTIONS_ID_TOKEN_REQUEST_URL and ACTIONS_ID_TOKEN_REQUEST_TOKEN are required")
    sep = "&" if "?" in req_url else "?"
    url = f"{req_url}{sep}audience={urllib.parse.quote(audience, safe='')}"
    status, body = http_req(
        url,
        headers={"Authorization": f"Bearer {req_tok}", "Accept": "application/json"},
        timeout=30.0,
        ua=ua,
    )
    if status != 200:
        detail = body.decode("utf-8", "replace")[:300]
        raise VerifyError(f"OIDC token ({audience}): HTTP {status}: {detail}")
    tok = json.loads(body).get("value", "")
    if not tok:
        raise VerifyError(f"OIDC token ({audience}) response missing value")
    return tok


def find_pr_index_artifact(
    repo: str,
    token: str,
    sha: str,
    pkg_dir: str,
    arch: str,
    tree: str,
    *,
    github_api: str,
    ua: str,
) -> tuple[int, int]:
    want_name = f"index-{pkg_dir}-{arch}-{tree}.json"
    q = urllib.parse.quote(want_name)
    arts = [
        a
        for a in gh_json(
            f"/repos/{repo}/actions/artifacts?name={q}&per_page=100",
            token,
            github_api=github_api,
            ua=ua,
        ).get("artifacts", [])
        if a.get("name") == want_name and not a.get("expired")
    ]
    for art in sorted(arts, key=lambda a: a.get("created_at", ""), reverse=True):
        wrun = (art.get("workflow_run") or {}).get("id")
        if not wrun:
            continue
        run = gh_json(f"/repos/{repo}/actions/runs/{wrun}", token, github_api=github_api, ua=ua)
        if _run_matches_merged_pr(repo, token, run, sha, github_api=github_api, ua=ua):
            return int(art["id"]), int(wrun)
    raise VerifyError(
        f"no valid merged build-pr.yml index artifact {want_name!r} found for {pkg_dir} ({arch}); "
        "re-run build-pr.yml on the PR before merging"
    )


_BOT_PR_PREFIXES = ("auto/sync-", "auto/track-branches")


def _is_in_repo_bot_branch(repo: str, full_name: str, branch: str) -> bool:
    return bool(repo and full_name == repo and branch.startswith(_BOT_PR_PREFIXES))


def _run_matches_merged_pr(
    repo: str,
    token: str,
    run: dict[str, Any],
    sha: str,
    *,
    allow_bot_branch_reuse: bool = False,
    github_api: str,
    ua: str,
) -> bool:
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        return False
    if run.get("path") != BUILD_PR_WORKFLOW or run.get("event") != "pull_request":
        return False
    head_sha = run.get("head_sha", "")
    head_branch = run.get("head_branch", "")
    head_repo = run.get("head_repository") or {}
    head_repo_id = head_repo.get("id", 0)
    owner = (head_repo.get("owner") or {}).get("login", "")
    if not (head_sha and head_branch and head_repo_id and owner):
        return False
    head_spec = urllib.parse.quote(f"{owner}:{head_branch}")
    pulls = gh_json(
        f"/repos/{repo}/pulls?state=all&head={head_spec}&per_page=100",
        token,
        github_api=github_api,
        ua=ua,
    )
    for pr in pulls:
        if (pr.get("base") or {}).get("ref") != "master":
            continue
        if not pr.get("merged_at") or not pr.get("merge_commit_sha"):
            continue
        if ((pr.get("head") or {}).get("repo") or {}).get("id") != head_repo_id:
            continue
        pr_head = pr.get("head") or {}
        if pr_head.get("sha") != head_sha:
            in_repo_bot = allow_bot_branch_reuse and _is_in_repo_bot_branch(
                repo, str(head_repo.get("full_name") or ""), head_branch
            )
            run_created = str(run.get("created_at") or "")
            pr_created = str(pr.get("created_at") or "")
            pr_merged = str(pr.get("merged_at") or "")
            within_pr_window = bool(run_created and pr_created and pr_merged and pr_created <= run_created <= pr_merged)
            if not (in_repo_bot and pr_head.get("ref") == head_branch and within_pr_window):
                continue
        if gh_is_ancestor(repo, token, pr["merge_commit_sha"], sha, github_api=github_api, ua=ua):
            return True
    return False


def _run_matches_master_publish(
    repo: str,
    token: str,
    run: dict[str, Any],
    sha: str,
    *,
    github_api: str,
    ua: str,
) -> bool:
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        return False
    if run.get("path") != PUBLISH_WORKFLOW or run.get("event") not in ("push", "workflow_dispatch"):
        return False
    if run.get("head_branch") != "master":
        return False
    if (run.get("head_repository") or {}).get("full_name") != repo:
        return False
    head_sha = run.get("head_sha", "")
    return bool(head_sha) and gh_is_ancestor(repo, token, head_sha, sha, github_api=github_api, ua=ua)


def find_package_artifact(
    repo: str,
    token: str,
    label: str,
    *,
    mode: str,
    sha: str = "",
    head_sha: str = "",
    pr_branch: str = "",
    pr_repo: str = "",
    current_run_id: int | None = None,
    github_api: str = "https://api.github.com",
    ua: str = "omarchy-pkgs-artifact",
) -> dict[str, Any] | None:
    """Return the newest verified artifact matching label, or None."""
    if mode not in ("publish", "pr"):
        raise VerifyError(f"unsupported artifact lookup mode: {mode!r}")
    q = urllib.parse.quote(label)
    path = f"/repos/{repo}/actions/artifacts?name={q}&per_page=100"
    arts = [
        a
        for a in gh_json(path, token, github_api=github_api, ua=ua).get("artifacts", [])
        if a.get("name") == label and not a.get("expired")
    ]
    for art in sorted(arts, key=lambda a: a.get("created_at", ""), reverse=True):
        wrun = (art.get("workflow_run") or {}).get("id")
        if not wrun:
            continue
        wrun_int = int(wrun)
        result = {
            "id": int(art["id"]),
            "run_id": wrun_int,
            "archive_download_url": str(art.get("archive_download_url") or ""),
            "expires_at": str(art.get("expires_at") or ""),
        }
        if not result["archive_download_url"]:
            continue
        if current_run_id is not None and wrun_int == current_run_id:
            return result
        run = gh_json(f"/repos/{repo}/actions/runs/{wrun_int}", token, github_api=github_api, ua=ua)
        if (
            mode == "pr"
            and run.get("status") == "completed"
            and run.get("conclusion") == "success"
            and run.get("path") == BUILD_PR_WORKFLOW
            and run.get("event") == "pull_request"
        ):
            if head_sha and run.get("head_sha") == head_sha:
                return result
            run_repo = str((run.get("head_repository") or {}).get("full_name") or "")
            run_branch = str(run.get("head_branch") or "")
            if (
                _is_in_repo_bot_branch(repo, pr_repo, pr_branch)
                and run_repo == repo
                and run_branch == pr_branch
            ):
                return result
        if sha and (
            _run_matches_merged_pr(
                repo, token, run, sha, allow_bot_branch_reuse=True, github_api=github_api, ua=ua
            )
            or _run_matches_master_publish(repo, token, run, sha, github_api=github_api, ua=ua)
        ):
            return result
    return None
