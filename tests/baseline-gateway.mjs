import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {test} from 'node:test';
import {fileURLToPath} from 'node:url';
import {baselineCall} from '../evals/gateway.mjs';

test('gateway export selects owned roots and never exports credentials or prompts', () => {
  const artifact = {summary:{id:'call',model:'fixed',provider:'cloud',tokens:{in:10,out:2},status:200},
    requestBody:{messages:[{content:'private prompt'}]},
    pipeline:{clientRawRequest:{headers:{Authorization:'Bearer private-key','X-Popot-Session-Id':'child',
      'X-Popot-Root-Session-Id':'root'},body:{messages:[{content:'private prompt'}]}},
      clientResponse:{usage:{total_tokens:13,raw_prompt:'private prompt'}}}};
  assert.equal(baselineCall(artifact,new Set(['other'])),null);
  const exported = baselineCall(artifact,new Set(['root']));
  assert.equal(exported.tokens,13);
  assert.equal(exported.root_session_id,'root');
  assert.ok(!JSON.stringify(exported).includes('private'));
});

test('gateway export preserves unknown usage and provider errors', () => {
  const row=baselineCall({summary:{status:429},pipeline:{clientRawRequest:{headers:[['x-popot-session-id','root']]}}},new Set(['root']));
  assert.equal(row.tokens,null);
  assert.equal(row.error,true);
});

test('gateway export preserves the per-attempt correlation ID', () => {
  const row=baselineCall({summary:{status:200},pipeline:{clientRawRequest:{headers:{
    'x-popot-session-id':'root','x-popot-request-id':'a'.repeat(32)}}}},new Set(['root']));
  assert.equal(row.request_id,'a'.repeat(32));
});

function exportWithFilesystemFixture(reportName) {
  const preload = `
    import fs from 'node:fs';
    import {syncBuiltinESMExports} from 'node:module';
    const root = '/app/data/call_logs';
    const sid = 'a'.repeat(16);
    const missing = () => { throw Object.assign(new Error('Rotated'), {code: 'ENOENT'}); };
    const denied = () => { throw Object.assign(new Error('Read denied'), {code: 'EACCES'}); };
    const readdir = fs.readdirSync, stat = fs.statSync, read = fs.readFileSync;
    fs.readdirSync = (path, ...args) => {
      if (path === root + '/rotated') missing();
      if (path !== root) return readdir(path, ...args);
      if (process.argv[2] === 'unreadable-report-fixture') denied();
      return ['rotated', 'notes.txt', 'missing-stat.json', 'missing-read.json', 'kept.json'].map(
        name => ({name, isDirectory: () => name === 'rotated'}));
    };
    fs.statSync = (path, ...args) => {
      if (path === root + '/notes.txt') denied();
      if (path === root + '/missing-stat.json') missing();
      return path.startsWith(root + '/') ? {mtimeMs: 1000} : stat(path, ...args);
    };
    fs.readFileSync = (path, ...args) => {
      if (path === root + '/missing-read.json') missing();
      if (path === root + '/kept.json') return JSON.stringify({
        summary: {id: 'kept'}, pipeline: {clientRawRequest: {headers: {'x-popot-session-id': sid}}}
      });
      if (path === 'report-fixture' || path === 'unreadable-report-fixture') {
        return JSON.stringify({started_at: new Date(0), results: [{session_id: sid}]});
      }
      return read(path, ...args);
    };
    syncBuiltinESMExports();
  `;
  const script = fileURLToPath(new URL('../evals/gateway.mjs', import.meta.url));
  return spawnSync(process.execPath, ['--import', 'data:text/javascript,' + encodeURIComponent(preload),
    script, reportName], {encoding: 'utf8'});
}

test('gateway export skips unrelated files and survives rotation during the scan', () => {
  const result = exportWithFilesystemFixture('report-fixture');
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(JSON.parse(result.stdout).map(row => row.id), ['kept']);
});

test('gateway export propagates permission failures', () => {
  const result = exportWithFilesystemFixture('unreadable-report-fixture');
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /EACCES/);
});
