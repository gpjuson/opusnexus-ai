#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# OpusNexus AI - Automated AWS API Gateway (HTTPS) Setup Script
# Creates an Internal NLB + API Gateway HTTP API + VPC Link in ap-south-1
# so OpusNexus AI is accessible via https://<api-id>.execute-api.ap-south-1.amazonaws.com
# ==============================================================================

REGION="${AWS_REGION:-ap-south-1}"
INSTANCE_ID="${1:-}"

if [[ -z "${INSTANCE_ID}" ]]; then
  INSTANCE_ID=$(aws ec2 describe-instances \
    --region "${REGION}" \
    --filters "Name=tag:Name,Values=*Opus*,*opus*,*Nexus*,*nexus*" "Name=instance-state-name,Values=running" \
    --query "Reservations[].Instances[] | sort_by(@, &LaunchTime)[-1].InstanceId" \
    --output text 2>/dev/null || true)
fi

if [[ -z "${INSTANCE_ID}" || "${INSTANCE_ID}" == "None" ]]; then
  # Fallback: pick the most recently launched running instance in the region
  INSTANCE_ID=$(aws ec2 describe-instances \
    --region "${REGION}" \
    --filters "Name=instance-state-name,Values=running" \
    --query "Reservations[].Instances[] | sort_by(@, &LaunchTime)[-1].InstanceId" \
    --output text)
fi

echo "============================================================"
echo " Setting up AWS API Gateway HTTPS Endpoint for OpusNexus AI"
echo " Region      : ${REGION}"
echo " Instance ID : ${INSTANCE_ID}"
echo "============================================================"

# 1. Inspect the EC2 instance networking details
read -r VPC_ID SUBNET_ID SG_ID PRIVATE_IP < <(
  aws ec2 describe-instances \
    --region "${REGION}" \
    --instance-ids "${INSTANCE_ID}" \
    --query "Reservations[0].Instances[0].[VpcId,SubnetId,SecurityGroups[0].GroupId,PrivateIpAddress]" \
    --output text
)

echo "--> Discovered Instance Details:"
echo "    VPC ID      : ${VPC_ID}"
echo "    Subnet ID   : ${SUBNET_ID}"
echo "    Security Grp: ${SG_ID}"
echo "    Private IP  : ${PRIVATE_IP}"

# 2. Create (or reuse) Internal Network Load Balancer (NLB)
NLB_NAME="opusnexus-internal-nlb"
NLB_ARN=$(aws elbv2 describe-load-balancers --region "${REGION}" --names "${NLB_NAME}" --query "LoadBalancers[0].LoadBalancerArn" --output text 2>/dev/null || true)

if [[ -z "${NLB_ARN}" || "${NLB_ARN}" == "None" ]]; then
  echo "--> Creating Internal Network Load Balancer (${NLB_NAME})..."
  NLB_ARN=$(aws elbv2 create-load-balancer \
    --region "${REGION}" \
    --name "${NLB_NAME}" \
    --type network \
    --scheme internal \
    --subnets "${SUBNET_ID}" \
    --security-groups "${SG_ID}" \
    --query "LoadBalancers[0].LoadBalancerArn" \
    --output text)
else
  echo "--> Reusing existing NLB: ${NLB_ARN}"
fi

# 3. Create (or reuse) Target Group (IP type -> port 80 on PRIVATE_IP)
TG_NAME="opusnexus-ip-tg"
TG_ARN=$(aws elbv2 describe-target-groups --region "${REGION}" --names "${TG_NAME}" --query "TargetGroups[0].TargetGroupArn" --output text 2>/dev/null || true)

if [[ -z "${TG_ARN}" || "${TG_ARN}" == "None" ]]; then
  echo "--> Creating Target Group (${TG_NAME} -> ${PRIVATE_IP}:80)..."
  TG_ARN=$(aws elbv2 create-target-group \
    --region "${REGION}" \
    --name "${TG_NAME}" \
    --protocol TCP \
    --port 80 \
    --target-type ip \
    --vpc-id "${VPC_ID}" \
    --health-check-protocol HTTP \
    --health-check-port "80" \
    --health-check-path "/login.html" \
    --query "TargetGroups[0].TargetGroupArn" \
    --output text)
else
  echo "--> Reusing existing Target Group: ${TG_ARN}"
fi

echo "--> Registering target ${PRIVATE_IP}:80..."
aws elbv2 register-targets \
  --region "${REGION}" \
  --target-group-arn "${TG_ARN}" \
  --targets "Id=${PRIVATE_IP},Port=80"

# 4. Create (or reuse) NLB Listener on TCP:80
LISTENER_ARN=$(aws elbv2 describe-listeners --region "${REGION}" --load-balancer-arn "${NLB_ARN}" --query "Listeners[0].ListenerArn" --output text 2>/dev/null || true)

if [[ -z "${LISTENER_ARN}" || "${LISTENER_ARN}" == "None" ]]; then
  echo "--> Creating NLB TCP:80 Listener..."
  LISTENER_ARN=$(aws elbv2 create-listener \
    --region "${REGION}" \
    --load-balancer-arn "${NLB_ARN}" \
    --protocol TCP \
    --port 80 \
    --default-actions "Type=forward,TargetGroupArn=${TG_ARN}" \
    --query "Listeners[0].ListenerArn" \
    --output text)
else
  echo "--> Reusing existing Listener: ${LISTENER_ARN}"
fi

