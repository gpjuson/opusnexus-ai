#!/bin/zsh

# Capture human-readable start time and unix timestamp
start_human=$(date +"%Y-%m-%d %H:%M:%S")
start_time=$(date +%s)

echo "Deployment started at: $start_human"

gcloud run deploy opusnexus-api \
  --source . \
  --region asia-southeast1 \
  --allow-unauthenticated \
  --add-cloudsql-instances="project-1ed62a57-14ba-42fb-963:asia-southeast1:opusnexus-db" \
  --set-env-vars="FLASK_ENV=production,GCP_PROJECT_ID=project-1ed62a57-14ba-42fb-963,GCP_REGION=asia-southeast1,DATABASE_URL=postgresql+psycopg2://dbadmin:Lev1t1cu5v1%3A1@/opusnexus?host=/cloudsql/project-1ed62a57-14ba-42fb-963:asia-southeast1:opusnexus-db"

# Capture human-readable end time and unix timestamp
end_human=$(date +"%Y-%m-%d %H:%M:%S")
end_time=$(date +%s)

# Calculate elapsed time in seconds
elapsed_seconds=$(( end_time - start_time ))

echo "Deployment ended at:   $end_human"
echo "Total time:        $elapsed_seconds seconds"

