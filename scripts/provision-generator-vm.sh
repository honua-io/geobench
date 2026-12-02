#!/usr/bin/env bash
# GeoBench: Provision or tear down a dedicated same-VPC load-generator VM for
# `--mode comparison` calibration without same-host contention.
#
# All cloud parameters are supplied via CLI flags or environment variables; no
# account IDs, secrets, or infrastructure identifiers are hardcoded.
set -euo pipefail

INSTANCE_TYPE="${GEOBENCH_GENERATOR_INSTANCE_TYPE:-c7i.2xlarge}"
SUBNET_ID="${GEOBENCH_VPC_SUBNET_ID:-}"
SECURITY_GROUP_ID="${GEOBENCH_VPC_SECURITY_GROUP_ID:-}"
KEY_NAME="${GEOBENCH_SSH_KEY_NAME:-}"
AMI_ID="${GEOBENCH_GENERATOR_AMI_ID:-}"
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"
K6_IMAGE="${K6_IMAGE:-grafana/k6:0.54.0}"
INSTANCE_NAME="${GEOBENCH_GENERATOR_NAME:-geobench-load-generator}"
SSH_USER="${GEOBENCH_GENERATOR_SSH_USER:-ubuntu}"
DRY_RUN=0
TEARDOWN_ID=""

usage() {
  cat <<'EOF'
Usage:
  scripts/provision-generator-vm.sh [options]
  scripts/provision-generator-vm.sh --teardown <instance-id> [--region <region>]

Options:
  --subnet-id <id>          Private VPC subnet ID (env: GEOBENCH_VPC_SUBNET_ID)
  --security-group-id <id>  VPC security group ID allowing SSH + SUT port (env: GEOBENCH_VPC_SECURITY_GROUP_ID)
  --key-name <name>         SSH key pair name (env: GEOBENCH_SSH_KEY_NAME)
  --ami-id <id>             Ubuntu 24.04 AMI ID in target region (env: GEOBENCH_GENERATOR_AMI_ID)
  --instance-type <type>    Compute instance type (default: c7i.2xlarge)
  --region <region>         AWS region (env: AWS_REGION / AWS_DEFAULT_REGION)
  --k6-image <ref>          Pinned k6 image digest to pre-pull via cloud-init
  --name <tag>              Name tag for the generator VM (default: geobench-load-generator)
  --ssh-user <user>         SSH user for output instructions (default: ubuntu)
  --dry-run                 Print the cloud-init script and aws ec2 command without executing
  --teardown <instance-id>  Terminate a previously provisioned generator VM
  -h, --help                Show this help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --subnet-id) SUBNET_ID="$2"; shift 2 ;;
    --security-group-id) SECURITY_GROUP_ID="$2"; shift 2 ;;
    --key-name) KEY_NAME="$2"; shift 2 ;;
    --ami-id) AMI_ID="$2"; shift 2 ;;
    --instance-type) INSTANCE_TYPE="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    --k6-image) K6_IMAGE="$2"; shift 2 ;;
    --name) INSTANCE_NAME="$2"; shift 2 ;;
    --ssh-user) SSH_USER="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --teardown) TEARDOWN_ID="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "ERROR: unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

REGION_ARGS=()
if [ -n "${REGION}" ]; then
  REGION_ARGS=(--region "${REGION}")
fi

if [ -n "${TEARDOWN_ID}" ]; then
  if [ "${DRY_RUN}" = "1" ]; then
    echo "DRY-RUN: aws ec2 terminate-instances ${REGION_ARGS[*]:-} --instance-ids ${TEARDOWN_ID}"
    exit 0
  fi
  command -v aws >/dev/null 2>&1 || { echo "ERROR: aws CLI is required" >&2; exit 1; }
  aws ec2 terminate-instances "${REGION_ARGS[@]}" --instance-ids "${TEARDOWN_ID}" >/dev/null
  echo "Terminated generator VM: ${TEARDOWN_ID}"
  exit 0
fi

