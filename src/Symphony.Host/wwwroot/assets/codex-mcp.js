import { html, request, send } from "./ui.js";

export function appendMcp(text, name, url, tools) {
  const nl = text.includes("\r\n") ? "\r\n" : "\n";
  const gap = !text || text.endsWith(nl + nl) ? "" : text.endsWith(nl) ? nl : nl + nl;
  const lines = [`[mcp_servers.${JSON.stringify(name)}]`, "url = " + JSON.stringify(url)];
  if (tools.length) lines.push("enabled_tools = [" + tools.map(tool => JSON.stringify(tool)).join(", ") + "]");
  return text + gap + lines.join(nl) + nl;
}

async function loadCatalog(form) {
  const { data } = await request("/api/v1/config/tools");
  const servers = JSON.parse(data.text).mcpServers;
  const names = Object.keys(servers).sort();
  if (!names.length) throw new Error("Register a server in the tool catalog first.");
  const select = form.elements.server;
  for (const name of names) select.add(new Option(name, name));
  function selectServer() {
    const server = servers[select.value];
    form.elements.endpoint.value = server.url;
    form.querySelector(".mcp-tools div").innerHTML = server.allowedTools.map(tool =>
      `<label><input type="checkbox" name="tool" value="${html(tool)}" checked> ${html(tool)}</label>`).join("");
  }
  select.addEventListener("change", selectServer);
  selectServer();
}

export function addMcpServer(text, revision, managed) {
  const dialog = document.createElement("dialog");
  dialog.className = "mcp-dialog";
  dialog.setAttribute("aria-labelledby", "mcp-title");
  dialog.innerHTML = `<form><h2 id="mcp-title">Add MCP server</h2>
    <p>${managed ? 'Choose the server and tools from your saved <a class="text-link" href="#config/tools">tool catalog</a>.' : "Connect an HTTPS MCP server to Codex."}</p>
    <fieldset class="mcp-fields" aria-label="Server settings">
    ${managed ? `<label for="mcp-server">Catalog server</label><select id="mcp-server" name="server" required></select>
      <output name="endpoint" for="mcp-server" aria-label="Server URL"></output>
      <fieldset class="mcp-tools"><legend>Enabled tools</legend><div></div></fieldset>` :
      `<label for="mcp-server">Server name</label><input id="mcp-server" name="server" required pattern="[A-Za-z0-9_\\-]+" title="Use letters, numbers, underscores or hyphens." autocomplete="off">
       <label for="mcp-endpoint">HTTPS URL</label><input id="mcp-endpoint" name="endpoint" type="url" required placeholder="https://example.com/mcp" autocomplete="off">
       <label for="mcp-tools">Enabled tools (optional)</label><input id="mcp-tools" name="tools" aria-describedby="mcp-tools-hint" autocomplete="off">
       <small id="mcp-tools-hint">Separate tool names with commas. Leave blank to use the server defaults.</small>`}
    </fieldset>
    <div class="mcp-status" role="status"></div>
    <div class="editor-actions"><button class="button" type="button">Cancel</button><button class="button primary" type="submit">Add to draft</button></div></form>`;
  const form = dialog.querySelector("form"), fields = form.querySelector(".mcp-fields");
  const submit = form.querySelector('[type="submit"]'), status = form.querySelector("[role=status]");
  let updated;
  const close = () => dialog.close();
  const closed = new Promise(resolve => dialog.addEventListener("close", () => {
    window.removeEventListener("hashchange", close);
    dialog.remove();
    resolve(updated);
  }, { once: true }));
  window.addEventListener("hashchange", close);
  form.querySelector('[type="button"]').addEventListener("click", close);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (submit.disabled) return;
    const name = form.elements.server.value, endpoint = form.elements.endpoint.value.trim();
    const tools = managed ? [...form.querySelectorAll('[name="tool"]:checked')].map(input => input.value)
      : [...new Set(form.elements.tools.value.split(",").map(tool => tool.trim()).filter(Boolean))];
    fields.disabled = submit.disabled = true;
    status.textContent = "Validating draft…";
    try {
      if (new URL(endpoint).protocol !== "https:") throw new Error("Enter an HTTPS URL.");
      if (managed && !tools.length) throw new Error("Select at least one tool.");
      const candidate = appendMcp(text, name, endpoint, tools);
      await send("/api/v1/config/codex/validate", "POST", { text: candidate, expectedRevision: revision });
      if (dialog.open) { updated = candidate; close(); }
    } catch (error) { status.textContent = error.message; }
    finally { fields.disabled = submit.disabled = false; }
  });
  if (managed) {
    fields.disabled = submit.disabled = true;
    status.textContent = "Loading tool catalog…";
    loadCatalog(form).then(() => {
      status.textContent = "";
      fields.disabled = submit.disabled = false;
    }).catch(error => { status.textContent = error.message; });
  }
  document.body.append(dialog);
  dialog.showModal();
  return closed;
}
