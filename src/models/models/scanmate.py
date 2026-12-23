"""ScanMate v2 runtime evidence. Only producer-observed sockets establish communication."""

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Any, Literal
from urllib.parse import quote

from pydantic import AwareDatetime, BaseModel, Field, IPvAnyAddress, StrictBool, TypeAdapter, model_validator


Name = Annotated[str, Field(min_length=1, max_length=255, pattern=r"^[^\x00]+$")]
Source = Annotated[str, Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")]
Port = Annotated[int, Field(strict=True, ge=1, le=65535)]
Protocol = Literal["tcp", "udp", "sctp"]


class Inventory(BaseModel):
    id: Name
    source: Source | None = None


class Collection(BaseModel):
    runtime: Name
    external: Name
    docker: Name
    observed_at: list[AwareDatetime]


class Host(BaseModel):
    id: Name
    alias: Name
    host_key: Name | None = None
    network_namespace_id: Name
    collection: Collection


class Publication(BaseModel):
    host_address: IPvAnyAddress
    host_port: Port
    container_port: Port
    protocol: Protocol


class Container(BaseModel):
    id: Name
    host_id: Name
    network_namespace_id: Name
    identity: tuple[Literal["name"], Name] | tuple[Literal["compose"], Name, Name, Annotated[str, Field(pattern=r"^[1-9][0-9]{0,8}$")]]
    published_ports: list[Publication] = Field(default_factory=list)

    def key(self, host: str) -> str:
        kind, *parts = self.identity
        return "/".join([host, "docker", "container" if kind == "name" else kind, *(quote(part, safe="") for part in parts)])


class Namespace(BaseModel):
    id: Name
    host_id: Name
    is_host: StrictBool
    container_ids: list[Name]


class Process(BaseModel):
    id: Name
    host_id: Name
    container_id: Name | None = None
    runtime_id: Name | None = None
    pid: int = Field(strict=True, gt=0)
    started_ticks: int = Field(strict=True, ge=0)
    name: Name
    executable: str | None = Field(default=None, max_length=4096, pattern=r"^[^\x00]*$")
    packages: list[Name] = Field(default_factory=list, max_length=100)


class Socket(BaseModel):
    address: IPvAnyAddress
    port: Port


class Discovery(BaseModel):
    name: Name | None = None
    product: Name | None = None
    version: Name | None = None


class Endpoint(Socket):
    id: Name
    protocol: Protocol
    host_id: Name | None
    network_namespace_id: Name | None
    process_ids: list[Name] = Field(max_length=1000)
    container_ids: list[Name]
    runtime_observed: StrictBool = False
    discovery: Discovery | None = None


class SocketEvidence(BaseModel):
    kind: Literal["reversed_socket", "listener_match", "single_socket", "recently_closed_socket"]
    local: Socket
    remote: Socket
    observed_at: AwareDatetime
    peer_observed_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def peer_time(self):
        if (self.kind == "reversed_socket") != (self.peer_observed_at is not None):
            raise ValueError("Only paired sockets have a peer observation time")
        return self


class Communication(BaseModel):
    id: Name
    kind: Literal["observed_communication"]
    direction: Literal["consumer_to_service", "unknown"]
    source_host_id: Name
    source_network_namespace_id: Name
    source_process_ids: list[Name] = Field(max_length=1000)
    source_container_ids: list[Name]
    target_endpoint_id: Name
    evidence: list[SocketEvidence] = Field(min_length=1)


class ScanMateReport(BaseModel):
    schema_version: Literal[2]
    inventory: Inventory
    status: Literal["complete", "partial", "failed"]
    collected_at: AwareDatetime
    hosts: list[Host] = Field(min_length=1)
    containers: list[Container]
    network_namespaces: list[Namespace]
    processes: list[Process]
    endpoints: list[Endpoint]
    relationships: list[Communication]


@dataclass
class Observation:
    kind: str
    asset: str
    peer: str | None
    identity: tuple
    observed_at: datetime
    evidence: dict[str, Any]


@dataclass
class RuntimeCapture:
    digest: str
    report: ScanMateReport
    keys: set[str]
    observations: list[Observation]


def prepare_scanmate(raw: bytes, source: str) -> RuntimeCapture:
    """Resolve report-local references before consulting any asset mappings."""
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError("ScanMate report exceeds 16 MiB")
    source = TypeAdapter(Source).validate_python(source)
    report = ScanMateReport.model_validate_json(raw)
    if report.inventory.source and report.inventory.source != source:
        raise ValueError("Inventory source does not match")
    try:
        return _resolve(report, sha256(raw).hexdigest())
    except KeyError:
        raise ValueError("Unknown ScanMate reference") from None


def _resolve(report: ScanMateReport, digest: str) -> RuntimeCapture:
    hosts = {h.id: h for h in report.hosts}
    keys = {h.id: h.host_key or h.alias for h in report.hosts}
    namespaces = {n.id: n for n in report.network_namespaces}
    processes = {p.id: p for p in report.processes}
    endpoints = {e.id: e for e in report.endpoints}
    observations = []
    for items in (report.hosts, report.containers, report.network_namespaces, report.processes, report.endpoints, report.relationships):
        if len({item.id for item in items}) != len(items):
            raise ValueError("Duplicate ScanMate identifier")
    for host in report.hosts:
        ns = namespaces[host.network_namespace_id]
        if keys[host.id] in (".", "..") or "/" in keys[host.id] or ns.host_id != host.id or not ns.is_host:
            raise ValueError("Invalid host scope")
    members = {ns.id: set() for ns in report.network_namespaces}
    container_hosts = {c.id: c.host_id for c in report.containers}
    for container in report.containers:
        host_key = keys[container.host_id]
        key = container.key(host_key)
        ns = namespaces[container.network_namespace_id]
        if ns.host_id != container.host_id or container.id in keys or len(key) > 255 or any(p in (".", "..") for p in container.identity):
            raise ValueError("Invalid workload scope")
        keys[container.id] = key
        members[ns.id].add(container.id)
        observations.append(Observation("runs_on", key, host_key, (key, host_key), report.collected_at, {"namespace": ns.id}))
        for port in container.published_ports:
            identity = (key, port.protocol, str(port.host_address), port.host_port, port.container_port)
            observations.append(Observation("published", key, host_key, identity, report.collected_at, port.model_dump(mode="json")))
    if len(set(keys.values())) != len(keys):
        raise ValueError("Duplicate inventory key")
    for ns in report.network_namespaces:
        if (
            ns.is_host != (hosts[ns.host_id].network_namespace_id == ns.id)
            or members[ns.id] != set(ns.container_ids)
            or len(members[ns.id]) != len(ns.container_ids)
        ):
            raise ValueError("Inconsistent namespace membership")
    for process in report.processes:
        if process.host_id not in hosts or process.container_id and container_hosts[process.container_id] != process.host_id:
            raise ValueError("Invalid process owner")
        if process.container_id:
            process.packages = []

    # Bound expansion when many edges reference the same endpoint or process list.
    remaining = 64 * 1024 * 1024

    def account(details, identity):
        nonlocal remaining
        remaining -= len(json.dumps([details, identity]))
        if remaining < 0:
            raise ValueError("Expanded ScanMate evidence exceeds 64 MiB")

    def scope(host_id: str, namespace_id: str | None, owners: list[str], pids: list[str]):
        if not namespace_id:
            raise ValueError("Missing network namespace")
        ns = namespaces[namespace_id]
        if len(pids) != len(set(pids)):
            raise ValueError("Duplicate process reference")
        procs = [processes[pid] for pid in pids]
        workloads = {p.container_id for p in procs if p.container_id}
        if ns.host_id != host_id or any(p.host_id != host_id for p in procs) or not workloads <= members[ns.id]:
            raise ValueError("Process outside its namespace")
        if not procs and not ns.is_host and len(members[ns.id]) == 1:
            workloads = members[ns.id]
        if set(owners) != workloads:
            raise ValueError("Inconsistent workload ownership")
        # A shared namespace alone cannot identify a workload. Retain the host as the collection scope.
        owner = next(iter(workloads)) if len(workloads) == 1 and all(p.container_id for p in procs) else host_id
        namespace = "host" if ns.is_host else sorted(keys[cid] for cid in ns.container_ids) or ns.id
        return keys[owner], ("inventory", keys[owner], namespace), [p.model_dump(mode="json") for p in procs]

    targets = {}
    for endpoint in report.endpoints:
        if endpoint.host_id is None:
            if (
                endpoint.network_namespace_id
                or endpoint.process_ids
                or endpoint.container_ids
                or endpoint.runtime_observed
                or endpoint.discovery
            ):
                raise ValueError("Unscoped peer cannot own a service")
            targets[endpoint.id] = (None, ("external", str(endpoint.address)), [])
            continue
        target = scope(endpoint.host_id, endpoint.network_namespace_id, endpoint.container_ids, endpoint.process_ids)
        targets[endpoint.id] = target
        key, location, procs = target
        identity = (location, endpoint.protocol, str(endpoint.address), endpoint.port)
        details = {"endpoint": endpoint.model_dump(mode="json"), "processes": procs}
        account(details, identity)
        if endpoint.runtime_observed:
            times = hosts[endpoint.host_id].collection.observed_at
            details["sample_start"] = min(times, default=report.collected_at).isoformat()
            observations.append(Observation("listener", key, None, identity, max(times, default=report.collected_at), details))
        if endpoint.discovery is not None:
            observations.append(Observation("probed", key, None, identity, report.collected_at, details))

    for edge in report.relationships:
        key, location, procs = scope(
            edge.source_host_id, edge.source_network_namespace_id, edge.source_container_ids, edge.source_process_ids
        )
        endpoint = endpoints[edge.target_endpoint_id]
        peer, destination, peer_procs = targets[endpoint.id]
        if not peer and edge.direction != "unknown":
            raise ValueError("Unresolved peer has no known service")
        for item in edge.evidence:
            if not peer and item.kind in ("listener_match", "reversed_socket"):
                raise ValueError("Missing corroborating peer")
            if (item.remote.address, item.remote.port) != (endpoint.address, endpoint.port):
                raise ValueError("Socket does not match peer")
            if (
                item.kind == "listener_match"
                and edge.direction != "consumer_to_service"
                or item.kind == "single_socket"
                and edge.direction != "unknown"
            ):
                raise ValueError("Socket evidence contradicts direction")
        if edge.direction == "unknown":
            # Neither port is known to be a service. Either side may report the same conversation.
            identity = (edge.direction, endpoint.protocol, sorted([location, destination], key=str))
        else:
            identity = (edge.direction, endpoint.protocol, location, destination, endpoint.port)
        details = {
            "relationship": edge.model_dump(mode="json"),
            "source_processes": procs,
            "endpoint": endpoint.model_dump(mode="json"),
            "target_processes": peer_procs,
        }
        account(details, identity)
        observations.append(Observation(edge.kind, key, peer, identity, max(item.observed_at for item in edge.evidence), details))
    return RuntimeCapture(digest, report, set(keys.values()), observations)
