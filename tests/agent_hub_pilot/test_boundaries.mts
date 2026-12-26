import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import test from 'node:test';
import { applyMemoryPalaceHook, checkMemoryPalaceRequest, prepareMemoryPalaceTools, observeMemoryPalaceResponse, repo, pilotConfig } from './candidate.mts';
import { validatePairing, itemText, message, record, functionCall, functionResult } from './protocol_fixture.mts';

// Every invocation gets a fresh private child. No installed Hook or production config.
const work = mkdtempSync(resolve(process.env.AH_PILOT_WORK || tmpdir(), 'mp-pilot-bounds-'));
const childEnv = {
  PATH: process.env.PATH, SystemRoot: process.env.SystemRoot, PATHEXT: process.env.PATHEXT,
  TEMP: work, TMP: work, PYTHONUTF8: '1', PYTHONDONTWRITEBYTECODE: '1',
};

// The Hook starts Python with the inherited environment. Limit it to this fixture
// for each invocation, including when running this suite from a configured shell.
async function runFixture(config: string, records: any[], options: object) {
  const previous = process.env;
  try {
    process.env = { ...childEnv, MP_P2_HOOK_CONFIG: config };
    return await applyMemoryPalaceHook(records, options);
  } finally {
    process.env = previous;
  }
}

const settings = { recent_window_turns: 10, prune_chunk_size: 6, always_prune: true };
const head = named(message('system', 'AH-PILOT-001 synthetic fixture.', { head: true }), 'system-head');

function named(entry: any, id: string) {
  entry.item.id = id;
  return entry;
}

function say(round: number, role: 'user' | 'assistant', text: string, context = {}) {
  return named(message(role, text, context), `r${round}-${role}`);
}

function pairs(records: any[]) {
  const byCall = new Map<string, string[]>();
  for (const { item } of records) {
    if (item.type !== 'function_call' && item.type !== 'function_call_output') continue;
    const items = byCall.get(item.call_id) ?? [];
    items.push(`${item.type}:${item.id}`);
    byCall.set(item.call_id, items);
  }
  return Object.fromEntries(byCall);
}

function eventFrame(cursor: number, type: string, text: string, tags?: string[]) {
  const call = `evf_${cursor}`;
  const header = '[1 new event]\n';
  const event = {
    cursor, ts: '2099-01-01T00:00:00Z', type,
    source: type === 'gaming.observation' ? 'gaming' : 'console',
    start: header.length, chars: text.length, ...(tags ? { tags } : {}),
  };
  return [
    named(functionCall(call, 'external_event_frame', '{}'), `${call}-call`),
    named(functionResult(call, header + text, { frame: { events: [event] } }), `${call}-output`),
  ];
}

function configFor(name: string, active = settings, snapshot?: { store: string; corpus: string }) {
  const path = join(work, name + '.json');
  writeFileSync(path, JSON.stringify({
    ...pilotConfig(snapshot?.store ?? join(work, 'uncreated-synthetic-store'), active),
    ...(snapshot ? { corpus_messages_path: join(snapshot.corpus, 'messages.jsonl') } : {}),
  }), { flag: 'wx' });
  return path;
}

// Count only records cut at the turn boundary. An older reasoning item or
// observation folded *inside* the retained window never advances this counter.
async function measure(config: string, records: any[], prunedRecords: number, runId?: string) {
  const original = JSON.stringify(records);
  const events: { event: string; data: { prunedRecords: number; injectedChars: number } }[] = [];
  assert.deepEqual(validatePairing(records), []);
  const result = await runFixture(config, records, {
    runId, log: { emit: (...args: any[]) => events.push(args[2]) },
  });
  assert.equal(JSON.stringify(records), original, 'Hook mutated the original input');
  assert.deepEqual(validatePairing(result), []);
  assert.ok(events.every(ev => !ev.event.startsWith('memory_palace_startup')));
  const hook = events.filter(ev => ev.event === 'memory_palace_hook');
  const injected = result.filter((entry: any) => entry.context.ephemeral);
  assert.equal(hook.length, prunedRecords || injected.length ? 1 : 0);
  assert.equal(hook[0]?.data.prunedRecords ?? 0, prunedRecords);
  assert.equal(hook[0]?.data.injectedChars ?? 0,
    injected.reduce((n: number, entry: any) => n + [...itemText(entry.item)].length, 0));
  return result;
}

test('T1 observations cannot displace dialogue, last or consecutive active frames', async () => {
  const config = configFor('t1');
  for (const rounds of [10, 15]) {
    const chat = [head, ...Array.from({ length: rounds }, (_, i) => [
      say(i + 1, 'user', `Synthetic dialogue question ${i + 1}`),
      say(i + 1, 'assistant', `Synthetic dialogue answer ${i + 1}`),
    ]).flat()];
    assert.deepEqual(await measure(config, chat, 0), chat);
    for (const responded of [false, true]) {
      for (const tagged of [false, true]) {
        const observations = Array.from({ length: 15 }, (_, i) => {
          const cursor = 1001 + i;
          const frame = eventFrame(cursor, 'gaming.observation', `Synthetic screen observation ${i + 1}`,
            tagged ? ['snapshot'] : undefined);
          return responded ? [...frame, named(message('assistant', `Synthetic observation response ${i + 1}`,
            { responseId: `observation-response-${i + 1}`, responseStatus: 'completed' }), `obs-${cursor}-assistant`)] : frame;
        });
        // Unanswered frames form one live input. A response followed by another
        // frame makes the previous observation turn eligible for folding.
        const active = responded ? observations.at(-1)! : observations.flat();
        const result = await measure(config, [...chat, ...observations.flat()], 0);
        assert.deepEqual(result, [...chat, ...active], JSON.stringify({ rounds, responded, tagged }));
      }
    }
  }
});

test('T1 preserves incomplete observations and reasoning while folding later completed history', async () => {
  const unfinished = [
    ...eventFrame(1101, 'gaming.observation', 'Unfinished observation'),
    named(record({ type: 'reasoning', summary: [] }, { responseStatus: 'in_progress' }), 'unfinished'),
  ];
  const completed = [...eventFrame(1102, 'gaming.observation', 'Old observation'), say(2, 'assistant', 'Done')];
  const active = [...eventFrame(1103, 'gaming.observation', 'Latest observation'),
    named(record({ type: 'reasoning', summary: [] }), 'live')];
  const result = await measure(configFor('t1-incomplete'), [head, ...unfinished, ...completed, ...active], 0);
  assert.deepEqual(result, [head, ...unfinished, ...active]);
});

const topics = new Map([[4, 'A'], [6, 'B'], [8, 'C'], [12, 'D'], [16, 'E']]);

function makeTurns(count: number, crossing: boolean) {
  const turns: any[][] = [];
  for (let round = 1; round <= count; round++) {
    const starts = topics.get(round);
    const follows = topics.get(round - 1);
    const question = starts ? `Introduce the reference object for topic ${starts}.` :
      follows ? 'Is the object you just named safe to carry?' : `Standalone question ${round}.`;
    const model = { responseId: `response-${round}`, responseStatus: 'completed' };
    const reply = starts ? `The object is the synthetic fragile glass sample ${starts}.` :
      follows ? 'Yes, if it is packed appropriately.' : `Standalone answer ${round}.`;
    const turn = crossing && round === 7 ? [
      ...eventFrame(2007, 'console.message', question), named(functionResult('cross-6-7', 'Finished the earlier lookup.'), 'cross-output'),
    ] : [say(round, 'user', question)];
    if (round === 3 || round === 10) {
      turn.push(named(record({ type: 'reasoning', summary: [{ type: 'summary_text', text: 'Synthetic lookup.' }] },
        model), `reasoning-${round}`));
      const calls = round === 3 ? ['single'] : ['parallel-a', 'parallel-b'];
      turn.push(...calls.map(call => named(functionCall(call, 'fixture_lookup', '{}', model), `${call}-call`)),
        ...calls.map(call => named(functionResult(call, 'Synthetic result.'), `${call}-output`)));
    }
    turn.push(say(round, 'assistant', reply, model));
    if (crossing && round === 6) turn.push(named(functionCall('cross-6-7', 'fixture_lookup', '{}', model), 'cross-call'));
    turns.push(turn);
  }
  return turns;
}

const profiles = [
  { name: 't2-default', active: settings, count: 22, crossing: false, gaps: 7 },
  { name: 't2-crossing', active: settings, count: 22, crossing: true, gaps: 1 },
  { name: 't2-4x4', active: { ...settings, recent_window_turns: 4, prune_chunk_size: 4 }, count: 20, crossing: false, gaps: 13 },
];

function expectedDrop(profile: typeof profiles[number], rounds: number) {
  const { recent_window_turns: recent, prune_chunk_size: step } = profile.active;
  const nominal = Math.floor(Math.max(0, rounds - recent) / step) * step;
  // The call from turn 6 returns in turn 7. Retreat one whole turn only
  // when the fixed step would otherwise divide this pair.
  return profile.crossing && nominal === 6 ? 5 : nominal;
}

