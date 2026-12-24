Alpine.data("reportEditor", () => {
  let storageKey;
  const wide = matchMedia("(min-width: 1536px)");
  return {
    dirty: false,
    saving: false,
    copied: false,
    storiesVisible: false,
    previewVisible: false,
    expanded: false,
    drawer: false,
    productId: "",
    previewFailed: false,
    storyError: false,

    init() {
      const { userId, reportId, dirty, hasStories } = this.$el.dataset;
      this.dirty = dirty === "true";
      this.storiesVisible = hasStories === "true";
      if (reportId && reportId !== "0") {
        storageKey = `taranis.report:${userId}:${reportId}`;
        try {
          const saved = JSON.parse(sessionStorage.getItem(storageKey));
          if (saved) {
            this.storiesVisible = saved.stories === true;
            this.previewVisible = saved.preview === true &&
              !!this.$refs.preview;
            if (saved.product && this.$refs.product) {
              const chooser = this.$refs.product;
              chooser.value = saved.product;
              if (chooser.selectedIndex === -1) chooser.value = "";
              this.productId = chooser.value;
            }
          }
        } catch { /* Storage is optional. */ }
      }
      this.resize();
      if (this.previewVisible && this.productId) {
        this.$nextTick(() => this.selectProduct());
      }
    },

    resize() {
      this.drawer = !matchMedia("(min-width: 1024px)").matches;
      if (!wide.matches && this.previewVisible) this.storiesVisible = false;
    },

    remember() {
      if (!storageKey) return;
      try {
        sessionStorage.setItem(
          storageKey,
          JSON.stringify({
            stories: this.storiesVisible,
            preview: this.previewVisible,
            product: this.productId,
          }),
        );
      } catch { /* Keep editing if storage is disabled. */ }
    },

    togglePanel(panel) {
      if (panel === "stories") {
        this.storiesVisible = this.expanded || !this.storiesVisible;
        if (!wide.matches) this.previewVisible = false;
      } else {
        this.previewVisible = !this.previewVisible;
        if (!wide.matches) this.storiesVisible = false;
        if (this.previewVisible && this.productId) this.selectProduct();
      }
      this.expanded = false;
      if (!this.previewVisible && this.$refs.refresh) {
        htmx.trigger(this.$refs.refresh, "htmx:abort");
        this.$refs.preview.replaceChildren();
      }
      this.remember();
    },

    closeOverlay(event) {
      if (event?.target.closest("[popover]")) return;
      if (this.expanded) this.expanded = false;
      else if (this.drawer && (this.storiesVisible || this.previewVisible)) {
        this.togglePanel(this.previewVisible ? "preview" : "stories");
      }
    },

    selectProduct() {
      this.productId = this.$refs.product.value;
      this.remember();
      if (this.productId) htmx.trigger(this.$refs.refresh, "preview:refresh");
    },

    configurePreview(event) {
      const { ctx } = event.detail;
      const source = ctx.sourceEvent;
      if (
        !this.previewVisible || !this.productId ||
        (source.type === "realtime:product.rendered" &&
          source.detail.resource?.id !== this.productId)
      ) {
        event.preventDefault();
        return;
      }
      this.previewFailed = false;
      this.$refs.preview.replaceChildren();
      ctx.request.action = this.$refs.product.selectedOptions[0].dataset.url;
    },

    warnOnLeave(event) {
      if (this.saving || (!this.dirty && !hasCommentDraft())) return;
      event.preventDefault();
      event.returnValue = true;
    },

    revealInvalidField(event) {
      if (!this.expanded && !this.drawer) return;
      this.expanded = false;
      this.closeOverlay();
      event.target.closest("[inert]")?.removeAttribute("inert");
    },

    async copyId() {
      try {
        await navigator.clipboard.writeText(this.$refs.reportId.textContent);
        this.copied = true;
      } catch {
        document.getSelection().selectAllChildren(this.$refs.reportId);
      }
    },
  };
});

// A drop submits the same draft move as the native buttons. Keep the existing
// cards in place until the server returns their new order and form values.
Alpine.data("reportStoryList", () => {
  let sortable;
  return {
    init() {
      if (!globalThis.Sortable) return;
      const element = this.$el;
      const pool = !element.hasAttribute("data-drop");
      const lists = element.closest("#report").querySelectorAll("[data-drop]");
      sortable = Sortable.create(element, {
        group: { name: "report", put: !pool, pull: pool ? "clone" : true },
        sort: !pool,
        handle: "[data-handle]",
        draggable: "[data-story]",
        ghostClass: "report-insertion",
        animation: 120,
        onStart: ({ item, from }) => {
          for (const list of lists) {
            const duplicate = Array.from(list.children).some((card) =>
              card.dataset.story === item.dataset.story
            );
            list.toggleAttribute("data-valid", list === from || !duplicate);
          }
        },
        onMove: ({ to }) => to.hasAttribute("data-valid"),
        onEnd: ({ item, clone, from, to, oldIndex, newIndex }) => {
          for (const list of lists) list.removeAttribute("data-valid");
          if (from === to && oldIndex === newIndex) return;
          if (pool) clone.replaceWith(item);
          else {
            item.remove();
            from.insertBefore(item, from.children[oldIndex] || null);
          }
          this.$refs.drop.setAttribute(
            "hx-vals",
            JSON.stringify({
              story: item.dataset.story,
              source_field: from.dataset.drop,
              target_field: to.dataset.drop,
              position: newIndex,
            }),
          );
          this.$refs.drop.click();
        },
      });
    },
    destroy() {
      sortable?.destroy();
    },
  };
});
