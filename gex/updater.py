"""Check the official release feed and install matching, verified archives."""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from http.client import HTTPException
import json
import logging
import os
from pathlib import Path, PurePosixPath
import platform
import plistlib
import posixpath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from time import monotonic
import unicodedata
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile, ZipFile

from . import __version__
from .config import ROOT, write_json

LOG = logging.getLogger(__name__)
REPO = "https://github.com/3YI29/gex-key-levels"
LATEST = "https://api.github.com/repos/3YI29/gex-key-levels/releases/latest"
PREFERENCES = Path.home() / ".gex_key_levels" / "updates.json"
TIMEOUT = 6
MAX_ZIP = 512 * 1024**2
MAX_UNPACKED = 1536 * 1024**2
MAX_JSON = 2 * 1024**2
APP_NAME = "GEX Key Levels.app"
BUNDLE_ID = "io.github.3yi29.gex-key-levels"
ROOT_FILES = {".gitignore", ".gitattributes", "LICENSE", "README.md", "requirements.txt",
              "config.example.json", "start.bat", "start_gex.bat"}
TREES = {"gex": ".py", "locales": ".json", "tests": ".py"}
RELEASE_HOSTS = {"github.com", "release-assets.githubusercontent.com",
                 "objects.githubusercontent.com", "github-releases.githubusercontent.com"}


class UpdateError(ValueError):
    """The downloaded release cannot be installed safely."""


class RollbackError(UpdateError):
    """Some original files could not be restored and the backup was retained."""

    def __init__(self, backup):
        super().__init__("Could not restore all original files")
        self.backup = backup


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int
    sha256: str | None


@dataclass(frozen=True)
class Release:
    tag: str
    notes: str
    asset: Asset | None

    @property
    def page(self):
        return f"{REPO}/releases/tag/{self.tag}"


@dataclass(frozen=True)
class InstallResult:
    state: str
    folder: Path | None = None


def version_key(value):
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"v?(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})", value, re.ASCII)
    return tuple(map(int, match.groups())) if match else None


def select_asset(assets, tag, system, machine):
    version = tag.removeprefix("v")
    stem = f"gex-key-levels-v{version}"
    if system == "Windows":
        candidates = [f"{stem}-windows-source.zip", f"{stem}-windows.zip", f"{stem}-source.zip", f"{stem}.zip",
                      "gex-key-levels-windows.zip", "gex-key-levels.zip"]
    elif system == "Darwin":
        arch = {"aarch64": "arm64", "amd64": "x86_64"}.get(machine.lower(), machine.lower())
        if arch not in {"arm64", "x86_64"}:
            return None
        candidates = [f"{stem}-macos-{arch}.zip", f"gex-key-levels-macos-{arch}.zip"]
    else:
        return None
    if not isinstance(assets, list):
        return None
    for name in candidates:
        url = f"{REPO}/releases/download/{tag}/{name}"
        for row in assets:
            if (not isinstance(row, dict) or row.get("name") != name
                    or row.get("browser_download_url") != url or row.get("state", "uploaded") != "uploaded"):
                continue
            size = row.get("size")
            digest = row.get("digest") or ""
            if type(size) is not int or not 0 < size <= MAX_ZIP or not isinstance(digest, str):
                continue
            match = re.fullmatch(r"sha256:([0-9a-fA-F]{64})", digest)
            return Asset(name, url, size, match[1].lower() if match else None)
    return None


def parse_release(payload, installed=__version__, system=None, machine=None):
    if not isinstance(payload, dict) or payload.get("draft") or payload.get("prerelease"):
        return None
    tag = payload.get("tag_name")
    latest = version_key(tag) if isinstance(tag, str) else None
    current = version_key(installed)
    if not latest or not current or latest <= current:
        return None
    notes = payload.get("body") or ""
    summary = "\n".join(notes[:6000].splitlines()[:35]).strip() if isinstance(notes, str) else ""
    return Release(tag, summary, select_asset(payload.get("assets"), tag, system or platform.system(),
                                               machine or platform.machine()))


def read_skipped(path=PREFERENCES):
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get("skip")
        return version_key(value) if isinstance(value, str) else None
    except (OSError, ValueError, AttributeError):
        return None


def skip_release(release, path=PREFERENCES):
    try:
        write_json(path, {"skip": release.tag})
    except OSError:
        LOG.debug("Could not save update preference", exc_info=True)


class ReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        location = urlsplit(newurl)
        if (location.scheme != "https" or location.hostname not in RELEASE_HOSTS
                or location.username or location.password or location.port not in (None, 443)):
            raise UpdateError("Untrusted release download redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def check_latest():
    """Network/JSON errors return a silent failure distinct from no update."""
    request = Request(LATEST, headers={"Accept": "application/vnd.github+json", "User-Agent": "GEX-Key-Levels"})
    try:
        with build_opener(ReleaseRedirect()).open(request, timeout=TIMEOUT) as response:
            body = response.read(MAX_JSON + 1)
        if len(body) > MAX_JSON:
            raise UpdateError("Release metadata is too large")
        return True, parse_release(json.loads(body))
    except (OSError, ValueError, HTTPException):
        LOG.debug("Update check unavailable", exc_info=True)
        return False, None


def download(release, folder):
    asset = release.asset
    if not asset or not asset.sha256:
        raise UpdateError("Release asset has no trusted checksum")
    if (Path(asset.name).name != asset.name or not 0 < asset.size <= MAX_ZIP
            or asset.url != f"{REPO}/releases/download/{release.tag}/{asset.name}"):
        raise UpdateError("Invalid release asset")
    path = folder / asset.name
    request = Request(asset.url, headers={"User-Agent": "GEX-Key-Levels"})
    sha = hashlib.sha256()
    amount = 0
    deadline = monotonic() + 180
    with build_opener(ReleaseRedirect()).open(request, timeout=TIMEOUT) as response, path.open("xb") as output:
        while block := response.read(128 * 1024):
            amount += len(block)
            if amount > asset.size or monotonic() > deadline:
                raise UpdateError("Release download exceeded expected limits")
            sha.update(block)
            output.write(block)
    if amount != asset.size or sha.hexdigest() != asset.sha256:
        raise UpdateError("Release asset did not match the official checksum")
    return path


def entry_mode(info):
    return stat.S_IFMT(info.external_attr >> 16)


def safe_parts(name):
    parts = name.rstrip("/").split("/")
    if any(not part or part in {".", ".."} or part.rstrip(" .") != part
           or any(char in part for char in '\\:<>|?*"') or any(ord(char) < 32 for char in part)
           or re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]", part.split(".")[0], re.I)
           for part in parts):
        raise UpdateError("Unsafe ZIP path")
    return tuple(parts)


def inspect_zip(archive):
    entries = {}
    folded_entries = {}
    contents = archive.infolist()
    if len(contents) > 40000 or sum(info.file_size for info in contents) > MAX_UNPACKED:
        raise UpdateError("Release archive is too large")
    for info in contents:
        parts = safe_parts(info.orig_filename)
        folded = folded_parts(parts)
        kind = entry_mode(info)
        if folded in folded_entries or kind not in (0, stat.S_IFDIR, stat.S_IFREG, stat.S_IFLNK):
            raise UpdateError("Duplicate or special ZIP entry")
        folded_entries[folded] = info
        entries[parts] = info
    for parts in folded_entries:
        for depth in range(1, len(parts)):
            ancestor = folded_entries.get(parts[:depth])
            if ancestor and not ancestor.is_dir():
                raise UpdateError("ZIP entry descends through a file or symlink")
    if archive.testzip() is not None:
        raise UpdateError("Release ZIP failed its integrity check")
    return entries


def folded_parts(parts):
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in parts)


def source_files(entries):
    roots = [parts[:-2] for parts in entries if parts[-2:] == ("gex", "__init__.py")]
    if len(roots) != 1 or roots[0] not in ((), ("gex-key-levels",)):
        raise UpdateError("Windows source package has an unexpected layout")
    root = roots[0]
    if any(entry_mode(info) == stat.S_IFLNK for info in entries.values()):
        raise UpdateError("Windows source ZIP contains a symlink")
    files = {}
    for parts, info in entries.items():
        relative = parts[len(root):]
        if parts[:len(root)] != root or not relative or info.is_dir():
            continue
        if len(relative) == 1 and relative[0] in ROOT_FILES:
            files[Path(*relative)] = info
        elif len(relative) > 1 and TREES.get(relative[0]) == Path(relative[-1]).suffix:
            files[Path(*relative)] = info
    required = ("start.bat", "config.example.json", "gex/__main__.py", "gex/ui.py", "requirements.txt",
                "locales/en.json")
    if any(Path(name) not in files for name in required):
        raise UpdateError("Windows source package is incomplete")
    return files


def ensure_destination(path, root, protected):
    resolved = path.resolve()
    if (not resolved.is_relative_to(root) or any(resolved.is_relative_to(item) or item.is_relative_to(resolved)
                                                for item in protected)):
        raise UpdateError("Update target overlaps user data or leaves the installation")
    for item in (path, *path.parents):
        if item == root:
            break
        if item.is_symlink() or (hasattr(item, "is_junction") and item.is_junction()):
            raise UpdateError("Update target uses a link")


def replace_source(archive, files, target, protected):
    if not target.is_absolute() or not (target / "start.bat").is_file() or (target / ".git").exists():
        raise UpdateError("The current folder is not an extracted Windows release")
    for relative in files:
        ensure_destination(target / relative, target, protected)
    workspace = Path(tempfile.mkdtemp(prefix=".gex-update-", dir=target.parent))
    previous, fresh = workspace / "previous", workspace / "new"
    changes = []
    try:
        for relative, info in files.items():
            incoming = fresh / relative
            incoming.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, incoming.open("xb") as destination:
                shutil.copyfileobj(source, destination)
        for relative in files:
            current, backup = target / relative, previous / relative
            current.parent.mkdir(parents=True, exist_ok=True)
            if current.exists():
                if not current.is_file():
                    raise UpdateError("A source file would overwrite a directory")
                backup.parent.mkdir(parents=True, exist_ok=True)
                current.replace(backup)
                changes.append((current, backup))
            else:
                changes.append((current, None))
            (fresh / relative).replace(current)
    except Exception:
        failed_restore = False
        for current, backup in reversed(changes):
            try:
                if backup:
                    backup.replace(current)
                elif current.exists():
                    current.unlink()
            except OSError:
                failed_restore = True
        if failed_restore:
            raise RollbackError(previous)
        shutil.rmtree(workspace, ignore_errors=True)
        raise
    return previous


