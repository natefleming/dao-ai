"""Databricks Volume backend for Deep Agents middleware.

This module provides a ``DatabricksVolumeBackend`` that implements the
deepagents ``BackendProtocol``, enabling agents to read and write files
in Databricks Unity Catalog Volumes.

All file operations are mapped to the Databricks SDK ``WorkspaceClient.files``
API. Paths within the agent are relative to the volume root (e.g.
``/data/file.txt`` maps to ``/Volumes/catalog/schema/volume/data/file.txt``).

Example:
    from dao_ai.middleware.backends.volume import DatabricksVolumeBackend

    backend = DatabricksVolumeBackend(
        volume_path="/Volumes/my_catalog/my_schema/agent_workspace",
    )

    # Or using VolumePathModel from config:
    from dao_ai.config import VolumePathModel, VolumeModel, SchemaModel

    volume_path = VolumePathModel(
        volume=VolumeModel(
            name="agent_workspace",
            schema=SchemaModel(
                catalog_name="my_catalog",
                schema_name="my_schema",
            ),
        ),
    )
    backend = DatabricksVolumeBackend(volume_path=volume_path)

YAML Config:
    middleware:
      - name: dao_ai.middleware.filesystem.create_filesystem_middleware
        args:
          backend_type: volume
          volume_path: /Volumes/my_catalog/my_schema/agent_workspace
"""

from __future__ import annotations

import io
from datetime import datetime
from typing import TYPE_CHECKING

