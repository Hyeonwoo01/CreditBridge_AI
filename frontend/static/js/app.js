// 화면 언어(<html lang>)와 서버가 넣어 준 번역 문구(base.html #i18n-js). 없으면 한국어 원문.
const LANG = document.documentElement.lang || "ko";
const I18N = (() => {
  try { return JSON.parse(document.getElementById("i18n-js").textContent); } catch { return {}; }
})();
const t = (key, fallback, params = {}) =>
  (I18N[key] || fallback).replace(/\{(\w+)\}/g, (_, name) => (name in params ? params[name] : `{${name}}`));

// UTC로 저장된 시각을 보는 사람의 현지 시각으로 표시한다.
function localizeTimes(root) {
  root.querySelectorAll("time[datetime]").forEach((el) => {
    const d = new Date(el.getAttribute("datetime"));
    if (isNaN(d)) return;
    const withTime = el.dataset.format !== "date";
    el.textContent = d.toLocaleString(LANG === "en" ? "en-US" : "ko-KR", withTime
      ? { year: "numeric", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }
      : { year: "numeric", month: "short", day: "numeric" });
  });
}
document.addEventListener("DOMContentLoaded", () => localizeTimes(document));

// 저장 뒤 화면이 아래쪽 카드(#degree 등)로 내려가면, 맨 위에 뜬 안내·오류 문구가 보이지 않는다.
// 문구를 그 카드 맨 위로 옮기고 다시 그 위치로 이동한다 (오류는 읽기 프로그램이 바로 읽도록 포커스).
document.addEventListener("DOMContentLoaded", () => {
  const flashes = [...document.querySelectorAll("[data-flash]")];
  const id = decodeURIComponent(location.hash.slice(1));
  const target = id && document.getElementById(id);
  if (!flashes.length || !target) return;
  const inline = ["TR", "TD", "TBODY", "THEAD", "TABLE", "UL", "OL"].includes(target.tagName);
  flashes.reverse().forEach((f) => (inline ? target.before(f) : target.prepend(f)));
  const first = flashes[flashes.length - 1];
  first.scrollIntoView({ block: "center" });
  if (first.getAttribute("role") === "alert") first.focus({ preventScroll: true });
});
document.addEventListener("htmx:afterSwap", (e) => localizeTimes(e.target));

// 기다리던 분석이 끝나면 서버가 화면을 새로 부르라고 답한다(HX-Refresh). 새로고침하면 적던 글과 고른 파일이 사라지고,
// 올리는 중이면 끊긴다. 저장하지 않은 입력이 있으면 이번 답은 넘기고 안내 문구만 바꾼 뒤, 4초 뒤에 다시 묻는다.
// 검색·계산 조건(GET 폼)은 저장할 내용이 아니라 세지 않는다.
const isUnsaved = (el) => {
  if (el.type === "file") return el.files.length > 0;
  if (el.type === "checkbox" || el.type === "radio") return el.checked !== el.defaultChecked;
  if (el.tagName === "SELECT") {
    const first = [...el.options].findIndex((o) => o.defaultSelected);
    return el.selectedIndex !== Math.max(first, 0);
  }
  return el.value !== el.defaultValue;
};
document.addEventListener("htmx:beforeOnLoad", (e) => {
  if (!e.detail.xhr.getResponseHeader("HX-Refresh")) return;
  if (![...document.querySelectorAll("form[method=post] :is(input, select, textarea)")].some(isUnsaved)) return;
  e.preventDefault();
  if (e.detail.elt.matches("[data-waiting]")) {
    e.detail.elt.textContent = t("refresh_held",
      "새 결과가 나왔어요. 적거나 고른 내용이 사라지지 않게 새로고침을 미뤘어요. 저장하거나 직접 새로고침하면 보여요.");
  }
});

