import { badge, clock, html, icon, request, send } from "./ui.js";

const api = "/api/v1/config/codex/account";
const key = "symphony.codex.deviceLogin";
const verificationUrl = "https://auth.openai.com/codex/device";
const read = async signal => (await request(api, { signal })).data;
const pending = state => ["starting", "pending"].includes(state.loginState);
const provider = state => ({ chatgpt: "ChatGPT", apiKey: "OpenAI API key", configured: "Instance configuration",
  unconfigured: "Awaiting sign-in" })[state.source];

export async function mountCodexAccount(card) {
  try {
    const state = await read();
    if (!card.isConnected) return;
    const detail = state.account ? [state.account.email, state.account.plan === "unknown" ? null : state.account.plan].filter(Boolean).join(" · ") :
      state.source === "unconfigured" ? "Connect a ChatGPT account to start dispatching issues." :
      "Use your ChatGPT subscription for new Codex sessions on this instance.";
    card.innerHTML = `<div class="account-summary"><div><h3>Codex account</h3>${badge(provider(state), state.account || state.apiKey ? "green" : "")}</div>
      <p>${html(detail || "Subscription connected")}</p></div>
      <button class="button" type="button">${icon("plug")} ${state.account ? "Manage account" : pending(state) ? "View sign-in" : "Connect ChatGPT"}</button>`;
    card.querySelector("button").onclick = () => openAccount(card);
  } catch (error) {
    if (!card.isConnected) return;
    card.innerHTML = '<div class="account-summary"><h3>Codex account</h3><p role="status"></p></div><button class="button">Retry</button>';
    card.querySelector("p").textContent = error.message;
    card.querySelector("button").onclick = () => mountCodexAccount(card);
  }
}