for (const profile of profiles) {
  test(`T2 ${profile.name} fixed steps preserve complete dialogue and tool pairs`, async () => {
    const turns = makeTurns(profile.count, profile.crossing);
    const config = configFor(profile.name, profile.active);
    for (let rounds = 1; rounds <= profile.count; rounds++) {
      // This prefix ends at the deliberate open call. Check it separately below.
      if (profile.crossing && rounds === 6) continue;
      const drop = expectedDrop(profile, rounds);
      const pruned = turns.slice(0, drop).flat();
      const history = turns.slice(drop, rounds - 1).flat();
      const current = turns[rounds - 1];
      const result = await measure(config, [head, ...pruned, ...history, ...current], pruned.length);
      // Only the historical reasoning at turns 3 and 10 is removable here.
      // Compare the full ordered records, including both halves of every call.
      const visible = history.filter(entry => entry.item.type !== 'reasoning');
      assert.deepEqual(result, [head, ...visible, ...current], `round ${rounds}, dropped ${drop}`);
      assert.deepEqual(pairs(result), pairs([...history, ...current]));
      assert.equal(result.filter((entry: any) => entry.item.role === 'assistant').length, rounds - drop);
    }
  });
}

test('T2 retains the pending call until its cross-turn result arrives', async () => {
  const turns = makeTurns(6, true);
  const history = turns.slice(0, -1).flat();
  const current = turns.at(-1)!;
  const records = [head, ...history, ...current];
  const original = JSON.stringify(records);
  const result = await runFixture(configFor('t2-pending'), records, {});
  assert.equal(JSON.stringify(records), original);
  assert.deepEqual(result, [head, ...history.filter(entry => entry.item.type !== 'reasoning'), ...current]);
  assert.deepEqual(validatePairing(result), ['unanswered: cross-6-7']);
});

// An empty, verified snapshot makes the real bridge available without any
// indexed answers. The only possible source of the missing fact is pruned_turns.
function emptySnapshot() {
  const runs = join(work, 'runs');
  const corpus = join(work, 'corpus');
  const store = join(work, 'index');
  mkdirSync(runs);
  const built = spawnSync('python', [
    '-I', '-B', join(repo, 'scripts', 'phase2', 'incremental_index.py'),
    '--runs-root', runs, '--corpus', corpus, '--store-root', store,
  ], { cwd: repo, env: childEnv, encoding: 'utf8' });
  assert.equal(built.status, 0, built.stderr || String(built.error));
  const report = JSON.parse(built.stdout);
  assert.equal(report.status, 'rebuilt');
  assert.equal(report.message_count, 0);
  assert.equal(report.chunk_count, 0);
  return { store, corpus };
}

let snapshot: ReturnType<typeof emptySnapshot> | undefined;
for (const profile of profiles) {
  // Use the same boundary positions as the structural tests. Replay the
  // unresolved follow-up as a fresh query instead of rewriting an older prefix.
  const turns = makeTurns(profile.count, profile.crossing);
  let gaps = 0;
  for (let rounds = 1; rounds <= profile.count; rounds++) {
    const drop = expectedDrop(profile, rounds);
    const topic = topics.get(drop);
    if (!topic) continue;
    gaps++;
    test(`T2 ${profile.name} round ${rounds} recovers topic ${topic} via pruned_turns`, async () => {
      const config = configFor(`${profile.name}-salvage-${rounds}`, profile.active, snapshot ??= emptySnapshot());
      const pruned = turns.slice(0, drop).flat();
      const history = turns.slice(drop, rounds - 1).flat();
      const [question, answer] = turns[drop - 1];
      const followUp = itemText(history[0].item);
      assert.equal(followUp, 'Is the object you just named safe to carry?');
      const query = say(rounds, 'user', followUp);
      const fact = itemText(answer.item);
      assert.equal(fact, `The object is the synthetic fragile glass sample ${topic}.`);
      assert.ok(!JSON.stringify([...history, query]).includes(fact));

      // With the same surviving turns and no pruned source, nothing can be
      // injected. A hit must preserve this entire prefix byte for byte.
      const runId = 'r-20990101-010000-test';
      const control = await measure(config, [head, ...history, query], 0, runId);
      assert.deepEqual(control, [head, ...history.filter(entry => entry.item.type !== 'reasoning'), query]);
      const result = await measure(config, [head, ...pruned, ...history, query], pruned.length, runId);
      assert.equal(JSON.stringify(result.slice(0, -2)), JSON.stringify(control.slice(0, -1)));
      assert.equal(result.at(-1), query);
      const injection = result.at(-2);
      assert.equal(injection.context.ephemeral, true);
      assert.equal(injection.item.role, 'user');
      const lines = itemText(injection.item).split('\n');
      assert.equal(lines[0], '[本轮前序刚裁对话片段（仅作上下文衔接参考）]');
      assert.equal(lines.at(-1), `- 用户: ${itemText(question.item)}｜助手: ${fact}`);
    });
  }
  assert.equal(gaps, profile.gaps, 'all previous boundary dependencies must be exercised');
}

test('T3 pruned_turns salvages private qq_send, pet_say and console_send replies across turns and excludes group qq_send', async () => {
  const mockRoot = join(work, 't3-salvage-mock');
  const runtimeDir = join(mockRoot, 'phase2', 'runtime');
  mkdirSync(runtimeDir, { recursive: true });
  const capturedPath = join(work, 't3-salvage-captured.json');
  const configPath = join(work, 't3-salvage.json');
  writeFileSync(join(runtimeDir, 'search_bridge.py'), [
    'import json, sys',
    'req = json.loads(sys.stdin.buffer.read().decode("utf-8"))',
    `open(${JSON.stringify(capturedPath)}, "x", encoding="utf-8").write(json.dumps(req, ensure_ascii=False))`,
    'txt = "Salvaged evidence."',
    'print(json.dumps({"ok": True, "fail_open": False, "accepted": True, "dedup_mode": "exact_pointers", "injected_text": txt, "injected_chars": len(txt)}))',
  ].join('\n'), { flag: 'wx' });
  writeFileSync(configPath, JSON.stringify({
    ...pilotConfig(join(work, 't3-salvage-store'), { ...settings, recent_window_turns: 2 }),
    repo_root: mockRoot,
  }), { flag: 'wx' });

  const qqReply = (idKey: string, args: object) => [
    named(functionCall(idKey, 'qq_send', JSON.stringify(args)), `${idKey}-call`),
    named(functionResult(idKey, '[delivered] message_ids=test'), `${idKey}-out`),
  ];
  const petReply = (idKey: string, script: string) => [
    named(functionCall(idKey, 'pet_say', JSON.stringify({ script })), `${idKey}-call`),
    named(functionResult(idKey, '已开始显示'), `${idKey}-out`),
  ];
  const consoleReply = (idKey: string, text: string) => [
    named(functionCall(idKey, 'console_send', JSON.stringify({ text })), `${idKey}-call`),
    named(functionResult(idKey, '[sent]'), `${idKey}-out`),
  ];

  const records = [
    head,
    // Turn 1: QQ 私聊 + qq_send(private:)
    ...eventFrame(3001, 'qq.message', '【QQ私聊 21:01 FixtureUser(QQ:fixture-peer)】：#1 昨天聊的数据库索引选型怎么定的？'),
    ...qqReply('send-1', { to: 'private:fixture-peer', text: '定了用 SQLite FTS5 加 BM25。' }),
    // Turn 2: 桌宠打字 + pet_say（含动作舞台提示）
    ...eventFrame(3002, 'desktop-pet.message', '[21:02] [typed] FixtureUser: 桌宠皮肤配色记一下'),
    ...petReply('send-2', '【得意, 点头】记住了，薄荷绿小猫配色～'),
    // Turn 3: 控制台对话 + console_send
    ...eventFrame(3003, 'console.message', '导出仓库路径在哪？'),
    ...consoleReply('send-3', '在 export/coopanion-memory-palace。'),
    // Turn 4: QQ 群聊发送 + 无目标发送必须严格过滤，且不与下一轮合并
    ...eventFrame(3004, 'qq.message', '【QQ私聊 21:04 FixtureUser(QQ:fixture-peer)】：#4 顺便发个群通知'),
    ...qqReply('send-4-group', { to: 'group:fixture-group', text: '群聊机密公告绝不能混进来' }),
    ...qqReply('send-4-missing', { text: '缺少目标字段绝不能混进来' }),
    // 非对话观测帧及其主动 pet_say：必须整体跳过
    ...eventFrame(3005, 'gaming.observation', '- Playing Minecraft', ['snapshot']),
    ...petReply('send-obs', '【开心】又开 MC 啦～'),
    // Turn 5: 独立私聊轮次（验证不被第 4 轮挤压截断）
    ...eventFrame(3006, 'qq.message', '【QQ私聊 21:06 FixtureUser(QQ:fixture-peer)】：#5 第五轮独立问题'),
    ...qqReply('send-5', { to: 'private:fixture-peer', text: '第五轮私聊答复' }),
    // Turn 6: 同轮连续两次私聊 qq_send 分段合并
    ...eventFrame(3007, 'qq.message', '【QQ私聊 21:07 FixtureUser(QQ:fixture-peer)】：#6 第六轮分段测试'),
    ...qqReply('send-6a', { to: 'private:fixture-peer', text: '第一段答复' }),
    ...qqReply('send-6b', { to: 'private:fixture-peer', text: '第二段答复' }),
    // 保留窗口 2 轮（Turn 7 & Turn 8）
    ...eventFrame(3008, 'qq.message', '【QQ私聊 21:08 FixtureUser(QQ:fixture-peer)】：#7 近期保留轮次'),
    ...qqReply('send-7', { to: 'private:fixture-peer', text: '近期保留回复' }),
    ...eventFrame(3009, 'qq.message', '【QQ私聊 21:09 FixtureUser(QQ:fixture-peer)】：#8 刚才定的索引选型和配色是什么？'),
  ];

  const result = await runFixture(configPath, records, { runId: 'r-t3-salvage' });
  assert.deepEqual(validatePairing(result), []);

  const captured = JSON.parse(readFileSync(capturedPath, 'utf8'));
  // Pass the captured evidence through the same receipt parser used in real searches.
  const normalized = spawnSync('python', ['-B', '-c', [
    'import json,sys',
    'sys.path.insert(0,"src")',
    'from phase2.runtime.search_bridge import _pruned_turns',
    'print(json.dumps([dict(user=u,assistant=a) for u,a in _pruned_turns(json.load(sys.stdin))]))',
  ].join('\n')], { cwd: repo, input: JSON.stringify(captured), env: childEnv, encoding: 'utf8' });
  assert.equal(normalized.status, 0, normalized.stderr);
  const prunedTurns = JSON.parse(normalized.stdout);
  assert.deepEqual(prunedTurns, [
    { user: '昨天聊的数据库索引选型怎么定的？', assistant: '【QQ 已受理，未核实送达】定了用 SQLite FTS5 加 BM25。' },
    { user: '桌宠皮肤配色记一下', assistant: '记住了，薄荷绿小猫配色～' },
    { user: '导出仓库路径在哪？', assistant: '在 export/coopanion-memory-palace。' },
    { user: '顺便发个群通知', assistant: '' },
    { user: '第五轮独立问题', assistant: '【QQ 已受理，未核实送达】第五轮私聊答复' },
    { user: '第六轮分段测试', assistant: '【QQ 已受理，未核实送达】第一段答复\n【QQ 已受理，未核实送达】第二段答复' },
  ]);
  const serialized = JSON.stringify(prunedTurns);
  assert.ok(!serialized.includes('群聊机密公告绝不能混进来'));
  assert.ok(!serialized.includes('缺少目标字段绝不能混进来'));
  assert.ok(!serialized.includes('又开 MC 啦'));
});

