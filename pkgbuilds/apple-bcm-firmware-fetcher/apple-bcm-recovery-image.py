#!/usr/bin/env python3
# Downloads a macOS Recovery image from Apple into a directory, keeping it only if every byte matches Apple's signed
# chunklist. The recovery protocol and Apple's EFI ROM signing key come from acidanthera/OpenCorePkg's macrecovery
# (BSD-3-Clause, see LICENSE.macrecovery).
#
# Exit status: 0 the image is saved and verified, 1 anything worth retrying later (no network, a captive portal, a cut
# download), 3 Apple's answer or signature did not check out.

import hashlib
import os
import secrets
import struct
import sys
import urllib.parse
import urllib.request

SERVER = os.environ.get("APPLE_BCM_RECOVERY_SERVER", "http://osrecovery.apple.com")
# MacBookAir8,1's board. Apple serves it macOS Sonoma's recovery, which carries the firmware for every T2 Mac's chip.
BOARD = "Mac-827FAC58A8FDFA22"
USER_AGENT = "InternetRecovery/1.0"
TIMEOUT = 60
MAX_CHUNKLIST = 1 << 20
MAX_IMAGE = 2 << 30

APPLE_EFI_ROM_KEY = 0xC3E748CAD9CD384329E10E25A91E43E1A762FF529ADE578C935BDDF9B13F2179D4855E6FC89E9E29CA12517D17DFA1EDCE0BEBF0EA7B461FFE61D94E2BDF72C196F89ACD3536B644064014DAE25A15DB6BB0852ECBD120916318D1CCDEA3C84C92ED743FC176D0BACA920D3FCF3158AFF731F88CE0623182A8ED67E650515F75745909F07D415F55FC15A35654D118C55A462D37A3ACDA08612F3F3F6571761EFCCBCC299AEE99B3A4FD6212CCFFF5EF37A2C334E871191F7E1C31960E010A54E86FA3F62E6D6905E1CD57732410A3EB0C6B4DEFDABE9F59BF1618758C751CD56CEF851D1C0EAA1C558E37AC108DA9089863D20E2E7E4BF475EC66FE6B3EFDCF

HEADER = struct.Struct("<4sIBBBxQQQ")
CHUNK = struct.Struct("<I32s")


class Retry(Exception):
    pass


class Invalid(Exception):
    pass


def check_apple(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not (parts.hostname or "").endswith(".apple.com"):
        raise Invalid(f"Apple's recovery server pointed outside apple.com: {url}")


class AppleOnlyRedirects(urllib.request.HTTPRedirectHandler):
    # Plain HTTP lets anyone on the path answer with a redirect, so each one is checked before it is followed.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_apple(urllib.parse.urljoin(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = urllib.request.build_opener(AppleOnlyRedirects)


def request(url, headers=None, data=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, "Connection": "close", **(headers or {})})
    try:
        return OPENER.open(req, timeout=TIMEOUT)
    except OSError as err:
        raise Retry(f"could not reach {urllib.parse.urlsplit(url).hostname}: {err}") from err


def session():
    with request(SERVER + "/") as response:
        for header in response.headers.get_all("Set-Cookie") or []:
            for cookie in header.split("; "):
                if cookie.startswith("session="):
                    return cookie
    raise Retry("Apple's recovery server gave no session")


def image_info(cookie):
    fields = {
        "cid": secrets.token_hex(8).upper(),
        "sn": "0" * 17,
        "bid": BOARD,
        "k": secrets.token_hex(32).upper(),
        "fg": secrets.token_hex(32).upper(),
        "os": "default",
    }
    body = "\n".join(f"{k}={v}" for k, v in fields.items()).encode()
    headers = {"Cookie": cookie, "Content-Type": "text/plain"}
    with request(SERVER + "/InstallationPayload/RecoveryImage", headers, body) as response:
        text = response.read(1 << 16).decode("utf-8", "replace")
    info = dict(line.split(": ", 1) for line in text.splitlines() if ": " in line)
    for key in ("AP", "AU", "AT", "CU", "CT"):
        if key not in info:
            raise Retry(f"Apple's recovery server answered without {key}")
    for key in ("AU", "CU"):
        check_apple(info[key])
    return info