function openAccount(card) {
  const dialog = document.createElement("dialog");
  dialog.className = "mcp-dialog account-dialog";
  dialog.setAttribute("aria-labelledby", "account-title");
  dialog.innerHTML = `<form><h2 id="account-title">Codex account</h2>
    <div data-body></div><p class="mcp-status" role="status" aria-live="polite"></p>
    <div class="editor-actions"><button class="button" data-action="close" type="button">Close</button>
    <span data-actions></span></div></form>`;
  const body = dialog.querySelector("[data-body]"), actions = dialog.querySelector("[data-actions]");
  const feedback = dialog.querySelector("[role=status]"), abort = new AbortController();
  let state, challenge, timer, busy = false, confirmDisconnect = false, flow = sessionStorage.getItem(key);
  const button = (id, label, primary = false) => `<button type="button" class="button${primary ? " primary" : ""}" data-action="${id}">${label}</button>`;
  function forget() { flow = challenge = null; sessionStorage.removeItem(key); }
  function render() {
    if (state.account) {
      const account = state.account;
      body.innerHTML = `<p>New Codex sessions use this ChatGPT subscription.</p>
        <dl class="facts"><div><dt>Account</dt><dd>${html(account.email || "Connected ChatGPT account")}</dd></div>
        <div><dt>Plan</dt><dd>${html(account.plan)}</dd></div></dl>`;
      if (!state.credentialPresent) body.insertAdjacentHTML("beforeend", '<p class="notice error">This sign-in needs to be renewed. Disconnect the account, then sign in again.</p>');
      if (confirmDisconnect) {
        body.insertAdjacentHTML("beforeend", `<p class="notice">${state.marketplace ? state.apiKey ? "New sessions will use the instance’s OpenAI API key." :
          "Issue dispatch will wait until a ChatGPT account is connected." : "New sessions will use the instance’s previous Codex configuration."} Active sessions using this subscription may need to sign in again.</p>`);
        actions.innerHTML = button("keep", "Keep connected") + button("disconnect", "Disconnect", true);
      } else actions.innerHTML = button("confirm", "Disconnect account");
    } else if (pending(state) && challenge) {
      body.innerHTML = `<p>Open OpenAI’s device sign-in page and enter this code for the ChatGPT account you want Symphony to use.</p>
        <div class="device-code"><div><small>One-time code</small><strong>${html(challenge.userCode)}</strong></div>
        ${button("copy", "Copy code")}</div><p>Waiting for OpenAI. This code expires at ${html(clock(challenge.expiresAt))}.</p>
        <a class="button primary" href="${verificationUrl}" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">Open OpenAI sign-in ↗</a>`;
      actions.innerHTML = button("cancel", "Cancel sign-in");
    } else if (pending(state)) {
      body.innerHTML = "<p>A sign-in is in progress. Finish it in the tab that requested the code.</p>";
      actions.innerHTML = "";
    } else {
      body.innerHTML = `<p>Connect your ChatGPT account to run this instance’s Codex workers against your subscription limits.</p>
        <p>Sign in on OpenAI’s website with a one-time code. If device sign-in is disabled, enable it in your ChatGPT security settings.</p>`;
      actions.innerHTML = button("start", "Get sign-in code", true);
    }
  }

  function schedule() {
    clearTimeout(timer);
    if (dialog.open && pending(state)) timer = setTimeout(() => update(), 2500);
  }
  async function update() {
    if (busy || !dialog.open) return;
    busy = true;
    try {
      const previous = state;
      state = await read(abort.signal);
      if (!dialog.open) return;
      if (flow && pending(state) && !challenge) {
        try { challenge = await send(api + "/login", "POST", { id: flow }, abort.signal); }
        catch { forget(); state = await read(abort.signal); }
      }
      if (!pending(state)) forget();
      if (!previous || previous.source !== state.source || previous.loginState !== state.loginState) {
        render();
        feedback.textContent = state.loginState === "failed" ? "OpenAI could not complete sign-in. Request a new code and try again." :
          state.loginState === "expired" ? "The code expired. Request a new code to continue." :
          previous && state.account ? "ChatGPT connected." : "";
      }
      schedule();
    } catch (error) {
      if (dialog.open) { feedback.textContent = error.message; actions.innerHTML = button("retry", "Retry"); }
    } finally { busy = false; }
  }

  dialog.addEventListener("click", async event => {
    const action = event.target.closest("[data-action]")?.dataset.action;
    if (!action) return;
    if (action === "close") { dialog.close(); return; }
    if (action === "retry") { state = null; await update(); return; }
    if (!state || busy) return;
    if (action === "confirm" || action === "keep") { confirmDisconnect = action === "confirm"; render(); return; }
    if (action === "copy") {
      try { await navigator.clipboard.writeText(challenge.userCode); feedback.textContent = "Code copied."; }
      catch { feedback.textContent = "Select the code and copy it manually."; }
      return;
    }
    busy = true;
    clearTimeout(timer);
    actions.querySelectorAll("button").forEach(b => { b.disabled = true; });
    try {
      if (action === "start") {
        flow = crypto.randomUUID(); sessionStorage.setItem(key, flow);
        feedback.textContent = "Requesting a code from OpenAI…";
        challenge = await send(api + "/login", "POST", { id: flow }, abort.signal);
      }
      if (action === "cancel") { await send(api + "/cancel", "POST", { id: flow }, abort.signal); forget(); }
      if (action === "disconnect") { await send(api + "/disconnect", "POST", { id: state.account.id }, abort.signal); confirmDisconnect = false; }
      state = await read(abort.signal);
      if (!dialog.open) return;
      render();
      feedback.textContent = action === "disconnect" ? "ChatGPT disconnected." : action === "cancel" ? "Sign-in cancelled." : "";
      schedule();
    } catch (error) {
      if (dialog.open) { feedback.textContent = error.message; actions.innerHTML = button("retry", "Refresh account"); }
    } finally { busy = false; }
  });
  const close = () => dialog.close();
  window.addEventListener("hashchange", close);
  dialog.addEventListener("close", () => {
    clearTimeout(timer); abort.abort();
    window.removeEventListener("hashchange", close);
    dialog.remove();
    if (card.isConnected) void mountCodexAccount(card);
  }, { once: true });
  document.body.append(dialog); dialog.showModal();
  feedback.textContent = "Reading account…";
  void update();
}
