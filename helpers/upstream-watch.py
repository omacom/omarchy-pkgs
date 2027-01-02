#!/usr/bin/env python3
"""Discover releases and update our own recipes; never import upstream build code.

The watch selects release metadata. Sources, supported architectures, integrity
algorithms and packaging behavior stay in the checked-in PKGBUILD. Only release
scalars and checksum arrays are replaced, atomically, after every source passes.
"""
import io
import json
import os
import posixpath
from pathlib import Path
import re
import sys
from urllib.parse import quote, urlsplit

_FAST_VALIDATE = (__name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "validate")
if not _FAST_VALIDATE:
    import argparse
    import datetime as dt
    import gzip
    import hashlib
    import lzma
    import stat
    import subprocess
    import tarfile
    import tempfile
    import zipfile
    import zlib

PROVIDERS = {"github", "git_tags", "git_branch", "npm", "pypi", "debian", "json", "regex", "archive", "redirect"}
VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+]*\Z")
SCALAR = re.compile(r"[A-Za-z0-9._+/_-]+\Z")
SUM = re.compile(r"(md5|sha1|sha224|sha256|sha384|sha512|b2)sums(_[a-z0-9_]+)?\Z")
HASHES = {"b2": "blake2b"}
# How many times a redirect watch probes before it calls the feed unmatched.
REDIRECT_PROBES = 5
GITHUB_MAX_PAGES = 5
DEB_RANGE_BYTES = 65536


def run(args, **kwargs):
    import subprocess as _sp
    return _sp.check_output(args, **kwargs)


def vercmp(a, b):
    return int(run(["vercmp", a, b], text=True).strip())


