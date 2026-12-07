#!/bin/sh
# Runs on the TV at boot (/var/lib/webosbrew/init.d/): tries every stream of the
# playlist from this connection and uploads the result, so that build_dach.py
# can avoid or relay the ones that are blocked here.
BASE="https://iptv.example.org"
KEY="change-me"   # REPORT_KEY of the nginx container

(
    sleep "${IPTV_CHECK_DELAY:-120}"
    list=/tmp/iptv-home-check.txt
    report=/tmp/iptv-home-report.txt
    curl -sf -m 30 -o "$list" "$BASE/home-check.txt" || exit 0
    : > "$report"
    n=0
    while read -r url; do
        [ -n "$url" ] || continue
        (
            code=$(curl -s -L -o /dev/null -m 8 -r 0-4095 -w '%{http_code}' "$url")
            echo "$code $url" >> "$report"
        ) &
        n=$((n + 1))
        [ $((n % 6)) -eq 0 ] && wait
    done < "$list"
    wait
    curl -sf -m 30 -T "$report" "$BASE/report/$KEY"
) > /dev/null 2>&1 &
