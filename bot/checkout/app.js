"use strict";
const $ = id => document.getElementById(id);
let catalog = [], timer, busy = false;
function screen(name) {
  clearTimeout(timer);
  for (const id of ["login","checkout","result"]) $(id).hidden = id !== name;
  $("logout").hidden = name === "login";
}
function plans() {
  const product = catalog.find(p => p.id === $("target").value);
  $("expiry").textContent = product.expiry || "";
  $("options").replaceChildren();
  product.plans.forEach((v, i) => {
    const row = document.createElement("label"), pick = document.createElement("input"),
          label = document.createElement("span"), detail = document.createElement("small"),
          cost = document.createElement("b");
    row.className = "plan";
    pick.type = "radio";
    pick.name = "term";
    pick.value = v.months;
    pick.checked = i === 0;
    label.textContent = v.label;
    detail.textContent = v.days + " дн." + (v.saving > 0 ? " · Выгода " + v.saving + " ₽" : "");
    cost.textContent = v.price + " ₽";
    label.append(detail);
    row.append(pick,label,cost);
    $("options").append(row);
    const total = () => $("buy").textContent = "Оплатить " + v.price + " ₽";
    pick.onchange = total;
    if (!i) total();
  });
}
function display(data) {
  $("demo").hidden = !data.demo;
  if (data.products) {
    catalog = data.products;
    $("target").replaceChildren(...catalog.map(p => new Option(p.name,p.id)));
    $("order").reset();
    screen("checkout");
    if (catalog.length) plans();
    else $("error").textContent = "Нет доступных подписок. Обратитесь в поддержку.";
    $("order").hidden = !catalog.length;
  } else if (data.status) {
    screen("result");
    const waiting = ["pending","creating"].includes(data.status);
    $("heading").textContent = {pending:"Ожидаем оплату", creating:"Готовим счёт", done:"Подписка активна", failed:"Платёж не завершён", review:"Нужна проверка"}[data.status];
    $("summary").textContent = data.summary;
    $("open").hidden = !data.url;
    if (data.url) $("open").href = data.url;
    else $("open").removeAttribute("href");
    $("verify").hidden = !waiting;
    $("back").hidden = waiting || data.status === "review";
    if (waiting) timer = setTimeout(() => request("status"),6000);
  } else screen("login");
}
async function request(action, payload = {}) {
  if (busy) return;
  busy = true;
  $("error").textContent = "";
  $("buy").disabled = true;
  try {
    const res = await fetch("/pay/" + action, {
      method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload)
    });
    if (res.status === 401) screen("login");
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Не удалось выполнить запрос.");
    display(data);
    if (action === "create" && data.url) location.assign(data.url);
  } catch (e) {
    $("error").textContent = e instanceof SyntaxError || e instanceof TypeError ?
      "Нет связи с кабинетом. Обновите страницу для проверки заказа." : e.message;
  } finally {
    busy = false;
    $("buy").disabled = false;
  }
}
$("target").onchange = plans;
$("signin").onsubmit = e => {
  e.preventDefault();
  request("login",{code:$("code").value.trim()});
  $("code").value = "";
};
$("order").onsubmit = e => {
  e.preventDefault();
  const product = catalog.find(p => p.id === $("target").value);
  const plan = product.plans.find(p => p.months === Number($("order").elements.term.value));
  request("create",{id:product.id,months:plan.months,price:plan.price,days:plan.days,email:$("email").value.trim(),consent:true});
};
$("verify").onclick = () => request("status");
$("back").onclick = () => request("catalog");
$("logout").onclick = () => request("logout");
window.addEventListener("pageshow", () => request("status"));