def https(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or re.search(r"[\s\x00-\x1f]", url):
        raise ValueError(f"expected an HTTPS upstream URL: {url!r}")
    return url


class Fetcher:
    def __init__(self, cache):
        self.cache = Path(cache)
        self.cache.mkdir(parents=True, exist_ok=True)

    def file(self, url):
        https(url)
        dest = self.cache / hashlib.sha256(url.encode()).hexdigest()
        if not dest.exists():
            scratch = dest.with_suffix(f".{os.getpid()}.tmp")
            # HTTP/1.1: HTTP/2 stream resets from GitHub and vendor servers
            # fail the fetch outright, and --retry does not cover them.
            command = ["curl", "--http1.1", "--proto", "=https", "--proto-redir", "=https", "-fsSL",
                       "--connect-timeout", "20", "--max-time", "300", "--retry", "2", "-o", str(scratch), url]
            # Credentials only go to GitHub's API, never to release assets or vendors.
            token = os.environ.get("UPSTREAM_GITHUB_TOKEN")
            if token and urlsplit(url).hostname == "api.github.com":
                command[1:1] = ["--config", "-"]
                subprocess.run(command, input=f'header = "Authorization: Bearer {token}"\n', text=True, check=True)
            else:
                subprocess.run(command, check=True)
            scratch.replace(dest)
        return dest

    def text(self, url):
        data = self.file(url).read_bytes()
        if data.startswith(b"\x1f\x8b"):
            data = gzip.decompress(data)
        return data.decode()

    def json(self, url):
        return json.loads(self.text(url))

    def range_bytes(self, url, size=DEB_RANGE_BYTES):
        """Fetch the first `size` bytes of `url` via HTTP Range, returning None
        if the server does not honor Range with a valid 206 bytes 0-... response."""
        https(url)
        scratch = self.cache / f"range.{os.getpid()}.tmp"
        headers = self.cache / f"range.{os.getpid()}.hdr"
        try:
            proc = subprocess.run(
                ["curl", "--http1.1", "--proto", "=https", "--proto-redir", "=https",
                 "-sSL", "--connect-timeout", "20", "--max-time", "30", "--retry", "2",
                 "--max-filesize", str(size * 2), "-r", f"0-{size - 1}",
                 "-D", str(headers), "-o", str(scratch), "-w", "%{http_code}", url],
                capture_output=True, text=True,
            )
            if proc.returncode != 0 or proc.stdout.strip() != "206":
                return None
            # Check Content-Range on the final HTTP response block (after redirects).
            raw_hdrs = headers.read_text(errors="replace").replace("\r\n", "\n")
            blocks = [b for b in re.split(r"\n\n+", raw_hdrs.strip()) if b.strip()]
            final_hdr = blocks[-1] if blocks else ""
            cr_matches = re.findall(r"(?im)^content-range:\s*bytes\s+0-([0-9]+)/([0-9]+|\*)\s*$", final_hdr)
            if len(cr_matches) != 1:
                return None
            end_byte = int(cr_matches[0][0])
            total = cr_matches[0][1]
            if total != "*" and int(total) <= end_byte:
                return None
            expected_len = end_byte + 1
            data = scratch.read_bytes()
            if not data or len(data) != expected_len or len(data) > size:
                return None
            return data
        finally:
            scratch.unlink(missing_ok=True)
            headers.unlink(missing_ok=True)


def validate(watch):
    if not isinstance(watch, dict) or len(PROVIDERS & watch.keys()) != 1:
        raise ValueError("watch must select exactly one release provider")
    provider = next(iter(PROVIDERS & watch.keys()))
    allowed = PROVIDERS | {"pattern", "path", "package", "branch", "variables", "fields",
                           "submodules", "allow_prerelease", "unescape_json", "filenames",
                           "sequence", "version", "revision", "revision_variable",
                           "mutable_sources", "member", "dist_tag", "tag_pattern", "source_variables",
                           "pypi_files"}
    if watch.keys() - allowed:
        raise ValueError(f"unknown watch fields: {sorted(watch.keys() - allowed)}")
    value = watch[provider]
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid watch.{provider}")
    if provider == "github":
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", value):
            raise ValueError("invalid GitHub repository")
    elif provider in {"npm", "pypi"}:
        if not re.fullmatch(r"(?:@[\w.-]+/)?[\w.-]+", value):
            raise ValueError("invalid registry package")
    else:
        https(value)
    if "pattern" in watch or provider in {"github", "git_tags", "regex", "archive", "redirect"}:
        if not isinstance(watch.get("pattern"), str):
            raise ValueError("watch needs an explicit release pattern")
        pattern = re.compile(watch["pattern"])
        if "version" not in pattern.groupindex:
            raise ValueError("release pattern needs a named version group")
    if provider == "json" and (not isinstance(watch.get("path"), str) or not watch["path"]):
        raise ValueError("JSON watch needs a version path")
    if provider == "debian":
        name = watch.get("package", "")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9+.-]*", name):
            raise ValueError("Debian watch needs an exact package name")
    if provider == "git_branch":
        branch = watch.get("branch", "")
        if not isinstance(branch, str) or not branch or branch.startswith("-"):
            raise ValueError("git branch watch needs an explicit branch")
        run(["git", "check-ref-format", "refs/heads/" + branch])
        # A branch watch whose version template names a tag needs to know
        # which tags count as releases; anything else is an untagged branch.
        if "tag_pattern" in watch:
            if not isinstance(watch["tag_pattern"], str) or not watch["tag_pattern"]:
                raise ValueError("watch.tag_pattern must be a regular expression string")
            if "version" not in re.compile(watch["tag_pattern"]).groupindex:
                raise ValueError("tag_pattern needs a named version group")
        template = watch.get("version", "{version}")
        if any(field in template for field in ("{tag", "{distance")) and "tag_pattern" not in watch:
            raise ValueError("a version built from {tag}/{distance} needs a tag_pattern")
    elif "tag_pattern" in watch:
        raise ValueError("tag_pattern only applies to git_branch watches")
    for field in ("variables", "submodules", "fields"):
        mapping = watch.get(field, {})
        if not isinstance(mapping, dict):
            raise ValueError(f"watch.{field} must be a string mapping")
        for name, value in mapping.items():
            pattern = r"[a-z][a-z0-9_]*" if field == "fields" else r"_[a-z][a-z0-9_]*"
            if not re.fullmatch(pattern, name) or not isinstance(value, str) or not value:
                raise ValueError(f"invalid watch.{field} mapping")
    pypi_files = watch.get("pypi_files", {})
    if not isinstance(pypi_files, dict):
        raise ValueError("watch.pypi_files must map recipe variables to wheel filename templates")
    if pypi_files and provider != "pypi":
        raise ValueError("watch.pypi_files requires a PyPI watch")
    for name, template in pypi_files.items():
        if not re.fullmatch(r"_[a-z][a-z0-9_]*", name) or not isinstance(template, str) or not template:
            raise ValueError("invalid watch.pypi_files mapping")
        try:
            filename = template.format_map({"version": "0"})
        except (KeyError, ValueError) as error:
            raise ValueError(f"invalid watch.pypi_files.{name} template") from error
        if not re.fullmatch(r"[A-Za-z0-9._+-]+", filename):
            raise ValueError(f"invalid watch.pypi_files.{name} filename")
    if "submodules" in watch and provider != "github":
        raise ValueError("submodules require a GitHub watch")
    if watch.get("variables", {}).keys() & watch.get("submodules", {}).keys():
        raise ValueError("a release variable cannot also be a submodule")
    for path in watch.get("submodules", {}).values():
        if path.startswith("/") or any(part in {"", ".", ".."} for part in path.split("/")):
            raise ValueError("submodule path must be relative to the release repository")
    for field in ("allow_prerelease", "unescape_json", "filenames", "sequence"):
        if field in watch and not isinstance(watch[field], bool):
            raise ValueError(f"watch.{field} must be boolean")
    for field in ("version", "revision", "member", "dist_tag"):
        if field in watch and (not isinstance(watch[field], str) or not watch[field]):
            raise ValueError(f"watch.{field} must be a string template")
    if "revision_variable" in watch:
        name = watch["revision_variable"]
        if not isinstance(name, str) or name not in watch.get("variables", {}) or not watch.get("revision"):
            raise ValueError("revision_variable requires a declared variable and revision template")
    sourced = watch.get("source_variables", {})
    if not isinstance(sourced, dict):
        raise ValueError("watch.source_variables must map recipe variables to source files")
    for name, spec in sourced.items():
        if (not re.fullmatch(r"_[a-z][a-z0-9_]*", name) or not isinstance(spec, dict)
                or spec.keys() != {"source", "member", "pattern"}
                or not all(isinstance(v, str) and v for v in spec.values())
                or not re.fullmatch(r"source(?:_[a-z0-9_]+)?:[0-9]+", spec["source"])
                or posixpath.normpath(spec["member"]) != spec["member"]
                or spec["member"].startswith(("/", "../")) or spec["member"] in {".", ".."}):
            raise ValueError(f"invalid watch.source_variables.{name}")
        if "value" not in re.compile(spec["pattern"]).groupindex:
            raise ValueError(f"watch.source_variables.{name} pattern needs a named value group")
    if sourced.keys() & (watch.get("variables", {}).keys() | watch.get("submodules", {}).keys() | pypi_files.keys()):
        raise ValueError("a source variable cannot also be a release variable or submodule")
    if pypi_files.keys() & (watch.get("variables", {}).keys() | watch.get("submodules", {}).keys()):
        raise ValueError("a PyPI wheel path cannot also be a release variable or submodule")
    for field in ("mutable_sources",):
        entries = watch.get(field, [])
        if not isinstance(entries, list) or any(not isinstance(v, str) or not re.fullmatch(r"source(?:_[a-z0-9_]+)?:[0-9]+", v) for v in entries):
            raise ValueError(f"watch.{field} must name source-array:index entries")
    return provider


def json_path(data, path):
    for key in path.split("."):
        data = data[int(key)] if isinstance(data, list) else data[key]
    return data


def candidate(watch, values):
    values = {k: str(v) for k, v in values.items() if v is not None}
    version = watch.get("version", "{version}").format_map(values)
    if not VERSION.fullmatch(version):
        raise ValueError(f"unusable upstream version: {version!r}")
    revision = watch.get("revision", "").format_map(values)
    if revision and not re.fullmatch(r"[0-9]+", revision):
        raise ValueError("upstream release revision must be numeric")
    return {"pkgver": version, "values": values,
            "published_at": values.get("published_at"),
            "revision": revision}


def matches(watch, text, extra=None, full=False):
    pattern = re.compile(watch["pattern"])
    found = [pattern.fullmatch(text)] if full else pattern.finditer(text)
    for match in found:
        if match:
            yield candidate(watch, {**(extra or {}), **match.groupdict()})


