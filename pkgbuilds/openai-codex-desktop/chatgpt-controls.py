"""Let Hyprland draw the main ChatGPT window's controls on request."""

import json
import os
import re
import select
import socket
import subprocess
import sys
from pathlib import Path


def clients():
    result = subprocess.check_output(["hyprctl", "clients", "-j"], timeout=3)
    return json.loads(result)


def watch(pid, events, process):
    # The launcher execs ChatGPT. Ignore other instances, floating overlays
    # and short-lived invocations that hand a URL to an existing process.
    for _ in range(80):
        if select.select([process], [], [], 0.25)[0]:
            return
        for window in clients():
            if (window["pid"] == pid and window["class"] == "chatgpt"
                    and window["initialTitle"] == "ChatGPT" and not window["floating"]):
                address = window["address"]
                break
        else:
            continue
        break
    else:
        return

    if not re.fullmatch("0x[0-9a-f]+", address):
        return

    def apply():
        for window in clients():
            if window["address"] != address or window["pid"] != pid:
                continue
            if window["fullscreen"] or window["fullscreenClient"]:
                return
            # Only the client sees fullscreen. The compositor keeps its layout.
            rule = ('hl.dsp.window.fullscreen_state({internal=0,client=2,'
                    f'action="set",window="address:{address}"}})')
            subprocess.run(["hyprctl", "dispatch", rule], timeout=3, check=True)
            return

    # The app can reset the client state once while its UI loads.
    for delay in (0.35, 2):
        if select.select([process], [], [], delay)[0]:
            return
        apply()

    for line in events.makefile():
        event, _, data = line.partition(">>")
        if data.strip().split(",")[0].removeprefix("0x") != address[2:]:
            continue
        if event == "closewindow":
            return
        if event == "changefloatingmode":
            if select.select([process], [], [], 0.35)[0]:
                return
            apply()


if __name__ == "__main__":
    pid = int(sys.argv[1])
    path = Path(os.environ["XDG_RUNTIME_DIR"]) / "hypr" / os.environ["HYPRLAND_INSTANCE_SIGNATURE"]
    try:
        with socket.socket(socket.AF_UNIX) as events:
            events.connect(str(path / ".socket2.sock"))
            watch(pid, events, os.pidfd_open(pid))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        print(f"ChatGPT window controls: {error}", file=sys.stderr)
