"""kopf operator handlers for VGPUDriverImage.

OUT OF SCOPE for unit tests in this phase:
- Integration / e2e tests (Phase G).
- Leader election (kopf handles it when run with --standalone=False).
- Webhook validation (future phase).

Handler registration happens at import time via kopf decorators; the module is
imported by ``cli.py`` before ``kopf.run()`` is called.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock, Timer
from typing import Any

import kopf  # type: ignore[import-untyped]
from kubernetes import client, config  # type: ignore[import-untyped]

from vgpu_driver_operator import crd as _crd
from vgpu_driver_operator import flatcar as _flatcar
from vgpu_driver_operator import gc as _gc
from vgpu_driver_operator import job_factory as _jf
from vgpu_driver_operator import reconciler as _reconciler
from vgpu_driver_operator import registry as _registry

GROUP = "vgpu.flatcar.io"
VERSION = "v1alpha1"
PLURAL = "vgpudriverimages"


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------


@kopf.on.startup()
def configure(settings: kopf.OperatorSettings, **_: Any) -> None:
    settings.persistence.finalizer = "vgpu.flatcar.io/finalizer"
    settings.posting.level = logging.INFO


@kopf.on.login()
def login_via_kubernetes_client(**kwargs: Any) -> kopf.ConnectionInfo | None:
    logger = kwargs.get("logger")
    connection = kopf.login_with_service_account(**kwargs)
    if connection is not None:
        if hasattr(logger, "debug"):
            logger.debug("Using service account credentials for Kopf login")
        return connection

    if hasattr(logger, "debug"):
        logger.debug("Service account credentials unavailable; delegating Kopf login to client")
    return kopf.login_via_client(**kwargs)


# ---------------------------------------------------------------------------
# Reconcile handler (create + update)
# ---------------------------------------------------------------------------


@kopf.on.create(GROUP, VERSION, PLURAL)
@kopf.on.update(GROUP, VERSION, PLURAL)
def reconcile(
    spec: dict,
    name: str,
    namespace: str,
    status: dict,
    patch: kopf.Patch,
    body: kopf.Body,
    logger: logging.Logger,
    **_: Any,
) -> None:
    """Main reconcile loop: compute desired builds, create missing Jobs, update status."""
    _do_reconcile(spec=spec, name=name, status=status, patch=patch, body=body, logger=logger)


# ---------------------------------------------------------------------------
# Node event handler (debounced)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _DiscoveredNode:
    version: str
    labels: dict[str, str]


type _NodeChange = tuple[_DiscoveredNode | None, _DiscoveredNode | None]

_pending_node_changes: list[_NodeChange] = []
_node_watch_lock = Lock()
_DEBOUNCE_SECONDS = 5.0


@kopf.on.event("", "v1", "nodes")
def on_node_event(event: dict, memo: kopf.Memo, logger: logging.Logger, **_: Any) -> None:
    """Queue changes to the inputs that a node supplies to Flatcar discovery."""
    node = event["object"]
    version = _flatcar.flatcar_version_from_node(node)
    labels = (node.get("metadata") or {}).get("labels") or {}
    current = _DiscoveredNode(version, dict(labels)) if version else None
    previous = memo.get("discovered_node")
    if event["type"] == "DELETED":
        previous = previous or current
        current = None
    if previous == current:
        return
    memo.discovered_node = current

    with _node_watch_lock:
        # Keep each change so an intermediate state seen by a reconcile is
        # corrected even if the node changes back before this batch runs.
        start_timer = not _pending_node_changes
        _pending_node_changes.append((previous, current))
        if start_timer:
            timer = Timer(_DEBOUNCE_SECONDS, _flush_node_changes, args=(logger,))
            timer.daemon = True
            timer.start()


def _version_for_selector(node: _DiscoveredNode | None, selector: dict[str, str]) -> str | None:
    if node is not None and all(node.labels.get(key) == value for key, value in selector.items()):
        return node.version
    return None


def _flush_node_changes(logger: logging.Logger) -> None:
    """Trigger one reconcile per image whose matching nodes or versions changed."""
    with _node_watch_lock:
        changes = _pending_node_changes.copy()
        _pending_node_changes.clear()

    try:
        _load_k8s_config()
        custom_api = client.CustomObjectsApi()
        objects = _crd.list_vgpu_driver_images(custom_api)
    except Exception as exc:
        logger.warning("on_node_event: failed to list VGPUDriverImages: %s", exc)
        return

    ts = datetime.now(tz=timezone.utc).isoformat()
    for obj in objects:
        obj_name = (obj.get("metadata") or {}).get("name", "")
        flatcar_cfg = (obj.get("spec") or {}).get("flatcar") or {}
        if not obj_name or not flatcar_cfg.get("discoverFromNodes", True):
            continue
        selector = flatcar_cfg.get("nodeSelector") or {}
        if not any(
            _version_for_selector(before, selector) != _version_for_selector(after, selector)
            for before, after in changes
        ):
            continue
        try:
            custom_api.patch_cluster_custom_object(
                GROUP,
                VERSION,
                PLURAL,
                obj_name,
                {
                    "metadata": {
                        "annotations": {
                            "vgpu.flatcar.io/node-touch": ts,
                        }
                    }
                },
            )
        except Exception as exc:
            logger.warning(
                "on_node_event: failed to touch %s: %s", obj_name, exc
            )


# ---------------------------------------------------------------------------
# Job event handler
# ---------------------------------------------------------------------------


@kopf.on.event("batch", "v1", "jobs", labels={"app": "vgpu-driver-builder"})
def on_job_event(event: dict, logger: logging.Logger, **_: Any) -> None:
    """Update CRD status.builds[] phase when a build Job changes."""
    obj = event.get("object") or {}
    meta = obj.get("metadata") or {}
    labels: dict = meta.get("labels") or {}

    owner_uid = labels.get("vgpu.flatcar.io/owner-uid")
    if not owner_uid:
        return

    job_status: dict = obj.get("status") or {}
    active = int(job_status.get("active", 0))
    succeeded = int(job_status.get("succeeded", 0))
    failed = int(job_status.get("failed", 0))

    if succeeded > 0:
        phase = "Ready"
    elif failed > 0:
        phase = "Failed"
    elif active > 0:
        phase = "Building"
    else:
        phase = "Pending"

    job_name = meta.get("name", "")
    driver_ver = labels.get("vgpu.flatcar.io/driver-version", "")
    flatcar_ver = labels.get("vgpu.flatcar.io/flatcar-version", "")

    if not driver_ver or not flatcar_ver:
        return

    # Find the owning CRD by UID and patch its status.
    try:
        _load_k8s_config()
        custom_api = client.CustomObjectsApi()
        objects = _crd.list_vgpu_driver_images(custom_api)
    except Exception as exc:
        logger.warning("on_job_event: cannot list VGPUDriverImages: %s", exc)
        return

    for crd_obj in objects:
        crd_meta = crd_obj.get("metadata") or {}
        if crd_meta.get("uid") != owner_uid:
            continue

        crd_name = crd_meta.get("name", "")
        crd_status: dict = crd_obj.get("status") or {}
        builds: list[dict] = list(crd_status.get("builds") or [])

        # Find and update the matching build entry.
        now_str = datetime.now(tz=timezone.utc).isoformat()
        updated = False
        for entry in builds:
            if (
                entry.get("driverVersion") == driver_ver
                and entry.get("flatcarVersion") == flatcar_ver
            ):
                old_phase = entry.get("phase")
                entry["phase"] = phase
                entry["jobName"] = job_name
                entry["lastTransitionTime"] = now_str
                updated = True
                if phase in ("Ready", "Failed") and phase != old_phase:
                    logger.info(
                        "job %s transitioned to %s (driver=%s flatcar=%s)",
                        job_name, phase, driver_ver, flatcar_ver,
                    )
                break

        if not updated:
            mode_label = labels.get("vgpu.flatcar.io/mode", "")
            builds.append(
                {
                    "driverVersion": driver_ver,
                    "flatcarVersion": flatcar_ver,
                    "mode": mode_label,
                    "phase": phase,
                    "jobName": job_name,
                    "lastTransitionTime": now_str,
                }
            )

        # For precompile builds that just became Ready, resolve the real tag.
        mode_label = labels.get("vgpu.flatcar.io/mode", "")
        if phase == "Ready" and mode_label == "precompiled":
            crd_spec: dict = crd_obj.get("spec") or {}
            registry_cfg: dict = crd_spec.get("registry") or {}
            repo_precompile: str = registry_cfg.get("repositoryPrecompiled", "")
            if repo_precompile:
                prefix = f"{driver_ver}-"
                suffix = f"-flatcar{flatcar_ver}"
                try:
                    matched = _registry.find_matching_tags(repo_precompile, None, prefix, suffix)
                    if matched:
                        real_tag = next(iter(matched))
                        for entry in builds:
                            if (
                                entry.get("driverVersion") == driver_ver
                                and entry.get("flatcarVersion") == flatcar_ver
                            ):
                                entry["tag"] = real_tag
                                break
                except Exception as exc:
                    logger.warning(
                        "on_job_event: could not resolve precompile tag for %s/%s: %s",
                        driver_ver, flatcar_ver, exc,
                    )

        # Re-evaluate Reconciled condition.
        all_ready = all(b.get("phase") == "Ready" for b in builds) if builds else True
        now_str2 = datetime.now(tz=timezone.utc).isoformat()
        pending_count = sum(1 for b in builds if b.get("phase") != "Ready")
        condition = {
            "type": "Reconciled",
            "status": "True" if all_ready else "False",
            "reason": "AllBuildsReady" if all_ready else "BuildsPending",
            "message": (
                f"{len(builds)} build(s) ready"
                if all_ready
                else f"{pending_count} build(s) pending"
            ),
            "lastTransitionTime": now_str2,
        }

        try:
            conditions = [condition] + [
                existing for existing in crd_status.get("conditions") or []
                if existing.get("type") != "Reconciled"
            ]
            _crd.patch_status(custom_api, crd_name, {"builds": builds, "conditions": conditions})
        except Exception as exc:
            logger.warning(
                "on_job_event: failed to patch status for %s: %s", crd_name, exc
            )
        return


# ---------------------------------------------------------------------------
# Periodic timer (safety-net reconcile every 10 min)
# ---------------------------------------------------------------------------


@kopf.timer(GROUP, VERSION, PLURAL, interval=600.0, idle=300.0)
def periodic(
    spec: dict,
    name: str,
    status: dict,
    patch: kopf.Patch,
    body: kopf.Body,
    logger: logging.Logger,
    **_: Any,
) -> None:
    """10-minute safety-net reconcile."""
    _do_reconcile(spec=spec, name=name, status=status, patch=patch, body=body, logger=logger)


# ---------------------------------------------------------------------------
# Shared reconcile logic
# ---------------------------------------------------------------------------


def _do_reconcile(
    *,
    spec: dict,
    name: str,
    status: dict,
    patch: kopf.Patch,
    body: kopf.Body,
    logger: logging.Logger,
) -> None:
    """Common reconcile logic shared by reconcile() and periodic()."""
    _load_k8s_config()
    now = datetime.now(tz=timezone.utc)
    now_str = now.isoformat()
    op_ns = _crd.operator_namespace()

    def record_retention(target: dict, reason: str, message: str, *, attempted=False) -> None:
        enabled = bool((spec.get("retention") or {}).get("enabled"))
        record = _gc.retention_status(
            status or {}, now, result="Failed" if attempted else "Skipped",
            reason=reason if enabled else "Disabled",
            message=message if enabled else "Retention is disabled", attempted=attempted and enabled,
        )
        target["retention"] = record
        target["conditions"] = [
            c for c in target.get("conditions", []) if c.get("type") != "RetentionHealthy"
        ] + [_gc.retention_condition(record, status or {}, now)]

    generation = (body.get("metadata") or {}).get("generation", "<unknown>")
    logger.info("reconcile: starting %s generation=%s", name, generation)

    core_api = client.CoreV1Api()
    batch_api = client.BatchV1Api()

    # --- 1. Collect Flatcar versions from nodes ---
    flatcar_cfg: dict = spec.get("flatcar") or {}
    node_selector: dict = flatcar_cfg.get("nodeSelector") or {}
    discover_from_nodes: bool = flatcar_cfg.get("discoverFromNodes", True)

    node_flatcars: set[str] = set()
    observed_nodes: list[dict] = []
    node_discovery_failed = False

    if discover_from_nodes:
        label_selector = ",".join(f"{k}={v}" for k, v in node_selector.items()) or None
        try:
            nodes_resp = core_api.list_node(label_selector=label_selector)
            # sanitize_for_serialization yields API-shape camelCase JSON
            # (osImage, nodeInfo, ...). V1Node.to_dict() yields snake_case
            # which silently breaks flatcar_version_from_node parsing.
            api_client = client.ApiClient()
            nodes = [api_client.sanitize_for_serialization(n) for n in nodes_resp.items]
        except Exception as exc:
            logger.warning("reconcile: failed to list nodes: %s", exc)
            node_discovery_failed = True
            nodes = []

        flatcar_node_counts: dict[str, int] = {}
        for node in nodes:
            fv = _flatcar.flatcar_version_from_node(node)
            if fv:
                node_flatcars.add(fv)
                flatcar_node_counts[fv] = flatcar_node_counts.get(fv, 0) + 1

        for fv, count in flatcar_node_counts.items():
            observed_nodes.append({"flatcarVersion": fv, "nodeCount": count})
    else:
        logger.debug("reconcile: discoverFromNodes=false, skipping node listing")

    logger.info(
        "reconcile: discovered %d flatcar version(s): %s",
        len(node_flatcars),
        sorted(node_flatcars),
    )

    # --- 2. Tracked Flatcar versions from poller ---
    tracked_entries: list[dict] = (status or {}).get("trackedChannelVersions") or []
    tracked_flatcars: set[str] = {
        e["flatcarVersion"]
        for e in tracked_entries
        if e.get("flatcarVersion")
    }

    # --- 3. Compute desired ---
    driver_versions: list[str] = spec.get("driverVersions") or []
    precompile: bool = bool(spec.get("precompile", False))
    explicit_versions: list[str] = flatcar_cfg.get("versions") or []

    all_flatcar_versions = node_flatcars | tracked_flatcars | set(explicit_versions)
    if not all_flatcar_versions:
        logger.warning(
            "reconcile: no Flatcar versions found; set spec.flatcar.versions, "
            "trackChannels, or discoverFromNodes with Flatcar nodes"
        )
        no_versions_condition = {
            "type": "Reconciled",
            "status": "False",
            "reason": "NoFlatcarVersions",
            "message": (
                "No Flatcar versions available. Set at least one of: "
                "spec.flatcar.versions, spec.flatcar.trackChannels, or "
                "spec.flatcar.discoverFromNodes=true with Flatcar nodes present."
            ),
            "lastTransitionTime": now_str,
        }
        early_status = {"conditions": [no_versions_condition], "observedNodes": observed_nodes}
        record_retention(early_status, "NodeDiscoveryFailed" if node_discovery_failed
                         else "NoFlatcarVersions", "Cannot establish required Flatcar versions")
        patch.status.update(early_status)
        return

    desired = _reconciler.compute_desired(
        driver_versions, node_flatcars, tracked_flatcars,
        precompile=precompile,
        explicit_versions=explicit_versions,
    )

    # --- 4. Auth + existing tags ---
    registry_cfg: dict = spec.get("registry") or {}
    repo_runtime: str = registry_cfg.get("repository", "")
    repo_precompile: str = registry_cfg.get("repositoryPrecompiled", "")

    active_repo = repo_precompile if (precompile and repo_precompile) else repo_runtime
    auth_repositories = {active_repo} if active_repo else set()
    if (spec.get("retention") or {}).get("enabled"):
        auth_repositories.update(_gc.repositories(spec))
    auth_ref = registry_cfg.get("authSecretRef")
    auth_secret_name: str = (auth_ref or {}).get("name", "")
    reg_auth: _registry.RegistryAuth | None = None
    auth_by_repository: dict[str, _registry.RegistryAuth | None] = {}
    try:
        dockercfg = None
        if auth_ref is not None:
            if not auth_secret_name:
                raise _registry.RegistryError("authSecretRef requires a Secret name")
            secret_data = _crd.get_secret(core_api, op_ns, auth_secret_name)
            dockercfg = secret_data.get(".dockerconfigjson") or secret_data.get("config.json")
            if not dockercfg:
                raise _registry.RegistryError("Registry Secret has no Docker configuration")
        for repo in sorted(auth_repositories):
            auth_by_repository[repo] = (
                _registry.parse_dockerconfigjson(dockercfg, repo.split("/")[0])
                if dockercfg is not None else None
            )
    except Exception as exc:
        message = f"Failed to resolve configured registry authentication: {exc}"
        early_status = {"observedNodes": observed_nodes, "conditions": [{
            "type": "Reconciled", "status": "False", "reason": "RegistryAuthFailed",
            "message": message, "lastTransitionTime": now_str,
        }]}
        record_retention(early_status, "RegistryAuthFailed", message)
        patch.status.update(early_status)
        logger.warning("reconcile: %s", message)
        return

    reg_auth = auth_by_repository.get(active_repo)
    existing_tags: set[str] = set()
    if active_repo:
        try:
            existing_tags = _registry.list_tags(active_repo, reg_auth)
        except _registry.RegistryError as exc:
            reason = ("RegistryUnreachable" if isinstance(exc, _registry.RegistryUnreachable)
                      else "RegistryError")
            message = f"Registry discovery failed: {exc}"
            early_status = {"observedNodes": observed_nodes, "conditions": [{
                "type": "Reconciled", "status": "False", "reason": reason,
                "message": message, "lastTransitionTime": now_str,
            }]}
            record_retention(early_status, reason, message)
            patch.status.update(early_status)
            logger.warning("reconcile: %s", message)
            return

    # --- 5. Build-job inputs ---
    crd_uid = (body.get("metadata") or {}).get("uid", "")
    s3_secret_name: str = (
        (spec.get("source") or {}).get("credentialsSecretRef") or {}
    ).get("name") or os.environ.get("S3_SECRET_NAME", "s3-driver-storage-secret")
    reg_secret_name: str | None = auth_secret_name or None
    dockerfile_cm = os.environ.get("DOCKERFILE_CONFIGMAP", "driver-build-files")
    buildfiles_cm = os.environ.get("BUILDFILES_CONFIGMAP", "driver-build-files")
    crd_name = name

    desired_manifests = {
        key: _jf.build_job_manifest(
            crd_namespace=op_ns,
            crd_name=crd_name,
            crd_uid=crd_uid,
            spec=spec,
            key=key,
            s3_secret_name=s3_secret_name,
            registry_secret_name=reg_secret_name,
            dockerfile_configmap=dockerfile_cm,
            buildfiles_configmap=buildfiles_cm,
            build_created=now_str,
        )
        for key in desired
    }
    desired_job_names = {
        key: manifest["metadata"]["name"] for key, manifest in desired_manifests.items()
    }

    # --- 6. In-flight Jobs ---
    try:
        jobs = _crd.list_owned_jobs(batch_api, op_ns, crd_uid)
    except Exception as exc:
        logger.warning("reconcile: failed to list owned jobs: %s", exc)
        jobs = []

    in_flight: set[_reconciler.BuildKey] = set()
    job_phase_map: dict[str, str] = {}  # job_name -> phase
    job_key_map: dict[_reconciler.BuildKey, str] = {}  # key -> job_name
    deleted_job_names: set[str] = set()

    def _key_has_registry_tag(key: _reconciler.BuildKey) -> bool:
        if key.precompile:
            return any(_reconciler.matches_precompile_tag(key, tag) for tag in existing_tags)
        return _reconciler.runtime_tag(key) in existing_tags

    def _delete_owned_job(jname: str, key: _reconciler.BuildKey, reason: str) -> None:
        logger.info("reconcile: deleting %s Job %s for %s", reason, jname, key)
        try:
            batch_api.delete_namespaced_job(
                name=jname,
                namespace=op_ns,
                propagation_policy="Background",
            )
            deleted_job_names.add(jname)
        except client.ApiException as exc:
            if exc.status != 404:
                logger.warning("reconcile: failed to delete Job %s: %s", jname, exc)

    for job in jobs:
        jmeta = job.get("metadata") or {}
        jlabels: dict = jmeta.get("labels") or {}
        jstatus: dict = job.get("status") or {}
        jname = jmeta.get("name", "")

        dv = jlabels.get("vgpu.flatcar.io/driver-version", "")
        fv = jlabels.get("vgpu.flatcar.io/flatcar-version", "")
        if not (dv and fv):
            continue

        active = int(jstatus.get("active", 0))
        succeeded = int(jstatus.get("succeeded", 0))
        failed = int(jstatus.get("failed", 0))
        if succeeded > 0:
            phase = "Ready"
        elif failed > 0:
            phase = "Failed"
        elif active > 0:
            phase = "Building"
        else:
            phase = "Pending"

        key = _reconciler.BuildKey(driver=dv, flatcar=fv, precompile=precompile)

        if (
            key in desired_job_names
            and phase in ("Pending", "Building")
            and jname != desired_job_names[key]
        ):
            _delete_owned_job(jname, key, f"stale (desired {desired_job_names[key]})")
            continue

        if key in desired_job_names and phase in ("Ready", "Failed") and not _key_has_registry_tag(key):
            _delete_owned_job(jname, key, f"terminal {phase} without registry tag")
            continue

        if phase in ("Pending", "Building"):
            in_flight.add(key)
        job_phase_map[jname] = phase
        job_key_map[key] = jname

    # --- 7. Compute missing ---
    missing = _reconciler.compute_missing(desired, existing_tags, in_flight, precompile=precompile)

    for key in sorted(desired, key=lambda k: (k.driver, k.flatcar)):
        existing_tag = ""
        if key.precompile:
            existing_tag = next(
                (tag for tag in existing_tags if _reconciler.matches_precompile_tag(key, tag)),
                "",
            )
        else:
            tag = _reconciler.runtime_tag(key)
            if tag in existing_tags:
                existing_tag = tag
        if existing_tag:
            logger.info("reconcile: tag %s already in registry, skipping", existing_tag)

    # --- 8. Create Jobs for missing keys ---
    for key in missing:
        manifest = desired_manifests[key]
        jname = manifest["metadata"]["name"]
        if jname in deleted_job_names:
            logger.info("reconcile: waiting for deleted Job %s to disappear before recreating", jname)
            continue
        try:
            logger.info("reconcile: creating job %s for %s", jname, key)
            batch_api.create_namespaced_job(op_ns, manifest)
            logger.info("reconcile: created Job %s", jname)
        except client.ApiException as exc:
            if exc.status == 409:
                logger.debug("reconcile: Job %s already exists, skipping", jname)
            else:
                logger.warning("reconcile: failed to create Job %s: %s", jname, exc)

    # --- 9. Build status payload ---
    # For precompile builds: find any existing tag matching the driver/flatcar pair
    # to report back in status (kernel is embedded in the tag by the build job).
    def _find_tag_for_key(key: _reconciler.BuildKey) -> str:
        if key.precompile:
            for tag in existing_tags:
                if _reconciler.matches_precompile_tag(key, tag):
                    return tag
            return f"{key.driver}-<kernel>-flatcar{key.flatcar}"
        return _reconciler.runtime_tag(key)

    builds: list[dict] = []
    for key in sorted(desired, key=lambda k: (k.driver, k.flatcar)):
        tag = _find_tag_for_key(key)
        jname = job_key_map.get(key, "")
        if precompile:
            # Check if any matching tag exists.
            built = any(_reconciler.matches_precompile_tag(key, t) for t in existing_tags)
        else:
            built = _reconciler.parse_runtime_tag(tag) is not None and tag in existing_tags

        if built:
            phase = "Ready"
        elif key in in_flight:
            phase = job_phase_map.get(jname, "Building")
        else:
            phase = "Pending"

        mode = "precompiled" if key.precompile else "compiled"
        entry: dict = {
            "driverVersion": key.driver,
            "flatcarVersion": key.flatcar,
            "mode": mode,
            "tag": tag,
            "phase": phase,
            "lastTransitionTime": now_str,
        }
        if jname:
            entry["jobName"] = jname
        builds.append(entry)

    # Reconciled condition.
    all_ready = all(b["phase"] == "Ready" for b in builds) if builds else True
    condition = {
        "type": "Reconciled",
        "status": "True" if all_ready else "False",
        "reason": "AllBuildsReady" if all_ready else "BuildsPending",
        "message": (
            f"{len(builds)} build(s) ready"
            if all_ready
            else f"{sum(1 for b in builds if b['phase'] != 'Ready')} build(s) pending"
        ),
        "lastTransitionTime": now_str,
    }

    new_status: dict = {
        "observedNodes": observed_nodes,
        "builds": builds,
        "conditions": [condition],
    }

    # --- 10. GC (if enabled) ---
    retention: dict = spec.get("retention") or {}
    if not retention.get("enabled"):
        record_retention(new_status, "Disabled", "Retention is disabled")
    elif node_discovery_failed:
        record_retention(new_status, "NodeDiscoveryFailed", "Failed to list cluster nodes")
    else:
        merged_status = dict(status or {})
        merged_status["observedNodes"] = observed_nodes

        def _emit(reason: str, message: str, type_: str = "Normal") -> None:
            try:
                kopf.event(body, type=type_, reason=reason, message=message)
            except Exception:
                pass

        try:
            gc_result = _gc.run(
                spec=spec,
                status=merged_status,
                auth=reg_auth,
                auth_by_repository=auth_by_repository,
                now=now,
                logger=logger,
                emit_event=_emit,
            )
            registry_unreachable = gc_result.pop("_registryUnreachable", "")
            new_status.update(gc_result)
            if registry_unreachable:
                message = (
                    "Registry unreachable during garbage collection: "
                    f"{registry_unreachable}"
                )
                logger.warning("reconcile: %s", message)
                new_status["conditions"] = [
                    {
                        "type": "Reconciled",
                        "status": "False",
                        "reason": "RegistryUnreachable",
                        "message": message,
                        "lastTransitionTime": now_str,
                    }
                ]
        except _registry.RegistryUnreachable as exc:
            message = f"Registry unreachable during garbage collection: {exc}"
            logger.warning("reconcile: %s", message)
            new_status["conditions"] = [
                {
                    "type": "Reconciled",
                    "status": "False",
                    "reason": "RegistryUnreachable",
                    "message": message,
                    "lastTransitionTime": now_str,
                }
            ]
        except Exception as exc:
            logger.warning("reconcile: GC failed: %s", exc)
            record_retention(new_status, "RetentionFailed", str(exc), attempted=True)

    if retention.get("enabled") and "retention" not in new_status:
        record_retention(new_status, "RegistryUnreachable", "Retention did not complete",
                         attempted=True)
    if "retention" in new_status:
        new_status["conditions"] = [
            c for c in new_status["conditions"] if c.get("type") != "RetentionHealthy"
        ] + [_gc.retention_condition(new_status["retention"], status or {}, now)]

    # --- 10. Apply status patch ---
    patch.status.update(new_status)
    logger.info(
        "reconcile: patched status for %s (%d build(s), condition=%s)",
        name,
        len(builds),
        new_status["conditions"][0]["reason"],
    )

    # --- 11. Emit summary event ---
    ready_count = sum(1 for b in builds if b["phase"] == "Ready")
    building_count = sum(1 for b in builds if b["phase"] == "Building")
    pending_count = sum(1 for b in builds if b["phase"] == "Pending")
    failed_count = sum(1 for b in builds if b["phase"] == "Failed")
    logger.info(
        "reconcile complete: %d ready, %d building, %d pending, %d failed",
        ready_count,
        building_count,
        pending_count,
        failed_count,
    )
    final_condition = new_status["conditions"][0]
    summary = (
        f"Reconciled: {len(builds)} build(s), "
        f"{ready_count} ready, "
        f"{len(missing)} job(s) created"
    )
    logger.info("reconcile: %s", summary)
    try:
        if final_condition["reason"] == "RegistryUnreachable":
            kopf.event(
                body,
                type="Warning",
                reason=final_condition["reason"],
                message=final_condition["message"],
            )
        else:
            kopf.event(body, type="Normal", reason="Reconciled", message=summary)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Kubernetes config loader
# ---------------------------------------------------------------------------


def _load_k8s_config() -> None:
    """Load in-cluster config or fall back to kubeconfig."""
    try:
        config.load_incluster_config()
    except config.ConfigException:
        try:
            config.load_kube_config()
        except config.ConfigException:
            pass  # No config available — tests inject mock clients directly.
