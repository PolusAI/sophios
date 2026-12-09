#!/usr/bin/env bash
set -euo pipefail
tr '[:lower:]' '[:upper:]' < "$1"
