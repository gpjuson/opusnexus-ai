#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# OpusNexus AI - S3 Shared Folder Sync Helper
# Syncs code, sources, or server_documents with an AWS S3 bucket folder.
#
# Usage:
#   ./s3_sync.sh push [s3://bucket-name/prefix]   # Upload local folder -> S3
#   ./s3_sync.sh pull [s3://bucket-name/prefix]   # Download S3 -> local folder
# ==============================================================================

ACTION="${1:-help}"
S3_URI="${2:-${OPUSNEXUS_S3_URI:-s3://s3rdsbucket1/opusnexus}}"
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "$ACTION" in
  push)
    echo "Uploading OpusNexus files to ${S3_URI} ..."
    aws s3 sync "${APP_DIR}" "${S3_URI}" \
      --exclude ".git/*" \
      --exclude ".venv/*" \
      --exclude "venv/*" \
      --exclude "__pycache__/*" \
      --exclude "*.pyc" \
      --exclude ".DS_Store" \
      --exclude "*.zip"
    echo "Done! Files pushed to ${S3_URI}"
    ;;
  pull)
    echo "Downloading OpusNexus files from ${S3_URI} to ${APP_DIR} ..."
    aws s3 sync "${S3_URI}" "${APP_DIR}" \
      --exclude ".git/*" \
      --exclude ".venv/*" \
      --exclude "venv/*"
    echo "Done! Files pulled from ${S3_URI}"
    ;;
  *)
    echo "Usage: ./s3_sync.sh <push|pull> [s3://bucket-name/opusnexus]"
    exit 1
    ;;
esac
