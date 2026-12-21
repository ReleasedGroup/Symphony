import { send } from "./ui.js";

const endpoint = "/api/v1/config/codex/model-options";
const catalogRefreshMs = 5 * 60 * 1000;
const levelName = value => value === "xhigh" ? "Extra high" : value.charAt(0).toUpperCase() + value.slice(1);

function showUnavailableValue(select, value, label) {
  if (value && ![...select.options].some(option => option.value === value)) {
    const unavailable = new Option(value + " (" + label + ", unavailable)", value);
    unavailable.disabled = true;
    select.add(unavailable);
  }
  select.value = value ?? "";
}

export function chooseCodexModel(text) {
  const dialog = document.createElement("dialog");
  dialog.className = "mcp-dialog model-dialog";
  dialog.setAttribute("aria-labelledby", "model-title");
  dialog.innerHTML = `<form><h2 id="model-title">Model and reasoning</h2>
    <p>Choose the defaults for new Codex sessions.</p>
    <fieldset class="mcp-fields" aria-label="Model settings" disabled>
      <label for="codex-model">OpenAI model</label><select id="codex-model" name="model"></select>
      <label for="codex-reasoning">Reasoning level</label><select id="codex-reasoning" name="effort" aria-describedby="reasoning-hint"></select>
      <small id="reasoning-hint"></small>
    </fieldset>
    <div class="mcp-status" role="status"></div>
    <div class="editor-actions"><button class="button" type="button" data-cancel>Cancel</button>
      <button class="button" type="button" data-refresh>Refresh models</button>
      <button class="button primary" type="submit" disabled>Apply to draft</button></div></form>`;
  const form = dialog.querySelector("form"), fields = form.querySelector("fieldset");
  const model = form.elements.model, effort = form.elements.effort, hint = dialog.querySelector("#reasoning-hint");
  const status = dialog.querySelector("[role=status]"), apply = form.querySelector("[type=submit]");
  const refresh = form.querySelector("[data-refresh]"), abort = new AbortController();
  let models, current, updated, busy = false, refreshTimer;
  const selectedModel = () => model.value ? models.find(option => option.model === model.value) : models.find(option => option.isDefault);

  function renderEffort(value, preserve = false, label = "currently configured") {
    const selected = selectedModel(), fallback = selected?.defaultReasoningEffort;
    effort.replaceChildren(new Option(fallback ? "Model default (" + levelName(fallback) + ")" : "Model default", ""));
    for (const option of selected?.reasoningEfforts ?? []) effort.add(new Option(levelName(option.effort), option.effort));
    if (preserve) showUnavailableValue(effort, value, label);
    else if ([...effort.options].some(option => option.value === value)) effort.value = value;
    effort.disabled = effort.options.length === 1;
    update();
  }
  function update() {
    const selected = selectedModel(), preferred = effort.value || selected?.defaultReasoningEffort;
    hint.textContent = selected?.reasoningEfforts.find(option => option.effort === preferred)?.description ?? "";
    const unavailable = model.selectedOptions[0]?.disabled || effort.selectedOptions[0]?.disabled;
    apply.disabled = fields.disabled || !!unavailable || ((model.value || null) === current.model && (effort.value || null) === current.reasoningEffort);
    status.textContent = unavailable ? "Choose an available model and reasoning level." : "";
  }
  function scheduleRefresh() {
    window.clearTimeout(refreshTimer);
    if (dialog.open) refreshTimer = window.setTimeout(() => {
      if (document.visibilityState === "visible") void load();
      else scheduleRefresh();
    }, catalogRefreshMs);
  }
  async function load() {
    if (busy || !dialog.open) return;
    busy = true;
    window.clearTimeout(refreshTimer);
    const pending = current && { model: model.value, effort: effort.value };
    fields.disabled = apply.disabled = refresh.disabled = true;
    status.textContent = "Loading models from Codex…";
    try {
      ({ models, current } = await send(endpoint, "POST", { text }, abort.signal));
      if (!dialog.open) return;
      const fallback = models.find(option => option.isDefault);
      model.replaceChildren(new Option(fallback ? "Codex default (" + fallback.displayName + ")" : "Codex default", ""));
      for (const option of models) model.add(new Option(option.displayName, option.model));
      const selected = pending ?? current;
      showUnavailableValue(model, selected.model,
        selected.model === current.model ? "currently configured" : "previous selection");
      fields.disabled = false;
      renderEffort(selected.effort ?? selected.reasoningEffort, true, pending ? "previous selection" : "currently configured");
    } catch (error) {
      if (dialog.open) status.textContent = error.message;
    } finally {
      busy = false;
      refresh.disabled = false;
      scheduleRefresh();
    }
  }
  model.addEventListener("change", () => renderEffort(effort.value, false));
  effort.addEventListener("change", update);
  refresh.onclick = load;
  form.onsubmit = async event => {
    event.preventDefault();
    if (busy || apply.disabled) return;
    busy = true;
    window.clearTimeout(refreshTimer);
    fields.disabled = apply.disabled = refresh.disabled = true;
    status.textContent = "Updating draft…";
    try {
      const selection = { model: model.value || null, reasoningEffort: effort.value || null };
      const result = await send(endpoint, "POST", { text, selection }, abort.signal);
      if (dialog.open) { updated = result.text; dialog.close(); }
    } catch (error) {
      if (dialog.open) status.textContent = error.message;
      // A model may have disappeared since it was displayed. Require a refreshed list
      // before applying, rather than leaving an invalid selection enabled.
    } finally {
      busy = false;
      refresh.disabled = false;
      scheduleRefresh();
    }
  };
  const close = () => dialog.close();
  form.querySelector("[data-cancel]").onclick = close;
  window.addEventListener("hashchange", close);
  const closed = new Promise(resolve => dialog.addEventListener("close", () => {
    abort.abort();
    window.clearTimeout(refreshTimer);
    window.removeEventListener("hashchange", close);
    dialog.remove(); resolve(updated);
  }, { once: true }));
  document.body.append(dialog);
  dialog.showModal();
  void load();
  return closed;
}
