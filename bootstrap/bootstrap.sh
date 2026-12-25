#!/usr/bin/env bash
# lei-commons day-zero bootstrap. Run ONCE, as the human owner, in Google Cloud Shell.
#
#   git clone https://github.com/lei-commons/system.git && cd system
#   ./bootstrap/bootstrap.sh --project <project-id> --billing XXXXXX-XXXXXX-XXXXXX [--create]
#     [--domain <site domain>] [--guardian-app-id <id> --guardian-installation-id <id>]
#
# What it does (and nothing else):
#   1. Optionally creates the project and links billing.
#   2. Enables the APIs Terraform needs to start.
#   3. Creates a versioned bucket for Terraform state.
#   4. Runs Terraform: service accounts, buckets, Workload Identity for the
#      lei-commons GitHub org, Firestore, Artifact Registry, secrets, budget.
#   5. Prints the GitHub org secrets and variables to set (and sets them if `gh` is logged in).
#
# The instance's own values are never in the public code: --domain (the site's domain) and the guardian
# GitHub App's IDs are taken from the running site when not given (the App's IDs also from GitHub, with gh).
# The system starts PAUSED. Nothing runs until you switch it to running.
# You remain owner of the project; no agent gets owner, IAM-admin or key rights.

set -euo pipefail

PROJECT=""
BILLING=""
CREATE=0
REGION="us-central1"
ORG="lei-commons"
CURRENCY="USD"
BUDGET="1500"
AUTO_APPROVE=0
BUDGET_PUBSUB=true
GATEWAY_IMAGE=""
BUDGET_GUARD=false
SITE=false
CYCLE=false
DOMAIN=""
GUARDIAN_APP_ID=""
GUARDIAN_INSTALLATION_ID=""

usage() {
  sed -n '2,23p' "$0"
  exit "${1:-0}"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECT="$2"; shift 2 ;;
    --billing) BILLING="$2"; shift 2 ;;
    --create) CREATE=1; shift ;;
    --region) REGION="$2"; shift 2 ;;
    --currency) CURRENCY="$2"; shift 2 ;;
    --budget) BUDGET="$2"; shift 2 ;;
    --no-budget-pubsub) BUDGET_PUBSUB=false; shift ;;
    --gateway-image) GATEWAY_IMAGE="$2"; shift 2 ;;
    --console) echo "note: --console is ignored: the owner console was retired on 2026-11-22 (the admin page took over)"; shift ;;
    --budget-guard) BUDGET_GUARD=true; shift ;;
    --site) SITE=true; shift ;;
    --cycle) CYCLE=true; shift ;;
    --domain) DOMAIN="$2"; shift 2 ;;
    --guardian-app-id) GUARDIAN_APP_ID="$2"; shift 2 ;;
    --guardian-installation-id) GUARDIAN_INSTALLATION_ID="$2"; shift 2 ;;
    --yes) AUTO_APPROVE=1; shift ;;
    -h|--help) usage 0 ;;
    *) echo "unknown option: $1" >&2; usage 1 ;;
  esac
done

[[ -n "$PROJECT" && -n "$BILLING" ]] || { echo "--project and --billing are required" >&2; usage 1; }
[[ -f infra/terraform/versions.tf ]] || { echo "run from the root of the system repo" >&2; exit 1; }

# Cloud Shell can ship a `terraform` stub that prints install instructions and
# exits 0, so every Terraform step would appear to pass while doing nothing.
if ! terraform version -json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["terraform_version"])' >/dev/null 2>&1; then
  echo "terraform is not installed (or is only a stub). Install it first: see docs/day-zero.md" >&2
  exit 1
fi

OWNER="$(gcloud config get-value account 2>/dev/null)"
[[ -n "$OWNER" ]] || { echo "not logged in to gcloud" >&2; exit 1; }

echo "Owner:   $OWNER"
echo "Project: $PROJECT (region $REGION)"
echo "Billing: $BILLING  budget: $BUDGET $CURRENCY/month"
echo

if [[ "$CREATE" == 1 ]]; then
  if gcloud projects describe "$PROJECT" >/dev/null 2>&1; then
    echo "Project $PROJECT already exists; using it."
  else
    echo "Creating project $PROJECT ..."
    gcloud projects create "$PROJECT" --name="lei-commons"
  fi
fi

echo "Linking billing account ..."
gcloud billing projects link "$PROJECT" --billing-account="$BILLING" >/dev/null
gcloud config set project "$PROJECT" >/dev/null

echo "Enabling bootstrap APIs ..."
gcloud services enable \
  cloudresourcemanager.googleapis.com \
  serviceusage.googleapis.com \
  cloudbilling.googleapis.com \
  billingbudgets.googleapis.com \
  iam.googleapis.com \
  storage.googleapis.com \
  --project="$PROJECT"

