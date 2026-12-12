#!/bin/bash
# Entrypoint for manticore01, the node that bootstraps the cluster.
#
# After a clean `docker compose down`, nodes stop in order 3 -> 2 -> 1, so
# manticore01 stops last and its grastate.dat says "safe_to_bootstrap: 1".
# In that case it must start with --new-cluster, because no other node is
# running to rejoin. Otherwise (first start, or only this node restarted while
# the others are up) it starts normally.

GRASTATE=/var/lib/manticore/grastate.dat

# The image's default command
CMD=(searchd -c /etc/manticoresearch/manticore.conf.sh --nodetach)

if grep -q 'safe_to_bootstrap: 1' "$GRASTATE" 2>/dev/null; then
    echo "[bootstrap] safe_to_bootstrap=1 -> starting with --new-cluster"
    CMD+=(--new-cluster)
else
    echo "[bootstrap] no safe_to_bootstrap=1 -> starting normally"
fi

# exec: searchd replaces this script as the main process, so it receives
# Docker's stop signal directly and shuts down cleanly.
exec docker-entrypoint.sh "${CMD[@]}"
