"""Verified release checking and application through the Windows installer.

Automatic application is intentionally conservative: it requires a release asset
with a published SHA-256 digest, downloads it outside the live install, and
launches the verified Inno Setup installer. Inno Setup owns elevation, file
replacement, shortcuts, uninstall metadata, and upgrade handling.
"""
from __future__ import annotations

import hashlib
import re
import subprocess
import tempfile
from pathlib import Path
from xml.etree import ElementTree as ET

import requests
from packaging import version

from .. import GITHUB_REPO, RELEASES_URL, __version__
from ..logs import get_logger
from ..results import OpResult

log = get_logger("Updater")
API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
FEED_URL = f"https://github.com/{GITHUB_REPO}/releases.atom"
MAX_UPDATE_BYTES = 512 * 1024 * 1024
_SHA256 = re.compile(r"^(?:sha256:)?([0-9a-fA-F]{64})$")


def is_newer(remote: str, local: str) -> bool:
    try:
        return version.parse(remote) > version.parse(local)
    except version.InvalidVersion:
        return False


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _asset_rows(raw: object) -> list[dict]:
    rows = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", ""))
        url = str(item.get("browser_download_url", ""))
        if name and (url.startswith("https://api.github.com/") or url.startswith("https://github.com/")):
            rows.append({"name": name, "url": url, "size": int(item.get("size", 0) or 0),
                         "digest": str(item.get("digest", ""))})
    return rows


def _from_api() -> dict | None:
    try:
        r = requests.get(API_URL, timeout=8)
        r.raise_for_status()
        j = r.json()
        return {"version": str(j.get("tag_name", "")).lstrip("v"),
                "notes": j.get("body") or "No release notes.",
                "published": (j.get("published_at") or "")[:10],
                "assets": _asset_rows(j.get("assets"))}
    except (requests.RequestException, ValueError, TypeError) as exc:
        log.error("Release API failed: %s", exc)
        return None


def _from_atom() -> dict | None:
    try:
        r = requests.get(FEED_URL, timeout=8)
        r.raise_for_status()
        ns = {"a": "http://www.w3.org/2005/Atom"}
        entry = ET.fromstring(r.content).find("a:entry", ns)
        title = entry.find("a:title", ns).text if entry is not None else ""
        m = re.search(r"v?(\d+\.\d+\.\d+)", title or "")
        return {"version": m.group(1), "notes": "", "published": "", "assets": []} if m else None
    except (requests.RequestException, ET.ParseError, AttributeError) as exc:
        log.error("Atom feed failed: %s", exc)
        return None


def _asset_for(rel: dict) -> dict | None:
    """Return only a signed release installer; never auto-apply a raw EXE or source ZIP."""
    assets = rel.get("assets", [])
    choices = [a for a in assets if a["name"].lower().endswith(".exe") and
               ("setup" in a["name"].lower() or "installer" in a["name"].lower())]
    if not choices:
        return None
    preferred = [a for a in choices if "labmanager" in a["name"].lower() or "lab_manager" in a["name"].lower()]
    return (preferred or choices)[0]


def check_for_update() -> OpResult:
    rel = _from_api() or _from_atom()
    if not rel or not rel["version"]:
        return OpResult.failure(f"Could not determine the latest version. Check {RELEASES_URL} manually.", url=RELEASES_URL)
    newer = is_newer(rel["version"], __version__)
    asset = _asset_for(rel) if newer else None
    msg = (f"New version available: v{rel['version']} (you have v{__version__})." if newer
           else f"You are running the latest version (v{__version__}).")
    return OpResult.success(msg, update_available=newer, current=__version__, latest=rel["version"],
                            notes=str(rel["notes"])[:1200], published=rel["published"], url=RELEASES_URL,
                            auto_update_available=bool(asset), asset_name=asset["name"] if asset else "")


def _download(url: str, target: Path, expected_size: int = 0) -> None:
    with requests.get(url, stream=True, timeout=(8, 60), headers={"Accept": "application/octet-stream"}) as r:
        r.raise_for_status()
        length = int(r.headers.get("Content-Length", expected_size or 0) or 0)
        if length > MAX_UPDATE_BYTES:
            raise ValueError("The update asset is larger than the safe download limit.")
        total = 0
        with open(target, "wb") as out:
            for chunk in r.iter_content(1 << 20):
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_UPDATE_BYTES:
                    raise ValueError("The update download exceeded the safe size limit.")
                out.write(chunk)
        if length and total != length:
            raise ValueError("The update download was incomplete.")


def download_and_schedule(ctx, expected_version: str | None = None) -> OpResult:
    """Download, verify, and launch the signed Inno Setup installer."""
    rel = _from_api()
    if not rel or not rel.get("version") or not is_newer(rel["version"], __version__):
        return OpResult.failure("No newer verified release is available.")
    if expected_version and rel["version"] != expected_version:
        return OpResult.failure("The release changed while it was being prepared. Check again.")
    asset = _asset_for(rel)
    if not asset:
        return OpResult.failure("This release has no compatible installer asset. Use the release page manually.", url=RELEASES_URL)
    match = _SHA256.match(asset.get("digest", ""))
    if not match:
        return OpResult.failure("This release has no published SHA-256 digest; automatic installation was refused.", url=RELEASES_URL)

    stage = Path(tempfile.mkdtemp(prefix="labmanager-update-", dir=str(ctx.paths.appdata)))
    installer = stage / asset["name"]
    try:
        _download(asset["url"], installer, asset.get("size", 0))
        actual = sha256_of(installer)
        if actual.lower() != match.group(1).lower():
            raise ValueError("The downloaded installer failed SHA-256 verification.")
        subprocess.Popen([str(installer), "/SP-"], cwd=str(stage), close_fds=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return OpResult.success("Installer verified and launched. Follow the setup prompts to complete the update.",
                                version=rel["version"], asset=asset["name"], digest=actual)
    except (OSError, ValueError, requests.RequestException) as exc:
        try:
            installer.unlink(missing_ok=True)
            stage.rmdir()
        except OSError:
            pass
        return OpResult.failure(f"Update was not applied: {exc}", url=RELEASES_URL)
