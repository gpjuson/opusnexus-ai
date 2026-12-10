#!/bin/zsh

# Capture human-readable start time and unix timestamp
start_human=$(date +"%Y-%m-%d %H:%M:%S")
start_time=$(date +%s)

echo "Deployment started at: $start_human"

env_vars="FLASK_ENV=production,SESSION_COOKIE_SECURE=true,GCP_PROJECT_ID=project-1ed62a57-14ba-42fb-963,GCP_REGION=asia-southeast1,DATABASE_URL=postgresql+psycopg2://dbadmin:Lev1t1cu5v1%3A1@/opusnexus?host=/cloudsql/project-1ed62a57-14ba-42fb-963:asia-southeast1:opusnexus-db"

# Pass SECRET_KEY if provided in the shell environment (recommended for stable sessions across restarts/instances)
if [[ -n "${SECRET_KEY:-}" ]]; then
  env_vars="${env_vars},SECRET_KEY=${SECRET_KEY}"
else
  echo "Note: SECRET_KEY not set in shell; preserving existing Cloud Run SECRET_KEY if configured."
fi

gcloud run deploy opusnexus-api \
  --source . \
  --region asia-southeast1 \
  --allow-unauthenticated \
  --memory=1Gi \
  --timeout=600 \
  --add-cloudsql-instances="project-1ed62a57-14ba-42fb-963:asia-southeast1:opusnexus-db" \
  --update-env-vars="${env_vars}"

# Capture human-readable end time and unix timestamp
end_human=$(date +"%Y-%m-%d %H:%M:%S")
end_time=$(date +%s)

# Calculate elapsed time in seconds
elapsed_seconds=$(( end_time - start_time ))

echo "Deployment ended at:   $end_human"
echo "Total time:        $elapsed_seconds seconds"

