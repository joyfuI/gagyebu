"use strict";

const orderForm = document.querySelector("#order-form");
const startOrder = document.querySelector("#order-start");
const orderActions = document.querySelector("#order-actions");
const saveOrder = orderActions.querySelector(".primary");
const orderStatus = orderForm.querySelector("[role=status]");
const originalOrder = new Map([...orderForm.querySelectorAll("ol")].map(list => [list, [...list.children]]));
let drag = null;

function updateOrder(item) {
  let changed = false;
  for (const [list, original] of originalOrder) {
    if (original.some((row, i) => row !== list.children[i])) changed = true;
    if (item && item.parentElement !== list) continue;
    for (const button of list.querySelectorAll(":scope > li > .order-row > [data-move]")) {
      const row = button.closest("li");
      button.disabled = !(button.dataset.move === "1" ? row.nextElementSibling : row.previousElementSibling);
    }
  }
  saveOrder.disabled = !changed;
  if (item) {
    const rows = [...item.parentElement.children];
    orderStatus.textContent = item.querySelector("strong").textContent
      + " " + rows.length + "개 중 " + (rows.indexOf(item) + 1) + "번째";
  }
}

function editOrder(editing) {
  if (drag) finishDrag(true);
  document.querySelector("#manage-actions").hidden = document.querySelector("#manage-list").hidden = editing;
  orderForm.hidden = orderActions.hidden = !editing;
  if (editing) {
    updateOrder();
    orderForm.querySelector("button:enabled").focus();
  } else {
    for (const [list, rows] of originalOrder) list.replaceChildren(...rows);
    for (const toggle of orderForm.querySelectorAll("[aria-expanded=true]")) toggleChildren(toggle);
    orderStatus.textContent = "";
    startOrder.focus();
  }
}

function toggleChildren(button) {
  const children = document.getElementById(button.getAttribute("aria-controls"));
  children.hidden = !children.hidden;
  button.setAttribute("aria-expanded", String(!children.hidden));
}

function moveOrder(button, direction) {
  const item = button.closest("li");
  const neighbor = direction === 1 ? item.nextElementSibling : item.previousElementSibling;
  if (!neighbor) return;
  if (direction === 1) neighbor.after(item);
  else neighbor.before(item);
  updateOrder(item);
  const target = button.disabled ? item.querySelector("[data-move]:enabled") : button;
  target.focus({preventScroll: true});
  target.scrollIntoView({block: "nearest"});
}

startOrder.hidden = false;
startOrder.addEventListener("click", () => editOrder(true));
document.querySelector("#order-cancel").addEventListener("click", () => editOrder(false));
document.querySelector("#order-alphabetical")?.addEventListener("click", () => {
  if (drag) return;
  const list = orderForm.querySelector(".order-list");
  const collator = new Intl.Collator("ko");
  const title = row => row.querySelector("strong").textContent;
  const rows = [...list.children].sort((a, b) => collator.compare(title(a), title(b)));
  list.replaceChildren(...rows);
  updateOrder();
  orderStatus.textContent = saveOrder.disabled ? "저장된 순서가 이미 가나다순입니다." :
    "템플릿을 가나다순으로 정렬했습니다. 순서 저장을 눌러 적용하세요.";
});
orderForm.addEventListener("click", event => {
  const button = event.target.closest("button");
  if (!button || drag) return;
  if (button.hasAttribute("aria-expanded")) toggleChildren(button);
  else moveOrder(button, Number(button.dataset.move));
});
// 메뉴의 Escape 처리보다 먼저 확인해 메뉴와 정렬 모드가 함께 닫히지 않게 한다.
document.addEventListener("keydown", event => {
  if (orderForm.hidden || document.body.classList.contains("menu-open")) return;
  if (event.key === "Escape") {
    if (drag) finishDrag(true);
    else editOrder(false);
  } else if (!drag && event.target.matches("[data-move]") && ["ArrowUp", "ArrowDown"].includes(event.key)) {
    event.preventDefault();
    moveOrder(event.target, event.key === "ArrowDown" ? 1 : -1);
  }
}, {capture: true});

// 포인터를 움직이는 행 대신 고정된 폼에서 잡아 두면 DOM 순서가 바뀌어도 드래그가 이어진다.
orderForm.addEventListener("pointerdown", event => {
  const grip = event.target.closest(".grip");
  if (!grip || drag || !event.isPrimary || event.button !== 0) return;
  event.preventDefault();
  const item = grip.closest("li");
  orderForm.setPointerCapture(event.pointerId);
  drag = {item, next: item.nextElementSibling, id: event.pointerId, y: event.clientY,
          offset: event.clientY - item.getBoundingClientRect().top};
  item.classList.add("dragging");
});

function drawDrag() {
  const {item, y, offset} = drag;
  const list = item.parentElement;
  const bounds = list.getBoundingClientRect();
  const top = orderActions.parentElement.getBoundingClientRect().bottom;
  let scroll = 0;
  if (y < top + 48 && bounds.top < top) scroll = -12;
  if (y > innerHeight - 48 && bounds.bottom > innerHeight) scroll = 12;
  if (scroll) window.scrollBy(0, scroll);

  // 포인터가 아니라 끄는 행의 위·아래 가장자리가 이웃 행의 중앙을 넘을 때 자리를 바꾼다.
  let edge = y - offset;
  const before = [...list.children].find(row => {
    if (row === item) {
      edge += item.offsetHeight;
      return false;
    }
    const rect = row.getBoundingClientRect();
    return edge < rect.top + rect.height / 2;
  }) || null;
  if (item.nextElementSibling !== before) list.insertBefore(item, before);
  item.style.transform = "";
  const rect = item.getBoundingClientRect();
  const area = list.getBoundingClientRect();
  const position = Math.max(area.top, Math.min(y - offset, area.bottom - rect.height));
  item.style.transform = "translateY(" + (position - rect.top) + "px)";
  drag.frame = scroll ? requestAnimationFrame(drawDrag) : null;
}

function finishDrag(cancel) {
  const {item, next, id, frame} = drag;
  drag = null;
  cancelAnimationFrame(frame);
  if (orderForm.hasPointerCapture(id)) orderForm.releasePointerCapture(id);
  item.style.transform = "";
  item.classList.remove("dragging");
  if (cancel) item.parentElement.insertBefore(item, next);
  else updateOrder(item);
}

orderForm.addEventListener("pointermove", event => {
  if (event.pointerId !== drag?.id) return;
  drag.y = event.clientY;
  if (!drag.frame) drag.frame = requestAnimationFrame(drawDrag);
});
orderForm.addEventListener("pointerup", event => {
  if (event.pointerId !== drag?.id) return;
  cancelAnimationFrame(drag.frame);
  drag.y = event.clientY;
  drawDrag();
  finishDrag(false);
});
orderForm.addEventListener("lostpointercapture", event => {
  if (event.pointerId === drag?.id) finishDrag(true);
});
