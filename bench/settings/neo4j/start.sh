#!/bin/sh
# Neo4j wants its own configuration folder, so copy the image's and put ours on top.
set -e
rm -rf /data/conf
cp -r /var/lib/neo4j/conf /data/conf
sed "s/:47687/:${BOLT_PORT:-47687}/" /settings/neo4j/neo4j.conf > /data/conf/neo4j.conf
# The cores are set from outside while it runs, so tell Java how many to plan for.
echo "server.jvm.additional=-XX:ActiveProcessorCount=${CORES:-4}" >> /data/conf/neo4j.conf
export NEO4J_CONF=/data/conf
exec /var/lib/neo4j/bin/neo4j "$@"
