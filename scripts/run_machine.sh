#!/bin/sh
# Starts a Step Functions execution and waits for it. Usage: run_machine.sh <state-machine-arn> <json-input>
# Exits 0 when the execution succeeds and 1 when it fails, times out or is aborted.
set -eu
machine=$1
input=$2
execution=$(aws stepfunctions start-execution --state-machine-arn "$machine" --input "$input" --query executionArn --output text)
echo "started $execution"
while :; do
  status=$(aws stepfunctions describe-execution --execution-arn "$execution" --query status --output text)
  [ "$status" = "RUNNING" ] || break
  sleep 5
done
aws stepfunctions describe-execution --execution-arn "$execution" --query '{status: status, output: output}' --output json
if [ "$status" != "SUCCEEDED" ]; then
  aws stepfunctions get-execution-history --execution-arn "$execution" --reverse-order --max-items 5 \
    --query 'events[?type==`ExecutionFailed`].executionFailedEventDetails' --output json || true
  exit 1
fi