// 근거 구절을 누르면 접혀 있는 원문을 펼치고 해당 위치로 이동한다 (FR-25).
document.addEventListener("click", (e) => {
  const link = e.target.closest("a[data-jump]");
  if (!link) return;
  const panel = document.getElementById(link.dataset.jump);
  const anchor = document.getElementById(link.getAttribute("href").slice(1));
  if (!panel || !anchor) return;
  e.preventDefault();
  panel.open = true;
  document.querySelectorAll(".source-text mark.is-target").forEach((m) => m.classList.remove("is-target"));
  const mark = anchor.closest("mark") || anchor.nextElementSibling;
  if (mark && mark.tagName === "MARK") mark.classList.add("is-target");
  anchor.scrollIntoView({ behavior: "smooth", block: "center" });
  history.replaceState(null, "", link.getAttribute("href"));
});

// 표에서 행을 고르면 일괄 처리 바를 띄우고 선택 수를 보여준다.
document.querySelectorAll("[data-select-form]").forEach((form) => {
  const boxes = () => [...form.querySelectorAll('input[name="evaluation_ids"]:not(:disabled)')];
  const bar = form.querySelector("[data-select-bar]");
  const count = form.querySelector("[data-select-count]");
  const all = form.querySelector("[data-select-all]");
  const update = () => {
    const n = boxes().filter((b) => b.checked).length;
    if (count) count.textContent = n;
    if (bar) bar.hidden = n === 0;
    if (all) all.checked = n > 0 && n === boxes().length;
  };
  form.addEventListener("change", (e) => {
    if (e.target === all) boxes().forEach((b) => { b.checked = all.checked; });
    update();
  });
  update();
});

// 판정 확정 전에 사유 선택 창을 연다: 반려, AI 추천과 다른 수정, 과거 판정과 다른 결과일 때 (FR-09, FR-11).
document.querySelectorAll("[data-decision-form]").forEach((form) => {
  const dialog = form.querySelector("#reason-dialog");
  if (!dialog || typeof dialog.showModal !== "function") return;
  const past = JSON.parse(form.dataset.past || "[]");
  const value = (name) => (form.querySelector(`[name="${name}"]:checked`) || form.elements[name] || {}).value || "";
  const plan = () => {
    const action = value("action");
    const ai = form.dataset.ai;
    let final = ai;
    if (action === "reject") final = "none";
    else if (action === "modify") final = form.elements.result.value || ai;
    const target = form.elements.target_course_id.value;
    const differs = final !== ai || (final === "direct" && target !== form.dataset.candidate);
    const conflicts = past.filter((r) => r !== final).length;
    return { action, reasons: action === "reject" || (action === "modify" && differs), conflicts };
  };
  const open = (p) => {
    const title = p.action === "reject" ? t("reject_title", "학점 불인정 사유 선택 및 소명")
      : p.reasons ? t("modify_title", "판정 변경 사유 선택 및 소명") : t("conflict_title", "과거 판정과 다른 결과 확인");
    dialog.querySelector("[data-reason-title]").textContent = title;
    dialog.querySelector("[data-reason-submit]").textContent =
      p.action === "reject" ? t("reject_submit", "불인정 사유 저장 및 판정 확정")
        : p.reasons ? t("modify_submit", "사유 저장 및 판정 확정") : t("conflict_submit", "확인하고 판정 확정");
    dialog.querySelectorAll("[data-reasons]").forEach((el) => { el.hidden = !p.reasons; });
    const warn = dialog.querySelector("[data-conflict-warning]");
    if (p.conflicts) {
      warn.hidden = false;
      dialog.querySelector("[data-conflict-text]").textContent =
        t("conflict_text", "같은 강의계획서로 내린 과거 판정 {n}건과 결과가 달라요. 이력을 확인한 뒤 확정해 주세요.", { n: p.conflicts });
    }
    if (!dialog.open) dialog.showModal();
  };
  form.addEventListener("submit", (e) => {
    if (e.submitter && dialog.contains(e.submitter)) return;
    const p = plan();
    if (p.reasons || p.conflicts) {
      e.preventDefault();
      open(p);
    }
  });
  dialog.querySelectorAll("[data-dialog-close]").forEach((el) => el.addEventListener("click", () => dialog.close()));
  const memo = dialog.querySelector("[data-memo]");
  const count = dialog.querySelector("[data-memo-count]");
  if (memo && count) memo.addEventListener("input", () => { count.textContent = memo.value.length; });
  if (dialog.hasAttribute("data-autoopen")) open(plan());
});

