#!/usr/bin/env python3
"""Read-only dump of an AirMusic radio's API. Standard library only.

Usage: python3 tools/probe.py <radio-ip> [output-file]

It does not press keys, change volume or switch modes, and it skips /init.
The MAC address and SSID are redacted from the output.
"""

import re
import sys
import time
import urllib.request

PATHS = [
    "/playinfo",
    "/background_play_status",
    "/getdlnaname",
    "/GetSystemInfo",
    "/list?id=1&start=1&count=250",
    "/list?id=75&start=1&count=50",
    "/hotkeylist",
]


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    host = sys.argv[1]
    out = []
    for path in PATHS:
        start = time.monotonic()
        try:
            with urllib.request.urlopen(f"http://{host}{path}", timeout=8) as resp:
                body = resp.read().decode(errors="replace")
        except OSError as err:
            body = f"ERROR: {err}"
        took = time.monotonic() - start
        body = re.sub(r"<(MAC|SSID)>.*?</\1>", r"<\1>redacted</\1>", body)
        out.append(f"== {path}  [{took:.2f}s]\n{body}\n")
        print(out[-1])
        time.sleep(0.3)
    if len(sys.argv) > 2:
        with open(sys.argv[2], "w", encoding="utf-8") as fh:
            fh.write("\n".join(out))


if __name__ == "__main__":
    main()
