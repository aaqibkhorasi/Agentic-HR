#!/bin/sh
# Starts an offboarding execution and waits for it.
# Usage: run_machine.sh <state-machine-arn> employee <tenant_id> <employee_id>
#        run_machine.sh <state-machine-arn> tenant <tenant_id> <confirm_tenant_id>
# The ids are validated before AWS is called and the input JSON is built by jq, so no
# operator value is ever pasted into a shell or JSON string.
# Exits 0 when the execution succeeds and 1 when it fails, times out or is aborted.
set -eu

die() {
  echo "$1" >&2
  exit 2
}

[ "$#" -eq 4 ] || die "usage: run_machine.sh <state-machine-arn> employee|tenant <tenant_id> <employee_id|confirm_tenant_id>"
machine=$1
kind=$2
tenant=$3
last=$4

# grep checks line by line, so refuse any value with a line break before matching.
nl='
'
case "$tenant$last" in *"$nl"*) die "ids must be on one line" ;; esac

printf '%s' "$tenant" | grep -Eq '^[a-z][a-z0-9-]{1,30}$' || die "invalid tenant id"
case $kind in
  employee)
    printf '%s' "$last" | grep -Eq '^[A-Za-z0-9_-]{1,64}$' || die "invalid employee id"
    input=$(jq -cn --arg t "$tenant" --arg e "$last" '{tenant_id: $t, employee_id: $e}')
    ;;
  tenant)
    printf '%s' "$last" | grep -Eq '^[a-z][a-z0-9-]{1,30}$' || die "invalid confirmation id"
    input=$(jq -cn --arg t "$tenant" --arg c "$last" '{tenant_id: $t, confirm_tenant_id: $c}')
    ;;
  *) die "kind must be employee or tenant" ;;
esac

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
