#!/bin/sh
# Makes /data/conf from the image's own configuration with our changes at the end. Neo4j refuses a setting that appears twice,
# so the image's line goes first. Its Java options stay, because server.jvm.additional is a list.
set -e
rm -rf /data/conf
cp -r /var/lib/neo4j/conf /data/conf
ours=/settings/neo4j/neo4j.conf
for name in $(grep -v '^#' $ours | grep = | cut -d= -f1); do
  [ "$name" = server.jvm.additional ] || sed -i "/^$name=/d" /data/conf/neo4j.conf
done
sed "s/:47687/:${BOLT_PORT:-47687}/" $ours >> /data/conf/neo4j.conf
