import unittest

from scripts.attribution import rank_regression_candidates


class RegressionAttributionTests(unittest.TestCase):
    def test_changed_failure_source_ranks_above_test_and_unrelated_commits(self):
        commits = [
            {"sha": "unrelated", "url": "https://example.test/unrelated", "message": "docs",
             "author_date": "2026-12-15T10:00:00Z", "files": [{"filename": "README.md"}]},
            {"sha": "test-change", "url": "https://example.test/test", "message": "adjust test",
             "author_date": "2026-12-15T11:00:00Z", "files": [{"filename": "tests/test_calc.py"}]},
            {"sha": "source-change", "url": "https://example.test/source", "message": "change calc",
             "author_date": "2026-12-15T12:00:00Z", "files": [{"filename": "src/calc.py"}]},
        ]
        result = rank_regression_candidates(
            commits,
            failing_source_paths={"src/calc.py"},
            failing_test_paths={"tests/test_calc.py"},
        )
        self.assertEqual(result["status"], "ranked")
        self.assertEqual([item["sha"] for item in result["candidates"]],
                         ["source-change", "test-change", "unrelated"])
        self.assertEqual(result["candidates"][0]["relevance_score"], 100)
        self.assertEqual(result["candidates"][1]["relevance_score"], 60)
        self.assertTrue(all(item["causality"] == "candidate_only_not_proven"
                            for item in result["candidates"]))
        self.assertEqual(result["causality"], "correlation_only")

    def test_failed_commit_file_metadata_is_not_ranked_as_a_candidate(self):
        result = rank_regression_candidates(
            [{"sha": "unavailable", "files_status": "failed", "files": []}],
            failing_source_paths={"src/calc.py"}, failing_test_paths=set(),
        )
        self.assertEqual(result["status"], "insufficient_commit_file_evidence")
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(result["commit_file_details_unavailable"], 1)

    def test_empty_commit_history_is_explicit(self):
        result = rank_regression_candidates(
            [], failing_source_paths={"src/calc.py"}, failing_test_paths=set(),
        )
        self.assertEqual(result["status"], "no_commit_candidates")
        self.assertEqual(result["candidate_count"], 0)


    def test_dependency_and_configuration_changes_are_separated_as_indirect(self):
        commits = [
            {"sha": "dependency", "author_date": "2026-12-15T12:00:00Z",
             "files": [{"filename": "requirements.lock"}]},
            {"sha": "configuration", "author_date": "2026-12-15T11:00:00Z",
             "files": [{"filename": "config/production.toml"}]},
            {"sha": "unrelated", "author_date": "2026-12-15T10:00:00Z",
             "files": [{"filename": "README.md"}]},
        ]
        result = rank_regression_candidates(
            commits, failing_source_paths={"src/service.py"}, failing_test_paths={"tests/test_service.py"},
        )
        self.assertEqual(result["direct_candidate_count"], 0)
        self.assertEqual(result["indirect_candidate_count"], 3)
        self.assertEqual(result["direct_candidates"], [])
        self.assertEqual({item["sha"] for item in result["indirect_candidates"]},
                         {"dependency", "configuration", "unrelated"})
        self.assertTrue(all(item["candidate_class"] == "indirect_regression_window"
                            and item["overlap_type"] == "none"
                            and item["relevance_score"] == 0
                            for item in result["indirect_candidates"]))

    def test_flaky_test_path_overlap_is_direct_but_not_causal_evidence(self):
        result = rank_regression_candidates(
            [{"sha": "test-only", "files": [{"filename": "tests/test_service.py"}]}],
            failing_source_paths={"src/service.py"}, failing_test_paths={"tests/test_service.py"},
        )
        candidate = result["direct_candidates"][0]
        self.assertEqual(candidate["candidate_class"], "direct_failure_path_overlap")
        self.assertEqual(candidate["overlap_type"], "test_only")
        self.assertEqual(candidate["failing_source_overlap"], [])
        self.assertEqual(candidate["failing_test_overlap"], ["tests/test_service.py"])
        self.assertEqual(candidate["causality"], "candidate_only_not_proven")
        self.assertEqual(result["causality"], "correlation_only")

    def test_source_overlap_is_separated_from_indirect_window_candidates(self):
        result = rank_regression_candidates(
            [
                {"sha": "unrelated", "files": [{"filename": "docs/guide.md"}]},
                {"sha": "source", "files": [{"filename": "src/service.py"}]},
            ],
            failing_source_paths={"src/service.py"}, failing_test_paths=set(),
        )
        self.assertEqual([item["sha"] for item in result["direct_candidates"]], ["source"])
        self.assertEqual([item["sha"] for item in result["indirect_candidates"]], ["unrelated"])
        self.assertEqual(result["direct_candidate_count"], 1)
        self.assertEqual(result["indirect_candidate_count"], 1)

    def test_multiple_direct_file_overlaps_accumulate_relevance(self):
        result = rank_regression_candidates(
            [{"sha": "multi", "files": [
                {"filename": "src/calc.py"}, {"filename": "tests/test_calc.py"},
            ]}],
            failing_source_paths={"src/calc.py"},
            failing_test_paths={"tests/test_calc.py"},
        )
        self.assertEqual(result["candidates"][0]["relevance_score"], 160)
        self.assertEqual(result["candidates"][0]["basis"], "changed failing source file")

    def test_changed_symbol_overlap_breaks_tie_between_commits_touching_same_file(self):
        commits = [
            {"sha": "later-unrelated-edit", "author_date": "2026-12-11T00:42:58Z",
             "files": [{"filename": "scripts/build_triage.py", "changed_symbols": ["comments", "reviews_value"]}]},
            {"sha": "original-regex", "author_date": "2026-12-11T00:42:10Z",
             "files": [{"filename": "scripts/build_triage.py", "changed_symbols": ["CLOSING_REFERENCE", "_issue_triage"]}]},
        ]
        result = rank_regression_candidates(
            commits, failing_source_paths={"scripts/build_triage.py"},
            failing_test_paths={"tests/test_build_triage.py"},
            failing_source_symbols={"scripts/build_triage.py": {"CLOSING_REFERENCE"}},
        )
        self.assertEqual(result["candidates"][0]["sha"], "original-regex")
        self.assertEqual(result["candidates"][0]["failing_symbol_overlap"],
                         {"scripts/build_triage.py": ["CLOSING_REFERENCE"]})
        self.assertGreater(result["candidates"][0]["relevance_score"],
                           result["candidates"][1]["relevance_score"])

    def test_symbol_match_outside_relevant_source_lines_does_not_increase_attribution(self):
        commits = [{
            "sha": "coverage-only", "files": [{
                "filename": "scripts/build_triage.py",
                "changed_symbols": ["linked_errors"], "changed_lines": [287],
            }],
        }, {
            "sha": "linked-work-producer", "files": [{
                "filename": "scripts/build_triage.py",
                "changed_symbols": ["linked_errors"], "changed_lines": [241, 257, 258, 259],
            }],
        }]
        result = rank_regression_candidates(
            commits, failing_source_paths={"scripts/build_triage.py"}, failing_test_paths=set(),
            failing_source_symbols={"scripts/build_triage.py": {"linked_errors"}},
            failing_source_symbol_lines={"scripts/build_triage.py": {"linked_errors": {241, 257, 258, 259}}},
        )
        self.assertEqual(result["candidates"][0]["sha"], "linked-work-producer")
        self.assertEqual(result["candidates"][0]["failing_symbol_overlap"],
                         {"scripts/build_triage.py": ["linked_errors"]})
        self.assertEqual(result["candidates"][1]["failing_symbol_overlap"], {})


if __name__ == "__main__":
    unittest.main()
