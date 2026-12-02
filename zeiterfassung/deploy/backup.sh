#!/bin/sh
# Tägliche, konsistente Sicherung der Datenbank. Behält 60 Tage.
set -eu
DIR=/opt/zeiterfassung/backups
mkdir -p "$DIR"
FILE="$DIR/data-$(date +%Y%m%d-%H%M).db"
sqlite3 /opt/zeiterfassung/data.db ".backup '$FILE'"
gzip -f "$FILE"
find "$DIR" -name 'data-*.db.gz' -mtime +60 -delete
