"""Resolve collector scope within an organization and apply prepared inventory atomically."""

from datetime import datetime
from hashlib import sha256

from models.discovery import PreparedDiscovery, Scope, ansible_host_scope
from models.sbom_parser import SbomValidationError
from sqlalchemy import or_, select

from core.managers import queue_manager
from core.managers.db_manager import db
from core.model.asset import Asset, AssetGroup
from core.model.asset_sbom import (
    AssetSbomImport,
    AssetSbomUpload,
    DiscoveryAsset,
    DiscoveryDestination,
    DiscoveryDojoProduct,
    DiscoveryImport,
    DiscoveryNetworkFacts,
    DiscoveryObservation,
)
from core.model.organization import Organization
from core.model.user import User
from core.service.asset_sbom import SbomImportError, apply_snapshot, current_import
from core.service.asset_sbom_evidence import attach_findings, supplement_hashes, verified_supplements
from core.service.sbom_upload import queue_upload


def stage_discovery(files: list[tuple[str, bytes]], source: str, user: User, *, match_existing: bool = False, network_facts: bool = False):
    if not network_facts and queue_manager.queue_manager.queue_action_error():
        raise SbomImportError("Discovery processing is unavailable. Please try again later.", 503)
    explicit_source = bool(source)
    if not source:
        source = (
            db.session.scalar(
                select(DiscoveryImport.source)
                .join(AssetSbomUpload, AssetSbomUpload.id == DiscoveryImport.upload_id)
                .where(
                    AssetSbomUpload.organization_id == user.organization.id,
                    AssetSbomUpload.user_id == user.id,
                    DiscoveryImport.result["state"].as_string() == "applied",
                )
                .order_by(AssetSbomUpload.created.desc())
                .limit(1)
            )
            or "default"
        )
    filename, raw = files[0]
    scope = None
    if network_facts:
        if len(files) != 1:
            raise SbomImportError("Select one Ansible host facts file.", 400)
        try:
            scope = ansible_host_scope(raw, filename)
        except SbomValidationError as exc:
            raise SbomImportError(exc.public_message, 400) from None
    upload = AssetSbomUpload(
        user_id=user.id,
        organization_id=user.organization.id,
        target_asset_id=None,
        filename=filename,
        source=None if scope else raw,
        status="READY" if scope else "QUEUED",
        sha256=sha256(raw).hexdigest(),
    )
    db.session.add(upload)
    db.session.flush()
    discovery = DiscoveryImport()
    discovery.upload_id, discovery.source = upload.id, source
    discovery.result = {"explicit_source": explicit_source, "match_existing": match_existing}
    if len(files) == 2:
        discovery.second_name, discovery.second_file = files[1]
        discovery.second_hash = sha256(files[1][1]).hexdigest()
    db.session.add(discovery)
    if scope:
        prepare_discovery_import(upload, discovery, PreparedDiscovery(scopes=[scope]))
        apply_discovery(upload, discovery, user, {})
        db.session.commit()
        return upload
    return queue_upload(upload)


def prepare_discovery_import(upload: AssetSbomUpload, job: DiscoveryImport, data: PreparedDiscovery):
    if job.prepared is not None:
        return
    evidence_digest = upload.sha256 if data.sbom_file != 1 else job.second_hash
    if data.sbom_file == 2:
        if not job.second_hash or not job.second_name:
            raise SbomImportError("Second input unavailable.", 409)
        upload.sha256, upload.filename = job.second_hash, job.second_name
    if data.inventory_source and not job.result.get("explicit_source", True):
        job.source = data.inventory_source
    job.prepared = {
        **data.model_dump(mode="json"),
        "evidence_digest": evidence_digest,
        "match_existing": job.result.get("match_existing", False),
    }


