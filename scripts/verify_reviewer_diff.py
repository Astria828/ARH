from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.core import change_set
from agent.core.model_profiles import accept_run_with_model
from agent.reviewer_diff import ReviewEvidence, parse_unified_diff, review_evidence, validate_finding_location
from agent.store import LocalSqliteStore
from agent.tools import reviewer_tools


SAMPLE_DIFF = """diff --git a/app/main.py b/app/main.py
index 1111111..2222222 100644
--- a/app/main.py
+++ b/app/main.py
@@ -1,4 +1,6 @@
 from fastapi import FastAPI
 
 app = FastAPI()
+SECRET = "demo"
+
 @app.get("/health")
 def health():
"""


def verify_saved_review(root: Path) -> None:
    project_root = root / "project"
    project_root.mkdir()
    target = project_root / "a" / "用例 示例.py"
    target.parent.mkdir()
    target.write_text("first = 1\n", encoding="utf-8")
    baseline = change_set.capture(project_root)
    target.write_text("first = 1\nsecond = 2\n", encoding="utf-8")
    store = LocalSqliteStore(root / "business.sqlite")
    try:
        project = store.insert_project(name="Fixture", root_path=str(project_root), root_path_key=str(project_root))
        project_id = project["project_id"]
        profile = store.create_model_profile(name="Mock", provider="openai", model="mock")
        caps = {name: True for name in ("text", "streaming", "tools")}
        store.write_model_profile_test_result(
            profile["profile_id"], expected_updated_at=profile["updated_at"], test_status="passed",
            test_detail={name: {"ok": True} for name in caps}, capabilities=caps,
        )
        store.set_default_model_profile_id(profile["profile_id"])

        def accept(kind, thread=None):
            result, _ = accept_run_with_model(
                store, project_id=project_id, thread_id=thread, prompt=kind, task_kind=kind, client_request_id=kind,
            )
            return result["run"]

        coding = accept("coding")
        source_id = coding["run_id"]
        thread_id = coding["thread_id"]
        files, note = change_set.collect_changes(baseline, change_set.capture(project_root), root / "changes" / source_id)
        store.save_change_set(run_id=source_id, status="ready", baseline_kind="files", files=files, coverage_note=note)
        store.update_run_status(source_id, "completed")
        review = accept("review", thread_id)
        review_id = review["run_id"]
        evidence_token = review_evidence.set(ReviewEvidence())
        try:
            with (
                patch.object(reviewer_tools, "get_store", return_value=store),
                patch.object(reviewer_tools, "ARH_DATA_DIR", root),
                patch.object(reviewer_tools, "get_runtime_project_id", return_value=project_id),
                patch.object(reviewer_tools, "get_runtime_thread_id", return_value=thread_id),
                patch.object(reviewer_tools, "get_runtime_run_id", return_value=review_id),
                patch.object(reviewer_tools, "get_runtime_task_kind", return_value="review"),
            ):
                summary = reviewer_tools.get_review_diff_summary.invoke({})
                assert summary["ok"] and source_id in summary["source"], summary
                assert summary["files"] == [{"path": "a/用例 示例.py", "changed_lines": [2], "changed_lines_count": 1}]
                fields = {"file": "a/用例 示例.py", "severity": "low", "title": "Demo", "description": "Fixture"}
                assert reviewer_tools.add_review_finding.invoke({**fields, "line": 20})["status"] == "error"
                assert reviewer_tools.add_review_finding.invoke({**fields, "line": 2, "file": "fake.py"})["status"] == "error"
                assert reviewer_tools.add_review_finding.invoke({**fields, "line": 2})["status"] == "open"
                assert len(reviewer_tools.list_review_findings.invoke({})) == 1
                assert not reviewer_tools.get_review_diff_summary.invoke({"source_run_id": "another-thread"})["ok"]
        finally:
            review_evidence.reset(evidence_token)
        report = root / "reviews" / review_id / "review.md"
        report.parent.mkdir(parents=True)
        report.write_text("已审查变更。", encoding="utf-8")
        store.update_run_status(review_id, "completed")
        planning = accept("planning", thread_id)
        with (
            patch.object(reviewer_tools, "get_store", return_value=store),
            patch.object(reviewer_tools, "ARH_DATA_DIR", root),
            patch.object(reviewer_tools, "get_runtime_project_id", return_value=project_id),
            patch.object(reviewer_tools, "get_runtime_thread_id", return_value=thread_id),
            patch.object(reviewer_tools, "get_runtime_run_id", return_value=planning["run_id"]),
            patch.object(reviewer_tools, "get_runtime_task_kind", return_value="planning"),
        ):
            assert reviewer_tools.read_review_report.invoke({"path": "/reviews/review.md"})["run_id"] == review_id
            assert not reviewer_tools.read_review_report.invoke({"path": "../review.md"})["ok"]
            findings = reviewer_tools.list_review_findings.invoke({})
            assert findings[0]["run_id"] == review_id and source_id in findings[0]["description"]
    finally:
        store.close()


def main() -> None:
    summary = parse_unified_diff(SAMPLE_DIFF, base="master", head="feature/demo")
    assert summary.changed_file_paths == ("app/main.py",)
    assert summary.changed_lines_for("app/main.py") == {4, 5}

    ok, message = validate_finding_location(summary, file="app/main.py", line=4)
    assert ok, message

    ok, message = validate_finding_location(summary, file="app/main.py", line=20)
    assert not ok, message

    ok, message = validate_finding_location(summary, file="app/other.py", line=3)
    assert not ok, message

    with tempfile.TemporaryDirectory(prefix="arh-review-fixture-") as directory:
        verify_saved_review(Path(directory))

    print("reviewer diff verification passed")


if __name__ == "__main__":
    main()
