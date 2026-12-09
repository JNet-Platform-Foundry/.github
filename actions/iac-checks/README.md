# iac-checks

The infrastructure golden-path check (JNET-3054): **lint, security and org policy** for
SAM/CloudFormation and Terraform, in one job, before an infrastructure change merges.

| Kind                    | SAM / CloudFormation                 | Terraform |
| ----------------------- | ------------------------------------ | --------- |
| Lint                    | cfn-lint                             | tflint    |
| Security and org policy | Checkov (on the translated template) | Checkov   |

One scanner for both is the point: **the org rules are written once**, in
[`org-policy.yaml`](org-policy.yaml), and the same check id covers a SAM template and a
Terraform module wherever Checkov implements both. A few rules Checkov does not express
are checks of our own (`JNET_*`, in `iac_checks.py`).

SAM templates are translated to plain CloudFormation before Checkov sees them, offline
(`sam2cfn.py`): Checkov's own SAM handling crashes on a `Globals` block that uses `!Ref`,
which most of our templates have.

## Usage

As a reusable workflow, which adds a job named **IaC checks** to the PR checks:

```yaml
jobs:
  iac:
    uses: JNet-Platform-Foundry/.github/.github/workflows/iac-checks.yml@v0.2.1
```

Or as a step in a job of your own:

```yaml
- uses: actions/checkout@v4
- uses: JNet-Platform-Foundry/.github/actions/iac-checks@v0.2.1
  with:
    mode: enforce # or report: never fails, still shows what would block
    exclude: |
      cfn-project/**
```

Both are public, so any org can call them. Pin a tag: a release can change the rules.

## What blocks

The job summary has one row per rule, with blocking, reported and excepted counts, then
the blocking findings with file, line and resource, then the reported findings grouped by
check. Blocking findings are also `::error` annotations on the PR.

| Rule                                              | Blocks      | Checks                                                                                                            |
| ------------------------------------------------- | ----------- | ----------------------------------------------------------------------------------------------------------------- |
| No public buckets or data stores                  | yes         | RDS, ECR, KMS, MQ, Redshift, DMS, Lambda, snapshots, SQS policy, S3 access points                                 |
| Data stores are encrypted at rest                 | yes         | EBS, OpenSearch, RDS, EFS, Kinesis, Redshift, DocumentDB, Aurora; `JNET_ENC_1` SQS does not turn SSE-SQS off |
| No wildcard IAM                                   | yes         | `CKV_AWS_1`, `CKV_AWS_62`, `CKV_AWS_63`; `JNET_IAM_1` any IAM policy with `Action: \"*\"`, managed policies included                                                                           |
| Lambda runtimes are supported                     | yes         | `CKV_AWS_363`                                                                                                     |
| Templates and modules pass lint                   | errors only | cfn-lint `E*`, tflint errors                                                                                      |
| S3 buckets set every Block Public Access flag     | not yet     | `CKV_AWS_53`–`56`                                                                                                 |
| Data stores are encrypted with a KMS key          | not yet          | `CKV_AWS_26` (SNS), `CKV_AWS_27`, `119`, `158`, `173`                                                                                 |
| IAM write and restrictable actions are scoped     | not yet     | `CKV_AWS_111`, `290`, `355`                                                                                       |
| Every Lambda function's log group has a retention | not yet     | `CKV_AWS_66`, `JNET_LOG_1`                                                                                        |
| Stacks carry the required tags                    | not yet     | `JNET_TAG_1` (SAM), `JNET_TAG_2` (Terragrunt `default_tags`)                                                      |

Every other Checkov finding is reported and never blocks. A rule moves from "not yet" to
blocking in a release of this action, once the baseline shows the estate is clean or
excepted for it.

## Exceptions

A finding that is accepted goes in the repo's `.iac-exceptions.yaml`. **Every entry needs
a `reason` and an `owner`**; an entry without either is an error that fails the check.

```yaml
exceptions:
  - check: CKV_AWS_63 # glob: "CKV_AWS_6[23]" covers both IAM checks
    resource: AWS::IAM::Role.DeployRole # optional glob over the resource
    path: infrastructure/ci/*.yaml # optional glob over the file
    reason: CI deploy role; scoped by a permissions boundary instead.
    owner: platform-team
    expires: 2027-06-30 # optional; ignored (and reported) after this date
```

An exception that matches nothing is reported, so the file does not collect dead entries.

## Always skipped

Vendored subtrees and build output: `infrastructure/common/`, `src/common/`,
`src/platform_common/`, `node_modules/`, `.aws-sam/`, `.terraform/`,
`.terragrunt-cache/`, `.git/`, `.github/`. They are scanned in the repo they come from.

## Developing

```bash
python3 -m pip install checkov==3.4.14 cfn-lint==1.62.0 aws-sam-translator==1.118.0
python3 -m unittest discover -s actions/iac-checks/tests -v
python3 actions/iac-checks/iac_checks.py --root ../some-repo --mode report
```

`tests/fixtures/seeded` is the seeded violation the self-test proves is blocked;
`excepted` and `bad-exception` cover the exceptions file.
