# Runtime evidence

Use `models.scanmate.prepare_scanmate` to resolve a ScanMate v2 report within a configured inventory source. The raw report limit is 16 MiB. Referenced endpoint and process data have a 64 MiB expansion budget. A host key falls back to the inventory alias for older v2 producers. Workload keys include their host and the Compose project, service and replica or container name.

`core.service.runtime_evidence.record_scanmate` takes confirmed key-to-asset IDs for new identities. It reuses existing bindings in that organization and source, checks both asset permissions and flushes in the caller's transaction. The caller owns commit and rollback. Replaying the same bytes returns the original report. Runtime rows refer to stable assets independently of software inventory.

`runtime_evidence` returns the last positive observation for each identity visible at both ends. Use `history=True` for the underlying sightings. The report digest, collection time, import time and socket observation times have separate meanings. A listener has only a host sampling window in v2. Its ordering time is the end of that window, falling back to report collection time.

Only observed communication contributes a communication edge. Placement, published ports, listeners and probes are separate observations. Unknown direction groups the two scoped participants without assuming a service port. Shared network scopes without a unique owner stay on the collecting host. A missing peer asset stays unresolved. A sighting makes no claim about current connectivity, dependency or inherited findings.
