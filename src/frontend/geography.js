import L from "leaflet";

const austria = [[46.36, 9.53], [49.03, 17.17]];
const cityStyles = {
  district: { color: "light-dark(#9bb2aa, #587580)", weight: 1.3, fillColor: "light-dark(#f6f3e8, #253740)", fillOpacity: 1 },
  green: { stroke: false, fillColor: "light-dark(#b1d5b6, #284b40)", fillOpacity: 0.9 },
  water: { stroke: false, fillColor: "light-dark(#8ccad8, #305d72)", fillOpacity: 1 },
  road: { color: "light-dark(#d8d1bd, #465b63)", weight: 1 },
  arterial: { color: "light-dark(#cdb497, #847c6f)", weight: 1.5 },
};

class AssetGeography extends HTMLElement {
  connectedCallback() {
    const map = L.map(this.querySelector("[data-map]"), { zoomSnap: 0.25 }).fitBounds(austria);
    this.map = map;
    const status = this.querySelector("[data-map-status]");
    this.controller = new AbortController();
    const fullscreen = this.querySelector("[data-fullscreen]");
    if (document.fullscreenEnabled) {
      fullscreen.hidden = false;
      fullscreen.onclick = async () => {
        try {
          if (document.fullscreenElement === this) await document.exitFullscreen();
          else await this.requestFullscreen();
        } catch {
          status.textContent = "The browser could not switch fullscreen mode.";
        }
      };
      this.addEventListener("fullscreenchange", () => {
        const active = document.fullscreenElement === this;
        fullscreen.textContent = active ? "Exit fullscreen" : "Fullscreen map";
        fullscreen.setAttribute("aria-pressed", String(active));
        map.invalidateSize();
      }, { signal: this.controller.signal });
    }
    L.control.scale({ imperial: false }).addTo(map);
    map.createPane("cityBasemap").style.zIndex = 350;
    map.createPane("districtNames").style.zIndex = 450;
    for (const [url, city] of [[this.dataset.boundaries, false], [this.dataset.vienna, true]]) {
      fetch(url, { signal: this.controller.signal })
        .then(response => {
          if (!response.ok) throw new Error();
          return response.json();
        })
        .then(data => {
          L.geoJSON(data, {
            pane: city ? "cityBasemap" : "tilePane",
            style: feature => city ? cityStyles[feature.properties.layer] :
              { color: "light-dark(#a9beb6, #536b72)", weight: 1, fillColor: "light-dark(#e1e9df, #293b42)", fillOpacity: 1 },
            onEachFeature(feature, layer) {
              if (!feature.properties.name) return;
              const name = document.createElement("span");
              name.textContent = feature.properties.name;
              layer.bindTooltip(name, city ? { permanent: true, direction: "center", className: "terrain-district", pane: "districtNames" } : { sticky: true });
            },
          }).addTo(map);
        })
        .catch(error => {
          if (error.name !== "AbortError") status.textContent = "Some map layers could not be loaded.";
        });
    }

    for (const line of JSON.parse(this.querySelector("[data-lines]").textContent)) {
      L.polyline(line, { color: "#6366f1", dashArray: "5 4", interactive: false }).addTo(map);
    }
    for (const path of this.querySelectorAll("template[data-terrain-path]")) {
      const label = document.createElement("span");
      label.textContent = path.content.textContent;
      L.polyline(JSON.parse(path.dataset.terrainPath), { color: "#168676", weight: 4 }).bindTooltip(label).addTo(map);
    }
    const bounds = L.latLngBounds([]);
    const sites = this.querySelectorAll("template[data-lat]");
    for (const site of sites) {
      const point = [Number(site.dataset.lat), Number(site.dataset.lon)];
      bounds.extend(point);
      const pin = site.content.querySelector(".terrain-pin").cloneNode(true);
      const label = document.createElement("span");
      label.textContent = site.dataset.label;
      const marker = L.marker(point, {
        icon: L.divIcon({ className: "terrain-marker", html: pin, iconSize: null, iconAnchor: [12, 12] }),
        title: site.dataset.label, alt: site.dataset.label,
      }).addTo(map);
      marker.getElement().setAttribute("aria-label", site.dataset.label);
      marker.bindTooltip(label).bindPopup(() => site.content.querySelector("ul").cloneNode(true), { maxHeight: 220 });
    }
    const sizePins = () => {
      this.toggleAttribute("data-compact", sites.length > 25 && map.getZoom() < 13);
      this.toggleAttribute("data-city-detail", map.getZoom() >= 12.5);
    };
    map.on("zoomend", sizePins);
    sizePins();
    const fit = this.querySelector("[data-fit]");
    fit.disabled = !bounds.isValid();
    fit.onclick = () => map.fitBounds(bounds, { padding: [45, 40], maxZoom: 13 });
    if (bounds.isValid()) fit.onclick();
    map.createPane("networkLabels").style.zIndex = 550;
    const labelPositions = [];
    for (const segment of this.querySelectorAll("template[data-segment]")) {
      const members = JSON.parse(segment.dataset.members);
      if (!members.length) continue;
      const center = map.latLngToLayerPoint(L.latLngBounds(members).getCenter()).add([0, -26]);
      while (labelPositions.some(other => Math.abs(center.x - other.x) < 112 && Math.abs(center.y - other.y) < 24)) center.y += 25;
      labelPositions.push(center);
      const position = map.layerPointToLatLng(center);
      for (const member of members) L.polyline([position, member], { color: "#518db9", weight: 2, interactive: false }).addTo(map);
      L.tooltip({ permanent: true, interactive: true, direction: "center", className: "terrain-map-segment", pane: "networkLabels" })
        .setLatLng(position).setContent(segment.content.firstElementChild.cloneNode(true)).addTo(map);
    }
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
