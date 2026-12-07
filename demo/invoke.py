"""Invoke an AgentCore runtime by name (boto3, SigV4) — no agentcore CLI needed.

Usage: python3 demo/invoke.py <runtime_name> <session_id> <prompt_file>
Prints the runtime's JSON response body to stdout. Region: AGENT_REGION (default us-east-1).
"""
import json
import os
import sys

import boto3
from botocore.config import Config

REGION = os.environ.get("AGENT_REGION", "us-east-1")


def runtime_arn(name):
    """ARN of the runtime called `name` (fails if it does not exist)."""
    ctl = boto3.client("bedrock-agentcore-control", region_name=REGION)
    for page in ctl.get_paginator("list_agent_runtimes").paginate():
        for rt in page["agentRuntimes"]:
            if rt["agentRuntimeName"] == name:
                return rt["agentRuntimeArn"]
    sys.exit(f"runtime {name!r} not found in {REGION}")


def main():
    name, session_id, prompt_file = sys.argv[1:4]
    prompt = open(prompt_file, encoding="utf-8").read()
    # one marketing turn takes ~2-3 min: long read timeout, no client retries (a retry would re-run the turn)
    client = boto3.client("bedrock-agentcore", region_name=REGION,
                          config=Config(read_timeout=900, retries={"max_attempts": 1}))
    resp = client.invoke_agent_runtime(agentRuntimeArn=runtime_arn(name), runtimeSessionId=session_id,
                                       payload=json.dumps({"prompt": prompt}).encode())
    sys.stdout.write(resp["response"].read().decode())


if __name__ == "__main__":
    main()
