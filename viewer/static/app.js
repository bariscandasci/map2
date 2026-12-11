const protocol = new pmtiles.Protocol();
maplibregl.addProtocol("pmtiles", protocol.tile);

const CITIES = {
  ankara: [[32.5, 39.75], [33.05, 40.12]],
  istanbul: [[28.2, 40.8], [29.65, 41.4]],
};

const CITY_LABELS = { ankara: "Ankara", istanbul: "İstanbul" };

function basemapUrl(city) {
  return `pmtiles://${location.origin}/${city}_basemap.pmtiles`;
}

const LAYERS = ["duraklar", "hatlar", "places"];
const controllers = {};

const ROAD_GROUPS = [
  {
    id: "minor",
    classes: ["service", "pedestrian", "footway", "path", "cycleway", "track"],
    fill: "#f4f0e8",
    casing: "#e4ddd0",
    width: [14, 0.7, 16, 1.3],
    casingWidth: [14, 1.6, 16, 2.5],
  },
  {
    id: "local",
    classes: ["residential", "living_street", "unclassified", "unknown"],
    fill: "#ffffff",
    casing: "#e6dfd3",
    width: [13, 1.1, 15, 2.5, 17, 4.2],
    casingWidth: [13, 2.2, 15, 4.2, 17, 6.4],
  },
  {
    id: "tertiary",
    classes: ["tertiary"],
    fill: "#fbfaf6",
    casing: "#e3dccf",
    width: [12, 1.15, 15, 3.5, 17, 6],
    casingWidth: [12, 2.3, 15, 5.4, 17, 8.4],
  },
  {
    id: "secondary",
    classes: ["secondary"],
    fill: "#ffffff",
    casing: "#ddd5c6",
    width: [11, 1.3, 14, 3.4, 16, 6.2],
    casingWidth: [11, 2.6, 14, 5.4, 16, 8.8],
  },
  {
    id: "primary",
    classes: ["primary"],
    fill: "#ffffff",
    casing: "#d5cec0",
    width: [9, 1.3, 12, 3.1, 15, 6.4, 17, 9],
    casingWidth: [9, 2.5, 12, 5, 15, 9, 17, 12],
  },
  {
    id: "highway",
    classes: ["motorway", "trunk"],
    fill: "#f6d365",
    casing: "#e0b34a",
    width: [7, 1.6, 11, 3.4, 14, 6.2, 16, 10],
    casingWidth: [7, 2.8, 11, 5.2, 14, 8.6, 16, 13],
  },
];

function zoomWidth(stops) {
  const expression = ["interpolate", ["linear"], ["zoom"]];
  for (let index = 0; index < stops.length; index += 2) {
    expression.push(stops[index], stops[index + 1]);
  }
  return expression;
}

function classFilter(classes) {
  return ["match", ["get", "class"], classes, true, false];
}

function roadLayers() {
  const layers = [];
  for (const group of ROAD_GROUPS) {
    const filter = classFilter(group.classes);
    layers.push({
      id: `road-${group.id}-casing`,
      type: "line",
      source: "basemap",
      "source-layer": "roads",
      filter,
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": group.casing,
        "line-width": zoomWidth(group.casingWidth),
      },
    });
    layers.push({
      id: `road-${group.id}`,
      type: "line",
      source: "basemap",
      "source-layer": "roads",
      filter,
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": group.fill,
        "line-width": zoomWidth(group.width),
      },
    });
  }
  return layers;
}