STATE_BUCKET="${PROJECT}-tfstate"
if ! gcloud storage buckets describe "gs://${STATE_BUCKET}" >/dev/null 2>&1; then
  echo "Creating Terraform state bucket gs://${STATE_BUCKET} ..."
  gcloud storage buckets create "gs://${STATE_BUCKET}" \
    --project="$PROJECT" --location="$REGION" \
    --uniform-bucket-level-access --public-access-prevention
  gcloud storage buckets update "gs://${STATE_BUCKET}" --versioning
fi

# Quota project for user-credential calls (billing budgets API).
gcloud auth application-default set-quota-project "$PROJECT" >/dev/null 2>&1 || true

ORG_ID=""
if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  ORG_ID="$(gh api "orgs/${ORG}" --jq .id 2>/dev/null || true)"
fi

# Services that exist must stay: leaving these options out must never remove them.
if [[ -z "$GATEWAY_IMAGE" ]]; then
  GATEWAY_IMAGE="$(gcloud run services describe conduct-gateway --project "$PROJECT" --region "$REGION" \
    --format='value(spec.template.spec.containers[0].image)' 2>/dev/null || true)"
fi
if [[ "$CYCLE" == false ]] && gcloud run jobs describe load-db --project "$PROJECT" --region "$REGION" >/dev/null 2>&1; then
  CYCLE=true
fi
if [[ "$SITE" == false ]] && gcloud run services describe lei-commons-site --project "$PROJECT" --region "$REGION" >/dev/null 2>&1; then
  SITE=true
fi
if [[ "$BUDGET_GUARD" == false ]] && gcloud run services describe budget-guard --project "$PROJECT" --region "$REGION" >/dev/null 2>&1; then
  BUDGET_GUARD=true
fi

# The instance's own values (never in the public code; Terraform variables site_domain, guardian_app_id and
# guardian_installation_id): from the options, else the running site's settings, else (the App's IDs) GitHub.
site_setting() { # NAME: the running site's setting of that name, or nothing
  gcloud run services describe lei-commons-site --project "$PROJECT" --region "$REGION" --format=json 2>/dev/null \
    | python3 -c 'import json, sys
try:
    env = json.load(sys.stdin)["spec"]["template"]["spec"]["containers"][0].get("env", [])
except Exception:
    env = []
print(next((e.get("value", "") for e in env if e.get("name") == sys.argv[1]), ""))' "$1" || true
}
[[ -n "$DOMAIN" ]] || DOMAIN="$(site_setting LC_SITE_DOMAIN)"
[[ -n "$GUARDIAN_APP_ID" ]] || GUARDIAN_APP_ID="$(site_setting LC_GUARDIAN_APP_ID)"
[[ -n "$GUARDIAN_INSTALLATION_ID" ]] || GUARDIAN_INSTALLATION_ID="$(site_setting LC_GUARDIAN_INSTALLATION_ID)"
if [[ -z "$GUARDIAN_APP_ID" || -z "$GUARDIAN_INSTALLATION_ID" ]] && command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  read -r FOUND_APP_ID FOUND_INSTALLATION_ID < <(gh api "orgs/${ORG}/installations" \
    --jq '.installations[] | select(.app_slug == "lei-commons-guardian") | "\(.app_id) \(.id)"' 2>/dev/null) || true
  [[ -n "$GUARDIAN_APP_ID" ]] || GUARDIAN_APP_ID="${FOUND_APP_ID:-}"
  [[ -n "$GUARDIAN_INSTALLATION_ID" ]] || GUARDIAN_INSTALLATION_ID="${FOUND_INSTALLATION_ID:-}"
fi
echo "Site domain: ${DOMAIN:-<not set>}"
if [[ -z "$GUARDIAN_APP_ID" || -z "$GUARDIAN_INSTALLATION_ID" ]]; then
  echo "note: the guardian App's IDs are unknown, so the admin page's Approvals stay off; rerun with"
  echo "      --guardian-app-id and --guardian-installation-id (the App's settings page on GitHub shows both)"
fi

cd infra/terraform
terraform init -input=false -backend-config="bucket=${STATE_BUCKET}"

TF_VARS=(
  -var "project_id=${PROJECT}"
  -var "region=${REGION}"
  -var "billing_account=${BILLING}"
  -var "owner_email=${OWNER}"
  -var "github_org=${ORG}"
  -var "github_org_id=${ORG_ID}"
  -var "monthly_budget_usd=${BUDGET}"
  -var "budget_currency=${CURRENCY}"
  -var "budget_pubsub_enabled=${BUDGET_PUBSUB}"
  -var "gateway_image=${GATEWAY_IMAGE}"
  -var "budget_guard_enabled=${BUDGET_GUARD}"
  -var "site_enabled=${SITE}"
  -var "cycle_enabled=${CYCLE}"
  -var "site_domain=${DOMAIN}"
  -var "guardian_app_id=${GUARDIAN_APP_ID}"
  -var "guardian_installation_id=${GUARDIAN_INSTALLATION_ID}"
)

