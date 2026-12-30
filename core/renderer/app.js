/* ============================================================================
 * Stage 2: Travel Rewind — MapLibre GL JS v5 3D Globe Animation Engine
 * Supports dual human-edited themes (?theme=editorial | ?theme=apple),
 * deterministic frame stepping (`window.setFrameTime(t)`) for 60 fps capture,
 * and both Photo Mode and Map-Only (--no-photos) mode.
 * ============================================================================ */

(function () {
  "use strict";

  const params = new URLSearchParams(window.location.search);
  const CAPTURE_MODE = params.get("capture") === "1";
  const DURATION_SEC = parseFloat(params.get("duration") || "45");
  const INTRO_SEC = parseFloat(params.get("intro") || "2.5");
  const OUTRO_SEC = parseFloat(params.get("outro") || "18.0");
  const DATA_URL = params.get("data") || "/data/trip_data.json";
  const THEME = (params.get("theme") || "editorial").toLowerCase() === "apple" ? "apple" : "editorial";
  const URL_UNITS = (params.get("units") || "").toLowerCase();
  const RAW_BASEMAP = (params.get("basemap") || "esri").toLowerCase();
  const BASEMAP = (RAW_BASEMAP === "physical" || RAW_BASEMAP === "sentinel" || RAW_BASEMAP === "sentinel_dark")
    ? RAW_BASEMAP
    : "esri";
  const PHOTOS_BASE = (params.get("photosBase") || "").replace(/\/+$/, "");
  const CACHE_BUST = params.get("v") || "";
  const SHOW_PHOTOS_PARAM = (params.get("showPhotos") || "").toLowerCase();
  const EMBED_MODE = params.get("embed") === "1";
  const IS_EDITORIAL = THEME === "editorial";
  const KM_TO_MILES = 0.621371192;

  document.body.className = `theme-${THEME} basemap-${BASEMAP}`;

  const DEG2RAD = Math.PI / 180;
  const RAD2DEG = 180 / Math.PI;

  const US_STATE_NAMES = {
    AL: "Alabama", AK: "Alaska", AZ: "Arizona", AR: "Arkansas", CA: "California",
    CO: "Colorado", CT: "Connecticut", DE: "Delaware", FL: "Florida", GA: "Georgia",
    HI: "Hawaii", ID: "Idaho", IL: "Illinois", IN: "Indiana", IA: "Iowa",
    KS: "Kansas", KY: "Kentucky", LA: "Louisiana", ME: "Maine", MD: "Maryland",
    MA: "Massachusetts", MI: "Michigan", MN: "Minnesota", MS: "Mississippi", MO: "Missouri",
    MT: "Montana", NE: "Nebraska", NV: "Nevada", NH: "New Hampshire", NJ: "New Jersey",
    NM: "New Mexico", NY: "New York", NC: "North Carolina", ND: "North Dakota", OH: "Ohio",
    OK: "Oklahoma", OR: "Oregon", PA: "Pennsylvania", RI: "Rhode Island", SC: "South Carolina",
    SD: "South Dakota", TN: "Tennessee", TX: "Texas", UT: "Utah", VT: "Vermont",
    VA: "Virginia", WA: "Washington", WV: "West Virginia", WI: "Wisconsin", WY: "Wyoming",
    DC: "Washington, D.C.",
  };

  const CA_PROV_NAMES = {
    AB: "Alberta", BC: "British Columbia", MB: "Manitoba", NB: "New Brunswick",
    NL: "Newfoundland & Labrador", NS: "Nova Scotia", ON: "Ontario", PE: "Prince Edward Island",
    QC: "Quebec", SK: "Saskatchewan",
  };

  // ---------- Math, Easing & Spherical Geometry Helpers ----------
  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function lerp(a, b, t) {
    return a + (b - a) * t;
  }

  function smoothstep(t) {
    const u = clamp(t, 0, 1);
    return u * u * (3 - 2 * u);
  }

  function easeOutCubic(t) {
    const u = clamp(t, 0, 1);
    return 1 - Math.pow(1 - u, 3);
  }

  function easeInOutCubic(t) {
    const u = clamp(t, 0, 1);
    return u < 0.5 ? 4 * u * u * u : 1 - Math.pow(-2 * u + 2, 3) / 2;
  }

  function easeInOutSine(t) {
    const u = clamp(t, 0, 1);
    return 0.5 - 0.5 * Math.cos(Math.PI * u);
  }

  /** Human-edited Graph-Editor curve: confident launch + long silky deceleration into arrival. */
  function easeCinema(t) {
    const u = clamp(t, 0, 1);
    const s = 0.5 - 0.5 * Math.cos(Math.PI * u);
    return 1 - Math.pow(1 - s, 1.38);
  }

  function lonLatToVec3(lon, lat) {
    const phi = lat * DEG2RAD;
    const lam = lon * DEG2RAD;
    const cp = Math.cos(phi);
    return [cp * Math.cos(lam), cp * Math.sin(lam), Math.sin(phi)];
  }

  function vec3ToLonLat(v) {
    const len = Math.hypot(v[0], v[1], v[2]) || 1;
    const x = v[0] / len;
    const y = v[1] / len;
    const z = clamp(v[2] / len, -1, 1);
    const lat = Math.asin(z) * RAD2DEG;
    const lon = Math.atan2(y, x) * RAD2DEG;
    return [lon, lat];
  }

  function dot3(a, b) {
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
  }

  /** Spherical linear interpolation along the true great circle (antimeridian-safe). */
  function slerpLonLat(startLonLat, endLonLat, t) {
    const v0 = lonLatToVec3(startLonLat[0], startLonLat[1]);
    const v1 = lonLatToVec3(endLonLat[0], endLonLat[1]);
    const d = clamp(dot3(v0, v1), -1, 1);
    const omega = Math.acos(d);
    if (omega < 1e-6) {
      return [lerp(startLonLat[0], endLonLat[0], t), lerp(startLonLat[1], endLonLat[1], t)];
    }
    const sinO = Math.sin(omega);
    const w0 = Math.sin((1 - t) * omega) / sinO;
    const w1 = Math.sin(t * omega) / sinO;
    return vec3ToLonLat([
      w0 * v0[0] + w1 * v1[0],
      w0 * v0[1] + w1 * v1[1],
      w0 * v0[2] + w1 * v1[2],
    ]);
  }

  function buildGreatCirclePoints(startLonLat, endLonLat, steps) {
    const pts = [];
    for (let i = 0; i <= steps; i++) {
      pts.push(slerpLonLat(startLonLat, endLonLat, i / steps));
    }
    return pts;
  }

  /** Build normalized cumulative-distance table [0..1] along a [lon, lat] polyline for constant-speed travel. */
  function buildPolylineCumNorm(pts) {
    const cum = [0];
    let total = 0;
    for (let i = 1; i < pts.length; i++) {
      const dx = (pts[i][0] - pts[i - 1][0]) * Math.cos(((pts[i][1] + pts[i - 1][1]) * 0.5) * DEG2RAD);
      const dy = pts[i][1] - pts[i - 1][1];
      total += Math.hypot(dx, dy);
      cum.push(total);
    }
    if (total <= 1e-9) return pts.map((_, i) => i / Math.max(1, pts.length - 1));
    return cum.map((d) => d / total);
  }

  /** Sample a [lon, lat] position at normalized distance u in [0, 1] along an overland polyline. */
  function samplePolyline(pts, cumNorm, u) {
    const t = clamp(u, 0, 1);
    if (t <= 0) return pts[0];
    if (t >= 1) return pts[pts.length - 1];
    let lo = 0;
    let hi = cumNorm.length - 1;
    while (lo + 1 < hi) {
      const mid = (lo + hi) >> 1;
      if (cumNorm[mid] <= t) lo = mid;
      else hi = mid;
    }
    const span = Math.max(1e-9, cumNorm[hi] - cumNorm[lo]);
    const frac = (t - cumNorm[lo]) / span;
    return [lerp(pts[lo][0], pts[hi][0], frac), lerp(pts[lo][1], pts[hi][1], frac)];
  }

  /** Slice an overland polyline from start up to normalized distance u, appending exact tip position. */
  function slicePolyline(pts, cumNorm, u) {
    const t = clamp(u, 0, 1);
    if (t >= 1) return pts;
    const out = [pts[0]];
    for (let i = 1; i < pts.length; i++) {
      if (cumNorm[i] < t) out.push(pts[i]);
      else break;
    }
    out.push(samplePolyline(pts, cumNorm, t));
    return out;
  }

  function formatMonthYear(isoStr) {
    const fmt = new Intl.DateTimeFormat("en-US", { month: "short", year: "numeric", timeZone: "UTC" });
    return fmt.format(new Date(isoStr));
  }

  function dateProgressInYear(isoStr, year) {
    const start = Date.UTC(year, 0, 1);
    const end = Date.UTC(year, 11, 31, 23, 59, 59);
    const cur = Date.parse(isoStr);
    if (Number.isNaN(cur)) return 0;
    return clamp((cur - start) / (end - start), 0, 1);
  }

  /** Split "Zermatt, Switzerland" or "Zion National Park, UT" into editorial display title & region. */
  function splitLocationParts(stop) {
    const raw = (stop.label || "").trim();
    const parts = raw.split(",").map((s) => s.trim()).filter(Boolean);
    if (parts.length <= 1) {
      return { title: raw || stop.city || "", region: "" };
    }
    const title = parts[0];
    let region = parts.slice(1).join(", ");
    if (parts.length === 2 && US_STATE_NAMES[parts[1].toUpperCase()]) {
      region = US_STATE_NAMES[parts[1].toUpperCase()];
    } else if (parts.length === 3 && parts[2].toLowerCase() === "canada" && CA_PROV_NAMES[parts[1].toUpperCase()]) {
      region = `${CA_PROV_NAMES[parts[1].toUpperCase()]}, Canada`;
    }
    return { title, region };
  }

  function formatModeLabel(mode, distKm) {
    if (mode === "train") return (distKm || 0) >= 400 ? "HIGH-SPEED RAIL" : "TRAIN";
    if (mode === "cruise") return "CRUISE";
    if (mode === "drive") return "ROADTRIP";
    return "FLIGHT";
  }

  // ---------- Starfield & Subtle Film Grain Backdrops ----------
  function drawStarfield(canvas) {
    const dpr = window.devicePixelRatio || 1;
    const w = window.innerWidth;
    const h = window.innerHeight;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, w, h);

    let seed = 2026042;
    const rand = () => {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      return seed / 4294967296;
    };

    const starCount = 220;
    for (let i = 0; i < starCount; i++) {
      const x = rand() * w;
      const y = rand() * h;
      const r = 0.4 + rand() * 1.25;
      const a = 0.14 + rand() * 0.52;
      ctx.beginPath();
      ctx.arc(x, y, r, 0, Math.PI * 2);
      ctx.fillStyle = IS_EDITORIAL
        ? `rgba(248, 242, 230, ${a})`
        : `rgba(241, 245, 249, ${a})`;
      ctx.fill();
    }
  }

  function drawFilmGrain(canvas) {
    // Render grain at half resolution for subtle natural 35mm texture & fast compositing
    const w = Math.max(240, Math.round(window.innerWidth * 0.5));
    const h = Math.max(240, Math.round(window.innerHeight * 0.5));
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext("2d");
    const img = ctx.createImageData(w, h);
    let seed = 133742;
    for (let i = 0; i < img.data.length; i += 4) {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      const v = (seed >>> 24) & 255;
      img.data[i] = v;
      img.data[i + 1] = v;
      img.data[i + 2] = v;
      img.data[i + 3] = 255;
    }
    ctx.putImageData(img, 0, 0);
  }

  // ---------- Timeline Builder ----------
  function buildTimeline(stops, introSec, durationSec, outroSec, preloadedImages, mapOnlyMode) {
    const journeyStart = introSec;
    const journeyEnd = Math.max(introSec + 1, durationSec - outroSec);
    const journeySpan = journeyEnd - journeyStart;

    if (!stops.length) {
      return { journeyStart, journeyEnd, segments: [], totalKm: 0 };
    }

    const blocks = [];
    let cumKm = 0;

    for (let i = 0; i < stops.length; i++) {
      const stop = stops[i];
      if (i > 0) {
        const prev = stops[i - 1];
        const dist = stop.distance_from_prev_km || 0;
        const isFlight = stop.transport_mode === "flight";
        const isHomeShuttle = Boolean(prev.is_home_base && stop.is_home_base);
        const hasRoadPoly = !isFlight && Array.isArray(stop.route_coords) && stop.route_coords.length >= 2;
        const pathPts = hasRoadPoly
          ? stop.route_coords
          : buildGreatCirclePoints([prev.lon, prev.lat], [stop.lon, stop.lat], 140);
        const pathCum = hasRoadPoly ? buildPolylineCumNorm(pathPts) : null;

        let travelWeight;
        if (isFlight) {
          travelWeight = isHomeShuttle
            ? 1.15
            : 1.55 + Math.log10(Math.max(150, dist)) * 0.44;
        } else if (stop.transport_mode === "train") {
          travelWeight = 1.6 + Math.log10(Math.max(150, dist)) * 0.38;
        } else if (stop.transport_mode === "cruise") {
          travelWeight = 1.75 + Math.log10(Math.max(150, dist)) * 0.42;
        } else {
          travelWeight = 1.65 + Math.log10(Math.max(100, dist)) * 0.35;
        }

        blocks.push({
          kind: "travel",
          fromIdx: i - 1,
          toIdx: i,
          fromStop: prev,
          toStop: stop,
          distKm: dist,
          cumKmStart: cumKm,
          cumKmEnd: cumKm + dist,
          mode: stop.transport_mode || "drive",
          weight: travelWeight,
          gcPoints: pathPts,
          pathCum,
          isRoadPolyline: hasRoadPoly,
        });
        cumKm += dist;
      }

      const hasPhoto = Boolean(!stop.skip_photo && preloadedImages.has(stop.index));
      const isDestinationSpotlight = Boolean(mapOnlyMode && i > 0 && !stop.is_home_base);
      let dwellWeight;
      if (hasPhoto) {
        dwellWeight = 4.8; // Generous showcase time so hero photos breathe comfortably
      } else if (isDestinationSpotlight) {
        dwellWeight = 2.05; // Comfortable human-edited arrival beat in map-only mode
      } else if (i === 0) {
        dwellWeight = 0.85;
      } else {
        dwellWeight = 0.38; // Crisp touch-and-go pivot for home-base returns
      }

      blocks.push({
        kind: "dwell",
        stopIdx: i,
        stop,
        hasPhoto,
        isDestinationSpotlight,
        cumKm,
        weight: dwellWeight,
      });
    }

    const totalWeight = blocks.reduce((acc, b) => acc + b.weight, 0) || 1;
    let cursor = journeyStart;
    const segments = blocks.map((b) => {
      const dur = (b.weight / totalWeight) * journeySpan;
      const seg = { ...b, t0: cursor, t1: cursor + dur };
      cursor += dur;
      return seg;
    });

    if (segments.length) {
      segments[segments.length - 1].t1 = journeyEnd;
    }

    return { journeyStart, journeyEnd, segments, totalKm: cumKm };
  }

  // ---------- Clean Cartographic Vehicle Silhouettes (Un-badged, Editorial Ink) ----------
  function drawPlaneIcon(ctx, x, y, angleRad, scale) {
    ctx.save();
    ctx.translate(x, y);
    ctx.rotate(angleRad);
    ctx.scale(scale, scale);

    ctx.shadowColor = "rgba(0, 0, 0, 0.55)";
    ctx.shadowBlur = 8;
    ctx.shadowOffsetY = 3;

    ctx.fillStyle = IS_EDITORIAL ? "#fbf7ef" : "#ffffff";
    ctx.beginPath();
    ctx.moveTo(15, 0);
    ctx.lineTo(4.5, -2.8);
    ctx.lineTo(-3.5, -14);
    ctx.lineTo(-7.2, -14);
    ctx.lineTo(-2.5, -2.8);
    ctx.lineTo(-11.5, -2.2);
    ctx.lineTo(-14.8, -6.4);
    ctx.lineTo(-17, -6.4);
    ctx.lineTo(-15, 0);
    ctx.lineTo(-17, 6.4);
    ctx.lineTo(-14.8, 6.4);
    ctx.lineTo(-11.5, 2.2);
    ctx.lineTo(-2.5, 2.8);
    ctx.lineTo(-7.2, 14);
    ctx.lineTo(-3.5, 14);
    ctx.lineTo(4.5, 2.8);
    ctx.closePath();
    ctx.fill();

    ctx.shadowBlur = 0;
    ctx.shadowOffsetY = 0;
    ctx.lineWidth = 1.4;
    ctx.strokeStyle = "rgba(12, 14, 18, 0.78)";
    ctx.stroke();
    ctx.restore();
  }

  function drawCarIcon(ctx, x, y, angleRad, scale) {
    ctx.save();
    ctx.translate(x, y);
    ctx.rotate(angleRad);
    ctx.scale(scale, scale);

    ctx.shadowColor = "rgba(0, 0, 0, 0.6)";
    ctx.shadowBlur = 8;
    ctx.shadowOffsetY = 2;

    // Clean top-down sleek car silhouette (no circular game badge!)
    ctx.fillStyle = IS_EDITORIAL ? "#fbf7ef" : "#ffffff";
    ctx.beginPath();
    ctx.roundRect(-10.5, -5.6, 21, 11.2, 4.4);
    ctx.fill();

    ctx.shadowBlur = 0;
    ctx.shadowOffsetY = 0;
    ctx.lineWidth = 1.6;
    ctx.strokeStyle = "rgba(12, 14, 18, 0.85)";
    ctx.stroke();

    // Tinted cabin roof / windshield
    ctx.fillStyle = IS_EDITORIAL ? "#4a2e1f" : "#1f2937";
    ctx.beginPath();
    ctx.roundRect(-3.8, -3.7, 8.2, 7.4, 2.2);
    ctx.fill();
    ctx.restore();
  }

  function drawTrainIcon(ctx, x, y, angleRad, scale) {
    ctx.save();
    ctx.translate(x, y);
    ctx.rotate(angleRad);
    ctx.scale(scale, scale);

    ctx.shadowColor = "rgba(0, 0, 0, 0.6)";
    ctx.shadowBlur = 8;
    ctx.shadowOffsetY = 2;

    // Clean aerodynamic bullet-train silhouette (no circular game badge!)
    ctx.fillStyle = IS_EDITORIAL ? "#fbf7ef" : "#ffffff";
    ctx.beginPath();
    ctx.moveTo(-12, -5.0);
    ctx.lineTo(4.5, -5.0);
    ctx.quadraticCurveTo(12.5, -3.8, 13.5, 0);
    ctx.quadraticCurveTo(12.5, 3.8, 4.5, 5.0);
    ctx.lineTo(-12, 5.0);
    ctx.closePath();
    ctx.fill();

    ctx.shadowBlur = 0;
    ctx.shadowOffsetY = 0;
    ctx.lineWidth = 1.6;
    ctx.strokeStyle = "rgba(12, 14, 18, 0.85)";
    ctx.stroke();

    // Panoramic cockpit visor
    ctx.fillStyle = IS_EDITORIAL ? "#18392e" : "#111827";
    ctx.beginPath();
    ctx.moveTo(2.4, -3.4);
    ctx.quadraticCurveTo(8.2, -2.6, 9.2, 0);
    ctx.quadraticCurveTo(8.2, 2.6, 2.4, 3.4);
    ctx.lineTo(3.8, 0);
    ctx.closePath();
    ctx.fill();

    // Subtle roof rail accent stripe
    ctx.strokeStyle = IS_EDITORIAL ? "#49b88e" : "#6ee7b7";
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    ctx.moveTo(-9.2, 0);
    ctx.lineTo(0.8, 0);
    ctx.stroke();
    ctx.restore();
  }

  function drawShipIcon(ctx, x, y, angleRad, scale) {
    ctx.save();
    ctx.translate(x, y);
    ctx.rotate(angleRad);
    ctx.scale(scale, scale);

    ctx.shadowColor = "rgba(0, 0, 0, 0.62)";
    ctx.shadowBlur = 9;
    ctx.shadowOffsetY = 2.5;

    // Sleek top-down cruise ship hull (pointed bow on +x, rounded transom stern on -x)
    ctx.fillStyle = IS_EDITORIAL ? "#fbf7ef" : "#ffffff";
    ctx.beginPath();
    ctx.moveTo(15.5, 0);
    ctx.quadraticCurveTo(9.5, -5.6, 1.5, -6.0);
    ctx.lineTo(-11.8, -5.4);
    ctx.quadraticCurveTo(-14.2, -3.5, -14.2, 0);
    ctx.quadraticCurveTo(-14.2, 3.5, -11.8, 5.4);
    ctx.lineTo(1.5, 6.0);
    ctx.quadraticCurveTo(9.5, 5.6, 15.5, 0);
    ctx.closePath();
    ctx.fill();

    ctx.shadowBlur = 0;
    ctx.shadowOffsetY = 0;
    ctx.lineWidth = 1.6;
    ctx.strokeStyle = "rgba(8, 16, 26, 0.88)";
    ctx.stroke();

    // Stepped upper lido deck + ocean-teal pool/bridge accent
    ctx.fillStyle = IS_EDITORIAL ? "#14b8a6" : "#2dd4bf";
    ctx.beginPath();
    ctx.roundRect(-8.8, -3.1, 13.4, 6.2, 2.4);
    ctx.fill();

    // Forward bridge windscreen
    ctx.fillStyle = "#0f172a";
    ctx.beginPath();
    ctx.moveTo(5.6, -2.5);
    ctx.quadraticCurveTo(8.8, -1.6, 9.6, 0);
    ctx.quadraticCurveTo(8.8, 1.6, 5.6, 2.5);
    ctx.closePath();
    ctx.fill();
    ctx.restore();
  }

  // ---------- Main App Bootstrap ----------
  async function init() {
    const starCanvas = document.getElementById("starfield");
    const grainCanvas = document.getElementById("grain-overlay");
    drawStarfield(starCanvas);
    drawFilmGrain(grainCanvas);

    const arcCanvas = document.getElementById("arc-overlay");
    const arcCtx = arcCanvas.getContext("2d");

    function resizeOverlay() {
      const dpr = window.devicePixelRatio || 1;
      arcCanvas.width = Math.round(window.innerWidth * dpr);
      arcCanvas.height = Math.round(window.innerHeight * dpr);
      arcCtx.setTransform(dpr, 0, 0, dpr, 0, 0);
      drawStarfield(starCanvas);
      drawFilmGrain(grainCanvas);
    }
    resizeOverlay();
    window.addEventListener("resize", resizeOverlay);

    // Fetch trip_data.json
    const resp = await fetch(DATA_URL, { cache: "no-store" });
    if (!resp.ok) {
      throw new Error(`Failed to load ${DATA_URL}: HTTP ${resp.status}`);
    }
    const tripData = await resp.json();
    const stops = tripData.stops || [];
    const summary = tripData.summary || {};
    const year = tripData.year || 2026;
    const units = (URL_UNITS === "mi" || URL_UNITS === "km")
      ? URL_UNITS
      : ((tripData.units || "km").toLowerCase() === "mi" ? "mi" : "km");
    const distFactor = units === "mi" ? KM_TO_MILES : 1.0;
    const unitLabel = units === "mi" ? "mi" : "km";
    const elBottomUnit = document.getElementById("bottom-unit");
    const elStatUnit = document.getElementById("stat-unit");
    if (elBottomUnit) elBottomUnit.textContent = ` ${unitLabel}`;
    if (elStatUnit) elStatUnit.textContent = ` ${unitLabel}`;

    // Populate static text elements
    const subtitleStr = (tripData.subtitle || "").trim();
    const titleStr = tripData.title || `${year} Travel Recap`;
    document.getElementById("intro-title").textContent = titleStr;
    document.getElementById("footer-title").textContent = titleStr.toUpperCase();
    const elIntroSub = document.getElementById("intro-subtitle");
    const elIntroDiv = document.getElementById("intro-divider");
    elIntroSub.textContent = subtitleStr;
    if (!subtitleStr) {
      elIntroSub.classList.add("is-empty");
      elIntroDiv.classList.add("is-empty");
    }

    document.getElementById("outro-title").textContent = titleStr;
    const elOutroSub = document.getElementById("outro-subtitle");
    elOutroSub.textContent = subtitleStr;
    if (!subtitleStr) {
      elOutroSub.classList.add("is-empty");
    }

    // Preload all hero photos + bundled editorial fonts so frame 0 is razor-sharp
    const preloadedImages = new Map();
    const preloadedPhotoMeta = new Map();
    await Promise.all([
      document.fonts ? document.fonts.ready : Promise.resolve(),
      ...stops.map((stop) => {
        if (!stop.hero_photo_path) return Promise.resolve();
        let url;
        if (PHOTOS_BASE) {
          const fname = stop.hero_photo_path.split("/").pop();
          url = `${PHOTOS_BASE}/${encodeURIComponent(fname)}` + (CACHE_BUST ? `?v=${encodeURIComponent(CACHE_BUST)}` : "");
        } else {
          url = stop.hero_photo_path.startsWith("/") ? stop.hero_photo_path : `/${stop.hero_photo_path}`;
        }
        return new Promise((resolve) => {
          const img = new Image();
          img.onload = () => {
            const natW = img.naturalWidth || 4;
            const natH = img.naturalHeight || 3;
            preloadedImages.set(stop.index, url);
            preloadedPhotoMeta.set(stop.index, {
              url,
              width: natW,
              height: natH,
              aspect: clamp(natW / Math.max(1, natH), 0.42, 2.6),
            });
            resolve();
          };
          img.onerror = () => resolve();
          img.src = url;
        });
      }),
    ]);

    const forceNoPhotos = SHOW_PHOTOS_PARAM === "0" || SHOW_PHOTOS_PARAM === "false";
    const mapOnlyMode = forceNoPhotos || tripData.show_photos === false || (stops.length > 0 && preloadedImages.size === 0);
    const timeline = buildTimeline(stops, INTRO_SEC, DURATION_SEC, OUTRO_SEC, preloadedImages, mapOnlyMode);
    const homeStop = stops.find((s) => s.is_home_base) || stops[0] || null;
    const startCenter = homeStop ? [homeStop.lon, homeStop.lat] : [-122.206, 47.6769];

    function wrapLon(deg) {
      return (((deg + 180) % 360) + 360) % 360 - 180;
    }

    function unwrapNear(deg, refDeg) {
      let d = deg;
      while (d - refDeg > 180) d -= 360;
      while (d - refDeg < -180) d += 360;
      return d;
    }

    // Geographic mean center, angular spread & minimal covering longitude arc (antimeridian-safe)
    let overviewCenter = startCenter;
    let overviewSpreadDeg = 20;
    let outroPlan = {
      mode: "single-region",
      lonSpanDeg: 0,
      midLon: startCenter[0],
      midLat: clamp(startCenter[1], -36, 40),
      panStartLon: startCenter[0],
      panStartLat: clamp(startCenter[1], -36, 40),
      panEndLon: startCenter[0],
      panEndLat: clamp(startCenter[1], -36, 40),
      swayHalfDeg: 14,
    };
    if (stops.length) {
      let sx = 0, sy = 0, sz = 0;
      const stopVecs = [];
      for (const s of stops) {
        const v = lonLatToVec3(s.lon, s.lat);
        stopVecs.push(v);
        sx += v[0]; sy += v[1]; sz += v[2];
      }
      overviewCenter = vec3ToLonLat([sx, sy, sz]);
      const ovVec = lonLatToVec3(overviewCenter[0], overviewCenter[1]);
      let maxAng = 0;
      for (const v of stopVecs) {
        const ang = Math.acos(clamp(dot3(v, ovVec), -1, 1)) * RAD2DEG;
        if (ang > maxAng) maxAng = ang;
      }
      overviewSpreadDeg = maxAng;

      // Find the largest empty longitudinal gap; its complement is the minimal arc covering all stops
      const normEntries = stops
        .map((s) => ({ a: ((s.lon % 360) + 360) % 360, lat: s.lat }))
        .sort((p, q) => p.a - q.a);
      let maxGap = -1;
      let maxGapIdx = 0;
      for (let i = 0; i < normEntries.length; i++) {
        const curA = normEntries[i].a;
        const nxtA = normEntries[(i + 1) % normEntries.length].a;
        const gap = i === normEntries.length - 1 ? (nxtA + 360 - curA) : (nxtA - curA);
        if (gap > maxGap) {
          maxGap = gap;
          maxGapIdx = i;
        }
      }
      const lonSpanDeg = normEntries.length <= 1 ? 0 : clamp(360 - maxGap, 0, 360);
      const westA = normEntries[(maxGapIdx + 1) % normEntries.length].a;
      const eastA = westA + lonSpanDeg;
      const midA = westA + lonSpanDeg * 0.5;

      // Compute weighted mean latitudes for the western & eastern halves of the visited arc
      let wLatSum = 0, wCnt = 0, eLatSum = 0, eCnt = 0;
      for (const e of normEntries) {
        const rel = ((e.a - westA) + 360) % 360;
        if (rel <= lonSpanDeg * 0.5) {
          wLatSum += e.lat;
          wCnt++;
        } else {
          eLatSum += e.lat;
          eCnt++;
        }
      }
      const midLat = clamp(overviewCenter[1], -36, 40);
      const westLat = clamp(wCnt ? wLatSum / wCnt : midLat, -36, 40);
      const eastLat = clamp(eCnt ? eLatSum / eCnt : midLat, -36, 40);

      // Anchor pan direction so we start on the side closest to home base
      const homeUnwrapped = unwrapNear(startCenter[0], midA);
      const startFromWest = Math.abs(homeUnwrapped - westA) <= Math.abs(homeUnwrapped - eastA);
      const margin = Math.min(14, lonSpanDeg * 0.14);
      const pWest = westA + margin;
      const pEast = eastA - margin;

      let mode = "full-globe";
      if (lonSpanDeg <= 72 && overviewSpreadDeg <= 38) {
        mode = "single-region";
      } else if (lonSpanDeg <= 195) {
        mode = "pan-span";
      }

      outroPlan = {
        mode,
        lonSpanDeg,
        midLon: midA,
        midLat,
        panStartLon: startFromWest ? pWest : pEast,
        panStartLat: startFromWest ? westLat : eastLat,
        panEndLon: startFromWest ? pEast : pWest,
        panEndLat: startFromWest ? eastLat : westLat,
        swayHalfDeg: clamp(lonSpanDeg * 0.38, 10, 22),
      };
    }

    function computeOutroZoom(isPortrait) {
      // Base full-globe zoom fills ~86% of the globe pane; zoom closer when all travel is within one continent/region
      const base = isPortrait ? 0.98 : 1.04;
      if (outroPlan.mode === "single-region") {
        const boost = lerp(0.82, 0.0, clamp(overviewSpreadDeg / 38, 0, 1));
        return base + boost;
      }
      if (outroPlan.mode === "pan-span") {
        const boost = lerp(0.32, 0.0, clamp((outroPlan.lonSpanDeg - 72) / 123, 0, 1));
        return base + boost;
      }
      return base;
    }

    const BASEMAP_PRESETS = {
      // Capped at maxzoom 6 so ESRI stays in its uniform bright sunlit green + turquoise ocean mosaic
      // and never swaps to z7-z8+ dark navy / grey urban orthophotos during camera zoom-ins.
      esri: {
        tiles: ["https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"],
        attribution: "Imagery © Esri",
        maxzoom: 6,
        oceanColor: "#15547a",
        rasterBrightnessMin: 0.08,
        rasterSaturation: 0.16,
        rasterContrast: 0.02,
        skyColor: "#64b5f6",
        horizonColor: "#bae2ff",
      },
      physical: {
        tiles: ["https://server.arcgisonline.com/ArcGIS/rest/services/World_Physical_Map/MapServer/tile/{z}/{y}/{x}"],
        attribution: "Physical Map © Esri / US National Park Service",
        maxzoom: 8,
        oceanColor: "#7cb6dc",
        rasterBrightnessMin: 0.0,
        rasterSaturation: 0.10,
        rasterContrast: 0.04,
        skyColor: "#7ec4f8",
        horizonColor: "#c9e8ff",
      },
      sentinel: {
        tiles: ["https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2024_3857/default/GoogleMapsCompatible/{z}/{y}/{x}.jpg"],
        attribution: "Sentinel-2 cloudless © EOX",
        maxzoom: 13,
        oceanColor: "#17426b",
        rasterBrightnessMin: 0.10,
        rasterSaturation: 0.22,
        rasterContrast: 0.02,
        skyColor: "#5eaef5",
        horizonColor: "#b7dfff",
      },
      sentinel_dark: {
        tiles: ["https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2024_3857/default/GoogleMapsCompatible/{z}/{y}/{x}.jpg"],
        attribution: "Sentinel-2 cloudless © EOX",
        maxzoom: 13,
        oceanColor: IS_EDITORIAL ? "#0b1a28" : "#0b2036",
        rasterBrightnessMin: 0.05,
        rasterSaturation: IS_EDITORIAL ? -0.04 : 0.06,
        rasterContrast: 0.05,
        skyColor: "#2d5580",
        horizonColor: "#6e9ac4",
      },
    };
    const basemapCfg = BASEMAP_PRESETS[BASEMAP] || BASEMAP_PRESETS.esri;

    // Initialize MapLibre GL JS v5 with bright earth raster tiles
    const map = new maplibregl.Map({
      container: "map",
      center: startCenter,
      zoom: 2.2,
      pitch: 12,
      bearing: 0,
      interactive: !CAPTURE_MODE,
      fadeDuration: 0,
      attributionControl: false,
      maxTileCacheSize: 512,
      preserveDrawingBuffer: true,
      style: {
        version: 8,
        sources: {
          "esri-satellite": {
            type: "raster",
            tiles: basemapCfg.tiles,
            tileSize: 256,
            maxzoom: basemapCfg.maxzoom,
            attribution: basemapCfg.attribution,
          },
        },
        layers: [
          {
            id: "ocean-backdrop",
            type: "background",
            paint: {
              "background-color": basemapCfg.oceanColor,
            },
          },
          {
            id: "satellite-tiles",
            type: "raster",
            source: "esri-satellite",
            paint: {
              "raster-brightness-min": basemapCfg.rasterBrightnessMin,
              "raster-saturation": basemapCfg.rasterSaturation,
              "raster-contrast": basemapCfg.rasterContrast,
              "raster-fade-duration": 0,
            },
          },
        ],
      },
    });

    await new Promise((resolve) => {
      map.on("style.load", () => {
        map.setProjection({ type: "globe" });
        map.setSky({
          "sky-color": basemapCfg.skyColor,
          "horizon-color": basemapCfg.horizonColor,
          // Keep atmosphere blend constant across z0-z9 so sky haze never shifts brightness when zooming into stops
          "atmosphere-blend": ["interpolate", ["linear"], ["zoom"], 0, 1, 9, 1, 11, 0],
        });
        resolve();
      });
    });

    // DOM handles
    const elVignette = document.getElementById("vignette");
    const elPhotoCard = document.getElementById("photo-card");
    const elPhotoFrame = elPhotoCard ? elPhotoCard.querySelector(".photo-frame") : null;
    const elPhotoImg = document.getElementById("photo-img");
    const elPhotoCity = document.getElementById("photo-city");
    const elPhotoSub = document.getElementById("photo-sub");

    const elLocationBanner = document.getElementById("location-banner");
    const elLocationDot = document.getElementById("location-dot");
    const elLocationEyebrowText = document.getElementById("location-eyebrow-text");
    const elLocationTitle = document.getElementById("location-title");
    const elLocationRegion = document.getElementById("location-region");

    const elTimelineBar = document.getElementById("timeline-bar");
    const elTimelineFill = document.getElementById("timeline-fill");
    const elTimelineMonths = [...document.querySelectorAll("#timeline-bar .timeline-months span")];
    const elBottomTotalKm = document.getElementById("bottom-total-km");

    const elIntroCard = document.getElementById("intro-card");
    const elIntroInner = elIntroCard.querySelector(".intro-inner");

    const elOutroCard = document.getElementById("outro-card");
    const elOutroInner = elOutroCard.querySelector(".outro-inner");
    const elStatsGrid = document.getElementById("stats-grid");
    const elStatKm = document.getElementById("stat-km");
    const elStatBoxFlights = document.getElementById("stat-box-flights");
    const elStatFlights = document.getElementById("stat-flights");
    const elStatBoxDrives = document.getElementById("stat-box-drives");
    const elStatDrives = document.getElementById("stat-drives");
    const elStatBoxTrains = document.getElementById("stat-box-trains");
    const elStatTrains = document.getElementById("stat-trains");
    const elStatBoxCruises = document.getElementById("stat-box-cruises");
    const elStatCruises = document.getElementById("stat-cruises");
    const elStatBoxCities = document.getElementById("stat-box-cities");
    const elStatCities = document.getElementById("stat-cities");
    const elLabelFlights = document.getElementById("label-flights");
    const elLabelDrives = document.getElementById("label-drives");
    const elLabelTrains = document.getElementById("label-trains");
    const elLabelCruises = document.getElementById("label-cruises");
    const elLabelCities = document.getElementById("label-cities");
    const elOutroFurthest = document.querySelector(".outro-furthest");
    const elStatFurthestCity = document.getElementById("stat-furthest-city");
    const elStatFurthestDist = document.getElementById("stat-furthest-dist");

    // Set singular/plural labels & hide any stat with 0 so the grid reflows cleanly
    const finalFlights = summary.total_flights || 0;
    const finalDrives = summary.total_drives || 0;
    const finalTrains = summary.total_trains || 0;
    const finalCruises = summary.total_cruises || 0;
    const finalCities = summary.unique_cities || 0;
    if (elLabelFlights) elLabelFlights.textContent = finalFlights === 1 ? "Flight" : "Flights";
    if (elLabelDrives) elLabelDrives.textContent = finalDrives === 1 ? "Roadtrip" : "Roadtrips";
    if (elLabelTrains) elLabelTrains.textContent = finalTrains === 1 ? "Train" : "Trains";
    if (elLabelCruises) elLabelCruises.textContent = finalCruises === 1 ? "Cruise" : "Cruises";
    if (elLabelCities) elLabelCities.textContent = finalCities === 1 ? "Unique City" : "Unique Cities";

    if (elStatBoxFlights) elStatBoxFlights.classList.toggle("is-empty", finalFlights <= 0);
    if (elStatBoxDrives) elStatBoxDrives.classList.toggle("is-empty", finalDrives <= 0);
    if (elStatBoxTrains) elStatBoxTrains.classList.toggle("is-empty", finalTrains <= 0);
    if (elStatBoxCruises) elStatBoxCruises.classList.toggle("is-empty", finalCruises <= 0);
    if (elStatBoxCities) elStatBoxCities.classList.toggle("is-empty", finalCities <= 0);
    const visibleStatCols = Math.max(
      1,
      (finalFlights > 0 ? 1 : 0) +
        (finalDrives > 0 ? 1 : 0) +
        (finalTrains > 0 ? 1 : 0) +
        (finalCruises > 0 ? 1 : 0) +
        (finalCities > 0 ? 1 : 0)
    );
    elStatsGrid.style.setProperty("--stat-cols", String(visibleStatCols));
    elStatsGrid.dataset.statCols = String(visibleStatCols);

    let currentPhotoSrc = "";
    let currentPhotoLayoutKey = "";

    const timelineStartFrac = stops.length ? dateProgressInYear(stops[0].start_date, year) : 0;
    const timelineEndFrac = stops.length
      ? Math.max(timelineStartFrac + 0.05, dateProgressInYear(stops[stops.length - 1].end_date, year))
      : 1;

    function computeSteadyBearing(tSec) {
      return Math.sin(tSec * 0.14) * 3.0;
    }

    function computeFlightArcLift(distKm, zoom) {
      const base = clamp(12 + Math.sqrt(Math.max(0, distKm)) * 0.68, 16, 56);
      // At zoomed-out full-globe scale, keep arcs gracefully hugging the atmosphere instead of poking out into space
      const zoomScale = zoom !== undefined ? clamp((zoom - 0.6) / 2.4, 0.20, 1.0) : 1.0;
      return base * zoomScale;
    }

    function computePhotoCardLayout(stop, isPortrait) {
      // Fit the photo's original natural aspect ratio inside safe viewport bounds with zero cropping.
      const W = window.innerWidth;
      const H = window.innerHeight;
      const vmin = Math.min(W, H);
      const meta = stop ? preloadedPhotoMeta.get(stop.index) : null;
      const ar = meta ? meta.aspect : 4 / 3;

      const padSide = IS_EDITORIAL ? clamp(vmin * 0.015, 6, 18) : 0;
      const padTop = padSide;
      const padBot = IS_EDITORIAL ? clamp(vmin * 0.02, 9, 26) : 0;
      const metaH = clamp(vmin * 0.056, 24, 62);

      let maxFrameW;
      let maxFrameH;
      if (isPortrait) {
        maxFrameW = Math.min(W * 0.82, 820) - padSide * 2;
        maxFrameH = Math.min(H * 0.44, 840) - metaH - padTop - padBot;
      } else {
        maxFrameW = Math.min(W * 0.42, 760) - padSide * 2;
        maxFrameH = Math.min(H * 0.68, 720) - metaH - padTop - padBot;
      }

      maxFrameW = Math.max(80, maxFrameW);
      maxFrameH = Math.max(80, maxFrameH);

      let frameW = maxFrameW;
      let frameH = frameW / ar;
      if (frameH > maxFrameH) {
        frameH = maxFrameH;
        frameW = frameH * ar;
      }

      const cardW = Math.round(frameW + padSide * 2);
      const cardH = Math.round(frameH + padTop + padBot + metaH);
      return {
        frameW: Math.round(frameW),
        frameH: Math.round(frameH),
        cardW,
        cardH,
        ar,
      };
    }

    function computePhotoFramePadding(weight, isPortrait, stop) {
      // Shift destination pin cleanly into the open map space not occupied by the photo card,
      // adapting automatically to landscape vs portrait photo dimensions!
      const k = clamp(weight, 0, 1);
      if (k <= 0.001) return { top: 0, bottom: 0, left: 0, right: 0 };
      const W = window.innerWidth;
      const H = window.innerHeight;
      const layout = computePhotoCardLayout(stop, isPortrait);
      if (isPortrait) {
        const bottomGap = clamp(H * 0.126, 72, 244);
        const occupiedH = clamp(layout.cardH + bottomGap + 12, H * 0.34, H * 0.56);
        return {
          top: 0,
          bottom: Math.round(occupiedH * k),
          left: 0,
          right: 0,
        };
      }
      const rightGap = clamp(W * 0.04, 18, 72);
      const occupiedW = clamp(layout.cardW + rightGap + 18, W * 0.25, W * 0.46);
      return {
        top: 0,
        bottom: Math.round(H * 0.08 * k),
        left: 0,
        right: Math.round(occupiedW * k),
      };
    }

    function stopHasVisiblePhoto(stop) {
      return Boolean(stop && !stop.skip_photo && preloadedImages.has(stop.index));
    }

    function computeStopZoom(stop, isPortrait) {
      const hasPhoto = Boolean(!stop.skip_photo && preloadedImages.has(stop.index));
      const isMapOnlyDest = Boolean(mapOnlyMode && stop.index > 0 && !stop.is_home_base);
      if (hasPhoto || isMapOnlyDest) {
        return isPortrait ? 5.7 : 6.15;
      }
      return isPortrait ? 4.45 : 4.95;
    }

    function computeTravelZoom(seg, u, isPortrait) {
      const z0 = computeStopZoom(seg.fromStop, isPortrait);
      const z1 = computeStopZoom(seg.toStop, isPortrait);
      const baseZoom = lerp(z0, z1, u);
      const distKm = seg.distKm || 0;

      let cruiseZoom;
      if (seg.mode === "drive") {
        if (distKm > 550) cruiseZoom = isPortrait ? 4.9 : 5.3;
        else if (distKm > 320) cruiseZoom = isPortrait ? 5.3 : 5.7;
        else cruiseZoom = isPortrait ? 5.7 : 6.1;
      } else if (seg.mode === "train") {
        if (distKm > 900) cruiseZoom = isPortrait ? 4.25 : 4.7;
        else if (distKm > 450) cruiseZoom = isPortrait ? 4.85 : 5.25;
        else cruiseZoom = isPortrait ? 5.5 : 5.9;
      } else {
        if (distKm > 6000) cruiseZoom = isPortrait ? 2.4 : 2.8;
        else if (distKm > 2500) cruiseZoom = isPortrait ? 3.05 : 3.45;
        else if (distKm > 800) cruiseZoom = isPortrait ? 4.15 : 4.6;
        else cruiseZoom = isPortrait ? 5.1 : 5.5;
      }

      const targetCruise = Math.min(baseZoom, cruiseZoom);
      const swoop = Math.sin(Math.PI * clamp(u, 0, 1));
      return lerp(baseZoom, targetCruise, Math.pow(swoop, 0.9));
    }

    function sampleLegPosition(leg, u) {
      if (leg.isRoadPolyline && leg.pathCum) {
        return samplePolyline(leg.gcPoints, leg.pathCum, u);
      }
      return slerpLonLat([leg.fromStop.lon, leg.fromStop.lat], [leg.toStop.lon, leg.toStop.lat], u);
    }

    function isPointOccludedByGlobe(lonLat, centerVec) {
      const v = lonLatToVec3(lonLat[0], lonLat[1]);
      const facing = dot3(v, centerVec);
      // Fast reject for far hemisphere
      if (facing <= 0.01) return true;
      // Use MapLibre GL JS v5's exact perspective globe horizon test (accounts for zoom, pitch, camera distance & padding)
      if (map.transform && typeof map.transform.isLocationOccluded === "function") {
        try {
          if (map.transform.isLocationOccluded(new maplibregl.LngLat(lonLat[0], lonLat[1]))) {
            return true;
          }
        } catch (_err) {
          // fall through to geometric fallback
        }
      }
      return false;
    }

    function projectWithAltitude(lonLat, altitudePx, centerVec, screenCenterX, screenCenterY, zoom) {
      if (isPointOccludedByGlobe(lonLat, centerVec)) return null;
      const v = lonLatToVec3(lonLat[0], lonLat[1]);
      const facing = dot3(v, centerVec);

      const p = map.project(lonLat);
      if (altitudePx <= 0.1) {
        return { x: p.x, y: p.y, facing };
      }

      // Smoothly taper altitude lift to 0 near the Earth's horizon limb so arcs tuck cleanly behind the sphere
      const limbTaper = smoothstep((facing - 0.24) / 0.34);
      const effAlt = altitudePx * limbTaper;
      if (effAlt <= 0.1) {
        return { x: p.x, y: p.y, facing };
      }

      const dx = p.x - screenCenterX;
      const dy = p.y - screenCenterY;
      const r = Math.hypot(dx, dy);
      // At globe scale, lift radially outward from globe center; zoomed in, blend with screen-up
      const z = zoom !== undefined ? zoom : 3.5;
      const isGlobeView = clamp((3.2 - z) / 1.8, 0, 1);
      const radialWeight = lerp(Math.min(1, r / 240) * 0.30, 0.92, isGlobeView);
      const upWeight = 1.0 - isGlobeView * 0.85;
      let nx = r > 1 ? (dx / r) * radialWeight : 0;
      let ny = (r > 1 ? (dy / r) * radialWeight : 0) - upWeight;
      const nLen = Math.hypot(nx, ny) || 1;
      nx /= nLen;
      ny /= nLen;
      return {
        x: p.x + nx * effAlt,
        y: p.y + ny * effAlt,
        facing,
      };
    }

    /** Project an array of [lon, lat] points (with optional per-point altitude) and binary-search exact horizon crossings. */
    function projectPathWithHorizonClip(lonLats, altFn, centerVec, scx, scy, zoom) {
      const out = [];
      for (let i = 0; i < lonLats.length; i++) {
        const ll = lonLats[i];
        const alt = altFn ? altFn(i, lonLats.length) : 0;
        const curr = projectWithAltitude(ll, alt, centerVec, scx, scy, zoom);
        if (i > 0) {
          const prevLL = lonLats[i - 1];
          const prevAlt = altFn ? altFn(i - 1, lonLats.length) : 0;
          const prevVis = out.length > 0 && out[out.length - 1] !== null;
          const currVis = curr !== null;
          if (prevVis !== currVis) {
            // Binary-search exact visible point just inside the Earth's horizon limb
            let lo = 0, hi = 1;
            let bestPt = null;
            for (let step = 0; step < 7; step++) {
              const mid = (lo + hi) * 0.5;
              const midLL = slerpLonLat(prevLL, ll, mid);
              const midAlt = lerp(prevAlt, alt, mid);
              const midPt = projectWithAltitude(midLL, midAlt, centerVec, scx, scy, zoom);
              if (prevVis) {
                if (midPt) { bestPt = midPt; lo = mid; } else { hi = mid; }
              } else {
                if (midPt) { bestPt = midPt; hi = mid; } else { lo = mid; }
              }
            }
            if (prevVis) {
              if (bestPt) out.push(bestPt);
              out.push(null);
            } else {
              out.push(null);
              if (bestPt) out.push(bestPt);
            }
          }
        }
        out.push(curr);
      }
      return out;
    }

    function strokeVisibleSegments(pts, maxJumpPx) {
      let penDown = false;
      let prev = null;
      arcCtx.beginPath();
      for (const sp of pts) {
        if (!sp) {
          penDown = false;
          prev = null;
          continue;
        }
        if (prev && Math.hypot(sp.x - prev.x, sp.y - prev.y) > maxJumpPx) {
          penDown = false;
        }
        if (!penDown) {
          arcCtx.moveTo(sp.x, sp.y);
          penDown = true;
        } else {
          arcCtx.lineTo(sp.x, sp.y);
        }
        prev = sp;
      }
      arcCtx.stroke();
    }

    function showDestinationBanner(stop, alpha, liftY, scale) {
      const parts = splitLocationParts(stop);
      elLocationBanner.classList.remove("hidden");
      elLocationBanner.style.opacity = clamp(alpha, 0, 1).toFixed(4);
      elLocationBanner.style.transform = `translateY(${liftY.toFixed(1)}px) scale(${scale.toFixed(4)})`;

      const modeText = formatModeLabel(stop.transport_mode, stop.distance_from_prev_km);
      elLocationEyebrowText.textContent = `${formatMonthYear(stop.start_date).toUpperCase()} · ${modeText}`;
      if (stop.transport_mode === "train") {
        elLocationDot.className = "location-dot mode-train";
      } else if (stop.transport_mode === "cruise") {
        elLocationDot.className = "location-dot mode-cruise";
      } else if (stop.transport_mode === "drive") {
        elLocationDot.className = "location-dot mode-drive";
      } else {
        elLocationDot.className = "location-dot";
      }
      elLocationTitle.textContent = parts.title;
      elLocationRegion.textContent = parts.region;
      elLocationRegion.classList.toggle("is-empty", !parts.region);
    }

    /** Draw refined documentary cartography: routes, ink pins, silhouettes & direct text labels. */
    function renderOverlayCanvas(state) {
      const w = window.innerWidth;
      const h = window.innerHeight;
      const maxJumpPx = Math.max(w, h) * 0.45;
      arcCtx.clearRect(0, 0, w, h);

      const hasContent =
        (state.drawnLegs && state.drawnLegs.length > 0) ||
        (state.showPins && state.visitedStops && state.visitedStops.length > 0) ||
        Boolean(state.activeTravel);
      if (!hasContent) {
        // Force Skia/Chromium compositor to flush the clear and hide layer so stale warmup pixels never linger
        arcCtx.fillStyle = "rgba(0, 0, 0, 0)";
        arcCtx.fillRect(0, 0, 1, 1);
        arcCanvas.style.visibility = "hidden";
        return;
      }
      arcCanvas.style.visibility = "visible";

      const center = map.getCenter();
      const curZoom = map.getZoom();
      const centerVec = lonLatToVec3(center.lng, center.lat);
      const centerPx = map.project(center);
      const scx = Number.isFinite(centerPx.x) ? centerPx.x : w * 0.5;
      const scy = Number.isFinite(centerPx.y) ? centerPx.y : h * 0.5;

      const inkCasingActive = "rgba(8, 12, 18, 0.86)";
      const inkCasingDone = "rgba(8, 12, 18, 0.72)";

      // 1. Draw completed + active routes with high-contrast cartographic palettes so full-year history stays crisp
      for (const leg of state.drawnLegs) {
        if (leg.mode === "drive") {
          const roadSlice = leg.isRoadPolyline && leg.pathCum
            ? slicePolyline(leg.gcPoints, leg.pathCum, leg.progress)
            : leg.gcPoints.slice(0, Math.max(2, Math.floor(leg.progress * (leg.gcPoints.length - 1)) + 1));

          const groundPts = projectPathWithHorizonClip(roadSlice, null, centerVec, scx, scy);

          arcCtx.save();
          arcCtx.lineCap = "round";
          arcCtx.lineJoin = "round";

          // Crisp dark ink casing
          arcCtx.strokeStyle = leg.isActive ? inkCasingActive : inkCasingDone;
          arcCtx.lineWidth = leg.isActive ? 8.8 : 6.4;
          strokeVisibleSegments(groundPts, maxJumpPx);

          // Rich terracotta (Editorial) or warm amber-gold (Apple) road line
          arcCtx.strokeStyle = IS_EDITORIAL
            ? (leg.isActive ? "#f08a4b" : "rgba(236, 134, 72, 0.92)")
            : (leg.isActive ? "#fbbf24" : "rgba(248, 202, 108, 0.90)");
          arcCtx.lineWidth = leg.isActive ? 4.6 : 3.3;
          strokeVisibleSegments(groundPts, maxJumpPx);
          arcCtx.restore();
        } else if (leg.mode === "train") {
          const railSlice = leg.isRoadPolyline && leg.pathCum
            ? slicePolyline(leg.gcPoints, leg.pathCum, leg.progress)
            : leg.gcPoints.slice(0, Math.max(2, Math.floor(leg.progress * (leg.gcPoints.length - 1)) + 1));

          const groundPts = projectPathWithHorizonClip(railSlice, null, centerVec, scx, scy);

          arcCtx.save();
          arcCtx.lineCap = "round";
          arcCtx.lineJoin = "round";

          // Dark ink railbed casing
          arcCtx.strokeStyle = leg.isActive ? inkCasingActive : inkCasingDone;
          arcCtx.lineWidth = leg.isActive ? 9.2 : 6.8;
          strokeVisibleSegments(groundPts, maxJumpPx);

          // Vibrant sage-emerald (Editorial) or crisp mint (Apple) rail line
          arcCtx.strokeStyle = IS_EDITORIAL
            ? (leg.isActive ? "#42c693" : "rgba(64, 198, 146, 0.92)")
            : (leg.isActive ? "#5eead4" : "rgba(110, 231, 183, 0.90)");
          arcCtx.lineWidth = leg.isActive ? 4.8 : 3.5;
          strokeVisibleSegments(groundPts, maxJumpPx);

          // Crisp fine railway tie ticks
          arcCtx.lineCap = "butt";
          arcCtx.setLineDash([2.5, 6.5]);
          arcCtx.strokeStyle = IS_EDITORIAL
            ? (leg.isActive ? "#ecfdf5" : "rgba(236, 253, 245, 0.78)")
            : (leg.isActive ? "#ffffff" : "rgba(255, 255, 255, 0.76)");
          arcCtx.lineWidth = leg.isActive ? 2.4 : 1.9;
          strokeVisibleSegments(groundPts, maxJumpPx);
          arcCtx.setLineDash([]);
          arcCtx.restore();
        } else if (leg.mode === "cruise") {
          const seaSlice = leg.isRoadPolyline && leg.pathCum
            ? slicePolyline(leg.gcPoints, leg.pathCum, leg.progress)
            : leg.gcPoints.slice(0, Math.max(2, Math.floor(leg.progress * (leg.gcPoints.length - 1)) + 1));

          const seaPts = projectPathWithHorizonClip(seaSlice, null, centerVec, scx, scy);

          arcCtx.save();
          arcCtx.lineCap = "round";
          arcCtx.lineJoin = "round";

          // Deep navy-ink nautical casing so sea routes pop vividly over dark ocean tiles
          arcCtx.strokeStyle = leg.isActive ? "rgba(4, 14, 24, 0.86)" : "rgba(4, 14, 24, 0.68)";
          arcCtx.lineWidth = leg.isActive ? 9.0 : 6.4;
          strokeVisibleSegments(seaPts, maxJumpPx);

          // Luminous ocean-teal / aquamarine cruise corridor
          arcCtx.strokeStyle = IS_EDITORIAL
            ? (leg.isActive ? "#2dd4bf" : "rgba(45, 212, 191, 0.90)")
            : (leg.isActive ? "#38e8d4" : "rgba(56, 232, 212, 0.88)");
          arcCtx.lineWidth = leg.isActive ? 4.5 : 3.2;
          strokeVisibleSegments(seaPts, maxJumpPx);

          // Crisp nautical dashed ship-wake highlight along center of sea lane
          arcCtx.setLineDash([4, 7]);
          arcCtx.strokeStyle = leg.isActive ? "rgba(240, 253, 250, 0.92)" : "rgba(240, 253, 250, 0.56)";
          arcCtx.lineWidth = leg.isActive ? 1.8 : 1.3;
          strokeVisibleSegments(seaPts, maxJumpPx);
          arcCtx.setLineDash([]);
          arcCtx.restore();
        } else {
          // Flights: crisp ink-cased cerulean/sky-blue arc so historical paths across the entire year stay clearly legible
          const totalPts = leg.gcPoints.length;
          const maxIdx = Math.max(1, Math.floor(leg.progress * (totalPts - 1)));
          const tipLL = leg.isActive
            ? slerpLonLat([leg.fromStop.lon, leg.fromStop.lat], [leg.toStop.lon, leg.toStop.lat], leg.progress)
            : null;
          const maxLift = computeFlightArcLift(leg.distKm, curZoom);
          const flightLLs = [];
          const flightUs = [];
          for (let i = 0; i <= maxIdx; i++) {
            flightLLs.push(leg.gcPoints[i]);
            flightUs.push(i / (totalPts - 1));
          }
          if (tipLL) {
            flightLLs.push(tipLL);
            flightUs.push(leg.progress);
          }
          const groundPts = projectPathWithHorizonClip(flightLLs, null, centerVec, scx, scy, curZoom);
          const arcPts = projectPathWithHorizonClip(
            flightLLs,
            (i) => Math.sin(Math.PI * flightUs[i]) * maxLift,
            centerVec,
            scx,
            scy,
            curZoom
          );

          arcCtx.save();
          arcCtx.lineCap = "round";
          arcCtx.lineJoin = "round";

          // Soft dark ground shadow cast beneath the elevated flight arc (two-pass penumbra)
          arcCtx.strokeStyle = leg.isActive ? "rgba(2, 6, 14, 0.16)" : "rgba(2, 6, 14, 0.08)";
          arcCtx.lineWidth = leg.isActive ? 9.0 : 6.0;
          strokeVisibleSegments(groundPts, maxJumpPx);
          arcCtx.strokeStyle = leg.isActive ? "rgba(2, 6, 14, 0.30)" : "rgba(2, 6, 14, 0.15)";
          arcCtx.lineWidth = leg.isActive ? 4.2 : 2.8;
          strokeVisibleSegments(groundPts, maxJumpPx);

          // Crisp dark ink casing for high contrast over clouds, snow, ocean & desert
          arcCtx.strokeStyle = leg.isActive ? "rgba(8, 12, 20, 0.74)" : "rgba(8, 12, 20, 0.56)";
          arcCtx.lineWidth = leg.isActive ? 7.4 : 5.2;
          strokeVisibleSegments(arcPts, maxJumpPx);

          // High-visibility editorial sky-blue flight track (retains 88% visibility for full-year history)
          arcCtx.strokeStyle = IS_EDITORIAL
            ? (leg.isActive ? "#5cc8f5" : "rgba(92, 200, 245, 0.88)")
            : (leg.isActive ? "#60c8ff" : "rgba(96, 200, 255, 0.88)");
          arcCtx.lineWidth = leg.isActive ? 4.0 : 2.8;
          strokeVisibleSegments(arcPts, maxJumpPx);

          // Fine bright inner highlight thread
          arcCtx.strokeStyle = leg.isActive ? "#eef9ff" : "rgba(232, 248, 255, 0.72)";
          arcCtx.lineWidth = leg.isActive ? 1.4 : 0.95;
          strokeVisibleSegments(arcPts, maxJumpPx);
          arcCtx.restore();
        }
      }

      // 2. Draw clean cartographic dots, gentle arrival ring & direct unboxed text labels
      if (state.showPins) {
        const seenLabels = new Set();
        const placedLabelBoxes = [];
        const labelFontFamily = IS_EDITORIAL
          ? '"DM Sans", sans-serif'
          : '"Plus Jakarta Sans", sans-serif';

        // Prioritize active stop, home base, and photo stops first so collision avoidance keeps key cities legible
        const orderedStops = state.showAllLabels
          ? [...state.visitedStops].sort((a, b) => {
              const pa = (state.activeStopIdx === a.index ? 4 : 0) + (a.is_home_base ? 2 : 0) + (!a.skip_photo ? 1 : 0);
              const pb = (state.activeStopIdx === b.index ? 4 : 0) + (b.is_home_base ? 2 : 0) + (!b.skip_photo ? 1 : 0);
              return pb - pa;
            })
          : state.visitedStops;

        for (const stop of orderedStops) {
          const isCurrent = state.activeStopIdx === stop.index;
          if (!isCurrent && seenLabels.has(stop.label)) continue;
          seenLabels.add(stop.label);

          const sp = projectWithAltitude([stop.lon, stop.lat], 0, centerVec, scx, scy);
          if (!sp || sp.facing < 0.06) continue;

          // Subtle arrival ring on active stop
          if (isCurrent && state.dwellProgress >= 0) {
            const pulse = easeOutCubic(clamp(state.dwellProgress * 1.4, 0, 1));
            const r = 9 + pulse * 26;
            arcCtx.save();
            arcCtx.beginPath();
            arcCtx.arc(sp.x, sp.y, r, 0, Math.PI * 2);
            arcCtx.strokeStyle = IS_EDITORIAL
              ? `rgba(251, 247, 239, ${(1 - pulse * 0.72) * 0.65})`
              : `rgba(255, 255, 255, ${(1 - pulse * 0.72) * 0.65})`;
            arcCtx.lineWidth = 1.8;
            arcCtx.stroke();
            arcCtx.restore();
          }

          // Clean cartographic pin dot
          const uiScale = clamp(Math.min(w, h) / 720, 0.88, 1.8);
          arcCtx.save();
          arcCtx.beginPath();
          arcCtx.arc(sp.x, sp.y, isCurrent ? 7.5 : 5.0, 0, Math.PI * 2);
          arcCtx.fillStyle = stop.is_home_base
            ? (IS_EDITORIAL ? "#f3d59c" : "#ffffff")
            : (IS_EDITORIAL ? "#fbf7ef" : "#ffffff");
          arcCtx.fill();
          arcCtx.lineWidth = 2.2;
          arcCtx.strokeStyle = "rgba(10, 12, 16, 0.88)";
          arcCtx.stroke();
          arcCtx.restore();

          // Direct cartographic uppercase city text with dark ink halo & 6-slot radial collision solver
          if (isCurrent || state.showAllLabels) {
            const text = (stop.city || stop.label || "").toUpperCase();
            const activePx = Math.round(20 * uiScale);
            const overviewPx = Math.round(13.2 * uiScale);
            arcCtx.save();
            arcCtx.font = isCurrent
              ? `700 ${activePx}px ${labelFontFamily}`
              : `600 ${overviewPx}px ${labelFontFamily}`;
            if ("letterSpacing" in arcCtx) {
              arcCtx.letterSpacing = isCurrent ? "0.12em" : "0.09em";
            }
            const tw = arcCtx.measureText(text).width + 8;
            const th = isCurrent ? activePx + 4 : overviewPx + 4;
            const gapX = isCurrent ? 14 : 10;
            const gapY = Math.round(th * 0.92);

            const candidates = isCurrent
              ? (sp.x + gapX + tw > w - 16
                  ? [{ x: sp.x - gapX - tw + 8, y: sp.y }]
                  : [{ x: sp.x + gapX, y: sp.y }])
              : [
                  { x: sp.x + gapX, y: sp.y },
                  { x: sp.x - gapX - tw + 8, y: sp.y },
                  { x: sp.x + 8, y: sp.y - gapY },
                  { x: sp.x + 8, y: sp.y + gapY },
                  { x: sp.x - 8 - tw + 8, y: sp.y - gapY },
                  { x: sp.x - 8 - tw + 8, y: sp.y + gapY },
                ];

            let chosen = null;
            for (const c of candidates) {
              const box = {
                x0: c.x - 3,
                y0: c.y - th * 0.52,
                x1: c.x + tw - 4,
                y1: c.y + th * 0.52,
              };
              const inBounds = box.x0 >= 8 && box.x1 <= w - 8 && box.y0 >= 8 && box.y1 <= h - 8;
              const collides = !isCurrent && placedLabelBoxes.some(
                (b) => !(box.x1 < b.x0 || box.x0 > b.x1 || box.y1 < b.y0 || box.y0 > b.y1)
              );
              if ((inBounds || isCurrent) && !collides) {
                chosen = { x: c.x, y: c.y, box };
                break;
              }
            }

            if (chosen) {
              placedLabelBoxes.push(chosen.box);
              arcCtx.textBaseline = "middle";
              arcCtx.lineJoin = "round";
              arcCtx.lineWidth = isCurrent ? 5.6 : 4.0;
              arcCtx.strokeStyle = "rgba(8, 10, 14, 0.88)";
              arcCtx.strokeText(text, chosen.x, chosen.y + 0.5);

              arcCtx.fillStyle = isCurrent
                ? (IS_EDITORIAL ? "#fbf7ef" : "#ffffff")
                : (IS_EDITORIAL ? "rgba(248, 243, 232, 0.92)" : "rgba(255, 255, 255, 0.90)");
              arcCtx.fillText(text, chosen.x, chosen.y + 0.5);
            }
            arcCtx.restore();
          }
        }
      }

      // 3. Draw clean un-badged vehicle silhouette at head of active travel leg
      if (state.activeTravel) {
        const leg = state.activeTravel;
        const u = clamp(leg.progress, 0.005, 0.995);
        const uPrev = Math.max(0, u - 0.015);
        const maxLift = leg.mode === "flight" ? computeFlightArcLift(leg.distKm, curZoom) : 0;

        const currLL = sampleLegPosition(leg, u);
        const prevLL = sampleLegPosition(leg, uPrev);

        const currPt = projectWithAltitude(currLL, Math.sin(Math.PI * u) * maxLift, centerVec, scx, scy, curZoom);
        const prevPt = projectWithAltitude(prevLL, Math.sin(Math.PI * uPrev) * maxLift, centerVec, scx, scy, curZoom);

        if (currPt && prevPt) {
          const angle = Math.atan2(currPt.y - prevPt.y, currPt.x - prevPt.x);
          const scale = window.innerWidth >= 1400 ? 1.35 : 1.22;
          if (leg.mode === "flight") {
            drawPlaneIcon(arcCtx, currPt.x, currPt.y, angle, scale);
          } else if (leg.mode === "train") {
            drawTrainIcon(arcCtx, currPt.x, currPt.y, angle, scale);
          } else if (leg.mode === "cruise") {
            drawShipIcon(arcCtx, currPt.x, currPt.y, angle, scale);
          } else {
            drawCarIcon(arcCtx, currPt.x, currPt.y, angle, scale);
          }
        }
      }
    }

    /** Core deterministic frame renderer: computes entire scene strictly from `tSec`. */
    function applyTime(tSec) {
      const t = clamp(tSec, 0, DURATION_SEC);
      const isPortrait = window.innerHeight > window.innerWidth;

      const drawnLegs = [];
      const visitedStops = [];

      let activeStopIdx = -1;
      let dwellProgress = -1;
      let activeTravel = null;
      let showPins = false;
      let showAllLabels = false;

      // ---------- PHASE 1: INTRO TITLE CARD ----------
      if (t < INTRO_SEC) {
        const u = t / Math.max(0.01, INTRO_SEC);
        const introFadeIn = smoothstep(u / 0.24);
        const introFadeOut = 1 - smoothstep((u - 0.74) / 0.26);
        const alpha = introFadeIn * introFadeOut;

        if (elVignette) elVignette.style.opacity = "1";
        elIntroCard.classList.remove("hidden");
        elIntroCard.style.opacity = alpha.toFixed(4);
        elIntroInner.style.transform = `translateY(${lerp(20, 0, easeOutCubic(u / 0.36)).toFixed(1)}px) scale(${lerp(0.96, 1.01, u).toFixed(4)})`;

        elPhotoCard.classList.add("hidden");
        elLocationBanner.classList.add("hidden");
        elTimelineBar.classList.add("hidden");
        elOutroCard.classList.add("hidden");

        const startLon = startCenter[0] - lerp(26, 0, easeCinema(u));
        const startLat = lerp(24, startCenter[1], easeCinema(u));
        const endIntroZoom = stops.length ? computeStopZoom(stops[0], isPortrait) : (isPortrait ? 4.8 : 5.2);
        const zoom = lerp(isPortrait ? 1.9 : 2.15, endIntroZoom, easeInOutCubic(Math.max(0, (u - 0.22) / 0.78)));
        map.jumpTo({
          center: [startLon, startLat],
          zoom,
          pitch: lerp(10, 32, easeInOutCubic(u)),
          bearing: lerp(-6, computeSteadyBearing(INTRO_SEC), easeInOutCubic(u)),
          padding: { top: 0, bottom: 0, left: 0, right: 0 },
        });
      }
      // ---------- PHASE 3: OUTRO SUMMARY STATS + FULL GLOBE SPLIT ----------
      else if (t >= timeline.journeyEnd) {
        const u = (t - timeline.journeyEnd) / Math.max(0.01, OUTRO_SEC);
        const cardAlpha = smoothstep(u / 0.26);
        const countU = easeOutCubic(clamp((u - 0.08) / 0.45, 0, 1));

        // Fade out the bottom-heavy journey vignette so the outro globe & all tracks shine cleanly
        if (elVignette) elVignette.style.opacity = (1 - cardAlpha).toFixed(4);

        elIntroCard.classList.add("hidden");
        elPhotoCard.classList.add("hidden");
        elLocationBanner.classList.add("hidden");
        elTimelineBar.classList.add("hidden");

        elOutroCard.classList.remove("hidden");
        elOutroCard.style.opacity = cardAlpha.toFixed(4);
        if (isPortrait) {
          elOutroInner.style.transform = `translateY(${lerp(-18, 0, easeOutCubic(u / 0.32)).toFixed(1)}px)`;
        } else {
          elOutroInner.style.transform = `translateX(${lerp(-22, 0, easeOutCubic(u / 0.32)).toFixed(1)}px)`;
        }

        elStatKm.textContent = Math.round((summary.total_km || 0) * distFactor * countU).toLocaleString("en-US");
        if (finalFlights > 0) {
          elStatFlights.textContent = Math.round(finalFlights * countU).toLocaleString("en-US");
        }
        if (finalDrives > 0) {
          elStatDrives.textContent = Math.round(finalDrives * countU).toLocaleString("en-US");
        }
        if (finalTrains > 0) {
          elStatTrains.textContent = Math.round(finalTrains * countU).toLocaleString("en-US");
        }
        if (finalCruises > 0) {
          elStatCruises.textContent = Math.round(finalCruises * countU).toLocaleString("en-US");
        }
        elStatCities.textContent = Math.round(finalCities * countU).toLocaleString("en-US");

        const furthest = summary.furthest_stop || { city: "—", distance_km: 0 };
        const hasFurthestCity = Boolean(furthest.city && String(furthest.city).trim() && furthest.city !== "—");
        if (elOutroFurthest) elOutroFurthest.classList.toggle("is-empty", !hasFurthestCity);
        if (hasFurthestCity) {
          elStatFurthestCity.textContent = furthest.city;
          const fDist = Number(furthest.distance_km || 0);
          if (fDist > 0) {
            elStatFurthestDist.classList.remove("is-empty");
            elStatFurthestDist.textContent = `${Math.round(fDist * distFactor * countU).toLocaleString("en-US")} ${unitLabel} away`;
          } else {
            elStatFurthestDist.classList.add("is-empty");
          }
        }

        showPins = true;
        showAllLabels = true;
        for (const s of stops) visitedStops.push(s);
        for (const seg of timeline.segments) {
          if (seg.kind !== "travel") continue;
          drawnLegs.push({ ...seg, progress: 1, isActive: false });
        }

        const lastStop = stops[stops.length - 1] || { lon: startCenter[0], lat: startCenter[1], skip_photo: true, index: -1 };
        const pullU = easeInOutCubic(clamp(u / 0.16, 0, 1));
        const startOutroZoom = stops.length ? computeStopZoom(lastStop, isPortrait) : (isPortrait ? 4.8 : 5.2);
        const targetOutroZoom = computeOutroZoom(isPortrait);

        let orbitLon;
        let orbitLat;
        let orbitPitch = lerp(32, 10, pullU);
        let orbitBearing = lerp(computeSteadyBearing(timeline.journeyEnd), 0, pullU);

        if (outroPlan.mode === "single-region") {
          // Single-continent / regional travel: frame all visited stops on screen and drift gently across them
          const sweepU = clamp((u - 0.10) / 0.90, 0, 1);
          const sway =
            Math.sin(sweepU * Math.PI * 1.15) *
            (outroPlan.swayHalfDeg * 0.72) *
            easeInOutSine(clamp(sweepU / 0.22, 0, 1));
          const targetLon = outroPlan.midLon + sway;
          const targetLat = outroPlan.midLat + Math.sin(sweepU * Math.PI * 1.15) * 1.5;
          const lastLonUnwrapped = unwrapNear(lastStop.lon, outroPlan.midLon);
          orbitLon = wrapLon(lerp(lastLonUnwrapped, targetLon, pullU));
          orbitLat = lerp(lastStop.lat, targetLat, pullU);
          orbitPitch = lerp(32, 18, pullU);
          orbitBearing = lerp(computeSteadyBearing(timeline.journeyEnd), Math.sin(sweepU * Math.PI * 1.15) * 3.0, pullU);
        } else if (outroPlan.mode === "pan-span") {
          // Wide regional / bi-continental travel: one slow, uninterrupted pan across ONLY the visited longitude arc
          const panPhase = clamp((u - 0.10) / 0.90, 0, 1);
          const pU = lerp(panPhase, easeInOutSine(panPhase), 0.45);
          const targetLon = lerp(outroPlan.panStartLon, outroPlan.panEndLon, pU);
          const targetLat = lerp(outroPlan.panStartLat, outroPlan.panEndLat, pU);
          const lastLonUnwrapped = unwrapNear(lastStop.lon, outroPlan.panStartLon);
          orbitLon = wrapLon(lerp(lastLonUnwrapped, targetLon, pullU));
          orbitLat = lerp(lastStop.lat, targetLat, pullU);
          orbitPitch = lerp(32, 13, pullU);
        } else {
          // Around-the-world travel (>195° span): pull back to home base and perform one slow, steady 360° globe rotation
          const homeLat = clamp(startCenter[1], -32, 34);
          const camLL = slerpLonLat([lastStop.lon, lastStop.lat], [startCenter[0], homeLat], pullU);
          const rawSpinU = clamp((u - 0.10) / 0.90, 0, 1);
          const spinU = lerp(rawSpinU, easeInOutSine(rawSpinU), 0.45);
          orbitLon = wrapLon(camLL[0] - 360.0 * spinU);
          orbitLat = camLL[1];
        }

        // Shift globe cleanly into the bottom pane (Portrait) or right pane (Landscape) with balanced margins
        // Also smoothly transition from any photo-stop padding on the final stop so there's zero jump into outro!
        const lastHasPhoto = stopHasVisiblePhoto(lastStop);
        const startPad = computePhotoFramePadding(lastHasPhoto ? 1 : 0, isPortrait, lastStop);
        const endPad = isPortrait
          ? {
              top: Math.round(window.innerHeight * 0.39),
              bottom: Math.round(window.innerHeight * 0.04),
              left: 0,
              right: 0,
            }
          : {
              top: Math.round(window.innerHeight * 0.04),
              bottom: Math.round(window.innerHeight * 0.04),
              left: Math.round(window.innerWidth * 0.42),
              right: Math.round(window.innerWidth * 0.04),
            };
        const outroPadding = {
          top: Math.round(lerp(startPad.top, endPad.top, pullU)),
          bottom: Math.round(lerp(startPad.bottom, endPad.bottom, pullU)),
          left: Math.round(lerp(startPad.left, endPad.left, pullU)),
          right: Math.round(lerp(startPad.right, endPad.right, pullU)),
        };

        map.jumpTo({
          center: [orbitLon, orbitLat],
          zoom: lerp(startOutroZoom, targetOutroZoom, pullU),
          pitch: orbitPitch,
          bearing: orbitBearing,
          padding: outroPadding,
        });
      }
      // ---------- PHASE 2: CHRONOLOGICAL JOURNEY ----------
      else {
        if (elVignette) elVignette.style.opacity = "1";
        elIntroCard.classList.add("hidden");
        elOutroCard.classList.add("hidden");
        elTimelineBar.classList.remove("hidden");

        const barFadeIn = smoothstep((t - INTRO_SEC) / 0.35);
        const barFadeOut = 1 - smoothstep((t - (timeline.journeyEnd - 0.35)) / 0.35);
        elTimelineBar.style.opacity = (barFadeIn * barFadeOut).toFixed(4);

        const journeyU = clamp((t - timeline.journeyStart) / Math.max(0.01, timeline.journeyEnd - timeline.journeyStart), 0, 1);
        const smoothYearProg = lerp(timelineStartFrac, timelineEndFrac, journeyU);
        elTimelineFill.style.width = `${(smoothYearProg * 100).toFixed(2)}%`;

        // Dynamically highlight the active month while shrinking/dimming inactive months
        const monthPos = clamp(smoothYearProg * 12 - 0.5, 0, 11);
        for (let m = 0; m < elTimelineMonths.length; m++) {
          const span = elTimelineMonths[m];
          const d = Math.abs(m - monthPos);
          const focus = Math.exp(-d * d * 1.45);
          const mOpacity = lerp(0.28, 1.0, focus);
          const mScale = lerp(0.82, 1.34, focus);
          span.style.opacity = mOpacity.toFixed(3);
          span.style.transform = `scale(${mScale.toFixed(3)})`;
          span.classList.toggle("is-active", focus > 0.55);
        }

        showPins = true;

        let activeSeg = timeline.segments[timeline.segments.length - 1];
        for (const seg of timeline.segments) {
          if (t >= seg.t0 && t <= seg.t1) {
            activeSeg = seg;
            break;
          }
        }

        for (const seg of timeline.segments) {
          if (seg === activeSeg) break;
          if (seg.kind === "dwell") {
            visitedStops.push(seg.stop);
          } else if (seg.kind === "travel") {
            drawnLegs.push({ ...seg, progress: 1, isActive: false });
          }
        }

        if (activeSeg && activeSeg.kind === "dwell") {
          const u = clamp((t - activeSeg.t0) / Math.max(0.001, activeSeg.t1 - activeSeg.t0), 0, 1);
          const stop = activeSeg.stop;
          visitedStops.push(stop);
          activeStopIdx = stop.index;
          dwellProgress = u;

          const baseZoom = computeStopZoom(stop, isPortrait);
          const isSpotlight = Boolean(activeSeg.hasPhoto || activeSeg.isDestinationSpotlight);
          const zoomPulse = isSpotlight ? Math.sin(Math.PI * u) * 0.16 : 0;
          const dwellPad = computePhotoFramePadding(activeSeg.hasPhoto ? 1 : 0, isPortrait, stop);
          map.jumpTo({
            center: [stop.lon, stop.lat],
            zoom: baseZoom + zoomPulse,
            pitch: isSpotlight ? 34 : 32,
            bearing: computeSteadyBearing(t),
            padding: dwellPad,
          });

          // Quiet odometer only — no jittery A -> B text churn!
          elBottomTotalKm.textContent = Math.round(activeSeg.cumKm * distFactor).toLocaleString("en-US");

          const photoUrl = !stop.skip_photo ? preloadedImages.get(stop.index) : null;
          if (photoUrl) {
            elLocationBanner.classList.add("hidden");
            const cardIn = smoothstep(u / 0.12);
            const cardOut = 1 - smoothstep((u - 0.87) / 0.13);
            const cardAlpha = cardIn * cardOut;
            elPhotoCard.classList.remove("hidden");
            elPhotoCard.style.opacity = cardAlpha.toFixed(4);

            const layout = computePhotoCardLayout(stop, isPortrait);
            const layoutKey = `${stop.index}:${layout.cardW}x${layout.frameH}:${isPortrait ? 1 : 0}`;
            if (currentPhotoLayoutKey !== layoutKey) {
              elPhotoCard.style.width = `${layout.cardW}px`;
              if (elPhotoFrame) {
                elPhotoFrame.style.width = `${layout.frameW}px`;
                elPhotoFrame.style.height = `${layout.frameH}px`;
              }
              currentPhotoLayoutKey = layoutKey;
            }

            const liftY = lerp(24, 0, easeOutCubic(clamp(u / 0.16, 0, 1))) + lerp(0, 10, clamp((u - 0.87) / 0.13, 0, 1));
            const scale = lerp(0.96, 1.0, easeOutCubic(clamp(u / 0.16, 0, 1)));
            // Subtle organic alternating film-print angle in editorial theme
            const tiltDeg = IS_EDITORIAL ? ((stop.index % 2 === 0 ? -1.1 : 1.0)) : 0;
            const rotStr = tiltDeg ? ` rotate(${tiltDeg}deg)` : "";
            if (isPortrait) {
              elPhotoCard.style.transform = `translateX(-50%) translateY(${liftY.toFixed(1)}px) scale(${scale.toFixed(4)})${rotStr}`;
            } else {
              elPhotoCard.style.transform = `translateY(${liftY.toFixed(1)}px) scale(${scale.toFixed(4)})${rotStr}`;
            }

            if (currentPhotoSrc !== photoUrl) {
              elPhotoImg.src = photoUrl;
              currentPhotoSrc = photoUrl;
            }
            // Keep original framing uncropped (card lift + scale provides smooth cinematic motion)
            elPhotoImg.style.transform = "none";
            elPhotoCity.textContent = stop.label;
            elPhotoSub.textContent = formatMonthYear(stop.start_date);
          } else if (activeSeg.isDestinationSpotlight) {
            // Already faded in smoothly during the final 38% of incoming travel -> stay solid, then ease out cleanly
            elPhotoCard.classList.add("hidden");
            const bannerOut = 1 - smoothstep((u - 0.86) / 0.14);
            const exitLift = lerp(0, -8, clamp((u - 0.86) / 0.14, 0, 1));
            showDestinationBanner(stop, bannerOut, exitLift, 1.0);
          } else {
            elPhotoCard.classList.add("hidden");
            elLocationBanner.classList.add("hidden");
          }
        } else if (activeSeg && activeSeg.kind === "travel") {
          const rawU = clamp((t - activeSeg.t0) / Math.max(0.001, activeSeg.t1 - activeSeg.t0), 0, 1);
          const u = easeCinema(rawU);

          elPhotoCard.classList.add("hidden");

          // In map-only mode, fade the upcoming destination headline in early (last 38% of travel)
          // so it stays comfortably readable across arrival without flashing!
          const upcoming = activeSeg.toStop;
          if (mapOnlyMode && upcoming && !upcoming.is_home_base && rawU >= 0.62) {
            const leadU = clamp((rawU - 0.62) / 0.34, 0, 1);
            const alpha = smoothstep(leadU);
            const liftY = lerp(18, 0, easeOutCubic(leadU));
            const scale = lerp(0.98, 1.0, easeOutCubic(leadU));
            showDestinationBanner(upcoming, alpha, liftY, scale);
          } else {
            elLocationBanner.classList.add("hidden");
          }

          const currLL = sampleLegPosition(activeSeg, u);
          const legState = { ...activeSeg, progress: u, isActive: true };
          drawnLegs.push(legState);
          activeTravel = legState;

          const camZoom = computeTravelZoom(activeSeg, u, isPortrait);
          const camPitch = activeSeg.mode === "drive"
            ? lerp(34, 41, Math.sin(Math.PI * u))
            : activeSeg.mode === "train"
              ? lerp(34, 39, Math.sin(Math.PI * u))
              : activeSeg.mode === "cruise"
                ? lerp(33, 37, Math.sin(Math.PI * u))
                : lerp(33, 25, Math.sin(Math.PI * u));
          // Smoothly ease map padding out of a departing photo stop and into an arriving photo stop
          const fromHasPhoto = stopHasVisiblePhoto(activeSeg.fromStop);
          const toHasPhoto = stopHasVisiblePhoto(activeSeg.toStop);
          const departPadWeight = fromHasPhoto ? (1 - easeInOutCubic(clamp(rawU / 0.36, 0, 1))) : 0;
          const arrivePadWeight = toHasPhoto ? easeInOutCubic(clamp((rawU - 0.62) / 0.38, 0, 1)) : 0;
          const travelPadStop = arrivePadWeight >= departPadWeight ? activeSeg.toStop : activeSeg.fromStop;
          const travelPad = computePhotoFramePadding(Math.max(departPadWeight, arrivePadWeight), isPortrait, travelPadStop);
          map.jumpTo({
            center: currLL,
            zoom: camZoom,
            pitch: camPitch,
            bearing: computeSteadyBearing(t),
            padding: travelPad,
          });

          const liveKm = lerp(activeSeg.cumKmStart, activeSeg.cumKmEnd, u);
          elBottomTotalKm.textContent = Math.round(liveKm * distFactor).toLocaleString("en-US");
        }
      }

      renderOverlayCanvas({
        drawnLegs,
        visitedStops,
        activeStopIdx,
        dwellProgress,
        activeTravel,
        showPins,
        showAllLabels,
      });
    }

    function safeAreTilesLoaded() {
      try {
        return Boolean(map.areTilesLoaded());
      } catch (_err) {
        return false;
      }
    }

    function waitForMapRender(waitTiles = true, tileTimeoutMs = 2000) {
      return new Promise((resolve) => {
        if (!waitTiles || safeAreTilesLoaded()) {
          requestAnimationFrame(() => resolve(false));
          return;
        }
        let done = false;
        const finish = () => {
          if (done) return;
          done = true;
          resolve(true);
        };
        const timer = setTimeout(finish, tileTimeoutMs);
        map.once("idle", () => {
          clearTimeout(timer);
          requestAnimationFrame(finish);
        });
      });
    }

    window.setFrameTime = async function (tSec, waitTiles = true) {
      applyTime(tSec);
      const waited = await waitForMapRender(waitTiles, waitTiles ? 2000 : 120);
      if (waited) applyTime(tSec);
    };

    window.getRewindMeta = () => ({
      durationSec: DURATION_SEC,
      introSec: INTRO_SEC,
      outroSec: OUTRO_SEC,
      theme: THEME,
      stopsCount: stops.length,
    });

    window.__WEBGL_LOST__ = false;
    const glCanvas = map.getCanvas();
    if (glCanvas) {
      glCanvas.addEventListener("webglcontextlost", (ev) => {
        ev.preventDefault();
        window.__WEBGL_LOST__ = true;
        console.error("MapLibre WebGL context lost!");
      });
    }

    applyTime(0);
    await waitForMapRender(true, 5000);
    window.__REWIND_READY__ = true;

    if (!CAPTURE_MODE) {
      const controls = document.getElementById("preview-controls");
      const btnPlay = document.getElementById("btn-play");
      const scrubber = document.getElementById("scrubber");
      const readout = document.getElementById("time-readout");
      if (!EMBED_MODE) {
        controls.classList.remove("hidden");
      }

      let playing = true;
      let speedMult = 1.0;
      let simTime = 0;
      let lastTs = performance.now();

      function syncScrubberUI() {
        scrubber.value = String(Math.round((simTime / DURATION_SEC) * 1000));
        readout.textContent = `${simTime.toFixed(1)}s / ${DURATION_SEC.toFixed(1)}s`;
      }

      window.__PREVIEW_API__ = {
        getState: () => ({
          playing,
          speedMult,
          simTime,
          durationSec: DURATION_SEC,
          introSec: INTRO_SEC,
          outroStart: Math.max(0, DURATION_SEC - OUTRO_SEC),
        }),
        setPlaying: (v) => {
          playing = Boolean(v);
          btnPlay.textContent = playing ? "Pause" : "Play";
          lastTs = performance.now();
        },
        setSpeed: (m) => {
          speedMult = Math.max(0.25, Math.min(4.0, Number(m) || 1.0));
        },
        seek: (tSec) => {
          simTime = clamp(Number(tSec) || 0, 0, Math.max(0.01, DURATION_SEC - 0.02));
          applyTime(simTime);
          syncScrubberUI();
          lastTs = performance.now();
        },
      };

      btnPlay.addEventListener("click", () => {
        window.__PREVIEW_API__.setPlaying(!playing);
      });

      scrubber.addEventListener("input", () => {
        window.__PREVIEW_API__.seek((parseFloat(scrubber.value) / 1000) * DURATION_SEC);
      });

      function tick(now) {
        const dt = Math.min(0.15, (now - lastTs) / 1000);
        lastTs = now;
        if (playing) {
          simTime = (simTime + dt * speedMult) % DURATION_SEC;
          applyTime(simTime);
          syncScrubberUI();
        }
        requestAnimationFrame(tick);
      }
      requestAnimationFrame(tick);
    }
  }

  window.__REWIND_READY__ = false;
  window.__REWIND_ERROR__ = null;
  init().catch((err) => {
    console.error("Travel Rewind renderer error:", err);
    window.__REWIND_ERROR__ = String(err && err.stack ? err.stack : err);
  });
})();
