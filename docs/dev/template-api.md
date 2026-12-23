# Presenter Template API

Load for: Template service, presenter template administration, template responses, Product Type template compatibility, filename sorting.

## Contracts

Detail/list responses contain `name`, nullable base64 `content`, and `validation_status`. Creation requests use `name`; update/delete routes use the filename. Sorting uses `name_asc` and `name_desc` case-insensitively. Missing or unreadable templates retain their validation status and null content.

Product Type POST/PUT/PATCH responses include `warnings` from `check_template_compatibility`: the template renders like `BasePresenter` (sandbox, `StrictUndefined`), first for a product without reports (publishing accepts those) and then once per selected Report Type with an empty sample report of that type; samples are shaped like `Product.to_worker_dict()`. Warnings never block saving, contain only curated text (the child returns only a status plus error type and template line, never Jinja's message, which can hold template-computed values), and seeds skip the check. An empty template file warns because `BasePresenter.generate()` rejects it. Compiling and rendering run in a separate interpreter (`template_check_process.py`, Jinja only, JSON in and out; sample data is built in Core) bounded by `TEMPLATE_CHECK_TIMEOUT` (default 3 s) and `TEMPLATE_CHECK_MEMORY_LIMIT_MB` (default 256, `RLIMIT_AS`, only where the OS supports it; otherwise only the timeout applies); hitting either limit or a crash yields the generic check-failed warning. Callers without `CONFIG_REPORT_TYPE_ACCESS` get one generic warning instead of Report Type titles; the no-reports warning names no Report Type, so it can appear alongside that generic warning. After saving, the admin UI redirects to the edit page and shows the warnings there. They are kept in a single session slot tagged with the Product Type ID: only that Product Type's edit page consumes them, the next save overwrites the slot and a compatible save clears it (at most 5, each truncated, plus a count of the rest, because the session lives in a cookie).

## Code Paths

- Core: `src/core/core/service/template_service.py` (`product_type_compatibility_warnings`), `src/core/core/api/config.py`
- Product Type form: `src/frontend/frontend/views/admin_views/publisher_views.py`, `src/frontend/frontend/templates/product_type/product_type_form.html`
- Client model: `src/models/models/admin.py` (`Template`)
- Admin UI: `src/frontend/frontend/views/admin_views/template_views.py`, `src/frontend/frontend/templates/template/`
- Contract: `src/core/core/static/openapi3_1.yaml`

## Data Flow

Core serializes `TemplateResponse` at the HTTP boundary. Frontend `Template.id` supplies the filename (or `0` for new forms) to shared admin routing; it is not an API field.

## Coverage

Core template service tests cover content states, ordering, and a filesystem-backed API lifecycle. Compatibility tests render every seeded Product Type template with its Report Types and must stay warning-free; keep the sample context in sync when `to_worker_dict()`/`to_product_dict()` change. The admin template management E2E covers creating, editing, and deleting via the UI.

## Pitfalls

Deploy Core and Frontend together; see the [1.5.0 template API upgrade notes](https://github.com/taranis-ai/taranis-ai/blob/1.5.0/docs/releasing.md#template-api-contract). Preserve null content when serializing missing templates. Keep exception details server-side.
Presenter templates may intentionally render analyst-authored Story summary HTML; see [Public Product Publishing](public-product-publishing.md) and [#780](https://github.com/taranis-ai/taranis-ai/pull/780) for the separate Jinja, preview, and published-product boundaries.
