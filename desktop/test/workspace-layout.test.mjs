import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
const html=readFileSync(new URL('../index.html',import.meta.url),'utf8');
const css=readFileSync(new URL('../style.css',import.meta.url),'utf8');
const main=readFileSync(new URL('../main.mjs',import.meta.url),'utf8');
const renderer=readFileSync(new URL('../renderer.mjs',import.meta.url),'utf8');
test('workspace has eight native navigation destinations and unique control IDs',()=>{
  for(const view of ['experiments','plans','ledger','conversation','operations','campaigns','agents','health']) {
    assert.match(html,new RegExp(`id="view-${view}" type="button"`));
    assert.match(html,new RegExp(`data-workspace-view="${view}"`));
  }
  const ids=[...html.matchAll(/\bid="([^"]+)"/g)].map(match=>match[1]);
  assert.equal(ids.length,new Set(ids).size);
  assert.match(html,/id="admin-return"/);
  assert.doesNotMatch(html,/role="tab"/);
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
  for(const name of ['view-tools','campaigns','agents','health']) {
    const source=readFileSync(new URL(`../${name}.mjs`,import.meta.url),'utf8');
    assert.ok(main.includes(`['/${name}.mjs', '${name}.mjs']`),`${name} is an allowlisted asset`);
    assert.doesNotMatch(source,/innerHTML|outerHTML|insertAdjacentHTML|document\.write|window\.|fetch\(|localStorage|eval\(/);
  }
  for(const name of ['campaigns','agents','health']) assert.ok(renderer.includes(`from './${name}.mjs';`));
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
