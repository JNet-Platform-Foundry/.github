#!/usr/bin/env python3
"""Infrastructure golden-path checks: lint, security and org policy (JNET-3054).

One pass over a repository:

  SAM / CloudFormation   cfn-lint, then Checkov. SAM templates are translated to plain
                         CloudFormation first (sam2cfn.py): Checkov's own SAM support
                         crashes on a `Globals` block that uses `!Ref`, which most of our
                         templates have.
  Terraform              tflint per module directory, then Checkov over the tree.
  Org rules              org-policy.yaml maps each rule to the checks that implement it,
                         and says which rules block. JNET_* checks are implemented here.

A finding blocks only when its rule is blocking and no entry in the caller's
.iac-exceptions.yaml covers it. Every exception needs a reason and an owner; one without
either is itself an error. Everything else is reported in the job summary.

Usage: iac_checks.py [--root DIR] [--policy FILE] [--exceptions FILE]
                     [--exclude GLOB ...] [--mode enforce|report]
                     [--json OUT] [--summary OUT]
Exit 1 when anything blocks (in enforce mode), 0 otherwise.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent

DEFAULT_EXCLUDES = [
    "**/node_modules/**", "**/.aws-sam/**", "**/.terraform/**", "**/.terragrunt-cache/**",
    "**/.git/**", ".github/**",
    # Vendored subtrees: scanned in the repo they come from, not in every consumer.
    "infrastructure/common/**", "src/common/**", "src/platform_common/**",
]
CFN_MARKERS = re.compile(r"^AWSTemplateFormatVersion|^Transform:\s*['\"]?AWS::Serverless|\"AWSTemplateFormatVersion\"", re.M)
REQUIRED_TAGS = ("Application", "Environment")


@dataclass
class Finding:
    check: str
    title: str
    file: str
    resource: str = ""
    line: int = 0
    tool: str = "checkov"
    severity: str = ""           # lint only: error | warning
    rule: str = "other"
    blocking: bool = False
    excepted_by: str = ""        # reason of the exception that covers it


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)      # config / tool errors: always block
    notes: list[str] = field(default_factory=list)
    scanned: dict = field(default_factory=lambda: {"templates": [], "terraform": []})
    stale_exceptions: list[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------- discovery

def _excluded(rel: str, excludes: list[str]) -> bool:
    return any(fnmatch.fnmatch(rel, g) or fnmatch.fnmatch(rel + "/", g) for g in excludes)


def discover(root: Path, excludes: list[str]) -> tuple[list[Path], list[Path]]:
    templates, tf_dirs = [], set()
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if _excluded(rel, excludes):
            continue
        if p.suffix in (".yaml", ".yml", ".json", ".template") and p.stat().st_size < 2_000_000:
            try:
                head = p.read_text(errors="ignore")[:20000]
            except OSError:
                continue
            if CFN_MARKERS.search(head):
                templates.append(p)
        elif p.suffix == ".tf":
            tf_dirs.add(p.parent)
    return templates, sorted(tf_dirs)


# ---------------------------------------------------------------------------- tools

def _run(cmd: list[str], cwd: Path | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env={**os.environ, **(env or {})})


def _line_of(template: Path, logical_id: str) -> int:
    """Line of `  <LogicalId>:` in the source template: translated SAM loses line numbers."""
    try:
        for n, line in enumerate(template.read_text(errors="ignore").splitlines(), 1):
            if re.match(rf"^\s{{2}}{re.escape(logical_id)}\s*:", line):
                return n
    except OSError:
        pass
    return 0


def run_cfn_lint(template: Path, root: Path, report: Report) -> None:
    r = _run([sys.executable, "-m", "cfnlint", "--format", "json", str(template)])
    try:
        matches = json.loads(r.stdout or "[]")
    except json.JSONDecodeError:
        report.errors.append(f"cfn-lint could not run on {template.relative_to(root)}: {(r.stderr or r.stdout)[-300:]}")
        return
    for m in matches:
        level = (m.get("Level") or "").lower()
        if level == "informational":
            continue
        rule = m.get("Rule", {})
        report.findings.append(Finding(
            check=f"CFN_LINT:{rule.get('Id', '?')}", title=m.get("Message", "")[:300],
            file=template.relative_to(root).as_posix(),
            line=(m.get("Location", {}).get("Start", {}) or {}).get("LineNumber", 0),
            tool="cfn-lint", severity="error" if level == "error" else "warning",
        ))


def run_checkov(target: Path, framework: str, root: Path, source: Path | None, report: Report,
                external_checks: Path | None = None) -> None:
    cmd = [sys.executable, "-m", "checkov.main", "--framework", framework, "--quiet", "-o", "json",
           "--skip-download"]
    cmd += ["-f", str(target)] if target.is_file() else ["-d", str(target)]
    if external_checks:
        cmd += ["--external-checks-dir", str(external_checks)]
    # No call home: the guideline mapping is only needed for BC_* ids, which we don't use.
    r = _run(cmd, env={"BC_SKIP_MAPPING": "TRUE"})
    try:
        data = json.loads(r.stdout) if r.stdout.strip() else []
    except json.JSONDecodeError:
        report.errors.append(f"checkov ({framework}) could not run on {(source or target).relative_to(root)}: {r.stderr[-300:]}")
        return
    for block in data if isinstance(data, list) else [data]:
        for f in (block.get("results") or {}).get("failed_checks", []):
            resource = f.get("resource", "")
            if source is not None:      # a translated SAM template: point at the source
                file = source.relative_to(root).as_posix()
                logical = resource.split(".", 1)[-1]
                line = _line_of(source, logical)
            else:
                file = (target / (f.get("file_path") or "").lstrip("/")).resolve().relative_to(root).as_posix() \
                    if target.is_dir() else target.relative_to(root).as_posix()
                line = (f.get("file_line_range") or [0])[0]
            report.findings.append(Finding(check=f["check_id"], title=f.get("check_name", ""),
                                           file=file, resource=resource, line=line))


def run_tflint(tf_dir: Path, root: Path, report: Report) -> None:
    if not shutil.which("tflint"):
        report.notes.append("tflint is not installed: Terraform lint skipped")
        return
    r = _run(["tflint", "--format", "json", "--force"], cwd=tf_dir)
    try:
        data = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        report.errors.append(f"tflint could not run in {tf_dir.relative_to(root)}: {r.stderr[-300:]}")
        return
    for i in data.get("issues") or []:
        rng = i.get("range") or {}
        report.findings.append(Finding(
            check=f"TFLINT:{(i.get('rule') or {}).get('name', '?')}", title=i.get("message", "")[:300],
            file=(tf_dir / rng.get("filename", "")).relative_to(root).as_posix() if rng.get("filename") else tf_dir.relative_to(root).as_posix(),
            line=(rng.get("start") or {}).get("line", 0), tool="tflint",
            severity="error" if (i.get("rule") or {}).get("severity") == "error" else "warning",
        ))
    for e in data.get("errors") or []:
        report.notes.append(f"tflint in {tf_dir.relative_to(root)}: {e.get('message', '')[:200]}")


# ---------------------------------------------------------------------------- JNET_* checks

def _cfn_resources(cfn: dict) -> dict:
    return cfn.get("Resources") or {}


def _refs(value) -> set[str]:
    """Logical ids a CloudFormation value refers to (Ref, GetAtt, ${X} in Sub)."""
    out = set()
    if isinstance(value, dict):
        for k, v in value.items():
            if k == "Ref" and isinstance(v, str):
                out.add(v)
            elif k == "Fn::GetAtt":
                out.add(v[0] if isinstance(v, list) else str(v).split(".")[0])
            elif k == "Fn::Sub":
                s = v[0] if isinstance(v, list) else v
                out |= set(re.findall(r"\$\{([A-Za-z0-9]+)(?:\.[A-Za-z]+)?\}", str(s)))
            out |= _refs(v)
    elif isinstance(value, list):
        for v in value:
            out |= _refs(v)
    return out


def _literal(value) -> str:
    """A plain string or an Fn::Sub template string; '' for anything else."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and "Fn::Sub" in value:
        s = value["Fn::Sub"]
        return str(s[0] if isinstance(s, list) else s)
    return ""


