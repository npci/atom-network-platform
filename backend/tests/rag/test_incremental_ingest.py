# Copyright 2026 The ATOM Authors
# SPDX-License-Identifier: MIT

"""Tests for event-sourced incremental ingest.

Layered:
  1. `_compute_file_hash` (pure)
  2. `diff_against_state` (pure — the heart of the feature)
  3. Endpoint validation (404 / 400) using the existing patterns from
     the polyglot endpoint tests
  4. A second run of the whole ingest over the GitLab Compare fast path
"""
from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.rag.code_ingestion import _compute_file_hash, diff_against_state


# ──────────────────────────────────────────────────────────────────────────────
# _compute_file_hash
# ──────────────────────────────────────────────────────────────────────────────

class TestComputeFileHash:

    def test_deterministic_for_same_content(self):
        assert _compute_file_hash("hello") == _compute_file_hash("hello")

    def test_different_content_different_hash(self):
        assert _compute_file_hash("hello") != _compute_file_hash("hello!")

    def test_empty_string_has_known_sha256(self):
        # SHA256 of b"" is a well-known constant
        assert _compute_file_hash("") == (
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        )

    def test_none_treated_as_empty(self):
        assert _compute_file_hash(None) == _compute_file_hash("")  # type: ignore[arg-type]

    def test_bytes_input_supported(self):
        assert _compute_file_hash(b"hello") == _compute_file_hash("hello")

    def test_hash_is_64_hex_chars(self):
        h = _compute_file_hash("anything")
        assert len(h) == 64
        assert all(c in "0123456789abcdef" for c in h)


# ──────────────────────────────────────────────────────────────────────────────
# diff_against_state
# ──────────────────────────────────────────────────────────────────────────────

class TestDiffAgainstState:

    def _f(self, path: str, content: str = "") -> dict:
        return {"path": path, "content": content, "language": "python"}

    def test_first_run_all_files_are_added(self):
        files = [self._f("a.py", "x = 1"), self._f("b.py", "y = 2")]
        diff = diff_against_state(files, prior_state={})
        assert len(diff["added"]) == 2
        assert diff["modified"] == []
        assert diff["unchanged"] == []
        assert diff["deleted"] == []

    def test_unchanged_files_when_hashes_match(self):
        files = [self._f("a.py", "x = 1")]
        prior = {"a.py": _compute_file_hash("x = 1")}
        diff = diff_against_state(files, prior)
        assert len(diff["unchanged"]) == 1
        assert diff["modified"] == []
        assert diff["added"] == []
        assert diff["deleted"] == []

    def test_modified_when_hash_differs(self):
        files = [self._f("a.py", "x = 999")]
        prior = {"a.py": _compute_file_hash("x = 1")}
        diff = diff_against_state(files, prior)
        assert len(diff["modified"]) == 1
        assert diff["modified"][0]["path"] == "a.py"
        assert diff["unchanged"] == []
        assert diff["added"] == []

    def test_deleted_when_in_prior_but_not_in_files(self):
        files = [self._f("a.py", "x")]
        prior = {
            "a.py": _compute_file_hash("x"),
            "b.py": _compute_file_hash("y"),
        }
        diff = diff_against_state(files, prior)
        assert diff["deleted"] == ["b.py"]

    def test_mixed_classification(self):
        files = [
            self._f("a.py", "unchanged"),    # unchanged
            self._f("b.py", "new content"),  # modified
            self._f("c.py", "brand new"),    # added
        ]
        prior = {
            "a.py": _compute_file_hash("unchanged"),
            "b.py": _compute_file_hash("old content"),
            "d.py": _compute_file_hash("gone"),  # deleted
        }
        diff = diff_against_state(files, prior)
        assert {f["path"] for f in diff["unchanged"]} == {"a.py"}
        assert {f["path"] for f in diff["modified"]} == {"b.py"}
        assert {f["path"] for f in diff["added"]} == {"c.py"}
        assert diff["deleted"] == ["d.py"]

    def test_each_classified_file_has_content_hash_attached(self):
        """Caller persists `_content_hash` after a successful per-file ingest.
        Pure helper sets it for added + modified + unchanged so the caller
        can flush state without recomputing."""
        files = [self._f("a.py", "x = 1")]
        diff = diff_against_state(files, prior_state={})
        assert diff["added"][0]["_content_hash"] == _compute_file_hash("x = 1")

    def test_files_without_path_skipped(self):
        files = [{"path": "", "content": "x"}, {"content": "y"}, self._f("c.py", "z")]
        diff = diff_against_state(files, prior_state={})
        assert len(diff["added"]) == 1
        assert diff["added"][0]["path"] == "c.py"

    def test_idempotent_when_no_changes(self):
        """Re-running with identical files = empty buckets except unchanged."""
        files = [self._f("a.py", "x"), self._f("b.py", "y")]
        # First run: build state from current files
        prior = {f["path"]: _compute_file_hash(f["content"]) for f in files}
        diff = diff_against_state(files, prior)
        assert len(diff["unchanged"]) == 2
        assert diff["modified"] == []
        assert diff["added"] == []
        assert diff["deleted"] == []

    def test_deleted_list_sorted(self):
        files: list[dict] = []
        prior = {
            "z.py": _compute_file_hash("a"),
            "a.py": _compute_file_hash("b"),
            "m.py": _compute_file_hash("c"),
        }
        diff = diff_against_state(files, prior)
        assert diff["deleted"] == ["a.py", "m.py", "z.py"]

    def test_unchanged_carries_content_hash_too(self):
        """The hash field is set on every classified file regardless of
        bucket — keeps the caller's persistence loop simple."""
        files = [self._f("a.py", "x")]
        prior = {"a.py": _compute_file_hash("x")}
        diff = diff_against_state(files, prior)
        assert diff["unchanged"][0]["_content_hash"] == _compute_file_hash("x")


