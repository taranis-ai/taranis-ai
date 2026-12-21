import time
from typing import Any
from urllib.parse import urlencode

import niquests as requests
from models.product import WorkerProduct as Product
from models.task import BotPipelineStoriesRequest, TaskChangeNotice, TaskResult, TaskSubmission
from niquests.typing import MultiPartFilesAltType
from opentelemetry.propagate import inject
from pydantic import ValidationError
from rq import get_current_job

from worker.config import Config
from worker.http_client import http_request
from worker.log import logger


_MISSING_RESULT = object()
IconFile = dict[str, tuple[str, bytes | None]]


def build_task_result(
    message: str,
    reason: str | None = None,
    retryable: bool = False,
    data: Any = None,
) -> TaskResult:
    return TaskResult(
        message=message,
        reason=reason,
        retryable=retryable,
        data=data,
    )


def build_success_task_result(
    default_message: str,
    output: Any = _MISSING_RESULT,
    data: Any = _MISSING_RESULT,
    base_data: dict[str, Any] | None = None,
    result_key: str = "result",
    merge_dict_data: bool = True,
    retryable: bool = False,
    none_message: str | None = None,
) -> TaskResult:
    if output is not _MISSING_RESULT and data is not _MISSING_RESULT:
        raise ValueError("build_success_task_result accepts either output=... or data=..., not both")

    if data is not _MISSING_RESULT:
        return build_task_result(
            default_message,
            retryable=retryable,
            data=data,
        )

    normalized_data = dict(base_data or {})
    message = default_message

    if isinstance(output, dict):
        message_value = output.get("message")
        if message_value not in (None, ""):
            message = str(message_value)
        if merge_dict_data:
            normalized_data.update(output)
        else:
            normalized_data[result_key] = output
    elif output is None:
        message = none_message or default_message
        if base_data:
            normalized_data = dict(base_data)
    elif output is not _MISSING_RESULT:
        message = str(output)
        normalized_data[result_key] = output

    result_data = normalized_data if normalized_data else None

    return build_task_result(
        message,
        retryable=retryable,
        data=result_data,
    )


def build_failure_task_result(
    message: str,
    reason: str | None = None,
    retryable: bool = False,
    data: Any = None,
) -> TaskResult:
    return build_task_result(
        message,
        reason=reason,
        retryable=retryable,
        data=data,
    )


