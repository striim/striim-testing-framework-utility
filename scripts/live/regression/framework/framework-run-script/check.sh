#!/bin/bash
# Runs on this host with bash, in this directory. A non-zero exit fails the case.
set -euo pipefail
[ -f seed.sql ] || { echo "not started in the case's directory: $PWD"; exit 1; }
echo "repairing nothing in $EXPECTED_SCHEMA.$1"
