"use strict";

const wonFormat = new Intl.NumberFormat("ko-KR");
const won = value => wonFormat.format(value) + "원";
const amountOf = input => Number(input.value.replaceAll(",", ""));

function formatAmount(input, event) {
  const text = input.value.trim();
  input.setCustomValidity("");
  if (!text) {
    input.value = "";
    return;
  }
  // 입력 중에는 기존 쉼표 위치가 달라질 수 있다. 붙여넣은 금액은 구분 위치도 확인한다.
  const min = Number(input.dataset.min);
  const digits = text.replaceAll(",", "");
  const inserted = event ? (event.data || "").trim() : text;
  if (!/^-?\d+$/.test(digits) ||
      (inserted.includes(",") && !/^-?\d{1,3}(,\d{3})+$/.test(inserted))) {
    input.setCustomValidity("원 단위 정수를 입력하고 쉼표는 세 자리마다 넣어 주세요.");
    return;
  }
  const value = Number(digits);
  if (value > Number(input.dataset.max)) {
    input.setCustomValidity("금액은 " + won(Number(input.dataset.max)) + " 이하여야 합니다.");
    return;
  }
  if (value < min || (min >= 0 && digits.startsWith("-"))) {
    input.setCustomValidity(won(min) + " 이상 입력하세요.");
    return;
  }
  const formatted = wonFormat.format(value);
  if (input.value === formatted) return;
  // 커서 오른쪽의 숫자 개수를 보존해 중간에서 수정해도 입력 위치가 유지된다.
  const right = input.value.slice(input.selectionStart).replaceAll(",", "").trim().length;
  input.value = formatted;
  let pos = Math.max(0, formatted.length - right - Math.floor(right / 3));
  if (event?.inputType === "deleteContentForward" && formatted[pos] === ",") pos++;
  input.setSelectionRange(pos, pos);
}

for (const input of document.querySelectorAll("input[data-won]")) formatAmount(input);
document.addEventListener("input", event => {
  if (event.target.matches("input[data-won]") && !event.isComposing) formatAmount(event.target, event);
}, true);

for (const select of document.querySelectorAll(".mcp select[name=default]")) {
  function updateDefaultBooks() {
    for (const option of select.options) {
      if (!option.value) continue;
      option.disabled = !select.form.querySelector(`[data-book="${option.value}"]`).value;
      if (option.disabled && option.selected) select.value = "";
    }
  }
  select.form.addEventListener("change", updateDefaultBooks);
  updateDefaultBooks();
}

const menu = document.querySelector("#toggle");
function toggleMenu(open) {
  document.body.classList.toggle("menu-open", open);
  menu.setAttribute("aria-expanded", String(open));
  menu.setAttribute("aria-label", open ? "메뉴 닫기" : "메뉴 열기");
}
menu?.addEventListener("click", () => {
  const open = menu.getAttribute("aria-expanded") !== "true";
  toggleMenu(open);
  if (open) document.querySelector("#sidebar a").focus();
});
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && document.body.classList.contains("menu-open")) {
    toggleMenu(false);
    menu.focus();
  }
});
document.addEventListener("click", e => {
  if (document.body.classList.contains("menu-open") && !e.target.closest("#sidebar, #toggle")) toggleMenu(false);
});
document.querySelector("#books")?.addEventListener("change", e => location.assign(e.target.value));
for (const form of document.querySelectorAll("[data-confirm]")) {
  form.addEventListener("submit", e => {
    if (!window.confirm(form.dataset.confirm)) e.preventDefault();
  });
}

const cardKind = document.querySelector("#cards [name=kind]");
if (cardKind) {
  const fields = cardKind.form.elements;
  function displayFields() {
    for (const name of ["closing_day", "due_day", "initial_amount"]) {
      const input = fields[name];
      input.closest("[data-field]").hidden = input.disabled = cardKind.value !== "credit";
      if (name !== "initial_amount") input.required = !input.disabled;
    }
    const custom = fields.custom_issuer;
    custom.required = fields.issuer.value === "other";
    custom.closest("[data-field]").hidden = custom.disabled = !custom.required;
  }
  cardKind.addEventListener("change", displayFields);
  fields.issuer.addEventListener("change", displayFields);
  displayFields();
}

// 날짜 입력과 서버가 전달한 기간은 모두 YYYY-MM-DD 형식이다.
function available(day, started, closed) {
  return (!started || started <= day) && (!closed || day <= closed);
}

function allowedDate(input, value) {
  const {rangeStart, rangeEnd, keep} = input.dataset;
  return available(value, rangeStart || input.min, rangeEnd || input.max) || keep?.split(" ").includes(value);
}