def destination(job, user, choice):
    org = user.organization
    saved = db.session.get(DiscoveryDestination, (org.id, job.source))
    groups = db.session.scalars(db.select(AssetGroup).where(or_(AssetGroup.organization_id == org.id, AssetGroup.key == "default"))).all()
    options = {g.id: g for g in groups}
    if choice and choice not in options:
        raise SbomImportError("Destination group unavailable.", 403)
    group_id = choice or (saved.group_id if saved else None) or (groups[0].id if len(groups) == 1 else None)
    if group_id not in options:
        job.result = {
            "state": "review",
            "reason": "destination",
            "message": "Choose the destination group for this inventory source.",
            "groups": [{"id": g.id, "name": g.name} for g in groups],
        }
        return None
    if choice:
        if not saved:
            saved = DiscoveryDestination()
            saved.organization_id, saved.source = org.id, job.source
            db.session.add(saved)
        saved.group_id = choice
    return options[group_id]


def record_observation(binding, scope, digest):
    if scope.network_facts is not None:
        db.session.flush()
        identity = (binding.organization_id, binding.source, binding.key)
        capture = db.session.get(DiscoveryNetworkFacts, identity)
        observed_at = scope.observed_at.isoformat(timespec="microseconds")
        if capture is None:
            capture = DiscoveryNetworkFacts()
            capture.organization_id, capture.source, capture.host = identity
            db.session.add(capture)
        elif (observed_at, scope.network_facts.default_routes is not None, digest) <= (
            capture.observed_at,
            capture.facts.get("default_routes") is not None,
            capture.digest,
        ):
            return
        capture.observed_at, capture.digest = observed_at, digest
        capture.facts = scope.network_facts.model_dump(mode="json")
        return
    bind_dojo_product(binding, scope)
    observation = db.session.get(DiscoveryObservation, (binding.asset_id, binding.source, digest))
    if not observation:
        observation = DiscoveryObservation()
        observation.asset_id, observation.source, observation.digest = binding.asset_id, binding.source, digest
        observation.observed_at = scope.observed_at.isoformat(timespec="microseconds")
        observation.evidence = scope.model_dump(mode="json")
        db.session.add(observation)
    elif scope.report_status and not observation.evidence.get("report_status"):
        # Replay the same bytes to recover fields omitted by the earlier parser.
        observation.evidence = scope.model_dump(mode="json")


def eligible_discovery_assets(user, source, scope):
    bindings = select(DiscoveryAsset.asset_id).where(DiscoveryAsset.asset_id == Asset.id)
    opposite_kind = (DiscoveryAsset.key == DiscoveryAsset.host) if scope.key != scope.host else (DiscoveryAsset.key != DiscoveryAsset.host)
    conflicting = bindings.where(or_(DiscoveryAsset.organization_id != user.organization.id, DiscoveryAsset.source == source, opposite_kind))
    foreign_inventory = select(AssetSbomImport.id).where(
        AssetSbomImport.asset_id == Asset.id, AssetSbomImport.organization_id != user.organization.id
    )
    return Asset.accessible_query(user.organization).where(~conflicting.exists(), ~foreign_inventory.exists())


def bind_dojo_product(binding, scope):
    product = scope.defectdojo
    if not product:
        return
    instance = str(product.instance).rstrip("/")
    key = binding.organization_id, binding.source, instance, product.product_id
    reference = db.session.get(DiscoveryDojoProduct, key)
    if reference and reference.asset_id != binding.asset_id:
        raise SbomImportError("This DefectDojo product already belongs to another asset in this inventory source.", 409)
    if not reference:
        reference = DiscoveryDojoProduct()
        reference.organization_id, reference.source, reference.instance, reference.product_id = key
        reference.asset_id = binding.asset_id
        db.session.add(reference)


