#!/usr/bin/env zsh
set -e

PROJECT="project-1ed62a57-14ba-42fb-963"
INSTANCE="opusnexus-db"

while true; do
  STATE=$(gcloud sql instances describe opusnexus-db --project=project-1ed62a57-14ba-42fb-963 --format="value(state)")
  echo "$(date +%T) - Current state: $STATE"
  if [[ "$STATE" == "RUNNABLE" ]]; then
    echo "Database is ready!"
    break
  fi
  sleep 10
done
