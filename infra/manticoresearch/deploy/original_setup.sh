
#!/bin/bash
set -e

CLUSTER="deai"

# Additional nodes to join, supplied by the experiment configuration.
# For one node, this variable is empty.
NODES="${MANTICORE_NODES:-}"

in_cluster() {
    mysql -h "$1" -P9306 -N \
        -e "SHOW STATUS LIKE 'cluster_${CLUSTER}_status'" | grep -q .
}

if in_cluster manticore01; then
    echo "Cluster ${CLUSTER} is already set up"
else
    echo "Setting up cluster ${CLUSTER}..."
    mysql -h manticore01 -P9306 -e "CREATE CLUSTER ${CLUSTER}"
fi

for node in $NODES; do
    if in_cluster "$node"; then
        echo "Node $node is already part of cluster ${CLUSTER}"
    else
        echo "Adding node $node to cluster ${CLUSTER}..."
        mysql -h "$node" -P9306 \
            -e "JOIN CLUSTER ${CLUSTER} AT 'manticore01:9312'"
    fi
done

mysql -h manticore01 -P9306 \
    -e "SHOW STATUS LIKE 'cluster_${CLUSTER}_%'"

echo "Cluster ${CLUSTER} ready"