def discover_scopes(job, user, group, scopes, digest, choice, *, defer_observation=False):
    for scope in scopes:
        binding = db.session.get(DiscoveryAsset, (user.organization.id, job.source, scope.key))
        if binding:
            if Asset.get_for_api(binding.asset_id, user.organization)[1] != 200:
                raise SbomImportError("The destination asset is unavailable.", 403)
        else:
            assert group is not None
            identity = Asset.name == scope.key
            if scope.source_sha256:
                identity = (
                    identity
                    | select(AssetSbomImport.id)
                    .where(AssetSbomImport.asset_id == Asset.id, AssetSbomImport.sha256 == scope.source_sha256)
                    .exists()
                    | verified_supplements(job.source, user.organization.id)
                    .where(
                        AssetSbomImport.asset_id == Asset.id,
                        AssetSbomUpload.sha256 == scope.source_sha256,
                    )
                    .exists()
                )
            # A mapping is unique within its source. Other sources can explicitly name the same accessible asset.
            eligible = eligible_discovery_assets(user, job.source, scope)
            requested = job.prepared.get("match_existing", False)
            if not requested:
                eligible = eligible.where(Asset.asset_group_id == group.id, identity)
            matches = db.session.scalars(eligible.order_by(Asset.name, Asset.id)).all()
            selection = choice.get("asset_id") if job.result.get("reason") == "identity" and job.result.get("scope") == scope.key else None
            if (matches or requested) and selection not in ["new", *(a.id for a in matches)]:
                job.result = {
                    "state": "review",
                    "reason": "identity",
                    "scope": scope.key,
                    "message": "Match this collector scope to an existing asset or create an asset in the selected group.",
                    "options": [{"id": a.id, "name": a.name} for a in matches],
                }
                return False
            asset = next((a for a in matches if a.id == selection), None)
            if asset:
                # The default group can be shared by organizations. Serialize claims before rechecking the mapping.
                db.session.execute(db.update(Asset).where(Asset.id == asset.id).values(name=Asset.name))
                if db.session.scalar(eligible.where(Asset.id == asset.id)) is None:
                    raise SbomImportError("The chosen asset is no longer available for this collector scope.", 409)
            else:
                asset = Asset(name=scope.key, serial="", description="", group=group, tags=[])
                db.session.add(asset)
                db.session.flush()
            binding = DiscoveryAsset()
            binding.organization_id, binding.source, binding.key = user.organization.id, job.source, scope.key
            binding.asset_id, binding.host = asset.id, scope.host
            db.session.add(binding)
        if not defer_observation:
            record_observation(binding, scope, digest)
    return True


def contradicts_image(image, evidence):
    return bool(image and (evidence["key"] == evidence["host"] or evidence.get("image_id") and evidence["image_id"] != image))


def waiting_observations(source, user, digest):
    pending = db.session.scalars(
        select(DiscoveryImport)
        .join(AssetSbomUpload, AssetSbomUpload.id == DiscoveryImport.upload_id)
        .where(
            AssetSbomUpload.organization_id == user.organization.id,
            AssetSbomUpload.user_id == user.id,
            DiscoveryImport.source == source,
            DiscoveryImport.result["reason"].as_string() == "awaiting_inventory",
            DiscoveryImport.result["expected_sha256"].as_string() == digest,
        )
    )
    for sidecar in pending:
        if sidecar.prepared:
            yield sidecar, sidecar.prepared["scopes"][0], sidecar.prepared["evidence_digest"]


def attach_waiting_observations(binding, user, digest, snapshot):
    for pending, evidence, file_digest in waiting_observations(binding.source, user, digest):
        if (
            pending.result.get("target_asset_id") != binding.asset_id
            or evidence["key"] != binding.key
            or contradicts_image(snapshot.summary.get("image_id"), evidence)
        ):
            continue
        record_observation(binding, Scope.model_validate(evidence), file_digest)
        pending.result = {
            "state": "applied",
            "assets": [{"id": binding.asset_id, "name": binding.key}],
            "inventory_asset_id": binding.asset_id,
        }


