"""iac-checks against fixtures. Needs checkov, cfn-lint and aws-sam-translator (the pinned
versions the action installs); tflint is used when it is on PATH.

    python3 -m unittest discover -s actions/iac-checks/tests -v
"""

import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ACTION = HERE.parent
sys.path.insert(0, str(ACTION))

import iac_checks  # noqa: E402

FIXTURES = HERE / "fixtures"


def run(fixture: str, *extra: str) -> tuple[int, dict, str]:
    with tempfile.TemporaryDirectory() as tmp:
        out, md = Path(tmp) / "r.json", Path(tmp) / "s.md"
        rc = iac_checks.main(["--root", str(FIXTURES / fixture), "--json", str(out), "--summary", str(md), *extra])
        return rc, json.loads(out.read_text()), md.read_text()


def blocking(report: dict) -> set[tuple[str, str]]:
    return {(f["check"], f["resource"]) for f in report["findings"] if f["blocking"]}


class Fixtures(unittest.TestCase):
    def test_a_compliant_stack_passes(self):
        rc, report, summary = run("good")
        self.assertEqual(rc, 0, blocking(report))
        self.assertEqual(report["errors"], [])
        self.assertIn("✅", summary)
        # SSE-SQS on by default is enough for the blocking rule; the KMS rule only reports.
        self.assertNotIn("JNET_ENC_1", {f["check"] for f in report["findings"]})
        self.assertNotIn("JNET_LOG_1", {f["check"] for f in report["findings"]})
        self.assertNotIn("JNET_TAG_1", {f["check"] for f in report["findings"]})

    def test_a_seeded_violation_is_blocked(self):
        rc, report, summary = run("seeded")
        self.assertEqual(rc, 1)
        got = blocking(report)
        self.assertIn(("CKV_AWS_63", "AWS::IAM::Role.AdminRole"), got)           # SAM/CloudFormation
        self.assertIn(("CKV_AWS_63", "aws_iam_policy.everything"), got)          # Terraform, same rule
        self.assertIn(("JNET_ENC_1", "AWS::SQS::Queue.PlainQueue"), got)
        self.assertIn(("JNET_IAM_1", "AWS::IAM::ManagedPolicy.EverythingPolicy"), got)
        self.assertIn("❌", summary)
        self.assertIn("Blocking findings", summary)

    def test_report_mode_never_fails(self):
        rc, report, summary = run("seeded", "--mode", "report")
        self.assertEqual(rc, 0)
        self.assertTrue(blocking(report))
        self.assertIn("report mode", summary)

    def test_exceptions_with_reason_and_owner_unblock_and_stale_ones_are_reported(self):
        rc, report, summary = run("excepted")
        self.assertEqual(rc, 0, blocking(report))
        self.assertEqual(sum(bool(f["excepted_by"]) for f in report["findings"]), 4)
        self.assertEqual(len(report["stale_exceptions"]), 1)
        self.assertIn("matched nothing", summary)

    def test_an_exception_without_an_owner_is_an_error(self):
        rc, report, _ = run("bad-exception")
        self.assertEqual(rc, 1)
        self.assertTrue(any("needs a `reason` and an `owner`" in e for e in report["errors"]))
        self.assertIn(("CKV_AWS_63", "AWS::IAM::Role.AdminRole"), blocking(report))


class Exceptions(unittest.TestCase):
    def test_an_expired_exception_no_longer_applies(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / ".iac-exceptions.yaml"
            p.write_text("exceptions:\n  - check: CKV_AWS_1\n    reason: r\n    owner: o\n    expires: 2001-01-01\n")
            report = iac_checks.Report()
            self.assertEqual(iac_checks.load_exceptions(p, report), [])
            self.assertTrue(any("expired" in n for n in report.notes))

    def test_globs_scope_an_exception(self):
        f = iac_checks.Finding(check="CKV_AWS_63", title="t", file="a/template.yaml", resource="AWS::IAM::Role.X")
        iac_checks.apply_exceptions([f], [{"check": "CKV_AWS_6?", "path": "b/*", "reason": "r", "owner": "o", "_used": False}])
        self.assertEqual(f.excepted_by, "")
        iac_checks.apply_exceptions([f], [{"check": "CKV_AWS_6?", "path": "a/*", "reason": "r", "owner": "o", "_used": False}])
        self.assertEqual(f.excepted_by, "r (owner: o)")


class Policy(unittest.TestCase):
    def test_every_checkov_id_in_the_policy_exists(self):
        from checkov.cloudformation.checks.resource.registry import cfn_registry
        from checkov.terraform.checks.resource.registry import resource_registry
        from checkov.terraform.checks.data.registry import data_registry
        known = set()
        for reg in (cfn_registry, resource_registry, data_registry):
            for checks in reg.checks.values():
                known |= {c.id for c in checks}
        policy = iac_checks.load_policy(ACTION / "org-policy.yaml")
        ours = {"CFN_LINT", "TFLINT"} | {c for c in policy if c.startswith("JNET_")}
        missing = sorted(c for c in policy if c not in known and c not in ours)
        self.assertEqual(missing, [], "org-policy.yaml names checks Checkov does not have")

    def test_lint_warnings_never_block(self):
        policy = iac_checks.load_policy(ACTION / "org-policy.yaml")
        f = iac_checks.Finding(check="CFN_LINT:W3005", title="t", file="t.yaml", tool="cfn-lint", severity="warning")
        iac_checks.classify(f, policy)
        self.assertEqual((f.rule, f.blocking), ("lint", False))
        f = iac_checks.Finding(check="CFN_LINT:E3002", title="t", file="t.yaml", tool="cfn-lint", severity="error")
        iac_checks.classify(f, policy)
        self.assertEqual((f.rule, f.blocking), ("lint", True))


if __name__ == "__main__":
    unittest.main()
