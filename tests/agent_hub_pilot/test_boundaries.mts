import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import test from 'node:test';
import { applyMemoryPalaceHook, repo, pilotConfig } from './candidate.mts';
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
    named(functionResult(idKey, '已发送'), `${idKey}-out`),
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
  const prunedTurns = captured.pruned_turns;
  assert.deepEqual(prunedTurns, [
    { user: '昨天聊的数据库索引选型怎么定的？', assistant: '定了用 SQLite FTS5 加 BM25。' },
    { user: '桌宠皮肤配色记一下', assistant: '记住了，薄荷绿小猫配色～' },
    { user: '导出仓库路径在哪？', assistant: '在 export/coopanion-memory-palace。' },
    { user: '顺便发个群通知', assistant: '' },
    { user: '第五轮独立问题', assistant: '第五轮私聊答复' },
    { user: '第六轮分段测试', assistant: '第一段答复\n第二段答复' },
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

test('T4 session guard never calls requestHandoff when prunedRecords is zero', async () => {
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

test('T4 invalid negative or non-integer guard limits fail open preserving outbound reference', async () => {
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
    assert.strictEqual(result, records, JSON.stringify(overrides));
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
