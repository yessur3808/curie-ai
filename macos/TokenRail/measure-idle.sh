#!/bin/bash
# Read only the running app. The widget itself doesn't schedule sampling.
set -euo pipefail
pid=${1:-$(pgrep -xo tokenrail || true)}
if [[ -z $pid ]]; then
    echo 'Open TokenRail first.' >&2
    exit 1
fi
echo "Leave the pointer away from the widget for 60 seconds."
echo "Compare cumulative CPU time and RSS (KiB) at each sample."
for sample in 0 1 2 3 4 5 6; do
    if [[ $sample != 0 ]]; then sleep 10; fi
    ps -p "$pid" -o pid,etime,time,%cpu,rss,comm
done