from databricks.sdk import WorkspaceClient
from deepagents.backends.protocol import (
    BackendProtocol,
    EditResult,
    FileDownloadResponse,
    FileInfo,
    FileUploadResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.utils import (
    InvalidGlobPatternError,
    compile_grep_include_glob,
    grep_matches_from_files,
    perform_string_replacement,
    slice_read_response,
)
from loguru import logger

if TYPE_CHECKING:
    from dao_ai.config import VolumePathModel

__all__ = [
    "DatabricksVolumeBackend",
]


def _agent_dir(path: str | None) -> str:
    """Normalize an agent-relative directory path to ``/``-rooted form.

    ``None`` and empty strings mean the volume root. Trailing slashes are
    dropped so the result can be used as a prefix with ``+ "/"``.
    """
    if not path:
        return "/"
    return "/" + path.strip().strip("/")


class DatabricksVolumeBackend(BackendProtocol):
    """Backend that reads and writes files in Databricks Unity Catalog Volumes.

    This backend maps the deepagents filesystem abstraction to Databricks
    Volumes via the ``WorkspaceClient.files`` API. Agent-visible paths are
    relative to the configured volume root.

    Args:
        volume_path: The volume root path. Can be:
            - A string like ``"/Volumes/catalog/schema/volume"``
            - A ``VolumePathModel`` instance (resolved via ``full_name``)
        w: Optional ``WorkspaceClient`` instance. If not provided, one is
            created using environment-based authentication.

    Example:
        >>> backend = DatabricksVolumeBackend(
        ...     volume_path="/Volumes/my_catalog/my_schema/workspace",
        ... )
        >>> listing = backend.ls("/")
    """

    def __init__(
        self,
        volume_path: str | VolumePathModel,
        w: WorkspaceClient | None = None,
    ) -> None:
        from dao_ai.config import VolumePathModel

        if isinstance(volume_path, VolumePathModel):
            self._root = volume_path.full_name.rstrip("/")
        else:
            self._root = volume_path.rstrip("/")

        if not self._root.startswith("/Volumes/"):
            raise ValueError(
                f"volume_path must start with '/Volumes/': got {self._root!r}"
            )

        self._w = w or WorkspaceClient()
        logger.debug(
            "DatabricksVolumeBackend initialized",
            volume_root=self._root,
        )

    # ------------------------------------------------------------------
    # Path helpers
    # ------------------------------------------------------------------

    def _abs_path(self, path: str) -> str:
        """Map an agent-relative path to the absolute volume path."""
        path = path.strip()
        if not path or path == "/":
            return self._root
        clean = path.lstrip("/")
        return f"{self._root}/{clean}"

    def _rel_path(self, abs_path: str) -> str:
        """Map an absolute volume path back to an agent-relative path."""
        if abs_path.startswith(self._root):
            suffix = abs_path[len(self._root) :]
            return suffix if suffix else "/"
        return abs_path

    @staticmethod
    def _relative_to(path: str, base: str) -> str:
        """Return ``path`` relative to the search root ``base``.

        Glob and grep include patterns are matched against this form, so a
        pattern without ``/`` matches a basename at any depth below ``base``.
        """
        if base == "/":
            return path.lstrip("/")
        prefix = base + "/"
        if path.startswith(prefix):
            return path[len(prefix) :]
        return path.lstrip("/")

    def _download_text(self, abs_path: str) -> str:
        """Download a volume file and decode it as UTF-8 text.

        Raises:
            Exception: If the download fails, or ``UnicodeDecodeError`` if the
                file is not UTF-8 text.
        """
        resp = self._w.files.download(abs_path)
        raw_bytes = resp.contents.read()
        return raw_bytes.decode("utf-8")

    # ------------------------------------------------------------------
    # BackendProtocol implementation
    # ------------------------------------------------------------------

    def ls(self, path: str) -> LsResult:
        """List files and directories directly under the given directory.

        Args:
            path: Agent-relative directory path (e.g. ``"/"``, ``"/data"``).

        Returns:
            ``LsResult`` with ``entries`` (``FileInfo`` dicts carrying ``path``,
            ``is_dir``, and best-effort ``size`` / ``modified_at``), or
            ``error`` when the directory cannot be listed.
        """
        abs_dir = self._abs_path(path)
        try:
            entries = list(self._w.files.list_directory_contents(abs_dir))
        except Exception as exc:
            logger.warning(
                "ls failed",
                path=abs_dir,
                error=str(exc),
            )
            return LsResult(error=f"Cannot list '{path}': {exc}")

        results: list[FileInfo] = []
        for entry in entries:
            is_dir = bool(entry.is_directory)
            entry_name = entry.name or ""
            # Build agent-relative path
            if path == "/" or path == "":
                rel = f"/{entry_name}"
            else:
                normalized = path.rstrip("/")
                rel = f"{normalized}/{entry_name}"
            if is_dir:
                rel = rel.rstrip("/") + "/"

            info: FileInfo = {
                "path": rel,
                "is_dir": is_dir,
            }
            if entry.file_size is not None:
                info["size"] = int(entry.file_size)
            if entry.last_modified is not None:
                if isinstance(entry.last_modified, datetime):
                    info["modified_at"] = entry.last_modified.isoformat()
                else:
                    info["modified_at"] = str(entry.last_modified)
            results.append(info)

        results.sort(key=lambda x: x.get("path", ""))
        return LsResult(entries=results)

    def read(
        self,
        file_path: str,
        offset: int = 0,
        limit: int = 2000,
    ) -> ReadResult:
        """Read a window of lines from a file.

        Returns raw, unnumbered content. Line-number formatting and read
        pagination notices are applied by the filesystem middleware, not here.

        Args:
            file_path: Agent-relative file path.
            offset: Line offset (0-indexed).
            limit: Maximum number of lines to return.

        Returns:
            ``ReadResult`` carrying the window in ``file_data`` and its
            pagination metadata, or ``error`` if the file cannot be read.
        """
        abs_path = self._abs_path(file_path)
        try:
            content = self._download_text(abs_path)
        except UnicodeDecodeError:
            return ReadResult(
                error=f"File '{file_path}' is not UTF-8 text and cannot be read as text"
            )
        except Exception as exc:
            return ReadResult(error=f"File '{file_path}' not found ({exc})")

        return slice_read_response(
            {"content": content, "encoding": "utf-8"},
            offset,
            limit,
        )

    def write(
        self,
        file_path: str,
        content: str,
    ) -> WriteResult:
        """Write content to a file, creating it or replacing it if it exists.

        This follows the deepagents 0.7 protocol and the ``write_file`` tool
        description, which tells the model that an existing file is replaced.

        Args:
            file_path: Agent-relative path for the file.
            content: Text content to write.

        Returns:
            ``WriteResult`` with ``path`` on success, or ``error``.
        """
        abs_path = self._abs_path(file_path)
        try:
            # Ensure parent directory exists
            parent = abs_path.rsplit("/", 1)[0]
            if parent and parent != self._root:
                try:
                    self._w.files.create_directory(parent)
                except Exception:
                    pass  # Directory may already exist

            data = content.encode("utf-8")
            self._w.files.upload(
                abs_path,
                contents=io.BytesIO(data),
                overwrite=True,
            )
            return WriteResult(path=file_path)
        except Exception as exc:
            return WriteResult(error=f"Error writing file '{file_path}': {exc}")

    def edit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        """Edit a file by replacing string occurrences.

        Args:
            file_path: Agent-relative file path.
            old_string: Text to find and replace.
            new_string: Replacement text.
            replace_all: If True, replace all occurrences.

        Returns:
            ``EditResult`` with ``path`` and ``occurrences`` on success, or
            ``error``.
        """
        abs_path = self._abs_path(file_path)

        try:
            content = self._download_text(abs_path)
        except UnicodeDecodeError:
            return EditResult(error=f"Error: File '{file_path}' is not UTF-8 text")
        except Exception:
            return EditResult(error=f"Error: File '{file_path}' not found")

        # Perform replacement
        result = perform_string_replacement(
            content, old_string, new_string, replace_all
        )
        if isinstance(result, str):
            return EditResult(error=result)

        new_content, occurrences = result

        # Upload modified content
        try:
            data = new_content.encode("utf-8")
            self._w.files.upload(
                abs_path,
                contents=io.BytesIO(data),
                overwrite=True,
            )
            return EditResult(
                path=file_path,
                occurrences=int(occurrences),
            )
        except Exception as exc:
            return EditResult(error=f"Error editing file '{file_path}': {exc}")

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        """Search for a literal text pattern in files under ``path``.

        Downloads the candidate files and delegates matching to deepagents'
        ``grep_matches_from_files`` so literal matching, ``ignore_case`` and
        ``max_count`` behave the same as on the other backends.

        Args:
            pattern: Literal string to search for (not a regex).
            path: Optional directory to search in. Defaults to the volume root.
            glob: Optional include pattern filtering which files are searched.
            max_count: Optional total cap on the number of matches returned.
            ignore_case: Match ``pattern`` case-insensitively.

        Returns:
            ``GrepResult`` with ``matches`` (``path``, ``line``, ``text``), or
            ``error`` when ``glob`` is an invalid pattern.
        """
        search_path = _agent_dir(path)

        matcher = None
        if glob:
            try:
                matcher = compile_grep_include_glob(glob)
            except InvalidGlobPatternError as exc:
                return GrepResult(error=str(exc))

        files: dict[str, dict[str, str]] = {}
        for file_info in self._list_recursive(search_path):
            file_rel = file_info["path"]
            if matcher is not None and not matcher(
                self._relative_to(file_rel, search_path)
            ):
                continue
            try:
                text = self._download_text(self._abs_path(file_rel))
            except Exception as exc:
                logger.debug(
                    "grep skipped unreadable file",
                    path=file_rel,
                    error=str(exc),
                )
                continue
            files[file_rel] = {"content": text, "encoding": "utf-8"}

        return grep_matches_from_files(
            files,
            pattern,
            path=search_path,
            max_count=max_count,
            ignore_case=ignore_case,
        )

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        """Find files matching a glob pattern.

        Matching follows the shared backend include-glob contract: a pattern
        without ``/`` matches the basename at any depth under ``path``, and a
        pattern with ``/`` matches relative to ``path`` with ``**`` support.

        Args:
            pattern: Glob pattern (e.g. ``"*.py"``, ``"**/*.txt"``).
            path: Base directory to search from. Defaults to the volume root.

        Returns:
            ``GlobResult`` with matching file ``FileInfo`` entries, or ``error``
            when ``pattern`` is refused by the matcher.
        """
        search_path = _agent_dir(path)
        try:
            matcher = compile_grep_include_glob(pattern)
        except InvalidGlobPatternError as exc:
            return GlobResult(error=str(exc))

        matches: list[FileInfo] = [
            file_info
            for file_info in self._list_recursive(search_path)
            if matcher(self._relative_to(file_info["path"], search_path))
        ]
        matches.sort(key=lambda x: x.get("path", ""))
        return GlobResult(matches=matches)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """Upload multiple files to the volume.

        Args:
            files: List of ``(path, content_bytes)`` tuples.

        Returns:
            List of ``FileUploadResponse`` objects.
        """
        responses: list[FileUploadResponse] = []
        for rel_path, content_bytes in files:
            abs_path = self._abs_path(rel_path)
            try:
                parent = abs_path.rsplit("/", 1)[0]
                if parent and parent != self._root:
                    try:
                        self._w.files.create_directory(parent)
                    except Exception:
                        pass
                self._w.files.upload(
                    abs_path,
                    contents=io.BytesIO(content_bytes),
                    overwrite=True,
                )
                responses.append(FileUploadResponse(path=rel_path, error=None))
            except PermissionError:
                responses.append(
                    FileUploadResponse(path=rel_path, error="permission_denied")
                )
            except Exception:
                responses.append(
                    FileUploadResponse(path=rel_path, error="invalid_path")
                )
        return responses

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        """Download multiple files from the volume.

        Args:
            paths: List of agent-relative file paths.

        Returns:
            List of ``FileDownloadResponse`` objects.
        """
        responses: list[FileDownloadResponse] = []
        for rel_path in paths:
            abs_path = self._abs_path(rel_path)
            try:
                resp = self._w.files.download(abs_path)
                content = resp.contents.read()
                responses.append(
                    FileDownloadResponse(path=rel_path, content=content, error=None)
                )
            except Exception:
                responses.append(
                    FileDownloadResponse(
                        path=rel_path,
                        content=None,
                        error="file_not_found",
                    )
                )
        return responses

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _list_recursive(self, path: str) -> list[FileInfo]:
        """Recursively list all files under the given path.

        A directory that cannot be listed is logged and skipped, so one
        unreadable subtree does not abort a glob or grep.

        Args:
            path: Agent-relative directory path.

        Returns:
            Flat list of ``FileInfo`` dicts for all files (no directories).
        """
        results: list[FileInfo] = []
        stack = [path]

        while stack:
            current = stack.pop()
            listing = self.ls(current)
            if listing.error is not None:
                logger.warning(
                    "Skipping directory that could not be listed",
                    path=current,
                    error=listing.error,
                )
                continue
            for entry in listing.entries or []:
                if entry.get("is_dir"):
                    # Strip trailing slash for recursion
                    dir_path = entry["path"].rstrip("/")
                    stack.append(dir_path)
                else:
                    results.append(entry)

        return results
