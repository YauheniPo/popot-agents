import assert from 'node:assert/strict';
import test from 'node:test';
import { registerUiHooks } from './helpers/ui_harness.mjs';
import { mount, text } from './helpers/ui_react_stub.mjs';
import { tenantRuntime } from './helpers/provider_tenant_stub.mjs';

registerUiHooks();
const previewModuleUrl = new URL('../memory/ui/DocumentPreview.tsx', import.meta.url).href;
const { default: DocumentPreview } = await import(previewModuleUrl);

const previewBytes = 1024 * 1024;
const flush = () => new Promise((resolve) => setImmediate(resolve));

function openPreview(props = { datasetId: 'ds/1', documentId: 'doc 1', name: 'notes.txt' }) {
  tenantRuntime.cogniInstance = props.cogniInstance ?? null;
  const root = mount(DocumentPreview, { datasetId: props.datasetId, documentId: props.documentId, name: props.name });
  assert.equal(text(root.tree), props.name);
  const trigger = root.find('button');
  assert.equal(trigger.props.title, `Preview ${props.name}`);
  trigger.props.onClick();
  root.render();
  const preview = root.tree.children.find((child) => child?.type?.name === 'Preview');
  assert.ok(preview, 'opening the preview mounts the Preview component');
  return { root, preview };
}

function mountPreview(preview, cogniInstance, onClose = () => {}) {
  tenantRuntime.cogniInstance = cogniInstance;
  const props = { ...preview.props, onClose };
  return { view: mount(preview.type, props), onClose };
}

test('DocumentPreview opens and closes the document preview', () => {
  let closed = 0;
  const { root, preview } = openPreview();
  assert.equal(root.find('button').props['aria-haspopup'], 'dialog');
  preview.props.onClose();
  root.render();
  assert.equal(root.find('button').props['aria-haspopup'], 'dialog');
  const { view } = mountPreview(preview, null, () => { closed++; });
  assert.equal(view.effects.length, 1);
  assert.equal(view.effects[0](), undefined);
  view.render();
  assert.equal(view.find('h2').children[0], 'notes.txt');
  const close = view.findAll('button').find((button) => text(button) === 'Close');
  close.props.onClick();
  assert.equal(closed, 1);
});

test('Preview renders allowed text files and reports the read prefix limit', async () => {
  let readArgs = null;
  globalThis.__UI_TEST_STUBS__.readTextPrefix = async (response, limit) => {
    readArgs = { response, limit };
    return 'hello world';
  };
  const calls = [];
  const fetch = async (url, init) => {
    calls.push({ url, init });
    return {
      ok: true,
      headers: new Map([
        ['content-type', 'Text/Plain; charset=utf-8'],
        ['content-length', '11'],
      ]),
    };
  };
  const { preview } = openPreview();
  const { view } = mountPreview(preview, { fetch });
  view.runEffects();
  await flush();
  view.render();
  assert.equal(calls[0].url, '/v1/datasets/ds%2F1/data/doc%201/raw');
  assert.equal(calls[0].init.cache, 'no-store');
  assert.equal(readArgs.limit, previewBytes);
  assert.equal(text(view.find('pre')), 'hello world');
  assert.equal(view.find('output'), null);
  view.cleanup();
  assert.equal(calls[0].init.signal.aborted, true);
});

test('Preview shows empty files and JSON files without a notice', async () => {
  globalThis.__UI_TEST_STUBS__.readTextPrefix = async () => 'abc';
  const { preview } = openPreview();
  const response = {
    ok: true,
    headers: new Map([['content-type', 'application/json']]),
  };
  const { view } = mountPreview(preview, { fetch: async () => response });
  view.runEffects();
  await flush();
  view.render();
  assert.equal(text(view.find('pre')), 'abc');
  assert.equal(view.find('output'), null);

  globalThis.__UI_TEST_STUBS__.readTextPrefix = async () => '';
  const empty = openPreview({ datasetId: 'd', documentId: 'e', name: 'empty.txt' });
  const second = mountPreview(empty.preview, { fetch: async () => response });
  second.view.runEffects();
  await flush();
  second.view.render();
  assert.equal(text(second.view.find('output')), 'This file is empty.');
  assert.equal(second.view.find('pre'), null);
});