class CoreApi:
    def __init__(self):
        self.api_url = Config.TARANIS_CORE_URL
        self.api_key = Config.API_KEY
        self.headers = self.get_headers()
        self.verify = Config.SSL_VERIFICATION
        self.timeout = Config.REQUESTS_TIMEOUT

    def wait_until_ready(self) -> None:
        url = f"{self.api_url.rstrip('/')}/ready"
        while True:
            try:
                if http_request("GET", url=url, verify=self.verify, timeout=5).status_code == 200:
                    return
            except requests.exceptions.RequestException:
                pass
            logger.info("Waiting for Core readiness before consuming queued jobs")
            time.sleep(5)

    def get_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-type": "application/json"}

    def get_request_headers(self) -> dict[str, str]:
        headers = self.headers.copy()
        inject(headers)
        return headers

    def check_response(self, response: requests.Response, url: str):
        try:
            if response.ok:
                return response.json()
        except requests.exceptions.JSONDecodeError:
            logger.error(f"Call to {url} failed {response.status_code}: {response.text}")
        logger.error(f"Call to {url} failed {response.status_code}: {response.text}")
        return None

    def api_put(self, url: str, json_data=None):
        url = f"{self.api_url}{url}"
        if not json_data:
            json_data = {}
        response = http_request("PUT", url=url, headers=self.get_request_headers(), verify=self.verify, json=json_data, timeout=self.timeout)
        return self.check_response(response, url)

    def api_put_status(self, url: str, json_data=None) -> int | None:
        """Return the PUT status, or None on a request error, including a rejected redirect."""
        url = f"{self.api_url}{url}"
        try:
            response = http_request(
                "PUT", url=url, headers=self.get_request_headers(), verify=self.verify, json=json_data or {}, timeout=self.timeout
            )
        except requests.exceptions.RequestException:
            logger.exception(f"Call to {url} failed")
            return None
        if not response.ok:
            logger.error(f"Call to {url} failed {response.status_code}")
        return response.status_code

    def api_patch(self, url, json_data=None):
        url = f"{self.api_url}{url}"
        if not json_data:
            json_data = {}
        response = http_request(
            "PATCH", url=url, headers=self.get_request_headers(), verify=self.verify, json=json_data, timeout=self.timeout
        )
        return self.check_response(response, url)

    def api_post_response(self, url, json_data=None, timeout: float | None = None):
        url = f"{self.api_url}{url}"
        if not json_data:
            json_data = {}
        return http_request(
            "POST", url=url, headers=self.get_request_headers(), verify=self.verify, json=json_data, timeout=timeout or self.timeout
        )

    def api_post(self, url, json_data=None):
        return self.check_response(self.api_post_response(url, json_data), f"{self.api_url}{url}")

    def api_get(self, url: str, params=None):
        url = f"{self.api_url}{url}"
        if params:
            url += f"?{urlencode(params, doseq=True)}"
        response = http_request("GET", url=url, headers=self.get_request_headers(), verify=self.verify, timeout=self.timeout)
        return self.check_response(response, url)

    def api_delete(self, url: str):
        url = f"{self.api_url}{url}"
        response = http_request("DELETE", url=url, headers=self.get_request_headers(), verify=self.verify, timeout=self.timeout)
        return self.check_response(response, url)

    def notify_task_change(self, user_ids: list[str] | None = None) -> bool:
        """Send a bounded, best-effort invalidation without changing task outcomes."""
        try:
            notice = TaskChangeNotice(user_ids=list(dict.fromkeys(user_ids or [])))
            response = http_request(
                "POST",
                url=f"{self.api_url}/worker/tasks/changed",
                headers=self.get_request_headers(),
                verify=self.verify,
                json=notice.model_dump(mode="json"),
                timeout=1,
            )
            response.raise_for_status()
            return True
        except (requests.exceptions.RequestException, TypeError, ValueError) as exc:
            logger.warning(f"Could not notify Core that task views changed: {type(exc).__name__}")
            return False

    def submit_task_result(self, submission: TaskSubmission) -> dict | None:
        try:
            payload = submission.model_dump(mode="json", by_alias=True)
            payload["result"] = submission.result.model_dump(mode="json", exclude_none=False)
        except ValidationError as exc:
            logger.error(f"Invalid task payload: {exc}")
            return None
        return self.api_post("/tasks", payload)

    def save_task_result(
        self,
        job_id: str,
        task_name: str,
        status: str,
        user_id: str | None = None,
        name: str | None = None,
        worker_id: str | None = None,
        worker_type: str | None = None,
        result: Any = _MISSING_RESULT,
        **task_kwargs: Any,
    ) -> bool:
        """Persist task execution result to the Core task API.

        Returns True when persistence succeeds, otherwise False.
        """
        try:
            if result is not _MISSING_RESULT and task_kwargs:
                raise ValueError("save_task_result accepts either result=... or keyword result fields, not both")

            raw_task_result = task_kwargs if result is _MISSING_RESULT else result
            task_result_payload = (
                raw_task_result.model_dump(mode="json", exclude_none=False) if isinstance(raw_task_result, TaskResult) else raw_task_result
            )
            task_result = TaskResult.model_validate(task_result_payload)

            if user_id is None:
                user_id = self._get_current_job_user_id()

            if name is None:
                job = get_current_job()
                meta = getattr(job, "meta", None)
                if isinstance(meta, dict) and isinstance(meta.get("name"), str):
                    name = meta["name"]

            submission = TaskSubmission(
                id=job_id,
                name=name,
                task=task_name,
                user_id=user_id,
                worker_id=worker_id,
                worker_type=worker_type,
                result=task_result,
                status=status,
            )
            response = self.submit_task_result(submission)
            if not response:
                logger.warning(f"Failed to save task result for {job_id}")
                return False

            logger.debug(f"Saved task result for {task_name}: {status}")
            return True
        except ValidationError as exc:
            logger.error(f"Invalid task payload for {job_id}: {exc}")
            return False
        except (ValueError, requests.exceptions.RequestException) as exc:
            logger.error(f"Failed to save task result for {job_id}: {exc}")
            return False

    @staticmethod
    def _get_current_job_user_id() -> str | None:
        job = get_current_job()
        meta = getattr(job, "meta", None)
        if not isinstance(meta, dict):
            return None
        value = meta.get("user_id")
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None

    def get_all_osint_sources(self) -> list[dict] | None:
        """Get all OSINT sources from the Core API.

        Returns:
            List of source dictionaries, or None if the request fails
        """
        try:
            response = self.api_get("/worker/osint-sources")
            if response and "sources" in response:
                return response["sources"]
            return None
        except requests.exceptions.RequestException:
            logger.exception("Can't get all OSINT sources")
            return None

    def get_all_bots(self) -> list[dict] | None:
        """Get all bots from the Core API.

        Returns:
            List of bot dictionaries, or None if the request fails
        """
        try:
            response = self.api_get("/worker/bots")
            # API returns {"items": [...]} format
            if response and isinstance(response, dict) and "items" in response:
                return response["items"]
            # Fallback for direct list format (backwards compatibility)
            return response if response and isinstance(response, list) else None
        except requests.exceptions.RequestException:
            logger.exception("Can't get all bots")
            return None

    def get_cron_jobs(self) -> list[dict] | None:
        """Get all cron job configurations from the Core API.

        Returns:
            List of cron job configurations, or None if the request fails
        """
        try:
            response = self.api_get("/worker/cron-jobs")
            return response["cron_jobs"] if response and "cron_jobs" in response else None
        except requests.exceptions.RequestException:
            logger.exception("Can't get cron job configurations")
            return None

    def restore_queue_state(self) -> bool:
        try:
            return self.api_post("/worker/cron-jobs") is not None
        except requests.exceptions.RequestException:
            logger.exception("Can't restore queue runtime state")
            return False

    def cleanup_task_history(self) -> dict | None:
        url = f"{self.api_url}/worker/tasks/history/cleanup"
        try:
            response = http_request("POST", url=url, headers=self.get_request_headers(), verify=self.verify, json={}, timeout=self.timeout)
        except requests.exceptions.RequestException:
            logger.exception("Can't cleanup task history")
            return None
        if response.ok:
            return response.json()
        try:
            response_data = response.json()
        except requests.exceptions.JSONDecodeError:
            response_data = response.text
        status_code = response.status_code or 0
        return {
            "error": response_data.get("error", response.text) if isinstance(response_data, dict) else str(response_data),
            "reason": "core_http_error",
            "retryable": status_code >= 500,
            "data": {"status_code": status_code, "response": response_data},
        }

    def get_bot_config(self, bot_id: str) -> dict | None:
        try:
            return self.api_get(f"/worker/bots/{bot_id}")
        except requests.exceptions.RequestException:
            logger.exception("Can't get Bot Config")
            return None

    def get_osint_source(self, source_id: str) -> dict | None:
        return self.api_get(f"/worker/osint-sources/{source_id}")

    def get_connector_config(self, connector_id: str) -> dict | None:
        return self.api_get(f"/worker/connectors/{connector_id}")

    def get_image(self, image_id: str, max_tlp: str) -> bytes:
        response = http_request(
            "GET",
            url=f"{self.api_url}/worker/images/{image_id}",
            params={"image_max_tlp": max_tlp},
            headers=self.get_request_headers(),
            verify=self.verify,
            timeout=self.timeout,
        )
        response.raise_for_status()
        if not response.content:
            raise ValueError("Stored image is empty")
        return response.content

    def get_product(self, product_id: str) -> dict | None:
        return self.api_get(f"/worker/products/{product_id}")

    def get_product_render(self, product_id: str) -> Product | None:
        try:
            url = f"{self.api_url}/worker/products/{product_id}/render"
            response = http_request("GET", url=url, headers=self.get_request_headers(), verify=self.verify, timeout=self.timeout)
            if not response.ok:
                logger.error(f"Call to {url} failed {response.status_code}")
                return None
            mime_type = response.headers.get("Content-Type", "")
            if isinstance(mime_type, bytes):
                mime_type = mime_type.decode()
            return Product(data=response.content, mime_type=mime_type)
        except (requests.exceptions.RequestException, UnicodeDecodeError, ValidationError):
            logger.exception("Can't get Product Render")
            return None

    def publish_product_to_taranis(self, product_id: str) -> dict | None:
        return self.api_post(f"/worker/products/{product_id}/publish")

    def get_publisher(self, publisher_id: str) -> dict | None:
        return self.api_get(f"/worker/publishers/{publisher_id}")

    def get_template(self, presenter_id: str) -> str | None:
        url = f"{self.api_url}/worker/presenters/{presenter_id}"
        response = http_request("GET", url=url, headers=self.get_request_headers(), verify=self.verify, timeout=self.timeout)
        return response.text if response.ok else None

    def get_word_list(self, word_list_id: str) -> dict | None:
        return self.api_get(
            url=f"/worker/word-list/{word_list_id}",
        )

    def update_word_list(self, word_list_id: str, content: str | dict | list, content_type: str) -> dict | None:
        """Update a word list with new content.

        Args:
            word_list_id: ID of the word list to update
            content: The content to upload (text/csv string or json list/dict)
            content_type: MIME type of the content ('text/csv' or 'application/json')

        Returns:
            Response from the API or None on failure
        """
        try:
            url = f"{self.api_url}/worker/word-list/{word_list_id}"
            headers = {**self.get_request_headers(), "Content-Type": content_type}

            if content_type == "application/json":
                response = http_request("PUT", url=url, headers=headers, json=content, verify=self.verify, timeout=self.timeout)
            elif content_type == "text/csv":
                response = http_request(
                    "PUT",
                    url=url,
                    headers=headers,
                    data=content.encode("utf-8") if isinstance(content, str) else content,
                    verify=self.verify,
                    timeout=self.timeout,
                )
            else:
                logger.error(f"Unsupported content type: {content_type}")
                return None

            return self.check_response(response, url)
        except requests.exceptions.RequestException as e:
            logger.exception(f"Failed to update word list {word_list_id}: {e}")
            return None

    def get_stories(self, filter_dict: dict) -> list | None:
        return self.api_get("/worker/stories", params=filter_dict) or []

    def get_pipeline_stories(self, filters: dict[str, dict]) -> dict | None:
        payload = BotPipelineStoriesRequest(filters=filters)
        return self.api_post("/worker/bot-pipeline/stories", payload.model_dump(mode="json"))

    def get_tags(self) -> dict | None:
        return self.api_get("/worker/tags")

    def get_words_for_tagging_bot(self) -> dict | None:
        try:
            return self.api_get(url="/worker/word-lists?usage=4&with_entries=true")
        except requests.exceptions.RequestException:
            return None

    def get_iocs(self, iocs: list[dict[str, str]]) -> dict[str, Any] | None:
        try:
            return self.api_post(url="/worker/iocs", json_data={"iocs": iocs})
        except requests.exceptions.RequestException:
            logger.exception("Can't get IOCs")
            return None

    def update_news_item(self, news_id: str, data) -> dict | None:
        try:
            return self.api_put(url=f"/bots/news-item/{news_id}", json_data=dict(data))
        except (TypeError, ValueError, requests.exceptions.RequestException):
            return None

    def update_story(self, story_id: str, data: dict) -> dict | None:
        try:
            return self.api_put(url=f"/bots/story/{story_id}", json_data=dict(data))
        except requests.exceptions.RequestException:
            return None

    def update_news_item_attributes(self, news_id: str, attributes) -> dict | None:
        try:
            payload = {"attributes": attributes} if not isinstance(attributes, dict) else dict(attributes)
            return self.api_put(url=f"/bots/news-item/{news_id}/attributes", json_data=payload)
        except (TypeError, ValueError, requests.exceptions.RequestException):
            return None

    def update_story_attributes(self, story_id: str, attributes: list[dict]) -> dict | None:
        """Patch story attributes

        Example:

        update_story_attributes("story_id", [{"key": "key1", "value": "value1"}, {"key": "key2", "value": "value2"}])

        """
        try:
            return self.api_patch(url=f"/bots/story/{story_id}/attributes", json_data={"attributes": attributes})
        except requests.exceptions.RequestException:
            return None

    def run_post_collection_bots(self, source_id, story_ids: list[str]) -> dict | None:
        try:
            return self.api_put(
                "/worker/post-collection-bots",
                json_data={
                    "source_id": source_id,
                    "user_id": self._get_current_job_user_id(),
                    "story_ids": story_ids,
                },
            )
        except Exception:
            # Publication has committed. Dispatch errors, including RQ timeouts, must preserve its result.
            logger.exception("Can't run Post Collection Bots")
            return None

    def update_osint_source_icon(self, osint_source_id: str, icon: IconFile) -> dict[str, Any] | None:
        try:
            file_entry = icon.get("file")
            if file_entry is None:
                logger.warning(f"Skipping empty icon upload for OSINT source {osint_source_id}")
                return None
            filename, content = file_entry
            if not content:
                logger.warning(f"Skipping empty icon upload for OSINT source {osint_source_id}")
                return None
            url = f"{self.api_url}/worker/osint-sources/{osint_source_id}/icon"
            headers = self.get_request_headers()
            headers.pop("Content-type", None)
            files: MultiPartFilesAltType = {"file": (filename, content)}
            return self.check_response(
                http_request("PUT", url=url, files=files, headers=headers, verify=self.verify, timeout=self.timeout), url
            )
        except (TypeError, ValueError, requests.exceptions.RequestException):
            return None

    def news_items_grouping(self, data):
        try:
            response = http_request(
                "PUT",
                f"{self.api_url}/bots/stories/group",
                json=data,
                headers=self.get_request_headers(),
                timeout=self.timeout,
            )
            return response.status_code
        except requests.exceptions.RequestException:
            return None

    def news_items_grouping_multiple(self, data):
        try:
            response = http_request(
                "PUT",
                f"{self.api_url}/bots/stories/group-multiple",
                json=data,
                headers=self.get_request_headers(),
                timeout=self.timeout,
            )
            return response.status_code
        except requests.exceptions.RequestException:
            return None

    def _post_collection_batch(self, path: str, items: list[dict], error: str) -> dict:
        # Even a failed batch can report stories already committed by Core.
        try:
            response = http_request(
                "POST",
                url=f"{self.api_url}{path}",
                headers=self.get_request_headers(),
                verify=self.verify,
                json=items,
                timeout=self.timeout,
            )
            result = response.json()
        except requests.exceptions.RequestException:
            raise RuntimeError(error) from None
        if not isinstance(result, dict):
            raise TypeError(error)
        if not response.ok:
            result["error"] = error
        return result

    def add_news_items(self, news_items: list[dict], defer_images: bool = False) -> dict:
        path = "/worker/news-items/prepare" if defer_images else "/worker/news-items"
        return self._post_collection_batch(path, news_items, "Cannot add news items")

    def add_or_update_story(self, story: dict):
        """
        Add or update a story.
        If a story has a conflict flag, you might route it to a separate endpoint.
        """
        try:
            return self.api_post(
                url="/worker/stories",
                json_data=story,
            )
        except requests.exceptions.RequestException:
            logger.exception("Cannot add or update story.")
            return None

    def add_or_update_for_misp(self, stories: list[dict]) -> dict:
        return self._post_collection_batch("/worker/misp/stories", stories, "Cannot import MISP stories")