def app_folder(entries, archive):
    roots = {parts[:parts.index(APP_NAME) + 1] for parts in entries
             if APP_NAME in parts and parts[0] != "__MACOSX"}
    if len(roots) != 1:
        raise UpdateError("The archive must contain one GEX app")
    root = roots.pop()
    if root not in ((APP_NAME,), ("distribution", APP_NAME)):
        raise UpdateError("Unexpected macOS bundle path")
    for parts, info in entries.items():
        if entry_mode(info) != stat.S_IFLNK:
            continue
        if parts[:len(root)] != root or info.file_size > 4096:
            raise UpdateError("Unexpected macOS archive symlink")
        target = archive.read(info).decode("utf-8", errors="strict")
        resolving = posixpath.normpath(posixpath.join(*parts[:-1], target))
        if (not target or "\0" in target or "\\" in target or posixpath.isabs(target)
                or PurePosixPath(resolving).parts[:len(root)] != root):
            raise UpdateError("The macOS bundle has an external symlink")
    if root + ("Contents", "Info.plist") not in entries:
        raise UpdateError("App bundle metadata is missing")
    return Path(*root)


def replace_app(zip_path, relative, target, protected):
    if target.suffix != ".app" or target.is_symlink() or not target.is_dir():
        raise UpdateError("A writable installed app is not available")
    ensure_destination(target, target.parent.resolve(), protected)
    workspace = Path(tempfile.mkdtemp(prefix=".gex-update-", dir=target.parent))
    previous = workspace / ("previous-" + target.name)
    extracted = workspace / "extracted"
    extracted.mkdir()
    try:
        subprocess.run(["/usr/bin/ditto", "-x", "-k", str(zip_path), str(extracted)], check=True, timeout=120)
        incoming = extracted / relative
        for member in incoming.rglob("*"):
            if member.is_symlink() and not member.resolve().is_relative_to(incoming.resolve()):
                raise UpdateError("The extracted macOS bundle has an external symlink")
        with (incoming / "Contents" / "Info.plist").open("rb") as stream:
            if plistlib.load(stream).get("CFBundleIdentifier") != BUNDLE_ID:
                raise UpdateError("Unexpected macOS app identifier")
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(incoming)],
                       check=True, timeout=60, capture_output=True)
        target.replace(previous)
        try:
            incoming.replace(target)
        except OSError:
            try:
                previous.replace(target)
            except OSError:
                raise RollbackError(previous)
            raise
    except RollbackError:
        raise
    except Exception:
        shutil.rmtree(workspace, ignore_errors=True)
        raise
    shutil.rmtree(extracted, ignore_errors=True)
    return previous


def running_target(system):
    if system == "Windows" and not getattr(sys, "frozen", False):
        return ROOT.resolve()
    if system == "Darwin" and getattr(sys, "frozen", False):
        for path in Path(sys.executable).resolve().parents:
            if path.suffix == ".app":
                return path
    return None


@contextmanager
def installation_lock(target):
    """Prevent two dashboard processes from replacing the same installation."""
    path = target.parent / f".{target.name}.gex-update.lock"
    if path.is_symlink():
        raise UpdateError("Update lock uses a link")
    with path.open("a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def install_release(release, protected=()):
    folder = None
    validated = False
    try:
        folder = Path(tempfile.mkdtemp(prefix="gex-download-"))
        downloaded = download(release, folder)
        system = platform.system()
        target = running_target(system)
        protected = tuple(path.resolve() for path in protected)
        with ZipFile(downloaded) as archive:
            entries = inspect_zip(archive)
            if system == "Windows":
                files = source_files(entries)
                validated = True
                if not target:
                    return InstallResult("manual", folder)
                with installation_lock(target):
                    backup = replace_source(archive, files, target, protected)
            elif system == "Darwin":
                relative = app_folder(entries, archive)
                validated = True
                if not target:
                    return InstallResult("manual", folder)
                with installation_lock(target):
                    backup = replace_app(downloaded, relative, target, protected)
            else:
                return InstallResult("manual", folder)
        shutil.rmtree(folder, ignore_errors=True)
        return InstallResult("installed", backup)
    except RollbackError as error:
        LOG.exception("GEX update could not restore all original files")
        return InstallResult("rollback", error.backup)
    except (OSError, ValueError, RuntimeError, HTTPException, BadZipFile, subprocess.SubprocessError,
            plistlib.InvalidFileException):
        LOG.debug("GEX update could not be installed", exc_info=True)
        if validated:
            return InstallResult("manual", folder)
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
        return InstallResult("failed")
