/* اختبارات مكان حفظ الأسرار: localStorage (افتراضي) أو sessionStorage. */
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { readSecret, rememberSecrets, writeSecret } from '../js/state.js';

function memStore() {
  const m = new Map();
  return {
    getItem: k => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: k => m.delete(k),
  };
}

test('الافتراضي تذكّر المفاتيح كما كان السلوك', () => {
  const local = memStore();
  assert.equal(rememberSecrets(local), true);
  local.setItem('remember_keys', 'false');
  assert.equal(rememberSecrets(local), false);
});

test('إلغاء التذكّر ينقل السرّ إلى الجلسة ويمحو نسخة القرص', () => {
  const local = memStore();
  const session = memStore();
  writeSecret('key_openai', 'sk-1', true, local, session);
  assert.equal(local.getItem('key_openai'), 'sk-1');

  writeSecret('key_openai', 'sk-1', false, local, session);
  assert.equal(local.getItem('key_openai'), null);
  assert.equal(session.getItem('key_openai'), 'sk-1');
  assert.equal(readSecret('key_openai', local, session), 'sk-1');
});

test('القيمة الفارغة تمحو السرّ من المخزنين', () => {
  const local = memStore();
  const session = memStore();
  writeSecret('api_token', 't', false, local, session);
  writeSecret('api_token', '', true, local, session);
  assert.equal(readSecret('api_token', local, session), '');
});