def check_lambda_log_groups(cfn: dict, source: Path, root: Path, report: Report) -> None:
    """JNET_LOG_1: every Lambda function has its own log group with a retention."""
    res = _cfn_resources(cfn)
    retained = {lid for lid, r in res.items()
                if r.get("Type") == "AWS::Logs::LogGroup" and (r.get("Properties") or {}).get("RetentionInDays")}
    covered = set()
    for lid in retained:
        covered |= _refs((res[lid].get("Properties") or {}).get("LogGroupName"))
    for lid, r in res.items():
        if r.get("Type") != "AWS::Lambda::Function":
            continue
        props = r.get("Properties") or {}
        logging = (props.get("LoggingConfig") or {}).get("LogGroup")
        # Our convention: FunctionName: !Sub Admin-${Stage}-x beside
        # LogGroupName: !Sub /aws/lambda/Admin-${Stage}-x. Compare the two strings.
        name = _literal(props.get("FunctionName"))
        named = bool(name) and any(
            _literal((res[g].get("Properties") or {}).get("LogGroupName")).endswith("/" + name)
            for g in retained)
        if lid in covered or named or (_refs(logging) & retained) or logging:
            continue
        report.findings.append(Finding(
            check="JNET_LOG_1", title="Lambda function has no log group with a retention of its own",
            file=source.relative_to(root).as_posix(), resource=f"AWS::Lambda::Function.{lid}",
            line=_line_of(source, lid), tool="iac-checks"))