function guardConfig(name: string, overrides: Record<string, unknown>) {
  const path = join(work, name + '.json');
  writeFileSync(path, JSON.stringify({
    ...pilotConfig(join(work, 'uncreated-guard-store'), settings),
    ...overrides,
  }), { flag: 'wx' });
  return path;
}

function dialogueRecords(rounds: number, opts: { userText?: (i: number) => string; imageRounds?: Set<number> } = {}) {
  const out: any[] = [head];
  for (let i = 1; i <= rounds; i++) {
    const text = opts.userText ? opts.userText(i) : `Guard dialogue question ${i}`;
    if (opts.imageRounds?.has(i)) {
      const entry = record({
        type: 'message',
        role: 'user',
        id: `guard-r${i}-user`,
        status: 'completed',
        content: [
          { type: 'input_text', text },
          { type: 'input_image', image_url: 'data:image/png;base64,synthetic' },
        ],
      });
      out.push(entry);
    } else {
      out.push(say(i, 'user', text));
    }
    if (i < rounds) out.push(say(i, 'assistant', `Guard dialogue answer ${i}`));
  }
  return out;
}

test('T4 session guard does not call requestHandoff when below both limits', async () => {
  const config = guardConfig('t4-below-limits', { max_session_records: 100, max_native_tokens: 50_000 });
  const records = dialogueRecords(16);
  const events: any[] = [];
  let handoffCalls = 0;
  const result = await runFixture(config, records, {
    log: { emit: (...args: any[]) => events.push(args[2]) },
    requestHandoff: () => { handoffCalls++; return true; },
  });
  assert.equal(handoffCalls, 0);
  assert.equal(events.filter(e => e?.event === 'memory_palace_session_guard').length, 0);
  assert.deepEqual(validatePairing(result), []);
  // 16 turns (recent=10, step=6) still drops the oldest 6 turns (12 records).
  assert.equal(result.length, records.length - 12);
});

test('T4 session guard triggers on max_session_records when prunedRecords > 0 and still returns pruned request', async () => {
  const config = guardConfig('t4-over-records', { max_session_records: 20, max_native_tokens: 50_000 });
  const records = dialogueRecords(16);
  const events: any[] = [];
  let handoffCalls = 0;
  const result = await runFixture(config, records, {
    log: { emit: (...args: any[]) => events.push(args[2]) },
    requestHandoff: () => { handoffCalls++; return true; },
  });
  assert.equal(handoffCalls, 1);
  const guardEvents = events.filter(e => e?.event === 'memory_palace_session_guard');
  assert.equal(guardEvents.length, 1);
  assert.deepEqual(guardEvents[0].data, {
    nativeRecords: records.length,
    prunedRecords: 12,
    maxSessionRecords: 20,
    maxNativeTokens: 50_000,
  });
  assert.deepEqual(validatePairing(result), []);
  assert.deepEqual(result, [head, ...records.slice(13)]);
});

test('T4 session guard triggers on max_native_tokens via long text or input_image parts', async () => {
  // Long CJK + ASCII text exceeds max_native_tokens while record count stays below max_session_records.
  const textConfig = guardConfig('t4-over-tokens-text', { max_session_records: 500, max_native_tokens: 1000 });
  const longRecords = dialogueRecords(16, { userText: i => `轮次${i} ` + '记忆'.repeat(150) });
  const textEvents: any[] = [];
  let textCalls = 0;
  const textResult = await runFixture(textConfig, longRecords, {
    log: { emit: (...args: any[]) => textEvents.push(args[2]) },
    requestHandoff: () => { textCalls++; return true; },
  });
  assert.equal(textCalls, 1);
  const textGuard = textEvents.filter(e => e?.event === 'memory_palace_session_guard');
  assert.equal(textGuard.length, 1);
  assert.ok(textGuard[0].data.estimatedNativeTokens > 1000);
  assert.equal(textGuard[0].data.prunedRecords, 12);
  assert.deepEqual(textResult, [head, ...longRecords.slice(13)]);

  // input_image content parts add estimated tokens (1200 per image) and trigger the guard.
  const imgConfig = guardConfig('t4-over-tokens-image', { max_session_records: 500, max_native_tokens: 1000 });
  const imgRecords = dialogueRecords(16, { imageRounds: new Set([2]) });
  const imgEvents: any[] = [];
  let imgCalls = 0;
  const imgResult = await runFixture(imgConfig, imgRecords, {
    log: { emit: (...args: any[]) => imgEvents.push(args[2]) },
    requestHandoff: () => { imgCalls++; return true; },
  });
  assert.equal(imgCalls, 1);
  const imgGuard = imgEvents.filter(e => e?.event === 'memory_palace_session_guard');
  assert.equal(imgGuard.length, 1);
  assert.ok(imgGuard[0].data.estimatedNativeTokens > 1000);
  assert.deepEqual(imgResult, [head, ...imgRecords.slice(13)]);
});

test('T4 session guard never hands off unchanged history', async () => {
  const config = guardConfig('t4-no-prune', { max_session_records: 1, max_native_tokens: 1 });
  const records = dialogueRecords(10);
  const events: any[] = [];
  let handoffCalls = 0;
  const result = await runFixture(config, records, {
    log: { emit: (...args: any[]) => events.push(args[2]) },
    requestHandoff: () => { handoffCalls++; return true; },
  });
  assert.equal(handoffCalls, 0);
  assert.equal(events.filter(e => e?.event === 'memory_palace_session_guard').length, 0);
  assert.deepEqual(result, records);
});

test('T4 session guard is disabled when both limits are zero', async () => {
  const config = guardConfig('t4-disabled', { max_session_records: 0, max_native_tokens: 0 });
  const records = dialogueRecords(16);
  const events: any[] = [];
  let handoffCalls = 0;
  const result = await runFixture(config, records, {
    log: { emit: (...args: any[]) => events.push(args[2]) },
    requestHandoff: () => { handoffCalls++; return true; },
  });
  assert.equal(handoffCalls, 0);
  assert.equal(events.filter(e => e?.event === 'memory_palace_session_guard').length, 0);
  assert.deepEqual(result, [head, ...records.slice(13)]);
});

test('T4 requestHandoff returning false suppresses duplicate session guard log', async () => {
  const config = guardConfig('t4-handoff-false', { max_session_records: 10, max_native_tokens: 50_000 });
  const records = dialogueRecords(16);
  const events: any[] = [];
  let handoffCalls = 0;
  const result = await runFixture(config, records, {
    log: { emit: (...args: any[]) => events.push(args[2]) },
    requestHandoff: () => { handoffCalls++; return false; },
  });
  assert.equal(handoffCalls, 1);
  assert.equal(events.filter(e => e?.event === 'memory_palace_session_guard').length, 0);
  assert.deepEqual(result, [head, ...records.slice(13)]);
});

