async function uploadSbom(form) {
  const fallback = "Unable to upload the SBOM. Please try again.";
  try {
    const response = await fetch(form.action, {
      method: "POST",
      body: new FormData(form),
      headers: { "X-CSRF-TOKEN": getCSRFToken() || "" },
      mode: "same-origin",
    });
    if (response.status === 401) return "Please sign in again before uploading an SBOM.";
    if (response.status === 403) return "You do not have permission to upload this SBOM.";
    if (response.status === 413) return "The SBOM exceeds the upload limit.";
    const payload = await response.json();
    if (!response.ok) return payload.error || fallback;
    if (!payload.id) return fallback;
    location.assign(form.dataset.progressUrl.replace("__id__", encodeURIComponent(payload.id)));
    return "";
  } catch {
    return fallback;
  }
}
