"""Collections of models in public Git repositories on GitHub.

Nothing is fetched unless the user asks for it. What is fetched is treated as
data from strangers: only plain text files are taken out of the archive, under
names that cannot lead out of their folder, and nothing in them is run. A model
that contains commands meets the same question as any other; see
:mod:`core.code.security`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import date
from http.client import HTTPException, HTTPResponse
from pathlib import Path, PurePosixPath
from typing import IO, Any
from urllib.parse import quote, urlsplit

from core.code.compilers import home

logger = logging.getLogger(__name__)

Progress = Callable[[int], None]
"""Is told how many bytes have arrived."""

_API = "https://api.github.com"
_SITE = "https://github.com"
_HOSTS = frozenset({"github.com", "api.github.com", "codeload.github.com"})
_AGENT = "OpenSimEDA"  # nothing about the user
_TIMEOUT = 30.0
_CHUNK = 1 << 16
_LARGEST_ANSWER = 2_000_000
_LARGEST_ARCHIVE = 300_000_000
_LARGEST_FILE = 30_000_000
_LARGEST_TOTAL = 1_000_000_000
_MOST_FILES = 60_000
_LARGEST_LICENCE = 200_000
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_BRANCH = re.compile(r"[A-Za-z0-9_][\w./-]{0,200}")
_NOTE = "collection.json"

# What model files are called; anything else stays in the archive.
_MODEL_ENDINGS = frozenset(".lib .mod .model .models .sub .subckt .cir .ckt .sp .spi .spice .inc .txt .mdl .net .prm .fam".split())
_LICENCE_NAMES = re.compile(r"(?:licen[cs]e|copying|copyright|notice)(?:[.-].*)?", re.IGNORECASE)
_RESERVED = re.compile(r"(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?", re.IGNORECASE)


class OnlineError(Exception):
    """A collection could not be fetched or read; the text is for the user."""


class CancelledError(OnlineError):
    """The user has stopped it."""


@dataclass(frozen=True)
class Source:
    """A repository. Without a branch, it is the main one."""

    owner: str
    name: str
    branch: str = ""

    @classmethod
    def parse(cls, address: str) -> Source:
        """Read an address such as ``https://github.com/owner/name`` or ``owner/name``.

        Raises:
            OnlineError: if it is anything else.
        """
        text = address.strip()
        if "://" in text:
            parts = urlsplit(text)
            if parts.scheme != "https" or parts.netloc.casefold() not in ("github.com", "www.github.com"):
                raise OnlineError("only addresses that begin with https://github.com/ can be used")
            text = parts.path
        words = text.removeprefix("github.com/").strip("/").split("/")
        branch = ""
        if len(words) > 3 and words[2] == "tree":
            branch = "/".join(words[3:])
            words = words[:2]
        if len(words) == 2:
            words[1] = words[1].removesuffix(".git")
        is_fine = len(words) == 2 and all(_NAME.fullmatch(word) and word.strip(".") for word in words)
        if not is_fine or branch and (not _BRANCH.fullmatch(branch) or ".." in branch):
            raise OnlineError("write the address of a repository, as in https://github.com/owner/name")
        return cls(words[0], words[1], branch)

    @property
    def address(self) -> str:
        """Where people can look at it."""
        return f"{_SITE}/{self.owner}/{self.name}" + (f"/tree/{self.branch}" if self.branch else "")

    @property
    def folder_name(self) -> str:
        """The name of its folder on this computer."""
        text = "~".join(filter(None, (self.owner, self.name, self.branch.replace("/", "~"))))
        return text.casefold()


DEFAULT_SOURCE = Source("kicad-spice-library", "KiCad-Spice-Library")


@dataclass(frozen=True)
class Description:
    """What GitHub says about a repository, before anything is fetched."""

    text: str
    licence: str
    size: int
    """About how many bytes the archive has; GitHub counts the history too."""


@dataclass(frozen=True)
class Collection:
    """A collection on this computer."""

    source: Source
    folder: Path
    fetched: str
    licence: str
    revision: str
    files: int

    @property
    def licence_text(self) -> str:
        """The licence in full, or an empty text."""
        for path in sorted(self.folder.iterdir()) if self.folder.is_dir() else ():
            if path.is_file() and _LICENCE_NAMES.fullmatch(path.name) and path.stat().st_size <= _LARGEST_LICENCE:
                return path.read_text("utf-8", "replace")
        return ""


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Follows GitHub to its own servers only."""

    def __init__(self, hosts: frozenset[str]) -> None:
        self._hosts = hosts

    def redirect_request(self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str, headers: Any, newurl: str) -> Any:
        parts = urlsplit(newurl)
        if parts.netloc.casefold() not in self._hosts or parts.scheme != "https" and req.type == "https":
            raise OnlineError(f"the server refers to {parts.netloc or 'another place'}, which is not part of GitHub")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class OnlineLibrary:
    """The collections in a folder, and the way to get more.

    Args:
        folder: Where they are kept; by default among the user's files.
        site: Another server in place of github.com, for tests.
        api: The same for api.github.com.
    """

    def __init__(self, folder: Path | None = None, site: str = _SITE, api: str = _API) -> None:
        self.folder = folder if folder is not None else home() / "online"
        self._site, self._api = site, api
        hosts = _HOSTS | {urlsplit(address).netloc for address in (site, api)}
        self._opener = urllib.request.build_opener(_Redirects(hosts))

    # -- on this computer ------------------------------------------------------------ #

    def collections(self) -> list[Collection]:
        """Return what has been fetched."""
        found = [self._read(path.parent) for path in sorted(self.folder.glob(f"*/{_NOTE}"))]
        return [item for item in found if item is not None]

    def collection(self, source: Source) -> Collection | None:
        """Return a collection, or None if it has not been fetched."""
        return self._read(self.folder / source.folder_name)

    @staticmethod
    def _read(folder: Path) -> Collection | None:
        try:
            data = json.loads((folder / _NOTE).read_text("utf-8"))
            source = Source(**{key: str(value) for key, value in data["source"].items()})
            return Collection(
                source, folder / "files", str(data["fetched"]), str(data["licence"]), str(data["revision"]), int(data["files"])
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def remove(self, collection: Collection) -> None:
        """Delete a collection from this computer."""
        folder = collection.folder.parent
        if folder.parent != self.folder or not (folder / _NOTE).is_file():
            raise OnlineError("that is not a collection")
        try:
            shutil.rmtree(folder)
        except OSError as exc:
            raise OnlineError(f"the collection could not be removed: {exc}") from exc

    # -- from GitHub -------------------------------------------------------------------- #

    def describe(self, source: Source) -> Description:
        """Ask GitHub about a repository. Only its name is sent.

        Raises:
            OnlineError: if there is no such repository, or no connection.
        """
        with self._open(f"{self._api}/repos/{source.owner}/{source.name}", "application/vnd.github+json") as answer:
            try:
                data = json.loads(answer.read(_LARGEST_ANSWER))
                licence = (data.get("license") or {}).get("name") or ""
                return Description(str(data.get("description") or ""), str(licence), int(data.get("size") or 0) * 1024)
            except (ValueError, AttributeError, TypeError) as exc:
                raise OnlineError("the answer from GitHub could not be read") from exc

    def fetch(
        self, source: Source, licence: str = "", progress: Progress | None = None, is_cancelled: Callable[[], bool] | None = None
    ) -> Collection:
        """Fetch a repository and take out its model files. An older copy is replaced once all is well.

        Args:
            licence: The name of its licence, as from :meth:`describe`.

        Raises:
            CancelledError: if ``is_cancelled`` says so.
            OnlineError: if anything goes wrong; an older copy then stays.
        """
        place = f"refs/heads/{quote(source.branch)}" if source.branch else "HEAD"
        address = f"{self._site}/{source.owner}/{source.name}/archive/{place}.zip"
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=self.folder, prefix="new-", ignore_cleanup_errors=True) as name:
                archive, fresh = Path(name) / "archive.zip", Path(name) / "fresh"
                self._save(address, archive, progress, is_cancelled)
                revision, count = _unpack(archive, fresh / "files", is_cancelled)
                note = {"source": asdict(source), "fetched": date.today().isoformat(), "licence": licence, "revision": revision, "files": count}
                (fresh / _NOTE).write_text(json.dumps(note, indent=1), "utf-8")
                target = self.folder / source.folder_name
                if target.exists():
                    target.rename(Path(name) / "old")
                fresh.rename(target)
        except OSError as exc:
            raise OnlineError(f"the collection could not be saved: {exc}") from exc
        found = self.collection(source)
        assert found is not None
        return found

    def _open(self, address: str, kind: str = "*/*") -> HTTPResponse:
        request = urllib.request.Request(address, headers={"User-Agent": _AGENT, "Accept": kind})
        try:
            answer: HTTPResponse = self._opener.open(request, timeout=_TIMEOUT)
            return answer
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 404:
                raise OnlineError("there is no such public repository or branch") from exc
            if exc.code in (403, 429):
                raise OnlineError("GitHub does not answer more questions at the moment; try again in an hour") from exc
            raise OnlineError(f"GitHub answered with error {exc.code}") from exc
        except (OSError, HTTPException) as exc:
            raise OnlineError(f"there is no connection to GitHub: {getattr(exc, 'reason', exc)}") from exc

    def _save(self, address: str, path: Path, progress: Progress | None, is_cancelled: Callable[[], bool] | None) -> None:
        count = 0
        with self._open(address) as answer, path.open("wb") as file:
            while True:
                try:
                    data = answer.read(_CHUNK)
                except (OSError, HTTPException) as exc:
                    raise OnlineError(f"the connection was lost: {exc}") from exc
                if not data:
                    break
                if is_cancelled is not None and is_cancelled():
                    raise CancelledError("stopped")
                count += len(data)
                if count > _LARGEST_ARCHIVE:
                    raise OnlineError("the repository is too large")
                file.write(data)
                if progress is not None:
                    progress(count)


