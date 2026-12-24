import socket
from threading import Event, Thread, current_thread
from types import SimpleNamespace
from unittest.mock import patch

import mockssh
import paramiko
import pytest
from mockssh.server import Handler
from werkzeug.serving import make_server, make_ssl_devcert

from worker import publishers


class StalledSFTPSubsystem(paramiko.SubsystemHandler):
    def __init__(self, channel, name, server):
        super().__init__(channel, name, server)
        server.server.stalled_subsystems.append(self)

    def start_subsystem(self, name, transport, channel):
        # Accept the SFTP request, but never send the protocol version reply.
        while channel.recv(1024):
            pass


class SFTPTestHandler(Handler):
    def __init__(self, server, client_conn):
        super().__init__(server, client_conn)
        self.finished = Event()
        server.handlers.append(self)
        if server.stall_sftp:
            self.transport.set_subsystem_handler("sftp", StalledSFTPSubsystem)

    def run(self):
        self.thread = current_thread()
        try:
            self.transport.start_server(server=self)
            channels = []
            while self.transport.is_active():
                channel = self.transport.accept(timeout=0.1)
                if channel is not None:
                    # Paramiko runs the SFTP subsystem; no SSH command thread is needed.
                    channels.append(channel)
        except (EOFError, ConnectionResetError):
            # Rejecting a changed host key disconnects during SSH negotiation.
            pass
        finally:
            self.transport.close()
            self.finished.set()


class MockProduct:
    def __init__(self, data, mime_type):
        self.data: bytes = data
        self.mime_type: str = mime_type


class RecordingPublisher:
    def __init__(self, result=None, error: Exception | None = None):
        self.result = result if result is not None else {"message": "published"}
        self.error = error
        self.calls: list[dict[str, object]] = []

    def publish(self, publisher, product, rendered_product):
        self.calls.append(
            {
                "publisher": publisher,
                "product": product,
                "rendered_product": rendered_product,
            }
        )
        if self.error is not None:
            raise self.error
        return self.result


class RecordingCoreApi:
    def __init__(self, product=None, publisher=None, rendered_product=None, put_response=None):
        self.product = product if product is not None else {"id": "prod-123", "title": "Example Product"}
        self.publisher = publisher if publisher is not None else {"id": "pub-1", "type": "email_publisher"}
        self.rendered_product = rendered_product if rendered_product is not None else object()
        self.put_response = put_response if put_response is not None else {"message": "saved"}
        self.seen: dict[str, object] = {}
        self.put_calls: list[dict[str, object]] = []

    def get_product(self, product_id):
        self.seen["product_id"] = product_id
        return self.product

    def get_publisher(self, publisher_id):
        self.seen["publisher_id"] = publisher_id
        return self.publisher

    def get_product_render(self, product_id):
        self.seen["render_product_id"] = product_id
        return self.rendered_product

    def api_put(self, url: str, json_data=None):
        self.put_calls.append({"url": url, "json": json_data})
        return self.put_response

    def api_post(self, url: str, json_data=None):
        self.put_calls.append({"url": url, "json": json_data})
        return self.put_response

    def publish_product_to_taranis(self, product_id: str):
        return self.api_post(f"/worker/products/{product_id}/publish")

    def save_task_result(
        self, job_id, task_name, status, user_id=None, name=None, worker_id=None, worker_type=None, result=None, **task_kwargs
    ):
        self.put_calls.append(
            {
                "url": "/tasks",
                "json": {
                    "id": job_id,
                    "task": task_name,
                    "worker_id": worker_id,
                    "worker_type": worker_type,
                    "result": task_kwargs if result is None else result,
                    "status": status,
                },
            }
        )
        return bool(self.put_response)


class RecordingJob:
    def __init__(self, timeout=180):
        self.id = "job-1"
        self.timeout = timeout
        self.meta = {"task": "publisher_task", "user_id": "user-1"}

    def save_meta(self):
        pass


class RecordingSFTPChannel:
    def settimeout(self, timeout):
        pass

    def invoke_subsystem(self, name):
        pass


class MismatchedSFTPClient:
    def __init__(self):
        self.channel = RecordingSFTPChannel()

    def get_channel(self):
        return self.channel

    def putfo(self, data, path, confirm=True):
        pass

    def chdir(self, path):
        pass

    def stat(self, path):
        return SimpleNamespace(st_size=-1)

    def close(self):
        pass


class MismatchedSSHClient:
    def __init__(self):
        self.sftp = MismatchedSFTPClient()

    def set_missing_host_key_policy(self, policy):
        pass

    def connect(self, **kwargs):
        pass

    def get_transport(self):
        return self

    def open_session(self, timeout):
        return self.sftp.channel

    def close(self):
        pass


@pytest.fixture
def email_publisher():
    return publishers.EMAILPublisher()


@pytest.fixture
def ftp_publisher():
    return publishers.FTPPublisher()


@pytest.fixture
def sftp_publisher():
    yield publishers.SFTPPublisher()


@pytest.fixture
def s3_publisher():
    yield publishers.S3Publisher()


@pytest.fixture
def taxii_publisher():
    yield publishers.TAXIIPublisher()


