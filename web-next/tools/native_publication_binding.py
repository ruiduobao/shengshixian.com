"""Optional minimal publication metadata for native update version objects.

Included in the immutable version JSON (and therefore covered by its version
SHA) when the caller supplies owner-approved job/export/base inputs. Legacy
builds without these flags omit the field and remain backward compatible.
"""
import hashlib
import json
import re

PUBLICATION_SCHEMA = "ctamap.native-publication-binding.v1"
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class PublicationBindingError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _require_sha(value, name):
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise PublicationBindingError("publication_invalid", f"{name} 必须是 64 位小写 sha256")
    return value


def _canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def validate_publication_inputs(job_id, job_version, export_digest, base_root_version, base_active_version):
    if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
        raise PublicationBindingError("publication_invalid", "job_id 格式无效")
    if isinstance(job_version, bool) or not isinstance(job_version, int) or job_version < 1:
        raise PublicationBindingError("publication_invalid", "job_version 必须是正整数")
    return {
        "job_id": job_id,
        "job_version": job_version,
        "export_digest_sha256": _require_sha(export_digest, "export_digest_sha256"),
        "base_root_version": _require_sha(base_root_version, "base_root_version"),
        "base_active_version": _require_sha(base_active_version, "base_active_version"),
    }


def patch_collection_sha256(manifest_patches):
    if not isinstance(manifest_patches, list) or not manifest_patches:
        raise PublicationBindingError("publication_invalid", "patch collection 不能为空")
    items = []
    for item in manifest_patches:
        if not isinstance(item, dict):
            raise PublicationBindingError("publication_invalid", "patch collection 项无效")
        feature_id = item.get("featureId")
        patch_id = item.get("patchId")
        digest = item.get("sha256")
        if not isinstance(feature_id, str) or not feature_id:
            raise PublicationBindingError("publication_invalid", "patch featureId 无效")
        if not isinstance(patch_id, str) or not SHA_RE.fullmatch(patch_id):
            raise PublicationBindingError("publication_invalid", "patch patchId 无效")
        if not isinstance(digest, str) or not SHA_RE.fullmatch(digest):
            raise PublicationBindingError("publication_invalid", "patch sha256 无效")
        items.append({"featureId": feature_id, "patchId": patch_id, "sha256": digest})
    items.sort(key=lambda item: (item["featureId"], item["patchId"], item["sha256"]))
    return hashlib.sha256(_canonical_json(items).encode("utf-8")).hexdigest()


def build_publication_metadata(inputs, *, parent_version, scope_key, manifest_sha256, manifest_patches):
    if not isinstance(scope_key, str) or not re.fullmatch(r"^[0-9]{4}/(province|prefecture|county)$", scope_key):
        raise PublicationBindingError("publication_invalid", "scope_key 无效")
    if parent_version is not None and (not isinstance(parent_version, str) or not SHA_RE.fullmatch(parent_version)):
        raise PublicationBindingError("publication_invalid", "parent_version 无效")
    _require_sha(manifest_sha256, "manifest_sha256")
    return {
        "schema": PUBLICATION_SCHEMA,
        **inputs,
        "parent_version": parent_version,
        "scope_key": scope_key,
        "manifest_sha256": manifest_sha256,
        "patch_collection_sha256": patch_collection_sha256(manifest_patches),
    }