const map = new maplibregl.Map({
  container: "map",
  style: {
    version: 8,
    glyphs: "/fonts/{fontstack}/{range}.pbf",
    sources: {
      basemap: {
        type: "vector",
        url: basemapUrl("ankara"),
        attribution: "© Overture Maps, OpenStreetMap",
        minzoom: 7,
        maxzoom: 15,
      },
      satellite: {
        type: "raster",
        tiles: ["https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"],
        tileSize: 256,
        attribution: "Esri, Maxar, Earthstar Geographics",
        maxzoom: 19,
      },
    },
    layers: [
      { id: "land", type: "background", paint: { "background-color": "#f2efe9" } },
      { id: "satellite", type: "raster", source: "satellite", layout: { visibility: "none" } },
      {
        id: "landuse-fill",
        type: "fill",
        source: "basemap",
        "source-layer": "landuse",
        paint: {
          "fill-color": [
            "match", ["get", "kind"],
            "forest", "#b9d9a8",
            "park", "#cde7bd",
            "grass", "#dcebcc",
            "sports", "#c6e4c0",
            "wetland", "#c9e2d3",
            "cemetery", "#cfe0c9",
            "farm", "#eeebd2",
            "campus", "#ebe4d3",
            "industrial", "#e7e2ea",
            "commercial", "#f1e2dc",
            "military", "#e9e0d9",
            "#f3efe6",
          ],
          "fill-opacity": ["interpolate", ["linear"], ["zoom"], 7, 0.55, 12, 0.85, 15, 1],
        },
      },
      {
        id: "water-fill",
        type: "fill",
        source: "basemap",
        "source-layer": "water",
        filter: ["==", ["geometry-type"], "Polygon"],
        paint: { "fill-color": "#a9d3ec", "fill-antialias": false },
      },
      {
        id: "water-line",
        type: "line",
        source: "basemap",
        "source-layer": "water",
        filter: ["==", ["geometry-type"], "LineString"],
        layout: { "line-cap": "round", "line-join": "round" },
        paint: {
          "line-color": "#a9d3ec",
          "line-width": [
            "interpolate", ["linear"], ["zoom"],
            9, ["match", ["get", "kind"], "river", 1.2, 0.4],
            13, ["match", ["get", "kind"], "river", 2.6, 1],
            16, ["match", ["get", "kind"], "river", 6, 2],
          ],
        },
      },
      {
        id: "building-shadow",
        type: "fill",
        source: "basemap",
        "source-layer": "buildings",
        minzoom: 14,
        paint: {
          "fill-color": "#d8d1c4",
          "fill-translate": [1.1, 1.4],
          "fill-opacity": 0.45,
        },
      },
      {
        id: "building-fill",
        type: "fill",
        source: "basemap",
        "source-layer": "buildings",
        minzoom: 14,
        paint: {
          "fill-color": "#e6e0d4",
          "fill-outline-color": "#d4cdc0",
        },
      },
      {
        id: "building-outline",
        type: "line",
        source: "basemap",
        "source-layer": "buildings",
        minzoom: 14,
        layout: { visibility: "none" },
        paint: { "line-color": "rgba(255,255,255,0.88)", "line-width": 0.9 },
      },
      ...roadLayers(),
      {
        id: "road-label-major",
        type: "symbol",
        source: "basemap",
        "source-layer": "roads",
        minzoom: 11,
        filter: ["all", ["has", "name"], classFilter(["motorway", "trunk", "primary", "secondary", "tertiary"])],
        layout: {
          "symbol-placement": "line",
          "text-field": ["get", "name"],
          "text-font": ["Noto Sans Regular"],
          "text-size": ["interpolate", ["linear"], ["zoom"], 11, 11, 15, 14],
          "text-max-angle": 28,
          "symbol-spacing": 320,
          "text-padding": 4,
        },
        paint: {
          "text-color": "#4a433a",
          "text-halo-color": "#f7f4ee",
          "text-halo-width": 1.6,
        },
      },
      {
        id: "road-label-local",
        type: "symbol",
        source: "basemap",
        "source-layer": "roads",
        minzoom: 14,
        filter: ["all", ["has", "name"], classFilter(["residential", "living_street", "unclassified"])],
        layout: {
          "symbol-placement": "line",
          "text-field": ["get", "name"],
          "text-font": ["Noto Sans Regular"],
          "text-size": ["interpolate", ["linear"], ["zoom"], 14, 11, 17, 14],
          "text-max-angle": 25,
          "symbol-spacing": 240,
          "text-padding": 6,
        },
        paint: {
          "text-color": "#5c564c",
          "text-halo-color": "#f7f4ee",
          "text-halo-width": 1.4,
        },
      },
      {
        id: "building-number",
        type: "symbol",
        source: "basemap",
        "source-layer": "buildings",
        minzoom: 17,
        filter: ["has", "kapi"],
        layout: {
          "text-field": ["to-string", ["get", "kapi"]],
          "text-font": ["Noto Sans Regular"],
          "text-size": ["interpolate", ["linear"], ["zoom"], 17, 10, 18, 12],
          "text-letter-spacing": 0.03,
          "text-padding": 2,
          "text-max-width": 8,
          "text-allow-overlap": false,
          "text-optional": true,
        },
        paint: {
          "text-color": "#6f6860",
          "text-halo-color": "#f7f4ee",
          "text-halo-width": 1.15,
          "text-halo-blur": 0.2,
        },
      },
      {
        id: "place-label-minor",
        type: "symbol",
        source: "basemap",
        "source-layer": "labels",
        minzoom: 11,
        filter: ["match", ["get", "kind"], ["semt", "semt_kucuk", "koy"], true, false],
        layout: {
          "text-field": ["get", "name"],
          "text-font": ["Noto Sans Regular"],
          "text-size": ["interpolate", ["linear"], ["zoom"], 11, 11, 14, 13, 16, 15],
          "text-letter-spacing": 0.04,
          "text-max-width": 7,
          "symbol-sort-key": ["-", 0, ["get", "rank"]],
        },
        paint: {
          "text-color": "#6b6459",
          "text-halo-color": "rgba(247,244,238,0.95)",
          "text-halo-width": 1.6,
          "text-opacity": ["interpolate", ["linear"], ["zoom"], 16, 1, 17.5, 0],
        },
      },
      {
        id: "place-label-major",
        type: "symbol",
        source: "basemap",
        "source-layer": "labels",
        filter: ["match", ["get", "kind"], ["ilce", "sehir"], true, false],
        layout: {
          "text-field": ["get", "name"],
          "text-font": ["Noto Sans Regular"],
          "text-size": ["interpolate", ["linear"], ["zoom"], 7, 13, 10, 17, 13, 21],
          "text-letter-spacing": 0.12,
          "text-max-width": 8,
          "symbol-sort-key": ["-", 0, ["get", "rank"]],
        },
        paint: {
          "text-color": "#3b372f",
          "text-halo-color": "rgba(247,244,238,0.95)",
          "text-halo-width": 2,
          "text-opacity": ["interpolate", ["linear"], ["zoom"], 13, 1, 15.5, 0],
        },
      },
    ],
  },
  bounds: CITIES.ankara,
  fitBoundsOptions: { padding: 32 },
  maxZoom: 18,
});

