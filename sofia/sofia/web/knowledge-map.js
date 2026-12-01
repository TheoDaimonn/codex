"use strict";

const knowledgeColors = {
  claim: "#bea0ff",
  skill: "#75d9b8",
  mcp: "#80c6f4",
  entity: "#efaf84",
  domain: "#e9a1ca",
  source: "#e7c779",
};

function graphPositions(nodes, edges) {
  const groups = new Map(),
    degrees = new Map();
  for (const edge of edges) {
    degrees.set(edge.source, (degrees.get(edge.source) || 0) + 1);
    degrees.set(edge.target, (degrees.get(edge.target) || 0) + 1);
  }
  for (const entry of nodes) {
    if (!groups.has(entry.domain)) groups.set(entry.domain, []);
    groups.get(entry.domain).push(entry);
  }

  const points = new Map();
  const clusters = [];
  const columns = Math.max(1, Math.ceil(Math.sqrt(groups.size * 1.35)));
  let x = 0,
    y = 0,
    height = 0;
  let index = 0;
  for (const [domain, entries] of groups) {
    entries.sort((a, b) => (degrees.get(b.id) || 0) - (degrees.get(a.id) || 0));
    const radius = Math.max(115, 64 * Math.sqrt(entries.length) + 22);
    const center = { x: x + radius, y: y + radius };
    clusters.push({ domain, ...center, radius });
    entries.forEach((entry, i) => {
      const angle = i * 2.39996323 - Math.PI / 2;
      const distance = 64 * Math.sqrt(i);
      points.set(entry.id, {
        x: center.x + Math.cos(angle) * distance,
        y: center.y + Math.sin(angle) * distance,
        size: Math.min(15, 7 + Math.log2(1 + (degrees.get(entry.id) || 0)) * 2),
      });
    });
    height = Math.max(height, radius * 2);
    x += radius * 2 + 46;
    if (++index % columns === 0) {
      y += height + 46;
      x = height = 0;
    }
  }
  return { points, clusters };
}

