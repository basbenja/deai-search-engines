#!/bin/bash
set -e   # stop at the first command that fails

NODES="manticore02 manticore03"
CLUSTER="deai"

in_cluster() {
  mysql -h "$1" -P9306 -N -e "SHOW STATUS LIKE 'cluster_${CLUSTER}_status'" | grep -q .
}

if in_cluster manticore01; then
    echo "Cluster ${CLUSTER} is already set up"
else
    echo "Setting up cluster..."
    mysql -h manticore01 -P9306 -e "CREATE CLUSTER ${CLUSTER}"
fi

for node in $NODES; do
    if in_cluster "$node"; then
        echo "Node $node is already part of cluster ${CLUSTER}"
    else
        echo "Adding node $node to cluster ${CLUSTER}..."
        mysql -h "$node" -P9306 -e "JOIN CLUSTER ${CLUSTER} AT 'manticore01:9312'"
    fi
done

mysql -h manticore01 -P9306 -e "SHOW STATUS LIKE 'cluster_${CLUSTER}_%'"
echo "Cluster ${CLUSTER} ready"