test('T4 requestHandoff throwing fails open without affecting pruned output', async () => {
  const config = guardConfig('t4-handoff-throw', { max_session_records: 10, max_native_tokens: 50_000 });
  const records = dialogueRecords(16);
  const events: any[] = [];
  let handoffCalls = 0;
  const result = await runFixture(config, records, {
    log: { emit: (...args: any[]) => events.push(args[2]) },
    requestHandoff: () => { handoffCalls++; throw new Error('synthetic handoff failure'); },
  });
  assert.equal(handoffCalls, 1);
  assert.equal(events.filter(e => e?.event === 'memory_palace_session_guard').length, 0);
  assert.deepEqual(validatePairing(result), []);
  assert.deepEqual(result, [head, ...records.slice(13)]);
});

test('T4 invalid guard limits fall back independently while retaining pruning', async () => {
  const records = dialogueRecords(16);
  const cases = [
    { max_session_records: -1 },
    { max_session_records: 1.5 },
    { max_session_records: '10' },
    { max_native_tokens: -1 },
    { max_native_tokens: 2.5 },
    { max_native_tokens: '100' },
  ];
  for (const [idx, overrides] of cases.entries()) {
    const config = guardConfig(`t4-invalid-${idx}`, overrides);
    let handoffCalls = 0;
    const result = await runFixture(config, records, {
      requestHandoff: () => { handoffCalls++; return true; },
    });
    assert.deepEqual(result, [head, ...records.slice(13)], JSON.stringify(overrides));
    assert.equal(handoffCalls, 0, JSON.stringify(overrides));
  }
});

test('T5 completed historical images and image blobs are folded while active turn images stay intact', async () => {
  const config = guardConfig('t5-image-fold', { max_session_records: 500, max_native_tokens: 120_000 });
  const pastUserImg = record({
    type: 'message', role: 'user', id: 'past-img-user', status: 'completed',
    content: [
      { type: 'input_text', text: 'Look at this old photo [blob:img-old]' },
      { type: 'input_image', image_url: 'data:image/png;base64,OLD_INLINE_IMG' },
    ],
  }, {
    blobs: [
      { handle: 'blob:img-old', mime: 'image/png' },
      { handle: 'blob:doc-keep', mime: 'application/pdf' },
    ],
  });
  const pastToolCall = named(functionCall('img-tool-1', 'read_media', '{}'), 'img-tool-1-call');
  const pastToolOut = record({
    type: 'function_call_output', id: 'img-tool-1-out', call_id: 'img-tool-1', status: 'completed',
    output: [
      { type: 'input_text', text: 'tool caption' },
      { type: 'image_url', image_url: { url: 'data:image/jpeg;base64,OLD_TOOL_IMG' } },
    ],
  });
  const pastReply = say(1, 'assistant', 'Saw the old photo.');
  const activeUserImg = record({
    type: 'message', role: 'user', id: 'active-img-user', status: 'completed',
    content: [
      { type: 'input_text', text: 'Now look at this fresh photo [blob:img-new]' },
      { type: 'input_image', image_url: 'data:image/png;base64,LIVE_INLINE_IMG' },
    ],
  }, {
    blobs: [{ handle: 'blob:img-new', mime: 'image/png' }],
  });

  const records = [head, pastUserImg, pastToolCall, pastToolOut, pastReply, activeUserImg];
  const before = JSON.stringify(records);
  const result = await runFixture(config, records, { runId: 'r-t5-images' });
  assert.equal(JSON.stringify(records), before, 'Hook mutated original image records');
  assert.deepEqual(validatePairing(result), []);

  // Completed turn: image blob stripped (non-image PDF blob retained), inline images folded deterministically.
  const foldedUser = result[1];
  assert.deepEqual(foldedUser.context.blobs, [{ handle: 'blob:doc-keep', mime: 'application/pdf' }]);
  assert.deepEqual(foldedUser.item.content, [
    { type: 'input_text', text: 'Look at this old photo [blob:img-old]' },
    { type: 'input_text', text: '[已折叠: 历史图片]' },
  ]);
  const foldedToolOut = result[3];
  assert.deepEqual(foldedToolOut.item.output, [
    { type: 'input_text', text: 'tool caption' },
    { type: 'input_text', text: '[已折叠: 历史图片]' },
  ]);

  // Active turn: live image blob and inline input_image remain completely intact.
  assert.deepEqual(result.at(-1), activeUserImg);

  // Prefix byte-stability: once turn 2 finishes and turn 3 arrives, folded turn 1 stays byte-identical.
  const nextRecords = [...records, say(2, 'assistant', 'Saw the fresh photo.'), say(3, 'user', 'Next question')];
  const nextResult = await runFixture(config, nextRecords, { runId: 'r-t5-images' });
  assert.equal(JSON.stringify(nextResult.slice(0, 5)), JSON.stringify(result.slice(0, 5)));
  assert.equal(nextResult[5].context.blobs, undefined);
  assert.deepEqual(nextResult[5].item.content[1], { type: 'input_text', text: '[已折叠: 历史图片]' });
});

test('T6 independent request ceiling also checks disabled, invalid, throwing and media paths', async () => {
  const records = [head, say(1, 'user', '甲'.repeat(125000))];
  const audit: any = {};
  const view = await runFixture(guardConfig('t6-off', { enabled: false }), records, { audit });
  assert.strictEqual(view, records);
  const entries: any[] = [];
  const ctx = { round: 9, schemas: [], hardTokens: () => null, audit,
    log: { emit: (...args: any[]) => entries.push(args[2]) } };
  assert.equal(checkMemoryPalaceRequest(view, ctx), false);
  assert.equal(entries[0].event, 'memory_palace_request');
  assert.equal(entries[0].data.mode, 'disabled');
  assert.equal(entries[0].data.blocked, true);
  assert.ok(!JSON.stringify(entries).includes('甲'));
  assert.equal(checkMemoryPalaceRequest([head], { ...ctx, hardTokens: () => 200 }), true);
  assert.equal(checkMemoryPalaceRequest([head], { ...ctx, hardTokens: () => 0 }), false);
  assert.equal(checkMemoryPalaceRequest([head], { ...ctx, hardTokens: () => { throw Error(); } }), false);
  assert.equal(checkMemoryPalaceRequest([head], { ...ctx, schemas: [{ description: 'a'.repeat(240000) }] }), false);
  const image = dialogueRecords(1, { imageRounds: new Set([1]) });
  assert.equal(checkMemoryPalaceRequest(image, { ...ctx, hardTokens: () => 1000 }), false);
  assert.equal(checkMemoryPalaceRequest([head, record({ type: 'reasoning', encrypted_content: 'x'.repeat(250000) })], ctx), false);
  const config = guardConfig('t6-invalid', { recent_window_turns: '8', max_request_tokens: 1000000 });
  const invalid: any = {};
  const fallback = await runFixture(config, records, { audit: invalid });
  assert.equal(checkMemoryPalaceRequest(fallback, { ...ctx, audit: invalid }), false);
  assert.equal(invalid.mode, 'invalid_config');
});

test('T6 fold-only guard fires on observations, tools and images, never an unchanged live turn', async () => {
  const config = guardConfig('t6-fold', { max_session_records: 1, always_prune: false });
  for (const rows of [
    [head, ...eventFrame(654, 'gaming.observation', 'old', ['snapshot']), say(1,'assistant','done'), say(2,'user','live')],
    [head, say(1,'user','tool'), functionCall('big','read','{}'), functionResult('big','z'.repeat(3000)), say(2,'user','live')],
    dialogueRecords(2, { imageRounds: new Set([1]) }),
    dialogueRecords(16, { imageRounds: new Set([1]) }),
  ]) {
    const original = JSON.stringify(rows);
    let calls = 0;
    const audit: any = {};
    const result = await runFixture(config, rows, { audit, requestHandoff: () => { calls++; } });
    assert.equal(calls, 1);
    assert.equal(audit.folded, true);
    assert.equal(JSON.stringify(rows), original);
    assert.deepEqual(validatePairing(result), []);
  }
  let calls = 0;
  await runFixture(config, dialogueRecords(16), { requestHandoff: () => { calls++; } });
  assert.equal(calls, 0);
});

test('T6 a broken log cannot reverse pruning, and a configured ceiling cannot raise the host limit', async () => {
  const config = guardConfig('t6-log', { max_native_tokens: '120000', max_request_tokens: 32000 });
  const opts = { audit: {} as any, log: { emit: () => { throw Error('test'); } } };
  const records = dialogueRecords(16);
  assert.deepEqual(await runFixture(config, records, opts), [head, ...records.slice(13)]);
  assert.equal(opts.audit.defaulted, true);
  const view = [head, say(1, 'user', 'a'.repeat(116000))];
  assert.equal(checkMemoryPalaceRequest(view, { ...opts, round: 2, schemas: [], hardTokens: () => 100000 }), false);
  assert.equal(checkMemoryPalaceRequest([head], { ...opts, round: 2, schemas: [], hardTokens: () => 1 }), false);
});

