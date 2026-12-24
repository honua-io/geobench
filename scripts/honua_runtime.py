"""Record Honua image and process evidence without command lines or raw mappings."""

import base64
import re

from feature_runtime import read_process_file


def require_audit_chain_key(entries):
    """Check the runner's disposable 32-byte key without recording its value."""
    values = [entry.partition("=")[2] for entry in entries
              if entry.partition("=")[0].lower().replace("__", ":") == "auditlog:chainverification:key"]
    try:
        if len(values) == 1 and len(base64.b64decode(values[0], validate=True)) == 32:
            return
    except ValueError:
        pass
    raise ValueError("Missing or invalid Honua audit chain key")


def oci_labels(image, *, honua=False):
    labels = image["Config"].get("Labels") or {}
    return {key: value for key, value in labels.items()
            if key.startswith("org.opencontainers.image.")
            or (honua and key in ("honua.runtime.compilation", "honua.store.profile"))}


def coreclr_mapped(container, helper_image, labels):
    maps = read_process_file(container, "/proc/1/maps", helper_image)
    # An unreadable or empty map must never count as evidence of Native AOT.
    if not re.search(r"^[0-9a-f]+-[0-9a-f]+ [r-][w-]x[ps] ", maps, re.MULTILINE):
        raise ValueError("Missing executable mappings for Honua PID 1")
    mapped = "libcoreclr" in maps or "libclrjit" in maps
    if labels.get("honua.runtime.compilation") == "native-aot" and mapped:
        raise ValueError("Honua runtime contradicts its Native AOT image label")
    return mapped
