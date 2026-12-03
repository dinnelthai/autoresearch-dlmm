import test from 'node:test';
import assert from 'node:assert/strict';
import {diagnosticEvent,sanitizeDiagnosticDetail,classifyErrorReason} from './diagnostic-log.mjs';

test('structured logs reject unstructured secret-bearing details',()=>{
 const x=diagnosticEvent({
  component:'TERMINAL',
  event:'REQUEST',
  status:'FAILED',
  reason:'https://example.com/private-key',
  requestId:'secret',
  stream:'history:secret',
  script:'/tmp/private.mjs',
  durationMs:7
 });
 assert.equal(x.reason,'UNCLASSIFIED');
 assert.equal(x.requestId,null);
 assert.equal(x.stream,null);
 assert.equal(x.script,null);
 assert.equal(x.durationMs,7);
 assert.equal(JSON.stringify(x).includes('private-key'),false);
});

test('sanitizeDiagnosticDetail strips URLs, filesystem paths and inline credentials while preserving failure context',()=>{
 const pool='BGm1tav58oGcsQJehL9WXBFXF7D27vZsKefj4xJKD5Y';
 const e=diagnosticEvent({
  component:'COLLECTOR',
  event:'STREAM_CAPTURE',
  status:'BLOCKED',
  reason:classifyErrorReason(new Error('market snapshot exceeds one RPC request')),
  stream:'market',
  script:'capture-accounts.mjs',
  pool,
  slot:474250000,
  detail:'RPC HTTP 429 from https://mainnet.helius-rpc.com/?api-key=supersecret123 reading /Users/leon/private/config.json api_key=abc999'
 });
 assert.equal(e.reason,'SINGLE_RPC_ACCOUNT_LIMIT_EXCEEDED');
 assert.equal(e.pool,pool);
 assert.equal(e.slot,474250000);
 assert.equal(e.script,'capture-accounts.mjs');
 assert.ok(e.detail.includes('[REDACTED_URL]'));
 assert.ok(e.detail.includes('[REDACTED_PATH]'));
 assert.ok(e.detail.includes('[REDACTED_SECRET]'));
 assert.equal(JSON.stringify(e).includes('supersecret123'),false);
 assert.equal(JSON.stringify(e).includes('/Users/leon'),false);
 assert.equal(JSON.stringify(e).includes('abc999'),false);
 assert.equal(sanitizeDiagnosticDetail('   '),null);
});

test('classifyErrorReason maps common lowercase assertions to actionable codes',()=>{
 assert.equal(classifyErrorReason(new Error('child timeout or output cap')),'CHILD_TIMEOUT_OR_OUTPUT_CAP');
 assert.equal(classifyErrorReason(new Error('child did not return a JSON report')),'CHILD_NON_JSON_EXIT');
 assert.equal(classifyErrorReason(new Error('HTTP 429 rate limited')),'RPC_RATE_LIMITED');
 assert.equal(classifyErrorReason(new Error('METEORA_REFERENCE_QUOTES_PARTIAL')),'METEORA_REFERENCE_QUOTES_PARTIAL');
});