def supplement_target(job, user, parent, scopes, choice):
    scope = scopes[0] if len(scopes) == 1 else None
    binding_query = select(DiscoveryAsset.asset_id).where(DiscoveryAsset.asset_id == Asset.id)
    same_source = binding_query.where(DiscoveryAsset.organization_id == user.organization.id, DiscoveryAsset.source == job.source)
    if scopes:
        same_source = same_source.where(DiscoveryAsset.key.in_([s.key for s in scopes]))
    eligible = same_source.exists()
    # A sidecar can bind a manually imported inventory when it explicitly identifies the file.
    if not scopes or scope and scope.source_sha256:
        eligible |= ~binding_query.exists()
    targets = (
        Asset.accessible_query(user.organization)
        .join(AssetSbomImport, AssetSbomImport.asset_id == Asset.id)
        .where(AssetSbomImport.sha256 == parent, AssetSbomImport.organization_id == user.organization.id, eligible)
    )
    binding = db.session.get(DiscoveryAsset, (user.organization.id, job.source, scope.key)) if scope else None
    if binding:
        targets = targets.where(Asset.id == binding.asset_id)
    candidates = db.session.scalars(targets.order_by(Asset.id)).all()
    selected_id = choice.get("asset_id") if job.result.get("reason") == "evidence_target" else job.prepared.get("evidence_asset_id")
    asset = next((a for a in candidates if a.id == selected_id), None)
    if not selected_id and len(candidates) == 1 and (binding or not job.prepared.get("match_existing")):
        asset = candidates[0]
    if not asset:
        job.result = {
            "state": "review",
            "reason": "evidence_target",
            "expected_sha256": parent,
            "message": "Choose the asset with this inventory."
            if candidates
            else "Import the original SBOM under its inventory source, then retry this supplement.",
            "options": [{"id": a.id, "name": a.name} for a in candidates],
        }
        return
    job.prepared = {**job.prepared, "evidence_asset_id": asset.id}
    return asset


def apply_supplement(upload, job, user, supplement, scopes, choice):
    parent = supplement.summary["base_inventory_sha256"]
    for scope in scopes:
        if scope.source_sha256 and scope.source_sha256 not in (parent, supplement.sha256):
            job.result = {
                "state": "review",
                "reason": "mismatch",
                "scope": scope.key,
                "expected_sha256": scope.source_sha256,
                "uploaded_sha256": supplement.sha256,
                "message": "The sidecar identifies neither the supplement nor its original inventory.",
            }
            return
    asset = supplement_target(job, user, parent, scopes, choice)
    if not asset:
        return
    db.session.execute(db.update(Asset).where(Asset.id == asset.id).values(name=Asset.name))
    if Asset.get_for_api(asset.id, user.organization)[1] != 200:
        raise SbomImportError("The destination asset is unavailable.", 403)
    snapshot = current_import(asset.id)
    if not snapshot or snapshot.sha256 != parent or snapshot.organization_id != user.organization.id:
        raise SbomImportError("The original inventory has changed. Import findings for its current SHA-256.", 409)
    scope = scopes[0] if len(scopes) == 1 else None
    bindings = select(DiscoveryAsset).filter_by(organization_id=user.organization.id, source=job.source, asset_id=asset.id)
    if scopes:
        bindings = bindings.where(DiscoveryAsset.key.in_([s.key for s in scopes]))
    binding = db.session.scalar(bindings)
    target_scope = next((s for s in scopes if binding and s.key == binding.key), scope)
    image = snapshot.summary.get("image_id")
    if (supplement.summary.get("image_id") and supplement.summary["image_id"] != image) or (
        target_scope and contradicts_image(image, target_scope.model_dump())
    ):
        job.result = {
            "state": "review",
            "reason": "incompatible",
            "message": "The collector scope conflicts with the original inventory image.",
        }
        return
    if not binding and scope:
        if db.session.scalar(eligible_discovery_assets(user, job.source, scope).where(Asset.id == asset.id)) is None:
            raise SbomImportError("The collector scope conflicts with a saved asset mapping.", 409)
        binding = DiscoveryAsset()
        binding.organization_id, binding.source, binding.key = user.organization.id, job.source, scope.key
        binding.host, binding.asset_id = scope.host, asset.id
        binding.link = {"sha256": parent, "basis": "exact snapshot", "image_id": snapshot.summary.get("image_id")}
        db.session.add(binding)

    # A ScanMate report can also contain other hosts and workloads. Use normal source bindings for them.
    needs_group = any(not db.session.get(DiscoveryAsset, (user.organization.id, job.source, s.key)) for s in scopes)
    group = destination(job, user, choice.get("group_id")) if needs_group else None
    if needs_group and not group:
        return
    if not discover_scopes(job, user, group, scopes, job.prepared.get("evidence_digest"), choice):
        return
    if supplement.sha256 not in supplement_hashes(snapshot, job.source, user.organization.id):
        attach_findings(snapshot, supplement)
    upload.import_id = snapshot.id
    db.session.flush()
    db.session.delete(supplement)
    job.result = {
        "state": "applied",
        "assets": [{"id": asset.id, "name": asset.name}],
        "inventory_asset_id": asset.id,
        "base_inventory_sha256": parent,
        "supplement_sha256": supplement.sha256,
        "message": "Findings attached to the current inventory.",
    }
    if binding:
        attach_waiting_observations(binding, user, supplement.sha256, snapshot)


