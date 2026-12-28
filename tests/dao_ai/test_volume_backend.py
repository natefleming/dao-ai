"""
Tests for DatabricksVolumeBackend.

Tests use a mocked WorkspaceClient to verify backend behavior without
requiring a live Databricks workspace.

Run with:
    pytest tests/dao_ai/test_volume_backend.py -v -m unit
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from unittest.mock import MagicMock, patch

import pytest

from dao_ai.middleware.backends.volume import DatabricksVolumeBackend

# ------------------------------------------------------------------
# Fixtures and helpers
# ------------------------------------------------------------------


@dataclass
class _DirectoryEntry:
    """Minimal mock of databricks.sdk.service.files.DirectoryEntry."""

    name: str
    is_directory: bool = False
    file_size: int | None = None
    last_modified: str | None = None


@dataclass
class _DownloadResponse:
    """Minimal mock of databricks.sdk.service.files.DownloadResponse."""

    contents: io.BytesIO


def _make_download(text: str) -> _DownloadResponse:
    """Create a mock download response from text content."""
    return _DownloadResponse(contents=io.BytesIO(text.encode("utf-8")))


@pytest.fixture()
def mock_ws() -> MagicMock:
    """Create a mock WorkspaceClient with a files attribute."""
    ws = MagicMock()
    ws.files = MagicMock()
    return ws


@pytest.fixture()
def backend(mock_ws: MagicMock) -> DatabricksVolumeBackend:
    """Create a DatabricksVolumeBackend with a mocked client."""
    return DatabricksVolumeBackend(
        volume_path="/Volumes/cat/schema/vol",
        w=mock_ws,
    )


# ------------------------------------------------------------------
# Constructor tests
# ------------------------------------------------------------------


@pytest.mark.unit
class TestConstructor:
    """Tests for DatabricksVolumeBackend initialization."""

    def test_string_volume_path(self, mock_ws: MagicMock) -> None:
        """Test creating backend with a string volume path."""
        b = DatabricksVolumeBackend(
            volume_path="/Volumes/cat/schema/vol",
            w=mock_ws,
        )
        assert b._root == "/Volumes/cat/schema/vol"

    def test_string_trailing_slash_stripped(self, mock_ws: MagicMock) -> None:
        """Test trailing slash is stripped from volume path."""
        b = DatabricksVolumeBackend(
            volume_path="/Volumes/cat/schema/vol/",
            w=mock_ws,
        )
        assert b._root == "/Volumes/cat/schema/vol"

    def test_volume_path_model(self, mock_ws: MagicMock) -> None:
        """Test creating backend with a VolumePathModel."""
        from dao_ai.config import SchemaModel, VolumeModel, VolumePathModel

        vpm = VolumePathModel(
            volume=VolumeModel(
                name="vol",
                schema=SchemaModel(
                    catalog_name="cat",
                    schema_name="schema",
                ),
            ),
        )
        b = DatabricksVolumeBackend(volume_path=vpm, w=mock_ws)
        assert b._root == "/Volumes/cat/schema/vol"

    def test_invalid_path_raises(self, mock_ws: MagicMock) -> None:
        """Test that non-/Volumes/ path raises ValueError."""
        with pytest.raises(ValueError, match="must start with"):
            DatabricksVolumeBackend(
                volume_path="/dbfs/some/path",
                w=mock_ws,
            )


# ------------------------------------------------------------------
# protocol conformance
# ------------------------------------------------------------------


@pytest.mark.unit
class TestProtocolConformance:
    """deepagents dispatches to the protocol names, not to dao-ai's old ones.

    The 0.7 base class raises NotImplementedError for any method a subclass
    does not override, so a missing override fails only when the agent calls
    the tool. These checks fail at test time instead.
    """

    @pytest.mark.parametrize(
        "method",
        [
            "ls",
            "read",
            "write",
            "edit",
            "grep",
            "glob",
            "upload_files",
            "download_files",
        ],
    )
    def test_overrides_protocol_method(self, method: str) -> None:
        from deepagents.backends.protocol import BackendProtocol

        assert getattr(DatabricksVolumeBackend, method) is not getattr(
            BackendProtocol, method
        )


# ------------------------------------------------------------------
# ls tests
# ------------------------------------------------------------------


@pytest.mark.unit
class TestLs:
    """Tests for ls."""

    def test_ls_root(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test listing root directory."""
        mock_ws.files.list_directory_contents.return_value = [
            _DirectoryEntry(name="data", is_directory=True, file_size=0),
            _DirectoryEntry(name="readme.md", is_directory=False, file_size=42),
        ]
        result = backend.ls("/")
        assert result.error is None
        assert result.entries is not None
        assert len(result.entries) == 2
        # Sorted by path
        assert result.entries[0]["path"] == "/data/"
        assert result.entries[0]["is_dir"] is True
        assert result.entries[1]["path"] == "/readme.md"
        assert result.entries[1]["is_dir"] is False
        assert result.entries[1]["size"] == 42

    def test_ls_subdirectory(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test listing a subdirectory."""
        mock_ws.files.list_directory_contents.return_value = [
            _DirectoryEntry(name="file.txt", is_directory=False, file_size=10),
        ]
        result = backend.ls("/data")
        assert result.entries is not None
        assert len(result.entries) == 1
        assert result.entries[0]["path"] == "/data/file.txt"

    def test_ls_error_is_reported(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """A listing failure is an error, not an empty directory."""
        mock_ws.files.list_directory_contents.side_effect = Exception("Not found")
        result = backend.ls("/nonexistent")
        assert result.entries is None
        assert result.error is not None
        assert "Cannot list '/nonexistent'" in result.error


# ------------------------------------------------------------------
# read tests
# ------------------------------------------------------------------


@pytest.mark.unit
class TestRead:
    """Tests for read.

    read returns raw window content plus pagination metadata. Line numbering
    is applied by the filesystem middleware, not by the backend.
    """

    def test_read_file(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test reading a file returns the raw content with window metadata."""
        mock_ws.files.download.return_value = _make_download("line1\nline2\nline3")
        result = backend.read("/data/file.txt")
        assert result.error is None
        assert result.file_data is not None
        assert result.file_data["content"] == "line1\nline2\nline3"
        assert result.file_data["encoding"] == "utf-8"
        assert result.start_line == 1
        assert result.end_line == 3
        assert result.total_lines == 3
        assert result.next_offset is None

    def test_read_with_offset(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test reading with offset and limit returns only that window."""
        mock_ws.files.download.return_value = _make_download("line1\nline2\nline3")
        result = backend.read("/file.txt", offset=1, limit=1)
        assert result.error is None
        assert result.file_data is not None
        assert result.file_data["content"] == "line2\n"
        assert result.start_line == 2
        assert result.end_line == 2
        assert result.total_lines == 3
        assert result.next_offset == 2

    def test_read_offset_exceeds_length(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test that offset beyond file length returns error."""
        mock_ws.files.download.return_value = _make_download("line1\nline2")
        result = backend.read("/file.txt", offset=100)
        assert result.file_data is None
        assert result.error is not None
        assert "exceeds file length" in result.error

    def test_read_not_found(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test reading missing file returns error."""
        mock_ws.files.download.side_effect = Exception("Not found")
        result = backend.read("/missing.txt")
        assert result.file_data is None
        assert result.error is not None
        assert "not found" in result.error

    def test_read_non_utf8_is_an_error(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Binary content is reported as unreadable text, not as missing."""
        mock_ws.files.download.return_value = _DownloadResponse(
            contents=io.BytesIO(b"\xff\xfe\x00binary")
        )
        result = backend.read("/image.bin")
        assert result.file_data is None
        assert result.error is not None
        assert "not UTF-8 text" in result.error


# ------------------------------------------------------------------
# write tests
# ------------------------------------------------------------------


@pytest.mark.unit
class TestWrite:
    """Tests for write.

    deepagents 0.7 writes create-or-replace, and the write_file tool tells the
    model that an existing file is replaced.
    """

    def test_write_new_file(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test writing a new file succeeds."""
        result = backend.write("/new.txt", "hello world")
        assert result.error is None
        assert result.path == "/new.txt"
        mock_ws.files.upload.assert_called_once()
        call_args = mock_ws.files.upload.call_args
        assert call_args[1]["contents"].read() == b"hello world"

    def test_write_existing_file_replaces_it(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Writing to an existing path replaces it rather than erroring."""
        mock_ws.files.get_metadata.return_value = MagicMock()
        result = backend.write("/existing.txt", "content")
        assert result.error is None
        assert result.path == "/existing.txt"
        assert mock_ws.files.upload.call_args[1]["overwrite"] is True

    def test_write_upload_failure_is_an_error(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """An upload failure is reported in the result, not raised."""
        mock_ws.files.upload.side_effect = Exception("quota exceeded")
        result = backend.write("/new.txt", "content")
        assert result.path is None
        assert result.error is not None
        assert "quota exceeded" in result.error

    def test_write_creates_parent_directory(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test that write creates parent directories."""
        backend.write("/deep/nested/file.txt", "content")
        mock_ws.files.create_directory.assert_called_once_with(
            "/Volumes/cat/schema/vol/deep/nested"
        )


# ------------------------------------------------------------------
# edit tests
# ------------------------------------------------------------------


@pytest.mark.unit
class TestEdit:
    """Tests for edit."""

    def test_edit_replaces_string(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test editing replaces a string and re-uploads."""
        mock_ws.files.download.return_value = _make_download("Hello World")
        result = backend.edit("/file.txt", "World", "Universe")
        assert result.error is None
        assert result.path == "/file.txt"
        assert result.occurrences == 1
        # Verify re-upload with new content
        call_args = mock_ws.files.upload.call_args
        uploaded = call_args[1]["contents"].read()
        assert uploaded == b"Hello Universe"

    def test_edit_not_found(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test editing missing file returns error."""
        mock_ws.files.download.side_effect = Exception("Not found")
        result = backend.edit("/missing.txt", "old", "new")
        assert result.error is not None
        assert "not found" in result.error

    def test_edit_string_not_found(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test editing with non-matching string returns error."""
        mock_ws.files.download.return_value = _make_download("Hello World")
        result = backend.edit("/file.txt", "Nonexistent", "Replacement")
        assert result.error is not None
        assert "not found" in result.error.lower()

    def test_edit_multiple_without_replace_all(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test that multiple matches without replace_all errors."""
        mock_ws.files.download.return_value = _make_download("foo bar foo")
        result = backend.edit("/file.txt", "foo", "baz")
        assert result.error is not None
        assert "2 times" in result.error

    def test_edit_replace_all(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test replace_all replaces all occurrences."""
        mock_ws.files.download.return_value = _make_download("foo bar foo")
        result = backend.edit("/file.txt", "foo", "baz", replace_all=True)
        assert result.error is None
        assert result.occurrences == 2
        call_args = mock_ws.files.upload.call_args
        uploaded = call_args[1]["contents"].read()
        assert uploaded == b"baz bar baz"


# ------------------------------------------------------------------
# grep tests
# ------------------------------------------------------------------


@pytest.mark.unit
class TestGrep:
    """Tests for grep."""

    def test_grep_finds_matches(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test grep finds matching lines."""
        mock_ws.files.list_directory_contents.return_value = [
            _DirectoryEntry(name="file.py", is_directory=False, file_size=100),
        ]
        mock_ws.files.download.return_value = _make_download(
            "import os\nimport sys\nprint('hello')"
        )
        result = backend.grep("import")
        assert result.error is None
        assert result.matches is not None
        assert len(result.matches) == 2
        assert result.matches[0]["text"] == "import os"
        assert result.matches[0]["line"] == 1
        assert result.matches[0]["path"] == "/file.py"
        assert result.matches[1]["text"] == "import sys"
        assert result.matches[1]["line"] == 2

    def test_grep_no_matches(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test grep with no matches returns empty list."""
        mock_ws.files.list_directory_contents.return_value = [
            _DirectoryEntry(name="file.txt", is_directory=False, file_size=10),
        ]
        mock_ws.files.download.return_value = _make_download("hello world")
        result = backend.grep("nonexistent")
        assert result.matches == []

    def test_grep_with_glob_filter(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test grep with glob filters filenames before downloading."""
        mock_ws.files.list_directory_contents.return_value = [
            _DirectoryEntry(name="file.py", is_directory=False, file_size=10),
            _DirectoryEntry(name="file.txt", is_directory=False, file_size=10),
        ]
        mock_ws.files.download.return_value = _make_download("import os")
        result = backend.grep("import", glob="*.py")
        assert result.matches is not None
        assert [m["path"] for m in result.matches] == ["/file.py"]
        # The .txt file is filtered out before any download happens
        assert mock_ws.files.download.call_count == 1

    def test_grep_ignore_case(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """ignore_case matches case-insensitively, still as a literal."""
        mock_ws.files.list_directory_contents.return_value = [
            _DirectoryEntry(name="notes.txt", is_directory=False, file_size=10),
        ]
        mock_ws.files.download.return_value = _make_download("TODO: fix\nnothing")
        result = backend.grep("todo", ignore_case=True)
        assert result.matches is not None
        assert [m["line"] for m in result.matches] == [1]

    def test_grep_max_count_truncates(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """max_count caps the total matches and flags truncation."""
        mock_ws.files.list_directory_contents.return_value = [
            _DirectoryEntry(name="file.txt", is_directory=False, file_size=10),
        ]
        mock_ws.files.download.return_value = _make_download("a\na\na")
        result = backend.grep("a", max_count=2)
        assert result.matches is not None
        assert len(result.matches) == 2
        assert result.truncated is True


# ------------------------------------------------------------------
# glob tests
# ------------------------------------------------------------------


@pytest.mark.unit
class TestGlob:
    """Tests for glob."""

    def test_glob_matches_pattern(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test glob finds matching files."""
        mock_ws.files.list_directory_contents.return_value = [
            _DirectoryEntry(name="app.py", is_directory=False, file_size=100),
            _DirectoryEntry(name="readme.md", is_directory=False, file_size=50),
            _DirectoryEntry(name="test.py", is_directory=False, file_size=80),
        ]
        result = backend.glob("*.py")
        assert result.error is None
        assert result.matches is not None
        assert len(result.matches) == 2
        paths = [r["path"] for r in result.matches]
        assert "/app.py" in paths
        assert "/test.py" in paths

    def test_glob_no_matches(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test glob with no matches returns empty list."""
        mock_ws.files.list_directory_contents.return_value = [
            _DirectoryEntry(name="file.txt", is_directory=False, file_size=10),
        ]
        result = backend.glob("*.py")
        assert result.matches == []


# ------------------------------------------------------------------
# upload_files / download_files tests
# ------------------------------------------------------------------


@pytest.mark.unit
class TestFileTransfer:
    """Tests for upload_files and download_files."""

    def test_upload_files(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test uploading multiple files."""
        responses = backend.upload_files([("/a.txt", b"aaa"), ("/b.txt", b"bbb")])
        assert len(responses) == 2
        assert all(r.error is None for r in responses)

    def test_download_files(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test downloading multiple files."""
        mock_ws.files.download.return_value = _make_download("content")
        responses = backend.download_files(["/a.txt"])
        assert len(responses) == 1
        assert responses[0].error is None
        assert responses[0].content == b"content"

    def test_download_missing_file(
        self,
        backend: DatabricksVolumeBackend,
        mock_ws: MagicMock,
    ) -> None:
        """Test downloading missing file returns error."""
        mock_ws.files.download.side_effect = Exception("Not found")
        responses = backend.download_files(["/missing.txt"])
        assert len(responses) == 1
        assert responses[0].error == "file_not_found"
        assert responses[0].content is None


# ------------------------------------------------------------------
# resolve_backend integration test
# ------------------------------------------------------------------


@pytest.mark.unit
class TestResolveBackend:
    """Tests for resolve_backend with volume type."""

    def test_resolve_volume_backend(self) -> None:
        """Test that resolve_backend creates a DatabricksVolumeBackend."""
        from dao_ai.middleware.backends.volume import (
            DatabricksVolumeBackend as VolumeBackendCls,
        )

        with patch("dao_ai.middleware.backends.volume.WorkspaceClient") as mock_ws_cls:
            mock_ws_cls.return_value = MagicMock()
            from dao_ai.middleware._backends import resolve_backend

            result = resolve_backend(
                "volume",
                volume_path="/Volumes/cat/schema/vol",
            )
            assert isinstance(result, VolumeBackendCls)

    def test_resolve_volume_missing_path_raises(self) -> None:
        """Test that volume backend without path raises ValueError."""
        from dao_ai.middleware._backends import resolve_backend

        with pytest.raises(ValueError, match="volume_path is required"):
            resolve_backend("volume")

    def test_resolve_unknown_mentions_volume(self) -> None:
        """Test that unknown backend error message lists volume."""
        from dao_ai.middleware._backends import resolve_backend

        with pytest.raises(ValueError, match="volume"):
            resolve_backend("unknown")
