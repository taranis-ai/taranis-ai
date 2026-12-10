import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from tests.core_requests import CoreRequestClient
from tests.external_e2e import external_core_api_url, external_frontend_base_url, login_to_core, wait_for_server_to_be_alive


pytestmark = [pytest.mark.e2e_ci, pytest.mark.e2e_fast, pytest.mark.e2e_postgres]
if external_core_api_url() or external_frontend_base_url():
    pytestmark.append(pytest.mark.skip(reason="PostgreSQL grouping requires the isolated E2E stack"))


@pytest.fixture
def postgres_core(docker_services):
    port = docker_services.port_for("core-postgres", 8080)
    url = f"http://127.0.0.1:{port}/api"
    wait_for_server_to_be_alive(f"{url}/isalive", 180)
    client = CoreRequestClient(url, access_token="test_key")
    with client.session:
        yield client


def test_concurrent_batches_preserve_group_order(postgres_core):
    stories = []
    articles = []
    for _ in range(4):
        item_id = str(uuid4())
        article = {"id": item_id, "title": item_id, "content": item_id, "osint_source_id": "manual"}
        response = postgres_core.post("/worker/stories", json_data={"title": item_id, "news_items": [article]})
        stories.append(response.json()["story_id"])
        articles.append(item_id)
    groups = [stories[:2], stories[2:]]
    start = Barrier(2)

    def group(mappings):
        client = CoreRequestClient(postgres_core.base_url, access_token=postgres_core.access_token)
        with client.session:
            start.wait(timeout=10)
            client.put("/bots/stories/group-multiple", json_data=mappings)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(group, [groups, groups[::-1]]))

    analyst = postgres_core.with_access_token(login_to_core(postgres_core.base_url, "admin", "admin").json()["access_token"])
    for (target, source), expected in zip(groups, [articles[:2], articles[2:]], strict=True):
        survivor = analyst.get(f"/assess/story/{target}").json()
        assert [item["id"] for item in survivor["news_items"]] == expected
        assert analyst.get(f"/assess/story/{source}", raise_for_status=False).status_code == 404


def test_concurrent_partial_move_updates_search(postgres_core, docker_compose_command, docker_compose_project_name, docker_compose_file):
    subprocess.run(
        [
            *shlex.split(docker_compose_command),
            "-p",
            docker_compose_project_name,
            "-f",
            docker_compose_file,
            "exec",
            "-T",
            "core-postgres",
            "/tmp/.venv/bin/python",
            "-m",
            "tests.postgres_article_move",
        ],
        check=True,
        timeout=60,
    )
