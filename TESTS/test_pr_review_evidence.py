from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from github import GithubException

from scripts.check_confirmed_gate import count_confirmed
from scripts.post_pr_comments import current_diff_lines, post_to_github

PATCH = "@@ -10,3 +10,3 @@\n keep\n-old\n+new\n context\n@@ -20,1 +20,0 @@\n-deleted"


def test_review_clamps_right_side_and_preserves_original_location():
    assert current_diff_lines(PATCH) == [10, 11, 12]
    finding = {
        "file_path": "/tmp/pr-files/code.py",
        "line_number": 25,
        "canonical_rule_id": "TEST",
        "canonical_severity": "high",
        "message": "Sample finding",
        "fix_code": "replacement",
    }
    with patch("scripts.post_pr_comments.Github") as github:
        pr = github.return_value.get_repo.return_value.get_pull.return_value
        pr.head.sha = "head"
        pr.get_files.return_value = [SimpleNamespace(filename="code.py", patch=PATCH)]
        assert post_to_github("owner/repo", 1, [finding], "summary", "token")
        anchor = pr.create_review.call_args.kwargs["comments"][0]
        assert (anchor["line"], anchor["side"]) == (12, "RIGHT")
        assert "code.py:25" in anchor["body"]
        assert "```suggestion" not in anchor["body"]
        pr.create_issue_comment.assert_not_called()


def test_review_falls_back_after_github_rejects_inline_location():
    finding = {
        "file_path": "code.py",
        "line_number": 11,
        "canonical_rule_id": "TEST",
        "canonical_severity": "high",
        "message": "Sample finding",
    }
    with patch("scripts.post_pr_comments.Github") as github:
        pr = github.return_value.get_repo.return_value.get_pull.return_value
        pr.get_files.return_value = [SimpleNamespace(filename="code.py", patch=PATCH)]
        pr.create_review.side_effect = GithubException(422, {"message": "Line could not be resolved"})
        assert post_to_github("owner/repo", 1, [finding], "summary", "token")
        pr.create_issue_comment.assert_called_once_with("summary")


def test_review_without_a_patch_posts_one_summary():
    finding = {"file_path": "code.py", "line_number": 11, "canonical_severity": "high"}
    with patch("scripts.post_pr_comments.Github") as github:
        pr = github.return_value.get_repo.return_value.get_pull.return_value
        pr.get_files.return_value = [SimpleNamespace(filename="code.py", patch=None)]
        assert post_to_github("owner/repo", 1, [finding], "summary", "token")
        pr.create_review.assert_not_called()
        pr.create_issue_comment.assert_called_once_with("summary")


@pytest.mark.parametrize("missing", ["table", "run", "incomplete findings"])
def test_gate_rejects_missing_evidence(missing):
    db = Mock()
    db.execute.return_value = [{"evidence_table": None if missing == "table" else "verification_log"}]
    db.get_analysis_run.return_value = (
        None
        if missing == "run"
        else {"repo_name": "owner/repo", "pr_number": 1, "status": "completed", "total_findings": 1}
    )
    db.get_findings.return_value = []
    with pytest.raises(
        ValueError,
        match={"table": "table is missing", "run": "not a completed", "incomplete findings": "stored 0"}[missing],
    ):
        count_confirmed(db, 1, "owner/repo", 1)


def test_gate_allows_empty_completed_scan_and_counts_persisted_confirmed_findings():
    db = Mock()
    db.execute.return_value = [{"evidence_table": "verification_log"}]
    run = {"repo_name": "owner/repo", "pr_number": 1, "status": "completed", "total_findings": 0}
    db.get_analysis_run.return_value = run
    db.get_findings.return_value = []
    assert count_confirmed(db, 1, "owner/repo", 1) == 0
    run["total_findings"] = 1
    db.get_findings.return_value = [
        {
            "canonical_rule_id": "SECURITY-001",
            "canonical_severity": "high",
            "file_path": "src/code.py",
            "tool": "bandit",
            "raw_output": {"original_output": {"issue_confidence": "HIGH"}},
        }
    ]
    assert count_confirmed(db, 1, "owner/repo", 1) == 1
    db.get_findings.return_value[0]["raw_output"]["original_output"]["issue_confidence"] = "LOW"
    assert count_confirmed(db, 1, "owner/repo", 1) == 0
