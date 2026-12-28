"use strict";

const scheduleRows = [...document.querySelectorAll("#schedule section")];
const unassigned = document.querySelector("#balance");

function updateBalance() {
  if (!unassigned) return;
  const remaining = field => scheduleRows.reduce((sum, row) => {
    const input = row.querySelector('[name$="-' + field + '"]');
    return sum + Number(row.dataset[field]) - amountOf(input);
  }, 0);
  const principal = remaining("amount"), discount = remaining("discount");
  const invalid = !Number.isFinite(principal + discount);
  unassigned.textContent = invalid ? "원금과 할인액을 확인하세요." :
    "미배분 원금 " + won(principal) + " · 미배분 할인 " + won(discount);
  unassigned.classList.toggle("expense", invalid || Boolean(principal || discount));
}

function showChange(row) {
  const [month, principal, discount, fee] = row.querySelectorAll("input");
  const old = row.dataset;
  const initial = old.amount * old.sign - old.discount + Number(old.fee);
  const current = amountOf(principal) * old.sign - amountOf(discount) + amountOf(fee);
  row.querySelector("output").textContent = old.month + " " + won(initial) + " → " +
    (month.value && Number.isFinite(current) ? month.value + " " + won(current) : "입력값 확인");
}

const monthIndex = value => Number(value.slice(0, 4)) * 12 + Number(value.slice(5)) - 1;
updateBalance();
for (const [index, row] of scheduleRows.entries()) {
  const month = row.querySelector('input[type="month"]');
  const restore = row.querySelector('[name$="-restore"]');
  row.querySelector("[data-default]")?.addEventListener("click", event => {
    month.value = event.currentTarget.dataset.default;
    month.dispatchEvent(new Event("input", {bubbles: true}));
    restore.disabled = false;
  });
  row.querySelector("[data-follow]")?.addEventListener("click", () => {
    if (!month.validity.valid) return;
    const offset = monthIndex(month.value) - monthIndex(row.dataset.month);
    for (const later of scheduleRows.slice(index + 1)) {
      const target = later.querySelector('input[type="month"]');
      if (target.disabled) continue;
      const shifted = monthIndex(later.dataset.month) + offset;
      target.value = Math.floor(shifted / 12) + "-" + String(shifted % 12 + 1).padStart(2, "0");
      target.dispatchEvent(new Event("input", {bubbles: true}));
    }
  });
  row.addEventListener("input", event => {
    if (event.target === month) restore.disabled = true;
    else updateBalance();
    showChange(row);
  });
  showChange(row);
}
