"use strict";

const calendar = document.querySelector("#entry-calendar");
const calendarToggle = document.querySelector("#calendar-toggle");
const calendarContent = document.querySelector("#calendar-content");
const calendarStatus = calendar.querySelector("[role=status]");
const entryDate = document.querySelector("#entry").elements.date;
let monthRequest;

function expandCalendar(open) {
  calendarToggle.setAttribute("aria-expanded", String(open));
  calendarToggle.textContent = open ? "달력 접기" : "달력 보기";
}
try {
  expandCalendar(localStorage.getItem("entryCalendarOpen") === "true");
} catch {}
calendarToggle.addEventListener("click", () => {
  const open = calendarToggle.getAttribute("aria-expanded") !== "true";
  expandCalendar(open);
  try {
    localStorage.setItem("entryCalendarOpen", String(open));
  } catch {}
});

function markDate(focusDate = "") {
  const buttons = calendar.querySelectorAll("[data-date]");
  for (const button of buttons) {
    button.setAttribute("aria-disabled", String(!allowedDate(entryDate, button.dataset.date)));
    button.setAttribute("aria-pressed", String(button.dataset.date === entryDate.value));
    button.tabIndex = -1;
  }
  const active = (focusDate && calendarContent.querySelector('[data-date="' + focusDate + '"]')) ||
    calendarContent.querySelector('[aria-pressed="true"]') || calendarContent.querySelector("[aria-current]") || buttons[0];
  active.tabIndex = 0;
  if (focusDate) active.focus();
}

async function showMonth(day, focusDate) {
  monthRequest?.abort();
  calendarStatus.classList.remove("error");
  calendarStatus.textContent = "";
  const current = calendar.querySelector("[data-month-start]").dataset.monthStart;
  if (!day || current.slice(0, 7) === day.slice(0, 7)) {
    markDate(focusDate);
    return;
  }
  markDate();
  monthRequest = new AbortController();
  const {signal} = monthRequest;
  calendarStatus.textContent = "달력을 불러오는 중입니다.";
  try {
    const response = await fetch(calendar.dataset.url + "?month=" + day, {signal});
    if (!response.ok || response.redirected) throw new Error();
    const html = await response.text();
    if (signal.aborted) return;
    const focused = document.activeElement;
    const navIndex = [...calendar.querySelectorAll(".month button")].indexOf(focused);
    const result = new DOMParser().parseFromString(html, "text/html");
    const month = result.querySelector("[data-month-start]").textContent.trim();
    calendarContent.replaceChildren(...result.body.children);
    markDate(focused?.hasAttribute("data-date") ? focusDate : "");
    if (navIndex >= 0) {
      const nav = calendar.querySelectorAll(".month button")[navIndex];
      (nav.disabled ? calendar.querySelector("[data-today]") : nav).focus();
    }
    calendarStatus.textContent = month + " 달력";
  } catch {
    if (signal.aborted) return;
    calendarStatus.classList.add("error");
    calendarStatus.textContent = "달력을 불러오지 못했습니다. 다시 선택하세요.";
  }
}

function syncCalendar() {
  showMonth(entryDate.validity.valid ? entryDate.value : "");
}
calendar.addEventListener("click", event => {
  const button = event.target.closest("button[data-month], button[data-date], button[data-today]");
  if (!button) return;
  const {month, date, today} = button.dataset;
  if (month) return showMonth(month);
  if (date && !allowedDate(entryDate, date)) return;
  if (entryDate.value === (date || today)) return syncCalendar();
  entryDate.value = date || today;
  entryDate.dispatchEvent(new Event("input", {bubbles: true}));
});
calendar.addEventListener("keydown", event => {
  const day = event.target.dataset.date;
  const step = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7}[event.key];
  if (!day || !step) return;
  event.preventDefault();
  const target = new Date(day);
  target.setUTCDate(target.getUTCDate() + step);
  const next = target.toISOString().slice(0, 10);
  const {min, max} = calendar.querySelector(".calendar-days").dataset;
  if (available(next, min, max)) showMonth(next, next);
});
entryDate.addEventListener("input", syncCalendar);
entryDate.form.addEventListener("reset", () => requestAnimationFrame(syncCalendar));
window.addEventListener("pageshow", syncCalendar);
markDate();