# ──────────────────────────────────────────────────────────────────────────────
# Admin endpoint validation
# ──────────────────────────────────────────────────────────────────────────────

class TestIncrementalEndpointValidation:

    def test_unknown_repo_404(self, monkeypatch):
        from app.api import code_indexing as ci

        class _FakeDb:
            def get(self, model, repo_id):
                return None

        body = ci.PolyglotIndexRequest(languages=["python"])
        with pytest.raises(HTTPException) as exc:
            ci.index_repo_polyglot_incremental(
                "missing", body, BackgroundTasks(), _FakeDb(), MagicMock(),
            )
        assert exc.value.status_code == 404

    def test_no_recognised_languages_400(self, monkeypatch):
        from app.api import code_indexing as ci
        repo = MagicMock(gitlab_repo="grp/proj", gitlab_branch="main", gitlab_url=None)
        class _FakeDb:
            def get(self, model, repo_id):
                return repo

        body = ci.PolyglotIndexRequest(languages=["rust"])
        with pytest.raises(HTTPException) as exc:
            ci.index_repo_polyglot_incremental(
                "repo-1", body, BackgroundTasks(), _FakeDb(), MagicMock(),
            )
        assert exc.value.status_code == 400

    def test_happy_path_delegates_to_incremental(self, monkeypatch):
        from app.api import code_indexing as ci
        repo = MagicMock(gitlab_repo="grp/proj", gitlab_branch="main", gitlab_url=None)

        class _FakeDb:
            def get(self, model, repo_id):
                return repo

        monkeypatch.setattr(ci.job_registry, "create_job", lambda *a, **kw: "job-1")

        bg = BackgroundTasks()
        body = ci.PolyglotIndexRequest(languages=["python"])
        result = ci.index_repo_polyglot_incremental(
            "repo-1", body, bg, _FakeDb(), MagicMock(),
        )

        assert result["languages"] == ["python"]
        assert result["job_id"] == "job-1"
        assert bg.tasks[0].kwargs["languages"] == ["python"]
        # The mode string is what routes the job to the incremental ingest path.
        assert bg.tasks[0].kwargs["mode"] == "polyglot-incremental"


# ──────────────────────────────────────────────────────────────────────────────
# Compare fast path, end to end
# ──────────────────────────────────────────────────────────────────────────────

def _java(name, value=1):
    return f"public class {name} {{ public int get() {{ return {value}; }} }}\n"


class _FakeProject:
    """The parts of a python-gitlab project the ingest reads. A commit is a
    `{path: content}` dict, and its SHA is its position in `history`."""

    def __init__(self, files):
        self.history = [files]
        self.diffs = []
        self.commits = SimpleNamespace(
            get=lambda branch: SimpleNamespace(id=f"sha{len(self.history) - 1}"),
        )
        self.files = SimpleNamespace(get=self._get_file)

    def push(self, files, diffs):
        self.history.append(files)
        self.diffs = diffs

    def _at(self, ref):
        return self.history[int(ref[3:]) if ref.startswith("sha") else -1]

    def _get_file(self, file_path, ref):
        return SimpleNamespace(decode=lambda: self._at(ref)[file_path].encode())

    def repository_tree(self, ref, **_):
        return [{"type": "blob", "path": path} for path in self._at(ref)]

    def repository_compare(self, prev_sha, new_sha):
        return {"diffs": self.diffs}