map.addControl(new maplibregl.NavigationControl(), "top-right");
const searchInput = document.querySelector("#search");
const suggest = document.querySelector("#suggest");
const card = document.querySelector("#card");
let suggestTimer = 0;
let suggestItems = [];
let suggestIndex = -1;
let searchAbort = null;
let ignoreMapClick = false;
let basemapMode = "map";
let buildingToken = 0;

function setBasemap(mode) {
  basemapMode = mode === "satellite" ? "satellite" : "map";
  const satellite = basemapMode === "satellite";
  map.setLayoutProperty("satellite", "visibility", satellite ? "visible" : "none");
  for (const id of ["landuse-fill", "water-fill", "water-line"]) {
    map.setLayoutProperty(id, "visibility", satellite ? "none" : "visible");
  }
  for (const id of ["place-label-minor", "place-label-major"]) {
    map.setPaintProperty(id, "text-color", satellite ? "#ffffff" : id === "place-label-major" ? "#3b372f" : "#6b6459");
    map.setPaintProperty(id, "text-halo-color", satellite ? "rgba(17,17,17,0.85)" : "rgba(247,244,238,0.95)");
  }
  map.setLayoutProperty("building-shadow", "visibility", satellite ? "none" : "visible");
  map.setLayoutProperty("building-fill", "visibility", satellite ? "none" : "visible");
  map.setLayoutProperty("building-outline", "visibility", satellite ? "visible" : "none");
  for (const group of ROAD_GROUPS) {
    const casing = map.getLayer(`road-${group.id}-casing`);
    const fill = map.getLayer(`road-${group.id}`);
    if (!casing || !fill) continue;
    const major = group.id === "highway" || group.id === "primary";
    map.setPaintProperty(fill.id, "line-opacity", satellite ? (major ? 0.22 : 0) : 1);
    map.setPaintProperty(casing.id, "line-opacity", satellite ? (major ? 0.7 : 0.35) : 1);
    map.setPaintProperty(casing.id, "line-color", satellite ? "#ffffff" : group.casing);
  }
  map.setPaintProperty("road-label-major", "text-color", satellite ? "#ffffff" : "#4a433a");
  map.setPaintProperty("road-label-major", "text-halo-color", satellite ? "#111111" : "#f7f4ee");
  map.setPaintProperty("road-label-major", "text-halo-width", satellite ? 1.8 : 1.6);
  map.setPaintProperty("road-label-local", "text-color", satellite ? "#ffffff" : "#5c564c");
  map.setPaintProperty("road-label-local", "text-halo-color", satellite ? "#111111" : "#f7f4ee");
  map.setPaintProperty("road-label-local", "text-halo-width", satellite ? 1.7 : 1.4);
  if (map.getLayer("building-number")) {
    map.setPaintProperty("building-number", "text-color", satellite ? "#f3efe6" : "#6f6860");
    map.setPaintProperty("building-number", "text-halo-color", satellite ? "#1c1917" : "#f7f4ee");
    map.setPaintProperty("building-number", "text-halo-width", satellite ? 1.4 : 1.15);
  }
  for (const button of document.querySelectorAll("[data-basemap]")) {
    const on = button.dataset.basemap === basemapMode;
    button.classList.toggle("on", on);
    button.setAttribute("aria-pressed", on ? "true" : "false");
  }
}