terraform plan -input=false -out=day0.plan "${TF_VARS[@]}"
if [[ "$AUTO_APPROVE" != 1 ]]; then
  read -r -p "Apply this plan? [y/N] " ok
  [[ "$ok" == "y" || "$ok" == "Y" ]] || { echo "Stopped. Nothing applied."; exit 0; }
fi
terraform apply -input=false day0.plan
# Every change to the system is logged (owner, 2026-11-22): this apply goes into the decision log, with counts
# and resource types only. Recording never stops the bootstrap.
GCP_PROJECT_ID="$PROJECT" python3 ../../scripts/record_change.py terraform day0.plan || true

# The control state belongs to the owner: write it once, and never over an existing file.
# The budget field is in USD, so it is only set when the budget given here is USD too.
STATE_FILE="$(mktemp)"
if [[ "$CURRENCY" == "USD" ]]; then
  printf '{"state":"paused","paused_components":[],"monthly_budget_usd":%s,"updated_by":"bootstrap"}\n' "$BUDGET" > "$STATE_FILE"
else
  printf '{"state":"paused","paused_components":[],"updated_by":"bootstrap"}\n' > "$STATE_FILE"
fi
gcloud storage cp --no-clobber --content-type=application/json "$STATE_FILE" "gs://${PROJECT}-control/state.json"
rm -f "$STATE_FILE"

WIF="$(terraform output -raw workload_identity_provider)"
DEPLOYER="$(terraform output -json service_accounts | python3 -c 'import json,sys; print(json.load(sys.stdin)["deployer"])')"
PUBLISHER="$(terraform output -json service_accounts | python3 -c 'import json,sys; print(json.load(sys.stdin)["publisher"])')"
CONTROL_URI="$(terraform output -raw control_state_uri)"
GH_LOGIN="$(gh api user --jq .login 2>/dev/null || echo '<your-github-login>')"

# The instance's values are organisation SECRETS, not variables: the code repository's workflow logs are public,
# and GitHub hides secrets in logs but prints variables (docs repository, 04-designs/instance-separation.md).
# Private repositories on GitHub's free plan see neither; they keep their own repository-level copies.
declare -A SECRETS=(
  [GCP_PROJECT_ID]="$PROJECT"
  [GCP_REGION]="$REGION"
  [GCP_WIF_PROVIDER]="$WIF"
  [GCP_DEPLOYER_SA]="$DEPLOYER"
  [GCP_PUBLISHER_SA]="$PUBLISHER"
  [LC_CONTROL_STATE_URI]="$CONTROL_URI"
  [OWNER_LOGIN]="$GH_LOGIN"
)
# STATE_CHECK_ENFORCED: deploys stop unless they can read state.json (Terraform above has just let the deployer
# read it). A switch, not an instance value, so a variable.
declare -A VARS=(
  [STATE_CHECK_ENFORCED]="true"
)
# The control state (running or paused, paused components, the budget) is not a GitHub variable: it lives
# only in state.json above, and the owner changes it on the admin page (owner decision 2026-11-21).

echo
echo "GitHub organisation secrets for ${ORG} (shown here, in your own shell, only):"
for k in "${!SECRETS[@]}"; do printf '  %-22s %s\n' "$k" "${SECRETS[$k]}"; done
echo "GitHub organisation variables for ${ORG}:"
for k in "${!VARS[@]}"; do printf '  %-22s %s\n' "$k" "${VARS[$k]}"; done

if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
  read -r -p "Set these on github.com/${ORG} now with gh? [y/N] " ok
  if [[ "$ok" == "y" || "$ok" == "Y" ]]; then
    # A rerun never overwrites a secret or variable the owner has set.
    have_secrets="$(gh secret list --org "$ORG" --json name --jq '.[].name' 2>/dev/null || true)"
    for k in "${!SECRETS[@]}"; do
      if grep -qx "$k" <<<"$have_secrets"; then
        echo "  kept secret $k (already set)"
      else
        gh secret set "$k" --org "$ORG" --visibility all --body "${SECRETS[$k]}"
      fi
    done
    for k in "${!VARS[@]}"; do
      if gh variable get "$k" --org "$ORG" >/dev/null 2>&1; then
        echo "  kept $k (already set)"
      else
        gh variable set "$k" --org "$ORG" --visibility all --body "${VARS[$k]}"
      fi
    done
    echo "Done."
  fi
else
  echo "Set them at https://github.com/organizations/${ORG}/settings/secrets/actions (secrets) and .../variables/actions"
fi

echo
echo "Bootstrap complete. A first run leaves the system PAUSED; a rerun keeps the control state, secrets and variables as they were."
echo "After a first run: follow docs/day-zero.md, then set the state to running on the admin page when ready."