def git_branch_tip(url, branch, tag_pattern, cache, min_age=0):
    """Describe the newest commit on an upstream branch that has cleared
    min_age: commit, total count, date, and with a tag_pattern
    the newest release tag reachable from it plus the distance from that tag,
    so a branch build can be versioned <tag>.r<n>.g<sha>, above the release it
    follows and below the next one, the way a pkgver() function would.

    One blobless single-branch clone per (url, branch) per run, shared by
    every package that tracks it, so two recipes pinned from one clone always
    see the same commit. The clone is read with git only; nothing in it runs.
    A tip younger than min_age falls back along first-parent history, the
    commits that were themselves the branch tip, never into a merged side
    branch. Holding the whole branch instead stalled a busy branch for as
    long as it kept getting commits. Age is measured from when the clone was
    made, so siblings synced seconds apart cannot straddle the window.
    """
    https(url)
    key = hashlib.sha256(f"{url}#{branch}".encode()).hexdigest()
    work = Path(cache) / f"{key}.branch.git"
    cloned_at = work.with_name(f"{key}.branch.time")
    if not work.exists():
        scratch = work.with_name(f"{work.name}.{os.getpid()}.tmp")
        started = dt.datetime.now(dt.timezone.utc).isoformat()
        subprocess.run(["git", "clone", "--quiet", "--bare", "--filter=blob:none", "--single-branch", "--branch", branch, url, str(scratch)], check=True)
        cloned_at.write_text(started)
        scratch.replace(work)
    git = ["git", "-C", str(work)]
    commit = run([*git, "rev-parse", "HEAD"], text=True).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("branch tip is not a commit")
    if min_age:
        now = dt.datetime.fromisoformat(cloned_at.read_text().strip())
        for line in run([*git, "log", "--first-parent", "--format=%H %cI", commit], text=True).splitlines():
            sha, committed = line.split()
            if (now - dt.datetime.fromisoformat(committed)).total_seconds() >= min_age:
                commit = sha
                break
    count = run([*git, "rev-list", "--count", commit], text=True).strip()
    date = run([*git, "show", "-s", "--format=%cs", commit], text=True).strip().replace("-", "")
    timestamp = run([*git, "show", "-s", "--format=%cI", commit], text=True).strip()
    values = {"version": date, "date": date, "count": count, "commit": commit, "published_at": timestamp}
    if tag_pattern:
        pattern = re.compile(tag_pattern)
        best = None
        # Only tags in this commit's history count; a release cut on another
        # branch is not something this branch is "past".
        for tag in run([*git, "tag", "--merged", commit], text=True).split():
            match = pattern.fullmatch(tag)
            if not match:
                continue
            version = match.group("version")
            if best is None or vercmp(version, best[0]) > 0:
                best = (version, tag)
        if best is None:
            raise ValueError(f"no tag on {branch} matches {tag_pattern}")
        distance = run([*git, "rev-list", "--count", f"{best[1]}..{commit}"], text=True).strip()
        values.update({"tag": best[1], "version": best[0], "distance": distance})
    return values


def is_ar_archive(path):
    with path.open("rb") as fh:
        return fh.read(8) == b"!<arch>\n"


def read_deb_control(control_tar_bytes):
    # Use Python's tarfile exclusively (never bsdtar) so untrusted bytes
    # cannot be interpreted as a libarchive mtree manifest with contents=.
    with tarfile.open(fileobj=io.BytesIO(control_tar_bytes)) as archive:
        members = [m for m in archive if m.name.removeprefix("./") == "control"]
        if len(members) != 1 or not members[0].isfile() or members[0].size > DEB_RANGE_BYTES:
            raise ValueError("deb control file is missing, non-regular, oversized, or ambiguous")
        data = archive.extractfile(members[0]).read(DEB_RANGE_BYTES + 1)
        if len(data) > DEB_RANGE_BYTES:
            raise ValueError("deb control file exceeds size limit")
        return data.decode()


def deb_control_from_prefix(prefix):
    """Extract the Debian control file from an HTTP Range prefix of a .deb ar archive.
    Returns None if control.tar.* is missing, truncated, malformed, or ambiguous."""
    pos = 8
    found = []
    while pos + 60 <= len(prefix):
        hdr = prefix[pos:pos + 60]
        if hdr[58:60] != b"`\n":
            return None
        name = hdr[:16].decode("ascii", "replace").strip().rstrip("/")
        raw_size = hdr[48:58].decode("ascii", "replace").strip()
        if not raw_size.isascii() or not raw_size.isdigit():
            return None
        size = int(raw_size)
        data_start = pos + 60
        data_end = data_start + size
        if name.startswith("control.tar"):
            if data_end > len(prefix):
                return None
            found.append(prefix[data_start:data_end])
            if len(found) > 1:
                return None
        if data_end > len(prefix):
            break
        pos = data_end + (size % 2)
    if len(found) != 1:
        return None
    try:
        return read_deb_control(found[0])
    except (tarfile.TarError, UnicodeDecodeError, ValueError):
        return None


