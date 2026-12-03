import L from "leaflet";

const austria = [[46.36, 9.53], [49.03, 17.17]];
const cityStyles = {
  district: { color: "#9bb2aa", weight: 1.3, fillColor: "#f6f3e8", fillOpacity: 1 },
  green: { stroke: false, fillColor: "#b1d5b6", fillOpacity: 0.9 },
  water: { stroke: false, fillColor: "#8ccad8", fillOpacity: 1 },
  road: { color: "#d8d1bd", weight: 1 },
  arterial: { color: "#cdb497", weight: 1.5 },
};

class AssetGeography extends HTMLElement {
  connectedCallback() {
    const map = L.map(this.querySelector("[data-map]"), { zoomSnap: 0.25 }).fitBounds(austria);
    this.map = map;
    const status = this.querySelector("[data-map-status]");
    this.controller = new AbortController();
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
              { color: "#a9beb6", weight: 1, fillColor: "#e1e9df", fillOpacity: 1 },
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