test('Preview reports size-limited text from headers and from the read value', async () => {
  globalThis.__UI_TEST_STUBS__.readTextPrefix = async () => 'abc';
  const { preview } = openPreview();
  const limitedHeader = mountPreview(preview, {
    fetch: async () => ({
      ok: true,
      headers: new Map([
        ['content-type', 'text/plain'],
        ['content-length', String(previewBytes + 1)],
      ]),
    }),
  });
  limitedHeader.view.runEffects();
  await flush();
  limitedHeader.view.render();
  assert.equal(text(limitedHeader.view.find('output')), 'Preview limited to the first 1 MiB.');

  globalThis.__UI_TEST_STUBS__.readTextPrefix = async () => 'a'.repeat(previewBytes);
  const bigValue = mountPreview(preview, {
    fetch: async () => ({
      ok: true,
      headers: new Map([['content-type', 'application/xml']]),
    }),
  });
  bigValue.view.runEffects();
  await flush();
  bigValue.view.render();
  assert.equal(text(bigValue.view.find('output')), 'Preview limited to the first 1 MiB.');
  bigValue.view.cleanup();
  limitedHeader.view.cleanup();
});

test('Preview rejects binary, untyped, failed and throwing responses', async () => {
  let readCalls = 0;
  globalThis.__UI_TEST_STUBS__.readTextPrefix = async () => { readCalls++; return 'x'; };
  const { preview } = openPreview();
  for (const headers of [
    new Map([['content-type', 'application/octet-stream']]),
    { get: () => undefined },
  ]) {
    const { view } = mountPreview(preview, { fetch: async () => ({ ok: true, headers }) });
    view.runEffects();
    await flush();
    view.render();
    assert.equal(text(view.find('output')), 'Text preview is not available for this file type.');
    view.cleanup();
  }
  assert.equal(readCalls, 0);

  for (const fetch of [
    async () => ({ ok: false }),
    async () => { throw new Error('network down'); },
  ]) {
    const { view } = mountPreview(preview, { fetch });
    view.runEffects();
    await flush();
    view.render();
    assert.equal(text(view.find('output')), 'Could not load this file. Close the preview and try again.');
    view.cleanup();
  }

  const throwRead = mountPreview(preview, {
    fetch: async () => ({ ok: true, headers: new Map([['content-type', 'text/plain']]) }),
  });
  globalThis.__UI_TEST_STUBS__.readTextPrefix = async () => { throw new Error('read failed'); };
  throwRead.view.runEffects();
  await flush();
  throwRead.view.render();
  assert.equal(text(throwRead.view.find('output')), 'Could not load this file. Close the preview and try again.');
});

test('Preview ignores responses and failures after the modal unmounts', async () => {
  const { preview } = openPreview();
  let resolveFetch;
  const pendingFetch = new Promise((resolve) => { resolveFetch = resolve; });
  const abortedResponse = mountPreview(preview, { fetch: () => pendingFetch });
  abortedResponse.view.runEffects();
  abortedResponse.view.cleanup();
  resolveFetch({ ok: false });
  await flush();
  abortedResponse.view.render();
  assert.equal(text(abortedResponse.view.find('output')), 'Loading file…');

  let resolveRead;
  const pendingRead = new Promise((resolve) => { resolveRead = resolve; });
  globalThis.__UI_TEST_STUBS__.readTextPrefix = () => pendingRead;
  const abortedRead = mountPreview(preview, {
    fetch: async () => ({ ok: true, headers: new Map([['content-type', 'text/plain']]) }),
  });
  abortedRead.view.runEffects();
  await Promise.resolve();
  await Promise.resolve();
  abortedRead.view.cleanup();
  resolveRead('late text');
  await flush();
  abortedRead.view.render();
  assert.equal(abortedRead.view.find('pre'), null);

  const abortedFailure = mountPreview(preview, {
    fetch: async () => { throw new Error('late failure'); },
  });
  abortedFailure.view.runEffects();
  abortedFailure.view.cleanup();
  await flush();
  abortedFailure.view.render();
  assert.equal(text(abortedFailure.view.find('output')), 'Loading file…');
});
