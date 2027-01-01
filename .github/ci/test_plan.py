"""Regression tests for CI path selection and its required gate."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import plan

ROOT = Path(__file__).resolve().parents[2]


class SelectionTests(unittest.TestCase):
    def test_docs_and_unknown(self):
        docs = plan.select_jobs(["docs/guide.md"])
        self.assertEqual(docs, {"docs"})
        self.assertNotIn("test", docs)
        self.assertNotIn("go-test", docs)
        self.assertEqual(
            plan.select_jobs(["unrecognized-area/file.bin"]), plan.ALL_JOBS
        )

    def test_mixed_changes_include_each_component(self):
        docs = plan.select_jobs(["docs/guide.md"])
        code = plan.select_jobs(["python/src/bursar/example.py"])
        mixed = plan.select_jobs(["docs/guide.md", "python/src/bursar/example.py"])
        self.assertLessEqual(docs | code, mixed)
        self.assertIn("test", mixed)

    def test_shared_fixture_and_sql(self):
        fixture = plan.select_jobs(["tests/parity/expression_cases.json"])
        for job in ("test", "js-test", "go-test"):
            self.assertIn(job, fixture)
        sql = plan.select_jobs(["python/src/bursar/sql/001_example.sql"])
        for job in ("sql-lint", "test", "js-test", "go-test", "package-smoke"):
            self.assertIn(job, sql)

    def test_workflow_changes_fail_safe(self):
        self.assertEqual(plan.select_jobs([".github/workflows/ci.yml"]), plan.ALL_JOBS)

    def test_language_changes_select_own_checks(self):
        for path, jobs in [
            ("python/tests/test_example.py", ("test",)),
            ("javascript/src/example.ts", ("js-test", "js-quality")),
            ("golang/example.go", ("go-test", "go-quality")),
        ]:
            with self.subTest(path=path):
                self.assertLessEqual(set(jobs), plan.select_jobs([path]))

    def test_pruning(self):
        self.assertEqual(
            plan.select_jobs(["python/tests/test_example.py"]),
            {"lint", "test"},
        )
        self.assertEqual(
            plan.select_jobs(["javascript/tests/example.test.ts"]),
            {"js-test", "js-quality"},
        )
        self.assertEqual(
            plan.select_jobs(["golang/integrations/googleadk/go.mod"]),
            {"go-adk-quality"},
        )
        self.assertNotIn("test", plan.select_jobs(["README.md"]))
        self.assertNotIn("js-test", plan.select_jobs(["README.md"]))
        self.assertNotIn("go-test", plan.select_jobs(["README.md"]))

    def test_special_docs_and_dependencies(self):
        self.assertIn(
            "examples", plan.select_jobs(["docs/docs/concepts/configuration.mdx"])
        )
        self.assertIn(
            "examples",
            plan.select_jobs(["skills/bursar/assets/pricing.config.example.yaml"]),
        )
        self.assertIn(
            "schema", plan.select_jobs(["docs/docs/concepts/database-schema.md"])
        )
        for path, job in [
            ("python/pyproject.toml", "test"),
            ("javascript/bun.lock", "js-test"),
            ("golang/go.mod", "go-test"),
        ]:
            self.assertIn(job, plan.select_jobs([path]))

    def test_contract_exporters_and_quality_inputs(self):
        for path, expected in [
            (
                "python/scripts/export_contract_results.py",
                {"lint", "sdk-contract-parity"},
            ),
            (
                "javascript/scripts/export-contract-results.mjs",
                {"js-quality", "sdk-contract-parity"},
            ),
            (
                ".github/package-smoke/go-export-contract-results.go",
                {"go-quality", "sdk-contract-parity"},
            ),
            ("javascript/tools/oxlint/rule.js", {"js-quality"}),
            ("javascript/.oxlintrc.json", {"js-quality"}),
        ]:
            with self.subTest(path=path):
                self.assertEqual(plan.select_jobs([path]), expected)
        for path in (
            "python/pyproject.toml",
            "python/uv.lock",
            "python/src/bursar/__main__.py",
            "python/src/bursar/cli/main.py",
            "python/src/bursar/migrations/apply.py",
        ):
            with self.subTest(path=path):
                self.assertIn("go-test", plan.select_jobs([path]))

    def test_schema_pruning_preserves_coverage(self):
        schema = "docs/docs/concepts/database-schema.md"
        sql = "python/src/bursar/sql/001_example.sql"
        self.assertIn(
            "schema", plan.select_jobs([schema, "python/tests/test_example.py"])
        )
        combined = plan.select_jobs([schema, sql])
        self.assertNotIn("schema", combined)
        self.assertLessEqual({"docs", "test", "package-smoke", "sql-lint"}, combined)
        combined = plan.select_jobs([schema, "javascript/src/index.ts"])
        self.assertIn("schema", combined)

    def test_generated_config_artifacts_select_contract_checks(self):
        for path in (
            "docs/pricing-config.schema.json",
            "javascript/src/generated/pricing-config.schema.json",
            "javascript/src/generated/canonical-config.schema.json",
            "javascript/src/generated/pricing-config.types.ts",
            "javascript/src/generated/canonical-config.types.ts",
            "golang/internal/config/pricing-config.schema.json",
        ):
            with self.subTest(path=path):
                self.assertLessEqual(
                    {"docs", "test", "js-test", "js-quality", "go-test",
                     "sdk-contract-parity", "package-smoke"},
                    plan.select_jobs([path]),
                )

    def test_prose_and_skill_example(self):
        for path in ("AGENTS.md", "python/AGENTS.md", "skills/bursar/SKILL.md"):
            with self.subTest(path=path):
                self.assertEqual(plan.select_jobs([path]), set())
        example = "skills/bursar/assets/pricing.config.example.yaml"
        self.assertEqual(plan.select_jobs([example]), {"examples", "go-test"})
        self.assertIn(
            "examples", plan.select_jobs([example, "python/tests/test_example.py"])
        )


class EventTests(unittest.TestCase):
    def test_diff_endpoints_and_renames(self):
        with tempfile.TemporaryDirectory() as directory:

            def git(*args):
                return (
                    subprocess.check_output(
                        ["git", "-C", directory, *args], stderr=subprocess.PIPE
                    )
                    .decode()
                    .strip()
                )

            git("init", "-q")
            git("config", "user.email", "ci@example.com")
            git("config", "user.name", "CI test")
            git("config", "commit.gpgsign", "false")
            git("config", "core.hooksPath", os.devnull)
            root = Path(directory)
            (root / "old.md").write_text("old")
            git("add", ".")
            git("commit", "-qm", "base")
            base = git("rev-parse", "HEAD")
            git("mv", "old.md", "new.md")
            git("commit", "-qm", "rename")
            (root / "other.txt").write_text("other")
            git("add", ".")
            git("commit", "-qm", "second")
            head = git("rev-parse", "HEAD")
            previous = os.getcwd()
            try:
                os.chdir(directory)
                for event, name in [
                    ({"before": base}, "push"),
                    (
                        {
                            "pull_request": {
                                "base": {"sha": base},
                                "head": {"sha": head},
                            }
                        },
                        "pull_request",
                    ),
                    (
                        {"merge_group": {"base_sha": base, "head_sha": head}},
                        "merge_group",
                    ),
                ]:
                    self.assertEqual(
                        set(plan.changed_paths(event, name, head)),
                        {"old.md", "new.md", "other.txt"},
                    )
            finally:
                os.chdir(previous)

    def test_fallback_events(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            event = Path(directory) / "event.json"
            event.write_text("{}")
            for name, ref in [
                ("workflow_dispatch", "refs/heads/main"),
                ("push", "refs/tags/v3.0.0"),
                ("push", "refs/heads/main"),
            ]:
                output.write_text("")
                env = {
                    **os.environ,
                    "GITHUB_EVENT_NAME": name,
                    "GITHUB_REF": ref,
                    "GITHUB_EVENT_PATH": str(event),
                    "GITHUB_SHA": "invalid",
                    "GITHUB_OUTPUT": str(output),
                }
                subprocess.run(
                    [sys.executable, str(ROOT / ".github/ci/plan.py")],
                    env=env,
                    check=True,
                    capture_output=True,
                )
                self.assertEqual(
                    set(json.loads(output.read_text().strip().split("=", 1)[1])),
                    plan.ALL_JOBS - {"go-test"},  # Temporarily paused for PR #175.
                )


class GateTests(unittest.TestCase):
    def gate(self, planned, results):
        return (
            subprocess.run(
                [
                    "jq",
                    "-e",
                    "--argjson",
                    "planned",
                    json.dumps(planned),
                    "-f",
                    str(ROOT / ".github/ci/gate.jq"),
                ],
                check=False,
                input=json.dumps(results),
                text=True,
                capture_output=True,
            ).returncode
            == 0
        )

    def test_gate_fails_closed(self):
        jobs = sorted(plan.ALL_JOBS)
        planned = [jobs[0]]
        results = {"changes": {"result": "success"}}
        results.update(
            {
                job: {"result": "success" if job in planned else "skipped"}
                for job in jobs
            }
        )
        self.assertTrue(self.gate(planned, results))
        for status in ("failure", "cancelled", "skipped"):
            with self.subTest(status=status):
                changed = {**results, planned[0]: {"result": status}}
                self.assertFalse(self.gate(planned, changed))
        self.assertFalse(
            self.gate(planned, {**results, "changes": {"result": "failure"}})
        )
        self.assertFalse(
            self.gate(planned, {k: v for k, v in results.items() if k != planned[0]})
        )
        self.assertFalse(self.gate(planned + ["not-a-job"], results))
        self.assertFalse(
            self.gate(planned, {k: v for k, v in results.items() if k != "changes"})
        )
        self.assertFalse(
            self.gate(planned, {**results, jobs[1]: {"result": "success"}})
        )

    def test_empty_full_and_duplicate_plans(self):
        jobs = sorted(plan.ALL_JOBS)
        results = {
            "changes": {"result": "success"},
            **{job: {"result": "skipped"} for job in jobs},
        }
        self.assertTrue(self.gate([], results))
        self.assertFalse(self.gate([], {**results, jobs[0]: {"result": "cancelled"}}))
        full_results = {
            "changes": {"result": "success"},
            **{job: {"result": "success"} for job in jobs},
        }
        self.assertTrue(self.gate(jobs, full_results))
        self.assertFalse(self.gate(jobs + [jobs[0]], full_results))

    def test_workflow_invokes_gate(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertIn(
            'jq -e --argjson planned "$PLANNED" -f .github/ci/gate.jq', workflow
        )
        self.assertIn("RESULTS: ${{ toJSON(needs) }}", workflow)


if __name__ == "__main__":
    unittest.main()