def apply_discovery(upload: AssetSbomUpload, job: DiscoveryImport, user: User, choice: dict):
    if job.result.get("state") == "applied":
        return None
    # Serialize source bindings and destination creation, including on SQLite.
    db.session.execute(db.update(Organization).where(Organization.id == user.organization.id).values(name=Organization.name))
    data = job.prepared or {}
    scopes = [Scope.model_validate(s) for s in data["scopes"]]
    record = db.session.get(AssetSbomImport, upload.import_id) if upload.import_id else None
    if record and record.summary.get("base_inventory_sha256"):
        try:
            with db.session.begin_nested():
                apply_supplement(upload, job, user, record, scopes, choice)
        except SbomImportError as exc:
            if exc.status != 409:
                raise
            job.result = {"state": "review", "reason": "incompatible", "message": exc.public_message}
        return None
    exact = scopes[0].source_sha256 if len(scopes) == 1 else None
    # A separately arriving sidecar may complete an earlier private inventory upload.
    related = data.get("pending_upload_id")
    pending = db.session.get(DiscoveryImport, related) if related else None
    if not record and scopes:
        waiting = db.session.execute(
            select(DiscoveryImport, AssetSbomImport)
            .join(AssetSbomUpload, AssetSbomUpload.id == DiscoveryImport.upload_id)
            .join(AssetSbomImport, AssetSbomImport.id == AssetSbomUpload.import_id)
            .where(
                DiscoveryImport.source == job.source,
                AssetSbomUpload.user_id == user.id,
                AssetSbomUpload.organization_id == user.organization.id,
                AssetSbomImport.asset_id.is_(None),
            )
            .order_by(AssetSbomUpload.created.desc())
        ).all()
        matches = {}
        for other, snapshot in waiting:
            if (
                other.result.get("reason") == "scope"
                and not (other.prepared or {}).get("scopes")
                and (
                    exact == snapshot.sha256
                    or not exact
                    and any(s.image_id and s.image_id == snapshot.summary.get("image_id") for s in scopes)
                )
            ):
                matches.setdefault(snapshot.sha256, (other, snapshot))
        if len(matches) == 1:
            pending, record = next(iter(matches.values()))
            job.prepared = {**data, "pending_upload_id": pending.upload_id}
            upload.import_id = record.id
    if record and exact and (record.sha256 != exact or contradicts_image(record.summary.get("image_id"), scopes[0].model_dump())):
        job.result = {
            "state": "review",
            "reason": "mismatch",
            "expected_sha256": exact,
            "uploaded_sha256": record.sha256,
            "scope": scopes[0].key,
            "message": "The service sidecar and SBOM identities disagree. Upload the matching files.",
        }
        return None
    needs_group = any(not db.session.get(DiscoveryAsset, (user.organization.id, job.source, s.key)) for s in scopes)
    group = destination(job, user, choice.get("group_id")) if needs_group else None
    if needs_group and not group:
        return None
    if exact and not record:
        scope = scopes[0]
        binding = db.session.get(DiscoveryAsset, (user.organization.id, job.source, scope.key))
        selected = choice.get("asset_id")
        target = binding.asset_id if binding else None
        if not binding and job.result.get("reason") == "identity" and selected in [o["id"] for o in job.result["options"]]:
            target = selected
        if target and target != "new":
            if Asset.get_for_api(target, user.organization)[1] != 200:
                raise SbomImportError("The destination asset is unavailable.", 403)
            db.session.execute(db.update(Asset).where(Asset.id == target).values(name=Asset.name))
            current = current_import(target)
            if current and exact != current.sha256 and exact not in supplement_hashes(current, job.source, user.organization.id):
                if not binding and not discover_scopes(job, user, group, scopes, data.get("evidence_digest"), choice, defer_observation=True):
                    return None
                job.result = {
                    "state": "review",
                    "reason": "awaiting_inventory",
                    "scope": scope.key,
                    "target_asset_id": target,
                    "expected_sha256": exact,
                    "message": "Ownership evidence is pending the inventory or finding supplement with this SHA-256.",
                }
                return None
            if current and contradicts_image(current.summary.get("image_id"), scope.model_dump()):
                job.result = {
                    "state": "review",
                    "reason": "incompatible",
                    "message": "The sidecar conflicts with the current inventory image.",
                }
                return None
    defer_observation = bool(record and exact)
    if not discover_scopes(job, user, group, scopes, data.get("evidence_digest"), choice, defer_observation=defer_observation):
        return None
    db.session.flush()
    bindings = db.session.scalars(db.select(DiscoveryAsset).filter_by(organization_id=user.organization.id, source=job.source)).all()
    observed_keys = {s.key for s in scopes}
    observed = [b for b in bindings if b.key in observed_keys]
    result = {"state": "applied", "assets": [{"id": b.asset_id, "name": b.key} for b in observed]}
    if not record:
        if len(observed) == 1 and exact:
            current = current_import(observed[0].asset_id)
            if current and (current.sha256 == exact or exact in supplement_hashes(current, job.source, user.organization.id)):
                result["inventory_asset_id"] = observed[0].asset_id
        job.result = result
        return None
    image = record.summary.get("image_id")
    allowed = observed if scopes else list(bindings)
    candidates = []
    basis = "exact snapshot"
    incompatible = set()
    waiting_by_asset = {}
    if not scopes:
        for sidecar, evidence, _ in waiting_observations(job.source, user, record.sha256):
            waiting_by_asset.setdefault(sidecar.result.get("target_asset_id"), []).append(evidence)
    for binding in allowed:
        if Asset.get_for_api(binding.asset_id, user.organization)[1] != 200:
            continue
        captures = db.session.scalars(
            db.select(DiscoveryObservation)
            .filter_by(asset_id=binding.asset_id, source=job.source)
            .order_by(DiscoveryObservation.observed_at.desc())
        ).all()
        relevant = [c.evidence for c in captures if not scopes or c.digest == data.get("evidence_digest")]
        if defer_observation:
            relevant = [scopes[0].model_dump(mode="json")]
        relevant.extend(e for e in waiting_by_asset.get(binding.asset_id, []) if e["key"] == binding.key)
        exact_captures = [e for e in relevant if e.get("source_sha256") == record.sha256]
        if any(contradicts_image(image, evidence) for evidence in exact_captures):
            incompatible.add(binding.key)
            continue
        if exact_captures:
            candidates.append((binding, "exact snapshot"))
        elif image and relevant and relevant[0].get("image_id") == image and not relevant[0].get("source_sha256"):
            candidates.append((binding, "image inventory"))
    allowed = [b for b in allowed if b.key not in incompatible]
    if len(candidates) != 1:
        remembered = [
            (b, "analyst selection")
            for b in allowed
            if b.link.get("basis") == "analyst selection"
            and b.link.get("sha256") == record.sha256
            and Asset.get_for_api(b.asset_id, user.organization)[1] == 200
        ]
        if len(remembered) == 1:
            candidates = remembered
    if job.result.get("reason") == "replacement" and choice.get("expected_sha256"):
        candidates = [
            (b, job.result["basis"])
            for b in allowed
            if b.key == job.result["scope"] and Asset.get_for_api(b.asset_id, user.organization)[1] == 200
        ]
    selected = choice.get("scope")
    if selected:
        if job.result.get("reason") != "scope" or selected not in [o["key"] for o in job.result.get("options", [])]:
            raise SbomImportError("The selected scope is unavailable.", 409)
        candidates = [
            (b, "analyst selection") for b in allowed if b.key == selected and Asset.get_for_api(b.asset_id, user.organization)[1] == 200
        ]
    if len(candidates) != 1:
        options = [b for b, _ in candidates] or allowed
        job.result = {
            **result,
            "state": "review",
            "reason": "scope",
            "message": "Choose the scope for this inventory or import matching discovery.",
            "options": [{"key": b.key, "id": b.asset_id} for b in options if Asset.get_for_api(b.asset_id, user.organization)[1] == 200],
        }
        return None
    binding, basis = candidates[0]
    asset = db.session.get(Asset, binding.asset_id, with_for_update=True)
    previous = current_import(binding.asset_id)
    changed = False
    if choice.get("expected_sha256") and (not previous or previous.sha256 != choice["expected_sha256"]):
        job.result = {
            **result,
            "state": "review",
            "reason": "replacement",
            "scope": binding.key,
            "basis": basis,
            "expected_sha256": previous.sha256 if previous else "",
            "message": "The asset inventory changed since review. Confirm the current replacement.",
        }
        return None
    if previous and previous.sha256 == record.sha256:
        if previous.id != record.id:
            db.session.delete(record)
            upload.import_id = previous.id
    else:
        if previous:
            before, after = previous.summary.get("generated_at"), record.summary.get("generated_at")
            try:
                older = bool(before and after and datetime.fromisoformat(after) < datetime.fromisoformat(before))
            except (ValueError, TypeError):
                older = True
            if (older or previous.findings and not record.summary.get("vulnerabilities_supplied")) and (
                job.result.get("reason") != "replacement" or choice.get("expected_sha256") != previous.sha256
            ):
                job.result = {
                    **result,
                    "state": "review",
                    "reason": "replacement",
                    "basis": basis,
                    "scope": binding.key,
                    "expected_sha256": previous.sha256,
                    "message": "This inventory is older or would clear reported findings. Confirm replacement.",
                }
                return None
        asset, changed = apply_snapshot(
            record.id,
            user,
            create=None,
            asset_id=binding.asset_id,
            expected_sha256=previous.sha256 if previous else None,
            enable_cve_matching=True,
            discovery=True,
            enable_software_matching=True,
        )
    if not (binding.link.get("sha256") == record.sha256 and binding.link.get("basis") == "exact snapshot"):
        binding.link = {"sha256": record.sha256, "basis": basis, "image_id": image}
    if not observed:
        result["assets"] = [{"id": binding.asset_id, "name": binding.key}]
    result["inventory_asset_id"] = binding.asset_id
    job.result = result
    if pending:
        pending.result = result
    if defer_observation:
        record_observation(binding, scopes[0], data["evidence_digest"])
    attach_waiting_observations(binding, user, record.sha256, previous if previous and previous.sha256 == record.sha256 else record)
    return asset if changed else None
