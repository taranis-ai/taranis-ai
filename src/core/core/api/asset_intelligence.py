"""Organization-shared software rules, installation choices and historical asset scans."""

from collections import defaultdict

from flask import request
from flask.views import MethodView
from flask_jwt_extended import current_user
from models.asset_intelligence import MatchRunInput, TriggerCreate, TriggerInput, TriggerSelection
from pydantic import ValidationError
from sqlalchemy import func
from sqlalchemy.orm import selectinload

from core.managers.auth_manager import api_key_required, auth_required
from core.managers.db_manager import db
from core.model.asset import Asset
from core.model.asset_intelligence import AssetArticleMatch, AssetMatchRun, AssetTrigger, SoftwareMatchRule
from core.model.asset_sbom import AssetSbomComponent
from core.service.asset_intelligence import (
    add_shared_rule,
    asset_components,
    asset_triggers,
    install_triggers,
    lock_rule_catalog,
    scan_batch,
    start_match_run,
)
from core.service.asset_sbom import accessible_asset, current_import


TRIGGERS_PER_PAGE = 50


def trigger_response(trigger: AssetTrigger, group: list[AssetTrigger] | None = None) -> dict:
    component = trigger.component.inventory
    group = group or [trigger]
    return {
        "id": trigger.id,
        "rule_id": trigger.rule_id,
        "can_edit_rule": trigger.rule.organization_id == current_user.organization.id,
        "component_id": trigger.component_id,
        "component": component["name"],
        "version": component["version"],
        "versions": sorted({t.component.inventory["version"] for t in group}),
        "component_ids": [t.component_id for t in group],
        "purl": component["purl"],
        "has_cpe": bool(component["cpes"]),
        "phrase": trigger.rule.phrase,
        "context": trigger.rule.context,
        "enabled": trigger.enabled,
        "sources": trigger.rule.sources,
    }


def editable_inventory(asset_id):
    if "ASSETS_ACCESS" not in current_user.get_permissions() or not Asset.lock_for_update(asset_id, current_user.organization):
        return None
    record = current_import(asset_id)
    if not record or record.organization_id != current_user.organization_id:
        return None
    lock_rule_catalog(record.organization_id)
    return record


def clear_matches(trigger_ids):
    db.session.execute(
        db.delete(AssetArticleMatch).where(AssetArticleMatch.trigger_id.in_(trigger_ids)).execution_options(synchronize_session=False)
    )


def run_response(run: AssetMatchRun) -> dict:
    return {"id": run.id, "status": run.status, "days": run.days, "processed": run.processed, "error": run.error}