function selectedLayers() {
  return [...document.querySelectorAll("[data-layer]:checked")].map((input) => input.dataset.layer);
}

function colorExpression(fallback) {
  return [
    "match",
    ["get", "mod"],
    "otobus", "#2563eb",
    "metrobus", "#d97706",
    "metro", "#dc2626",
    "tramvay", "#059669",
    "banliyo", "#7c3aed",
    "funikuler", "#64748b",
    fallback,
  ];
}

function cityName() {
  return document.querySelector("#city").value;
}

function hideSuggest() {
  suggest.hidden = true;
  suggest.replaceChildren();
  suggestItems = [];
  suggestIndex = -1;
}

function closeCard() {
  buildingToken += 1;
  card.hidden = true;
  if (map.getSource("focus")) {
    map.getSource("focus").setData({ type: "FeatureCollection", features: [] });
  }
  dimLines(false);
}

function ensureLayer(kind) {
  if (kind === "sokak" || kind === "mahalle") return;
  const layer = kind === "places" ? "places" : kind === "hat" ? "hatlar" : "duraklar";
  const input = document.querySelector(`[data-layer="${layer}"]`);
  if (input && !input.checked) {
    input.checked = true;
    refresh();
  }
}

// Bir kayıt seçiliyken diğer hatlar soluklaşır; seçili hat kırmızı vurguyla öne çıkar.
let defaultLineOpacity = null;
function dimLines(dim) {
  if (!map.getLayer("hatlar-line")) return;
  if (defaultLineOpacity === null) defaultLineOpacity = map.getPaintProperty("hatlar-line", "line-opacity");
  map.setPaintProperty("hatlar-line", "line-opacity", dim ? 0.1 : defaultLineOpacity);
}

function showFocus(collection) {
  const source = map.getSource("focus");
  const features = collection && collection.features ? collection.features : [];
  const hasLine = features.some((f) => f.geometry && /LineString/.test(f.geometry.type));
  if (source) source.setData(collection || { type: "FeatureCollection", features: [] });
  dimLines(hasLine);
}

function flyPadding() {
  const width = map.getContainer().clientWidth;
  return {
    top: 56,
    bottom: 56,
    left: Math.min(380, Math.max(16, Math.round(width * 0.34))),
    right: 28,
  };
}

function flyToDetail(detail) {
  const padding = flyPadding();
  if (detail.bounds) {
    const camera = map.cameraForBounds(
      [[detail.bounds[0], detail.bounds[1]], [detail.bounds[2], detail.bounds[3]]],
      { padding, maxZoom: detail.kind === "sokak" || detail.kind === "mahalle" ? 17 : 15 },
    );
    if (camera) {
      map.flyTo({ ...camera, essential: true, duration: 1300 });
      return;
    }
  }
  map.flyTo({ center: [detail.lng, detail.lat], zoom: 16, essential: true, duration: 1300 });
}

