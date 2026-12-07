from flask import request
from flask.views import MethodView
from flask_jwt_extended import current_user
from models.asset_terrain import KEY_TERRAIN_TAG, Coordinates, ServingLinkInput, TerrainFilters
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from core.managers.auth_manager import auth_required
from core.managers.db_manager import db
from core.model.asset import Asset, AssetLocation, AssetServingLink, AssetTag
from core.service.asset_terrain import terrain_overview
from core.service.cache_invalidation import invalidate_frontend_cache_on_success


class Terrain(MethodView):
    @auth_required("ASSETS_ACCESS")
    def get(self, geography: bool):
        try:
            filters = TerrainFilters.model_validate(request.args.to_dict())
        except ValidationError:
            return {"error": "Invalid asset filters or page size."}, 400
        return terrain_overview(current_user, filters, geography).model_dump(mode="json"), 200


@auth_required("ASSETS_CREATE")
def edit_terrain(asset_id: str, location: bool):
    accessible = Asset.accessible_query(current_user.organization).where(Asset.id == asset_id)
    if db.session.scalar(accessible.with_only_columns(Asset.id).with_for_update(of=Asset)) is None:
        return {"error": "Asset not found."}, 404
    insert = pg_insert if db.engine.dialect.name == "postgresql" else sqlite_insert
    if location:
        if request.method == "DELETE":
            statement = db.delete(AssetLocation).where(AssetLocation.asset_id == asset_id)
        else:
            try:
                point = Coordinates.model_validate(request.get_json(silent=True))
            except ValidationError:
                return {"error": "Enter a latitude from −90 to 90 and a longitude from −180 to 180."}, 400
            values = point.model_dump()
            statement = (
                insert(AssetLocation).values(asset_id=asset_id, **values).on_conflict_do_update(index_elements=["asset_id"], set_=values)
            )
    elif request.method == "DELETE":
        statement = db.delete(AssetTag).where(AssetTag.asset_id == asset_id, AssetTag.name == KEY_TERRAIN_TAG)
    else:
        statement = (
            insert(AssetTag).values(asset_id=asset_id, name=KEY_TERRAIN_TAG).on_conflict_do_nothing(index_elements=["asset_id", "name"])
        )
    db.session.execute(statement)
    db.session.commit()
    if not location:
        invalidate_frontend_cache_on_success(200, models=("asset",), object_ids={"asset": asset_id})
    return {}, 200


@auth_required("ASSETS_CREATE")
def asset_serving_link(asset_id: str, upstream_id: str):
    if asset_id == upstream_id:
        return {"error": "Select a different upstream asset."}, 400
    accessible = Asset.accessible_query(current_user.organization).where(Asset.id.in_((asset_id, upstream_id)))
    if len(db.session.scalars(accessible.with_only_columns(Asset.id).order_by(Asset.id).with_for_update(of=Asset)).all()) != 2:
        return {"error": "Asset not found."}, 404
    keys = {"organization_id": current_user.organization.id, "asset_id": asset_id, "upstream_id": upstream_id}
    if request.method == "DELETE":
        statement = db.delete(AssetServingLink).filter_by(**keys)
    else:
        try:
            values = ServingLinkInput.model_validate(request.get_json(silent=True)).model_dump()
        except ValidationError:
            return {"error": "Invalid serving link."}, 400
        insert = pg_insert if db.engine.dialect.name == "postgresql" else sqlite_insert
        statement = insert(AssetServingLink).values(**keys, **values).on_conflict_do_update(index_elements=list(keys), set_=values)
    db.session.execute(statement)
    db.session.commit()
    return {}, 200


def initialize(app, base_route):
    app.add_url_rule(
        f"{base_route}/assets/<string:asset_id>/serving-links/<string:upstream_id>", view_func=asset_serving_link, methods=["PUT", "DELETE"]
    )
    overview = Terrain.as_view("asset_terrain")
    for path in ("topology", "geography"):
        app.add_url_rule(
            f"{base_route}/assets/{path}", view_func=overview, endpoint=f"assets_{path}", defaults={"geography": path == "geography"}
        )
    for path in ("key-terrain", "location"):
        app.add_url_rule(
            f"{base_route}/assets/<string:asset_id>/{path}",
            view_func=edit_terrain,
            endpoint="asset_" + path.replace("-", "_"),
            methods=["PUT", "DELETE"],
            defaults={"location": path == "location"},
        )
