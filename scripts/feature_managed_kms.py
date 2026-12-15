"""Bind a feature campaign to Honua's EC2 workload identity and selected KMS keys."""
import hashlib
import re

KEYRING = "GEOBENCH_AWS_KMS_KEYRING_ARN"
CONNECTION = "GEOBENCH_AWS_KMS_CONNECTION_ARN"
PREFIX = "Operations__SecretChannel__"
KEY_ARN = re.compile(
    r"arn:(aws(?:-[a-z0-9]+)*):kms:([a-z]{2}(?:-[a-z0-9]+)+-[0-9]+):([0-9]{12}):key/"
    r"(mrk-[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
)
IDENTITY_ENV = {
    # Keep the SDK's default chain off shared profile files in the container.
    "AWS_CONFIG_FILE": "/dev/null",
    "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
    "AWS_EC2_METADATA_V1_DISABLED": "true",
}


def kms_binding(env):
    arns = [env.get(key, "") for key in (KEYRING, CONNECTION)]
    matches = [KEY_ARN.fullmatch(arn) for arn in arns]
    if any(match is None or match[3] == "000000000000" for match in matches):
        raise ValueError(f"Export two production KMS key ARNs using {KEYRING} and {CONNECTION}")
    ring, source = matches
    if ring.group(1, 2) != source.group(1, 2):
        raise ValueError("Both KMS keys must use the same partition and region")
    if arns[0] == arns[1] or (ring[4].startswith("mrk-") and ring[4] == source[4]):
        raise ValueError("The key ring and saved connection require distinct KMS keys")
    return {"provider": "AwsKms", "identity": "ec2-instance-profile", "region": ring[2],
            "keyring_arn_sha256": hashlib.sha256(arns[0].encode()).hexdigest(),
            "connection_arn_sha256": hashlib.sha256(arns[1].encode()).hexdigest()}


def kms_compose_environment(binding):
    # Docker Compose resolves these on the SUT coordinator when provisioning.
    return {**IDENTITY_ENV, "AWS_REGION": binding["region"],
            PREFIX + "KeyRingProvider": "AwsKms",
            PREFIX + "AwsKmsKeyArn": "${" + KEYRING + ":?missing key ring ARN}",
            PREFIX + "AwsKmsConnectionKeyArn": "${" + CONNECTION + ":?missing connection key ARN}"}


def inspected_kms_binding(entries, expected):
    allowed = set(kms_compose_environment(expected)) | {"ASPNETCORE_ENVIRONMENT", "DOTNET_ENVIRONMENT"}
    env = {}
    for entry in entries:
        key, _, value = entry.partition("=")
        upper = key.upper().replace(":", "__")
        if upper.startswith(("AWS_", PREFIX.upper())) or upper in {
                "ASPNETCORE_ENVIRONMENT", "DOTNET_ENVIRONMENT", "GEOBENCH_OPERATION_KEYRING_SECRET"}:
            if key not in allowed or key in env:
                raise ValueError("Unexpected or duplicate credential/provider setting in Honua")
            env[key] = value
    inspected = kms_binding({KEYRING: env.get(PREFIX + "AwsKmsKeyArn", ""),
                             CONNECTION: env.get(PREFIX + "AwsKmsConnectionKeyArn", "")})
    fixed = {**IDENTITY_ENV, "AWS_REGION": expected["region"], PREFIX + "KeyRingProvider": "AwsKms",
             "ASPNETCORE_ENVIRONMENT": "Production"}
    if (inspected != expected or any(env.get(key) != value for key, value in fixed.items())
            or env.get("DOTNET_ENVIRONMENT", "Production") != "Production"):
        raise ValueError("Inspected Honua managed KMS configuration differs from the prepared campaign")
    return inspected


def managed_source_sql(tables):
    if not tables or any(not re.fullmatch(r"[a-z][a-z0-9_]*", table) for table in tables):
        raise ValueError("Expected corpus table names for the saved connection proof")
    table_names = ", ".join(f"('{table}')" for table in tables)
    return f"""
WITH corpus(name) AS (VALUES {table_names})
SELECT json_build_object('managed_source_binding', count(*) = (SELECT count(*) FROM corpus))
FROM corpus t
WHERE EXISTS (
    SELECT 1 FROM honua.metadata_v2_current c
    JOIN honua.metadata_v2_publications_idx p USING (environment, revision)
    JOIN honua.metadata_v2_resources_idx r USING (environment, revision, resource_id)
    JOIN honua.metadata_v2_storage_bindings_idx b USING (environment, revision, resource_id)
    JOIN honua.data_connections d ON CAST(d.connection_id AS text) = b.connection_id
    WHERE b.storage_binding_id = COALESCE(p.storage_binding_id, r.primary_storage_binding_id)
      AND b.locator IN (t.name, 'public.' || t.name)
      AND d.host = 'postgis-honua' AND d.database_name = 'geobench'
      AND d.is_active AND d.secret_ref IS NULL AND d.encryption_key_version = 2
      AND length(d.connection_string_encrypted) > 0
)
"""


def require_managed_source(receipt):
    if not isinstance(receipt, dict) or set(receipt) != {"managed_source_binding"} or receipt["managed_source_binding"] is not True:
        raise ValueError("A published corpus table lacks an active KMS-encrypted saved connection")
