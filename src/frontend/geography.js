import L from "leaflet";

const austria = [[46.36, 9.53], [49.03, 17.17]];
class AssetGeography extends HTMLElement {
  connectedCallback() {
    const map = L.map(this.querySelector("[data-map]"), { zoomSnap: 0.25 }).fitBounds(austria);
    this.map = map;
    const status = this.querySelector("[data-map-status]");
    this.controller = new AbortController();
    fetch(this.dataset.boundaries, { signal: this.controller.signal })
      .then(response => {
        if (!response.ok) throw new Error();
        return response.json();
      })
      .then(data => {
        L.geoJSON(data, {
          style: { color: "#64748b", weight: 1, fillColor: "#94a3b8", fillOpacity: 0.18 },
          onEachFeature(feature, layer) {
            const name = document.createElement("span");
            name.textContent = feature.properties.name;
            layer.bindTooltip(name, { sticky: true });
          },
        }).addTo(map).bringToBack();
      })
      .catch(error => {
        if (error.name !== "AbortError") status.textContent = "District boundaries could not be loaded.";
      });

    for (const line of JSON.parse(this.querySelector("[data-lines]").textContent)) {
      L.polyline(line, { color: "#6366f1", dashArray: "5 4", interactive: false }).addTo(map);
    }
    const bounds = L.latLngBounds([]);
    const sites = this.querySelectorAll("template[data-lat]");
    for (const site of sites) {
      const point = [Number(site.dataset.lat), Number(site.dataset.lon)];
      bounds.extend(point);
      const dot = document.createElement("span");
      dot.className = "terrain-pin";
      dot.dataset.severity = site.dataset.severity;
      dot.dataset.marked = site.dataset.marked;
      dot.textContent = site.dataset.badge;
      const label = document.createElement("span");
      label.textContent = site.dataset.label;
      const marker = L.marker(point, {
        icon: L.divIcon({ className: "", html: dot, iconSize: null, iconAnchor: [4, 8] }),
        title: site.dataset.label, alt: site.dataset.label,
      }).addTo(map);
      marker.getElement().setAttribute("aria-label", site.dataset.label);
      marker.bindTooltip(label).bindPopup(() => site.content.firstElementChild.cloneNode(true));
    }
    const sizePins = () => this.toggleAttribute("data-compact", sites.length > 25 && map.getZoom() < 10);
    map.on("zoomend", sizePins);
    sizePins();
    const fit = this.querySelector("[data-fit]");
    fit.disabled = !bounds.isValid();
    fit.onclick = () => map.fitBounds(bounds, { padding: [30, 30], maxZoom: 13 });
    const home = this.querySelector("[data-austria]");
    home.disabled = false;
    home.onclick = () => map.fitBounds(austria);
    const pick = this.querySelector("[data-pick]");
    if (pick) {
      pick.disabled = false;
      pick.onclick = () => {
        const picking = pick.getAttribute("aria-pressed") !== "true";
        pick.setAttribute("aria-pressed", String(picking));
        status.textContent = picking ? "Click a point on the map, then save the coordinates." : "";
      };
      map.on("click", event => {
        if (pick.getAttribute("aria-pressed") !== "true") return;
        const form = this.closest("section").querySelector("#asset-inspector form");
        const point = event.latlng.wrap();
        form.elements.latitude.value = point.lat.toFixed(6);
        form.elements.longitude.value = point.lng.toFixed(6);
        pick.setAttribute("aria-pressed", "false");
        status.textContent = "Coordinates selected.";
        form.querySelector('[value="place"]').focus();
      });
    }
  }

  disconnectedCallback() {
    this.controller.abort();
    this.map.remove();
  }
}

customElements.define("asset-geography", AssetGeography);
