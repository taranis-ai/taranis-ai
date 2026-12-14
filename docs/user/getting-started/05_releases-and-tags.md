---
title: "Releases and Container Tags"
linkTitle: "Releases and Tags"
weight: 5
description: >
  Understanding Taranis AI release strategy, container image tags, and their meaning for deployment and upgrades.
---
## Tags

Taranis AI publishes container images to GitHub Container Registry (`ghcr.io`) with different tagging strategies for core services and bots.

All images are available at [GitHub Container Registry](https://github.com/orgs/taranis-ai/packages).

### For Core Services (core, gui, worker, frontend)

Core Taranis AI services follow a **stable and tested** release process:

| Tag | Description | Use Case | Stability |
|-----|-------------|----------|-----------|
| `stable` | Latest manually tested and verified release | **Production deployments** | ✅ High |
| `1.2.3` (semver) | Specific version (semantic versioning) | **Pinned production deployments** | ✅ High |
| `latest` | Latest build from main branch | **Development/testing only** | ⚠️ May contain bugs |

## Upgrade support

Pin each release tag in the [required upgrade sequence](10_maintainance.md#standard-image-upgrade).

### For Bots

Bot containers follow a similar release process, with versions decoupled from the core Taranis AI services:

| Tag | Description | Use Case | Stability |
|-----|-------------|----------|-----------|
| `stable` | Latest manually tested and verified release | **Production deployments** | ✅ High |
| `1.2.3` (semver) | Specific version (semantic versioning) | **Pinned production deployments** | ✅ High |
| `latest` | Latest build from main branch | **Development/testing only** | ⚠️ May contain bugs |