for (const input of document.querySelectorAll("input[data-keep]")) {
  function checkDate() {
    const {rangeStart, rangeEnd} = input.dataset;
    input.setCustomValidity(!input.value || allowedDate(input, input.value) ? "" :
      rangeStart + " ~ " + rangeEnd + " 범위로 입력하거나 기존 값을 유지하세요.");
  }
  input.addEventListener("input", checkDate);
  checkDate();
}

const bankOptions = document.querySelector("#bank-options");
if (bankOptions) {
  const {today, banks, sources, visible_banks, credit_hint, debit_hint} = JSON.parse(bankOptions.textContent);
  const select = document.querySelector("select[name=bank]");
  const fields = select.form.elements;
  const copy = document.querySelector("#copy-settings");
  const source = copy?.querySelector("select");
  const status = copy?.querySelector("small");
  const hint = status?.textContent;
  const visibility = fields.show_in_assets;
  let creditVisible = true;
  function updateVisibility() {
    if (!visibility.disabled) creditVisible = visibility.checked;
    visibility.disabled = cardKind.value === "debit";
    visibility.checked = visibility.disabled ? visible_banks.includes(select.value) : creditVisible;
    document.querySelector("#id_show_in_assets_helptext").textContent = visibility.disabled ? debit_hint : credit_hint;
  }
  if (cardKind) {
    cardKind.addEventListener("change", updateVisibility);
    select.addEventListener("change", updateVisibility);
  }
  function updateSources() {
    const issuer = fields.issuer.value === "other" ? fields.custom_issuer.value.trim() : fields.issuer.value;
    const availableBanks = new Set([...select.options].map(option => option.value));
    source.replaceChildren();
    sources.forEach((card, index) => {
      if (card.issuer === issuer && availableBanks.has(String(card.bank_id))) {
        source.add(new Option(card.name, index));
      }
    });
    copy.hidden = fields.kind.value !== "credit" || !source.length;
    status.textContent = hint;
  }
  if (copy) {
    fields.kind.addEventListener("change", updateSources);
    fields.issuer.addEventListener("change", updateSources);
    fields.custom_issuer.addEventListener("input", updateSources);
    source.addEventListener("change", () => status.textContent = hint);
    copy.querySelector("button").addEventListener("click", () => {
      const card = sources[source.value];
      select.value = card.bank_id;
      fields.closing_day.value = card.closing_day;
      fields.due_day.value = card.due_day;
      status.textContent = card.name + "의 결제 설정을 가져왔습니다.";
    });
  }
  function updateBanks() {
    const selected = select.value;
    const closed = fields.closed?.value;
    let day = fields.date?.value || today;
    if (fields.started?.value > day) day = fields.started.value;
    if (closed && closed < day) day = closed;
    select.replaceChildren(new Option("입출금통장 선택", ""));
    for (const bank of banks) {
      if (!available(day, bank.started, bank.closed)) continue;
      if (cardKind && bank.closed && (!closed || closed > bank.closed)) continue;
      select.add(new Option(bank.name, bank.key, false, String(bank.key) === selected));
    }
    if (cardKind) updateVisibility();
    if (copy) updateSources();
  }
  for (const field of [fields.date, fields.started, fields.closed]) {
    field?.addEventListener("input", updateBanks);
  }
  updateBanks();
}

const monthPicker = document.querySelector("#month-picker");
if (monthPicker) {
  const year = monthPicker.querySelector("select");
  const [previous, next] = monthPicker.querySelectorAll(".month-arrow");
  const grid = monthPicker.querySelector(".month-grid");
  const months = Array.from({length: 12}, (_, index) => {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = index + 1 + "월";
    return button;
  });
  grid.append(...months);

  function showYear() {
    const {min, max, monthStart, current} = document.querySelector("[data-month-start]").dataset;
    previous.disabled = year.selectedIndex === 0;
    next.disabled = year.selectedIndex === year.length - 1;
    for (const [index, button] of months.entries()) {
      const month = year.value + "-" + String(index + 1).padStart(2, "0");
      button.dataset.month = month + "-01";
      button.disabled = !available(month, min, max);
      button.setAttribute("aria-pressed", String(button.dataset.month === monthStart));
      if (month === current) button.setAttribute("aria-current", "date");
      else button.removeAttribute("aria-current");
    }
  }

  monthPicker.addEventListener("beforetoggle", event => {
    const trigger = document.querySelector("[data-month-start]");
    if (event.newState === "closed") {
      if (document.activeElement === document.body || monthPicker.contains(document.activeElement)) trigger.focus();
      return;
    }
    const {min, max, monthStart, current} = trigger.dataset;
    year.replaceChildren();
    for (let i = Number(min.slice(0, 4)); i <= Number(max.slice(0, 4)); i++) {
      year.add(new Option(i + "년", i));
    }
    year.value = monthStart.slice(0, 4);
    monthPicker.querySelector(".current-month").dataset.month = current + "-01";
    showYear();
  });
  year.addEventListener("change", showYear);
  monthPicker.addEventListener("click", event => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button === previous || button === next) {
      year.selectedIndex += button === previous ? -1 : 1;
      showYear();
      if (button.disabled) year.focus();
      return;
    }
    monthPicker.hidePopover();
    // 거래 작성에서는 클릭이 달력으로 전달되어 작성 중인 폼을 유지한다.
    if (monthPicker.hasAttribute("data-query")) {
      const query = new URLSearchParams(monthPicker.dataset.query);
      query.set("month", button.dataset.month);
      location.assign("?" + query);
    }
  });
  grid.addEventListener("keydown", event => {
    const step = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: -4, ArrowDown: 4}[event.key];
    if (!step) return;
    event.preventDefault();
    months[months.indexOf(event.target) + step]?.focus();
  });
}

