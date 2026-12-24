#!/usr/bin/env bash
# LocalStack runs this once its KMS API is ready. The key ring and the saved
# connections need distinct keys, whose ARNs docker-compose.test-kms.yml names.
set -euo pipefail

for key_id in "$KEYRING_KEY_ID" "$CONNECTION_KEY_ID"; do
  awslocal kms create-key --tags "TagKey=_custom_id_,TagValue=${key_id}" --output text --query KeyMetadata.Arn
done
touch /tmp/test-kms-keys-created
