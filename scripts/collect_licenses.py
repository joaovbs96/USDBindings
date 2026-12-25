#!/usr/bin/env python3
"""Write LICENSES.txt: the notices of everything linked into the wasm module."""
import argparse
import re
import time
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
EXTERNAL = REPO / "external"
# Dependencies build_usd.py downloads itself, by the constant that pins them.
DOWNLOADED = (("oneTBB", "ONETBB_URL"), ("OpenSubdiv", "OPENSUBDIV_URL"))
EMSCRIPTEN = (
    ("Emscripten", "LICENSE"),
    ("musl", "system/lib/libc/musl/COPYRIGHT"),
    ("compiler-rt", "system/lib/compiler-rt/LICENSE.TXT"),
    ("libc++", "system/lib/libcxx/LICENSE.TXT"),
    ("libc++abi", "system/lib/libcxxabi/LICENSE.TXT"),
    ("libunwind", "system/lib/libunwind/LICENSE.TXT"),
)


def read(path):
    return path.read_text(encoding="utf-8", errors="replace")


def pinned_license_url(build_usd, constant):
    """Turn a pinned GitHub source archive URL into that tag's LICENSE.txt."""
    found = re.search(
        r'^%s\s*=\s*"https://github\.com/([^/"]+/[^/"]+)/archive/(?:refs/tags/)?([^/"]+)\.zip"'
        % constant, build_usd, re.M)
    if not found:
        raise SystemExit("build_usd.py no longer pins %s as a GitHub archive" % constant)
    return "https://raw.githubusercontent.com/%s/%s/LICENSE.txt" % found.groups()


def fetch(url, waits=(5, 15, 45, 90)):
    """Download a text, trying again after an overloaded server or a lost connection."""
    for wait in (*waits, None):
        try:
            with urllib.request.urlopen(url, timeout=60) as reply:
                return reply.read().decode("utf-8")
        except OSError as error:  # URLError, HTTPError and timeouts
            code = getattr(error, "code", None)
            if wait is None or (code is not None and code != 429 and code < 500):
                raise
            print("%s: %s, trying again in %d s" % (url, error, wait), flush=True)
            time.sleep(wait)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--emscripten", required=True, help="the emscripten folder inside emsdk")
    ap.add_argument("--out", required=True, help="file to write")
    args = ap.parse_args()

    build_usd = read(EXTERNAL / "openusd" / "build_scripts" / "build_usd.py")
    sections = [
        ("USDBindings (this repository)", read(REPO / "LICENSE") + "\n" + read(REPO / "NOTICE")),
        ("OpenUSD", read(EXTERNAL / "openusd" / "LICENSE.txt")),
        ("MaterialX", read(EXTERNAL / "materialx" / "LICENSE")),
        ("MaterialX third-party projects", read(EXTERNAL / "materialx" / "THIRD-PARTY.md")),
        ("usd-wg-webview", read(EXTERNAL / "usd-wg-webview" / "LICENSE")),
    ]
    sections += [(name, fetch(pinned_license_url(build_usd, constant)))
                 for name, constant in DOWNLOADED]
    sections += [(name, read(Path(args.emscripten) / rel)) for name, rel in EMSCRIPTEN]

    text = "Third-party licences for the USDBindings WebAssembly module\n"
    for name, body in sections:
        if not body.strip():
            raise SystemExit("empty licence text for %s" % name)
        text += "\n== %s ==\n\n%s\n" % (name, body.strip())
    Path(args.out).write_text(text, encoding="utf-8", newline="\n")
    print("wrote %s: %d sections" % (args.out, len(sections)))


if __name__ == "__main__":
    main()