IAM_POLICY_HOLDERS = {
    "AWS::IAM::ManagedPolicy": lambda p: [p.get("PolicyDocument")],
    "AWS::IAM::Policy": lambda p: [p.get("PolicyDocument")],
    "AWS::IAM::Role": lambda p: [x.get("PolicyDocument") for x in p.get("Policies") or [] if isinstance(x, dict)],
    "AWS::IAM::User": lambda p: [x.get("PolicyDocument") for x in p.get("Policies") or [] if isinstance(x, dict)],
    "AWS::IAM::Group": lambda p: [x.get("PolicyDocument") for x in p.get("Policies") or [] if isinstance(x, dict)],
}


def check_wildcard_actions_cfn(cfn: dict, source: Path, root: Path, report: Report) -> None:
    """JNET_IAM_1: no IAM policy allows Action "*".

    Checkov's CKV_AWS_62/63 read inline Role/User/Group policies and AWS::IAM::Policy, but
    not AWS::IAM::ManagedPolicy (found by the seeded-violation test PR, admin-api#445)."""
    for lid, r in _cfn_resources(cfn).items():
        holder = IAM_POLICY_HOLDERS.get(r.get("Type"))
        if not holder:
            continue
        for doc in holder(r.get("Properties") or {}):
            stmts = (doc or {}).get("Statement") if isinstance(doc, dict) else None
            for st in stmts if isinstance(stmts, list) else [stmts] if isinstance(stmts, dict) else []:
                actions = st.get("Action")
                actions = actions if isinstance(actions, list) else [actions]
                if st.get("Effect") == "Allow" and "*" in actions:
                    report.findings.append(Finding(
                        check="JNET_IAM_1", title='IAM policy allows every action (Action: "*")',
                        file=source.relative_to(root).as_posix(), resource=f"{r['Type']}.{lid}",
                        line=_line_of(source, lid), tool="iac-checks"))
                    break


def check_sqs_encryption_cfn(cfn: dict, source: Path, root: Path, report: Report) -> None:
    """JNET_ENC_1: no SQS queue turns its default encryption off.

    New queues are encrypted with SSE-SQS unless SqsManagedSseEnabled is false. Checkov's
    CKV_AWS_27 asks for a KMS key instead, which is a stricter rule (encryption-kms)."""
    for lid, r in _cfn_resources(cfn).items():
        props = r.get("Properties") or {}
        if (r.get("Type") == "AWS::SQS::Queue" and str(props.get("SqsManagedSseEnabled", "")).lower() == "false"
                and not props.get("KmsMasterKeyId")):
            report.findings.append(Finding(
                check="JNET_ENC_1", title="SQS queue turns off its default (SSE-SQS) encryption",
                file=source.relative_to(root).as_posix(), resource=f"AWS::SQS::Queue.{lid}",
                line=_line_of(source, lid), tool="iac-checks"))