echo "--> Waiting for NLB (${NLB_NAME}) to become active..."
aws elbv2 wait load-balancer-available --region "${REGION}" --load-balancer-arns "${NLB_ARN}"

# 5. Create (or reuse) API Gateway v2 VPC Link
VPCLINK_NAME="opusnexus-http-vpclink"
VPCLINK_ID=$(aws apigatewayv2 get-vpc-links --region "${REGION}" --query "Items[?Name=='${VPCLINK_NAME}'].VpcLinkId | [0]" --output text 2>/dev/null || true)

if [[ -z "${VPCLINK_ID}" || "${VPCLINK_ID}" == "None" ]]; then
  echo "--> Creating API Gateway VPC Link (${VPCLINK_NAME})... (takes ~2-3 minutes)"
  VPCLINK_ID=$(aws apigatewayv2 create-vpc-link \
    --region "${REGION}" \
    --name "${VPCLINK_NAME}" \
    --subnet-ids "${SUBNET_ID}" \
    --security-group-ids "${SG_ID}" \
    --query "VpcLinkId" \
    --output text)
else
  echo "--> Reusing existing VPC Link: ${VPCLINK_ID}"
fi

echo "--> Waiting for VPC Link (${VPCLINK_ID}) to become AVAILABLE..."
for i in {1..40}; do
  STATUS=$(aws apigatewayv2 get-vpc-link --region "${REGION}" --vpc-link-id "${VPCLINK_ID}" --query "VpcLinkStatus" --output text)
  echo "    [${i}/40] VPC Link status: ${STATUS}"
  if [[ "${STATUS}" == "AVAILABLE" ]]; then
    break
  elif [[ "${STATUS}" == "FAILED" ]]; then
    echo "ERROR: VPC Link creation failed." >&2
    exit 1
  fi
  sleep 10
done

# 6. Create (or reuse) API Gateway v2 HTTP API
API_NAME="opusnexus-ai-gateway"
API_ID=$(aws apigatewayv2 get-apis --region "${REGION}" --query "Items[?Name=='${API_NAME}'].ApiId | [0]" --output text 2>/dev/null || true)

if [[ -z "${API_ID}" || "${API_ID}" == "None" ]]; then
  echo "--> Creating API Gateway HTTP API (${API_NAME})..."
  API_ID=$(aws apigatewayv2 create-api \
    --region "${REGION}" \
    --name "${API_NAME}" \
    --protocol-type HTTP \
    --query "ApiId" \
    --output text)
else
  echo "--> Reusing existing HTTP API: ${API_ID}"
fi

# 7. Create Integration to NLB Listener via VPC Link
INTEGRATION_ID=$(aws apigatewayv2 get-integrations --region "${REGION}" --api-id "${API_ID}" --query "Items[0].IntegrationId" --output text 2>/dev/null || true)

if [[ -z "${INTEGRATION_ID}" || "${INTEGRATION_ID}" == "None" ]]; then
  echo "--> Creating VPC_LINK Integration..."
  INTEGRATION_ID=$(aws apigatewayv2 create-integration \
    --region "${REGION}" \
    --api-id "${API_ID}" \
    --integration-type HTTP_PROXY \
    --integration-method ANY \
    --connection-type VPC_LINK \
    --connection-id "${VPCLINK_ID}" \
    --integration-uri "${LISTENER_ARN}" \
    --payload-format-version "1.0" \
    --timeout-in-millis 30000 \
    --query "IntegrationId" \
    --output text)
else
  echo "--> Updating existing Integration (${INTEGRATION_ID})..."
  aws apigatewayv2 update-integration \
    --region "${REGION}" \
    --api-id "${API_ID}" \
    --integration-id "${INTEGRATION_ID}" \
    --connection-id "${VPCLINK_ID}" \
    --integration-uri "${LISTENER_ARN}" \
    --timeout-in-millis 30000 >/dev/null
fi

# 8. Create $default catch-all route and $default auto-deploy stage
ROUTE_ID=$(aws apigatewayv2 get-routes --region "${REGION}" --api-id "${API_ID}" --query "Items[?RouteKey=='\$default'].RouteId | [0]" --output text 2>/dev/null || true)
if [[ -z "${ROUTE_ID}" || "${ROUTE_ID}" == "None" ]]; then
  echo "--> Creating \$default catch-all route..."
  aws apigatewayv2 create-route \
    --region "${REGION}" \
    --api-id "${API_ID}" \
    --route-key '$default' \
    --target "integrations/${INTEGRATION_ID}" >/dev/null
fi

STAGE_NAME=$(aws apigatewayv2 get-stages --region "${REGION}" --api-id "${API_ID}" --query "Items[?StageName=='\$default'].StageName | [0]" --output text 2>/dev/null || true)
if [[ -z "${STAGE_NAME}" || "${STAGE_NAME}" == "None" ]]; then
  echo "--> Creating \$default auto-deploy stage..."
  aws apigatewayv2 create-stage \
    --region "${REGION}" \
    --api-id "${API_ID}" \
    --stage-name '$default' \
    --auto-deploy >/dev/null
fi

API_ENDPOINT=$(aws apigatewayv2 get-api --region "${REGION}" --api-id "${API_ID}" --query "ApiEndpoint" --output text)

echo "============================================================"
echo " OpusNexus AI AWS API Gateway is READY!"
echo " Live HTTPS URL (works on Windows & Mac):"
echo "   ${API_ENDPOINT}"
echo "============================================================"
