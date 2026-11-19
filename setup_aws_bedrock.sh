#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# OpusNexus AI - AWS Bedrock AI Provider Setup Script
#
# 1) When run in AWS CloudShell:
#      Attaches AmazonBedrockFullAccess to the EC2 instance's IAM Role (SSMInstanceRole)
#      so the OpusNexus-AI EC2 server can invoke AWS Bedrock without static keys.
# 2) When run on the Ubuntu EC2 Server (/home/ubuntu/opusnexus-ai):
#      Installs boto3, registers "AWS Bedrock" and Bedrock models (Amazon Nova Pro/Lite
#      & Anthropic Claude 3.5 Sonnet) in the OpusNexus database, and restarts the service.
# ==============================================================================

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REGION="${AWS_REGION:-ap-south-1}"
ROLE_NAME="${1:-SSMInstanceRole}"

echo "============================================================"
echo " Configuring AWS Bedrock AI for OpusNexus"
echo " Region : ${REGION}"
echo "============================================================"

# Step A: If we have IAM permissions (e.g., in AWS CloudShell), grant SSMInstanceRole access to Bedrock
if command -v aws >/dev/null 2>&1; then
  echo "--> Checking IAM role (${ROLE_NAME}) Bedrock permissions..."
  if aws iam attach-role-policy \
       --role-name "${ROLE_NAME}" \
       --policy-arn "arn:aws:iam::aws:policy/AmazonBedrockFullAccess" 2>/dev/null; then
    echo "    [OK] Attached AmazonBedrockFullAccess to IAM Role '${ROLE_NAME}'!"
  else
    echo "    [INFO] Could not attach IAM policy from this session (run ./setup_aws_bedrock.sh in AWS CloudShell once to grant '${ROLE_NAME}' Bedrock permissions)."
  fi
fi

# Step B: If running inside the Ubuntu EC2 server where .venv exists, install boto3 & seed Bedrock provider/models
if [[ -d "${APP_DIR}/.venv" ]]; then
  APP_USER="${SUDO_USER:-ubuntu}"
  echo "--> Installing boto3 into ${APP_DIR}/.venv..."
  sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/pip" install --no-cache-dir "boto3>=1.34.0"

  echo "--> Seeding 'AWS Bedrock' Provider & Models into OpusNexus database..."
  sudo -u "${APP_USER}" "${APP_DIR}/.venv/bin/python" -c "
from app import app, db, AiProvider, ModelConfig

with app.app_context():
    # Ensure AWS Bedrock provider exists
    bp = AiProvider.query.filter_by(provider_type='bedrock').first()
    if not bp:
        # Deactivate other providers and make AWS Bedrock active
        for p in AiProvider.query.all():
            p.is_active = False
        bp = AiProvider(
            name='AWS Bedrock (Mumbai)',
            provider_type='bedrock',
            api_key='',
            org_id='${REGION}',
            base_url='',
            is_active=True
        )
        db.session.add(bp)
        db.session.commit()
        print(f'Created and activated provider: {bp.name} (id={bp.id})')
    else:
        for p in AiProvider.query.all():
            p.is_active = (p.id == bp.id)
        if not bp.org_id:
            bp.org_id = '${REGION}'
        db.session.commit()
        print(f'Activated existing Bedrock provider: {bp.name} (id={bp.id})')

    bedrock_models = [
        ('apac.amazon.nova-pro-v1:0', 'AWS Bedrock - Amazon Nova Pro (Multimodal, High Accuracy)', 'Medium', True),
        ('apac.amazon.nova-lite-v1:0', 'AWS Bedrock - Amazon Nova Lite (Fast & Cost-Effective)', 'Low', False),
        ('apac.anthropic.claude-3-5-sonnet-20241022-v2:0', 'AWS Bedrock - Anthropic Claude 3.5 Sonnet v2 (APAC)', 'Medium', False),
        ('anthropic.claude-3-haiku-20240307-v1:0', 'AWS Bedrock - Anthropic Claude 3 Haiku', 'Low', False),
    ]
    for m_name, m_desc, m_think, m_def in bedrock_models:
        existing = ModelConfig.query.filter_by(name=m_name).first()
        if not existing:
            if m_def:
                for m in ModelConfig.query.all():
                    m.is_default = False
            mc = ModelConfig(
                name=m_name,
                description=m_desc,
                thinking_level=m_think,
                enabled=True,
                is_default=m_def,
                provider_id=bp.id
            )
            db.session.add(mc)
            print(f'Added Bedrock model: {m_name}')
        else:
            existing.provider_id = bp.id
            existing.enabled = True
    db.session.commit()
"

  if systemctl list-unit-files | grep -q "^opusnexus.service"; then
    echo "--> Restarting opusnexus.service..."
    systemctl restart opusnexus.service
    echo "    [OK] opusnexus.service restarted!"
  fi
fi

echo "============================================================"
echo " AWS Bedrock Setup Step Complete!"
echo "============================================================"