def discover(watch, fetch, min_age=0):
    provider = validate(watch)
    feed = watch[provider]
    results = []
    if provider == "github":
        # Stop on page 1 whenever it already yields an eligible release (zero
        # extra API calls for normal repos); paginate up to GITHUB_MAX_PAGES
        # only when busy monorepos push matching component releases past 100.
        for page in range(1, GITHUB_MAX_PAGES + 1):
            suffix = "" if page == 1 else f"&page={page}"
            releases = fetch.json(f"https://api.github.com/repos/{feed}/releases?per_page=100{suffix}")
            if not isinstance(releases, list):
                raise ValueError("GitHub did not return a release list")
            for release in releases:
                if release.get("draft") or (release.get("prerelease") and not watch.get("allow_prerelease")):
                    continue
                for item in matches(watch, release["tag_name"], {"tag": release["tag_name"], "published_at": release["published_at"]}, full=True):
                    item["assets"] = release.get("assets", [])
                    results.append(item)
            if len(releases) < 100 or (results and select_release(results, min_age) is not None):
                break
    elif provider == "git_tags":
        refs = run(["git", "ls-remote", "--tags", feed], text=True)
        tags = {}
        for line in refs.splitlines():
            commit, ref = line.split()
            tag = ref.removeprefix("refs/tags/")
            if tag.endswith("^{}"):
                tags[tag[:-3]] = commit
            else:
                tags.setdefault(tag, commit)
        for tag, commit in tags.items():
            results.extend(matches(watch, tag, {"tag": tag, "commit": commit}, full=True))
    elif provider == "git_branch":
        tip = git_branch_tip(feed, watch["branch"], watch.get("tag_pattern"), fetch.cache, min_age)
        results.append(candidate(watch, tip))
    elif provider == "npm":
        data = fetch.json("https://registry.npmjs.org/" + quote(feed, safe=""))
        version = data["dist-tags"][watch.get("dist_tag", "latest")]
        extra = {"published_at": data.get("time", {}).get(version)}
        if "pattern" in watch:
            results.extend(matches(watch, version, extra, full=True))
        else:
            results.append(candidate(watch, {"version": version, **extra}))
    elif provider == "pypi":
        data = fetch.json(f"https://pypi.org/pypi/{feed}/json")
        version = data["info"]["version"]
        release_files = [r for r in data["releases"].get(version, []) if not r.get("yanked")]
        dates = [r["upload_time_iso_8601"] for r in release_files]
        if not dates:
            raise ValueError("PyPI release has no unyanked files")
        values = {"version": version, "published_at": max(dates)}
        for name, template in watch.get("pypi_files", {}).items():
            filename = template.format_map(values)
            matching_files = [item for item in release_files if item.get("filename") == filename]
            if len(matching_files) != 1:
                raise ValueError(f"PyPI release needs exactly one unyanked {filename}")
            parsed = urlsplit(matching_files[0].get("url", ""))
            if (parsed.scheme != "https" or parsed.hostname != "files.pythonhosted.org"
                    or parsed.query or parsed.fragment or not parsed.path.startswith("/packages/")):
                raise ValueError(f"PyPI returned an unsafe wheel URL for {filename}")
            values[name] = parsed.path.lstrip("/")
        results.append(candidate(watch, values))
    elif provider == "debian":
        for stanza in re.split(r"\n\s*\n", fetch.text(feed).replace("\r", "")):
            fields = dict(re.findall(r"^([A-Za-z0-9-]+): (.*)$", stanza, re.M))
            if fields.get("Package") != watch["package"]:
                continue
            if "pattern" in watch:
                results.extend(matches(watch, fields["Version"], full=True))
            else:
                results.append(candidate(watch, {"version": fields["Version"]}))
    elif provider == "json":
        data = fetch.json(feed)
        values = {"version": json_path(data, watch["path"])}
        values.update({name: json_path(data, path) for name, path in watch.get("fields", {}).items()})
        results.append(candidate(watch, values))
    elif provider == "redirect":
        # A download redirect can be a staged rollout: some requests land on a
        # newer build the pattern deliberately rejects (Dropbox, 2026-10-04:
        # 4 of 100 HEADs ended at 274.3.4801 instead of 272.4.3798), so one
        # probe that misses is not an answer. Keep the first one that matches.
        for _ in range(REDIRECT_PROBES):
            final_url = run(["curl", "--proto", "=https", "--proto-redir", "=https", "-fsSLI", "--max-time", "60", "--retry", "2",
                             "-o", "/dev/null", "-w", "%{url_effective}", feed], text=True)
            results.extend(matches(watch, final_url))
            if results:
                break
    elif provider == "regex":
        text = fetch.text(feed)
        if watch.get("unescape_json"):
            text = text.replace('\\"', '"')
        results.extend(matches(watch, text))
    elif provider == "archive":
        control_text = None
        if urlsplit(feed).path.endswith(".deb") and hasattr(fetch, "range_bytes"):
            head = fetch.range_bytes(feed, DEB_RANGE_BYTES)
            if head and head[:8] == b"!<arch>\n":
                control_text = deb_control_from_prefix(head)
        if control_text is not None:
            for item in matches(watch, control_text):
                item["deb_range_url"] = feed
                results.append(item)
        else:
            file = fetch.file(feed)
            if zipfile.is_zipfile(file):
                with zipfile.ZipFile(file) as archive:
                    names = archive.namelist()
                    if watch.get("filenames"):
                        results.extend(matches(watch, "\n".join(names)))
                    for name in ([] if watch.get("filenames") else names):
                        if re.fullmatch(watch.get("member", ".*"), name):
                            results.extend(matches(watch, archive.read(name).decode()))
            elif is_ar_archive(file):
                names = run(["bsdtar", "-tf", str(file)], text=True).splitlines()
                controls = [name for name in names if name.startswith("control.tar")]
                if len(controls) != 1:
                    raise ValueError("deb does not contain exactly one control archive")
                data = run(["bsdtar", "-xOf", str(file), controls[0]])
                results.extend(matches(watch, read_deb_control(data)))
            else:
                with tarfile.open(file) as archive:
                    for member in archive:
                        if member.isfile() and re.fullmatch(watch.get("member", ".*"), member.name):
                            results.extend(matches(watch, archive.extractfile(member).read().decode()))
    if not results:
        raise ValueError(f"no matching releases in {feed}")
    return results


def select_release(releases, min_age=0, now=None, bypass=False):
    now = now or dt.datetime.now(dt.timezone.utc)
    best = None
    for release in releases:
        if min_age and not bypass:
            value = release.get("published_at")
            if not value or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)", value):
                raise ValueError("release age cannot be established")
            if (now - dt.datetime.fromisoformat(value.replace("Z", "+00:00"))).total_seconds() < min_age:
                continue
        order = vercmp(release["pkgver"], best["pkgver"]) if best else 1
        if best and order == 0:
            order = vercmp(release["revision"] or "0", best["revision"] or "0")
        if order > 0:
            best = release
    return best


DUMP = r'''
source "$1" >/dev/null || exit 1
set +u
for __watch_name in pkgname pkgver pkgrel epoch arch $(compgen -A variable | LC_ALL=C sort); do
  case "$__watch_name" in
    pkgname|pkgver|pkgrel|epoch|arch|source|source_*|md5sums*|sha1sums*|sha224sums*|sha256sums*|sha384sums*|sha512sums*|b2sums*|_*)
      [[ $__watch_name == __watch_* ]] && continue
      declare -n __watch_value="$__watch_name"
      printf '%s\0' "$__watch_name" "${#__watch_value[@]}" "${__watch_value[@]}"
      unset -n __watch_value
      ;;
  esac
done
'''


