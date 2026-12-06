/*
Frontend of the web HMI. Reads /api/status from the backend (hmi.py)
every second and updates the page:
- order and connection info
- order complete indicator
- status of each station (drawn with D3)
- KPI values (bar chart with D3) and KPI elements
- image and result of the latest quality measurement
- status of each pallet and the latest results

All calculations (KPIs, pallet status texts) are done in the backend, this
file only shows the data. Each show...() function updates one part of the
page, the HTML elements are found by their id (see index.html).
*/

// How often the data is read from the backend (ms)
// The page does not get updates by itself: it asks the backend for all
// data again every UPDATE_TIME milliseconds (polling).
const UPDATE_TIME = 1000;

// Order of the stations on the conveyor
// (the pallets start from the loading station 3), the stations are drawn
// in this order from left to right
const STATION_ORDER = [3, 4, 5, 6, 1, 2];

// Colours of the quality classes
const CLASS_COLOURS = {
  silver: "#c0c0c0",
  red: "#d62728",
  black: "#222222",
  empty: "#ffffff",
};

// KPIs shown in the bar chart (ratios 0..1)
const KPI_NAMES = [
  ["quality_ratio", "Quality ratio"],
  ["first_pass_yield", "First pass yield"],
  ["scrap_ratio", "Scrap ratio"],
  ["rework_ratio", "Rework ratio"],
];

// Image ID of the image on the page, the image is loaded only when it changes
// (loading the same image every second would make the image blink)
let shownImage = null;


// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

// Percent text from a ratio (null = no pieces yet)
// e.g. 0.853 -> "85.3 %"
function percent(value) {
  if (value === null || value === undefined) return "-";
  return (value * 100).toFixed(1) + " %";
}

// Time from an ISO string, e.g. "14:05:31"
function clock(isoTime) {
  if (!isoTime) return "-";
  return new Date(isoTime).toLocaleTimeString();
}

// Small SVG with 4 circles, one for each position on the pallet
// e.g. ["silver", "red", "black", "empty"] -> grey, red, black and
// white circle. Hovering a circle shows its position and class.
// Unknown classes are drawn yellow.
function positionsSvg(classes) {
  if (!classes) return "-";
  let svg = '<svg width="100" height="22">';
  classes.forEach((cls, i) => {
    svg += `<circle cx="${12 + i * 24}" cy="11" r="9"
             fill="${CLASS_COLOURS[cls] || "#ffff00"}" stroke="#555">
             <title>P${i + 1}: ${cls}</title></circle>`;
  });
  return svg + "</svg>";
}


// ---------------------------------------------------------------------------
// Page parts
// ---------------------------------------------------------------------------

// Top line: order status from the MES server, PLC connection, conveyor
// motor and times
function showInfo(data) {
  const plc = data.plc_connected
    ? '<span class="ok">connected</span>'
    : '<span class="error">not connected</span>';
  // null = not read from the PLC yet
  const motor = data.motor === null ? "-" : (data.motor ? "running" : "stopped");
  d3.select("#info").html(
    `Order ${data.order.id}: <b>${data.order.status || "-"}</b>,
     pending products: <b>${data.order.pending ?? "-"}</b> |
     PLC: ${plc} | Conveyor: ${motor} |
     Started: ${clock(data.start_time)} | Updated: ${clock(data.time)}`);
}

// Order complete indicator below the top line.
// The order is complete when the MES server reports no pending
// products, or when its status text is "Completed". The state is unknown
// until the MES server has answered (status is null): the middleware
// starts with pending = 0, which must not be shown as completed.
// The CSS classes (index.html) give the colours: green = complete,
// yellow = in progress, grey = unknown.
// Only the text is changed, so the Reset order button in the same box
// stays on the page.
function showOrderState(order) {
  const box = d3.select("#order-state");
  const text = d3.select("#order-text");
  if (order.status === null || order.status === undefined ||
      order.pending === null || order.pending === undefined) {
    box.attr("class", "box order-unknown");
    text.html(`Order ${order.id}: status not known yet`);
  } else if (order.pending === 0 ||
             String(order.status).trim().toLowerCase() === "completed") {
    box.attr("class", "box order-complete");
    text.html(`&#10004; ORDER ${order.id} COMPLETED`);
  } else {
    box.attr("class", "box order-progress");
    text.html(`Order ${order.id} in progress: ${order.pending} products pending`);
  }
}

// Reset order button. Asks for a confirmation first, because the reset
// starts the order and the KPIs again. The backend (POST /api/reset)
// sends the reset to the MES server. The button is disabled while the
// reset is running, so it can not be sent twice.
function resetOrder() {
  if (!confirm("Reset the order? The order and the KPIs start again " +
               "from the beginning.")) {
    return;
  }
  const button = d3.select("#reset-button").property("disabled", true);
  fetch("/api/reset", { method: "POST" })
    .then(response => response.json())
    .then(result => {
      if (!result.ok) {
        alert("Order reset failed: " + result.error);
      }
      update(); // show the new order status at once
    })
    .catch(error => alert("Order reset failed: " + error))
    .finally(() => button.property("disabled", false));
}

