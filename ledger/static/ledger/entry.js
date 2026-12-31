"use strict";

function memoAmount(text) {
  let sum = null;
  for (const [, value] of text.matchAll(/(-?\d[\d,.]*)[ \t]*원/g)) {
    // 소수나 쉼표 위치가 잘못된 금액의 뒷자리만 더하지 않는다.
    if (!/^-?(?:\d+|\d{1,3}(?:,\d{3})+)$/.test(value)) continue;
    sum = (sum ?? 0n) + BigInt(value.replaceAll(",", ""));
  }
  return sum;
}

const entry = document.querySelector("#entry");
const save = document.querySelector("#save");
entry?.addEventListener("keydown", e => {
  if (e.key !== "Enter" || (!e.ctrlKey && !e.target.matches("[data-save-on-enter] input"))) return;
  e.preventDefault();
  // Safari에서는 조합 확정 시 isComposing이 먼저 해제될 수 있다.
  if (e.repeat || e.isComposing || e.keyCode === 229) return;
  if (!e.ctrlKey && (e.shiftKey || e.altKey || e.metaKey)) return;
  if (!save.disabled) entry.requestSubmit(save);
});
if (entry?.elements.kind) {
  if (entry.hasAttribute("data-clear-date-query")) {
    const url = new URL(location.href);
    url.searchParams.delete("date");
    entry.action = url.pathname + url.search;
    history.replaceState(history.state, "", url);
  }
  const {choices, rows, types, groups, labels, retained, card_terms} = JSON.parse(document.querySelector("#options").textContent);
  const sides = [...entry.querySelectorAll("[data-side]")];
  const total = entry.elements.amount;
  const memo = entry.elements.memo;
  let lastMemo;
  const output = document.querySelector("#difference");
  const accountHint = document.querySelector("#account-hint");
  const refundHint = document.querySelector("#refund-hint");
  const cost = document.querySelector("#transfer-cost");
  const costFields = cost.querySelector("fieldset");
  const costSummary = cost.querySelector("summary small");
  const extraCategory = entry.elements.extra_category;
  const cardOptions = document.querySelector("#card-options");
  const panels = new Map();
  const discountHint = document.querySelector("#discount-hint");
  entry.addEventListener("invalid", event => {
    const section = event.target.closest("details");
    if (section) section.open = true;
  }, true);
  total.setAttribute("aria-describedby", [total.getAttribute("aria-describedby"), refundHint.id].filter(Boolean).join(" "));
  const kind = () => entry.elements.kind.value || "expense";
  const date = entry.elements.date;
  const repeat = entry.elements.repeat;
  if (repeat) {
    const options = document.querySelector("#repeat-options");
    function showRepeat() {
      options.hidden = !repeat.value;
      for (const field of options.querySelectorAll("input, select")) {
        const show = {
          weekday: repeat.value === "weekly", month: repeat.value === "yearly",
          day: ["monthly", "yearly"].includes(repeat.value), holiday: !!repeat.value
        }[field.name];
        field.closest("label").hidden = field.disabled = !show;
        field.required = show;
      }
    }
    repeat.addEventListener("change", showRepeat);
    showRepeat();
  }

  function addCard(card, values) {
    const panel = cardOptions.content.firstElementChild.cloneNode(true);
    panel.id += "-" + card.key;
    const summary = panel.querySelector("summary");
    summary.id = panel.id + "-label";
    panel.querySelector("fieldset").setAttribute("aria-labelledby", summary.id);
    for (const input of panel.querySelectorAll("input")) {
      input.value = values?.[input.name] ?? "";
      input.name += "_" + card.key;
      input.id = "id_" + input.name;
      if (input.hasAttribute("data-won")) formatAmount(input);
    }
    if (values?.months > 1 || amountOf(panel.querySelector("[data-won]")) || values?.rate > 0) panel.open = true;
    panels.set(card.key, panel);
    return panel;
  }

  function updateCards(priced, values) {
    const allowDiscount = sides[0].querySelectorAll(".part").length === 1;
    const selected = new Set();
    let pricedOnly = false;
    let previous = discountHint;
    discountHint.hidden = true;
    for (const part of sides[1].querySelectorAll(".part")) {
      const key = part.querySelector("select").value;
      const card = choices.find(c => c.key === key && c.group === "card");
      if (!card || kind() !== "expense" || selected.has(key)) continue;
      selected.add(key);
      const panel = panels.get(key) || addCard(card, values?.[key]);
      if (previous.nextElementSibling !== panel) previous.after(panel);
      previous = panel;
      const [discount, months, rate] = panel.querySelectorAll("input");
      const credit = panel.querySelector(".credit-fields");
      const amount = part.querySelector("input");
      panel.hidden = panel.querySelector("fieldset").disabled = !priced || (!card.credit && !allowDiscount);
      if (priced && !allowDiscount) discountHint.hidden = false;
      discount.closest(".grid").hidden = discount.disabled = !allowDiscount;
      credit.hidden = months.disabled = !card.credit;
      credit.querySelector("small span").hidden = !allowDiscount;
      const installment = card.credit && Number(months.value) >= 2;
      rate.disabled = !installment;
      const reduction = allowDiscount ? amountOf(discount) : 0;
      panel.querySelector(".net").textContent = amount.value ? "할인 후 " + won(amountOf(amount) - reduction) : "";
      const label = !card.credit ? "카드 할인" : allowDiscount ? "카드 할인·할부" : "할부";
      panel.querySelector("summary span").textContent = card.name + " · " + label;
      const terms = [];
      if (reduction > 0) terms.push(won(reduction) + " 할인");
      if (installment) terms.push(months.value + "개월" + (Number(rate.value) ? " · 연\u00a0" + Number(rate.value) + "%" : " 무이자"));
      panel.querySelector("summary small").textContent = terms.join(" · ");
      if (!panel.hidden && terms.length) pricedOnly = true;
    }
    for (const [key, panel] of panels) {
      if (!selected.has(key)) {
        panel.remove();
        panels.delete(key);
      }
    }
    return pricedOnly;
  }

  function calculate(values) {
    const amount = amountOf(total);
    const expense = kind() === "expense";
    if (total.value && amount === 0) total.setCustomValidity("0원은 기록할 수 없습니다.");
    const transfer = kind() === "transfer";
    if (transfer && amount < 0) total.setCustomValidity("이체 원금은 1원 이상 입력하세요.");
    const single = sides.every(side => side.querySelectorAll("select").length === 1);
    const left = choices.find(c => c.key === entry.elements.left.value);
    const right = choices.find(c => c.key === entry.elements.right.value);
    const allowCard = !transfer || (single && (left?.group === "voucher" || (!left && right?.group === "card")));
    for (const option of sides[1].querySelectorAll('option[value^="c"]')) {
      option.disabled = !allowCard;
      if (!allowCard && option.selected) option.parentElement.closest("select").value = "";
    }
    cost.hidden = costFields.disabled = !transfer || !single;
    const extra = amountOf(entry.elements.extra);
    const hasExtra = !cost.hidden && !!extra;
    extraCategory.required = hasExtra;
    const debit = total.value && total.validity.valid && entry.elements.extra.validity.valid ? won(amount + extra) : "";
    document.querySelector("#debit").textContent = debit ? "실제 출금·청구액 " + debit : "";
    const costTerms = [];
    if (hasExtra) {
      costTerms.push(selectedLabel(extraCategory) + " " + (extra > 0 ? "+" : "") + won(extra));
      if (debit) costTerms.push((right?.credit ? "청구 " : "출금 ") + debit);
    }
    costSummary.textContent = costTerms.join(" · ");
    const sums = sides.map(side => {
      const split = side.querySelectorAll(".part").length > 1;
      let sum = 0;
      for (const input of side.querySelectorAll(".part input")) {
        input.hidden = !split;
        input.required = split;
        if (!split) {
          input.value = total.value.replace(/^-/, "");
          input.setCustomValidity("");
        }
        sum += amountOf(input);
      }
      for (const remove of side.querySelectorAll(".remove")) remove.hidden = !split;
      return sum;
    });
    const pricedOnly = updateCards(amount > 0 || Boolean(repeat && !total.value), values);
    if (repeat) total.required = !single || hasExtra || pricedOnly;
    output.hidden = !entry.querySelector(".part input:not([hidden])");
    refundHint.hidden = !expense;
    const hint = amount < 0
      ? "환불액만큼 지출 합계가 줄어듭니다." + (output.hidden ? "" : " 분할 금액은 양수로 입력하세요.")
      : "환불은 금액 앞에 마이너스(-)를 붙여 입력하세요.";
    if (refundHint.textContent !== hint) refundHint.textContent = hint;
    const invalid = [...entry.querySelectorAll("input[data-won]")].find(input => input.willValidate && input.validity.customError);
    if (invalid) {
      output.classList.add("expense");
      output.textContent = invalid.validationMessage;
      save.disabled = false;
      return;
    }
    const diff = Math.abs(sums[0] - sums[1]);
    const mismatch = diff || Math.abs(sums[0] - Math.abs(amount));
    output.classList.toggle("expense", Boolean(mismatch));
    const names = labels[kind()];
    output.textContent = names[0] + " " + won(sums[0]) + " · " + names[1] + " " + won(sums[1])
      + " · 차액 " + won(diff) + (!diff && mismatch ? " (거래 금액과 " + won(mismatch) + " 차이)" : "");
    save.disabled = Boolean(mismatch);
  }

  function addPart(side, key, amount) {
    const index = sides.indexOf(side);
    const label = labels[kind()][index];
    const part = document.createElement("div");
    part.className = "part";
    const select = document.createElement("select");
    select.name = side.dataset.side;
    select.required = true;
    select.setAttribute("aria-label", label);
    select.add(new Option(label + " 선택", ""));
    const day = date?.value;
    const allowed = types[kind()][index];
    for (const group of allowed) {
      let category;
      for (const item of choices.filter(c => c.group === group)) {
        if (item.key !== key && retained?.includes(item.key)) continue;
        if (day && (!available(day, item.started, item.closed) || !available(day, item.bank_started, item.bank_closed))) continue;
        const heading = item.root ?? groups[group];
        if (category?.label !== heading) {
          category = document.createElement("optgroup");
          category.label = heading;
          select.append(category);
        }
        category.append(new Option(item.name, item.key, false, item.key === key));
      }
    }
    const input = total.cloneNode();
    input.removeAttribute("id");
    input.removeAttribute("aria-invalid");
    input.removeAttribute("aria-describedby");
    input.dataset.min = "1";
    input.inputMode = "numeric";
    input.name = select.name + "_amount";
    input.setAttribute("aria-label", label + " 분할 금액");
    input.value = amount;
    formatAmount(input);
    input.placeholder = "금액";
    const amountLabel = document.createElement("label");
    const title = document.createElement("span");
    title.className = "field-label";
    title.textContent = "분할 금액";
    amountLabel.append(title, input);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "remove";
    remove.textContent = "×";
    remove.setAttribute("aria-label", label + " 분할 삭제");
    remove.addEventListener("click", () => {
      part.remove();
      document.querySelector("#preview")?.remove();
      calculate();
      side.querySelector("select").focus();
    });
    part.append(select, amountLabel, remove);
    if (allowed.includes("expense") || allowed.includes("income")) setupWrappedSelect(select);
    side.append(part);
    return select;
  }

  function draw(values, terms) {
    if (terms) {
      for (const panel of panels.values()) panel.remove();
      panels.clear();
    }
    lastMemo = memo.value;
    total.inputMode = kind() === "transfer" ? "numeric" : "text";
    formatAmount(total);
    sides.forEach((side, index) => {
      const box = document.createElement("div");
      box.className = "bar";
      const name = document.createElement("span");
      name.textContent = labels[kind()][index];
      const add = document.createElement("button");
      add.type = "button";
      add.className = "plain";
      add.textContent = "+ 분할";
      add.setAttribute("aria-label", name.textContent + " 분할");
      add.addEventListener("click", () => {
        document.querySelector("#preview")?.remove();
        const select = addPart(side, "", "");
        calculate();
        select.focus();
      });
      box.append(name, add);
      side.replaceChildren(box);
      const parts = values?.[index];
      for (const [key, amount] of parts?.length ? parts : [["", ""]]) addPart(side, key, amount);
    });
    const transfer = kind() === "transfer";
    const accounts = transfer ? entry.querySelector("#sides") : sides[kind() === "income" ? 0 : 1];
    const keys = new Set([...accounts.querySelectorAll("option")].map(option => option.value));
    keys.delete("");
    accountHint.hidden = keys.size >= (transfer ? 2 : 1);
    accountHint.querySelector("span").textContent = transfer
      ? "이체하려면 서로 다른 계정이 두 개 필요합니다."
      : "이 거래에 사용할 수 있는 계정이 없습니다. 현금이나 입출금통장을 추가하세요.";
    calculate(terms);
  }
  for (const tab of entry.querySelectorAll("[name=kind]")) {
    tab.addEventListener("change", () => draw());
  }
  const dayEntries = document.querySelector("#day-entries");
  let dayRequest;
  async function refreshDayEntries() {
    dayRequest?.abort();
    const heading = dayEntries.querySelector("h2");
    dayEntries.querySelector(".table-wrap")?.remove();
    if (!date.validity.valid) {
      heading.textContent = "거래일을 확인하세요.";
      return;
    }
    dayRequest = new AbortController();
    const {signal} = dayRequest;
    heading.textContent = "거래 내역을 불러오는 중입니다.";
    try {
      const response = await fetch(dayEntries.dataset.url + "?date=" + date.value, {signal});
      if (!response.ok || response.redirected) throw new Error();
      const html = await response.text();
      if (signal.aborted) return;
      const result = new DOMParser().parseFromString(html, "text/html");
      heading.textContent = result.querySelector("h2").textContent;
      dayEntries.append(result.querySelector(".table-wrap"));
    } catch {
      if (!signal.aborted) heading.textContent = "거래 내역을 불러오지 못했습니다.";
    }
  }
  date?.addEventListener("input", () => {
    refreshDayEntries();
    if (!date.validity.valid) return;
    draw(sides.map(side => [...side.querySelectorAll(".part")].map(part => [
      part.querySelector("select").value, part.querySelector("input").value
    ])));
  });
  if (date) window.addEventListener("pageshow", () => {
    if (date.value !== date.defaultValue) refreshDayEntries();
  });
  function updateEntry(event) {
    if (event.target.name === "confirm_schedule") return;
    if (event.target === memo) {
      if (!date || event.isComposing || memo.value === lastMemo) return;
      lastMemo = memo.value;
      const amount = memoAmount(lastMemo);
      if (amount === null || total.value === wonFormat.format(amount)) return;
      total.value = String(amount);
      formatAmount(total);
    }
    document.querySelector("#preview")?.remove();
    calculate();
  }
  entry.addEventListener("input", updateEntry);
  memo.addEventListener("compositionend", updateEntry);
  entry.addEventListener("reset", () => {
    document.querySelector("#preview")?.remove();
    cost.open = false;
    requestAnimationFrame(() => {
      formatAmount(entry.elements.extra);
      draw(rows, card_terms);
      updateSelectLabel(extraCategory);
      if (date) refreshDayEntries();
    });
  });
  const load = document.querySelector("#load-templates");
  if (load) {
    const picker = document.querySelector("#template-picker");
    const status = picker.querySelector("[role=status]");
    const other = picker.querySelector("details");
    const currentList = document.querySelector("#current-templates");
    const otherList = document.querySelector("#other-templates");
    const warning = document.querySelector("#template-warning");
    const fields = entry.elements;
    let dirty = !!entry.querySelector(".errorlist, #preview");
    let request;

    function closePicker() {
      request?.abort();
      picker.hidden = true;
      load.setAttribute("aria-expanded", "false");
    }
    function applyTemplate(item) {
      if (item.kind !== kind()) return;
      if (dirty && !window.confirm("거래일을 유지하고 작성 중인 내용을 템플릿으로 바꿀까요?")) return;
      closePicker();
      entry.querySelectorAll("#preview, .errorlist").forEach(node => node.remove());
      for (const name of ["amount", "extra", "memo"]) {
        fields[name].value = item[name] ?? "";
        if (fields[name].hasAttribute("data-won")) formatAmount(fields[name]);
      }
      extraCategory.value = item.extra_category ?? "";
      updateSelectLabel(extraCategory);
      draw(item.rows, item.card_terms);
      cost.open = Boolean(costSummary.textContent);
      warning.textContent = item.warning;
      warning.hidden = !item.warning;
      dirty = true;
      const missing = entry.querySelector(".part select:invalid, #id_extra_category:enabled:invalid");
      (missing || total).focus();
    }
    function templateButton(item) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "line";
      const info = document.createElement("div");
      const title = document.createElement("b");
      title.textContent = item.title;
      const caption = document.createElement("small");
      caption.textContent = item.caption;
      const summary = document.createElement("small");
      const [left, right] = item.parts;
      const sides = item.kind === "expense" ? [left, right] : [right, left];
      sides.forEach((parts, side) => {
        if (side) summary.append(item.kind === "transfer" ? " → " : " · ");
        if (!parts.length) summary.append("다시 선택");
        parts.forEach(({label, issuer}, index) => {
          if (index) summary.append(", ");
          const part = document.createElement("span");
          part.textContent = label;
          if (issuer) part.dataset.issuer = part.title = issuer;
          summary.append(part);
        });
      });
      info.append(title, caption, summary);
      const price = document.createElement("strong");
      price.textContent = item.amount == null ? "금액 미지정" : won(item.amount);
      button.append(info, price);
      button.addEventListener("click", () => applyTemplate(item));
      return button;
    }
    async function refreshTemplates() {
      request?.abort();
      currentList.replaceChildren();
      otherList.replaceChildren();
      other.open = false;
      other.hidden = true;
      const label = entry.querySelector("[name=kind]:checked + span")?.textContent;
      if (!label) {
        status.textContent = "거래 유형을 선택하세요.";
        return;
      }
      if (!date.validity.valid) {
        status.textContent = "거래일을 확인하세요.";
        return;
      }
      request = new AbortController();
      const {signal} = request;
      status.textContent = "템플릿을 불러오는 중입니다.";
      try {
        const query = new URLSearchParams({date: date.value, kind: kind()});
        const response = await fetch(load.dataset.url + "?" + query, {signal});
        if (!response.ok) throw new Error();
        const {current, other: rest} = await response.json();
        if (signal.aborted) return;
        currentList.append(...current.map(templateButton));
        otherList.append(...rest.map(templateButton));
        other.hidden = !rest.length;
        status.textContent = current.length ? label + " · " + date.value + " · " + current.length + "개" :
          rest.length ? "선택한 거래일에 해당하는 " + label + " 템플릿이 없습니다." :
            "등록된 " + label + " 템플릿이 없습니다.";
      } catch {
        if (!signal.aborted) status.textContent = "목록을 불러오지 못했습니다. 다시 열어 주세요.";
      }
    }
    load.addEventListener("click", () => {
      if (!picker.hidden) return closePicker();
      picker.hidden = false;
      load.setAttribute("aria-expanded", "true");
      refreshTemplates();
    });
    entry.addEventListener("input", event => {
      if (event.target === date || event.target.name === "kind") {
        warning.hidden = true;
        if (!picker.hidden) refreshTemplates();
      } else {
        dirty = true;
      }
    });
    entry.addEventListener("click", event => {
      if (event.target.closest(".remove, [data-side] .plain")) dirty = true;
    });
    entry.addEventListener("reset", () => {
      closePicker();
      dirty = false;
      warning.hidden = true;
    });
  }
  draw(rows, card_terms);
  if (costSummary.textContent) cost.open = true;
}
