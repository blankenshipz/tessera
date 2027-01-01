import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
const html=readFileSync(new URL('../index.html',import.meta.url),'utf8');
const css=readFileSync(new URL('../style.css',import.meta.url),'utf8');
const main=readFileSync(new URL('../main.mjs',import.meta.url),'utf8');
const renderer=readFileSync(new URL('../renderer.mjs',import.meta.url),'utf8');
test('workspace has eleven native navigation destinations and unique control IDs',()=>{
  for(const view of ['experiments','plans','ledger','conversation','operations','inbox','campaigns','agents','health','trading']) {
    assert.match(html,new RegExp(`id="view-${view}" type="button"`));
    assert.match(html,new RegExp(`data-workspace-view="${view}"`));
  }
  assert.equal(html.match(/<button id="view-[a-z-]+"/g).length,11,'no twelfth destination');
  assert.doesNotMatch(html,/data-workspace-view="mcp/);
  const ids=[...html.matchAll(/\bid="([^"]+)"/g)].map(match=>match[1]);
  assert.equal(ids.length,new Set(ids).size);
  assert.match(html,/id="admin-return"/);
  assert.doesNotMatch(html,/role="tab"/);
});
test('the server has its own navigation group, separate from the project workspace',()=>{
  const group=id=>{const start=html.indexOf(`<nav id="${id}"`); assert.ok(start>0,id); return html.slice(start,html.indexOf('</nav>',start));};
  const workspace=group('workspace-navigation'); const server=group('server-navigation');
  assert.match(workspace,/<p class="sidebar-label">Workspace<\/p>/); assert.match(server,/<p class="sidebar-label">Server<\/p>/);
  assert.match(server,/^<nav id="server-navigation" aria-label="Server" hidden>/);
  for(const id of ['view-trading','server-shared-data','server-modules','server-mcp-connectors','view-health','server-targets','server-secrets','server-audit','admin-open']) {
    assert.ok(server.includes(`id="${id}"`),id); assert.ok(!workspace.includes(`id="${id}"`),id);
  }
  for(const id of ['view-trading','server-shared-data']) assert.match(server,new RegExp(`id="${id}" type="button" hidden`));
  assert.match(css,/#server-navigation \{ border-top/);
});
test('sidebar destinations and native appearance dialog retain trusted prepaint assets',()=>{
  assert.ok(html.indexOf('id="workspace-navigation"') < html.indexOf('</aside>'));
  assert.match(html,/id="workspace-navigation"[^>]*hidden/);
  assert.ok(html.indexOf('src="appearance.js"') < html.indexOf('href="style.css"'));
  assert.match(main,/\['\/appearance\.js', 'appearance\.js'\]/);
  for(const value of ['system','light','dark','plum','lagoon','graphite']) assert.match(html,new RegExp(`value="${value}"`));
  assert.match(html,/<dialog id="appearance-dialog"/);
  assert.match(renderer,/event\.preventDefault\(\); \$\('main-content'\)\.focus\(\)/);
});
test('responsive layout contains JSON, supports selects and disclosures focus, and reduced motion',()=>{
  assert.match(css,/@media \(max-width: 1100px\)/);
  assert.match(css,/grid-template-columns: 240px minmax\(0, 1fr\)/);
  assert.match(css,/button, input, textarea, select, summary/);
  assert.match(css,/prefers-reduced-motion: reduce/);
  assert.match(css,/max-height: calc\(100vh - 48px\)/);
  assert.match(css,/pre \{ white-space: pre-wrap; overflow-wrap: anywhere/);
});
test('operator view modules are served to the renderer and use no HTML or bridge shortcuts',()=>{
  assert.match(html,/id="credential-banner"[^>]*role="status"[^>]*hidden/);
  assert.ok(html.indexOf('id="credential-banner"') < html.indexOf('<section id="workspace"'),'the banner belongs to the app shell');
  for(const name of ['view-tools','campaigns','agents','health','inbox','trading','trading-terms','mcp-connectors','mcp-hub-health','mcp-hub-posture','physical-ai-overview','project-glance','agent-autonomy-overview','agent-memory-overview']) {
    const source=readFileSync(new URL(`../${name}.mjs`,import.meta.url),'utf8');
    assert.ok(main.includes(`['/${name}.mjs', '${name}.mjs']`),`${name} is an allowlisted asset`);
    assert.doesNotMatch(source,/innerHTML|outerHTML|insertAdjacentHTML|document\.write|window\.|fetch\(|localStorage|eval\(/);
  }
  for(const name of ['campaigns','agents','health','inbox','trading','mcp-connectors']) assert.ok(renderer.includes(`from './${name}.mjs';`));
});
test('the inbox has a count on its navigation entry, a summary under the project title and a host for its view',()=>{
  assert.match(html,/<button id="view-inbox" type="button">Inbox &amp; involvement <span id="inbox-badge" class="nav-badge" hidden><\/span><\/button>/);
  assert.match(html,/<button id="project-oversight" type="button" hidden><\/button>/);
  const start=html.indexOf('data-workspace-view="inbox"'); const panel=html.slice(start,html.indexOf('data-workspace-view="trading"'));
  assert.match(panel,/<h2 id="inbox-heading">/); assert.match(panel,/<div id="inbox-root"><\/div>/);
  assert.match(css,/\.inbox-confirm \{ border-left: 3px solid var\(--warning\)/);
});
test('the Trading workspace is served whole, contains its data and offers no order control',()=>{
  const start=html.indexOf('data-workspace-view="trading"'); const panel=html.slice(start,html.indexOf('</main>',start));
  for(const name of ['overview','preview','inspection','data']) {
    assert.match(panel,new RegExp(`<button id="trading-tab-${name}" type="button" aria-pressed="(true|false)"`));
    assert.match(panel,new RegExp(`<section id="trading-panel-${name}"[^>]*aria-labelledby="trading-${name}-heading"`));
    assert.match(panel,new RegExp(`<h2 id="trading-${name}-heading">`));
  }
  assert.match(panel,/id="trading-readiness"[^>]*role="status"/);
  assert.match(panel,/120 seconds.*Remote Web stops waiting after about 15 seconds/);
  for(const [,label] of panel.matchAll(/<button[^>]*>([^<]+)<\/button>/g)) assert.doesNotMatch(label,/order|execute|buy|sell|trade/i);
  assert.match(css,/\.trading-json \{ max-height: 420px; overflow: auto; \}/);
  assert.match(css,/\.trading-switch \{ flex-wrap: wrap/);
});
test('every dialog is named by its own heading, in the markup',()=>{
  const dialogs=[...html.matchAll(/<dialog\b([^>]*)>([\s\S]*?)<\/dialog>/g)];
  assert.ok(dialogs.length>0);
  assert.equal(dialogs.length,html.match(/<dialog\b/g).length);
  for(const [,attributes,body] of dialogs) {
    const id=/\bid="([^"]+)"/.exec(attributes)?.[1];
    const label=/\baria-labelledby="([^"]+)"/.exec(attributes)?.[1];
    assert.ok(label,`${id} has an accessible name`);
    const headings=[...body.matchAll(/<h2 id="([^"]+)">([^<]+)<\/h2>/g)].filter(match=>match[1]===label);
    assert.equal(headings.length,1,`${id} is named by one heading inside it`);
  }
});
test('connection health is a live region and the anchors shared with the web shell stay unique',()=>{
  assert.match(html,/<p id="connection-status" role="status">Not connected<\/p>/);
  assert.match(html,/<div id="notice" role="status" aria-live="polite"><\/div>/);
  for(const id of ['notice','connection-status','connection-open','disconnect','refresh','projects-more','connection-form']) assert.equal(html.split(`id="${id}"`).length,2,id);
  for(const anchor of ['<meta name="viewport"','<meta http-equiv="Content-Security-Policy"','<link rel="stylesheet" href="style.css">','<script type="module" src="renderer.mjs"></script>']) assert.equal(html.split(anchor).length,2,anchor);
});
test('MCP connectors live in an Administration tab, hidden until selected',()=>{
  const nav=/<nav aria-label="Administration">(.*?)<\/nav>/s.exec(html)[1];
  assert.match(nav,/<button id="admin-mcp-connectors" type="button">MCP Connectors<\/button>/);
  const panel=html.indexOf('<section id="admin-mcp-connectors-panel" hidden>');
  assert.ok(panel>html.indexOf(nav)&&panel<html.indexOf('id="admin-records"'),'the panel is inside Administration');
  assert.match(html,/<div id="mcp-content" hidden>/);
});
test('pending MCP tool approvals sit in Hosted agents, in a block separate from Open questions',()=>{
  const start=html.indexOf('<div data-workspace-view="agents"');
  const next=html.indexOf('data-workspace-view="',start+40);
  const agents=html.slice(start,next<0?undefined:next);
  const sections=[...agents.matchAll(/<section class="operator-section"[^>]*>.*?<\/section>/gs)].map(match=>match[0]);
  const approvals=sections.filter(section=>section.includes('id="mcp-approvals"'));
  const questions=sections.filter(section=>section.includes('id="agent-questions"'));
  assert.equal(approvals.length,1); assert.equal(questions.length,1); assert.notEqual(approvals[0],questions[0]);
  assert.match(approvals[0],/aria-labelledby="mcp-approvals-heading"><h2 id="mcp-approvals-heading">Pending MCP tool approvals<\/h2>/);
  assert.match(questions[0],/<h2 id="agent-questions-heading">Open questions<\/h2>/);
});
