import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const css = readFileSync(new URL('../mobile.css', import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
const manifest = JSON.parse(readFileSync(new URL('../manifest.webmanifest', import.meta.url), 'utf8'));

function block(query) {
  const start = css.indexOf(`@media (${query}) {`);
  assert.notEqual(start, -1, query);
  let depth = 0; let at = css.indexOf('{', start);
  for (; ; at++) { if (css[at] === '{') depth++; else if (css[at] === '}' && --depth === 0) break; }
  return css.slice(css.indexOf('{', start) + 1, at);
}
const NARROW = '(max-width: 900px), (max-width: 1000px) and (max-height: 500px)';
const narrow = block(NARROW.slice(1, -1));
const cards = block('max-width: 560px');
const rule = (source, selector) => {
  const found = [...source.matchAll(/([^{}]+)\{([^{}]*)\}/g)].filter(match => match[1].trim() === selector);
  assert.ok(found.length, `no rule for ${selector}`);
  return found.map(match => match[2]).join(' ');
};

test('controls are at least 44px and form text is 16px', () => {
  assert.match(rule(narrow, 'button, summary, select, input:not([type=checkbox]), textarea'), /min-height: 44px/);
  assert.match(rule(narrow, 'input:not([type=checkbox]), select, textarea'), /font-size: 16px/);
});

test('touch screens of any width get 44px controls', () => {
  const touch = block('pointer: coarse');
  assert.match(rule(touch, 'button, summary, select, input:not([type=checkbox]), textarea'), /min-height: 44px/);
  assert.match(rule(touch, 'button'), /min-width: 44px/);
});

test('recovery messages are styled and their buttons are touch targets', () => {
  const wide = css.slice(0, css.indexOf('@media'));
  assert.match(rule(wide, '#web-error button, #web-install-error button'), /min-height: 44px/);
  assert.match(rule(wide, '#web-network:not(:empty)'), /border-left: 3px solid var\(--warning\)/);
  assert.match(rule(wide, '#web-network'), /margin: 0/);
});

test('the page never scrolls sideways and respects safe areas', () => {
  assert.match(rule(narrow, 'html, body'), /overflow-x: clip/);
  assert.match(rule(narrow, 'body'), /display: block/);
  assert.match(rule(narrow, 'body'), /100dvh/);
  for (const side of ['top', 'right', 'bottom', 'left']) assert.ok(narrow.includes(`env(safe-area-inset-${side})`), side);
});

test('the drawer script and the stylesheet switch at the same size', () => {
  const shell = readFileSync(new URL('../web-shell.mjs', import.meta.url), 'utf8');
  assert.ok(shell.includes(`const NARROW = '${NARROW}';`));
});

test('long digests wrap in dialogs and messages stay in view', () => {
  assert.match(rule(narrow, 'dialog'), /overflow-wrap: anywhere/);
  const notice = rule(narrow, '#notice:not(:empty)');
  assert.match(notice, /position: sticky/); assert.match(notice, /top: calc\(var\(--web-bar\)/);
});

test('grids become one column', () => {
  assert.match(rule(narrow, '.columns, .ledger-grid, .interaction-grid, .record-fields'), /grid-template-columns: minmax\(0, 1fr\)/);
  assert.match(rule(narrow, '.section-title > .study-actions'), /flex: 1 1 100%; max-width: 100%/);
});

test('the sidebar is an off-canvas drawer', () => {
  const drawer = rule(narrow, 'aside');
  for (const part of ['position: fixed', 'width: min(86vw, 320px)', 'translateX(-100%)', 'visibility: hidden']) assert.ok(drawer.includes(part), part);
  const open = rule(narrow, 'html[data-drawer="open"] aside');
  assert.match(open, /visibility: visible/);
  // A visibility transition would leave the drawer unfocusable at the moment it opens.
  assert.match(open, /transition: transform \.2s ease;/);
});

test('dialogs fill the screen with sticky full-width actions', () => {
  const dialog = rule(narrow, 'dialog, #experiment-dialog, #trading-decision-dialog');
  for (const part of ['width: 100vw', 'height: 100dvh', 'max-width: none', 'border-radius: 0']) assert.ok(dialog.includes(part), part);
  assert.match(rule(narrow, 'dialog .actions'), /position: sticky/);
  assert.match(rule(narrow, 'dialog .actions button'), /flex: 1 1 100%/);
});

test('tables stack as labelled cards on small phones', () => {
  assert.match(rule(cards, '.data-table td::before'), /content: attr\(data-label\)/);
  assert.match(rule(narrow, '.table-scroll'), /overflow-x: auto/);
});

test('mobile furniture is hidden above the breakpoint', () => {
  const wide = css.slice(0, css.indexOf('@media'));
  assert.match(rule(wide, '[data-web-hidden], #web-topbar, #web-scrim'), /display: none !important/);
});

test('web controls have visible focus, a retry target and a skip link above the bar', () => {
  assert.match(rule(css, 'a:focus-visible'), /outline: 3px solid/);
  assert.match(rule(css, '#web-retry'), /min-height: 44px/);
  assert.match(rule(narrow, '.skip-link'), /z-index: 40/);
  assert.match(rule(narrow, '.skip-link:focus'), /safe-area-inset-top/);
});

test('the top bar holds the inbox and gives up only the Online label on small phones', () => {
  assert.match(rule(narrow, '#web-inbox'), /flex: none/);
  assert.match(rule(block('max-width: 420px'), '#web-status[data-health="online"]'), /display: none/);
});

test('the drawer close button exists only in the narrow layout', () => {
  assert.match(rule(css.slice(0, css.indexOf('@media')), '#web-menu-close'), /display: none/);
  assert.match(rule(narrow, '#web-menu-close'), /display: block/);
});

test('long text wraps in the workspace and motion can be reduced', () => {
  assert.match(rule(narrow, 'main'), /overflow-wrap: break-word/);
  const still = block('prefers-reduced-motion: reduce');
  assert.match(still, /animation: none/); assert.match(still, /transition: none/);
});

test('the manifest is installable and its icons have the declared size', () => {
  assert.equal(manifest.display, 'standalone');
  assert.equal(manifest.start_url, '/');
  assert.ok(manifest.icons.some(icon => icon.purpose === 'maskable'));
  const icons = [...manifest.icons, { src: '/web/icons/apple-touch-icon-180.png', sizes: '180x180' }];
  for (const icon of icons) {
    const png = readFileSync(new URL(`..${icon.src.replace(/^\/web/, '')}`, import.meta.url));
    assert.equal(png.subarray(0, 8).toString('hex'), '89504e470d0a1a0a');
    assert.equal(`${png.readUInt32BE(16)}x${png.readUInt32BE(20)}`, icon.sizes);
  }
});

test('inbox filters and confirmations fit a narrow screen', () => {
  assert.match(rule(narrow, '#inbox-root .decision-actions > label'), /flex: 1 1 100%/);
  assert.match(rule(narrow, '.inbox-confirm'), /gap: 12px/);
});
