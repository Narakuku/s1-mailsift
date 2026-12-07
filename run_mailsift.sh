#!/bin/sh
# Run SystemOne Mailsift with its own virtualenv interpreter.
# The HA add-on image's python3 lacks ensurepip, so .venv was created with
# `python3 -m venv --without-pip` and pip was bootstrapped via get-pip.py.
set -u
cd "$(dirname "$0")" || exit 1

echo "=== $(date -Iseconds) SystemOne Mailsift start ==="
.venv/bin/python mailsift.py
status=$?
echo "=== $(date -Iseconds) SystemOne Mailsift exit $status ==="
exit "$status"