function renderSchedule(detail) {
  const box = document.querySelector("#card-extra");
  box.replaceChildren();
  const schedule = detail.schedule;
  if (!schedule) return;
  const el = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const info = schedule.info || {};
  const facts = [
    info.kalkis ? `Kalkış: ${info.kalkis}` : "",
    info.varis ? `Varış: ${info.varis}` : "",
    info.mesafe_km != null ? `${info.mesafe_km} km` : "",
    info.sure_dk != null ? `${info.sure_dk} dk` : "",
  ].filter(Boolean);
  if (info.ad) box.appendChild(el("p", info.ad, "sched-name"));
  for (const fact of facts) box.appendChild(el("p", fact, "sched-fact"));

  box.appendChild(el("p", "Hareket saatleri", "card-label"));
  const days = schedule.days || [];
  if (!days.some((day) => day.times.length)) {
    box.appendChild(el("p", "Bu hat için saat bilgisi yayınlanmamış", "sched-fact"));
  } else {
    const tabs = el("div", null, "sched-tabs");
    const grid = el("div", null, "sched-times");
    const draw = (day) => {
      grid.replaceChildren();
      if (!day.times.length) grid.appendChild(el("span", "Sefer yok", "sched-none"));
      for (const entry of day.times) {
        const chip = el("span", entry.saat, "sched-time");
        if (entry.not) {
          chip.classList.add("has-note");
          chip.title = entry.not;
          const note = el("small", entry.not);
          chip.appendChild(note);
        }
        grid.appendChild(chip);
      }
      for (const button of tabs.children) button.classList.toggle("active", button.dataset.key === day.key);
    };
    const today = new Date().getDay();
    const defaultKey = today === 0 ? "pazar" : today === 6 ? "cumartesi" : "hafta_ici";
    for (const day of days) {
      const button = el("button", `${day.label} (${day.times.length})`);
      button.type = "button";
      button.dataset.key = day.key;
      button.addEventListener("click", () => draw(day));
      tabs.appendChild(button);
    }
    box.appendChild(tabs);
    box.appendChild(grid);
    draw(days.find((day) => day.key === defaultKey && day.times.length) || days.find((day) => day.times.length));
  }

  if (schedule.stops && schedule.stops.length) {
    box.appendChild(el("p", `Duraklar (${schedule.stops.length})`, "card-label"));
    const list = el("ol", null, "sched-stops");
    for (const stop of schedule.stops) {
      const item = el("li", stop.ad);
      if (stop.adres) item.title = stop.adres;
      list.appendChild(item);
    }
    box.appendChild(list);
  }
}

function renderCard(detail) {
  card.hidden = false;
  document.querySelector("#card-kind").textContent = detail.kind_label || "";
  document.querySelector("#card-title").textContent = detail.title || "Kayıt";
  const meta = [detail.kategori, detail.kod && detail.kod !== detail.title ? detail.kod : "", detail.yon].filter(Boolean);
  document.querySelector("#card-meta").textContent = meta.join(" · ");
  const geo = document.querySelector("#card-geo");
  if (geo) {
    geo.hidden = !detail.geometri;
    geo.textContent = detail.geometri ? `Güzergâh: ${detail.geometri}` : "";
  }
  const lines = document.querySelector("#card-lines");
  const linesLabel = document.querySelector("#card-lines-label");
  const hideLines = detail.kind === "sokak" || detail.kind === "mahalle";
  lines.hidden = hideLines;
  if (linesLabel) {
    linesLabel.hidden = hideLines;
    linesLabel.textContent = detail.kind === "bina" ? "Yakın duraklar" : "Geçen hatlar";
  }
  lines.replaceChildren();
  if (!hideLines) {
    if (detail.lines == null) {
      const pending = document.createElement("p");
      pending.textContent = "Aranıyor";
      lines.appendChild(pending);
    } else if (!detail.lines.length) {
      const empty = document.createElement("p");
      empty.textContent = detail.kind === "bina" ? "Yakın durak yok" : "Yakın hat yok";
      lines.appendChild(empty);
    } else {
      for (const line of detail.lines) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = line.label || line.kod;
        button.addEventListener("click", () => openItem(line.id));
        lines.appendChild(button);
      }
    }
  }
  renderSchedule(detail);
  document.querySelector("#card-source").textContent = detail.source || "—";
  document.querySelector("#card-coord").textContent = `${Number(detail.lat).toFixed(5)}, ${Number(detail.lng).toFixed(5)}`;
}