def _diff(old_path, new_path=None, **flags):
    return {"old_path": old_path, "new_path": new_path or old_path,
            "new_file": False, "renamed_file": False, "deleted_file": False, **flags}


class TestCompareFastPath:

    A, B, C = _java("A"), _java("B"), _java("C")

    @pytest.fixture
    def project(self, monkeypatch):
        project = _FakeProject({"A.java": self.A, "B.java": self.B, "C.java": self.C})
        client = SimpleNamespace(projects=SimpleNamespace(get=lambda repo: project))
        monkeypatch.setitem(sys.modules, "gitlab", SimpleNamespace(Gitlab=lambda *a, **kw: client))
        return project

    @pytest.fixture
    def ingest(self, monkeypatch):
        """Run the real ingest, then return its report and what is indexed."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        from app.core.database import Base
        from app.models.code_repo_file_state import CodeRepoFileState
        from app.models.code_repo_state import CodeRepoState
        from app.models.document_chunk import DocumentChunk
        from app.rag import code_ingestion as ci

        monkeypatch.setattr(ci, "embed_chunks_with_cache", lambda db, batch: [[0.0] * 768 for _ in batch])
        # .env.example turns this on, and it would call a real LLM.
        monkeypatch.setattr(ci.settings, "use_code_multiview_embedding", False)
        monkeypatch.setattr(ci.settings, "use_gitlab_archive_fetch", False)
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine, tables=[
            DocumentChunk.__table__, CodeRepoFileState.__table__, CodeRepoState.__table__])
        session = sessionmaker(bind=engine)

        def run():
            with session() as db:
                report = ci.ingest_polyglot_repo_incremental(
                    db, "repo-1", "grp/proj", "main", languages=["java"])
            with session() as db:
                chunks = {path for (path,) in db.query(DocumentChunk.source_file)}
                state = {path for (path,) in db.query(CodeRepoFileState.source_file)}
            assert chunks == state
            return report, chunks

        yield run
        engine.dispose()

    def test_no_new_commits_deletes_nothing(self, project, ingest):
        ingest()
        report, indexed = ingest()
        assert indexed == {"A.java", "B.java", "C.java"}
        assert (report["files_deleted"], report["chunks_deleted"]) == (0, 0)

    def test_modified_file_leaves_the_others_indexed(self, project, ingest):
        ingest()
        project.push({"A.java": _java("A", 2), "B.java": self.B, "C.java": self.C}, [_diff("A.java")])
        report, indexed = ingest()
        assert indexed == {"A.java", "B.java", "C.java"}
        assert (report["files_modified"], report["files_deleted"]) == (1, 0)

    def test_deleted_file_is_the_only_one_removed(self, project, ingest):
        ingest()
        project.push({"A.java": self.A, "B.java": self.B}, [_diff("C.java", deleted_file=True)])
        report, indexed = ingest()
        assert indexed == {"A.java", "B.java"}
        assert report["files_deleted"] == 1

    def test_renamed_file_drops_its_old_path(self, project, ingest):
        ingest()
        project.push({"A.java": self.A, "B.java": self.B, "D.java": self.C},
                     [_diff("C.java", "D.java", renamed_file=True)])
        _, indexed = ingest()
        assert indexed == {"A.java", "B.java", "D.java"}

    def test_file_renamed_to_an_unindexed_extension_is_removed(self, project, ingest):
        ingest()
        project.push({"A.java": self.A, "B.java": self.B, "C.txt": self.C},
                     [_diff("C.java", "C.txt", renamed_file=True)])
        _, indexed = ingest()
        assert indexed == {"A.java", "B.java"}

    def test_renaming_a_file_that_is_not_indexed_changes_nothing(self, project, ingest):
        ingest()
        project.push(project.history[0], [_diff("a.png", "b.png", renamed_file=True)])
        report, indexed = ingest()
        assert indexed == {"A.java", "B.java", "C.java"}
        assert report["files_deleted"] == 0

    def test_path_reused_after_a_rename_stays_indexed(self, project, ingest):
        ingest()
        project.push({"A.java": self.A, "B.java": self.B, "C.java": _java("New"), "D.java": self.C},
                     [_diff("C.java", "D.java", renamed_file=True), _diff("C.java", new_file=True)])
        report, indexed = ingest()
        assert indexed == {"A.java", "B.java", "C.java", "D.java"}
        assert report["files_deleted"] == 0