// Station drawing with D3: one box per station in the conveyor order.
// D3 data join: .data() binds one station to one SVG group, .join()
// creates the groups the first time and only updates them after that.
function showStations(stations) {
  // Stations come from the backend in order 1..6, sort them to the
  // conveyor order
  const byId = {};
  stations.forEach(s => byId[s.id] = s);
  const ordered = STATION_ORDER.map(id => byId[id]);

  const svg = d3.select("#stations");
  // Size of one station box and the space between the boxes (px)
  const width = 135, gap = 25;

  // Arrows between the stations and back to the start of the line
  svg.selectAll("line.flow")
    .data(ordered.slice(1))
    .join("line")
    .attr("class", "flow")
    .attr("x1", (d, i) => 10 + (i + 1) * (width + gap) - gap)
    .attr("x2", (d, i) => 10 + (i + 1) * (width + gap))
    .attr("y1", 55).attr("y2", 55)
    .attr("stroke", "#555").attr("stroke-width", 2);
  svg.selectAll("text.back")
    .data([0])
    .join("text")
    .attr("class", "back")
    .attr("x", 10).attr("y", 135)
    .attr("font-size", 13)
    .text("Pallet flow: S3 → S4 → S5 → S6 → S1 → S2 → back to S3");

  // One group for each station
  const groups = svg.selectAll("g.station")
    .data(ordered, d => d.id)
    .join(enter => {
      // Created only once: box, station name, pallet text, stopper text
      const g = enter.append("g").attr("class", "station");
      g.append("rect").attr("width", width).attr("height", 100)
        .attr("rx", 6).attr("stroke", "#555");
      g.append("text").attr("class", "name").attr("x", 8).attr("y", 20)
        .attr("font-weight", "bold");
      g.append("text").attr("class", "pallet").attr("x", 8).attr("y", 50);
      g.append("text").attr("class", "stopper").attr("x", 8).attr("y", 80)
        .attr("font-size", 13);
      return g;
    })
    // Place the boxes next to each other
    .attr("transform", (d, i) => `translate(${10 + i * (width + gap)}, 5)`);

  // Yellow = pallet at the station, grey = free
  groups.select("rect")
    .attr("fill", d => d.present ? "#ffd966" : "#e0e0e0");
  groups.select("text.name").text(d => `S${d.id} ${d.name}`);
  groups.select("text.pallet")
    .text(d => d.present === null ? "no data"
      : (d.present ? `Pallet ${d.pallet}` : "free"));
  // Stopper output x0Y1: TRUE = the stopper is down and the pallet is
  // released
  groups.select("text.stopper")
    .text(d => d.stopper === null ? "" : (d.stopper ? "releasing" : "stopper up"));
}

// KPI bar chart (D3) and the table of the KPI elements.
// The ratios are 0..1, the scale converts them to bar widths in pixels.
function showKpis(kpis, elements) {
  const svg = d3.select("#kpi-chart");
  const labelWidth = 130, barWidth = 250;
  const x = d3.scaleLinear().domain([0, 1]).range([0, barWidth]);

  const rows = svg.selectAll("g.kpi")
    .data(KPI_NAMES)
    .join(enter => {
      const g = enter.append("g").attr("class", "kpi");
      g.append("text").attr("class", "label").attr("y", 15);
      // Background of the bar = 100 %
      g.append("rect").attr("class", "bg").attr("x", labelWidth)
        .attr("height", 20).attr("width", barWidth).attr("fill", "#eee");
      g.append("rect").attr("class", "bar").attr("x", labelWidth)
        .attr("height", 20).attr("fill", "steelblue");
      g.append("text").attr("class", "value")
        .attr("x", labelWidth + barWidth + 8).attr("y", 15);
      return g;
    })
    .attr("transform", (d, i) => `translate(0, ${5 + i * 35})`);

  rows.select("text.label").text(d => d[1]);
  // Update the texts and bar widths every second, the transition makes
  // the bars move smoothly. No pieces yet (null) = empty bar.
  rows.select("rect.bar")
    .transition().duration(500)
    .attr("width", d => x(kpis[d[0]] || 0));
  rows.select("text.value").text(d => percent(kpis[d[0]]));

  const rate = kpis.throughput_rate;
  d3.select("#throughput").html(
    `<b>Throughput rate:</b> ${rate === null ? "-" : rate.toFixed(2)} pieces / min`);

  // KPI elements
  // AOET comes in seconds, shown in minutes
  const minutes = (elements.AOET / 60).toFixed(1);
  const table = [
    ["PQ", "Produced (inspected) quantity", elements.PQ],
    ["GQ", "Good quantity (silver)", elements.GQ],
    ["RQ", "Rework quantity (red)", elements.RQ],
    ["SQ", "Scrap quantity (black)", elements.SQ],
    ["GPQ", "Good at first inspection", elements.GPQ],
    ["AOET", "Order execution time", minutes + " min"],
    ["", "Measured pallets", elements.pallets],
  ];
  d3.select("#kpi-elements").html(
    "<tr><th>Element</th><th>Description</th><th>Value</th></tr>" +
    table.map(r => `<tr><td>${r[0]}</td><td>${r[1]}</td><td>${r[2]}</td></tr>`)
      .join(""));
}