// 글자 수 표시: textarea[data-count]가 가리키는 요소에 "현재 / 최대"를 보여준다.
document.querySelectorAll("textarea[data-count]").forEach((el) => {
  const out = document.getElementById(el.dataset.count);
  if (!out) return;
  const update = () => { out.textContent = `${el.value.length} / ${el.maxLength}`; };
  el.addEventListener("input", update);
  update();
});

// 여러 파일 선택 칸의 개수 제한: 넘치면 제출 전에 알려 준다 (서버도 다시 검사한다).
document.querySelectorAll("input[type=file][data-max-files]").forEach((el) => {
  el.addEventListener("change", () => {
    const max = Number(el.dataset.maxFiles);
    el.setCustomValidity(el.files.length > max ? t("max_files", "파일은 {n}개까지 올릴 수 있어요.", { n: max }) : "");
    el.reportValidity();
  });
});

// 되돌릴 수 없는 처리 전 확인: 폼이나 버튼의 data-confirm 문구(화면 언어로 들어 있음)를 띄운다.
document.addEventListener("submit", (e) => {
  const form = e.target;
  const button = e.submitter && e.submitter.closest("[data-confirm]");
  const message = (button && button.dataset.confirm) || (form.dataset && form.dataset.confirm);
  if (message && !window.confirm(message)) e.preventDefault();
});

// 웹 푸시 구독 (FR-20, 알림 화면의 "이 기기에서 푸시 알림 받기"). 서버에 VAPID 키가 있을 때만 카드가 있다.
(() => {
  const card = document.getElementById("push-card");
  if (!card) return;
  const on = card.querySelector('[data-push-action="on"]');
  const off = card.querySelector('[data-push-action="off"]');
  const show = (state, subscribed = false) => {
    card.querySelectorAll("[data-push-state]").forEach((el) => { el.hidden = el.dataset.pushState !== state; });
    on.hidden = state === "unsupported" || state === "denied" || subscribed;
    off.hidden = !subscribed;
  };
  if (!("serviceWorker" in navigator) || !("PushManager" in window) || !window.isSecureContext) {
    show("unsupported");
    return;
  }
  const keyBytes = (b64) => {
    const raw = atob((b64 + "=".repeat((4 - (b64.length % 4)) % 4)).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from(raw, (c) => c.charCodeAt(0));
  };
  const send = (url, body) => fetch(url, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": card.dataset.csrf },
    body: JSON.stringify(body),
  }).then((r) => { if (!r.ok) throw new Error(String(r.status)); });
  const registration = () => navigator.serviceWorker.register("/sw.js");
  const refresh = async () => {
    if (Notification.permission === "denied") return show("denied");
    const sub = await (await registration()).pushManager.getSubscription();
    show(sub ? "on" : "off", Boolean(sub));
  };
  on.addEventListener("click", async () => {
    try {
      if ((await Notification.requestPermission()) !== "granted") return refresh();
      const reg = await registration();
      const old = await reg.pushManager.getSubscription();
      if (old) await old.unsubscribe(); // 서버 키가 바뀌었을 수 있어 새로 받는다
      const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(card.dataset.pushKey) });
      await send("/notifications/push/subscribe", sub.toJSON());
      location.reload();
    } catch {
      show("error");
    }
  });
  off.addEventListener("click", async () => {
    try {
      const sub = await (await registration()).pushManager.getSubscription();
      if (sub) {
        await send("/notifications/push/unsubscribe", { endpoint: sub.endpoint });
        await sub.unsubscribe();
      }
      location.reload();
    } catch {
      show("error", true);
    }
  });
  refresh().catch(() => show("error"));
})();