def asset(url, token):
    return request(url, {"Cookie": f"AssetToken={token}"})


def parse_chunklist(data):
    """Returns [(size, sha256)] once Apple's signature over the chunklist checks out."""
    if len(data) < HEADER.size:
        raise Retry("the chunklist was cut short")
    magic, header_size, version, chunk_method, signature_method, count, chunk_offset, signature_offset = HEADER.unpack_from(data)
    if magic != b"CNKL":
        # Anything else, such as a captive portal's page, came from the network rather than from Apple.
        raise Retry("the chunklist is not one")
    if (header_size, version, chunk_method, chunk_offset) != (HEADER.size, 1, 1, HEADER.size) or count == 0:
        raise Invalid("the chunklist has a layout this does not know")
    if signature_method != 1:
        raise Invalid("the chunklist is not signed by Apple")
    if signature_offset != chunk_offset + CHUNK.size * count:
        raise Invalid("the chunklist's size does not match its header")
    if len(data) < signature_offset + 256:
        raise Retry("the chunklist was cut short")
    if len(data) > signature_offset + 256:
        raise Invalid("the chunklist is longer than its header says")
    digest = hashlib.sha256(data[:signature_offset]).digest()
    signature = int.from_bytes(data[signature_offset:], "little")
    expected = int("1" + "f" * 404 + "003031300d060960864801650304020105000420" + "0" * 64, 16) | int.from_bytes(digest, "big")
    if pow(signature, 0x10001, APPLE_EFI_ROM_KEY) != expected:
        raise Invalid("the chunklist's signature is not Apple's")
    return [CHUNK.unpack_from(data, chunk_offset + i * CHUNK.size) for i in range(count)]


def copy_verified(chunks, source, target):
    """Writes source to target one chunk at a time, stopping at the first chunk that does not match."""
    if sum(size for size, _ in chunks) > MAX_IMAGE:
        raise Invalid("the chunklist describes an image too large to be a recovery image")
    for index, (size, sha) in enumerate(chunks, 1):
        data = bytearray()
        while len(data) < size:
            block = source.read(min(size - len(data), 1 << 20))
            if not block:
                raise Retry(f"the image download stopped in chunk {index} of {len(chunks)}")
            data += block
        if hashlib.sha256(data).digest() != sha:
            raise Retry(f"chunk {index} of the image does not match Apple's chunklist")
        target.write(data)
    if source.read(1):
        raise Retry("the image is longer than Apple's chunklist")


def download(directory):
    info = image_info(session())
    print(f"Downloading macOS Recovery {info['AP']} from Apple", flush=True)
    with asset(info["CU"], info["CT"]) as response:
        chunklist = response.read(MAX_CHUNKLIST + 1)
    if len(chunklist) > MAX_CHUNKLIST:
        raise Retry("the chunklist is too large to be one")
    chunks = parse_chunklist(chunklist)
    target = os.path.join(directory, "BaseSystem.dmg")
    partial = target + ".partial"
    try:
        with asset(info["AU"], info["AT"]) as response, open(partial, "wb") as out:
            copy_verified(chunks, response, out)
        os.replace(partial, target)
    finally:
        if os.path.exists(partial):
            os.unlink(partial)
    return target


def main(argv):
    if len(argv) != 2 or not os.path.isdir(argv[1]):
        print("usage: apple-bcm-recovery-image <directory>", file=sys.stderr)
        return 2
    try:
        print(download(argv[1]))
    except Retry as err:
        print(f"apple-bcm-recovery-image: {err}", file=sys.stderr)
        return 1
    except Invalid as err:
        print(f"apple-bcm-recovery-image: {err}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
