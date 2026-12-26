/** Load the exact new-file hunk in this checkout. No host installation or external module path. */
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import { fileURLToPath } from 'node:url';

export const repo = fileURLToPath(new URL('../../', import.meta.url));

export function candidateSource(name: 'memory_palace_hook.ts' | 'memory_palace_hook.test.ts') {
  const patch = readFileSync(new URL('../../patches/coopanion-context-hook.patch', import.meta.url), 'utf8');
  const path = 'src/core/' + name;
  const parts = patch.replace(/\r\n/g, '\n').split(/^diff --git /m)
    .filter(part => part.startsWith(`a/${path} b/${path}\n`));
  assert.equal(parts.length, 1, 'expected one candidate file in the patch');
  const lines = parts[0].trimEnd().split('\n');
  const hunk = lines.findIndex(line => line.startsWith('@@ '));
  const count = /^@@ -0,0 \+1,(\d+) @@$/.exec(lines[hunk]);
  const hash = /^index 0+\.\.([\da-f]+)$/m.exec(parts[0]);
  assert.ok(count && hash && lines[hunk - 1] === '+++ b/' + path, 'expected a complete new-file hunk');
  const additions = lines.slice(hunk + 1);
  assert.equal(additions.length, Number(count[1]));
  assert.ok(additions.every(line => line.startsWith('+')));
  const source = additions.map(line => line.slice(1)).join('\n') + '\n';
  const oid = createHash('sha1').update('blob ' + Buffer.byteLength(source) + '\0').update(source).digest('hex');
  assert.ok(oid.startsWith(hash[1]), 'candidate bytes differ from the patch blob id');
  return source;
}

const protocol = new URL('./protocol_fixture.mts', import.meta.url).href;
const js = stripTypeScriptTypes(candidateSource('memory_palace_hook.ts'))
  .replace("'../protocol/open-responses/context.ts'", JSON.stringify(protocol))
  .replace("'./markers.ts'", JSON.stringify(protocol));
export const { applyMemoryPalaceHook, checkMemoryPalaceRequest, prepareMemoryPalaceTools, observeMemoryPalaceResponse } = await import('data:text/javascript;base64,' + Buffer.from(js).toString('base64'));

export function pilotConfig(store: string, window = {
  recent_window_turns: 10, prune_chunk_size: 6, always_prune: true,
}) {
  return {
    enabled: true, repo_root: repo, store_root: store, python_exe: 'python',
    recent_window_turns: window.recent_window_turns, prune_chunk_size: window.prune_chunk_size,
    always_prune: window.always_prune, max_injection_chars: 1500,
    relevance_threshold: 6, top_k: 3, timeout_ms: 1500,
    startup_incremental_index: false,
  };
}
