const byId = (id) => document.getElementById(id);
const form = byId("batch-form");
const fields = byId("batch-fields");
const room = byId("room");
const roomNote = byId("room-note");
const reloadRooms = byId("reload-rooms");
const roomCapacities = byId("room-capacities");
const roomChange = byId("room-change");
const categoryForm = byId("new-category");
let categories = [];
const send = byId("send");
const count = byId("count");
const checkIn = byId("check-in");
const checkOut = byId("check-out");
const status = byId("batch-status");
const list = byId("request-list");
const resultHeading = byId("result-heading");
const resultStatus = byId("result-status");
const requestId = byId("request-id");
const resultBody = byId("result-body");
const bookingOutcome = byId("booking-outcome");
const bookingRank = byId("booking-rank");
const bookingReason = byId("booking-reason");
const rejectionExplanations = {
  INSUFFICIENT_INVENTORY: "Not enough rooms remained for the requested quantity on at least one night.",
  MISSING_INVENTORY: "Inventory was missing for at least one night of the stay.",
  CHECK_IN_PASSED: "The check-in date had passed before the request was processed.",
  INACTIVE_ROOM_TYPE: "This room type was inactive when the worker processed the request.",
};
const terminalStatuses = new Set(["CONFIRMED", "REJECTED", "NEEDS_REVIEW"]);

let selected = 0;
let results = [];
let pollTimer;

function shiftDate(value, days) {
  const date = new Date(value + "T00:00:00Z");
  date.setUTCDate(date.getUTCDate() + days);
  return date.toISOString().slice(0, 10);
}

function updateDates() {
  checkOut.min = checkIn.value ? shiftDate(checkIn.value, 1) : "";
  checkOut.max = checkIn.value ? shiftDate(checkIn.value, 30) : "";
}

function updateSendLabel() {
  const label = count.validity.valid
    ? "Send " + count.value + " booking " + (count.valueAsNumber === 1 ? "request " : "requests ")
    : "Send booking requests ";
  send.firstChild.textContent = label;
}

function renderRoomOptions(selectedRoom = room.value) {
  room.replaceChildren(...categories.map(({ id, name, capacity }) => {
    const suffix = capacity === null ? "" : " · " + capacity + " rooms/night";
    return new Option(name + suffix, String(id));
  }));
  if (categories.some(({ id }) => String(id) === selectedRoom)) room.value = selectedRoom;
  room.disabled = categories.length === 0;
  send.disabled = room.disabled || fields.disabled;
}

async function saveRoom(form, url, method, payload) {
  const submit = form.querySelector("button");
  submit.disabled = true;
  roomChange.textContent = "";
  try {
    const response = await fetch(url, {
      method,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const saved = await response.json();
    if (!response.ok) throw new Error(typeof saved.detail === "string" ? saved.detail : "HTTP " + response.status);
    const existing = categories.find((category) => category.id === saved.id);
    if (existing) Object.assign(existing, saved);
    else {
      categories.push(saved);
      addCapacityEditor(saved);
    }
    roomNote.hidden = true;
    renderRoomOptions(existing ? room.value : String(saved.id));
    roomChange.textContent = saved.name + " set to " + saved.capacity + " rooms per night.";
    roomChange.classList.remove("error");
    return true;
  } catch (error) {
    roomChange.textContent = "Could not save rooms. " + error.message;
    roomChange.classList.add("error");
    return false;
  } finally {
    submit.disabled = false;
  }
}

function addCapacityEditor(category) {
  const form = document.createElement("form");
  form.className = "capacity-row";
  const field = document.createElement("div");
  field.className = "field";
  const input = document.createElement("input");
  input.id = "capacity-" + category.id;
  input.type = "number";
  input.min = "0";
  input.max = "2147483647";
  input.step = "1";
  input.required = true;
  input.value = category.capacity ?? "";
  const label = document.createElement("label");
  label.htmlFor = input.id;
  label.textContent = category.name + " nightly rooms";
  const save = document.createElement("button");
  save.className = "secondary";
  save.textContent = "Save";
  save.setAttribute("aria-label", "Save capacity for " + category.name);
  field.append(label, input);
  form.append(field, save);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    void saveRoom(form, "demo/room-types/" + category.id + "/capacity", "PUT", { capacity: input.valueAsNumber });
  });
  roomCapacities.append(form);
}

categoryForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = byId("category-name");
  if (!name.value.trim()) {
    name.setCustomValidity("Enter a category name.");
    name.reportValidity();
    return;
  }
  const saved = await saveRoom(categoryForm, "demo/room-types", "POST", {
    name: name.value,
    capacity: byId("category-capacity").valueAsNumber,
  });
  if (saved) categoryForm.reset();
});
byId("category-name").addEventListener("input", (event) => event.target.setCustomValidity(""));

async function loadRooms() {
  room.disabled = true;
  send.disabled = true;
  roomNote.hidden = true;
  reloadRooms.hidden = true;
  room.replaceChildren(new Option("Loading room types…", ""));
  try {
    const response = await fetch("demo/room-types");
    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.detail || "HTTP " + response.status);
    }
    categories = await response.json();
    roomCapacities.replaceChildren();
    if (categories.length === 0) {
      roomNote.textContent = "No active room types are available in the local demo database.";
      room.replaceChildren(new Option("No active room types", ""));
    } else {
      categories.forEach(addCapacityEditor);
      renderRoomOptions();
      return;
    }
  } catch (error) {
    roomNote.textContent = "Could not load room types. " + error.message;
    room.replaceChildren(new Option("Room types unavailable", ""));
  }
  roomNote.hidden = false;
  reloadRooms.hidden = false;
}

function selectResult(index) {
  selected = index;
  for (const [position, result] of results.entries()) {
    result.button.setAttribute("aria-pressed", String(position === index));
  }
  const result = results[index];
  resultHeading.textContent = "Request " + (index + 1);
  resultStatus.textContent = result.status;
  requestId.textContent = result.requestId ? "X-Request-ID: " + result.requestId : "";
  requestId.hidden = !result.requestId;
  resultBody.textContent = result.body;
  bookingRank.hidden = !result.rank;
  bookingRank.textContent = result.rank
    ? "Accepted #" + result.rank + " in this batch · Booking #" + result.booking.id
    : "";
  const explanation = rejectionExplanations[result.booking?.rejection_reason];
  bookingReason.hidden = !explanation;
  bookingReason.textContent = explanation || "";
  bookingOutcome.hidden = !result.booking;
  if (result.booking) {
    const { status, reservation_id, rejection_reason } = result.booking;
    const detail = reservation_id ? " (reservation #" + reservation_id + ")" :
      rejection_reason ? " (" + rejection_reason + ")" : "";
    bookingOutcome.textContent = "Latest booking status: " + status + detail +
      (result.pollFailed ? " — reconnecting…" : "");
    bookingOutcome.classList.toggle("error", status === "REJECTED" || status === "NEEDS_REVIEW");
  }
}

function showOutcome(result) {
  const current = result.booking.status;
  result.code.textContent = current;
  result.code.className = "result-code outcome";
  result.code.classList.toggle("error", current === "REJECTED" || current === "NEEDS_REVIEW");
  result.code.classList.toggle("waiting", current === "PENDING");
}

async function refreshBookings(batch) {
  if (batch !== results) return;
  const pending = batch.filter(({ booking }) => booking && !terminalStatuses.has(booking.status));
  await Promise.all(pending.map(async (result) => {
    try {
      const response = await fetch(result.statusUrl, { cache: "no-store", signal: AbortSignal.timeout(5000) });
      if (!response.ok) throw new Error("HTTP " + response.status);
      const booking = await response.json();
      if (batch !== results) return;
      result.booking = booking;
      result.pollFailed = false;
      showOutcome(result);
    } catch {
      result.pollFailed = true;
    }
  }));
  if (batch !== results) return;
  selectResult(selected);
  const totals = { CONFIRMED: 0, REJECTED: 0, NEEDS_REVIEW: 0, PENDING: 0 };
  let failed = 0;
  for (const result of batch) {
    if (result.booking) totals[result.booking.status]++;
    else failed++;
  }
  status.textContent = [
    totals.CONFIRMED + " confirmed", totals.REJECTED + " rejected",
    totals.PENDING ? totals.PENDING + " pending" : "",
    totals.NEEDS_REVIEW ? totals.NEEDS_REVIEW + " need review" : "",
    failed ? failed + " failed to submit" : "",
  ].filter(Boolean).join(" · ");
  if (totals.PENDING) pollTimer = setTimeout(() => refreshBookings(batch), 750);
}