missing=()
[ -n "${SUBNET_ID}" ] || missing+=("--subnet-id / GEOBENCH_VPC_SUBNET_ID")
[ -n "${SECURITY_GROUP_ID}" ] || missing+=("--security-group-id / GEOBENCH_VPC_SECURITY_GROUP_ID")
[ -n "${KEY_NAME}" ] || missing+=("--key-name / GEOBENCH_SSH_KEY_NAME")
[ -n "${AMI_ID}" ] || missing+=("--ami-id / GEOBENCH_GENERATOR_AMI_ID")
if [ ${#missing[@]} -gt 0 ]; then
  echo "ERROR: missing required parameters: ${missing[*]}" >&2
  usage >&2
  exit 2
fi

TMP_USERDATA="$(mktemp)"
trap 'rm -f "${TMP_USERDATA}"' EXIT

cat > "${TMP_USERDATA}" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
# Disable unattended upgrades and swap for deterministic load generation.
systemctl disable --now apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service || true
swapoff -a || true
apt-get update -y
apt-get install -y docker.io python3 ca-certificates
systemctl enable --now docker
usermod -aG docker "${SSH_USER}" || true
docker pull "${K6_IMAGE}"
touch /var/lib/cloud/geobench-generator-ready
EOF

if [ "${DRY_RUN}" = "1" ]; then
  echo "=== Cloud-init user-data ==="
  cat "${TMP_USERDATA}"
  echo "=== AWS EC2 command ==="
  echo "aws ec2 run-instances ${REGION_ARGS[*]:-} --image-id ${AMI_ID} --instance-type ${INSTANCE_TYPE} --subnet-id ${SUBNET_ID} --security-group-ids ${SECURITY_GROUP_ID} --key-name ${KEY_NAME} --no-associate-public-ip-address --tag-specifications ResourceType=instance,Tags=[{Key=Name,Value=${INSTANCE_NAME}},{Key=Purpose,Value=geobench-isolated-generator}]"
  exit 0
fi

command -v aws >/dev/null 2>&1 || { echo "ERROR: aws CLI is required" >&2; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "ERROR: jq is required" >&2; exit 1; }

INSTANCE_ID="$(aws ec2 run-instances \
  "${REGION_ARGS[@]}" \
  --image-id "${AMI_ID}" \
  --instance-type "${INSTANCE_TYPE}" \
  --subnet-id "${SUBNET_ID}" \
  --security-group-ids "${SECURITY_GROUP_ID}" \
  --key-name "${KEY_NAME}" \
  --no-associate-public-ip-address \
  --user-data "file://${TMP_USERDATA}" \
  --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=${INSTANCE_NAME}},{Key=Purpose,Value=geobench-isolated-generator}]" \
  --query 'Instances[0].InstanceId' \
  --output text)"

echo "Provisioned instance: ${INSTANCE_ID}; waiting for running state..."
aws ec2 wait instance-running "${REGION_ARGS[@]}" --instance-ids "${INSTANCE_ID}"

PRIVATE_IP="$(aws ec2 describe-instances \
  "${REGION_ARGS[@]}" \
  --instance-ids "${INSTANCE_ID}" \
  --query 'Reservations[0].Instances[0].PrivateIpAddress' \
  --output text)"

cat <<EOF
=== Isolated Load-Generator VM Ready ===
  Instance ID:    ${INSTANCE_ID}
  Private IP:     ${PRIVATE_IP}
  Generator Host: ${SSH_USER}@${PRIVATE_IP}
  Pre-pulled k6:  ${K6_IMAGE}

Wait until /var/lib/cloud/geobench-generator-ready exists on ${SSH_USER}@${PRIVATE_IP}, then run:
  python3 scripts/run-isolated-generator.py \\
    --campaign results/<prepared-campaign> \\
    --generator-host ${SSH_USER}@${PRIVATE_IP} \\
    --sut-host <this-sut-private-vpc-ip> \\
    --observer-report results/<prepared-campaign>/observer-<id>-report.json

Teardown when finished:
  scripts/provision-generator-vm.sh --teardown ${INSTANCE_ID}
EOF
