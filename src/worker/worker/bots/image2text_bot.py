import time
from io import BytesIO
from itertools import batched
from urllib.parse import quote

from models.news_image import MAX_DESCRIPTION_LENGTH
from models.task import FAILURE_MESSAGES
from models.types import TLPLevel
from niquests import Response, Session
from niquests.exceptions import RequestException
from PIL import Image
from rq import Retry

from worker.bot_api import BotServiceUnavailableError
from worker.bots.base_bot import BaseBot
from worker.bots.image2text_llm import describe_with_llm
from worker.log import logger


MODULE = "groundedsam"
BATCH_SIZE = 4
POLL_TIMEOUT = 120


class Image2TextAuthenticationError(BotServiceUnavailableError):
    reason = "image2text_authentication_failed"
    public_message = FAILURE_MESSAGES[reason]
    retryable = False


def _service_json(response: Response) -> dict:
    response.raise_for_status()
    if response.status_code is None or not 200 <= response.status_code < 300:
        raise ValueError("Unexpected Media Intelligence response status")
    payload = response.json()
    if not isinstance(payload, dict):
        raise TypeError("Invalid Media Intelligence response")
    return payload


def authenticate_media_int(session: Session, parameters: dict) -> None:
    try:
        response = session.post(
            f"{parameters['MEDIA_MINER_URL']}/login",
            data={"username": parameters["USERNAME"], "password": parameters["PASSWORD"]},
            timeout=(5, 10),
            allow_redirects=False,
        )
        if response.status_code in {401, 403} or _service_json(response).get("authenticated") is not True:
            raise Image2TextAuthenticationError
    except (RequestException, TypeError, ValueError) as exc:
        logger.warning(f"Image2Text login service request failed ({type(exc).__name__})")
        raise BotServiceUnavailableError from None


def _upload_file(image_id: str, data: bytes, mime_type: str) -> tuple[str, bytes, str]:
    if mime_type == "image/webp":
        # GroundedSAM silently omits WebP. Bound the size of its decoded PNG upload.
        with Image.open(BytesIO(data), formats=("WEBP",)) as image:
            image.thumbnail((2048, 2048))
            with BytesIO() as png:
                image.save(png, format="PNG")
                return f"{image_id}.png", png.getvalue(), "image/png"
    extension = {"image/png": "png", "image/jpeg": "jpg"}[mime_type]
    return f"{image_id}.{extension}", data, mime_type


def media_int_image_service(session: Session, base_url: str, files: list[tuple[str, bytes, str]]) -> dict[str, str]:
    response = session.post(
        f"{base_url}/modules/{MODULE}/inference",
        data={"image_caption_class": "Tag2Text"},
        files=[("file", file) for file in files],
        timeout=(5, 60),
        allow_redirects=False,
    )
    job_id = _service_json(response).get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise ValueError("Missing Media Intelligence job ID")
    deadline = time.monotonic() + POLL_TIMEOUT
    while time.monotonic() < deadline:
        job = _service_json(session.get(f"{base_url}/job/get/{quote(job_id, safe='')}", timeout=(5, 10), allow_redirects=False))
        if job.get("status") != "processing":
            break
        time.sleep(0.5)
    else:
        raise TimeoutError("Media Intelligence job timed out")

    records = job["j_metadata"][MODULE]["model_results"][0]["file_records"]
    captions = {}
    for record in records:
        if not isinstance(record, dict) or record.get("status") != "success" or not isinstance(record.get("result"), dict):
            continue
        name = record.get("name")
        caption = record["result"].get("image_caption")
        if isinstance(name, str) and isinstance(caption, str):
            caption = caption.strip()
            if caption and len(caption) <= MAX_DESCRIPTION_LENGTH and "\x00" not in caption:
                captions[name] = caption
    return captions


class Image2TextBot(BaseBot):
    def __init__(self):
        super().__init__()
        self.type = "IMAGE2TEXT_BOT"
        self.name = "Image2Text"
        self.max_tlp = TLPLevel.GREEN

    @staticmethod
    def _regeneration_story_id(parameters: dict) -> str | None:
        run_filter = parameters.get("filter") or {}
        return run_filter.get("story_id") if run_filter.get("missing_image_description") is False else None

    def get_filter_dict(self, parameters: dict) -> dict:
        limit = parameters.get("MAX_TLP", TLPLevel.GREEN)
        if story_id := self._regeneration_story_id(parameters):
            return {"story_id": story_id, "image_max_tlp": limit}
        return {**super().get_filter_dict(parameters), "missing_image_description": True, "image_max_tlp": limit}

    def _read_image(self, image_id: str) -> bytes | None:
        try:
            return self.core_api.get_image(image_id, self.max_tlp)
        except (RequestException, ValueError) as exc:
            logger.warning(f"Image2Text failed for image {image_id} ({type(exc).__name__})")
            return None

    def _describe_batch(self, session: Session, base_url: str, images: tuple[tuple[str, str], ...]) -> dict[str, str]:
        files = {}
        for image_id, mime_type in images:
            try:
                if data := self._read_image(image_id):
                    files[image_id] = _upload_file(image_id, data, mime_type)
            except (OSError, ValueError, KeyError) as exc:
                logger.warning(f"Image2Text failed for image {image_id} ({type(exc).__name__})")
        if not files:
            return {}
        try:
            captions = media_int_image_service(session, base_url, list(files.values()))
        except (RequestException, TimeoutError, ValueError, KeyError, IndexError, TypeError) as exc:
            logger.warning(f"Image2Text inference failed for {len(files)} images ({type(exc).__name__})")
            raise BotServiceUnavailableError from None
        return {image_id: captions[name] for image_id, (name, _, _) in files.items() if name in captions}

    def execute(self, parameters: dict | None = None) -> dict | Retry:
        parameters = parameters or {}
        self.max_tlp = TLPLevel(parameters.get("MAX_TLP", TLPLevel.GREEN))
        descriptions = parameters.get("_llm_batch_state", {}).setdefault("image_descriptions", {})
        save_state = parameters.get("_save_llm_batch_state")
        regenerate = self._regeneration_story_id(parameters)
        allowed = self.max_tlp.get_accessible_levels()
        stories = [story for story in self.get_stories(parameters) if story.get("tlp_level") in allowed]
        selected_ids = {story["id"] for story in stories}
        self.story_revisions = {story_id: revision for story_id, revision in self.story_revisions.items() if story_id in selected_ids}
        if hasattr(self, "pipeline_stories"):
            self.pipeline_stories = stories
        images = {
            image["id"]: image["mime_type"]
            for story in stories
            for item in story["news_items"]
            for image in item["images"]
            if regenerate or not image.get("description")
        }
        pending = {image_id: mime for image_id, mime in images.items() if image_id not in descriptions}
        if pending and parameters["CAPTIONING_API"] == "llm_bot":
            if retry := describe_with_llm(parameters, images, self._read_image, descriptions):
                return retry
        elif pending:
            # This service needs its login cookie across requests, isolated from Core and other bots.
            with Session(retries=0, disable_http3=True) as session:
                authenticate_media_int(session, parameters)
                for batch in batched(pending.items(), BATCH_SIZE):
                    if captions := self._describe_batch(session, parameters["MEDIA_MINER_URL"], batch):
                        descriptions.update(captions)
                        if save_state:
                            save_state()
        errors = [image_id for image_id in pending if image_id not in descriptions]
        descriptions = {image_id: caption for image_id, caption in descriptions.items() if image_id in images}
        return {
            "message": f"Described {len(descriptions)} images. Failed: {len(errors)}.",
            "changes": {"image_descriptions": descriptions},
            "errors": errors,
        }
