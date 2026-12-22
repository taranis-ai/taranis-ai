Alpine.data("sbomUpload", () => ({
  uploading: false,
  progress: 0,
  error: "",
  unfinished: "",

  async request(method, url, body) {
    const headers = { "X-CSRF-TOKEN": getCSRFToken() || "" };
    if (body) headers["Content-Type"] = method === "PUT" ? "application/octet-stream" : "application/json";
    const response = await fetch(url, { method, headers, body, mode: "same-origin" });
    if (response.status === 204) return;
    if (response.status === 401) throw "Please sign in again before uploading an SBOM.";
    if (response.status === 403) throw "You do not have permission to upload this SBOM.";
    if (response.status === 413) throw "The SBOM exceeds the upload limit.";
    const payload = await response.json();
    if (payload.unfinished_id) this.unfinished = payload.unfinished_id;
    if (!response.ok) throw payload.error || "Unable to upload the SBOM. Please retry.";
    return payload;
  },

  async discard() {
    try {
      await this.request("DELETE", `${this.$root.dataset.uploads}/${this.unfinished}/parts`);
      this.unfinished = "";
      this.error = "";
    } catch (error) {
      this.error = typeof error === "string" ? error : "Unable to discard the upload. Please retry.";
    }
  },

  async upload() {
    if (this.uploading) return;
    const file = this.$refs.file.files[0];
    this.uploading = true;
    this.progress = 0;
    this.error = "";
    try {
      const { id, part_size } = await this.request(
        "POST", this.$root.action, JSON.stringify({ filename: file.name, size: file.size }),
      );
      this.unfinished = id;
      const url = `${this.$root.dataset.uploads}/${id}`;
      for (let offset = 0; offset < file.size; offset += part_size) {
        const part = file.slice(offset, offset + part_size);
        await this.request("PUT", `${url}/parts/${offset / part_size}`, part);
        this.progress = Math.floor(100 * (offset + part.size) / file.size);
      }
      const job = await this.request("POST", url + "/complete");
      this.unfinished = "";
      location.assign(this.$root.dataset.progressUrl.replace("__id__", encodeURIComponent(job.id)));
    } catch (error) {
      this.error = typeof error === "string" ? error : "Upload interrupted. Retry with the same file.";
    } finally {
      this.uploading = false;
    }
  },
}));
