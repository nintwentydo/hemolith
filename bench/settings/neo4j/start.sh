#!/bin/sh
set -e
. /settings/neo4j/conf.sh
# The cores are set from outside while it runs, so tell Java how many to plan for.
echo "server.jvm.additional=-XX:ActiveProcessorCount=${CORES:-4}" >> /data/conf/neo4j.conf
export NEO4J_CONF=/data/conf
exec /var/lib/neo4j/bin/neo4j "$@"
