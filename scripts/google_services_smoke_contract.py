"""Private test-contract adapter; invokes existing config/release owners only.

This file does not install a runtime provider or change an Android instance.
Live smoke scripts still install their disposable probe and exercise lifecycle.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import importlib
from pathlib import Path
import re
import sys

OWNER_PINS = {
    "src/xenoid/config.py": "875f68f7bc8a5f1a6b0c41c85dd88d2f9a12fe59aa32fd538f18a7303bd19137",
    "src/xenoid/google_services.py": "e9f1e8492024c990b8d690c162bcb508a2d4ad1096fa30a8a78c58350e61eaa6",
    "src/xenoid/backend.py": "d6d4b73cfc6fe7d010a20392ed8e6dd527470c05b33f3971e4aef5acf225bf89",
    "src/xenoid/cli.py": "28cf8e0d1fff7e25578da06188e95a29920700c2655292801b65434b6c766efb",
}
PROBE_SCHEMA = "dev.xenoid.google-services-probe/v2"
GOOGLE_CERT = "f0fd6c5b410f25cb25c3b53346c8972fae30f8ee7411df910480ad6b2d60db83"
MICROG_CERT = "9bd06727e62796c0130eb6dab39b73157451582cbd138e86c468acc395d14165"
SHA256 = re.compile(r"^[0-9a-f]{64}$")
LIVE_CHECKS = frozenset({"components", "productPolicy", "signaturePolicy",
    "accountAuthenticator", "boundBroker", "fcmRegistrar", "fusedProvider",
    "playStoreLauncher", "processStability"})


class ContractFailure(Exception):
    pass


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def owner_modules(root):
    root = Path(root).resolve()
    for relative, expected in OWNER_PINS.items():
        path = root / relative
        if path.is_symlink() or not path.is_file() or file_sha256(path) != expected:
            raise ContractFailure("google_test_owner_source_mismatch")
    sys.path.insert(0, str(root / "src"))
    config = importlib.import_module("xenoid.config")
    google = importlib.import_module("xenoid.google_services")
    for module, relative in ((config, "config.py"), (google, "google_services.py")):
        if Path(module.__file__).resolve() != root / "src/xenoid" / relative:
            raise ContractFailure("google_test_owner_import_mismatch")
    return config, google


def live_image_identity_matches(identity):
    # Original backend live-image is an exact current-image fallback, not an
    # arbitrary alternative to the original input and rootfs identity checks.
    image = identity.get("desiredImageSha256")
    desired = identity.get("desiredInputSha256")
    boot = identity.get("desiredBootInputSha256")
    return (isinstance(image, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", image) is not None
        and identity.get("containerImageSha256") == image
        and identity.get("rootfsSourceImageSha256") == image
        and isinstance(desired, str) and SHA256.fullmatch(desired) is not None
        and identity.get("containerInputSha256") == desired
        and isinstance(boot, str) and SHA256.fullmatch(boot) is not None
        and identity.get("containerBootInputSha256") == boot)


@dataclass(frozen=True)
class SelectedContract:
    root: Path
    google: object
    spec: object

    @property
    def release(self):
        return self.spec.release

    @property
    def product(self):
        return self.spec.android["targetProduct"]

    def validate_product(self, value):
        if not isinstance(value, str) or value.strip() != self.product:
            raise ContractFailure("google_runtime_product_mismatch")

    def validate_status(self, value):
        if not isinstance(value, dict):
            raise ContractFailure("google_status_invalid")
        if (value.get("schema") != "dev.xenoid.google-services-status/v2"
                or value.get("ok") is not True or value.get("ready") is not True
                or value.get("provider") != "microg" or value.get("release") != self.release
                or value.get("implementation") != "microg"
                or value.get("signatureModel") != "restricted-spoofing"
                or value.get("storeImplementation") != "google-play"):
            raise ContractFailure("google_runtime_not_ready")
        if (value.get("specSha256") != self.spec.fingerprint
                or value.get("dataCompatibilitySha256") != self.spec.data_compatibility_fingerprint):
            raise ContractFailure("google_spec_mismatch")
        binding = value.get("binding")
        identity = value.get("runtimeIdentity")
        components = value.get("effectiveComponents")
        live = value.get("live")
        if (not isinstance(binding, dict) or binding.get("state") != "committed"
                or not self.google.binding_matches(binding, self.spec)
                or not isinstance(identity, dict)
                or not isinstance(components, dict)
                or set(components) != {"gmsCore", "gsfProxy", "playStoreSeed"}
                or not isinstance(live, dict) or live.get("ok") is not True):
            raise ContractFailure("google_status_contract_mismatch")
        checks = live.get("checks")
        if (not isinstance(checks, dict) or set(checks) != LIVE_CHECKS
                or any(not isinstance(c, dict) or c.get("ok") is not True for c in checks.values())):
            raise ContractFailure("google_live_checks_failed")
        desired = identity.get("desiredInputSha256")
        match = identity.get("imageMatch")
        container = identity.get("containerInputSha256")
        if (not isinstance(desired, str) or SHA256.fullmatch(desired) is None
                or match not in {"exact", "daemon-only", "live-image"}
                or match == "live-image" and not live_image_identity_matches(identity)
                or match == "daemon-only" and container != desired
                or match == "exact" and container not in {None, desired}
                or identity.get("rootfsBootInputMatches") is not True
                or identity.get("labelsMatch") is not True
                or identity.get("commandMatch") is not True):
            raise ContractFailure("runtime_identity_mismatch")
        return value

    def validate_store_probe(self, record, status):
        # The original production owner has independently verified the effective
        # APK and Android's UPDATED_SYSTEM_APP lineage against this factory spec.
        self.validate_status(status)
        factory = self.spec.component("playStoreSeed")
        factory_history = list(factory["signingCertificateHistorySha256"])
        if factory.get("package") != "com.android.vending" or factory_history != [GOOGLE_CERT]:
            raise ContractFailure("store_factory_contract_mismatch")
        effective = status["effectiveComponents"]["playStoreSeed"]
        current = effective.get("signerSha256")
        version = effective.get("versionCode")
        path = effective.get("codePath")
        updated = effective.get("updatedSystemApp")
        if (effective.get("package") != factory["package"]
                or any(effective.get(key) is not True for key in ("enabled", "system", "privileged"))
                or not isinstance(current, str) or SHA256.fullmatch(current) is None
                or type(version) is not int or version < int(factory["versionCode"])
                or type(updated) is not bool or not isinstance(path, str)
                or (path == factory["runtimePath"] and (updated or current != factory_history[0]))
                or (path != factory["runtimePath"] and (not updated or not path.startswith("/data/app/")))):
            raise ContractFailure("store_effective_component_mismatch")
        history = record.get("signingInfoSha256")
        if (not isinstance(history, list) or not history
                or any(not isinstance(item, str) or SHA256.fullmatch(item) is None for item in history)
                or history != sorted(set(history))
                or any(item not in history for item in (*factory_history, current))
                or (not updated and history != factory_history)
                or record.get("legacySignersSha256") != factory_history
                or record.get("currentApkContentsSignersSha256") != [current]
                or record.get("hasMultipleSigners") is not False
                or type(record.get("apkContentsSignerCount")) is not int
                or record.get("apkContentsSignerCount") != 1
                or record.get("updatedSystemApp") is not updated
                or record.get("codePath") != path
                or type(record.get("versionCode")) is not int
                or record.get("versionCode") != version
                or any(record.get(key) is not True for key in
                       ("enabled", "system", "versionMatches", "signerMatches", "ok"))):
            raise ContractFailure("probe_store_lineage_mismatch")

    def imported_gmscore(self):
        # Owner validates release-specific manifest, dependency and pinned assets.
        self.google.quick_validate_assets(self.root, self.spec)
        path = self.google.asset_paths(self.root, self.spec)["gmsCore"]
        verify_component_file(path, self.spec.component("gmsCore"))
        return path


def verify_component_file(path, component):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ContractFailure("gmscore_asset_unavailable")
    if path.stat().st_size != component["size"] or file_sha256(path) != component["sha256"]:
        raise ContractFailure("gmscore_asset_digest_mismatch")


def select_contract(root, instance):
    root = Path(root).resolve()
    config, google = owner_modules(root)
    # The existing owner validates config, lease and explicit cold-profile target.
    try:
        context, cfg, _lease = config.resolve_instance(
            instance, project_root=root, migrate_legacy=False)
        spec = google.resolve_google_runtime_spec(
            context, cfg, "google-runtime-smoke", require_assets=False)
    except (google.GoogleServicesError, ValueError, RuntimeError) as error:
        raise ContractFailure(getattr(error, "code", "google_test_config_invalid")) from error
    if spec is None or spec.provider != google.PROVIDER_MICROG:
        raise ContractFailure("google_runtime_not_configured")
    return SelectedContract(root, google, spec)


def validate_probe(value, *, selected, status):
    packages = value.get("packages")
    negative = value.get("negativeSignature")
    capabilities = value.get("capabilities")
    if (
        value.get("schema") != PROBE_SCHEMA
        or value.get("ok") is not True
        or value.get("provider") != "microg"
        or not isinstance(packages, dict)
        or not isinstance(negative, dict)
        or negative.get("unlistedPackageNotSpoofed") is not True
        or not isinstance(capabilities, dict)
    ):
        raise ContractFailure("probe_contract_mismatch")
    expected = {
        "com.google.android.gms": (250932030, "0.3.15.250932", GOOGLE_CERT, True),
        "com.google.android.gsf": (8, "v0.1.0", MICROG_CERT, True),
        "com.android.vending": (83041710, None, GOOGLE_CERT, False),
    }
    for package, (minimum, version_name, signer, exact) in expected.items():
        record = packages.get(package)
        if not isinstance(record, dict) or record.get("ok") is not True:
            raise ContractFailure("probe_component_mismatch")
        version_code = record.get("versionCode")
        if not isinstance(version_code, int) or isinstance(version_code, bool):
            raise ContractFailure("probe_component_mismatch")
        if (exact and version_code != minimum) or (not exact and version_code < minimum):
            raise ContractFailure("probe_component_mismatch")
        if version_name is not None and record.get("versionName") != version_name:
            raise ContractFailure("probe_component_mismatch")
        if package == "com.android.vending":
            selected.validate_store_probe(record, status)
        else:
            if record.get("legacySignersSha256") != [signer]:
                raise ContractFailure("probe_signature_mismatch")
            if record.get("signingInfoSha256") != [signer]:
                raise ContractFailure("probe_signature_mismatch")
    fused = value.get("fusedProvider")
    if not isinstance(fused, dict) or fused.get("available") is not True:
        raise ContractFailure("probe_fused_provider_unavailable")
    for name in ("playIntegrity", "deviceCertification", "drm", "antiCheat"):
        if capabilities.get(name) != {
            "scope": "application",
            "runtimeState": "unsupported",
            "releaseState": "unsupported",
            "evidence": "unsupported",
        }:
            raise ContractFailure("probe_capability_contract_mismatch")
