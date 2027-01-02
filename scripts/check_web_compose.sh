#!/bin/sh
set -eu
export SITE_ICP_NUMBER=ICP-check WEB_PORT=18421
export WEB_TAG=check SERVER_TAG=check
project="lf04-$$"
dc() { docker compose -p "$project" -f server/docker-compose.yml "$@"; }
dc config -q
trap 'dc down' EXIT
dc up --build -d --wait
base=http://127.0.0.1:18421
curl -fsS "$base/health"
curl -fsS -H 'Accept: text/html' "$base/app/read/123" | grep -q '/app/assets/'
curl -fsS "$base/admin/" >/dev/null
dc stop learnflow-server
curl -fsS "$base/" | grep -q ICP-check
dc start learnflow-server
curl -fsS --retry 8 --retry-delay 2 "$base/health"
before=$(dc ps -q learnflow-server)
test -n "$before"
dc up -d --build --no-deps --force-recreate --wait learnflow-web
test "$before" = "$(dc ps -q learnflow-server)"
curl -fsS "$base/health"
