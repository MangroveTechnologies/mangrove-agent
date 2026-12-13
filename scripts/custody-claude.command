#!/bin/bash
# Installed, human-operated Terminal entry point. No caller arguments accepted.
set -euo pipefail
[[ "$#" -eq 0 ]] || exit 2
if ! /Library/Frameworks/Python.framework/Versions/3.13/bin/python3.13 -I /Library/MangroveCustody/client-template/scripts/custody_bootstrap.py claude; then
  echo 'Claude did not start or exited with an error. Wallet permissions were not changed.'
  read -r -p 'Press Return to close. ' _
  exit 1
fi
