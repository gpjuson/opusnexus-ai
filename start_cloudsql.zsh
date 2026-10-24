#!/usr/bin/env zsh
set -e

PROJECT="project-1ed62a57-14ba-42fb-963"
INSTANCE="opusnexus-db"

# 1. Wait for any active running operations to clear
ACTIVE_OPS=$(gcloud sql operations list --instance="$INSTANCE" --project="$PROJECT" --filter="status=RUNNING" --format="value(name)")
if [[ -n "$ACTIVE_OPS" ]]; then
  echo "Waiting for existing operation(s) to complete..."
  for op in $ACTIVE_OPS; do
    gcloud sql operations wait "$op" --project="$PROJECT"
  done
fi

# 2. Check current activation policy
CURRENT_POLICY=$(gcloud sql instances describe "$INSTANCE" --project="$PROJECT" --format="value(settings.activationPolicy)")
if [[ "$CURRENT_POLICY" == "ALWAYS" ]]; then
  echo "Instance $INSTANCE is already configured to ALWAYS."
  exit 0
fi

# 3. Patch instance
echo "Starting instance $INSTANCE..."
gcloud sql instances patch "$INSTANCE" --activation-policy=ALWAYS --project="$PROJECT"
