#!/bin/bash
#
# Runs the docker-compose-with-security.yml example with
# crypto keys configured via environment variables
#
# Usage:
#
# $ ./run-example-with-security.sh
#

set -euo pipefail

if [ ! -f "docker-compose-with-security.yml" ]; then
  echo "did not find compose file - run this script from the 'docker/' directory under opal root!"
  exit
fi

echo "------------------------------------------------------------------"
echo "This script will run the docker-compose-with-security.yml example"
echo "configuration, and demonstrates how to correctly generate crypto"
echo "keys and run OPAL in *secure mode*."
echo "------------------------------------------------------------------"

echo "generating opal crypto keys..."
export OPAL_AUTH_PRIVATE_KEY_PASSPHRASE="123456"
ssh-keygen -q -t rsa -b 4096 -m pem -f opal_crypto_key -N "$OPAL_AUTH_PRIVATE_KEY_PASSPHRASE"

echo "saving crypto keys to env vars and removing temp key files..."
OPAL_AUTH_PUBLIC_KEY=$(cat opal_crypto_key.pub)
export OPAL_AUTH_PUBLIC_KEY
OPAL_AUTH_PRIVATE_KEY=$(cat opal_crypto_key | tr '\n' '_')
export OPAL_AUTH_PRIVATE_KEY
rm opal_crypto_key.pub opal_crypto_key

echo "generating master token..."
OPAL_AUTH_MASTER_TOKEN=$(openssl rand -hex 16)
export OPAL_AUTH_MASTER_TOKEN

echo "generating webhook secret (a server with keys does not start without one)..."
OPAL_POLICY_REPO_WEBHOOK_SECRET=$(openssl rand -hex 32)
export OPAL_POLICY_REPO_WEBHOOK_SECRET

if ! command -v opal-server &>/dev/null; then
  echo "opal-server cli was not found, run: 'pip install opal-server'"
  exit
fi

if ! command -v opal-client &>/dev/null; then
  echo "opal-client cli was not found, run: 'pip install opal-client'"
  exit
fi

echo "running OPAL server so we can sign on JWT tokens..."
OPAL_AUTH_JWT_AUDIENCE=https://api.opal.ac/v1/ OPAL_AUTH_JWT_ISSUER=https://opal.ac/ OPAL_REPO_WATCHER_ENABLED=0 opal-server run &

sleep 2

echo "obtaining client JWT token..."
OPAL_CLIENT_TOKEN=$(OPAL_MASTER_TOKEN=$OPAL_AUTH_MASTER_TOKEN opal-client obtain-token --type client)
export OPAL_CLIENT_TOKEN

echo "killing opal server..."
if pgrep -f opal >/dev/null; then
  pgrep -f opal | xargs kill
fi

sleep 5

echo "Saving your config to .env file..."
rm -f .env && (umask 077 && : >.env)
{
  echo "OPAL_AUTH_PUBLIC_KEY=\"$OPAL_AUTH_PUBLIC_KEY\""
  echo "OPAL_AUTH_PRIVATE_KEY=\"$OPAL_AUTH_PRIVATE_KEY\""
  echo "OPAL_AUTH_MASTER_TOKEN=\"$OPAL_AUTH_MASTER_TOKEN\""
  echo "OPAL_CLIENT_TOKEN=\"$OPAL_CLIENT_TOKEN\""
  echo "OPAL_AUTH_PRIVATE_KEY_PASSPHRASE=\"$OPAL_AUTH_PRIVATE_KEY_PASSPHRASE\""
  echo "OPAL_POLICY_REPO_WEBHOOK_SECRET=\"$OPAL_POLICY_REPO_WEBHOOK_SECRET\""
} >>.env

echo "--------"
echo "ready to run..."
echo "--------"

docker compose -f docker-compose-with-security.yml --env-file .env up --force-recreate
