"use strict";
const $ = q => document.querySelector(q);
const eur = cents => (cents / 100).toLocaleString("en-IE", {style: "currency", currency: "EUR"});

/* textContent everywhere: student names can never inject markup. */
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function api(path, body, method = body ? "POST" : "GET") {
  const r = await fetch("/api/v1/" + path, {
    method,
    headers: {"Content-Type": "application/json", "X-CSRF": "1"},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = r.status === 204 ? null : await r.json();
  if (!r.ok) {
    const e = new Error(typeof data.detail === "string" ? data.detail : "Check the fields.");
    e.status = r.status;
    throw e;
  }
  return data;
}

const run = async fn => {
  try { $("#msg").textContent = ""; await fn(); }
  catch (e) { $("#msg").textContent = e.message; }
};

/* Row actions as small underlined verbs, like marginal notes. */
function actions(map) {
  const box = el("span", "actions");
  for (const [label, fn] of Object.entries(map)) {
    const b = el("button", null, label);
    b.type = "button";
    b.onclick = () => run(async () => { await fn(); await load(); });
    box.append(b);
  }
  return box;
}

function row(list, parts) {
  const li = el("li");
  li.append(...parts);
  $(list).append(li);
}

function empty(list, text) {
  row(list, [el("span", null, text)]);
  $(list).lastChild.className = "empty";
}

const askDate = () => prompt("New date/time (YYYY-MM-DDTHH:MM)");

const dayFmt = new Intl.DateTimeFormat("en-GB", {weekday: "short", day: "numeric", month: "short"});
const timeFmt = new Intl.DateTimeFormat("en-GB", {hour: "2-digit", minute: "2-digit", hour12: false});
const dateFmt = new Intl.DateTimeFormat("en-GB", {day: "numeric", month: "short", year: "numeric"});
const periodFmt = period => new Intl.DateTimeFormat("en-GB", {month: "long", year: "numeric"})
  .format(new Date(period + "-01T12:00:00"));

async function load() {
  const now = new Date();
  const month = now.toISOString().slice(0, 7);
  const [students, lessons, credits, charges, summary] = await Promise.all(
    ["students", "lessons", "makeup-credits", "charges", "finance/summary?month=" + month]
      .map(p => api(p)));
  $("#auth-card").hidden = true;
  $("#app").hidden = false;
  $("#logout").hidden = false;

  $("#ledger-month").textContent =
    new Intl.DateTimeFormat("en-GB", {month: "long", year: "numeric"}).format(now);
  $("#stat-expected").textContent = eur(summary.expected_cents);
  $("#stat-received").textContent = eur(summary.received_cents);
  $("#stat-pending").textContent = eur(summary.pending_cents);
  $("#stat-students").textContent = students.length;

  /* Simulated seed names carry "(demo)"; show one Demo data tag instead
     of repeating the suffix on every row. */
  const clean = name => name.replace(/\s*\(demo\)$/, "");
  $("#demo-tag").hidden = !students.some(s => /\(demo\)$/.test(s.name.trim()));
  const names = Object.fromEntries(students.map(s => [s.id, clean(s.name)]));
  const who = id => names[id] || "Archived";
  for (const sel of document.querySelectorAll("select"))
    sel.replaceChildren(...students.map(s => new Option(clean(s.name), s.id)));
  for (const list of ["#students", "#lessons", "#credits", "#charges"])
    $(list).replaceChildren();

  if (!students.length) empty("#students", "No students yet.");
  students.forEach((s, i) => {
    const whoBox = el("span", "roster-who");
    whoBox.append(el("span", "roster-name", clean(s.name)),
                  el("span", "roster-instrument", s.instrument));
    row("#students", [
      el("span", "roster-no", String(i + 1).padStart(2, "0")),
      whoBox,
      actions({Archive: () => api("students/" + s.id, null, "DELETE")}),
    ]);
  });

  const upcoming = lessons.filter(l => l.status === "scheduled");
  if (!upcoming.length) empty("#lessons", "No lessons booked.");
  upcoming.forEach(l => {
    const start = new Date(l.starts_at);
    const when = el("span", "agenda-when");
    when.append(el("span", "agenda-day", dayFmt.format(start)),
                el("span", "agenda-time", timeFmt.format(start)));
    row("#lessons", [
      when,
      el("span", "agenda-who", who(l.student_id)),
      actions({
        Done: () => api(`lessons/${l.id}/attendance`, {status: "completed"}),
        "No-show": () => api(`lessons/${l.id}/attendance`, {status: "no_show"}),
        "Student cancelled": () => api(`lessons/${l.id}/cancel`, {by: "student"}),
        "I cancelled": () => api(`lessons/${l.id}/cancel`, {by: "teacher"}),
        Move: async () => { const d = askDate(); if (d) await api(`lessons/${l.id}/reschedule`, {starts_at: d}); },
      }),
    ]);
  });

  if (!credits.length) empty("#credits", "None pending.");
  credits.forEach(c => {
    const until = el("span", "credit-until", "until ");
    const time = el("time", null, dateFmt.format(new Date(c.expires_at)));
    time.dateTime = c.expires_at;
    until.append(time);
    row("#credits", [
      el("span", "credit-who", who(c.student_id)),
      until,
      actions({
        Book: async () => { const d = askDate(); if (d) await api(`makeup-credits/${c.id}/redeem`, {starts_at: d}); },
      }),
    ]);
  });

  if (!charges.length) empty("#charges", "No charges yet.");
  charges.forEach(c => {
    const due = c.amount_cents - c.paid_cents;
    const student = students.find(x => x.id === c.student_id);
    const acts = {};
    if (due > 0) acts.Payment = async () => {
      const v = prompt("Amount received (€)", (due / 100).toFixed(2));
      if (v) await api(`charges/${c.id}/payments`, {amount: v, method: "bizum"});
    };
    if (due > 0 && student?.phone) acts.WhatsApp = () => window.open(
      `https://wa.me/${student.phone.replace(/\D/g, "")}?text=${encodeURIComponent(
        `Hello ${clean(student.name)}, a friendly reminder: ${eur(due)} is pending for ${c.period}. Thank you!`)}`,
      "_blank", "noopener");
    const whoBox = el("span", "charge-who");
    whoBox.append(el("span", "charge-name", who(c.student_id)),
                  el("span", "charge-period", periodFmt(c.period)));
    const parts = [whoBox, el("span", "charge-amount", eur(c.amount_cents))];
    parts.push(due > 0
      ? el("span", "due-note", eur(due) + " due")
      : el("span", "stamp", "Paid"));
    parts.push(actions(acts)); /* empty slot keeps the money column aligned */
    row("#charges", parts);
  });
}

$("#auth").onsubmit = e => {
  e.preventDefault();
  run(async () => {
    await api("auth/" + e.submitter.value, Object.fromEntries(new FormData(e.target)));
    e.target.reset();
    await load();
  });
};
for (const [form, path] of [["student", "students"], ["lesson", "lessons"], ["charge", "charges"]])
  $("#" + form).onsubmit = e => {
    e.preventDefault();
    const data = Object.fromEntries(new FormData(e.target));
    if (data.student_id) data.student_id = Number(data.student_id);
    if (data.weeks) data.weeks = Number(data.weeks);
    run(async () => { await api(path, data); e.target.reset(); await load(); });
  };
$("#logout").onclick = () => run(async () => { await api("auth/logout", {}); location.reload(); });

load().catch(e => { if (e.status !== 401) $("#msg").textContent = e.message; });
