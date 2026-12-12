/** Synthetic protocol records for pilot tests only. No provider or transport is loaded. */
import { randomUUID } from 'node:crypto';

export const EVENT_FRAME_HEADER_RE = /^\[\d+ new events?\]\r?\n/;
export const eventFrameHeader = (count: number) => `[${count} new event${count === 1 ? '' : 's'}]`;
export const record = (item: any, context: any = {}) => ({ version: 2, item, context });

export function message(role: string, text: string, context = {}) {
  const part = role === 'assistant' ? { type: 'output_text', text, annotations: [] } : { type: 'input_text', text };
  return record({ type: 'message', role, content: [part], id: randomUUID(), status: 'completed' }, context);
}

export function functionCall(call_id: string, name: string, args: string, context = {}) {
  return record({ type: 'function_call', call_id, name, arguments: args, id: randomUUID(), status: 'completed' }, context);
}

export function functionResult(call_id: string, output: string, context = {}) {
  return record({ type: 'function_call_output', call_id, output, id: randomUUID(), status: 'completed' }, context);
}

export function itemText(item: any) {
  const body = item.output ?? item.content ?? item.summary ?? '';
  return typeof body === 'string' ? body : body.map((p: any) => p.text ?? p.refusal ?? '').join('');
}

export function withText(entry: any, text: string) {
  const field = entry.item.type === 'function_call_output' ? 'output' : 'content';
  return { ...entry, item: { ...entry.item, [field]: text } };
}

export function validatePairing(records: any[]) {
  const errors: string[] = [];
  const seen = new Set<string>();
  const pending = new Set<string>();
  let response: string | undefined;
  for (const { item, context } of records) {
    if (item.type === 'function_call_output') {
      if (!pending.delete(item.call_id)) errors.push('orphan result ' + item.call_id);
      continue;
    }
    if (pending.size && ((item.type === 'message' && item.role !== 'assistant') ||
        (response && context.responseId && response !== context.responseId))) {
      errors.push('unanswered before new message: ' + [...pending].join(','));
    }
    if (context.responseId) response = context.responseId;
    if (item.type !== 'function_call') continue;
    if (!item.call_id || seen.has(item.call_id)) errors.push('invalid call ' + item.call_id);
    seen.add(item.call_id);
    pending.add(item.call_id);
  }
  if (pending.size) errors.push('unanswered: ' + [...pending].join(','));
  return errors;
}
