import hashlib
import json
from typing import Any

from flask import request
from flask_jwt_extended import get_jwt_identity
from models.base import T, TaranisBaseModel
from models.cache_contract import CACHE_DEFAULT_LIST_SUFFIX, build_model_pattern
from models.dashboard import CoreHealth
from pydantic import ValidationError
from requests import Response

from frontend.cache import cache
from frontend.cache_models import CacheObject, PagingData
from frontend.config import Config
from frontend.core_api import CoreApi
from frontend.log import logger


CACHE_INVALIDATION_ENDPOINT = "/admin/cache/invalidate"
CACHE_INVALIDATION_MODE_ALL = "all"
CACHE_INVALIDATION_MODE_MODEL = "model"
CACHE_INVALIDATION_FIELD_MODEL = "model"
CACHE_INVALIDATION_FIELD_OBJECT_ID = "object_id"


class DataPersistenceLayer:
    def __init__(self, jwt_token=None):
        self.jwt_token = jwt_token or self.get_jwt_from_request()
        self.api = CoreApi(jwt_token=self.jwt_token)

    def get_cache_username(self) -> str:
        try:
            identity = get_jwt_identity()
        except RuntimeError:
            identity = None
        return str(identity or "anonymous")

    @staticmethod
    def _make_filter_key(filter_data: Any) -> str:
        json_str = json.dumps(filter_data, sort_keys=True, separators=(",", ":"))
        return hashlib.md5(json_str.encode("utf-8")).hexdigest()

    def _build_list_cache_suffix(self, endpoint: str, paging_data: PagingData | None = None) -> str:
        payload = {
            "endpoint": endpoint,
            "paging": paging_data.model_dump(mode="json") if paging_data else {},
        }
        if payload["paging"] or endpoint:
            return self._make_filter_key(payload)
        return CACHE_DEFAULT_LIST_SUFFIX

    def _load_cached_object(
        self,
        cache_key: str,
        object_model: type[T],
        paging_data: PagingData | None = None,
        collection: bool = False,
    ) -> Any | None:
        cached_payload = cache.get(key=cache_key)
        if cached_payload is None:
            return None

        try:
            if collection:
                return self._build_cache_object(object_model, cached_payload, paging_data)
            if paging_data is None:
                return self._deserialize_object(object_model, cached_payload)
            return self._build_cache_object(object_model, cached_payload, paging_data)
        except AttributeError, TypeError, ValidationError:
            logger.exception(f"Failed to deserialize cached data for {cache_key}")
            cache.delete(cache_key)
            return None

    def _post_cache_invalidation(
        self,
        mode: str,
        model: str | None = None,
        object_id: str | None = None,
    ) -> Response:
        request_payload: dict[str, str] = {"mode": mode}
        if model is not None:
            request_payload[CACHE_INVALIDATION_FIELD_MODEL] = model
        if object_id is not None:
            request_payload[CACHE_INVALIDATION_FIELD_OBJECT_ID] = object_id
        return self.api.api_post(CACHE_INVALIDATION_ENDPOINT, json_data=request_payload)

    def get_jwt_from_request(self):
        return request.cookies.get(Config.JWT_ACCESS_COOKIE_NAME)

    def get_endpoint(self, object_model: type[TaranisBaseModel] | TaranisBaseModel) -> str:
        return object_model._core_endpoint

    def get_first(self, object_model: type[T]) -> T | None:
        objects = self.get_objects(object_model).items
        return None if len(objects) < 1 else objects[0]

    @staticmethod
    def _normalize_collection_payload(result: dict[str, Any] | list[dict[str, Any]]) -> dict[str, Any]:
        if isinstance(result, list):
            return {"items": result, "total_count": len(result)}
        return result

    def make_list_cache_key(self, object_model: type[T], endpoint: str, paging_data: PagingData | None = None) -> str:
        suffix = self._build_list_cache_suffix(endpoint, paging_data)
        return cache.model_list_key(self.get_cache_username(), object_model._model_name, suffix)

    def make_detail_cache_key(self, object_model: type[T], object_id: str | None = None) -> str:
        return cache.model_detail_key(self.get_cache_username(), object_model._model_name, object_id)

    @staticmethod
    def _deserialize_object(object_model: type[T], payload: dict[str, Any]) -> T:
        return object_model(**payload)

    def _build_cache_object(self, object_model: type[T], result: dict[str, Any], paging_data: PagingData | None) -> CacheObject[T]:
        items = result.get("items", [])
        result_object = [object_model(**object_data) for object_data in items]
        total_count = result.get("total_count", result.get("counts", {}).get("total_count", len(result_object)))
        links = result.get("_links", {})
        return CacheObject(
            result_object,
            total_count=total_count,
            limit=paging_data.limit if paging_data and paging_data.limit else 20,
            page=paging_data.page if paging_data and paging_data.page else 1,
            order=paging_data.order if paging_data and paging_data.order else "",
            query_params=paging_data.query_params if paging_data else {},
            links=links,
        )

    def get_object(self, object_model: type[T], object_id: str | None = None, use_cache: bool = True) -> T | None:
        endpoint = self.get_endpoint(object_model)
        cache_key = self.make_detail_cache_key(object_model, object_id)
        cached_object = self._load_cached_object(cache_key, object_model) if use_cache else None
        if cached_object is not None:
            logger.debug(f"Cache hit for {cache_key}")
            return cached_object

        path = endpoint if object_id is None else f"{endpoint}/{object_id}"
        result = self.api.api_get(path)
        if isinstance(result, dict):
            cache_object = object_model(**result)
            if use_cache:
                cache.set(key=cache_key, value=cache_object.model_dump(mode="json"), timeout=getattr(object_model, "_cache_timeout", None))
            return cache_object
        logger.warning(f"Failed to fetch object from: {endpoint}")
        return None

    def get_required_object(self, object_model: type[T], object_id: str | None = None, params: dict | None = None) -> T:
        """Read a typed response envelope, preserving HTTP failures and query-specific cache identity."""
        path = self.get_endpoint(object_model)
        if object_id is not None:
            path = f"{path}/{object_id}"
        cache_key = self.make_detail_cache_key(object_model, self._make_filter_key([path, params or {}]))
        cached = None
        etag = None
        if entry := cache.get(cache_key):
            try:
                cached = object_model.model_validate(entry["value"])
                if not getattr(object_model, "_cache_revalidate", False):
                    return cached
                etag = entry.get("etag")
            except KeyError, TypeError, ValidationError:
                cache.delete(cache_key)

        response = self.api.api_get_response(path, params=params, etag=etag)
        if response.status_code == 304 and etag and cached is not None:
            return cached
        response.raise_for_status()
        value = object_model.model_validate(response.json())
        cache.set(
            key=cache_key,
            value={"value": value.model_dump(mode="json"), "etag": response.headers.get("ETag")},
            timeout=getattr(object_model, "_cache_timeout", None),
        )
        return value

    def get_core_health(self) -> CoreHealth | None:
        cache_key = self.make_detail_cache_key(CoreHealth)
        cached_object = self._load_cached_object(cache_key, CoreHealth)
        if cached_object is not None:
            return cached_object

        result = self.api.get_health()
        if isinstance(result, dict):
            health = CoreHealth(**result)
            cache.set(key=cache_key, value=health.model_dump(mode="json"), timeout=CoreHealth._cache_timeout)
            return health
        logger.warning(f"Failed to fetch object from: {CoreHealth._core_endpoint}")
        return None

    def invalidate_cache(self, suffix: str | None = None) -> Response:
        if not suffix:
            return self._post_cache_invalidation(CACHE_INVALIDATION_MODE_ALL)
        return self._post_cache_invalidation(CACHE_INVALIDATION_MODE_MODEL, model=suffix)

    def invalidate_cache_by_object(self, object_model: TaranisBaseModel | type[TaranisBaseModel]) -> Response:
        return self._post_cache_invalidation(CACHE_INVALIDATION_MODE_MODEL, model=object_model._model_name)

    def invalidate_cache_by_object_id(self, object_model: TaranisBaseModel | type[TaranisBaseModel], object_id: str) -> Response:
        return self._post_cache_invalidation(
            CACHE_INVALIDATION_MODE_MODEL,
            model=object_model._model_name,
            object_id=object_id,
        )

    def invalidate_model_cache_locally(self, object_model: TaranisBaseModel | type[TaranisBaseModel], _object_id: str | None = None) -> int:
        pattern = build_model_pattern(Config.CACHE_KEY_PREFIX, object_model._model_name)
        return sum(cache.delete(key) for key in cache.scan_keys(pattern))

    def get_objects_by_endpoint(self, object_model: type[T], endpoint: str, paging_data: PagingData | None = None) -> CacheObject[T]:
        cache_key = self.make_list_cache_key(object_model, endpoint, paging_data)
        cached_payload = self._load_cached_object(cache_key, object_model, paging_data, collection=True)
        if cached_payload is not None:
            logger.debug(f"Cache hit for {cache_key}")
            return cached_payload

        result = self.api.api_get(endpoint, paging_data.query_params if paging_data else None)
        if isinstance(result, (dict, list)):
            return self._cache_and_paginate_objects(
                self._normalize_collection_payload(result),
                object_model,
                endpoint,
                paging_data,
            )
        raise ValueError(f"Failed to fetch {object_model._model_name} from: {endpoint}")

    def get_objects(self, object_model: type[T], paging_data: PagingData | None = None, use_cache: bool = True) -> CacheObject[T]:
        if paging_data is None:
            paging_data = PagingData().set_fetch_all()
        endpoint = self.get_endpoint(object_model)
        cache_key = self.make_list_cache_key(object_model, endpoint, paging_data)
        cached_payload = self._load_cached_object(cache_key, object_model, paging_data, collection=True) if use_cache else None
        if cached_payload is not None:
            logger.debug(f"Cache hit for {cache_key}")
            return cached_payload

        result = self.api.api_get(endpoint, paging_data.query_params if paging_data else None)
        if isinstance(result, (dict, list)):
            if not use_cache:
                return self._build_cache_object(object_model, self._normalize_collection_payload(result), paging_data)
            return self._cache_and_paginate_objects(
                self._normalize_collection_payload(result),
                object_model,
                endpoint,
                paging_data,
            )
        raise ValueError(f"Failed to fetch {object_model._model_name} from: {endpoint}")

    def _cache_and_paginate_objects(
        self,
        result: dict[str, Any],
        object_model: type[T],
        endpoint: str,
        paging_data: PagingData | None,
    ) -> CacheObject[T]:
        cache_object = self._build_cache_object(object_model, result, paging_data)
        timeout = getattr(object_model, "_cache_timeout", cache_object.timeout)
        timeout = int(timeout) if timeout is not None else None
        logger.debug(f"Adding {len(cache_object)} items from {endpoint} to cache with timeout: {timeout}")
        cache.set(key=self.make_list_cache_key(object_model, endpoint, paging_data), value=result, timeout=timeout)
        return cache_object

    def store_object(self, object) -> Response:
        store_object = object.model_dump(mode="json")
        return self.api.api_post(object._core_endpoint, json_data=store_object)

    def delete_object(self, object_model: type[TaranisBaseModel], object_id: str, params: dict[str, Any] | None = None) -> Response:
        endpoint = self.get_endpoint(object_model)
        return self.api.api_delete(f"{endpoint}/{object_id}", params=params)

    def update_object(self, object: TaranisBaseModel | type[TaranisBaseModel], object_id: str) -> Response:
        endpoint = self.get_endpoint(object)
        payload = {} if isinstance(object, type) else object.model_dump(mode="json")
        if getattr(object, "_parameter_patch", False):
            return self.api.api_patch(f"{endpoint}/{object_id}", json_data=payload)
        return self.api.api_put(f"{endpoint}/{object_id}", json_data=payload)