// Latest quality measurement: pallet, result circles and the camera
// image (JPEG). history[0] is the latest result.
function showImage(data) {
  const latest = data.history.length > 0 ? data.history[0] : null;
  if (latest) {
    // Tell if the image of the measured pallet has not been received yet
    // and the latest camera image is shown instead
    const note = (data.image_id !== null && !data.image_matched)
      ? `<br>Image of this pallet not received, showing the latest
         camera image ${data.image_id}` : "";
    d3.select("#image-info").html(
      `Pallet <b>${latest.pallet}</b>, image ${latest.image_id},
       ${clock(latest.time)} ${positionsSvg(latest.classes)}${note}`);
  }
  // Load the image again only when there is a new one
  if (data.image_id !== null && data.image_id !== shownImage) {
    shownImage = data.image_id;
    // The id in the URL is only for the browser: a new URL makes it load
    // the new image. The image is hidden until the first one is received.
    d3.select("#image").attr("src", "/api/image?id=" + data.image_id)
      .style("display", null);
  }
}

// Pallet table: one row per pallet 1..8. The tables are built as HTML
// text, because they are simple and change completely every second.
function showPallets(pallets) {
  const header = "<tr><th>Pallet</th><th>Location</th><th>Last result</th>" +
    "<th>Good</th><th>Rework</th><th>Scrap</th><th>Status</th>" +
    "<th>Last measured</th><th>Measurements</th></tr>";
  const rows = pallets.map(p => {
    // At a station, or moving after the last station where it was seen
    const location = p.station ? `S${p.station}`
      : (p.last_station ? `moving (after S${p.last_station})` : "-");
    // ?? "-" = show "-" when the value has not been read from the PLC
    return `<tr><td>${p.id}</td><td>${location}</td>
      <td>${positionsSvg(p.classes)}</td>
      <td>${p.completed ?? "-"}</td><td>${p.rework ?? "-"}</td>
      <td>${p.scrap ?? "-"}</td><td>${p.status}</td>
      <td>${clock(p.last_measured)}</td><td>${p.measurements}</td></tr>`;
  });
  d3.select("#pallets").html(header + rows.join(""));
}

// Latest results table (newest first), with the positions that held a
// reworked piece and the positions classified as scrap
function showHistory(history) {
  const header = "<tr><th>Time</th><th>Pallet</th><th>Image</th>" +
    "<th>Result</th><th>Station 4 pieces</th><th>RGB</th><th>Reworked</th>" +
    "<th>Scrapped</th></tr>";
  const rows = history.map(r => {
    // Pieces seen by the station 4 piece counter, 1 = piece, 0 = empty
    const pieces = r.pieces ? r.pieces.map(p => p ? "1" : "0").join(" ") : "-";
    // RGB values measured by the camera for positions 1..4
    const rgb = r.rgb.map(c => `(${c.join(",")})`).join(" ");
    // Positions that were reworked (not the first inspection)
    const reworked = r.first_pass
      .map((first, i) => first ? null : "P" + (i + 1))
      .filter(p => p !== null).join(" ") || "-";
    // Positions that were classified as scrap (black)
    const scrapped = r.classes
      .map((cls, i) => cls === "black" ? "P" + (i + 1) : null)
      .filter(p => p !== null).join(" ") || "-";
    return `<tr><td>${clock(r.time)}</td><td>${r.pallet}</td>
      <td>${r.image_id}</td><td>${positionsSvg(r.classes)}</td>
      <td>${pieces}</td><td>${rgb}</td><td>${reworked}</td>
      <td>${scrapped}</td></tr>`;
  });
  d3.select("#history").html(header + rows.join(""));
}


// ---------------------------------------------------------------------------
// Update loop
// ---------------------------------------------------------------------------

// Read all data from the backend (/api/status, JSON) and update every
// part of the page. If the backend is not running, show an error in
// the top line instead.
function update() {
  d3.json("/api/status")
    .then(data => {
      showInfo(data);
      showOrderState(data.order);
      showStations(data.stations);
      showKpis(data.kpis, data.kpi_elements);
      showImage(data);
      showPallets(data.pallets);
      showHistory(data.history);
    })
    .catch(error => {
      d3.select("#info").html(
        `<span class="error">Backend not available: ${error}</span>`);
    });
}

// Update once immediately, then every UPDATE_TIME ms
update();
setInterval(update, UPDATE_TIME);