test('T7 only the latest persona handoff survives subsequent turns, mixing and pruning', async () => {
  const config = guardConfig('t7', { recent_window_turns: 2, prune_chunk_size: 1 });
  function note(cursor: number, text: string, mix = false, source = 'persona') {
    const frame = eventFrame(cursor, 'handoff-note', text);
    const output = frame[1];
    const refs = output.context.frame.events;
    refs[0].source = source;
    for (const [type, body] of [['handoff-note', 'second-part'], ...(mix ? [['console.message','live-chat']] : [])]) {
      refs.push({ ...refs[0], cursor: ++cursor, type, start: output.item.output.length + 1, chars: body.length });
      output.item.output += '\n' + body;
    }
    return frame;
  }
  for (const mix of [false, true]) {
    const rows = [head, say(1, 'user', '[system] handoffs/2099-01-01T00-00-00Z.md'), ...note(60,'first-fact',mix)];
    assert.deepEqual(await runFixture(config, rows, {}), rows);
    rows.push(say(1, 'assistant', 'done'), say(2, 'user', 'follow-up'));
    for (let i = 2; i <= 5; i++) {
      const before = JSON.stringify(rows);
      const view = await runFixture(config, rows, {});
      assert.equal(JSON.stringify(rows), before);
      assert.deepEqual(validatePairing(view), []);
      const text = view.map((e: any) => itemText(e.item)).join('\n');
      for (const word of ['first-fact','second-part','handoffs/2099-01-01T00-00-00Z.md']) {
        assert.equal(text.split(word).length - 1, 1, word);
      }
      if (mix && i === 2) assert.match(text, /live-chat/);
      rows.push(say(i,'assistant','done'), say(i+1,'user','next'));
    }
    rows.push(say(7,'assistant','done'), ...note(70,'second-fact'), say(8,'assistant','done'),
      ...note(80,'fake-note',false,'untrusted'), say(9,'assistant','done'), say(10,'user','follow-up'));
    const after = JSON.stringify(await runFixture(config, rows, {}));
    assert.match(after, /second-fact/);
    assert.doesNotMatch(after, /first-fact|fake-note/);
  }
});

test('T7 confirmed segments only, unknown and interrupted sends cannot become answers', async () => {
  const snap = snapshot ??= emptySnapshot();
  const cfg = configFor('t7-receipts', settings, snap);
  for (const [receipt, expected] of [
    ['[tool failed] synthetic', false], ['[not executed: interrupted by a new event]', false],
    ['已发送', false], ['unconfirmed', false], ['[partial 1/2] message_ids=synthetic', true],
    ['[partial 1/2]', false],
    ['[tool failed] 未能发送（编号 fixture）到 测试：已向 测试 发送 1/2 段（message_id: 11）', true],
    ['[tool failed] 已发送（编号 fixture）到 测试：已向 测试 发送 2/2 段（message_id: 11,22）', false],
  ] as const) {
    const rows = dialogueRecords(16);
    rows.splice(12, 1, functionCall('q6', 'qq_send', JSON.stringify({
      to: 'private:fixture', text: 'SHOWN_ONLY\nNEVER_SHOWN',
    })), functionResult('q6', receipt));
    rows[rows.length-1] = say(16,'user','刚才说的是什么？');
    const view = await runFixture(cfg, rows, { runId: 'r-20990101-010000-test' });
    const answers = JSON.stringify(view.filter((e: any) => e.context.ephemeral));
    assert.equal(answers.includes('SHOWN_ONLY'), expected, receipt);
    assert.ok(!answers.includes('NEVER_SHOWN'), receipt);
  }
});

test('T6 disabling retrieval keeps an explicit smaller input cap', async () => {
  const config = guardConfig('t6-off-cap', { enabled: false, max_request_tokens: 128 });
  const audit: any = {};
  const records = [head, say(1, 'user', 'test'.repeat(200))];
  const view = await runFixture(config, records, { audit });
  assert.equal(checkMemoryPalaceRequest(view, { round: 1, schemas: [], hardTokens: () => null, audit }), false);
});

test('T8 Calendar and one-way Markdown reach only a verified turn; audit has fixed codes', async () => {
  const root = mkdtempSync(join(work, 'calendar-'));
  const memory = join(root, 'memory');
  const runs = join(root, 'runs');
  const run = join(runs, 'r-20250304-230000-demo');
  const corpus = join(root, 'corpus');
  const store = join(root, 'store');
  const cfg = join(root, 'settings.json');
  mkdirSync(memory);
  mkdirSync(run, { recursive: true });
  writeFileSync(join(memory, 'station.md'), '琥珀观测站的滤光片编号 MAG7。');
  const owner = 'private:demo';
  writeFileSync(join(run, 'events.jsonl'), JSON.stringify({
    source: 'qqbot', type: 'qq.message', origin: 'external', senderKey: owner,
    ts: '2025-03-04T16:00:01Z', text: '青色纸鹤限定样本', cursor: 2,
  }) + '\n');
  writeFileSync(cfg, JSON.stringify({
    ...pilotConfig(store), private_peer: owner, corpus_root: corpus,
    workspace_markdown: { root: memory, files: ['station.md'] },
  }));
  const build = spawnSync('python', ['-I', '-B', join(repo, 'scripts', 'phase2', 'incremental_index.py'),
    '--runs-root', runs, '--corpus', corpus, '--store-root', store, '--profile', cfg],
    { cwd: repo, env: childEnv, encoding: 'utf8' });
  assert.equal(build.status, 0, build.stderr);
  for (const [q, code, expected, peer] of [
    ['我 2025.3.5 日回你的第一句是什么', 'date_ordinal', '青色纸鹤', owner],
    ['我 2025.3.5 日回你的第二句是什么', 'date_no_match', '', owner],
    ['之前聊过的琥珀观测站滤光片是什么？', 'workspace_note', 'MAG7', owner],
    ['之前聊过的琥珀观测站滤光片是什么？', 'unverified_event', '', 'private:other'],
    ['我 2025.3.5 日回你的第一句是什么', 'unverified_event', '', 'private:other'],
  ]) {
    const frame = eventFrame(909, 'qq.message', q);
    const ref = frame[1].context.frame.events[0];
    ref.source = 'qqbot';
    const audit: any = {}, logs: any[] = [];
    const log = { emit: (...args: any[]) => logs.push(args[2]) };
    const view = await runFixture(cfg, [head, ...frame], {
      audit, log, store: { get: () => ({ ...ref, senderKey: peer }) }, runId: 'r-20250306-080000-test',
    });
    assert.equal(checkMemoryPalaceRequest(view, { round: 8, schemas: [], hardTokens: () => null, audit, log }), true);
    assert.deepEqual(validatePairing(view), []);
    const injected = view.filter((r: any) => r.context.ephemeral).map((r: any) => itemText(r.item)).join('');
    if (expected) assert.ok(injected.includes(expected), code);
    else assert.equal(injected, '');
    const request = logs.find(r => r.event === 'memory_palace_request').data;
    assert.equal(request.retrievalReason, code);
    assert.doesNotMatch(JSON.stringify(logs), /MAG7|纸鹤|观测站|第一句|private:|station\.md|2025/);
  }
});

test('v024: shorten only a recognized description, preserving tool identity, order, pairing and constraints', async () => {
  // Public, static agenda 0.2.3 string. Never use a user session as a fixture.
  const original = "List every entry in the shared schedule: id, schedule (cron expr, repeat interval, or one-shot time), prompt, who asked for it, enabled flag, and next fire time (or expiry note for a one-shot). An empty table returns usage hints.";
  const parameters = Object.freeze({ type: 'object', properties: Object.freeze({}), additionalProperties: false });
  const schemas = Object.freeze([
    Object.freeze({ name: 'agenda_list', description: original, parameters, tags: ['read'] }),
    Object.freeze({ name: 'unknown_tool', description: original, parameters, tags: ['other'] }),
    Object.freeze({ name: 'qq_send', description: 'KEEP_PRIVATE_GUARD', tags: ['speak'], parameters: {
      type: 'object', properties: { to: { type: 'string' }, text: { type: 'string' }},
      required: ['to','text'], additionalProperties: false,
    }}),
  ]);
  const base = JSON.stringify(schemas);
  const raw = [head, say(1,'user','past'), functionCall('x','lookup','{}'), functionResult('x','CONFIDENTIAL'),
    say(1,'assistant','done'), say(2,'user','current')];
  const pristine = JSON.stringify(raw);
  const requests: any[] = [];
  for (const [n,field,active] of [
    ['default',{},true], ['explicit',{ compact_tool_descriptions: true },true],
    ['full',{compact_tool_descriptions:false},false], ['invalid',{compact_tool_descriptions:'true'},false],
    ['off',{enabled:false},false],
  ] as const) {
    const config = guardConfig('compact-'+n,field);
    const audit:any = {};
    const view = await runFixture(config,raw,{audit});
    assert.equal(typeof prepareMemoryPalaceTools, 'function', 'missing tool preparation');
    const tools = prepareMemoryPalaceTools(schemas,audit);
    assert.deepEqual(tools.map((t:any)=>t.name),schemas.map(t=>t.name));
    assert.equal(tools[0].description.length < original.length,active);
    if (active) assert.match(tools[0].description,/schedule/i);
    else assert.deepEqual(tools,schemas);
    tools.forEach((t:any,i:number) => {
      assert.strictEqual(t.parameters,schemas[i].parameters);
      assert.deepEqual({...t,description:schemas[i].description},schemas[i]);
    });
    assert.strictEqual(tools[1],schemas[1]);
    assert.strictEqual(tools[2],schemas[2]);
    assert.equal(JSON.stringify(schemas),base);
    assert.deepEqual(prepareMemoryPalaceTools(schemas,audit),tools);
    assert.deepEqual(validatePairing(view),[]);
    assert.equal(JSON.stringify(raw),pristine);
    const logs:any[]=[];
    const options={round:7,schemas:tools,hardTokens:()=>64000,audit,log:{emit:(...args:any[])=>logs.push(args[2])}};
    assert.equal(checkMemoryPalaceRequest(view,options),true);
    const info=logs.find(e=>e.event==='memory_palace_request').data;
    assert.equal(info.compactedTools,active?1:0);
    assert.equal(info.toolCount,schemas.length);
    assert.equal(info.toolTokensSaved>0,active);
    assert.equal(Object.values(info.inputParts).reduce((a:any,x:any)=>a+x,0),info.estimatedInput);
    assert.ok(info.inputParts.system>0 && info.inputParts.tools>0);
    if(n==='default') assert.ok(info.inputParts.history>0 && info.inputParts.current>0);
    for(const forbidden of ['CONFIDENTIAL','agenda_list','KEEP_PRIVATE_GUARD','unknown_tool','past','current secret'])
      assert.ok(!JSON.stringify(logs).includes(forbidden));
    requests.push({view,tools,info});
    const changed=[{...schemas[0],description:original+' EXTRA RULE'}];
    assert.deepEqual(prepareMemoryPalaceTools(changed,audit),changed);
  }
  assert.deepEqual(requests[0].view,requests[2].view);
  assert.ok(requests[0].info.estimatedInput<requests[2].info.estimatedInput);
  assert.ok(checkMemoryPalaceRequest(requests[0].view,{round:1,schemas:requests[0].tools,
    audit:{},hardTokens:()=>requests[0].info.estimatedInput}));
  assert.ok(!checkMemoryPalaceRequest(requests[0].view,{round:1,schemas:requests[2].tools,
    audit:{},hardTokens:()=>requests[0].info.estimatedInput}));
});

