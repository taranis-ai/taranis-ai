Alpine.data("storyUpload", () => {
  let activePart;
  let storageKey;
  let reservationKey;
  let submittedFile;
  const hex = (bytes) =>
    Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return {
    id: "",
    busy: false,
    sending: false,
    progress: 0,
    message: "",
    error: "",
    previousTask: "",

    select(file) {
      this.error = "";
      this.message = "";
      this.previousTask = "";
      this.progress = 0;
      if (!file) return;
      const owner = `story-upload:${this.$root.dataset.owner}`;
      storageKey = `${owner}:${file.size}:${file.lastModified}`;
      reservationKey = `${owner}:reservation`;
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
          if (!path && [400, 413, 429].includes(xhr.status)) {
            sessionStorage.removeItem(reservationKey);
          }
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

    async reserve(size) {
      // Until an ID comes back, the previous request is the only way to free its slot.
      let body = sessionStorage.getItem(reservationKey);
      if (body && JSON.parse(body).size !== size) {
        const previous = await this.request("POST", "", body);
        if (previous.state === "writing") {
          await this.request("DELETE", "/" + previous.id);
        }
        body = null;
      }
      if (!body) {
        const reservation = hex(crypto.getRandomValues(new Uint8Array(16)));
        body = JSON.stringify({ size, reservation });
        sessionStorage.setItem(reservationKey, body);
      }
      const state = await this.request("POST", "", body);
      sessionStorage.setItem(storageKey, state.id);
      sessionStorage.removeItem(reservationKey);
      return state;
    },

    forget() {
      sessionStorage.removeItem(storageKey);
      submittedFile = undefined;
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
      this.previousTask = "";
      try {
        if (file.size <= 1_000_000) {
          try {
            const bytes = new Uint8Array(await file.arrayBuffer());
            const [a, b, c, d] = bytes;
            const little = (a === 0xff && b === 0xfe) || (a !== 0 && b === 0);
            const big = (a === 0xfe && b === 0xff) || a === 0;
            // TextDecoder lacks UTF-32. Only defer matching four-byte sequences to Core.
            const utf32 = bytes.length % 4 === 0 &&
              ((little && c === 0 && d === 0) ||
                (a === 0 && b === 0 &&
                  (c === 0 || (c === 0xfe && d === 0xff))));
            if (!utf32) {
              const encoding = little ? "utf-16le" : big ? "utf-16be" : "utf-8";
              JSON.parse(
                new TextDecoder(encoding, { fatal: true }).decode(bytes),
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
        const tasks = new URL(this.$root.dataset.tasks, location.href);
        tasks.searchParams.set("search", state.id);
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
          submittedFile = file;
          await this.request("POST", "/" + this.id);
        } else if (file !== submittedFile) {
          // A newly selected file can share the previous file's size and timestamp.
          this.forget();
          this.previousTask = tasks.href;
          this.message =
            "An earlier import was already submitted. Check it before starting a new import.";
          return;
        }
        this.forget();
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
