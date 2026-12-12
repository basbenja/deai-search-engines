#!/bin/bash
# Healthcheck for the Manticore nodes.
#
# Healthy (exit 0) when searchd answers SQL AND the node is either:
#   - not in the cluster yet (first start, before setup.sh creates/joins it), or
#   - in the cluster with status "primary".
# Anything else ("disconnected" while bootstrapping, "recovery-required", ...)
# is unhealthy, so nodes that depend on this one wait.
#
# Note: the image's mysql client config forces table output, so instead of
# parsing columns we just search the output for the words we care about.

CLUSTER="deai"

# Fails (unhealthy) if searchd isn't answering SQL yet.
out=$(mysql -h127.0.0.1 -P9306 -e "SHOW STATUS LIKE 'cluster_${CLUSTER}_status'") || exit 1

# No row -> the node isn't in the cluster yet -> healthy.
if ! echo "$out" | grep -q "cluster_${CLUSTER}_status"; then
    exit 0
fi

# Row present -> healthy only if the status is "primary".
if echo "$out" | grep -qw primary; then
    exit 0
fi

echo "$out"
exit 1
