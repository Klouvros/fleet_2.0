#!/usr/bin/env python3
"""
Download (if needed) the official Tailwind CSS v3.4.17 standalone CLI binary into
`.tools/` (gitignored) and compile `static/css/tailwind.input.css` into minified
`static/css/tailwind.min.css` with zero Node.js dependency.

Usage:
    python scripts/build_tailwind.py
"""

from __future__ import annotations

import platform
import stat
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

TAILWIND_VERSION = "v3.4.17"
ROOT_DIR = Path(__file__).resolve().parent.parent
TOOLS_DIR = ROOT_DIR / ".tools"
INPUT_CSS = ROOT_DIR / "static" / "css" / "tailwind.input.css"
THEMES_CSS = ROOT_DIR / "static" / "css" / "themes.css"
OUTPUT_CSS = ROOT_DIR / "static" / "css" / "tailwind.min.css"
CONFIG_JS = ROOT_DIR / "tailwind.config.js"


def _resolve_binary_name() -> str:
    sys_name = platform.system().lower()
    machine = platform.machine().lower()
    is_arm = machine in ("arm64", "aarch64")

    if sys_name == "windows":
        return "tailwindcss-windows-x64.exe"
    if sys_name == "darwin":
        return "tailwindcss-macos-arm64" if is_arm else "tailwindcss-macos-x64"
    if sys_name == "linux":
        return "tailwindcss-linux-arm64" if is_arm else "tailwindcss-linux-x64"
    raise RuntimeError(f"Unsupported OS/architecture: {sys_name}/{machine}")


def ensure_tailwind_binary() -> Path:
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    bin_name = _resolve_binary_name()
    local_bin = TOOLS_DIR / f"{TAILWIND_VERSION}-{bin_name}"
    if local_bin.exists() and local_bin.stat().st_size > 1_000_000:
        return local_bin

    url = (
        f"https://github.com/tailwindlabs/tailwindcss/releases/download/"
        f"{TAILWIND_VERSION}/{bin_name}"
    )
    print(f"[tailwind] Downloading {url} -> {local_bin}")
    tmp_path = local_bin.with_suffix(local_bin.suffix + ".tmp")
    req = urllib.request.Request(url, headers={"User-Agent": "Fleet2-Tailwind-Builder/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(tmp_path, "wb") as out:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
    tmp_path.replace(local_bin)

    if platform.system().lower() != "windows":
        local_bin.chmod(local_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return local_bin


def build_css() -> None:
    if not INPUT_CSS.exists():
        raise FileNotFoundError(f"Missing input CSS: {INPUT_CSS}")
    if not CONFIG_JS.exists():
        raise FileNotFoundError(f"Missing Tailwind config: {CONFIG_JS}")

    binary = ensure_tailwind_binary()
    OUTPUT_CSS.parent.mkdir(parents=True, exist_ok=True)

    # Combine tailwind.input.css + themes.css into a single minified bundle (zero extra HTTP request)
    combined_css = INPUT_CSS.read_text(encoding="utf-8")
    if THEMES_CSS.exists():
        combined_css += "\n\n" + THEMES_CSS.read_text(encoding="utf-8")

    with tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".css",
        dir=str(INPUT_CSS.parent),
        encoding="utf-8",
        delete=False,
    ) as tmp_in:
        tmp_in.write(combined_css)
        tmp_input_path = Path(tmp_in.name)

    try:
        cmd = [
            str(binary),
            "-c",
            str(CONFIG_JS),
            "-i",
            str(tmp_input_path),
            "-o",
            str(OUTPUT_CSS),
            "--minify",
        ]
        print(f"[tailwind] Running: {' '.join(cmd)}")
        subprocess.run(cmd, cwd=str(ROOT_DIR), check=True)
    finally:
        try:
            tmp_input_path.unlink(missing_ok=True)
        except OSError:
            pass
    size_kb = OUTPUT_CSS.stat().st_size / 1024.0
    print(f"[OK] Built {OUTPUT_CSS.relative_to(ROOT_DIR)} ({size_kb:.1f} KB)")


if __name__ == "__main__":
    try:
        build_css()
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
