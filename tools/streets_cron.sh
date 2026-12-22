#!/usr/bin/env bash
# streets_cron.sh - run the driven-roads catalog update automatically, gently.
#
# Run on the Pi HOST:
#     bash streets_cron.sh install    # adds ONE cron line (every 30 min)
#     bash streets_cron.sh remove     # takes it out again
#     bash streets_cron.sh status
#
# Options (env vars, optional):  STREETS=~/streets  CACHE=~/explored/data/gps_cache  PKG=<the repo's app folder>  PYTHON=python3
# Use the same python/venv as explored (it needs numpy + scipy), e.g.  PYTHON=~/explored/venv/bin/python bash streets_cron.sh install
#
# What each run does: skips if explored is running or the last run is still going; otherwise runs the catalog
# at lowest CPU and disk priority. Nothing new in the cache = it exits in a second. It only READS the explored
# cache and only writes ~/streets/driven.npz. Log: ~/streets_catalog.log (kept to the last 500 lines).
# A copy of your crontab is saved as ~/crontab_backup_<date>.txt before any change.
set -u
action="${1:-status}"
PKG="${PKG:-$(cd "$(dirname "$0")/../app" && pwd)}"
STREETS="${STREETS:-$HOME/streets}"; CACHE="${CACHE:-$HOME/explored/data/gps_cache}"; PYTHON="${PYTHON:-python3}"
tag='streets_catalog.py --streets'
line="*/30 * * * * flock -n /tmp/streets_catalog.lock sh -c 'pgrep -f \"[e]xplored_pi.sh run\" >/dev/null || nice -n 19 ionice -c3 $PYTHON $PKG/streets_catalog.py --streets $STREETS --cache $CACHE >> \$HOME/streets_catalog.log 2>&1; tail -n 500 \$HOME/streets_catalog.log > \$HOME/streets_catalog.log.tmp && mv \$HOME/streets_catalog.log.tmp \$HOME/streets_catalog.log'"
current="$(crontab -l 2>/dev/null)"
case "$action" in
  status) echo "$current" | grep -n "$tag" || echo "No streets catalog line installed."; exit 0;;
  install)
    echo "$current" > "$HOME/crontab_backup_$(date +%Y%m%d_%H%M%S).txt"
    # replaces any earlier version of this line, so re-running install always leaves exactly one current line
    printf '%s\n%s\n' "$(echo "$current" | grep -v "$tag")" "$line" | sed '/^$/d' | crontab -
    echo "Installed (replaced any older line). Runs every 30 minutes. Log: ~/streets_catalog.log";;
  remove)
    echo "$current" > "$HOME/crontab_backup_$(date +%Y%m%d_%H%M%S).txt"
    echo "$current" | grep -v "$tag" | crontab -
    echo "Removed.";;
  *) echo "Use: install, remove or status"; exit 1;;
esac
