const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {runInNewContext} = require('node:vm');
const script = readFileSync(require.resolve('../../src/Symphony.Host/wwwroot/assets/dashboard.js'), 'utf8');
let access = 'read-only';
let requests = 0;
const context = {
  document: {getElementById() {}, addEventListener() {}},
  window: {addEventListener() {}},
  fetch: async () => {
    requests++;
    return {ok: true, headers: new Map([['content-type', 'application/json'], ['X-Symphony-Workflow-Access', access]]),
      json: async () => ({frontMatterText: 'a: b', promptTemplate: '<example>'})};
  }
};
const evaluate = source => runInNewContext(source, context);
evaluate(script.replace('void loadDashboard();\nscheduleRefresh();', ''));
(async () => {
  await evaluate('fetchJson("/api/v1/workflow").then(doc => state.workflowDraft = doc)');
  evaluate('state.workflowEditorExpanded = true');
  const view = evaluate('renderWorkflowEditor()');
  assert.match(view, /deployment locks the YAML/);
  assert.match(view, /&lt;example&gt;/);
  assert.doesNotMatch(view, /textarea|data-action="save-workflow"/);
  await evaluate('saveWorkflowEditor()');
  assert.equal(requests, 1);
  access = 'scoped';
  await evaluate('fetchJson("/api/v1/workflow")');
  const scoped = evaluate('renderWorkflowEditor()');
  assert.match(scoped, /tracker.labels, polling.interval_ms, agent.max_concurrent_agents, and agent.max_turns/);
  assert.match(scoped, /data-workflow-field="promptTemplate"/);
  assert.match(scoped, /data-action="save-workflow"/);
  assert.match(scoped, /data-action="reporting-options"/);
  assert.match(scoped, /&lt;example&gt;/);
  access = null;
  await evaluate('fetchJson("/api/v1/workflow")');
  assert.match(evaluate('renderWorkflowEditor()'), /data-action="save-workflow"/);
})().catch(error => { console.error(error); process.exitCode = 1; });
