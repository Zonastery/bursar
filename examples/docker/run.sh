#!/bin/sh
# Disposable demo only. Each run owns and removes its own Compose project.
set -eu
cd "$(dirname "$0")"
COMPOSE_PROJECT_NAME="bursar-demo-$(date +%s)-$$"
export COMPOSE_PROJECT_NAME
cleanup() {
  docker compose down --volumes --remove-orphans >/dev/null
}
trap cleanup EXIT HUP INT TERM

docker compose up -d --build --wait db
docker compose run --rm -T --build setup migrate
docker compose exec -T db psql -U demo_admin -d bursar -v ON_ERROR_STOP=1 <<'SQL'
CREATE ROLE demo_app LOGIN PASSWORD 'demo_app' NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
CREATE ROLE demo_ops LOGIN PASSWORD 'demo_ops' NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;
GRANT bursar_client TO demo_app WITH INHERIT FALSE, SET TRUE;
GRANT bursar_operator TO demo_ops WITH INHERIT FALSE, SET TRUE;
SQL
docker compose run --rm -T --entrypoint sh setup -c \
  'bursar config init /tmp/starter.yaml && bursar tenant bootstrap acme /tmp/starter.yaml'
docker compose run --rm -T example
docker compose run --rm -T example
