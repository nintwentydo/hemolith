#!/bin/sh
# Builds the database from the CSV files. The header of each file is in /settings/neo4j/import.
set -e
rm -rf /data/conf
cp -r /var/lib/neo4j/conf /data/conf
cp /settings/neo4j/neo4j.conf /data/conf/neo4j.conf
export NEO4J_CONF=/data/conf HEAP_SIZE=1200m
h=/settings/neo4j/import
exec /var/lib/neo4j/bin/neo4j-admin database import full neo4j \
  --id-type=integer --max-off-heap-memory=2500m --threads=8 --high-parallel-io=on --report-file=/data/import.report \
  --nodes=Customer=$h/customers.csv,/csv/plain/customers.csv \
  --nodes=Product=$h/products.csv,/csv/plain/products.csv \
  --nodes=Order=$h/orders.csv,/csv/plain/orders.csv \
  --nodes=Person=$h/people.csv,/csv/plain/people.csv \
  --nodes=Post=$h/posts.csv,/csv/plain/posts.csv \
  --relationships=PLACED=$h/placed.csv,/csv/plain/orders.csv \
  --relationships=CONTAINS=$h/contains.csv,/csv/plain/order_lines.csv \
  --relationships=FRIEND=$h/friend.csv,/csv/plain/friendships.csv \
  --relationships=WROTE=$h/wrote.csv,/csv/plain/posts.csv \
  --relationships=LIKES=$h/likes.csv,/csv/plain/likes.csv
