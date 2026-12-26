// Executed via stdin under the host loader chain, with an isolated probe config.
// No app bootstrap, real store, model client or transport is constructed.
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import { resolve } from 'node:path';

const fromHost = path => import(pathToFileURL(resolve('build/cortico/src', path)).href);
await fromHost('extensions/runtime.ts');
const { MainLoop } = await fromHost('core/loop.ts');
assert.equal(typeof (await fromHost('core/memory_palace_hook.ts')).observeMemoryPalaceResponse, 'function');
const lookup = (await fromHost('core/memory_palace_hook.ts')).MEMORY_SEARCH_SCHEMA;
assert.equal(lookup.name, 'memory_search');
assert.deepEqual(lookup.tags, ['read']);
assert.equal((await import('cortico/core/loop.ts')).MainLoop, MainLoop);
const { message, inputItem } = await fromHost('protocol/open-responses/context.ts');

async function exercise(hard) {
  const native = Array.from({ length: 16 }, (_, i) => [
    message('user', 'probe ' + i), message('assistant', 'ok'),
  ]).flat().slice(0, -1);
  const original = JSON.stringify(native);
  const tools = [
    { name: 'agenda_list', description: "List every entry in the shared schedule: id, schedule (cron expr, repeat interval, or one-shot time), prompt, who asked for it, enabled flag, and next fire time (or expiry note for a one-shot). An empty table returns usage hints.",
      parameters: { type: 'object', properties: {} }, tags: ['read'] },
    { name: 'probe_custom', description: 'Keep exact.', tags: ['write'], parameters: {
      type: 'object', properties: { key: { type: 'string', enum: ['a','b'] } },
      required: ['key'], additionalProperties: false,
    } },
  ];
  const before = JSON.stringify(tools);
  const requests = [];
  const checks = [];
  let handoffs = 0;
  const noop = () => {};
  const fake = {
    d: {
      context: { hardTokens: () => hard }, spec: () => ({ model: 'probe' }),
      decl: { id: 'probe', rounds: () => ({ hard: 1 }) },
      log: { emit: (_level, _text, event) => {
        if (event.event === 'memory_palace_request') checks.push(event.data);
      }, warn: noop, error: noop },
      llm: { respond: (body, options) => {
        requests.push({ body, context: options.context });
        throw new Error('synthetic stop');
      } },
    },
    active: () => true, roundSeq: 0, shutdown: new AbortController(),
    getToolSchemas: () => tools, outboundMessages: () => native, inputSources: () => ({}),
    requestContextHandoff: () => { handoffs++; return true; },
    finishTurn: noop, tapAbort: noop, enterPhase: noop, noteStalled: noop, recordFailedUsage: noop,
  };
  await MainLoop.prototype.roundsInScope.call(fake, 1);
  assert.equal(original, JSON.stringify(native));
  assert.equal(checks.length, 1);
  assert.equal(checks[0].mode, 'active');
  assert.equal(checks[0].toolCount, 2);
  assert.equal(checks[0].compactedTools, 1);
  assert.ok(checks[0].toolTokensSaved > 0);
  assert.equal(JSON.stringify(tools), before);
  assert.equal(checks[0].blocked, hard === 1);
  if (hard === 1) {
    assert.equal(requests.length, 0);
    assert.equal(handoffs, 0);
  } else {
    assert.equal(handoffs, 1);
    assert.equal(requests.length, 1);
    assert.deepEqual(requests[0].context, native.slice(12));
    const { body, context } = requests[0];
    assert.equal(body.input.length, 19);
    assert.deepEqual(body.input, context.map(inputItem));
    assert.ok(body.tools[0].description.length < tools[0].description.length);
    assert.equal(body.tools[1].description, tools[1].description);
    assert.deepEqual(body.tools.map(t => t.name), tools.map(t => t.name));
    assert.deepEqual(body.tools.map(t => t.parameters), tools.map(t => t.parameters));
  }
}
await exercise(64000);
await exercise(1);
process.stdout.write('MP_RUNTIME_OK\n');
