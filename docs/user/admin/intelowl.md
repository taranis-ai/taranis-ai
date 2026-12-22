---
title: "IntelOwl Enrichment"
description: "Configure IntelOwl enrichment for indicators of compromise."
weight: 7
---

Taranis AI can send indicators of compromise (IOCs) to an IntelOwl instance through the disabled-by-default **IntelOwl Bot**. IntelOwl configuration errors, such as disabled or unconfigured analyzers, are reported by IntelOwl and are not worker-connectivity failures.

## Prerequisites

1. Deploy IntelOwl using its supported installation method and wait for its first-run migrations to finish.
2. Create a dedicated IntelOwl API token for Taranis AI.
3. Enable and configure at least one supported analyzer for every IOC type you intend to enrich.
4. In Taranis AI, enable **IOC Bot** and **IntelOwl Bot**. Keep IOC Bot before IntelOwl Bot in the bot run order.

Configure the IntelOwl Bot with:

| Setting | Purpose |
| --- | --- |
| `INTEL_OWL_URL` | IntelOwl URL reachable from the worker container or pod. |
| `INTEL_OWL_API_KEY` | Dedicated IntelOwl API token. |
| `INTEL_OWL_TLS_VERIFY` | Keep enabled except for a local self-signed test instance. |
| `INTEL_OWL_TLP` | TLP shared with IntelOwl; normally `CLEAR`. |
| `INTEL_OWL_POLL_TIMEOUT_SECONDS` | Maximum wait for IntelOwl processing; defaults to 1800 seconds. |

## Supported analyzers

Taranis AI supports the following IntelOwl analyzers for each IOC type. Configure at least one listed analyzer for each type you want to process.

| IOC type | Supported analyzers |
| --- | --- |
| CVE | `NVD_CVE`, `Vulners` |
| IP | `ThreatFox`, `URLhaus`, `AbuseIPDB`, `GreyNoiseCommunity`, `VirusTotal_v3_Get_Observable` |
| Domain | `URLhaus`, `ThreatFox`, `OTXQuery`, `VirusTotal_v3_Get_Observable` |
| URL | `URLhaus`, `UrlScan_Search`, `VirusTotal_v3_Get_Observable` |
| Hash | `MalwareBazaar_Get_Observable`, `YARAify_Search`, `VirusTotal_v3_Get_Observable` |
| Email | `EmailRep`, `HaveIBeenPwned` |

Taranis AI requests the whole list for an IOC type. IntelOwl only has to run one of them; each unavailable analyzer shows up as a warning or error in IntelOwl. Email IOCs are submitted like other IOC tags and are enriched only when an email analyzer is enabled and configured.

### Minimal setup

For a low-cost first setup, start with one analyzer per IOC type:

| IOC type | Start with |
| --- | --- |
| CVE | `NVD_CVE` |
| IP | `ThreatFox` or `URLhaus` |
| Domain | `URLhaus` or `ThreatFox` |
| URL | `URLhaus` or `UrlScan_Search` |
| Hash | `MalwareBazaar_Get_Observable` or `YARAify_Search` |
| Email | `EmailRep` |

`NVD_CVE` runs without a paid provider key. The abuse.ch analyzers (`ThreatFox`, `URLhaus`, `MalwareBazaar_Get_Observable`, `YARAify_Search`) need a free abuse.ch account key. `UrlScan_Search` can search without a key, with lower limits.

## Check and configure IntelOwl with the setup script

The worker image ships `taranis-intelowl-setup`. Without options it only reads the IntelOwl configuration and reports, per IOC type, which requested analyzers are usable. It ends with a pass/fail line: ready means each IOC type has at least one usable analyzer. Add `--strict` to require every analyzer.

```bash
read -rs INTEL_OWL_API_KEY
export INTEL_OWL_API_KEY
taranis-intelowl-setup --url http://127.0.0.1:18080
```

In a Docker Compose deployment, run it from a worker container:

```bash
docker exec -it taranis-ai-workers-1 taranis-intelowl-setup --url http://intelowl:80
```

Add `--apply` to enable the analyzers and write the plugin secrets and parameters you supply. The script never invents provider keys. It reads them from environment variables or a JSON file:

```bash
export VIRUSTOTAL_API_KEY=...
export OTX_API_KEY=...
export ABUSE_CH_API_KEY=...
taranis-intelowl-setup --url http://127.0.0.1:18080 --apply
```

```json
{
  "NVD_CVE": {"nvd_api_key": "nvd-token"},
  "VirusTotal_v3_Get_Observable": {"api_key_name": "vt-token"},
  "OTXQuery": {"api_key_name": "otx-token"},
  "ThreatFox": {"service_api_key": "abusech-token"},
  "URLhaus": {"service_api_key": "abusech-token"},
  "MalwareBazaar_Get_Observable": {"service_api_key": "abusech-token"}
}
```

```bash
taranis-intelowl-setup --url http://127.0.0.1:18080 --config-file intelowl-secrets.json --apply
```

The script also accepts generic names such as `INTELOWL_VIRUSTOTAL_V3_GET_OBSERVABLE_API_KEY_NAME` (`INTELOWL_<ANALYZER>_<PARAMETER>`) and these aliases: `ABUSEIPDB_API_KEY`, `ABUSE_CH_API_KEY` or `ABUSECH_API_KEY`, `ALIENVAULT_OTX_API_KEY` or `OTX_API_KEY`, `EMAILREP_API_KEY`, `GREYNOISE_API_KEY`, `HIBP_API_KEY`, `NVD_API_KEY`, `URLSCAN_API_KEY`, `VIRUSTOTAL_API_KEY` and `VULNERS_API_KEY`.

For a definitive runtime check, add `--submit-probes`. This submits sample observables, creates IntelOwl jobs and may consume provider quota. For a local self-signed HTTPS test instance only, add `--no-tls-verify`.

## Troubleshooting

IntelOwl configuration problems come back as HTTP 400 with messages such as:

```text
No Analyzers and Connectors can be run after filtering
OTXQuery won't run: is disabled or not configured
Object with name=NVD_CVE does not exist.
```

In IntelOwl, open **Plugins** and search for each analyzer you need:

- Disabled: enable it for the instance or the organization that owns the Taranis AI token.
- Unconfigured: set the missing secrets or parameters in its plugin configuration.
- Missing: update or import the IntelOwl plugin definitions, or use an IntelOwl version that still provides that analyzer.

Re-run `taranis-intelowl-setup` until every IOC type you need has an `OK` analyzer.

If an analyzer such as `NVD_CVE` is active in the IntelOwl UI but the API reports it as disabled, trust the `--submit-probes` result. If `NVD_CVE` reports an invalid header value, the stored NVD key probably has leading or trailing whitespace. Reapply it with `--apply`, which trims supplied values.

## View enrichment results

You can view enrichment results for matching IOCs in the CTI dialogs for News Items, Stories, Reports, and Assets. News Items, Stories and Reports use their extracted IOC tags. An asset's CTI button also includes its typed observables (CVE, IP, domain, URL, hash, email) and its readable vulnerability Reports; the Assets overview shows the same across all readable assets. Your normal permissions and TLP visibility still apply.

## Security

Use a dedicated IntelOwl user and token and store it in protected configuration. Do not put IntelOwl or provider credentials in logs, screenshots, commits, or shared configuration files, and keep a secrets file such as `intelowl-secrets.json` out of version control. Use HTTPS with TLS verification outside local development, and enable email analyzers only when the IntelOwl instance is approved to receive email-address IOCs.

See the [IntelOwl installation documentation](https://intelowlproject.github.io/docs/IntelOwl/installation/) and [plugin configuration documentation](https://intelowlproject.github.io/docs/IntelOwl/usage/) for IntelOwl-specific setup.
