#!/usr/bin/env python3
"""Builds dist/jiten_suite-<version>.ankiaddon, ready to install with Tools → Add-ons → Install from file.

Ships only the add-on's own files: the .py, .json and .md files at the top of jiten_suite/ and
.py files inside the explicit subpackages (sync, coverage, importer). Anki writes the user's
settings (meta.json, which holds the API key) and local state (user_files/) into the add-on
folder, so the build refuses to package them and checks that the default config carries no key.

    python3 tools/build_ankiaddon.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACKAGE = os.path.join(ROOT, "jiten_suite")
DIST = os.path.join(ROOT, "dist")

TOP_META_FILES = {"manifest.json", "config.json", "config.md"}
SUBPACKAGES = ("sync", "coverage", "importer", "card_info", "deck_tools")
NEVER = {"meta.json"}


def version() -> str:
    with open(os.path.join(PACKAGE, "__init__.py"), encoding="utf-8") as f:
        text = f.read()
    match = re.search(r'^__version__ = "([^"]+)"', text, re.M)
    if not match:
        sys.exit("No __version__ in jiten_suite/__init__.py")
    return match.group(1)


def files() -> list[str]:
    # Explicit allowlist: top-level files plus .py files inside the known subpackages.
    # Folders like user_files/, caches, or editor folders are never included.
    picked: list[str] = []
    for name in os.listdir(PACKAGE):
        full = os.path.join(PACKAGE, name)
        if not os.path.isfile(full) or name.startswith("."):
            continue
        if name in NEVER:
            continue
        if os.path.splitext(name)[1] != ".py" and name not in TOP_META_FILES:
            continue
        picked.append(name)

    for sub in SUBPACKAGES:
        sub_dir = os.path.join(PACKAGE, sub)
        if not os.path.isdir(sub_dir):
            sys.exit(f"Missing subpackage directory: jiten_suite/{sub}")
        for name in os.listdir(sub_dir):
            full = os.path.join(sub_dir, name)
            if not os.path.isfile(full) or name.startswith("."):
                continue
            if name in NEVER or os.path.splitext(name)[1] != ".py":
                continue
            picked.append(f"{sub}/{name}")

    return sorted(picked)


def check(paths: list[str]) -> None:
    for required in (
        "__init__.py",
        "manifest.json",
        "config.json",
        "sync/__init__.py",
        "coverage/__init__.py",
        "importer/__init__.py",
        "card_info/__init__.py",
        "deck_tools/__init__.py",
    ):
        if required not in paths:
            sys.exit(f"Missing {required}")
    for path in paths:
        parts = path.split("/")
        if "meta.json" in parts or "user_files" in parts or "__pycache__" in parts:
            sys.exit(f"Refusing to package forbidden path: {path}")

    with open(os.path.join(PACKAGE, "config.json"), encoding="utf-8") as f:
        config = json.load(f)
    if config.get("api_key"):
        sys.exit("config.json contains an API key; the shipped default must be empty")
    for entry in (config.get("profiles") or {}).values():
        if isinstance(entry, dict) and entry.get("api_key"):
            sys.exit("config.json contains an API key under profiles; the shipped default must be empty")

    with open(os.path.join(PACKAGE, "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    if manifest.get("package") != "jiten_suite":
        sys.exit("manifest.json package must be jiten_suite")

    for path in paths:
        with open(os.path.join(PACKAGE, path), encoding="utf-8") as f:
            text = f.read()
        if re.search(r"ak_[A-Za-z0-9_-]{30,}", text):
            sys.exit(f"{path} looks like it contains an API key")


def main() -> None:
    paths = files()
    check(paths)
    os.makedirs(DIST, exist_ok=True)
    out = os.path.join(DIST, f"jiten_suite-{version()}.ankiaddon")
    with open(os.path.join(PACKAGE, "manifest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    manifest["human_version"] = version()  # shown in Anki's add-on list
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in paths:
            # Files go at the root of the archive, which is the .ankiaddon layout Anki expects.
            if path == "manifest.json":
                zf.writestr(path, json.dumps(manifest, indent=4) + "\n")
            else:
                zf.write(os.path.join(PACKAGE, path), path)
    print(f"Built {os.path.relpath(out, ROOT)} ({os.path.getsize(out) // 1024} KB, {len(paths)} files)")
    for path in paths:
        print(f"  {path}")


if __name__ == "__main__":
    main()