class AssetTriggers(MethodView):
    @auth_required("ASSETS_ACCESS")
    def get(self, asset_id: str):
        if not (asset := accessible_asset(asset_id, current_user)):
            return {"error": "Asset not found."}, 404
        query = asset_triggers(asset_id).where(SoftwareMatchRule.organization_id == current_user.organization_id)
        keys = query.with_only_columns(SoftwareMatchRule.phrase, AssetTrigger.rule_id).distinct()
        if component_id := request.args.get("component_id"):
            keys = keys.where(AssetTrigger.component_id == component_id)
        if search := request.args.get("search", "").strip():
            keys = keys.where(SoftwareMatchRule.phrase.icontains(search, autoescape=True))
        if request.args.get("enabled") in ("true", "false"):
            keys = keys.where(AssetTrigger.enabled == (request.args["enabled"] == "true"))
        total = db.session.scalar(db.select(func.count()).select_from(keys.subquery())) or 0
        pages = max(1, (total + TRIGGERS_PER_PAGE - 1) // TRIGGERS_PER_PAGE)
        page = min(pages, max(1, request.args.get("page", 1, type=int)))
        keys = keys.order_by(SoftwareMatchRule.phrase, AssetTrigger.rule_id).offset((page - 1) * TRIGGERS_PER_PAGE).limit(TRIGGERS_PER_PAGE)
        rule_ids = [row.rule_id for row in db.session.execute(keys)]
        groups = defaultdict(list)
        for trigger in db.session.scalars(
            query.where(AssetTrigger.rule_id.in_(rule_ids)).options(selectinload(AssetTrigger.component)).order_by(AssetTrigger.id)
        ):
            groups[trigger.rule_id].append(trigger)
        items = [trigger_response(groups[key][0], groups[key]) for key in rule_ids]
        can_generate = not total and current_import(asset_id) is not None and not db.session.scalar(query.limit(1))
        return {"asset_name": asset.name, "can_generate": can_generate, "items": items, "page": page, "pages": pages, "total": total}, 200

    @auth_required("ASSETS_CREATE")
    def post(self, asset_id: str):
        if not editable_inventory(asset_id):
            return {"error": "Asset not found."}, 404
        try:
            data = TriggerCreate.model_validate(request.get_json(silent=True))
        except ValidationError:
            return {"error": "Provide a component, a phrase up to 200 characters and at most 10 context phrases."}, 400
        component = db.session.scalar(asset_components(asset_id).where(AssetSbomComponent.id == data.component_id))
        if not component:
            return {"error": "Component not found in this asset."}, 404
        triggers = add_shared_rule(asset_id, component, data, current_user.organization_id)
        if not triggers:
            return {"error": "A rule with this phrase and context already exists for this package."}, 409
        db.session.commit()
        return trigger_response(triggers[0], triggers), 201


class AssetTriggerEdit(MethodView):
    @auth_required("ASSETS_CREATE")
    def put(self, asset_id: str, trigger_id: str):
        if not editable_inventory(asset_id):
            return {"error": "Asset not found."}, 404
        query = asset_triggers(asset_id)
        rule_id = db.session.scalar(query.with_only_columns(AssetTrigger.rule_id).where(AssetTrigger.id == trigger_id))
        group = list(db.session.scalars(query.where(AssetTrigger.rule_id == rule_id).options(selectinload(AssetTrigger.component))))
        if not group:
            return {"error": "Trigger not found."}, 404
        try:
            data = TriggerInput.model_validate(request.get_json(silent=True))
        except ValidationError:
            return {"error": "Provide a phrase up to 200 characters and at most 10 context phrases."}, 400
        for trigger in group:
            trigger.enabled = data.enabled
        rule = group[0].rule
        if rule.phrase != data.phrase or rule.context != data.context:
            rule.phrase, rule.context = data.phrase, data.context
            if "analyst" not in rule.sources:
                rule.sources = [*rule.sources, "analyst"]
            clear_matches(db.select(AssetTrigger.id).where(AssetTrigger.rule_id == rule.id))
        elif not data.enabled:
            clear_matches([t.id for t in group])
        db.session.commit()
        return trigger_response(group[0], group), 200


class AssetTriggerSelection(MethodView):
    @auth_required("ASSETS_CREATE")
    def post(self, asset_id: str):
        if not editable_inventory(asset_id):
            return {"error": "Asset not found."}, 404
        try:
            data = TriggerSelection.model_validate(request.get_json(silent=True))
        except ValidationError:
            return {"error": "Select between 1 and 100 triggers and whether to enable them."}, 400
        query = asset_triggers(asset_id)
        selected = query.with_only_columns(AssetTrigger.rule_id).where(AssetTrigger.id.in_(data.trigger_ids))
        rule_ids = db.session.scalars(selected).all()
        if len(rule_ids) != len(set(data.trigger_ids)):
            return {"error": "A selected trigger does not belong to this asset."}, 404
        ids = query.with_only_columns(AssetTrigger.id).where(AssetTrigger.rule_id.in_(rule_ids))
        db.session.execute(
            db.update(AssetTrigger).where(AssetTrigger.id.in_(ids)).values(enabled=data.enabled).execution_options(synchronize_session=False)
        )
        if not data.enabled:
            clear_matches(ids)
        db.session.commit()
        return {"message": "Selected triggers updated."}, 200


class AssetTriggerSuggestions(MethodView):
    @auth_required("ASSETS_CREATE")
    def post(self, asset_id: str):
        if not (record := editable_inventory(asset_id)):
            return {"error": "SBOM inventory not found."}, 404
        if not db.session.scalar(asset_triggers(asset_id).limit(1)):
            install_triggers(record, None, False)
            db.session.commit()
        return {"message": "Review the suggestions and enable the desired triggers."}, 200


class AssetMatchRuns(MethodView):
    @auth_required("ASSETS_ACCESS")
    def get(self, asset_id: str):
        if not {"ASSESS_ACCESS", "ASSETS_ACCESS"}.issubset(current_user.get_permissions()):
            return {"error": "Intelligence access is required."}, 403
        if not accessible_asset(asset_id, current_user):
            return {"error": "Asset not found."}, 404
        run = db.session.scalar(
            db.select(AssetMatchRun)
            .filter_by(asset_id=asset_id, user_id=current_user.id)
            .order_by(AssetMatchRun.created.desc(), AssetMatchRun.id.desc())
            .limit(1)
        )
        return {"run": run_response(run) if run else None}, 200

    @auth_required("ASSETS_CREATE")
    def post(self, asset_id: str):
        if not {"ASSESS_ACCESS", "ASSETS_ACCESS"}.issubset(current_user.get_permissions()):
            return {"error": "Intelligence access is required."}, 403
        if not accessible_asset(asset_id, current_user):
            return {"error": "Asset not found."}, 404
        try:
            data = MatchRunInput.model_validate(request.get_json(silent=True))
        except ValidationError:
            return {"error": "Choose a collection lookback between 0 (all history) and 36500 days."}, 400
        if not db.session.scalar(
            asset_triggers(asset_id)
            .where(AssetTrigger.enabled.is_(True), SoftwareMatchRule.organization_id == current_user.organization_id)
            .limit(1)
        ):
            return {"error": "Enable at least one trigger before scanning."}, 400
        run = start_match_run(asset_id, current_user, data.days)
        if run.status == "FAILED":
            return {"error": run.error}, 503
        return run_response(run), 202


class AssetMatchBatch(MethodView):
    @api_key_required
    def post(self, run_id: str):
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return {"error": "Provide a JSON object."}, 400
        pending = db.session.get(AssetMatchRun, run_id)
        if pending:
            db.session.execute(db.update(Asset).where(Asset.id == pending.asset_id).values(name=Asset.name))
        run = db.session.scalar(db.select(AssetMatchRun).filter_by(id=run_id).with_for_update().execution_options(populate_existing=True))
        if not run:
            return {"error": "Matching run not found."}, 404
        if run.status not in ("COMPLETED", "FAILED", "SUPERSEDED"):
            if data.get("failed") is True:
                run.status, run.error = "FAILED", "The scan could not finish. Please start another scan."
            else:
                scan_batch(run)
            db.session.commit()
        return run_response(run), 200


def initialize(app, base_route: str):
    routes = {
        "triggers": AssetTriggers,
        "triggers/<string:trigger_id>": AssetTriggerEdit,
        "triggers/selection": AssetTriggerSelection,
        "triggers/suggestions": AssetTriggerSuggestions,
        "match-runs": AssetMatchRuns,
    }
    for suffix, view in routes.items():
        app.add_url_rule(f"{base_route}/assets/<string:asset_id>/{suffix}", view_func=view.as_view(view.__name__))
    app.add_url_rule(f"{base_route}/worker/asset-match-runs/<string:run_id>/batch", view_func=AssetMatchBatch.as_view("asset_match_batch"))
