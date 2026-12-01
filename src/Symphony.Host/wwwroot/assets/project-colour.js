import { el, icon, request, send } from "./ui.js";

const endpoint = "/api/v1/appearance";
const dialog = el("project-colour-dialog"), options = el("colour-options");
const save = el("colour-save"), cancel = el("colour-cancel"), feedback = el("colour-feedback");
const logo = document.querySelector(".brand img"), favicon = document.querySelector('link[rel="icon"]');
let saved, selected, revision = 0, saving = false, appliedHex;

function tintFavicon() {
  if (!logo.naturalWidth || !appliedHex) return;
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 32;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.fillStyle = appliedHex;
  ctx.fillRect(0, 0, 32, 32);
  ctx.globalCompositeOperation = "luminosity";
  ctx.drawImage(logo, 0, 0, 32, 32);
  favicon.href = canvas.toDataURL("image/png");
}
logo.addEventListener("load", tintFavicon);

function apply(id) {
  const colour = saved?.colours.find(option => option.id === id);
  if (!colour || colour.hex === appliedHex || !/^#[0-9a-f]{6}$/i.test(colour.hex)) return;
  appliedHex = colour.hex;
  document.documentElement.style.setProperty("--project-colour", appliedHex);
  document.querySelector('meta[name="theme-color"]').content = appliedHex;
  tintFavicon();
}

export async function refreshProjectColour() {
  if (dialog.open || saving) return;
  const read = ++revision;
  try {
    const { data } = await request(endpoint);
    if (revision !== read) return;
    saved = data;
    apply(saved.primaryColour);
  } catch { /* Keep the current palette while the host is unavailable. */ }
}

function preview(id) {
  selected = saved.colours.find(colour => colour.id === id);
  if (!selected) return;
  apply(id);
  el("colour-name").textContent = selected.name;
  save.disabled = saving || !saved.canEdit || selected.id === saved.primaryColour;
}

function showSettings(data) {
  saved = data;
  el("colour-description").textContent = "Shared by everyone viewing " + data.repository + " on this instance.";
  options.querySelectorAll("label").forEach(label => label.remove());
  for (const colour of data.colours) {
    const label = document.createElement("label"), radio = document.createElement("input");
    const swatch = document.createElement("span"), name = document.createElement("span");
    label.className = "colour-option"; radio.type = "radio"; radio.name = "primary-colour";
    radio.className = "sr-only"; radio.value = colour.id; radio.checked = colour.id === data.primaryColour;
    swatch.className = "colour-swatch"; swatch.style.setProperty("--swatch", colour.hex);
    swatch.innerHTML = icon("check"); name.textContent = colour.name;
    label.append(radio, swatch, name); options.append(label);
  }
  options.disabled = !data.canEdit;
  cancel.textContent = data.canEdit ? "Cancel" : "Close";
  save.hidden = !data.canEdit;
  el("colour-preview").hidden = false;
  feedback.textContent = data.canEdit ? "" : "Open the operator dashboard to change this colour.";
  preview(data.primaryColour);
}

async function openPicker() {
  if (dialog.open) return;
  const read = ++revision;
  options.querySelectorAll("label").forEach(label => label.remove());
  options.disabled = save.disabled = true;
  save.hidden = el("colour-preview").hidden = true;
  cancel.textContent = "Close";
  dialog.returnValue = "";
  el("colour-description").textContent = "";
  feedback.textContent = "Loading project colours…";
  dialog.showModal();
  try {
    const { data } = await request(endpoint);
    if (!dialog.open || revision !== read) return;
    showSettings(data);
    if (data.canEdit) options.querySelector(":checked")?.focus({ preventScroll: true });
  } catch (error) {
    if (dialog.open && revision === read) feedback.textContent = error.message;
  }
}

document.addEventListener("click", event => {
  if (event.target.closest("[data-open-project-colour]")) void openPicker();
});
options.addEventListener("change", event => {
  feedback.textContent = "";
  preview(event.target.value);
});
cancel.addEventListener("click", () => dialog.close());
dialog.addEventListener("cancel", event => { if (saving) event.preventDefault(); });
dialog.addEventListener("close", () => {
  ++revision;
  apply(saved?.primaryColour);
  if (dialog.returnValue === "saved")
    el("colour-announcement").textContent = selected.name + " saved for " + saved.repository + ".";
  void refreshProjectColour();
});

dialog.querySelector("form").addEventListener("submit", async event => {
  event.preventDefault();
  if (saving || !saved?.canEdit || !selected || selected.id === saved.primaryColour) return;
  const edit = { projectId: saved.projectId, expectedColour: saved.primaryColour, primaryColour: selected.id };
  ++revision; saving = true;
  options.disabled = cancel.disabled = save.disabled = true;
  feedback.textContent = "Saving project colour…";
  try {
    saved = await send(endpoint, "PUT", edit);
    dialog.close("saved");
  } catch (error) {
    // A lost response can follow a successful save. Read the authoritative project before retrying.
    try {
      const { data } = await request(endpoint);
      showSettings(data);
      if (data.projectId === edit.projectId && data.primaryColour === edit.primaryColour) {
        dialog.close("saved");
        return;
      }
    } catch { /* Keep the preview available to retry when the host reconnects. */ }
    feedback.textContent = error.message;
  } finally {
    saving = false; cancel.disabled = false;
    options.disabled = !saved.canEdit;
    if (dialog.open && selected) preview(selected.id);
  }
});