def read_recipe(path, arch="x86_64"):
    with tempfile.TemporaryDirectory(prefix="recipe-read-") as work:
        env = {**os.environ, "CARCH": arch, "SRCDEST": work, "srcdir": work, "pkgdir": work}
        data = run(["bash", "-c", DUMP, "_", str(path.resolve())], cwd=path.parent, env=env).decode().split("\0")
    result = {}
    index = 0
    while index < len(data) - 1:
        name, size = data[index:index + 2]
        index += 2
        size = int(size)
        result[name] = data[index:index + size]
        index += size
    return result


def scalar(recipe, name, default=""):
    return recipe.get(name, [default])[0] if recipe.get(name) else default


def replace_scalar(text, name, value):
    if not SCALAR.fullmatch(value):
        raise ValueError(f"unsafe {name} value")
    pattern = re.compile(r"^" + re.escape(name) + r"=.*$", re.M)
    if len(pattern.findall(text)) != 1:
        raise ValueError(f"expected one top-level {name}= assignment")
    return pattern.sub(lambda _: f"{name}={value}", text)


def replace_array(text, name, values):
    starts = list(re.finditer(r"^" + re.escape(name) + r"=\(", text, re.M))
    if len(starts) != 1:
        raise ValueError(f"expected one top-level {name}= array")
    start = starts[0]
    depth, quote_char, escaped, comment = 1, None, False, False
    for index in range(start.end(), len(text)):
        char = text[index]
        if comment:
            if char == "\n": comment = False
        elif escaped:
            escaped = False
        elif char == "\\" and quote_char != "'":
            escaped = True
        elif quote_char:
            if char == quote_char: quote_char = None
        elif char in "\"'": quote_char = char
        elif char == "#" and (index == 0 or text[index - 1].isspace()): comment = True
        elif char == "(": depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                replacement = name + "=(" + " ".join("'" + value + "'" for value in values) + ")"
                return text[:start.start()] + replacement + text[index + 1:]
    raise ValueError(f"unclosed {name} array")


def bump_pkgrel(value):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError(f"invalid pkgrel: {value}")
    components = value.split(".")
    components[-1] = str(int(components[-1]) + 1)
    return ".".join(components)


def pkgrel_above_official(style_pkgrel, official_pkgrel):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", style_pkgrel) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", official_pkgrel):
        raise ValueError(f"invalid pkgrel: {style_pkgrel!r} vs {official_pkgrel!r}")
    if "." in style_pkgrel:
        return bump_pkgrel(official_pkgrel) if "." in official_pkgrel else f"{official_pkgrel}.1"
    return str(int(official_pkgrel.split(".", 1)[0]) + 1)


def _version_normalized(version):
    return version[2:] if version.startswith("0:") else version


def _version_base(version):
    return _version_normalized(version).rsplit("-", 1)[0]


def _format_version(epoch, pkgver, pkgrel):
    prefix = "" if epoch in ("", "0") else f"{epoch}:"
    return f"{prefix}{pkgver}-{pkgrel}"


def _parse_alpm_db_names(archive_path):
    names = {}
    archive_errors = [tarfile.TarError, EOFError, lzma.LZMAError, zlib.error]
    try:
        from compression import zstd as _zstd
    except ImportError:
        _zstd = None
    if _zstd is not None and hasattr(_zstd, "ZstdError"):
        archive_errors.append(_zstd.ZstdError)
    try:
        with tarfile.open(archive_path, "r:*") as archive:
            for member in archive.getmembers():
                if not member.isfile() or not member.name.endswith("/desc"):
                    continue
                stream = archive.extractfile(member)
                if stream is None:
                    continue
                name = version = ""
                pending = None
                for line in stream.read().decode("utf-8", "replace").splitlines():
                    if pending == "%NAME%":
                        name, pending = line, None
                    elif pending == "%VERSION%":
                        version, pending = line, None
                    elif line in ("%NAME%", "%VERSION%"):
                        pending = line
                if not (name and version):
                    # Arch Linux ARM serves occasional all-NUL desc files that
                    # libalpm resolves from the "<name>-<pkgver>-<pkgrel>/desc"
                    # directory name.
                    parent = posixpath.dirname(member.name.rstrip("/"))
                    parts = parent.rsplit("-", 2)
                    if len(parts) == 3 and all(parts):
                        name = name or parts[0]
                        version = version or f"{parts[1]}-{parts[2]}"
                if name and version:
                    names.setdefault(name, version)
    except tuple(archive_errors) as error:
        raise ValueError(f"unreadable official repo database {archive_path.name}: {error}") from error
    return names


def official_repo_versions(arch, fetch):
    cache = getattr(fetch, "_official_repo_dbs", None)
    if cache is None:
        cache = {}
        try:
            setattr(fetch, "_official_repo_dbs", cache)
        except AttributeError:
            pass
    if arch in cache:
        return cache[arch]
    if arch == "x86_64":
        base = (os.environ.get("OMARCHY_X86_MIRROR_BASE_URL") or "https://mirror.omarchy.org").rstrip("/")
        urls = [f"{base}/{repo}/os/x86_64/{repo}.db" for repo in ("core", "extra", "multilib")]
    elif arch == "aarch64":
        base = (os.environ.get("OMARCHY_ALARM_BASE_URL") or "https://arm-mirror.omarchy.org/aarch64").rstrip("/")
        urls = [f"{base}/{repo}/{repo}.db" for repo in ("core", "extra", "alarm", "aur")]
    else:
        return {}
    versions = {}
    for url in urls:
        for name, version in _parse_alpm_db_names(fetch.file(url)).items():
            versions.setdefault(name, version)
    cache[arch] = versions
    return versions


def _shadowed_package_set(package_dir):
    shadowed_file = package_dir.parent.parent / "release" / "shadowed-packages.txt"
    if not shadowed_file.is_file():
        return set()
    names = set()
    for raw in shadowed_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            names.add(line.split()[0])
    return names