def _wanted(archive: zipfile.ZipFile) -> Iterator[tuple[zipfile.ZipInfo, tuple[str, ...]]]:
    """Return the entries to unpack, with the parts of their names below the outermost folder."""
    for item in archive.infolist():
        parts = PurePosixPath(item.filename.replace("\\", "/")).parts[1:]
        is_link = item.external_attr >> 28 == 0xA
        if item.is_dir() or is_link or not parts or item.file_size > _LARGEST_FILE:
            continue
        is_licence = len(parts) == 1 and _LICENCE_NAMES.fullmatch(parts[0]) is not None
        if not is_licence and os.path.splitext(parts[-1])[1].casefold() not in _MODEL_ENDINGS:
            continue
        clean = tuple(re.sub(r'[<>:"|?*\x00-\x1f]', "_", part).rstrip(". ") for part in parts)
        if all(part and not _RESERVED.fullmatch(part) for part in clean) and len("/".join(clean)) < 180:
            yield item, clean


def _unpack(path: Path, target: Path, is_cancelled: Callable[[], bool] | None) -> tuple[str, int]:
    """Take the model files out of an archive; returns the revision and their number."""
    total = count = 0
    root = target.resolve()
    try:
        with zipfile.ZipFile(path) as archive:
            for item, parts in _wanted(archive):
                if is_cancelled is not None and is_cancelled():
                    raise CancelledError("stopped")
                place = target.joinpath(*parts)
                if not place.resolve().is_relative_to(root):
                    continue
                place.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as source:
                    data = source.read(_LARGEST_FILE + 1)  # whatever the archive claims
                total += len(data)
                count += 1
                if len(data) > _LARGEST_FILE or total > _LARGEST_TOTAL or count > _MOST_FILES:
                    raise OnlineError("the repository is too large")
                if b"\0" in data[:4096] and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
                    count -= 1
                    continue  # it is not text
                place.write_bytes(data)
            revision = archive.comment.decode("ascii", "replace")
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError) as exc:
        raise OnlineError("the archive is damaged") from exc
    if not count:
        raise OnlineError("there are no model files in the repository")
    return revision if re.fullmatch(r"[0-9a-f]{40}", revision) else "", count