def check_sqs_encryption_tf(tf_dir: Path, root: Path, report: Report) -> None:
    """JNET_ENC_1 for Terraform: aws_sqs_queue with sqs_managed_sse_enabled = false and no KMS key."""
    for tf in sorted(tf_dir.glob("*.tf")):
        text = tf.read_text(errors="ignore")
        for m in re.finditer(r'resource\s+"aws_sqs_queue"\s+"([^"]+)"\s*\{', text):
            body, depth, i = "", 1, m.end()
            while i < len(text) and depth:
                depth += {"{": 1, "}": -1}.get(text[i], 0)
                body += text[i]
                i += 1
            if re.search(r"sqs_managed_sse_enabled\s*=\s*false", body) and "kms_master_key_id" not in body:
                report.findings.append(Finding(
                    check="JNET_ENC_1", title="SQS queue turns off its default (SSE-SQS) encryption",
                    file=tf.relative_to(root).as_posix(), resource=f"aws_sqs_queue.{m.group(1)}",
                    line=text[: m.start()].count("\n") + 1, tool="iac-checks"))


def check_sam_tags(template: Path, cfn_source: dict, root: Path, report: Report) -> None:
    """JNET_TAG_1: a SAM stack is tagged, via samconfig `tags` or Globals Tags."""
    glob_tags = (((cfn_source.get("Globals") or {}).get("Function") or {}).get("Tags") or {})
    have = set(glob_tags)
    samconfig = template.parent / "samconfig.toml"
    if samconfig.exists():
        for m in re.finditer(r'^\s*tags\s*=\s*"([^"]*)"', samconfig.read_text(errors="ignore"), re.M):
            have |= {kv.split("=", 1)[0].strip('\\" ') for kv in m.group(1).split() if "=" in kv}
    missing = [t for t in REQUIRED_TAGS if t not in have]
    if missing:
        report.findings.append(Finding(
            check="JNET_TAG_1", title=f"SAM stack is missing tags: {', '.join(missing)} (samconfig `tags` or Globals Tags)",
            file=template.relative_to(root).as_posix(), tool="iac-checks"))


def check_terragrunt_tags(root: Path, excludes: list[str], report: Report) -> None:
    """JNET_TAG_2: the Terragrunt root that generates the provider sets default_tags."""
    for hcl in sorted(list(root.rglob("root.hcl")) + list(root.rglob("terragrunt.hcl"))):
        rel = hcl.relative_to(root).as_posix()
        if _excluded(rel, excludes):
            continue
        text = hcl.read_text(errors="ignore")
        if 'generate "provider"' not in text and "generate \"provider\"" not in text:
            continue
        block = text[text.find("default_tags"):] if "default_tags" in text else ""
        missing = [t for t in REQUIRED_TAGS if not re.search(rf"\b{t}\b\s*=", block[:3000])]
        if missing:
            report.findings.append(Finding(
                check="JNET_TAG_2", title=f"generated provider default_tags is missing: {', '.join(missing)}",
                file=rel, tool="iac-checks"))


# ---------------------------------------------------------------------------- policy

def load_policy(path: Path) -> dict[str, dict]:
    rules = yaml.safe_load(path.read_text())["rules"]
    by_check = {}
    for rule in rules:
        for check in rule["checks"]:
            by_check[check] = rule
    return by_check


def classify(f: Finding, by_check: dict[str, dict]) -> None:
    key = f.check.split(":", 1)[0] if f.tool in ("cfn-lint", "tflint") else f.check
    rule = by_check.get(key)
    if not rule:
        return
    f.rule = rule["id"]
    blocking = bool(rule.get("blocking"))
    if f.tool in ("cfn-lint", "tflint"):
        blocking = blocking and f.severity == "error"
    f.blocking = blocking