def lift_shadowed_pkgrel(package_dir, before, pkgver, pkgrel, fetch, *, style_pkgrel=None):
    """Keep shadowed packages ahead of official Arch / Arch Linux ARM builds.

    Only recipes with an output package listed in release/shadowed-packages.txt
    consult official databases. If official repos already carry the same
    epoch:pkgver at >= candidate pkgrel, lift pkgrel strictly above official
    (preserving fractional vs integer style). If official repos already carry a
    strictly newer epoch:pkgver, fail loudly instead of opening a doomed PR.
    """
    shadowed = _shadowed_package_set(package_dir)
    if not shadowed:
        return pkgrel
    raw_arches = before.get("arch") or []
    arches = ["x86_64", "aarch64"] if "any" in raw_arches else [a for a in ("x86_64", "aarch64") if a in raw_arches]
    if not arches:
        return pkgrel

    path = package_dir / "PKGBUILD"
    arch_recipes = {}
    all_names = {package_dir.name}
    for arch in arches:
        rec = before if arch == "x86_64" else read_recipe(path, arch)
        arch_recipes[arch] = rec
        all_names.update(rec.get("pkgname") or [package_dir.name])
    if not (all_names & shadowed):
        return pkgrel

    style = style_pkgrel if style_pkgrel is not None else scalar(before, "pkgrel", "1")
    candidate_pkgrel = pkgrel
    for arch, rec in arch_recipes.items():
        official = official_repo_versions(arch, fetch)
        epoch = scalar(rec, "epoch", "0")
        our_base = _version_base(_format_version(epoch, pkgver, candidate_pkgrel))
        for name in rec.get("pkgname") or [package_dir.name]:
            if name not in shadowed:
                continue
            official_v = official.get(name)
            if not official_v or "-" not in official_v:
                continue
            off_base = _version_base(official_v)
            base_cmp = vercmp(off_base, our_base)
            if base_cmp > 0:
                raise ValueError(
                    f"{arch}/{name} {_format_version(epoch, pkgver, candidate_pkgrel)} is behind official "
                    f"{official_v}; refusing to open a stale shadowed update"
                )
            if base_cmp == 0:
                cand_v = _format_version(epoch, pkgver, candidate_pkgrel)
                if vercmp(official_v, cand_v) >= 0:
                    candidate_pkgrel = pkgrel_above_official(style, official_v.rsplit("-", 1)[1])
    return candidate_pkgrel


def complete_version(recipe):
    return f"{scalar(recipe, 'epoch', '0')}:{scalar(recipe, 'pkgver')}-{scalar(recipe, 'pkgrel')}"


def hash_file(path, algorithm):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, HASHES.get(algorithm, algorithm)).hexdigest()


def source_url(source):
    return source.split("::", 1)[-1]


def git_source_file(url, cache):
    base, fragment = url.removeprefix("git+").split("#", 1)
    kind, ref = fragment.split("=", 1)
    https(base)
    if kind not in {"tag", "commit"} or (kind == "commit" and not re.fullmatch(r"[0-9a-f]{40}", ref)):
        raise ValueError("VCS sources must name an immutable commit or a checksummed tag")
    if kind == "tag":
        run(["git", "check-ref-format", "refs/tags/" + ref])
    dest = cache / (hashlib.sha256(url.encode()).hexdigest() + ".git.tar")
    if not dest.exists():
        with tempfile.TemporaryDirectory(prefix="upstream-source-", dir=cache) as work:
            subprocess.run(["git", "init", "--quiet", "--bare", work], check=True)
            subprocess.run(["git", "-C", work, "fetch", "--quiet", "--depth=1", base, "refs/tags/" + ref if kind == "tag" else ref], check=True)
            scratch = Path(work) / "source.tar"
            with scratch.open("wb") as output:
                subprocess.run(["git", "-c", "core.abbrev=no", "-C", work, "archive", "--format", "tar", "FETCH_HEAD"], stdout=output, check=True)
            # The cache must never retain partial archives after a git failure.
            scratch.replace(dest)
    return dest


def updated_checksums(before, after, package, fetch, release, watch):
    arrays = {}
    source_names = {key for key in before if key == "source" or key.startswith("source_")}
    if source_names != {key for key in after if key == "source" or key.startswith("source_")}:
        raise ValueError("release changed the set of source architectures")
    for source_name in sorted(source_names):
        old_sources, sources = before[source_name], after[source_name]
        suffix = source_name.removeprefix("source")
        names = [name for name in before if SUM.fullmatch(name) and (SUM.fullmatch(name)[2] or "") == suffix]
        if not sources:
            continue
        if len(sources) != len(old_sources) or not names:
            raise ValueError(f"{source_name}: sources changed shape or have no checksums")
        for name in names:
            if len(before[name]) != len(sources):
                raise ValueError(f"{name}: source/checksum count mismatch")
            values = []
            algorithm = SUM.fullmatch(name)[1]
            for index, source in enumerate(sources):
                old = before[name][index]
                if source == old_sources[index] and f"{source_name}:{index}" not in watch.get("mutable_sources", []):
                    values.append(old)
                    continue
                url = source_url(source)
                # A release API digest can supply SHA256 without downloading a
                # large asset, but only when its exact declared URL matches.
                assets = [a for a in release.get("assets", []) if a.get("browser_download_url") == url]
                if algorithm == "sha256" and len(assets) == 1 and re.fullmatch(r"sha256:[0-9a-f]{64}", assets[0].get("digest") or ""):
                    values.append("SKIP" if old == "SKIP" else assets[0]["digest"][7:])
                    continue
                if url.startswith("git+https://"):
                    file = git_source_file(url, fetch.cache)
                elif url.startswith("https://"):
                    file = fetch.file(url)
                elif "://" not in url:
                    file = (package / url).resolve()
                    if not file.is_relative_to(package.resolve()) or not file.is_file():
                        raise ValueError(f"unsafe local source: {url}")
                else:
                    raise ValueError(f"unsupported source transport: {url}")
                # Preserve existing signature/prepare()-verified sources. Never
                # introduce SKIP; still fetch changed URLs to verify availability.
                values.append("SKIP" if old == "SKIP" else hash_file(file, algorithm))
            if values != before[name]:
                arrays[name] = values
    return arrays


