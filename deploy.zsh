#!/bin/zsh


#!/bin/zsh

# Capture human-readable start time and unix timestamp
start_human=$(date +"%Y-%m-%d %H:%M:%S")
start_time=$(date +%s)

echo "Deployment started at: $start_human"

# --- Place your commands here ---
gcloud run deploy opusnexus-api \
  --source . \
  --region asia-southeast1 \
  --allow-unauthenticated \
  --set-env-vars="FLASK_ENV=production"

# --------------------------------

# Capture human-readable end time and unix timestamp
end_human=$(date +"%Y-%m-%d %H:%M:%S")
end_time=$(date +%s)

# Calculate elapsed time in seconds
elapsed_seconds=$(( end_time - start_time ))

echo "Deployment ended at:   $end_human"
echo "Total time:        $elapsed_seconds seconds"

