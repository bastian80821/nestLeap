#!/bin/bash
# Install scripts/crontab.txt for the current user, with paths for this checkout.
# Replaces the user's whole crontab. Logs go to ~/logs.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p "$HOME/logs"
sed -e "s|^NL=.*|NL=$PWD|" -e "s|^LOGS=.*|LOGS=$HOME/logs|" scripts/crontab.txt | crontab -
echo "crontab installed (NL=$PWD, LOGS=$HOME/logs):"
crontab -l | grep -cE '^[0-9*]' | xargs echo "  jobs:"
