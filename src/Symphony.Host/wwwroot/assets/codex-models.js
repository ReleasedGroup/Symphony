import { send } from "./ui.js";

const endpoint = "/api/v1/config/codex/model-options";
const levelName = value => value === "xhigh" ? "Extra high" : value.charAt(0).toUpperCase() + value.slice(1);

function showConfiguredValue(select, value) {
  if (value && ![...select.options].some(option => option.value === value)) {
    const unavailable = new Option(value + " (currently configured, unavailable)", value);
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
      <button class="button" type="button" data-retry hidden>Retry</button>
      <button class="button primary" type="submit" disabled>Apply to draft</button></div></form>`;
  const form = dialog.querySelector("form"), fields = form.querySelector("fieldset");
  const model = form.elements.model, effort = form.elements.effort, hint = dialog.querySelector("#reasoning-hint");
  const status = dialog.querySelector("[role=status]"), apply = form.querySelector("[type=submit]");
  const retry = form.querySelector("[data-retry]"), abort = new AbortController();
  let models, current, updated;
  const selectedModel = () => model.value ? models.find(option => option.model === model.value) : models.find(option => option.isDefault);

  function renderEffort(value, showCurrent) {
    const selected = selectedModel(), fallback = selected?.defaultReasoningEffort;
    effort.replaceChildren(new Option(fallback ? "Model default (" + levelName(fallback) + ")" : "Model default", ""));
    for (const option of selected?.reasoningEfforts ?? []) effort.add(new Option(levelName(option.effort), option.effort));
    if (showCurrent) showConfiguredValue(effort, value);
    else if ([...effort.options].some(option => option.value === value)) effort.value = value;
    effort.disabled = effort.options.length === 1;
    update();
  }
  function update() {
    const selected = selectedModel(), preferred = effort.value || selected?.defaultReasoningEffort;
    hint.textContent = selected?.reasoningEfforts.find(option => option.effort === preferred)?.description ?? "";
    const unavailable = model.selectedOptions[0]?.disabled || effort.selectedOptions[0]?.disabled;
    apply.disabled = !!unavailable || ((model.value || null) === current.model && (effort.value || null) === current.reasoningEffort);
    status.textContent = unavailable ? "Choose an available option to replace the configured value." : "";
  }
  async function load() {
    fields.disabled = apply.disabled = true; retry.hidden = true;
    status.textContent = "Loading models from Codex…";
    try {
      ({ models, current } = await send(endpoint, "POST", { text }, abort.signal));
      if (!dialog.open) return;
      const fallback = models.find(option => option.isDefault);
      model.replaceChildren(new Option(fallback ? "Codex default (" + fallback.displayName + ")" : "Codex default", ""));
      for (const option of models) model.add(new Option(option.displayName, option.model));
      showConfiguredValue(model, current.model);
      fields.disabled = false;
      renderEffort(current.reasoningEffort, true);
    } catch (error) {
      if (dialog.open) { status.textContent = error.message; retry.hidden = false; }
    }
  }
  model.addEventListener("change", () => renderEffort(effort.value, false));
  effort.addEventListener("change", update);
  retry.onclick = load;
  form.onsubmit = async event => {
    event.preventDefault();
    if (apply.disabled) return;
    fields.disabled = apply.disabled = true; status.textContent = "Updating draft…";
    try {
      const selection = { model: model.value || null, reasoningEffort: effort.value || null };
      const result = await send(endpoint, "POST", { text, selection }, abort.signal);
      if (dialog.open) { updated = result.text; dialog.close(); }
    } catch (error) {
      if (dialog.open) { status.textContent = error.message; retry.hidden = false; fields.disabled = apply.disabled = false; }
    }
  };
  const close = () => dialog.close();
  form.querySelector("[data-cancel]").onclick = close;
  window.addEventListener("hashchange", close);
  const closed = new Promise(resolve => dialog.addEventListener("close", () => {
    abort.abort();
    window.removeEventListener("hashchange", close);
    dialog.remove(); resolve(updated);
  }, { once: true }));
  document.body.append(dialog);
  dialog.showModal();
  void load();
  return closed;
}
