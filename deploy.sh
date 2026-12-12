#!/usr/bin/env bash
# Builds and deploys everything: API + ledger + sign-in client (template.yaml), then the web dashboard.
# Usage: ./deploy.sh
# Custom domain (once): CERTIFICATE_ARN=<issued lyrpay.com cert> ./deploy.sh, then point lyrpay.com at CloudFront
# Cards (once Stripe Issuing is on): STRIPE_PUBLISHABLE_KEY=pk_live_... CARD_TERMS_URL=https://... ./deploy.sh
set -euo pipefail
cd "$(dirname "$0")"

STACK=${STACK_NAME:-lyrpay}
REGION=${AWS_REGION:-us-east-1}
# Account-specific values come from the stacks Lyrpay shares, in whichever AWS account this deploys to: the Lyr
# account pool (Lyrtrip repo, stack lyrtrip-cognito) and the Lyrcloud pool (Lyrcloud repo, lyrcloud-account-api).
stack_value() {  # stack_value <stack> <Outputs|Parameters> <key>
  local kind=$2 key=OutputKey value=OutputValue
  [ "$kind" = Parameters ] && key=ParameterKey value=ParameterValue
  local v
  v=$(aws cloudformation describe-stacks --stack-name "$1" --region "$REGION" \
    --query "Stacks[0].$kind[?$key=='$3'].$value | [0]" --output text 2>/dev/null || true)
  [ "$v" = "None" ] && v=""
  echo "$v"
}
LYR_POOL_ID=${LYR_POOL_ID:-$(stack_value lyrtrip-cognito Outputs UserPoolId)}
LYRCLOUD_POOL_ID=${LYRCLOUD_POOL_ID:-$(stack_value lyrcloud-account-api Parameters UserPoolId)}
# Hosted UI of the Lyr account pool shared with Lyrtrip
COGNITO_DOMAIN=${COGNITO_DOMAIN:-$(stack_value lyrtrip-cognito Outputs HostedUiDomain)}
COGNITO_DOMAIN=${COGNITO_DOMAIN:-lyrtrip-auth.auth.us-east-1.amazoncognito.com}

output() {
  aws cloudformation describe-stacks --stack-name "$STACK" --region "$REGION" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text 2>/dev/null || true
}

previous() {
  local value
  value=$(aws cloudformation describe-stacks --stack-name "$STACK" --region "$REGION" \
    --query "Stacks[0].Parameters[?ParameterKey=='$1'].ParameterValue" --output text 2>/dev/null || true)
  [ "$value" = "None" ] && value=""
  echo "$value"
}

# Settings given once are kept across plain redeploys: the custom domain's certificate and the card settings
CERTIFICATE_ARN=${CERTIFICATE_ARN:-$(previous CertificateArn)}
STRIPE_PUBLISHABLE_KEY=${STRIPE_PUBLISHABLE_KEY:-$(previous StripePublishableKey)}
CARD_TERMS_URL=${CARD_TERMS_URL:-$(previous CardTermsUrl)}
KEPT=()
# Lyrbot's Gemini key is the one shared by the Lyr sites unless GEMINI_SECRET_NAME says otherwise
KEPT+=("GeminiSecretName=${GEMINI_SECRET_NAME:-lyrsoft/gemini}")
[ -n "$CERTIFICATE_ARN" ] && KEPT+=("CertificateArn=$CERTIFICATE_ARN")
[ -n "$LYR_POOL_ID" ] && KEPT+=("UserPoolId=$LYR_POOL_ID")
[ -n "$LYRCLOUD_POOL_ID" ] && KEPT+=("LyrcloudUserPoolId=$LYRCLOUD_POOL_ID")
# Lyrtrip's API (mobile sign-in codes): LYRTRIP_API_URL changes it, otherwise the stack keeps its value
PHONE_AUTH_URL=${LYRTRIP_API_URL:-$(previous PhoneAuthUrl)}
[ -n "$PHONE_AUTH_URL" ] && KEPT+=("PhoneAuthUrl=$PHONE_AUTH_URL")
[ -n "$STRIPE_PUBLISHABLE_KEY" ] && KEPT+=("StripePublishableKey=$STRIPE_PUBLISHABLE_KEY")
[ -n "$CARD_TERMS_URL" ] && KEPT+=("CardTermsUrl=$CARD_TERMS_URL")

deploy_stack() {  # deploy_stack <primary origin> [EnforceOriginHeader, default true]
  sam deploy --stack-name "$STACK" --region "$REGION" --resolve-s3 --capabilities CAPABILITY_IAM \
    --no-confirm-changeset --no-fail-on-empty-changeset \
    --parameter-overrides "PrimaryOrigin=$1" "EnforceOriginHeader=${2:-true}" "${KEPT[@]}"
}

echo "Building API..."
sam build --template-file template.yaml

ORIGIN=${PRIMARY_ORIGIN:-$(output SiteUrl)}
# The API refuses requests without CloudFront's origin header. The first time, CloudFront is given the header
# before the API asks for it: CloudFormation finishes a CloudFront update only once it has reached every edge, so
# when the second deploy turns the check on, every request already carries it
if [ "$(previous EnforceOriginHeader)" != "true" ]; then
  echo "Giving CloudFront the origin header before the API requires it..."
  deploy_stack "${ORIGIN:-https://app.lyrpay.com}" false
  ORIGIN=${PRIMARY_ORIGIN:-$(output SiteUrl)}
fi
deploy_stack "${ORIGIN:-https://app.lyrpay.com}"

# First deploy: the CloudFront domain only exists now, so sign-in callbacks and payment redirects are pointed at it
SITE_URL=$(output SiteUrl)
if [ -z "${PRIMARY_ORIGIN:-}" ] && [ "$ORIGIN" != "$SITE_URL" ]; then
  deploy_stack "$SITE_URL"
fi

echo "Building web dashboard..."
(
  cd frontend
  npm ci
  VITE_COGNITO_REGION="$REGION" \
  VITE_COGNITO_CLIENT_ID="$(output UserPoolClientId)" \
  VITE_COGNITO_DOMAIN="$COGNITO_DOMAIN" \
    npm run build
)

BUCKET=$(output SiteBucketName)
aws s3 sync frontend/dist/assets "s3://$BUCKET/assets" --cache-control "public,max-age=31536000,immutable"
# downloads/ holds the Android APK (mobile/publish-apk.sh), which isn't part of the site build
aws s3 sync frontend/dist "s3://$BUCKET" --delete --exclude "assets/*" --exclude "downloads/*" --cache-control "no-cache"
aws cloudfront create-invalidation --distribution-id "$(output DistributionId)" --paths "/*" >/dev/null

echo "Lyrpay is live at $SITE_URL"