def load_exceptions(path: Path, report: Report) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as e:
        report.errors.append(f"{path.name} is not valid YAML: {e}")
        return []
    entries, today = [], dt.date.today()
    for n, e in enumerate(data.get("exceptions") or [], 1):
        where = f"{path.name} entry {n} ({e.get('check', '?')})"
        if not e.get("check"):
            report.errors.append(f"{where}: `check` is required")
            continue
        if not str(e.get("reason", "")).strip() or not str(e.get("owner", "")).strip():
            report.errors.append(f"{where}: an exception needs a `reason` and an `owner`")
            continue
        exp = e.get("expires")
        if exp:
            exp = exp if isinstance(exp, dt.date) else dt.date.fromisoformat(str(exp))
            if exp < today:
                report.notes.append(f"{where} expired on {exp} and no longer applies")
                continue
        entries.append({**e, "_used": False, "_where": where})
    return entries


def apply_exceptions(findings: list[Finding], exceptions: list[dict]) -> None:
    for f in findings:
        for e in exceptions:
            if not fnmatch.fnmatch(f.check, e["check"]):
                continue
            if e.get("path") and not fnmatch.fnmatch(f.file, e["path"]):
                continue
            if e.get("resource") and not fnmatch.fnmatch(f.resource, e["resource"]):
                continue
            f.excepted_by = f'{e["reason"]} (owner: {e["owner"]})'
            f.blocking = False
            e["_used"] = True
            break


# ---------------------------------------------------------------------------- output

def render_summary(report: Report, by_check: dict, mode: str) -> str:
    blocking = [f for f in report.findings if f.blocking]
    failed = bool(blocking or report.errors) and mode == "enforce"
    head = "❌ Infrastructure checks failed" if failed else (
        "✅ Infrastructure checks passed" if not blocking else "⚠️ Infrastructure checks: blocking findings (report mode)")
    out = [f"## {head}", "",
           f"Scanned {len(report.scanned['templates'])} CloudFormation/SAM template(s) and "
           f"{len(report.scanned['terraform'])} Terraform director(y/ies). Policy: org-policy.yaml.", ""]
    rules = {}
    for r in by_check.values():
        rules[r["id"]] = r
    out += ["| Rule | Blocks | Blocking | Reported | Excepted |", "| --- | --- | ---: | ---: | ---: |"]
    for rid, r in list(rules.items()) + [("other", {"title": "Other Checkov findings", "blocking": False})]:
        fs = [f for f in report.findings if f.rule == rid]
        out.append(f"| {r['title']} | {'yes' if r.get('blocking') else 'no'} | "
                   f"{sum(f.blocking for f in fs)} | {sum(not f.blocking and not f.excepted_by for f in fs)} | "
                   f"{sum(bool(f.excepted_by) for f in fs)} |")
    out.append("")
    if report.errors:
        out += ["### Errors", ""] + [f"- {e}" for e in report.errors] + [""]
    if blocking:
        out += ["### Blocking findings", "", "| Check | Where | Resource | What |", "| --- | --- | --- | --- |"]
        out += [f"| `{f.check}` | `{f.file}:{f.line}` | `{f.resource}` | {f.title} |" for f in blocking[:200]]
        out += ["", "Fix them, or add an entry with a `reason` and an `owner` to `.iac-exceptions.yaml`.", ""]
    excepted = [f for f in report.findings if f.excepted_by]
    if excepted:
        out += ["<details><summary>Excepted findings</summary>", "", "| Check | Where | Exception |", "| --- | --- | --- |"]
        out += [f"| `{f.check}` | `{f.file}:{f.line}` | {f.excepted_by} |" for f in excepted[:200]] + ["", "</details>", ""]
    reported = [f for f in report.findings if not f.blocking and not f.excepted_by]
    if reported:
        counts = {}
        for f in reported:
            counts.setdefault((f.rule, f.check.split(":")[0] if f.tool != "checkov" else f.check, f.title if f.tool == "checkov" else f.tool), 0)
            counts[(f.rule, f.check.split(":")[0] if f.tool != "checkov" else f.check, f.title if f.tool == "checkov" else f.tool)] += 1
        out += ["<details><summary>Reported findings (not blocking)</summary>", "",
                "| Rule | Check | Count | What |", "| --- | --- | ---: | --- |"]
        out += [f"| {r} | `{c}` | {n} | {t[:120]} |" for (r, c, t), n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:150]]
        out += ["", "</details>", ""]
    if report.stale_exceptions:
        out += ["Exceptions that matched nothing (remove them): " + "; ".join(e["_where"] for e in report.stale_exceptions), ""]
    if report.notes:
        out += ["<details><summary>Notes</summary>", ""] + [f"- {n}" for n in report.notes] + ["", "</details>", ""]
    return "\n".join(out)