test('v024: narrow classification of handoff and injected memory, with no content in metrics', () => {
  const r = [head, message('user','SEALED NOTE',{ephemeral:true}), say(1,'user','earlier'),
    message('user','SEALED MEMORY',{ephemeral:true}), say(2,'user','active')];
  const log:any[] = [];
  const audit = {mode:'active',currentRecords:1,handoffIndex:1,injectedChars:13};
  const ok=checkMemoryPalaceRequest(r,{round:3,schemas:[],audit,hardTokens:()=>64000,
    log:{emit:(...a:any[])=>log.push(a[2])}});
  assert.ok(ok);
  const d=log[0].data;
  assert.ok(d.inputParts, 'per-request numeric breakdown missing');
  for (const key of ['system','current','history','memory','handoff'])
    assert.ok(d.inputParts[key]>0,key);
  assert.equal(d.inputParts.other,0);
  assert.equal(Object.values(d.inputParts).reduce((a:any,x:any)=>a+x,0),d.estimatedInput);
  assert.ok(!JSON.stringify(log).includes('SEALED'));
});


// One-round synthetic peers. The fake bridge has no data, RPC or real tools.
const probeSchemas = [
  {name:'agenda_list',description:"List every entry in the shared schedule: id, schedule (cron expr, repeat interval, or one-shot time), prompt, who asked for it, enabled flag, and next fire time (or expiry note for a one-shot). An empty table returns usage hints.",parameters:{type:'object',properties:{}},tags:['read']},
  ...['qq_send','pet_say','end_turn'].map(name=>({name,description:'unchanged',parameters:{type:'object',properties:{}}})),
];
let runNumber = 0;
function privateFixture(overrides: Record<string,unknown> = {}, bridgeReason='no_specific_term_in_corpus') {
  const id = ++runNumber;
  const dir = join(work,'sim25-'+id);
  mkdirSync(join(dir,'phase2/runtime'),{recursive:true});
  const hit=bridgeReason==='date_ordinal'||bridgeReason==='pruned_turn_salvage';
  const answer={ok:true,accepted:hit,fail_open:false,reason:bridgeReason,dedup_mode:'exact_pointers',
    ...(hit?{injected_text:'SYNTHETIC_MEMORY',injected_chars:16}:{})};
  writeFileSync(join(dir,'phase2/runtime/search_bridge.py'),
    'import sys,json\nr=json.load(sys.stdin.buffer)\nmanual=dict(ok=True,accepted=True,fail_open=False,'
    + 'reason="search_hit",injected_text="SYNTHETIC_EXCERPT",injected_chars=17)\n'
    + 'print(json.dumps(manual) if "memory_search" in r and len(r["expected_owner"])==64 else '
    + JSON.stringify(JSON.stringify(answer))+')\n',{flag:'wx'});
  const config=guardConfig('control25-'+id,{repo_root:dir,private_peer:'private:fixture',...overrides});
  const refs=new Map<number,any>();
  const store={get:(cursor:number)=>refs.get(cursor)};
  function frame(n:number,text:string,type='qq.message',peer='private:fixture'){
    const pair=eventFrame(n,type,text);
    const ref=pair[1].context.frame.events[0];
    ref.source=type==='desktop-pet.message'?'desktop-pet':'qqbot';
    refs.set(n,{...ref,senderKey:peer,meta:{conv:peer}});
    return pair;
  }
  async function send(raw:any[],round:number,options:any={}){
    const logs:any[]=[];
    const log={emit:(_l:any,_s:any,e:any)=>logs.push(e)};
    const audit:any={};
    const original=JSON.stringify(raw);
    const schemas=options.tools??probeSchemas;
    const hardTokens=()=>options.limit??64000;
    const request={round,schemas,hardTokens};
    const view=await runFixture(config,raw,{audit,log,store,memorySearch:options.memorySearch,runId:options.runId??'r-20990101-010000-case',request,deferGuard:true});
    const tools=prepareMemoryPalaceTools(schemas,audit);
    const ok=checkMemoryPalaceRequest(view,{audit,log,schemas:tools,hardTokens,round});
    const event=logs.find(x=>x.event==='memory_palace_request').data;
    if(ok && !options.omit && typeof observeMemoryPalaceResponse==='function'){
      const names=options.calls??['qq_send'];
      observeMemoryPalaceResponse(audit,{round,log,calls:names.map((name:string)=>({name,status:'completed'})),
        incomplete:!!options.incomplete,meters:options.meters===undefined?{input:32000,cachedInput:31232}:options.meters});
    }
    assert.equal(JSON.stringify(raw),original);
    assert.equal(Object.values(event.inputParts).reduce((a:any,x:any)=>a+x,0),event.estimatedInput);
    assert.doesNotMatch(JSON.stringify(logs),/private:fixture|FIXTURE_SECRET|SYNTHETIC_MEMORY|agenda_list|qq_send|r-2099|17:00/);
    return {view,event,logs,ok,reply:logs.find(x=>x.event==='memory_palace_feedback')?.data};
  }
  function dialogue(n:number,size=(i:number)=>130) {
    const list=[head];
    for(let i=1;i<=n;i++){
      list.push(...frame(i,'Synthetic private input '+i+' '+'a'.repeat(size(i))));
      if(i<n) list.push(named(functionCall('reply'+i,'qq_send',JSON.stringify({to:'private:fixture',text:'reply '+i})),'call'+i),
        named(functionResult('reply'+i,'[delivered] message_ids=fixture'),'receipt'+i));
    }
    return list;
  }
  return {frame,store,refs,send,dialogue};
}
function lookupPair(id='query1',tool='agenda_list',text='FIXTURE_SECRET 17:00'){
  return [functionCall(id,tool,'{}'),functionResult(id,text)];
}

test('v025: hint after a direct lookup stays private to the request. Intent is never a delivery receipt',async()=>{
  const f=privateFixture();
  const input=[head,...f.frame(902,'帮我只读查一下现在有哪些日程，不要新增或修改')];
  const first=await f.send(input,1,{calls:['agenda_list']});
  assert.deepEqual(first.view,input);assert.equal(first.reply,undefined);
  const pending=[...input,record({type:'reasoning',summary:[]}),...lookupPair()];
  for (const [i,[names,result]] of ([
    [['end_turn'],'end_without_reply'],[['qq_send'],'reply_requested'],[[],'no_channel_call'],
    [['agenda_list'],'other_tool'],[['end_turn','qq_send'],'end_without_reply'],
  ] as const).entries()){
    const {view,event,reply}=await f.send(pending,2+i,{calls:names});
    assert.equal(event.lookupHint,true);
    assert.equal(event.lookupPending,true);
    assert.deepEqual(view.slice(0,-1),pending.slice(0,-1));
    assert.equal(view.at(-1).item.call_id,pending.at(-1).item.call_id);
    const last=itemText(view.at(-1).item);
    assert.ok(last.startsWith('FIXTURE_SECRET 17:00\n'));
    assert.match(last,/qq_send/);assert.match(last,/end_turn/);
    assert.deepEqual(validatePairing(view),[]);
    assert.deepEqual(reply,{round:2+i,decision:result,hinted:true});
  }
  const d=privateFixture();
  const pet=[head,...d.frame(90,'现在有哪些日程？','desktop-pet.message'),...lookupPair()];
  const seen=await d.send(pet,1,{calls:['pet_say']});
  assert.match(itemText(seen.view.at(-1).item),/pet_say/);
  assert.doesNotMatch(itemText(seen.view.at(-1).item),/qq_send/);
  assert.equal(seen.reply.decision,'reply_requested');
});

