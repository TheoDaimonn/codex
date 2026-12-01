"use strict";

const knowledgeIcons = {
  claim: ["#c8a9ff", "M3 5q5-2 9 1 4-3 9-1v13q-5-2-9 1-4-3-9-1zM12 6v13"],
  skill: ["#77d7b6", "m14 3-9 11h6l-1 7 9-12h-6z"],
  mcp: [
    "#8cc6f6",
    "m9 8 7 7M7 10l5-5 7 7-5 5a5 5 0 0 1-7-7Zm6-6 2-2m4 8 3-3M5 18l-3 4",
  ],
  entity: ["#f1bc86", "m12 2 9 5v10l-9 5-9-5V7Zm0 10 9-5m-9 5L3 7m9 5v10"],
  domain: ["#efaed0", "M3 7V5h7l2 3h9v12H3z"],
  source: [
    "#e6cc80",
    "m9 15 6-6m-6 3-2 2a3 3 0 0 0 4 5l4-4m0-3 2-2a3 3 0 0 0-4-5l-4 4",
  ],
};

function knowledgeMap(nodes, edges, active) {
  const box = node("section", undefined, "knowledge-map");
  const bar = node("header"),
    tools = node("div"),
    subtitle = node(
      "small",
      nodes.length + " узл. · " + edges.length + " связ.",
    );
  bar.append(
    node("strong", active ? "Связи узла" : "Граф опыта"),
    subtitle,
    tools,
  );
  const ns = "http://www.w3.org/2000/svg";
  function shape(tag, attrs, parent) {
    const item = document.createElementNS(ns, tag);
    for (const [k, v] of Object.entries(attrs)) item.setAttribute(k, v);
    parent.append(item);
    return item;
  }
  const svg = shape(
    "svg",
    { "role": "group", "aria-label": "Интерактивный граф знаний" },
    box,
  );
  box.prepend(bar);
  const width = 800,
    height = 350,
    columns = Math.max(2, Math.ceil(Math.sqrt(nodes.length * 1.35)));
  const sorted = [...nodes].sort((a, b) =>
    a.id === active
      ? -1
      : b.id === active
        ? 1
        : a.title.localeCompare(b.title, "ru"),
  );
  const remaining = new Map(sorted.map((n) => [n.id, n])),
    ordered = [];
  while (remaining.size) {
    const queue = [remaining.values().next().value];
    while (queue.length) {
      const n = queue.shift();
      if (!remaining.delete(n.id)) continue;
      ordered.push(n);
      for (const e of edges) {
        const other =
          e.source === n.id ? e.target : e.target === n.id ? e.source : null;
        if (remaining.has(other)) queue.push(remaining.get(other));
      }
    }
  }
  const rows = Math.ceil(nodes.length / columns);
  const worldW = Math.max(width, columns * 191 + 60),
    worldH = Math.max(height, rows * 105 + 80);
  const points = new Map(
    ordered.map((n, i) => {
      const row = Math.floor(i / columns),
        count = Math.min(columns, nodes.length - row * columns);
      return [
        n.id,
        {
          x: worldW / 2 + ((i % columns) - (count - 1) / 2) * 188,
          y:
            worldH / 2 +
            (row - (rows - 1) / 2) * 100 +
            (count > 1 ? (i % 2 ? 18 : -18) : 0),
        },
      ];
    }),
  );
  const markerId = "map-" + crypto.randomUUID();
  const marker = shape(
    "marker",
    {
      id: markerId,
      viewBox: "0 0 10 10",
      refX: 9,
      refY: 5,
      markerWidth: 6,
      markerHeight: 6,
      orient: "auto-start-reverse",
    },
    shape("defs", {}, svg),
  );
  shape(
    "path",
    {
      "d": "M1 1 9 5 1 9",
      "fill": "none",
      "stroke": "#aa91c6",
      "stroke-width": 1.5,
    },
    marker,
  );
  for (const e of edges) {
    const a = points.get(e.source),
      b = points.get(e.target);
    if (!a || !b) continue;
    const dx = b.x - a.x,
      dy = b.y - a.y,
      length = Math.hypot(dx, dy);
    if (!length) continue;
    const pad = Math.min(
      75 / (Math.abs(dx / length) || 0.01),
      25 / (Math.abs(dy / length) || 0.01),
    );
    const line = shape(
      "line",
      {
        "x1": a.x + (dx / length) * pad,
        "y1": a.y + (dy / length) * pad,
        "x2": b.x - (dx / length) * (pad + 3),
        "y2": b.y - (dy / length) * (pad + 3),
        "stroke": "#816695",
        "stroke-width": 2,
        "marker-end": "url(#" + markerId + ")",
      },
      svg,
    );
    shape("title", {}, line).textContent =
      relationTypes[e.relation] || e.relation;
  }
  for (const n of ordered) {
    const { x, y } = points.get(n.id),
      [color, d] = knowledgeIcons[n.kind] || knowledgeIcons.claim;
    const g = shape(
      "g",
      {
        "transform": "translate(" + x + " " + y + ")",
        "role": "button",
        "tabindex": 0,
        "aria-label": n.title,
        "data-kind": n.kind,
        "class": "knowledge-node",
      },
      svg,
    );
    shape("title", {}, g).textContent =
      (graphTypes[n.kind] || n.kind) + " · " + n.title;
    shape(
      "rect",
      {
        "x": -75,
        "y": -25,
        "width": 150,
        "height": 50,
        "rx": 11,
        "fill": n.id === active ? "#352940" : "#25232e",
        "stroke": n.id === active ? color : "#4c4359",
        "stroke-width": 1.5,
      },
      g,
    );
    shape(
      "circle",
      { "cx": -53, "cy": 0, "r": 14, "fill": color, "fill-opacity": 0.13 },
      g,
    );
    shape(
      "path",
      {
        d,
        "transform": "translate(-63 -10) scale(.83)",
        "fill": "none",
        "stroke": color,
        "stroke-width": 1.8,
        "stroke-linejoin": "round",
        "stroke-linecap": "round",
      },
      g,
    );
    shape(
      "text",
      { "x": -32, "y": -3, "fill": color, "font-size": 10 },
      g,
    ).textContent = graphTypes[n.kind] || n.kind;
    const title = shape(
      "text",
      { "x": -32, "y": 13, "fill": "#f1edf7", "font-size": 12 },
      g,
    );
    title.textContent =
      n.title.length > 15 ? n.title.slice(0, 14) + "…" : n.title;
    const open = () => openGraph(n.id).catch((e) => notice(e.message));
    g.onclick = open;
    g.onkeydown = (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        open();
      }
    };
  }
  let cx = worldW / 2,
    cy = worldH / 2,
    scale = 1,
    drag = null;
  function paint() {
    svg.setAttribute(
      "viewBox",
      [
        cx - width / (2 * scale),
        cy - height / (2 * scale),
        width / scale,
        height / scale,
      ].join(" "),
    );
  }
  function fit() {
    cx = worldW / 2;
    cy = worldH / 2;
    scale = Math.min(width / worldW, height / worldH);
    paint();
  }
  for (const [label, symbol, cb] of [
    [
      "Уменьшить",
      "−",
      () => {
        scale = Math.max(0.15, scale / 1.35);
        paint();
      },
    ],
    ["Вместить граф", "⊙", fit],
    [
      "Увеличить",
      "+",
      () => {
        scale = Math.min(4, scale * 1.35);
        paint();
      },
    ],
  ]) {
    const b = button(symbol, cb);
    b.title = label;
    b.setAttribute("aria-label", label);
    tools.append(b);
  }
  svg.onpointerdown = (e) => {
    if (e.target.closest(".knowledge-node")) return;
    drag = { x: e.clientX, y: e.clientY, cx, cy };
    svg.setPointerCapture(e.pointerId);
  };
  svg.onpointermove = (e) => {
    if (!drag) return;
    const ratio = svg.getScreenCTM()?.a || 1;
    cx = drag.cx - (e.clientX - drag.x) / ratio;
    cy = drag.cy - (e.clientY - drag.y) / ratio;
    paint();
  };
  svg.onpointerup = svg.onpointercancel = () => {
    drag = null;
  };
  fit();
  return box;
}
