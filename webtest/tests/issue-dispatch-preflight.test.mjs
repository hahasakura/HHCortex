import test from 'node:test';
import assert from 'node:assert/strict';
import { loadApp, settle } from '../lib/load-app.mjs';

const flow = { id: 'project-delivery', name: 'Project delivery', projectId: 'project-1', status: 'published', publishedRevision: 1,
  nodes: [{ id: 'n1', type: 'agent', name: 'Implement' }], edges: [] };
const issue = { id: 'issue-dispatch', projectId: 'project-1', number: 21, title: '触发交互', description: '', status: 'todo',
  priority: 'medium', source: 'local', repositoryIds: ['repo-1'], workflowId: flow.id, sopMode: 'sop' };
const readyCheck = { workflowId: flow.id, target: 'cloud', responsibleUser: 'tester', machine: '平台服务端', sandbox: 'generic-docker',
  steps: [{ id: 'n1', type: 'agent', name: 'Implement' }], edges: [] };

async function mount(app) {
  app.evaluate(`state.projectFilter='project-1';state.data.issues=${JSON.stringify([issue])};state.data.workflows=${JSON.stringify([flow])};state.data.tasks=[];state.data.runs=[];state.data.projects[0].defaultRepositoryId='repo-1';renderIssues()`);
  await settle(2);
}

test('confirm stays usable while the dispatch preflight is still loading and disables when it reports a blocker', async (t) => {
  const app = await loadApp();
  t.after(app.close);
  let resolveCheck;
  app.router.post('/api/issues/issue-dispatch/dispatch-preflight', () => new Promise(resolve => { resolveCheck = resolve; }));
  app.evaluate(`state.projectFilter='project-1';state.data.issues=${JSON.stringify([issue])};state.data.workflows=${JSON.stringify([flow])};state.data.tasks=[];state.data.runs=[];state.data.projects[0].defaultRepositoryId='repo-1';renderIssues()`);
  await settle(2);

  const pending = app.evaluate(`triggerIssue('issue-dispatch')`);
  await settle(4);
  const start = app.document.querySelector('#confirmOkBtn');
  const host = app.document.querySelector('#confirmModal [data-workflow-readiness]');
  assert.ok(app.document.querySelector('#confirmModal').classList.contains('open'));
  assert.equal(start.disabled, false, 'the confirm button is not locked while the check is in flight');
  assert.match(host.textContent, /正在检查当前配置/);

  resolveCheck({ ...readyCheck, blocker: '沙箱不可用' });
  await settle(6);
  assert.equal(start.disabled, true, 'a blocker from the preflight still disables confirming');
  assert.match(host.textContent, /沙箱不可用/);
  app.document.querySelector('#confirmCancelBtn').click();
  await pending;
  assert.ok(!app.router.calls.some(call => /\/dispatch$/.test(call.path)), 'cancelling does not dispatch');
});

test('hovering the trigger warms the preflight check and the dialog reuses that answer', async (t) => {
  const app = await loadApp();
  t.after(app.close);
  app.router.post('/api/issues/issue-dispatch/dispatch-preflight', () => readyCheck);
  app.router.post('/api/issues/issue-dispatch/dispatch', () => ({ id: 'task-new', issueId: issue.id, workflowId: flow.id, status: 'queued' }));
  await mount(app);
  const checks = () => app.router.calls.filter(call => /\/dispatch-preflight$/.test(call.path)).length;

  const button = app.document.querySelector('[data-trigger-issue]');
  assert.ok(button, 'the row renders a trigger button');
  button.dispatchEvent(new app.window.Event('pointerenter'));
  await settle(4);
  assert.equal(checks(), 1, 'hover prefetches the check');

  button.click();
  await settle(4);
  assert.equal(checks(), 1, 'opening the dialog reuses the prefetched check');
  const host = app.document.querySelector('#confirmModal [data-workflow-readiness]');
  assert.match(host.textContent, /已通过运行前配置检查/);
  assert.equal(app.document.querySelector('#confirmOkBtn').disabled, false);

  app.document.querySelector('#confirmOkBtn').click();
  await settle(8);
  assert.equal(checks(), 1, 'confirming does not request the check again');
  assert.ok(app.router.calls.some(call => call.path === `/api/issues/issue-dispatch/dispatch`), 'the run is dispatched');
});

test('the trigger button shows a busy state while the dispatch request is in flight', async (t) => {
  const app = await loadApp();
  t.after(app.close);
  let resolveDispatch;
  app.router.post('/api/issues/issue-dispatch/dispatch-preflight', () => readyCheck);
  app.router.post('/api/issues/issue-dispatch/dispatch', () => new Promise(resolve => { resolveDispatch = resolve; }));
  app.router.get('/api/issues/issue-dispatch', () => ({ issue: { ...issue, status: 'in_progress', workflowId: flow.id }, comments: [], attachments: [] }));
  app.router.get('/api/issues/issue-dispatch/requirement', {});
  await mount(app);

  app.document.querySelector('[data-trigger-issue]').click();
  await settle(6);
  app.document.querySelector('#confirmOkBtn').click();
  await settle(4);
  const button = app.document.querySelector('#issueBoard [data-trigger-issue], #issueBoard .issue-act.primary, #issueBoard .issue-act');
  assert.equal(button.textContent, '启动中…');
  assert.equal(button.disabled, true);
  assert.equal(button.getAttribute('aria-busy'), 'true');

  resolveDispatch({ id: 'task-new', issueId: issue.id, workflowId: flow.id, status: 'queued' });
  await settle(10);
  assert.match(app.document.querySelector('#toastContainer').textContent, /已启动 LOOP/);
  assert.doesNotMatch(app.document.querySelector('#issueBoard').textContent, /启动中…/);
});