test('v025: silence, background, other peer, uncertain or already visible work never get a reply nudge',async()=>{
  const f=privateFixture();
  const direct=f.frame(20,'帮我查日程？');
  const lookup=lookupPair();
  const rows=[
    [...f.frame(21,'帮我查下日程，不用回复'),...lookup],
    [...f.frame(22,'只查一下，不要发消息'),...lookup],
    [...f.frame(31,'查一下，别通过 QQ 发回来'),...lookup],
    [...f.frame(32,'check today, no need to reply'),...lookup],
    [...f.frame(33,'帮我看看日程，但不用在这边告诉我'),...lookup],
    [...f.frame(23,'OK'),...lookup],
    [...f.frame(24,'查一下？','qq.message','group:fixture'),...lookup],
    [...f.frame(25,'查一下？','qq.message','private:other'),...lookup],
    [...f.frame(26,'查一下？','gaming.observation'),...lookup],
    [...f.frame(27,'查一下？','agenda.fired'),...lookup],
    [...f.frame(28,'查一下？','wechat.message'),...lookup],
    [...direct,...f.frame(29,'另一条？'),...lookup],
    [...direct,...lookupPair('write','agenda_add')],
    [...direct,...lookupPair('send','qq_send'),...lookup],
    [...direct,...lookupPair('talk','pet_say'),...lookup],
    [...direct,...lookupPair('other','not_known'),...lookup],
    [...direct,...lookupPair('ask','pet_ask'),...lookup],
    [...direct,...lookup,say(8,'assistant','done')],
    [...direct,lookup[0],functionResult('unrelated','skip')],
    [...direct,lookup[0],functionResult('query1','[not executed: barrier]')],
    [...direct,lookup[0],functionResult('query1','status',{responseStatus:'in_progress'})],
    [...direct,...lookup, ...f.frame(30,'tick','alarm.ring')],
    [say(1,'user','帮我查一下？'),...lookup],
  ];
  for(const [i,row]of rows.entries()){
    const input=[head,...row];
    const {event,reply,view}=await f.send(input,i+1);
    assert.notEqual(event.lookupHint,true,'case '+i);
    assert.equal(reply,undefined);
    assert.deepEqual(view,input);
  }
  const raw=[head,...direct,...lookup];
  for(const tools of [probeSchemas.filter(x=>x.name!=='qq_send'),probeSchemas.map(t=>({...t,description:'changed'}))]){
    assert.deepEqual((await f.send(raw,70,{tools})).view,raw);
  }
});

test('v025: hint flag, budget and owner mismatch leave the original pair and recall intact',async()=>{
  for(const overrides of [{lookup_reply_hint:false},{lookup_reply_hint:'true'},{enabled:false}]){
    const f=privateFixture(overrides);const a=[head,...f.frame(1,'查一下日程？'),...lookupPair()];
    assert.deepEqual((await f.send(a,1)).view,a);
  }
  const f=privateFixture({compact_tool_descriptions:false});
  const a=[head,...f.frame(1,'查一下日程？'),...lookupPair()];
  const base=await f.send(a,1,{limit:1});
  assert.equal(base.ok,false);
  const fit=await f.send(a,2,{limit:base.event.estimatedInput});
  assert.equal(fit.ok,true);assert.deepEqual(fit.view,a);
  const ok=await f.send(a,3,{incomplete:true});
  assert.equal(ok.reply.decision,'incomplete');
  assert.equal(ok.event.lookupHint,true);
  for (const reason of ['owner_mismatch','date_ordinal']){
    const f=privateFixture({},reason);const raw=[head,...f.frame(50,'哪些日程？'),...lookupPair()];
    const result=await f.send(raw,4);
    if(reason==='owner_mismatch')assert.deepEqual(result.view,raw);
    else {
      assert.equal(result.event.retrievalReason,reason);
      assert.equal(itemText(result.view[1].item),'SYNTHETIC_MEMORY');
      assert.equal(result.event.lookupHint,true);
    }
  }
});

test('v025: two ordinary cuts coalesce only on a proven warm private prefix, never reintroduce dropped rows',async()=>{
  const f=privateFixture();
  for(let n=1;n<15;n++)await f.send(f.dialogue(n),85+n);
  const old=f.dialogue(15);
  const lead=await f.send(old,100);
  assert.equal(lead.event.prunedRecords,0);
  for(let n=16;n<=21;n++){
    const raw=f.dialogue(n);
    const {view,event}=await f.send(raw,100+n-15);
    assert.equal(event.warmWindow,true,'n='+n);
    assert.equal(event.prunedRecords,0);
    assert.ok(event.carriedTokens>0&&event.carriedTokens<=3600);
    assert.equal(event.windowShift,false);
    assert.deepEqual(view,raw);
    assert.deepEqual(view.slice(0,old.length),old);
  }
  const rows=f.dialogue(22);
  const cut=await f.send(rows,107);
  assert.equal(cut.event.prunedRecords,48);
  assert.equal(cut.event.windowShift,true);
  assert.deepEqual(cut.view,[head,...rows.slice(49)]);
  assert.deepEqual(validatePairing(cut.view),[]);
  const next=await f.send(f.dialogue(23),108);
  assert.equal(next.event.windowShift,false);
});

test('v025: cold, expired evidence, changed prefix, wrong peer, heavy blocks, explicit settings and hard cap fall back',async()=>{
  for(const condition of ['no_seed','cold','missing','gap','newrun','unknown','changed','foreign','heavy','lookup','limit','custom','disabled','badtype','failed','handoff']){
    const opt:any=condition==='custom'?{recent_window_turns:11}:condition==='disabled'?{warm_window:false}:condition==='badtype'?{warm_window:'yes'}:{};
    const f=privateFixture(opt);
    for(let i=1; i<15; i++)await f.send(f.dialogue(i),i);
    const previous=f.dialogue(15);
    if(condition!=='no_seed')await f.send(previous,15,{meters:condition==='cold'?{input:32000,cachedInput:0}:condition==='missing'?null:condition==='unknown'?{input:100,cachedInput:200}:undefined,omit:condition==='failed'});
    const raw=f.dialogue(condition==='custom'?17:16);
    if(condition==='changed')raw[2].item.output+='changed';
    if(condition==='foreign') f.refs.get(1).senderKey='private:other';
    if(condition==='heavy')raw[2].item.output+='x'.repeat(16500);
    if(condition==='lookup')raw[3].item.name='read_file';
    if(condition==='handoff')raw[2].context.frame.events[0].source='persona';
    const {event,view}=await f.send(raw,condition==='gap'?17:16,{runId:condition==='newrun'?'r-20990101-020000-other':undefined,limit:condition==='limit'?2000:64000});
    assert.equal(event.prunedRecords,24,condition);
    assert.notEqual(event.warmWindow,true,condition);
    assert.deepEqual(view,[head,...raw.slice(25)],condition);
    if(condition!=='custom'){
      const after=await f.send(f.dialogue(17),condition==='gap'?18:17);
      assert.equal(after.event.prunedRecords,24,'no resurrection '+condition);
    }
  }
});


test('v025: a single hot round or an intermittent cold receipt is insufficient to extend a window',async()=>{
  for(const cut of [0,3,9]){
    const f=privateFixture();
    for(let r=cut?1:15;r<=15;r++){
      await f.send(f.dialogue(r),r,r===cut?{meters:{input:32000,cachedInput:0}}:{});
    }
    assert.equal((await f.send(f.dialogue(16),16)).event.prunedRecords,24);
  }
});

test('v025: one surprise cache miss does not trigger a second paid rebuild, two misses terminate the carry',async()=>{
  const f=privateFixture();
  for(let r=1;r<=15;r++)await f.send(f.dialogue(r),r);
  for(let r=16;r<=17;r++){
    const x=await f.send(f.dialogue(r),r,{meters:{input:32000,cachedInput:0}});
    assert.equal(x.event.warmWindow,true);
  }
  const fallback=await f.send(f.dialogue(18),18);
  assert.equal(fallback.event.prunedRecords,24);
  assert.equal(fallback.event.windowShift,true);
  assert.equal((await f.send(f.dialogue(19),19)).event.prunedRecords,24);
});