function rankBookings() {
  const accepted = results.filter((result) => result.booking)
    .sort((first, second) => first.booking.id - second.booking.id);
  for (const [index, result] of accepted.entries()) {
    result.rank = index + 1;
    result.rankBadge.textContent = "#" + result.rank + " ";
    list.append(result.item);
  }
  for (const result of results) {
    if (!result.booking) list.append(result.item);
  }
  selectResult(selected);
}

function addResult(index) {
  const item = document.createElement("li");
  const button = document.createElement("button");
  const label = document.createElement("span");
  const rankBadge = document.createElement("span");
  const code = document.createElement("span");
  rankBadge.className = "result-rank";
  button.type = "button";
  button.className = "request-button";
  label.append(rankBadge, "Request " + (index + 1));
  code.className = "result-code waiting";
  code.textContent = "Waiting";
  button.append(label, code);
  button.addEventListener("click", () => selectResult(index));
  item.append(button);
  list.append(item);
  return { item, button, rankBadge, code, status: "Awaiting response", body: "Waiting for the API…", requestId: null, ok: false };
}

async function submitBooking(body) {
  try {
    const response = await fetch("demo/booking-requests", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Idempotency-Key": Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) =>
          byte.toString(16).padStart(2, "0")).join(""),
      },
      body,
    });
    const payload = await response.text();
    let display = payload || "(empty response)";
    let data;
    if (response.headers.get("content-type")?.includes("application/json") && payload) {
      try {
        data = JSON.parse(payload);
        display = JSON.stringify(data, null, 2);
      } catch { display = payload; }
    }
    return {
      ok: response.ok,
      codeText: String(response.status),
      status: "HTTP " + response.status + (response.statusText ? " " + response.statusText : ""),
      requestId: response.headers.get("X-Request-ID"),
      body: display,
      booking: response.ok && data?.status_url ? data : null,
      statusUrl: response.ok ? data?.status_url : null,
    };
  } catch (error) {
    return { ok: false, codeText: "Error", status: "Request failed", requestId: null, body: error.message };
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (send.disabled || !form.reportValidity()) return;
  clearTimeout(pollTimer);
  const batchSize = count.valueAsNumber;
  const body = JSON.stringify({
    room_type_id: Number(room.value),
    check_in: checkIn.value,
    check_out: checkOut.value,
    quantity: byId("quantity").valueAsNumber,
  });
  fields.disabled = true;
  send.disabled = true;
  send.firstChild.textContent = "Sending requests… ";
  let completed = 0;
  let accepted = 0;
  list.replaceChildren();
  results = Array.from({ length: batchSize }, (_, index) => addResult(index));
  byId("empty").hidden = true;
  byId("responses").hidden = false;
  status.textContent = "0 / " + batchSize + " complete";
  selectResult(0);

  try {
    await Promise.all(results.map(async (result, index) => {
      Object.assign(result, await submitBooking(body));
      result.code.textContent = result.codeText;
      result.code.className = "result-code" + (result.ok ? "" : " error");
      if (result.booking) showOutcome(result);
      if (result.ok) accepted++;
      completed++;
      status.textContent = completed + " / " + batchSize + " complete";
      if (index === selected) selectResult(index);
    }));
    status.textContent = accepted + " accepted · " + (batchSize - accepted) + " failed";
    if (accepted) {
      rankBookings();
      void refreshBookings(results);
    }
  } finally {
    fields.disabled = false;
    send.disabled = room.disabled;
    updateSendLabel();
  }
});

const today = new Date();
const localDate = [today.getFullYear(), String(today.getMonth() + 1).padStart(2, "0"), String(today.getDate()).padStart(2, "0")].join("-");
checkIn.value = shiftDate(localDate, 7);
checkOut.value = shiftDate(checkIn.value, 2);
count.addEventListener("input", updateSendLabel);
checkIn.addEventListener("change", updateDates);
reloadRooms.addEventListener("click", loadRooms);
updateDates();
loadRooms();
