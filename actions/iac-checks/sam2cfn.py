"""Translate a SAM template to plain CloudFormation, offline.

Checkov's own SAM handling fails on a `Globals` block that uses `!Ref` (most of our
templates), so iac-checks scans the translated template instead, the same document
CloudFormation deploys. Local artifact paths (CodeUri: src/) become placeholder S3 URIs,
because the translator only accepts S3 locations, and managed-policy names are left
unresolved so nothing calls IAM.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from cfnlint.decode import decode
from samtranslator.translator.transform import transform

URI_KEYS = {
    "AWS::Serverless::Function": "CodeUri",
    "AWS::Serverless::LayerVersion": "ContentUri",
    "AWS::Serverless::Api": "DefinitionUri",
    "AWS::Serverless::HttpApi": "DefinitionUri",
    "AWS::Serverless::StateMachine": "DefinitionUri",
    "AWS::Serverless::Application": "Location",
}


class _NoManagedPolicies:
    def load(self):
        return {}


def _s3(value):
    if not isinstance(value, str) or value.startswith("s3://"):
        return value
    return f"s3://local-artifacts/{value.strip('./') or 'root'}"


def _is_sam(doc: dict) -> bool:
    t = doc.get("Transform")
    return "AWS::Serverless-2016-10-31" in (t if isinstance(t, list) else [t])


def translate(path: Path) -> tuple[dict, dict, bool]:
    """(CloudFormation document, source document, whether the source was SAM)."""
    doc, errors = decode(str(path))
    if doc is None:
        raise ValueError(f"cannot parse: {errors}")
    source = json.loads(json.dumps(doc, default=str))
    if not _is_sam(source):
        return source, source, False
    tpl = copy.deepcopy(source)
    for res in (tpl.get("Resources") or {}).values():
        key = URI_KEYS.get(res.get("Type"))
        if not key:
            continue
        props = res.setdefault("Properties", {})
        if key in props:
            props[key] = _s3(props[key])
        elif res["Type"] == "AWS::Serverless::Function" and props.get("PackageType") == "Image":
            # sam build fills ImageUri in from the Metadata; offline, a placeholder will do.
            props.setdefault("ImageUri", "123456789012.dkr.ecr.us-east-1.amazonaws.com/local:latest")
        elif (res["Type"] == "AWS::Serverless::Function" and props.get("PackageType") != "Image"
              and "InlineCode" not in props and "ImageUri" not in props):
            props["CodeUri"] = "s3://local-artifacts/code"
    fn_globals = (tpl.get("Globals") or {}).get("Function") or {}
    if "CodeUri" in fn_globals:
        fn_globals["CodeUri"] = _s3(fn_globals["CodeUri"])
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
    return transform(tpl, {}, _NoManagedPolicies()), source, True