function geometryPoint(geometry) {
  const ring = geometry && geometry.type === "Polygon"
    ? geometry.coordinates[0]
    : geometry && geometry.type === "MultiPolygon"
      ? geometry.coordinates[0][0]
      : null;
  if (!ring || ring.length < 2) return null;
  let twice = 0;
  let x = 0;
  let y = 0;
  for (let index = 0; index < ring.length - 1; index += 1) {
    const [x1, y1] = ring[index];
    const [x2, y2] = ring[index + 1];
    const cross = x1 * y2 - x2 * y1;
    twice += cross;
    x += (x1 + x2) * cross;
    y += (y1 + y2) * cross;
  }
  if (Math.abs(twice) < 1e-12) return ring[0];
  return [x / (3 * twice), y / (3 * twice)];
}

function cleanProp(value) {
  const text = value == null ? "" : String(value).trim();
  if (!text || text.toLowerCase() === "nan") return "";
  return text;
}

function formatDistance(meters) {
  if (meters >= 1000) return `${(meters / 1000).toFixed(1)} km`;
  return `${meters} m`;
}

function renderStops(stops) {
  const lines = document.querySelector("#card-lines");
  lines.replaceChildren();
  if (!stops.length) {
    const empty = document.createElement("p");
    empty.textContent = "Yakın durak yok";
    lines.appendChild(empty);
    return;
  }
  for (const stop of stops) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = [stop.title, stop.mode, formatDistance(stop.distance)].filter(Boolean).join(" · ");
    button.addEventListener("click", () => openItem(stop.id));
    lines.appendChild(button);
  }
}

async function loadNearbyStops(token, lng, lat) {
  const params = new URLSearchParams({ city: cityName(), lng: String(lng), lat: String(lat) });
  try {
    const response = await fetch(`/api/nearby-stops?${params}`);
    if (!response.ok) throw new Error(String(response.status));
    const payload = await response.json();
    if (token !== buildingToken) return;
    renderStops(payload.stops || []);
  } catch (error) {
    if (token !== buildingToken) return;
    renderStops([]);
  }
}

function openBuilding(feature, fallback) {
  const props = feature.properties || {};
  const mahalle = cleanProp(props.mahalle);
  const sokak = cleanProp(props.sokak);
  const kapi = cleanProp(props.kapi);
  const name = cleanProp(props.name);
  const place = mahalle && !mahalle.toLocaleLowerCase("tr").includes("mahalle") ? `${mahalle} Mahallesi` : mahalle;
  const parts = [place, sokak, kapi ? `No: ${kapi}` : ""].filter(Boolean);
  const point = geometryPoint(feature.geometry) || fallback;
  buildingToken += 1;
  const token = buildingToken;
  ignoreMapClick = true;
  showFocus({
    type: "FeatureCollection",
    features: [{ type: "Feature", geometry: feature.geometry, properties: { role: "building" } }],
  });
  renderCard({
    kind: "bina",
    kind_label: "Bina",
    title: parts.join(", ") || name || "Bina",
    kategori: parts.length && name ? name : "",
    kod: null,
    yon: null,
    lines: null,
    source: "Overture Maps, OpenStreetMap",
    lng: point[0],
    lat: point[1],
  });
  loadNearbyStops(token, point[0], point[1]);
}

async function openItem(id) {
  hideSuggest();
  const response = await fetch(`/api/detail?city=${encodeURIComponent(cityName())}&item=${encodeURIComponent(id)}`);
  if (!response.ok) return;
  const detail = await response.json();
  renderCard(detail);
  showFocus(detail.geometry);
  ensureLayer(detail.kind);
  flyToDetail(detail);
}

function renderSuggest() {
  suggest.replaceChildren();
  suggestItems.forEach((item, index) => {
    const option = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.setAttribute("role", "option");
    if (index === suggestIndex) button.className = "active";
    const title = document.createElement("strong");
    title.textContent = item.title;
    const subtitle = document.createElement("span");
    subtitle.textContent = item.subtitle || "";
    button.append(title, subtitle);
    button.addEventListener("click", () => {
      searchInput.value = item.title;
      openItem(item.id);
    });
    option.appendChild(button);
    suggest.appendChild(option);
  });
  suggest.hidden = suggestItems.length === 0;
}

async function runSearch(query) {
  if (searchAbort) searchAbort.abort();
  const text = query.trim();
  if (!text) {
    hideSuggest();
    return;
  }
  searchAbort = new AbortController();
  try {
    const params = new URLSearchParams({ city: cityName(), q: text });
    const response = await fetch(`/api/search?${params}`, { signal: searchAbort.signal });
    if (!response.ok) throw new Error(String(response.status));
    const payload = await response.json();
    suggestItems = payload.results || [];
    suggestIndex = suggestItems.length ? 0 : -1;
    renderSuggest();
  } catch (error) {
    if (error.name !== "AbortError") hideSuggest();
  }
}

