Alpine.data("storyUpload", () => {
  let activePart;
  let storageKey;
  const hex = (bytes) =>
    Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return {
    id: "",
    busy: false,
    sending: false,
    progress: 0,
    message: "",
    error: "",

    select(file) {
      this.error = "";
      this.message = "";
      this.progress = 0;
      if (!file) return;
      storageKey =
        `story-upload:${this.$root.dataset.owner}:${file.size}:${file.lastModified}`;
      this.id = sessionStorage.getItem(storageKey) || "";
      if (this.id) {
        this.message =
          "Previous upload found. Resume to verify the file and continue.";
      }
    },

    // XMLHttpRequest exposes upload progress even on a slow first part.
    request(method, path, body, offset = 0) {
      return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open(method, this.$root.action + path);
        xhr.responseType = "json";
        // Allow slow connections an hour per part. Control requests carry no file data.
        xhr.timeout = method === "PUT" ? 60 * 60_000 : 60_000;
        xhr.ontimeout = () =>
          reject(
            method === "POST" && path
              ? "Could not confirm upload. Check My Tasks before retrying."
              : "Transfer timed out. Retry to continue.",
          );
        xhr.setRequestHeader("X-CSRF-TOKEN", getCSRFToken());
        if (method === "PUT") {
          activePart = xhr;
          this.sending = true;
          xhr.setRequestHeader("Content-Type", "application/octet-stream");
          xhr.upload.onprogress = (event) => {
            this.progress = Math.floor(
              100 * (offset + event.loaded) / this.$refs.file.files[0].size,
            );
          };
        } else if (body) {
          xhr.setRequestHeader("Content-Type", "application/json");
        }
        xhr.onabort = () => reject("Upload paused. Resume when ready.");
        xhr.onerror = () =>
          reject("Connection interrupted. Retry to continue.");
        xhr.onload = () => {
          if (xhr.status === 404) this.forget();
          if (
            xhr.status === 204 ||
            (xhr.status >= 200 && xhr.status < 300 && xhr.response)
          ) {
            resolve(xhr.response);
          } else {
            reject(
              xhr.response?.error ||
                "Transfer failed. Check your connection and sign-in.",
            );
          }
        };
        xhr.send(body);
      });
    },

    reserve(size) {
      // Remember the request before sending it. A lost response must not consume another slot.
      const key = storageKey + ":reservation";
      const reservation = sessionStorage.getItem(key) ||
        hex(crypto.getRandomValues(new Uint8Array(16)));
      sessionStorage.setItem(key, reservation);
      return this.request("POST", "", JSON.stringify({ size, reservation }));
    },

    forget() {
      sessionStorage.removeItem(storageKey);
      sessionStorage.removeItem(storageKey + ":reservation");
      this.id = "";
    },

    async discard() {
      this.busy = true;
      this.error = "";
      try {
        await this.request("DELETE", "/" + this.id);
        this.forget();
        this.message = "Upload discarded.";
        this.progress = 0;
      } catch (message) {
        this.error = message;
      } finally {
        this.busy = false;
      }
    },

    pause() {
      activePart?.abort();
    },

    async upload() {
      if (this.busy) return;
      const file = this.$refs.file.files[0];
      this.busy = true;
      this.message = "";
      this.error = "";
      try {
        if (file.size <= 1_000_000) {
          try {
            const bytes = new Uint8Array(await file.arrayBuffer());
            // UTF-16 and UTF-32 JSON start with a zero byte in the first four. Core decodes those.
            if (!bytes.subarray(0, 4).includes(0)) {
              JSON.parse(
                new TextDecoder("utf-8", { fatal: true }).decode(bytes),
              );
            }
          } catch {
            this.error = "Invalid JSON file.";
            return;
          }
        }
        const state = this.id
          ? await this.request("GET", "/" + this.id)
          : await this.reserve(file.size);
        this.id = state.id;
        sessionStorage.setItem(storageKey, this.id);
        if (state.state === "writing") {
          const size = state.part_size;
          for (let index = 0; index * size < file.size; index++) {
            const offset = index * size;
            const part = file.slice(offset, offset + size);
            // Without Web Crypto the server verifies re-sent parts against the same digests.
            if (state.checksums[index] && crypto.subtle) {
              this.message = "Verifying previous upload…";
              const digest = await crypto.subtle.digest(
                "SHA-256",
                await part.arrayBuffer(),
              );
              if (hex(new Uint8Array(digest)) !== state.checksums[index]) {
                this.error =
                  "This file differs from the previous upload. Select the original or discard it.";
                return;
              }
              continue;
            }
            this.message = "Uploading…";
            await this.request("PUT", `/${this.id}/${index}`, part, offset);
            this.sending = false;
          }
          this.message = "Queuing import…";
          await this.request("POST", "/" + this.id);
        }
        this.forget();
        const tasks = new URL(this.$root.dataset.tasks, location.href);
        tasks.searchParams.set("search", state.id);
        location.assign(tasks);
      } catch (message) {
        this.error = typeof message === "string"
          ? message
          : "Unable to upload the file. Retry to continue.";
      } finally {
        this.sending = false;
        this.busy = false;
      }
    },
  };
});