const filters = document.querySelector("form.filters");
const accountFilters = ".filters #id_account, .filters #id_issuer, .filters #id_card";
if (filters) {
  const {period, start, end} = filters.elements;
  const fields = [...filters.querySelectorAll(accountFilters)];
  const error = filters.querySelector("details [role=status]");
  const navigation = document.querySelector(".month:has([data-month-start])");
  const endDates = {range: filters.dataset.rangeEnd, until: filters.dataset.today};
  let previous = period.value;

  function showPeriod() {
    const mode = period.value;
    if (previous !== mode) {
      if (previous !== "all") endDates[previous] = end.value;
      if (mode !== "all") end.value = endDates[mode];
      previous = mode;
    }
    start.closest("label").hidden = start.disabled = mode !== "range";
    if (navigation) navigation.hidden = mode !== "range";
    end.closest("label").hidden = end.disabled = mode === "all";
    end.previousElementSibling.textContent = mode === "until" ? "기준일" : "종료일";
  }

  function choicesQuery() {
    const params = new URLSearchParams({period: period.value});
    for (const field of fields) params.set(field.name, field.value);
    if (!start.disabled) params.set("start", start.value);
    if (!end.disabled) params.set("end", end.value);
    return params.toString();
  }

  let requested = choicesQuery();
  let pending;
  async function refreshChoices() {
    const query = choicesQuery();
    if (requested === query) return;
    pending?.abort();
    error.hidden = true;
    requested = query;
    if (!start.validity.valid || !end.validity.valid || (!start.disabled && start.value > end.value)) return;
    pending = new AbortController();
    const {signal} = pending;
    try {
      const response = await fetch(filters.dataset.choices + "?" + query, {signal});
      if (!response.ok || response.redirected) throw new Error();
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      if (signal.aborted) return;
      const choices = fields.map(field => doc.getElementById(field.id));
      if (choices.some((field, i) => !field || field.value !== fields[i].value)) throw new Error();
      fields.forEach((field, i) => {
        const selected = field.value;
        field.replaceChildren(...choices[i].children);
        field.value = selected;
        updateSelectLabel(field);
      });
    } catch {
      if (!signal.aborted) {
        requested = null;
        error.hidden = false;
      }
    }
  }

  for (const radio of period) radio.addEventListener("change", showPeriod);
  for (const field of [start, end]) field.addEventListener("input", refreshChoices);
  for (const field of [...period, start, end, ...fields]) field.addEventListener("change", refreshChoices);
  window.addEventListener("pageshow", () => {
    showPeriod();
    refreshChoices();
  });
}

const categoryPaths = JSON.parse(document.querySelector("#category-paths")?.textContent || "{}");

function selectedLabel(select, path = categoryPaths[select.value]) {
  return path ?? select.selectedOptions[0]?.textContent ?? "";
}

function updateSelectLabel(select) {
  const path = select.matches(accountFilters) ? null : categoryPaths[select.value];
  select.nextElementSibling.textContent = selectedLabel(select, path);
  if (path) select.setAttribute("aria-description", path);
  else select.removeAttribute("aria-description");
}

function setupWrappedSelect(select) {
  const box = document.createElement("span");
  box.className = "wrapped-select";
  const text = document.createElement("span");
  text.setAttribute("aria-hidden", "true");
  select.before(box);
  box.append(select, text);
  select.addEventListener("change", () => updateSelectLabel(select));
  updateSelectLabel(select);
}

const wrappedFields = document.querySelectorAll(`#id_category, #id_extra_category, select[name^="category_"], ${accountFilters}`);
if (wrappedFields.length) {
  wrappedFields.forEach(setupWrappedSelect);
  window.addEventListener("pageshow", () => {
    document.querySelectorAll(".wrapped-select select").forEach(updateSelectLabel);
  });
}
