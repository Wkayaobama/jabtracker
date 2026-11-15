#!/usr/bin/env bash
# Start the MongoDB the test suite needs, on 127.0.0.1:27017, with Docker.
#
#   backend/scripts/start_test_mongo.sh
#
# Safe to run again: it reuses the container if it exists. The image comes
# from Docker Hub, or — where Docker Hub is unreachable or rate-limited, as on
# shared build machines — from Amazon's public mirror of the same image.
# Where no Docker daemon is running and this is root (a disposable build or
# cloud machine), it starts one.
set -euo pipefail

name="${TEST_MONGO_NAME:-jabtracker-test-mongo}"
port="${TEST_MONGO_PORT:-27017}"

if ! docker info > /dev/null 2>&1; then
  if [ "$(id -u)" = "0" ] && command -v dockerd > /dev/null; then
    echo "Starting the Docker daemon…"
    (nohup dockerd > /tmp/dockerd.log 2>&1 &)
    for _ in $(seq 1 30); do docker info > /dev/null 2>&1 && break; sleep 1; done
  fi
  docker info > /dev/null 2>&1 || { echo "Docker is not running." >&2; exit 1; }
fi

if [ -n "$(docker ps -q --filter "name=^${name}$")" ]; then
  echo "MongoDB is already running ($name, 127.0.0.1:$port)."
elif [ -n "$(docker ps -aq --filter "name=^${name}$")" ]; then
  docker start "$name" > /dev/null
else
  started=""
  for image in mongo:7 public.ecr.aws/docker/library/mongo:7; do
    if docker image inspect "$image" > /dev/null 2>&1 || docker pull --quiet "$image" > /dev/null 2>&1; then
      docker run -d --name "$name" -p "127.0.0.1:${port}:27017" "$image" > /dev/null
      started="$image"
      break
    fi
  done
  [ -n "$started" ] || { echo "Could not get a MongoDB image (tried Docker Hub and public.ecr.aws)." >&2; exit 1; }
fi

for _ in $(seq 1 60); do
  if docker exec "$name" mongosh --quiet --eval 'db.adminCommand({ping: 1}).ok' 2> /dev/null | grep -q 1; then
    echo "MongoDB is ready on 127.0.0.1:$port (container $name)."
    exit 0
  fi
  sleep 1
done
echo "MongoDB did not become ready; see: docker logs $name" >&2
exit 1
