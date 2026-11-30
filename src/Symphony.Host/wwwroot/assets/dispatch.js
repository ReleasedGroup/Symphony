import { el, number, request } from "./ui.js";

const pause = el("dispatch-pause");
const resume = el("dispatch-resume");
const retry = el("dispatch-retry");
let status = null, pending = "", error = "", revision = 0;

async function management(action, method = "GET") {
  const { data } = await request("/api/v1/management/" + action, { method });
  if (typeof data?.paused !== "boolean") throw new Error("Symphony did not return a dispatch status.");
  return data;
}

function statusMessage() {
  if (pending) return pending === "pause" ? "Pausing dispatch…" : "Resuming dispatch…";
  if (error) return error;
  if (!status) return "Checking dispatch status…";
  if (status.paused) {
    const active = status.activeRuns;
    if (active > 0) return `Dispatch paused. ${number(active)} active ${active === 1 ? "run can" : "runs can"} finish. New work will wait.`;
    return "Dispatch paused. New issues and retries will wait until you resume.";
  }
  return status.dispatchDeniedReason ? "Dispatch is waiting for a current managed lease." : "Dispatch is enabled.";
}

function render() {
  pause.disabled = !!pending || status?.paused !== false;
  resume.disabled = !!pending || status?.paused !== true;
  retry.hidden = !!pending || !!status || !error;
  const visible = !!(pending || error || status?.paused || status?.dispatchDeniedReason);
  const notice = el("dispatch-notice");
  notice.classList.toggle("notice", visible);
  notice.classList.toggle("error", !!error);
  const message = el("dispatch-message");
  message.classList.toggle("sr-only", !visible);
  const text = statusMessage();
  if (message.textContent !== text) message.textContent = text;
}

export async function refreshDispatchStatus() {
  if (pending) return;
  const read = ++revision;
  try {
    const next = await management("status");
    if (read !== revision) return;
    if (next.paused !== status?.paused || next.dispatchDeniedReason !== status?.dispatchDeniedReason) error = "";
    status = next;
  } catch (reason) {
    if (read !== revision) return;
    status = null;
    error = "Could not read dispatch status. " + reason.message;
  }
  render();
}

async function setPaused(paused) {
  if (pending || !status || status.paused === paused) return;
  const restoreFocus = document.activeElement === (paused ? pause : resume);
  ++revision; // Ignore any status read that started before this command.
  pending = paused ? "pause" : "resume";
  error = "";
  render();
  try {
    status = await management(pending, "POST");
  } catch (reason) {
    // The command may have reached Symphony even when the response was lost.
    try { status = await management("status"); }
    catch { status = null; }
    if (status?.paused !== paused) {
      const outcome = !status ? "Could not confirm dispatch status." :
        status.paused ? "Dispatch is still paused." : "Dispatch is still enabled.";
      error = outcome + " " + reason.message;
    }
  } finally {
    pending = "";
    render();
    if (restoreFocus && document.activeElement === document.body) {
      const nextAction = status?.paused ? resume : pause;
      (status ? nextAction : retry).focus({ preventScroll: true });
    }
  }
}

pause.addEventListener("click", () => void setPaused(true));
resume.addEventListener("click", () => void setPaused(false));
retry.addEventListener("click", refreshDispatchStatus);