function knowledgeMap(nodes, edges, { open, expand, previous }) {
  const box = node("section", undefined, "knowledge-map");
  const bar = node("header"),
    tools = node("div"),
    subtitle = node("small");
  const selection = node("span", undefined, "map-selection");
  const controls = node("div", undefined, "map-tools");
  const ns = "http://www.w3.org/2000/svg";
  function shape(tag, attrs, parent) {
    const element = document.createElementNS(ns, tag);
    for (const [key, value] of Object.entries(attrs))
      element.setAttribute(key, value);
    parent.append(element);
    return element;
  }
  const svg = shape(
    "svg",
    {
      "role": "group",
      "tabindex": 0,
      "aria-label": "Интерактивный граф знаний",
    },
    box,
  );
  bar.append(subtitle, selection, tools);
  box.prepend(bar);

  const { points, clusters } = graphPositions(nodes, edges);
  const x = clusters.map((c) => c.x + c.radius),
    y = clusters.map((c) => c.y + c.radius);
  const bounds = {
    left: 0,
    top: 0,
    right: x.reduce((greatest, value) => Math.max(greatest, value), 200),
    bottom: y.reduce((greatest, value) => Math.max(greatest, value), 180),
  };
  subtitle.textContent = nodes.length + " узл. · " + edges.length + " связ.";
  const clusterLayer = shape(
    "g",
    { "aria-hidden": "true", "class": "map-clusters" },
    svg,
  );
  for (const c of clusters) {
    shape("circle", { cx: c.x, cy: c.y, r: c.radius - 24 }, clusterLayer);
    shape(
      "text",
      { x: c.x, y: c.y - c.radius + 14 },
      clusterLayer,
    ).textContent = c.domain;
  }
  const edgeLayer = shape(
    "g",
    { "aria-hidden": "true", "class": "map-edges" },
    svg,
  );
  const links = [];
  const neighbors = new Map();
  for (const e of edges) {
    const a = points.get(e.source),
      b = points.get(e.target);
    if (!a || !b || a === b) continue;
    const edge = shape(
      "line",
      { x1: a.x, y1: a.y, x2: b.x, y2: b.y },
      edgeLayer,
    );
    links.push({ ...e, element: edge });
    if (!neighbors.has(e.source)) neighbors.set(e.source, new Set());
    if (!neighbors.has(e.target)) neighbors.set(e.target, new Set());
    neighbors.get(e.source).add(e.target);
    neighbors.get(e.target).add(e.source);
  }

  const nodeLayer = shape("g", { class: "map-nodes" }, svg);
  const markers = new Map();
  const camera = previous ? { ...previous } : { x: 0, y: 0, scale: 1 };
  let adjusted = Boolean(previous);
  let dragged = false;
  const pointers = new Map();
  const matches = new Set();
  for (const entry of nodes) {
    const p = points.get(entry.id);
    const marker = shape(
      "g",
      {
        "transform": "translate(" + p.x + " " + p.y + ")",
        "role": "button",
        "tabindex": 0,
        "aria-label": entry.title,
        "aria-pressed": false,
        "class": "knowledge-node",
      },
      nodeLayer,
    );
    marker.style.setProperty(
      "--node-color",
      knowledgeColors[entry.kind] || knowledgeColors.claim,
    );
    shape("title", {}, marker).textContent = entry.title;
    shape("circle", { class: "map-hit", r: Math.max(21, p.size + 10) }, marker);
    shape("circle", { class: "map-ring", r: p.size + 7 }, marker);
    shape("circle", { class: "map-dot", r: p.size }, marker);
    const label =
      entry.title.length > 33 ? entry.title.slice(0, 32) + "…" : entry.title;
    shape("text", { y: p.size + 19 }, marker).textContent = label;
    marker.onclick = () => {
      if (!dragged) open(entry.id);
    };
    marker.onkeydown = (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        open(entry.id);
      }
    };
    markers.set(entry.id, marker);
  }

  function paint() {
    const width = (svg.clientWidth || 800) / camera.scale;
    const height = (svg.clientHeight || 520) / camera.scale;
    svg.setAttribute(
      "viewBox",
      [camera.x - width / 2, camera.y - height / 2, width, height].join(" "),
    );
    svg.classList.toggle("map-distant", camera.scale < 0.62);
  }

  function fit(extent = bounds, max = 1.18) {
    const width = (svg.clientWidth || 800) - 48;
    const height = (svg.clientHeight || 520) - 48;
    camera.x = (extent.left + extent.right) / 2;
    camera.y = (extent.top + extent.bottom) / 2;
    camera.scale = Math.min(
      max,
      width / (extent.right - extent.left),
      height / (extent.bottom - extent.top),
    );
    adjusted = extent !== bounds;
    paint();
  }

  function zoom(factor, from, to = from) {
    adjusted = true;
    const old = camera.scale;
    const minimum = Math.min(0.06, old);
    camera.scale = Math.max(minimum, Math.min(5, old * factor));
    camera.x += from.x / old - to.x / camera.scale;
    camera.y += from.y / old - to.y / camera.scale;
    paint();
  }

  function center(clientX, clientY) {
    const rect = svg.getBoundingClientRect();
    return {
      x: clientX - rect.x - rect.width / 2,
      y: clientY - rect.y - rect.height / 2,
    };
  }
  const toolbar = [
    ["Уменьшить", "−", () => zoom(0.8, { x: 0, y: 0 })],
    ["Вместить граф", "⊙", () => fit()],
    ["Увеличить", "+", () => zoom(1.25, { x: 0, y: 0 })],
  ];
  for (const [label, symbol, action] of toolbar) {
    const control = button(symbol, action);
    control.title = label;
    control.setAttribute("aria-label", label);
    controls.append(control);
  }
  const fullscreen = button("Развернуть", expand);
  fullscreen.classList.add("map-expand");
  tools.append(controls, fullscreen);

  svg.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      zoom(
        Math.exp(-Math.max(-180, Math.min(180, event.deltaY)) / 230),
        center(event.clientX, event.clientY),
      );
    },
    { passive: false },
  );
  svg.onpointerdown = (event) => {
    if (event.button !== 0) return;
    if (!pointers.size) dragged = false;
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (!event.target.closest(".knowledge-node"))
      svg.setPointerCapture(event.pointerId);
  };
  svg.onpointermove = (event) => {
    const previousPosition = pointers.get(event.pointerId);
    if (!previousPosition) return;
    const current = { x: event.clientX, y: event.clientY };
    if (
      pointers.size === 1 &&
      !dragged &&
      Math.hypot(
        current.x - previousPosition.x,
        current.y - previousPosition.y,
      ) < 5
    )
      return;
    dragged = adjusted = true;
    svg.classList.add("map-dragging");
    if (!svg.hasPointerCapture(event.pointerId))
      svg.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId, current);
    if (pointers.size === 2) {
      const other = [...pointers].find(([id]) => id !== event.pointerId)[1];
      const distance = (point) =>
        Math.hypot(point.x - other.x, point.y - other.y);
      const midpoint = (point) =>
        center((point.x + other.x) / 2, (point.y + other.y) / 2);
      zoom(
        distance(current) / Math.max(1, distance(previousPosition)),
        midpoint(previousPosition),
        midpoint(current),
      );
    } else {
      camera.x += (previousPosition.x - current.x) / camera.scale;
      camera.y += (previousPosition.y - current.y) / camera.scale;
      paint();
    }
  };
  svg.onpointerup =
    svg.onpointercancel =
    svg.onlostpointercapture =
      (event) => {
        pointers.delete(event.pointerId);
        if (!pointers.size) svg.classList.remove("map-dragging");
      };
  svg.onpointerleave = (event) => {
    if (
      event.pointerType === "mouse" &&
      !svg.hasPointerCapture(event.pointerId)
    )
      pointers.delete(event.pointerId);
  };
  svg.onkeydown = (event) => {
    if (event.target !== svg) return;
    const direction = {
      ArrowLeft: [-1, 0],
      ArrowRight: [1, 0],
      ArrowUp: [0, -1],
      ArrowDown: [0, 1],
    }[event.key];
    if (!direction) return;
    event.preventDefault();
    adjusted = true;
    camera.x += (direction[0] * 65) / camera.scale;
    camera.y += (direction[1] * 65) / camera.scale;
    paint();
  };
  const observer = new ResizeObserver(() => (adjusted ? paint() : fit()));
  observer.observe(svg);
  if (previous) paint();
  else fit();

  function highlight(active) {
    const connected = neighbors.get(active) || new Set();
    for (const [id, marker] of markers) {
      marker.setAttribute("aria-pressed", String(id === active));
      marker.classList.toggle("is-neighbor", connected.has(id));
      marker.classList.toggle("is-match", matches.has(id));
    }
    for (const link of links)
      link.element.classList.toggle(
        "is-connected",
        active === link.source || active === link.target,
      );
    selection.textContent =
      active && markers.has(active)
        ? markers.get(active).getAttribute("aria-label")
        : "";
  }

  function focus(ids) {
    const list = ids.map((id) => points.get(id)).filter(Boolean);
    if (!list.length) return;
    const point = list[0];
    const limits = list.reduce(
      (bounds, p) => ({
        left: Math.min(bounds.left, p.x - 100),
        right: Math.max(bounds.right, p.x + 100),
        top: Math.min(bounds.top, p.y - 85),
        bottom: Math.max(bounds.bottom, p.y + 85),
      }),
      { left: point.x, right: point.x, top: point.y, bottom: point.y },
    );
    fit(limits, 1.55);
  }

  return {
    box,
    highlight,
    focus,
    filter(results) {
      matches.clear();
      for (const id of results || []) matches.add(id);
      svg.classList.toggle("map-filtered", results !== null);
      subtitle.textContent =
        results === null
          ? nodes.length + " узл. · " + edges.length + " связ."
          : "Найдено: " + matches.size + " из " + nodes.length;
    },
    position: () => ({ ...camera }),
    dispose: () => observer.disconnect(),
  };
}