def annotate(report: Report) -> None:
    for e in report.errors:
        print(f"::error title=iac-checks::{e}")
    for f in report.findings:
        if f.blocking:
            print(f"::error file={f.file},line={f.line or 1},title={f.check}::{f.title} {f.resource}".rstrip())


# ---------------------------------------------------------------------------- main

def scan(root: Path, policy: Path, exceptions_file: Path, excludes: list[str]) -> tuple[Report, dict]:
    from sam2cfn import translate          # noqa: E402  (sibling module)
    report, by_check = Report(), load_policy(policy)
    templates, tf_dirs = discover(root, excludes)
    report.scanned["templates"] = [t.relative_to(root).as_posix() for t in templates]
    report.scanned["terraform"] = [d.relative_to(root).as_posix() for d in tf_dirs]
    work = Path(tempfile.mkdtemp(prefix="iac-checks-"))
    for i, t in enumerate(templates):
        run_cfn_lint(t, root, report)
        try:
            cfn, source_doc, is_sam = translate(t)
        except Exception as e:       # an untranslatable template is a lint problem cfn-lint reports
            report.notes.append(f"{t.relative_to(root)}: not scanned by Checkov ({type(e).__name__}: {str(e)[:200]})")
            continue
        out = work / f"t{i}.json"
        out.write_text(json.dumps(cfn))
        run_checkov(out, "cloudformation", root, t, report)
        check_lambda_log_groups(cfn, t, root, report)
        check_sqs_encryption_cfn(cfn, t, root, report)
        check_wildcard_actions_cfn(cfn, t, root, report)
        if is_sam:
            check_sam_tags(t, source_doc, root, report)
    if tf_dirs:
        # One directory at a time: the discovery above has already applied the excludes,
        # and Checkov's own --skip-path is a regex over the absolute path.
        for d in tf_dirs:
            run_checkov(d, "terraform", root, None, report)
            run_tflint(d, root, report)
            check_sqs_encryption_tf(d, root, report)
        check_terragrunt_tags(root, excludes, report)
    for f in report.findings:
        classify(f, by_check)
    exceptions = load_exceptions(exceptions_file, report)
    apply_exceptions(report.findings, exceptions)
    report.stale_exceptions = [e for e in exceptions if not e["_used"]]
    return report, by_check


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--policy", default=str(HERE / "org-policy.yaml"))
    ap.add_argument("--exceptions", default=".iac-exceptions.yaml")
    ap.add_argument("--exclude", action="append", default=[])
    ap.add_argument("--mode", choices=("enforce", "report"), default="enforce")
    ap.add_argument("--json")
    ap.add_argument("--summary")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    exc = Path(a.exceptions)
    exc = exc if exc.is_absolute() else root / exc
    sys.path.insert(0, str(HERE))
    report, by_check = scan(root, Path(a.policy), exc, DEFAULT_EXCLUDES + a.exclude)
    annotate(report)
    summary = render_summary(report, by_check, a.mode)
    if a.summary:
        with open(a.summary, "a") as fh:
            fh.write(summary + "\n")
    else:
        print(summary)
    if a.json:
        Path(a.json).write_text(json.dumps({
            "findings": [asdict(f) for f in report.findings], "errors": report.errors,
            "notes": report.notes, "scanned": report.scanned,
            "stale_exceptions": [e["_where"] for e in report.stale_exceptions]}, indent=1))
    blocked = bool(report.errors or any(f.blocking for f in report.findings))
    return 1 if (blocked and a.mode == "enforce") else 0


if __name__ == "__main__":
    sys.exit(main())