function bindClicks() {
  for (const layer of ["building-fill", "building-outline"]) {
    map.on("mouseenter", layer, () => { map.getCanvas().style.cursor = "pointer"; });
    map.on("mouseleave", layer, () => { map.getCanvas().style.cursor = ""; });
    map.on("click", layer, (event) => {
      const above = map.queryRenderedFeatures(event.point, { layers: ["duraklar-circle", "places-circle", "hatlar-line"] });
      if (above.length) return;
      const feature = event.features && event.features[0];
      if (!feature || !feature.geometry) return;
      openBuilding(feature, [event.lngLat.lng, event.lngLat.lat]);
    });
  }
  for (const layer of ["duraklar-circle", "places-circle", "hatlar-line"]) {
    map.on("mouseenter", layer, () => { map.getCanvas().style.cursor = "pointer"; });
    map.on("mouseleave", layer, () => { map.getCanvas().style.cursor = ""; });
    map.on("click", layer, (event) => {
      const feature = event.features && event.features[0];
      if (!feature || !feature.properties.fid) return;
      ignoreMapClick = true;
      openItem(feature.properties.fid);
    });
  }
  map.on("click", () => {
    if (ignoreMapClick) {
      ignoreMapClick = false;
      return;
    }
    closeCard();
  });
}

async function loadLayer(layer, bounds) {
  if (controllers[layer]) controllers[layer].abort();
  const controller = new AbortController();
  controllers[layer] = controller;
  const params = new URLSearchParams({
    city: document.querySelector("#city").value,
    layer,
    min_lng: bounds.getWest(),
    min_lat: bounds.getSouth(),
    max_lng: bounds.getEast(),
    max_lat: bounds.getNorth(),
  });
  const response = await fetch(`/api/features?${params}`, { signal: controller.signal });
  if (!response.ok) throw new Error(`${layer} ${response.status}`);
  return response.json();
}

async function refresh() {
  const status = document.querySelector("#status");
  const active = selectedLayers();
  const bounds = map.getBounds();
  status.textContent = "Veri alınıyor";
  const notes = [];
  await Promise.all(LAYERS.map(async (layer) => {
    if (!active.includes(layer)) {
      map.getSource(layer).setData({ type: "FeatureCollection", features: [] });
      return;
    }
    try {
      const collection = await loadLayer(layer, bounds);
      map.getSource(layer).setData(collection);
      const label = layer === "places" ? "okul/hastane" : layer;
      notes.push(`${label} ${collection.features.length}`);
    } catch (error) {
      if (error.name !== "AbortError") notes.push(`${layer} hata`);
    }
  }));
  status.textContent = notes.join(" · ") || "Katman seçilmedi";
}

