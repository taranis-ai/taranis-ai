Alpine.data("storyUpload", (owner) => {
  const reservationKey = `story-upload:${owner}:reservation`;
  let fileKey, submittedFile;
  const hex = (bytes) =>
    Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");

  return {
    id: "",
    requesting: false,
    uploading: false,
    xhr: null,
    progress: 0,
    error: "",

    get busy() {
      return this.requesting || this.uploading;
    },

    select(file) {
      this.$refs.result.replaceChildren();
      this.error = "";
      fileKey = file &&
        `story-upload:${owner}:${file.size}:${file.lastModified}`;
      this.id = fileKey && sessionStorage.getItem(fileKey);
    },

    prepare({ body }) {
      this.error = "";
      const file = this.$refs.file.files[0];
      if (this.id) {
        body.delete("file");
        body.set("file_id", this.id);
        if (file === submittedFile) body.set("submitted", "1");
        return;
      }

      // Small files use the ordinary multipart form unless we still need
      // to recover a reservation whose response never reached this tab.
      let pending = JSON.parse(sessionStorage.getItem(reservationKey));
      if (!pending && file.size <= 1_000_000) return;
      body.delete("file");
      if (!pending) {
        pending = {
          size: file.size,
          reservation: hex(crypto.getRandomValues(new Uint8Array(16))),
        };
        sessionStorage.setItem(reservationKey, JSON.stringify(pending));
      }
      body.set("reservation", pending.reservation);
      body.set("size", pending.size);
      if (pending.size !== file.size) body.set("operation", "recover");
    },

    forget() {
      sessionStorage.removeItem(this.id ? fileKey : reservationKey);
      submittedFile = undefined;
      this.id = "";
    },

    async sendParts({ id, part_size: size, checksums }) {
      const file = this.$refs.file.files[0];
      if (!this.id) {
        sessionStorage.setItem(fileKey, id);
        sessionStorage.removeItem(reservationKey);
        this.id = id;
      }
      this.uploading = true;
      this.progress = 0;
      try {
        for (let index = 0; index * size < file.size; index++) {
          const offset = index * size;
          const part = file.slice(offset, offset + size);
          // Without Web Crypto, Core verifies re-sent parts against its digests.
          if (checksums[index] && crypto.subtle) {
            const digest = await crypto.subtle.digest(
              "SHA-256",
              await part.arrayBuffer(),
            );
            if (hex(new Uint8Array(digest)) !== checksums[index]) {
              this.error =
                "This file differs from the previous upload. Select the original or discard it.";
              return;
            }
          } else {
            await this.sendPart(part, index, offset, file.size);
          }
        }
        submittedFile = file;
        this.$root.requestSubmit(this.$refs.complete);
      } catch (message) {
        this.error = typeof message === "string"
          ? message
          : "Unable to upload the file. Retry to continue.";
      } finally {
        this.xhr = null;
        this.uploading = false;
      }
    },

    // Only the binary part needs XMLHttpRequest for byte progress and Pause.
    sendPart(part, index, offset, total) {
      return new Promise((resolve, reject) => {
        const xhr = this.xhr = new XMLHttpRequest();
        xhr.open("PUT", `${this.$root.action}/${this.id}/${index}`);
        xhr.responseType = "json";
        xhr.timeout = 60 * 60_000;
        xhr.setRequestHeader("X-CSRF-TOKEN", getCSRFToken());
        xhr.setRequestHeader("Content-Type", "application/octet-stream");
        xhr.upload.onprogress = ({ loaded }) => {
          this.progress = Math.floor(100 * (offset + loaded) / total);
        };
        xhr.ontimeout = () => reject("Transfer timed out. Retry to continue.");
        xhr.onabort = () => reject("Upload paused. Resume when ready.");
        xhr.onerror = () =>
          reject("Connection interrupted. Retry to continue.");
        xhr.onload = () => {
          if (xhr.status === 204) return resolve();
          if (xhr.status === 404) this.forget();
          reject(
            xhr.response?.error ||
              "Transfer failed. Check your connection and sign-in.",
          );
        };
        xhr.send(part);
      });
    },
  };
});