test('v025: a long gap, excess cost, a blind spot in the event or pruned-turn recovery cancels extension',async(t)=>{
  for(const why of ['expired','too_big','high_cost','wrong_origin','rescue','budget','missing_event','mixed','hit']){
    const f=privateFixture({},why==='rescue'?'pruned_turn_salvage':why==='hit'?'date_ordinal':'no_specific_term_in_corpus');
    const shape=(i:number)=>i<=6?(why==='too_big'?1500:why==='high_cost'?620:130):0;
    for(let r=1;r<=15;r++)await f.send(f.dialogue(r,shape),r);
    const raw=f.dialogue(16,shape);
    if(why==='missing_event')f.refs.delete(4);
    if(why==='mixed')raw.at(-1).context.frame.events.push(f.frame(71,'tick','alarm.ring')[1].context.frame.events[0]);
    if(why==='wrong_origin')f.refs.get(2).meta.conv='group:other';
    if(why==='expired'){
      const fakeTime=performance.now()+100000;
      t.mock.method(performance,'now',()=>fakeTime);
    }
    const {event,view,ok}=await f.send(raw,16,{limit:why==='budget'?3100:64000});
    t.mock.restoreAll();
    assert.ok(ok,why);
    if(why==='hit'){
      assert.equal(event.warmWindow,true);
      assert.equal(itemText(view.at(-3).item),'SYNTHETIC_MEMORY');
      assert.equal(view.filter((x:any)=>x.context.ephemeral).length,1);
    }else{
      assert.equal(event.prunedRecords,24,why);
      assert.notEqual(event.warmWindow,true,why);
      if(why==='rescue')assert.equal(itemText(view.at(-3).item),'SYNTHETIC_MEMORY');
    }
  }
});

function nativeQueryFrame(f: ReturnType<typeof privateFixture>, question: string, withJourney=true) {
  const event = f.frame(801, question);
  if (!withJourney) return event;
  const prefix = 'Synthetic journey signal';
  const header = '[2 new events]\n';
  const frame = event[1].context.frame;
  const chat = frame.events[0];
  chat.start = header.length + prefix.length + 1;
  const beat = { type: 'journey.beat', source: 'journey', ts: chat.ts, cursor: 800,
    start: header.length, chars: prefix.length };
  f.refs.set(beat.cursor, { ...beat });
  frame.events.unshift(beat);
  event[1].item.output = header + prefix + '\n' + question;
  return event;
}

test('v025: native internal line and journey beat can accompany a direct private agenda query', async () => {
  for (const [internal, journey] of [[true, false], [false, true], [true, true]]) {
    const f = privateFixture();
    const pair = nativeQueryFrame(f, '帮我只读查一下现在有哪些日程，不要新增或修改', journey);
    const prompt = [head, ...(internal ? [say(43, 'user', 'Synthetic host notice')] : []), ...pair];
    const before = await f.send(prompt, 2, { calls: ['agenda_list'] });
    assert.equal(before.event.lookupHint, undefined);
    const records = [...prompt, record({type:'reasoning',summary:[]}), ...lookupPair()];
    const { view, event, reply } = await f.send(records, 3, { calls: ['qq_send'] });
    assert.equal(event.lookupHint, true, JSON.stringify({internal, journey}));
    assert.deepEqual(view.slice(0,-1), records.slice(0,-1));
    assert.match(itemText(view.at(-1).item), /qq_send/);
    assert.deepEqual(reply, {round:3, decision:'reply_requested', hinted:true});
    assert.deepEqual(validatePairing(view), []);
  }
});

test('v025: background beat is never a question or an instruction to send', async () => {
  for (const mode of ['wrong_source','missing_beat','wrong_type','alarm','overlap','wrong_order','two_chats',
    'wrong_pair','two_notices','silent_notice','silent_user','unclear','not_agenda','missing_chat','group','incomplete']) {
    const f = privateFixture();
    const question = mode==='unclear' ? '你好吗？' : mode==='silent_user' ? '查下日程，别发给我' : '帮我查下日程？';
    const [call, output] = nativeQueryFrame(f, question);
    const frame = output.context.frame.events;
    const notes = [say(53, 'user', mode==='silent_notice' ? '无需回复' : 'Host notice')];
    if (mode==='wrong_source') frame[0].source = f.refs.get(800).source = 'unrelated';
    if (mode==='missing_beat') f.refs.delete(800);
    if (mode==='wrong_type') f.refs.get(800).type = 'unrelated';
    if (mode==='alarm') frame[0].type = f.refs.get(800).type = 'alarm.ring';
    if (mode==='overlap') frame[0].chars += 50;
    if (mode==='wrong_order') frame.reverse();
    if (mode==='two_chats') frame[0].type = 'qq.message';
    if (mode==='wrong_pair') call.item.call_id = 'wrong';
    if (mode==='two_notices') notes.push(say(54, 'user', 'Other input'));
    if (mode==='missing_chat') frame.pop();
    if (mode==='group') f.refs.get(801).meta.conv = 'group:other';
    if (mode==='incomplete') notes[0].context.responseStatus = 'incomplete';
    const row = [head, ...notes, call, output, ...lookupPair('query1', mode==='not_agenda'?'journey_now':'agenda_list')];
    const { view, event, reply } = await f.send(row, 3);
    assert.notEqual(event.lookupHint, true, mode);
    assert.equal(reply, undefined, mode);
    assert.deepEqual(view, row, mode);
  }
});

function searchFixture(options: Record<string,unknown> = {}, reason?: string) {
  const f = privateFixture({ memory_search:true, ...options }, reason);
  const frame = f.frame(701,'帮我按日期查一下原话');
  const peer = f.refs.get(701);
  peer.origin = 'external';
  const raw = [head,...frame];
  const search:any = {};
  const submit = (round:number, records=raw, opts:any={}) =>
    f.send(records, round, {memorySearch:search, ...opts});
  return {f, frame, peer, raw, search, submit};
}

test('v026: verified owner gets a read tool. Only the paired next request sees the excerpt',async()=>{
  const {raw,search,submit}=searchFixture();
  await submit(4);
  assert.equal(search.tool?.name,'memory_search');
  assert.deepEqual(search.tool.tags,['read']);
  assert.equal(search.tool.parameters.additionalProperties,false);
  assert.deepEqual(Object.keys(search.tool.parameters.properties).sort(),['channel','date','query','role']);
  const args={query:'SYNTHETIC_KEYWORD'};
  const receipt=await search.tool.handler(args,{callId:'find1'});
  assert.equal(typeof receipt,'string');
  assert.doesNotMatch(receipt,/SYNTHETIC|private:/);
  const after=[...raw,functionCall('find1','memory_search',JSON.stringify(args)),functionResult('find1',receipt)];
  const {view,logs}=await submit(5,after);
  assert.match(itemText(view.at(-1).item),/SYNTHETIC_EXCERPT/);
  assert.doesNotMatch(JSON.stringify([logs,after]),/SYNTHETIC_EXCERPT/);
  assert.doesNotMatch(JSON.stringify((await submit(6,after)).view),/SYNTHETIC_EXCERPT/);
});

test('v026: no tool when disabled, unverified, mixed, blocked, snapshot, wrong owner, or name in use',async()=>{
  for(const why of ['off','wrongType','peer','group','unknown','source','ts','snapshot','mixed','missing','conflict','no_run','owner','cap','offconfig']){
    const opt=why==='off'?{memory_search:false}:why==='wrongType'?{memory_search:'yes'}:why==='offconfig'?{enabled:false}:{};
    const {f,raw,frame,peer,search,submit}=searchFixture(opt,why==='owner'?'owner_mismatch':undefined);
    const ref=frame[1].context.frame.events[0];
    if(why==='peer') peer.senderKey='private:other';
    if(why==='group') peer.meta.conv='group:other';
    if(why==='unknown') peer.origin='internal';
    if(why==='source') ref.source=peer.source='other';
    if(why==='ts') peer.ts='different';
    if(why==='snapshot') ref.tags=['snapshot'];
    if(why==='mixed') frame[1].context.frame.events.push({...ref,type:'agenda.due'});
    if(why==='missing') f.refs.clear();
    await submit(1,raw,why==='conflict'?{tools:[...probeSchemas,{name:'memory_search'}]}:
      why==='no_run'?{runId:''}:why==='cap'?{limit:1}:{});
    assert.equal(search.tool,undefined,why);
  }
});

test('v026: private excerpt cannot cross a frame, scope, changed result, interrupt, or stale round',async()=>{
  for(const why of ['other','new','call','cancel','gap','run','stale','anotherTool']){
    const {f,raw,peer,search,submit}=searchFixture();
    await submit(1);
    const fn=search.tool.handler;
    const receipt=await fn({date:'2025-01-01'},{callId:'find2'});
    const id=why==='call'?'find3':'find2';
    const after=[...raw,functionCall(id,why==='anotherTool'?'agenda_list':'memory_search','{}'),
      functionResult(id,why==='cancel'?'[not executed]':receipt)];
    if(why==='other')peer.meta.conv='group:other';
    if(why==='new')after.push(...f.frame(702,'another frame'));
    if(why==='stale')peer.ts='changed';
    const {view}=await submit(why==='gap'?3:2,after,why==='run'?{runId:'other'}:{});
    assert.doesNotMatch(JSON.stringify(view),/SYNTHETIC_EXCERPT/,why);
  }
});

test('v026: verified typed desktop and one known journey beat are eligible. No unsolicited wake',async()=>{
  for(const why of ['desktop','beat','wake','touch']){
    const {f,search,submit}=searchFixture();
    const frame=why==='beat'?nativeQueryFrame(f,'查一下我上周说过什么'):f.frame(801,'查一下原话',
        why==='wake'?'agenda.due':'desktop-pet.message','desktop-pet.text');
    const peer=f.refs.get(801);peer.origin='external';
    if(why==='touch') peer.senderKey='desktop-pet.touch';
    await submit(2,[head,...frame]);
    assert.equal(!!search.tool,why==='desktop'||why==='beat',why);
  }
});