@pytest.fixture
def s3_publisher_testdata():
    s3_publisher_data = {
        "S3_ENDPOINT": "play.min.io",
        "S3_ACCESS_KEY": "Q3AM3UQ867SPQQA43P2F",
        "S3_SECRET_KEY": "zuf+tfteSlswRu7BJ86wekitnifILbZam1KYY3TG",
        "S3_BUCKET_NAME": "taranis-test-bucket",
    }
    yield {"parameters": s3_publisher_data}


@pytest.fixture
def kafka_publisher():
    yield publishers.KafkaPublisher()


@pytest.fixture
def kafka_publisher_testdata():
    kafka_publisher_data = {
        "KAFKA_BOOTSTRAP_SERVERS": "localhost:9092",
        "KAFKA_TOPIC": "test-topic",
        "KAFKA_SEND_TIMEOUT": 30,
    }
    yield {"parameters": kafka_publisher_data}


@pytest.fixture
def get_product_mock():
    from tests.publishers.publishers_data import product_render_data, product_render_mime

    yield MockProduct(product_render_data, product_render_mime)


@pytest.fixture
def get_product_pdf_mock():
    from tests.publishers.publishers_data import product_render_data_pdf, product_render_mime_pdf

    yield MockProduct(product_render_data_pdf, product_render_mime_pdf)


@pytest.fixture
def recording_publisher_factory():
    def _factory(result=None, error: Exception | None = None):
        return RecordingPublisher(result=result, error=error)

    return _factory


@pytest.fixture
def recording_core_api_factory():
    def _factory(product=None, publisher=None, rendered_product=None, put_response=None):
        return RecordingCoreApi(
            product=product,
            publisher=publisher,
            rendered_product=rendered_product,
            put_response=put_response,
        )

    return _factory


@pytest.fixture
def recording_job_factory():
    return RecordingJob


@pytest.fixture
def mismatched_ssh_client_factory():
    return MismatchedSSHClient


@pytest.fixture
def smtp_mock():
    with patch("smtplib.SMTP", autospec=True) as mock:
        smtp_instance = mock.return_value
        smtp_instance.sendmail.return_value = {}
        yield smtp_instance


@pytest.fixture
def sftp_mock(tmp_path, monkeypatch, request):
    monkeypatch.chdir(tmp_path)
    users = {
        "user": {"type": "password", "password": "password"},
    }
    server = mockssh.Server(users)  # type: ignore
    server.handler_cls = SFTPTestHandler
    server.handlers = []
    server.stall_sftp = getattr(request, "param", None) == "stalled"
    server.stalled_subsystems = []
    listener_thread = None
    listener_socket = None
    try:
        with server:
            listener_thread = server._thread
            listener_socket = server._socket
            # Complete an SSH handshake before a fast validation failure can
            # tear down the server while its listener thread is still starting.
            with server.client("user"):
                pass
            yield server
    finally:
        # mockssh skips close() when shutdown() fails on a listening socket (macOS).
        if listener_socket is not None:
            listener_socket.close()
        if listener_thread is not None:
            listener_thread.join(timeout=5)
            assert not listener_thread.is_alive(), "SFTP listener did not stop"
        for handler in server.handlers:
            handler.transport.close()
            assert handler.finished.wait(timeout=5), "SFTP handler did not stop"
            handler.thread.join(timeout=5)
            assert not handler.thread.is_alive(), "SFTP handler thread did not stop"
        for subsystem in server.stalled_subsystems:
            subsystem.join(timeout=5)
            assert not subsystem.is_alive(), "Stalled SFTP subsystem did not stop"


@pytest.fixture
def stalled_tcp_server():
    release = Event()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    host, port = listener.getsockname()

    def accept_connection():
        connection, _address = listener.accept()
        with connection:
            release.wait(timeout=5)

    thread = Thread(target=accept_connection)
    thread.start()
    try:
        yield host, port
    finally:
        release.set()
        listener.close()
        thread.join(timeout=5)
        assert not thread.is_alive(), "Stalled TCP server did not stop"


@pytest.fixture
def webhook_receiver(tmp_path, monkeypatch, caplog):
    requests = []
    release = Event()

    def receive(environ, start_response):
        size = int(environ.get("CONTENT_LENGTH") or 0)
        path = environ["RAW_URI"]
        requests.append(
            (environ["REQUEST_METHOD"], path, environ.get("HTTP_AUTHORIZATION"), environ["CONTENT_TYPE"], environ["wsgi.input"].read(size))
        )
        if path.endswith("/redirect"):
            write = start_response("307 Temporary Redirect", [("Location", "/redirect-target"), ("Content-Length", "2")])
            write(b"x")
            release.wait(5)
            return [b"x"]
        elif path.endswith("/reject"):
            start_response("403 Forbidden", [])
            return [b"private-receiver-response"]
        else:
            if path.endswith("/stall"):
                release.wait(5)
            start_response("204 No Content", [])
        return []

    cert, key = make_ssl_devcert(str(tmp_path / "webhook"), host="localhost")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", cert)
    caplog.set_level("WARNING", logger="werkzeug")  # Only worker logs are subject to the publisher's redaction policy.
    with make_server("127.0.0.1", 0, receive, ssl_context=(cert, key)) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield f"https://localhost:{server.server_port}/private-route", requests
        finally:
            release.set()
            server.shutdown()
            thread.join()