map.on("load", () => {
  map.addSource("hatlar", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addSource("places", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addSource("duraklar", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({
    id: "hatlar-line",
    type: "line",
    source: "hatlar",
    layout: { "line-cap": "round", "line-join": "round" },
    paint: {
      "line-color": colorExpression("#2563eb"),
      "line-width": [
        "interpolate", ["linear"], ["zoom"],
        9, ["case", ["==", ["get", "mod"], "otobus"], 1, 2.6],
        13, ["case", ["==", ["get", "mod"], "otobus"], 2, 3.6],
        16, ["case", ["==", ["get", "mod"], "otobus"], 4, 5.5],
      ],
      // Yüzlerce otobüs hattı uzak zoomda haritayı kapatmasın; raylı sistem hep belirgin.
      "line-opacity": [
        "interpolate", ["linear"], ["zoom"],
        10, ["case", ["==", ["get", "mod"], "otobus"], 0.12, 0.9],
        13, ["case", ["==", ["get", "mod"], "otobus"], 0.45, 0.9],
        15, ["case", ["==", ["get", "mod"], "otobus"], 0.8, 0.9],
      ],
    },
  });
  map.addLayer({
    id: "places-circle",
    type: "circle",
    source: "places",
    paint: {
      "circle-radius": 5,
      "circle-color": ["match", ["get", "tur"], "hastane", "#e11d48", "#1d4ed8"],
      "circle-stroke-width": 1,
      "circle-stroke-color": "#fff",
    },
  });
  map.addLayer({
    id: "duraklar-circle",
    type: "circle",
    source: "duraklar",
    paint: {
      "circle-radius": [
        "interpolate", ["linear"], ["zoom"],
        9, ["case", ["==", ["get", "mod"], "otobus"], 0, 2.5],
        13, ["case", ["==", ["get", "mod"], "otobus"], 2.5, 5],
        16, ["case", ["==", ["get", "mod"], "otobus"], 5, 7],
      ],
      "circle-color": colorExpression("#334155"),
      "circle-stroke-width": 1,
      "circle-stroke-color": "#fff",
    },
  });
  map.addSource("focus", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({
    id: "focus-building",
    type: "fill",
    source: "focus",
    filter: ["==", ["get", "role"], "building"],
    paint: { "fill-color": "#1a73e8", "fill-opacity": 0.28 },
  });
  map.addLayer({
    id: "focus-building-line",
    type: "line",
    source: "focus",
    filter: ["==", ["get", "role"], "building"],
    paint: { "line-color": "#1a73e8", "line-width": 2 },
  });
  map.addLayer({
    id: "focus-area",
    type: "fill",
    source: "focus",
    filter: ["==", ["get", "role"], "area"],
    paint: { "fill-color": "#1a73e8", "fill-opacity": 0.16 },
  });
  map.addLayer({
    id: "focus-area-line",
    type: "line",
    source: "focus",
    filter: ["==", ["get", "role"], "area"],
    paint: { "line-color": "#1a73e8", "line-width": 2.5 },
  });
  map.addLayer({
    id: "focus-line-casing",
    type: "line",
    source: "focus",
    filter: ["==", ["get", "role"], "line"],
    paint: { "line-color": "#ffffff", "line-width": 8 },
    layout: { "line-cap": "round", "line-join": "round" },
  });
  map.addLayer({
    id: "focus-line",
    type: "line",
    source: "focus",
    filter: ["==", ["get", "role"], "line"],
    paint: { "line-color": "#1a73e8", "line-width": 4.5 },
    layout: { "line-cap": "round", "line-join": "round" },
  });
  map.addLayer({
    id: "focus-point",
    type: "circle",
    source: "focus",
    filter: ["==", ["get", "role"], "point"],
    paint: {
      "circle-radius": 8,
      "circle-color": "#1a73e8",
      "circle-stroke-width": 3,
      "circle-stroke-color": "#ffffff",
    },
  });
  if (map.getLayer("building-number") && map.getLayer("hatlar-line")) {
    map.moveLayer("building-number", "hatlar-line");
    map.moveLayer("focus-building", "building-number");
    map.moveLayer("focus-building-line", "building-number");
  }
  bindClicks();
  map.on("moveend", refresh);
  document.querySelector("#city").addEventListener("change", (event) => {
    closeCard();
    searchInput.value = "";
    hideSuggest();
    const city = event.target.value;
    document.querySelector("#panel h1").textContent = CITY_LABELS[city];
    document.title = `${CITY_LABELS[city]} haritası`;
    map.getSource("basemap").setUrl(basemapUrl(city));
    map.fitBounds(CITIES[city], { padding: flyPadding() });
  });
  searchInput.addEventListener("input", () => {
    window.clearTimeout(suggestTimer);
    suggestTimer = window.setTimeout(() => runSearch(searchInput.value), 140);
  });
  searchInput.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      hideSuggest();
      return;
    }
    if (!suggestItems.length) return;
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const step = event.key === "ArrowDown" ? 1 : -1;
      suggestIndex = (suggestIndex + step + suggestItems.length) % suggestItems.length;
      renderSuggest();
    }
    if (event.key === "Enter" && suggestIndex >= 0) {
      event.preventDefault();
      const item = suggestItems[suggestIndex];
      searchInput.value = item.title;
      openItem(item.id);
    }
  });
  suggest.addEventListener("mousedown", (event) => event.preventDefault());
  document.querySelector("#card-close").addEventListener("click", closeCard);
  document.querySelector("#basemap-toggle").addEventListener("click", (event) => {
    const button = event.target.closest("[data-basemap]");
    if (!button || button.dataset.basemap === basemapMode) return;
    setBasemap(button.dataset.basemap);
  });
  for (const input of document.querySelectorAll("[data-layer]")) {
    input.addEventListener("change", refresh);
  }
  refresh();
});