def resolve_release_fields(watch, release, fetch):
    values = release["values"].copy()
    if "github" in watch and any("{commit}" in value for value in watch.get("variables", {}).values()):
        ref = fetch.json(f"https://api.github.com/repos/{watch['github']}/git/ref/tags/{quote(values['tag'], safe='')}")['object']
        if ref['type'] == 'tag':
            ref = fetch.json(f"https://api.github.com/repos/{watch['github']}/git/tags/{ref['sha']}")['object']
        if ref['type'] != 'commit' or not re.fullmatch(r"[0-9a-f]{40}", ref['sha']):
            raise ValueError("release tag does not resolve to a commit")
        values['commit'] = ref['sha']
    variables = {k: template.format_map(values) for k, template in watch.get('variables', {}).items()}
    variables.update({name: values[name] for name in watch.get('pypi_files', {})})
    for name, path in watch.get('submodules', {}).items():
        entry = fetch.json(f"https://api.github.com/repos/{watch['github']}/contents/{quote(path, safe='/')}?ref={quote(values['tag'], safe='')}")
        if not entry.get('submodule_git_url') or not re.fullmatch(r"[0-9a-f]{40}", entry.get('sha', '')):
            raise ValueError(f"release does not contain submodule {path}")
        variables[name] = entry['sha']
    if any(not SCALAR.fullmatch(value) for value in variables.values()):
        raise ValueError("unsafe release variable value")
    release['variables'] = variables
    return release


class _Slice(io.RawIOBase):
    """Read at most `size` bytes of `stream` from its current offset."""
    def __init__(self, stream, size):
        self.stream, self.left = stream, size

    def readable(self):
        return True

    def readinto(self, buffer):
        data = self.stream.read(min(len(buffer), self.left))
        self.left -= len(data)
        buffer[:len(data)] = data
        return len(data)


def deb_data(stream):
    """Position `stream` at a .deb's data.tar.* member and return its size.

    A .deb is a plain ar archive: an 8-byte magic, then a 60-byte header and
    an even-padded body per member. Parsing it here keeps archive format
    detection out of libarchive, which also reads mtree manifests that name
    files on the local disk.
    """
    if stream.read(8) != b"!<arch>\n":
        raise ValueError("not a deb")
    found = []
    while header := stream.read(60):
        if len(header) != 60 or header[58:60] != b"`\n" or not header[48:58].strip().isdigit():
            raise ValueError("malformed deb member header")
        name, size = header[:16].decode("ascii", "replace").strip().rstrip("/"), int(header[48:58])
        if name.startswith("data.tar"):
            found.append((stream.tell(), size))
        stream.seek(size + size % 2, os.SEEK_CUR)
    if len(found) != 1:
        raise ValueError("deb does not contain exactly one data archive")
    stream.seek(found[0][0])
    return found[0][1]


def archive_member(file, member, limit=65536):
    """Read one small file from a zip, a tar or a .deb's data archive.

    Nothing else is extracted and nothing inside runs. A .deb's data.tar.*
    member holds the installed tree, so its names are paths like
    ./usr/lib/app/version. Every entry name is normalized the same way
    (././a and /a both mean a). The member must be exactly one regular file,
    and its declared size is checked before a byte of it is read. Tar
    archives stream through Python's tarfile, which decompresses gzip, bzip2,
    xz and zstd itself and reads no other formats, so a 100 MB .deb is never
    held in memory.
    """
    def same(name):
        return posixpath.normpath(name).lstrip("/") == member

    if zipfile.is_zipfile(file):
        with zipfile.ZipFile(file) as archive:
            entries = [e for e in archive.infolist() if same(e.filename)]
            if len(entries) != 1:
                raise ValueError(f"{member} is missing or ambiguous in {file.name}")
            # Unix-made zips carry the file type; a symlink's body is its target.
            kind = stat.S_IFMT(entries[0].external_attr >> 16) if entries[0].create_system == 3 else 0
            if entries[0].is_dir() or kind not in (0, stat.S_IFREG) or entries[0].file_size > limit:
                raise ValueError(f"{member} in {file.name} is not a regular file of at most {limit} bytes")
            with archive.open(entries[0]) as stream:
                return stream.read(limit + 1)[:limit]
    found = None
    with open(file, "rb") as raw:
        is_deb = raw.read(8) == b"!<arch>\n"
        raw.seek(0)
        stream = io.BufferedReader(_Slice(raw, deb_data(raw))) if is_deb else raw
        # tarfile reads zstd from Python 3.14; Debian and vendors use it widely.
        if stream.peek(4)[:4] == b"\x28\xb5\x2f\xfd" and "zst" not in tarfile.TarFile.OPEN_METH:
            raise ValueError(f"{file.name} is zstd-compressed; reading it needs Python 3.14 or newer")
        try:
            with tarfile.open(fileobj=stream, mode="r|*") as archive:
                for entry in archive:
                    if not same(entry.name):
                        continue
                    if found is not None:
                        raise ValueError(f"{member} is ambiguous in {file.name}")
                    if not entry.isreg() or entry.size > limit:
                        raise ValueError(f"{member} in {file.name} is not a regular file of at most {limit} bytes")
                    found = archive.extractfile(entry).read()
        except (tarfile.TarError, EOFError, lzma.LZMAError, zlib.error) as error:
            raise ValueError(f"cannot read {file.name} as a tar archive: {error}") from error
    if found is None:
        raise ValueError(f"{member} is missing or ambiguous in {file.name}")
    return found


def resolve_source_variables(watch, path, fetch):
    """Read release variables from files inside the release's own sources.

    Some vendors publish facts a recipe needs only inside the artifact: Slack's
    .deb names the Electron release it was built on, and its AArch64 package
    must download exactly that Electron. Reading it here, after the new pkgver
    is written, keeps the recipe in step without a hand edit per release. The
    named source must not itself depend on another source variable.
    """
    found = {}
    for name, spec in watch.get("source_variables", {}).items():
        array, index = spec["source"].split(":")
        arch = array.removeprefix("source_") if array != "source" else "x86_64"
        sources = read_recipe(path, arch).get(array, [])
        if int(index) >= len(sources):
            raise ValueError(f"source_variables.{name}: {spec['source']} does not exist")
        url = source_url(sources[int(index)])
        if not url.startswith("https://"):
            raise ValueError(f"source_variables.{name} reads only HTTPS sources")
        text = archive_member(fetch.file(url), spec["member"]).decode().strip()
        match = re.fullmatch(spec["pattern"], text)
        if not match or not SCALAR.fullmatch(match["value"]):
            raise ValueError(f"source_variables.{name}: {spec['member']} does not match its pattern")
        found[name] = match["value"]
    return found


