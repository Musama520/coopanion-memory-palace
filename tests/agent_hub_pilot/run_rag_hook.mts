/** Only run the repository candidate against the synthetic fixture prepared by test_rag.py. */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync, writeFileSync } from 'node:fs';
import { basename, join } from 'node:path';
import { applyMemoryPalaceHook, pilotConfig } from './candidate.mts';
import { itemText, message } from './protocol_fixture.mts';

const work = process.cwd();
assert.ok(basename(work).startsWith('mp-pilot-rag-'), 'test_rag.py must prepare an isolated work directory');
const { queries, runId, nonce } = JSON.parse(readFileSync(0, 'utf8'));
assert.ok(typeof nonce === 'string' && nonce.length === 32);
assert.equal(readFileSync(join(work, 'fixture-id'), 'utf8'), nonce);
const config = join(work, 'hook.json');
writeFileSync(config, JSON.stringify({
  ...pilotConfig(join(work, 'index')),
  corpus_messages_path: join(work, 'corpus', 'messages.jsonl'),
}), { flag: 'wx' });
process.env.MP_P2_HOOK_CONFIG = config;
const rows = [];
for (const query of queries) {
  const head = message('system', 'AH-PILOT-001 synthetic fixture.', { head: true });
  const input = message('user', query);
  const events: any[] = [];
  const started = performance.now();
  const result = await applyMemoryPalaceHook([head, input], {
    runId, log: { emit: (...args: any[]) => events.push(args[2]) },
  });
  assert.ok(events.every(ev => !ev.event.startsWith('memory_palace_startup')));
  const milliseconds = performance.now() - started;
  const temporary = result.filter((entry: any) => entry.context.ephemeral === true);
  const injectedText = temporary.map((entry: any) => itemText(entry.item)).join('');
  rows.push({
    query, milliseconds, injectedChars: [...injectedText].length, utf16Units: injectedText.length,
    hash: injectedText ? createHash('sha256').update(injectedText).digest('hex') : null,
    placementOK: result.length === 2 + temporary.length && result[0] === head &&
      result.at(-1) === input && (temporary.length === 0 || (temporary.length === 1 && result[1] === temporary[0])),
    ephemeralCount: temporary.length, event: events.find(ev => ev.event === 'memory_palace_hook')?.data ?? null,
  });
}
process.stdout.write(JSON.stringify(rows));