def sync(package, fetch, min_age=0, check=False):
    metadata = json.loads((package / ".omarchy/package.json").read_text())
    if metadata.get("sync") is False:
        return {"status": "skipped", "reason": "upstream updates held by sync=false"}
    watch = metadata["upstream"]["watch"]
    validate(watch)
    path = package / "PKGBUILD"
    original = path.read_text()
    before = read_recipe(path)
    bypass = os.environ.get("BYPASS_MIN_RELEASE_AGE") == "1"
    release = select_release(discover(watch, fetch, 0 if bypass else min_age), min_age, bypass=bypass)
    if release is None:
        return {"status": "skipped", "reason": "minimum release age"}
    current = scalar(before, "pkgver")
    if watch.get('sequence'):
        prefix, counter, identity = current.rsplit('.', 2)
        new_prefix, new_identity = release['values']['version'], release['values']['hash']
        if new_prefix == prefix:
            release['pkgver'] = current if new_identity == identity else f"{prefix}.{int(counter) + 1}.{new_identity}"
    order = vercmp(release["pkgver"], current)
    if order < 0:
        return {"status": "skipped", "current": current, "available": release["pkgver"], "reason": "upstream is older"}
    if order == 0 and not watch.get("revision_variable"):
        return {"status": "skipped", "current": current, "reason": "already current"}
    release = resolve_release_fields(watch, release, fetch)
    changed_variables = {k: v for k, v in release["variables"].items() if scalar(before, k) != v}
    if order == 0 and not changed_variables:
        return {"status": "skipped", "current": current, "reason": "already current"}
    if order == 0 and changed_variables:
        # Only a declared, forward-moving release revision can rebuild the same
        # version. A changed hash/commit alone is an immutable-release violation.
        revision_field = watch.get("revision_variable")
        if revision_field not in changed_variables or vercmp(changed_variables[revision_field], scalar(before, revision_field, "0")) <= 0:
            raise ValueError("release metadata changed without a newer version/revision")
    new_pkgrel = "1" if order > 0 else bump_pkgrel(scalar(before, "pkgrel"))
    if not check:
        new_pkgrel = lift_shadowed_pkgrel(package, before, release["pkgver"], new_pkgrel, fetch, style_pkgrel=scalar(before, "pkgrel", "1"))
    text = replace_scalar(original, "pkgver", release["pkgver"])
    text = replace_scalar(text, "pkgrel", new_pkgrel)
    for name, value in release["variables"].items():
        text = replace_scalar(text, name, value)
    if check:
        return {"status": "available", "current": current, "release": release}
    scratch = path.with_name("PKGBUILD.sync-upstream")
    try:
        scratch.write_text(text)
        for name, value in resolve_source_variables(watch, scratch, fetch).items():
            text = replace_scalar(text, name, value)
        scratch.write_text(text)
        after = read_recipe(scratch)
        if scalar(after, "pkgver") != release["pkgver"] or scalar(after, "pkgrel") != new_pkgrel:
            raise ValueError("recipe did not retain the release version")
        if vercmp(complete_version(after), complete_version(before)) <= 0:
            raise ValueError("complete package version must increase")
        if before["arch"] != after["arch"]:
            raise ValueError("release changed supported architectures")
        arrays = updated_checksums(before, after, package, fetch, release, watch)
        if release.get("deb_range_url"):
            # Re-verify the discovered version against the full cached .deb so a
            # mid-rollout swap on a mutable URL cannot pair an old pkgver with new bytes.
            full_file = fetch.file(release["deb_range_url"])
            if not is_ar_archive(full_file):
                raise ValueError("mutable deb response is not an ar archive")
            names = run(["bsdtar", "-tf", str(full_file)], text=True).splitlines()
            controls = [name for name in names if name.startswith("control.tar")]
            if len(controls) != 1:
                raise ValueError("deb does not contain exactly one control archive")
            full_ctrl = read_deb_control(run(["bsdtar", "-xOf", str(full_file), controls[0]]))
            full_versions = {item["pkgver"] for item in matches(watch, full_ctrl)}
            if release["pkgver"] not in full_versions:
                raise ValueError("mutable deb changed version between range check and full download")
        for name, values in arrays.items():
            text = replace_array(text, name, values)
        scratch.write_text(text)
        subprocess.run(["bash", "-n", str(scratch)], check=True)
        for arch in before["arch"]:
            result = read_recipe(scratch, "x86_64" if arch == "any" else arch)
            if complete_version(result) != complete_version(after):
                raise ValueError(f"{arch}: inconsistent release version")
            for name, values in arrays.items():
                if result.get(name) != values:
                    raise ValueError(f"{arch}: rewritten {name} differs from the checked source hashes")
            for name in after:
                if name == "source" or name.startswith("source_"):
                    if result.get(name) != after[name]:
                        raise ValueError(f"{arch}: conditional {name} differs from the checked sources; use source_<arch> arrays")
        scratch.chmod(path.stat().st_mode)
        scratch.replace(path)
        return {"status": "updated", "before": complete_version(before), "after": complete_version(after)}
    finally:
        scratch.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["sync", "check", "validate"])
    parser.add_argument("package", type=Path)
    parser.add_argument("--min-age", type=int, default=0)
    args = parser.parse_args()
    package = args.package.resolve()
    if args.command == "validate":
        validate(json.loads((package / ".omarchy/package.json").read_text())["upstream"]["watch"])
        return
    with tempfile.TemporaryDirectory(prefix="upstream-watch-") as cache:
        fetch = Fetcher(os.environ.get("UPSTREAM_CACHE_DIR", cache))
        print(json.dumps(sync(package, fetch, args.min_age, check=args.command == "check")))


if __name__ == "__main__":
    if _FAST_VALIDATE:
        try:
            package = Path(sys.argv[2]).resolve()
            validate(json.loads((package / ".omarchy/package.json").read_text())["upstream"]["watch"])
        except Exception as error:
            if not isinstance(error, (ValueError, KeyError, TypeError, IndexError, re.error, OSError)) and type(error).__name__ != "CalledProcessError":
                raise
            print(f"upstream watch failed: {error}", file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    try:
        main()
    except (ValueError, KeyError, TypeError, IndexError, re.error, OSError, subprocess.CalledProcessError) as error:
        print(f"upstream watch failed: {error}", file=sys.stderr)
        sys.exit(1)
