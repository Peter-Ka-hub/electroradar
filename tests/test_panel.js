'use strict';

const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {join} = require('node:path');
const {setImmediate} = require('node:timers/promises');
const {test} = require('node:test');
const vm = require('node:vm');

test('panel polls status and loads offers only when the result version changes', async () => {
  const elements = new Map();
  function getElementById(id) {
    if (!elements.has(id)) {
      elements.set(id, {
        value: id === 'sortBy' ? 'priority' : '',
        checked: false,
        style: {},
        classList: {toggle() {}},
        addEventListener() {},
      });
    }
    return elements.get(id);
  }

  const search = {
    id: 1, name: 'iPhone 15', saved: true,
    settings: {category: 'phones', query: 'iPhone 15', condition: 'any', delivery: 'any', requirements: {}},
  };
  const boot = {categories: {phones: {label: 'Telefony', fields: {}}}, sources: [],
                searches: [search], sidebar_revision: 1};
  const status = {search, sidebar_revision: 1, history_revision: 1, matches_revision: 0,
                  offers_version: [0, null, null, false], scheduler: {status: 'running'}};
  const calls = [];
  let poll;
  const context = {
    document: {getElementById, addEventListener() {}},
    URLSearchParams,
    setInterval(callback) { poll = callback; },
    clearTimeout() {},
    setTimeout() {},
    async fetch(path) {
      const resource = path.split('?')[0];
      calls.push(resource);
      if (resource === '/api/bootstrap') return {ok: true, json: async () => structuredClone(boot)};
      if (resource === '/api/panel/status') return {ok: true, json: async () => structuredClone(status)};
      if (resource === '/api/searches/1/offers') {
        return {ok: true, json: async () => ({
          offers: [], models: [], total: 0, next_offset: null, version: [...status.offers_version],
        })};
      }
      assert.fail('Unexpected endpoint ' + resource);
    },
  };
  const script = readFileSync(join(__dirname, '../static/app.js'), 'utf8');
  vm.runInNewContext(script, context);
  await setImmediate();
  assert.deepEqual(calls.splice(0), ['/api/bootstrap', '/api/panel/status', '/api/searches/1/offers']);

  await poll();
  assert.deepEqual(calls.splice(0), ['/api/panel/status']);
  status.active = {id: 2, sources: [{source: 'olx', status: 'running', fetched: 40, message: 'Strona 2'}]};
  await poll();
  assert.deepEqual(calls.splice(0), ['/api/panel/status']);
  assert.equal(getElementById('progressText').textContent, 'Strona 2');

  status.latest = {id: 2, status: 'completed', sources: []};
  status.active = null;
  status.offers_version = [0, 2, 'completed', false];
  await poll();
  assert.deepEqual(calls.splice(0), ['/api/panel/status', '/api/searches/1/offers']);
  await poll();
  assert.deepEqual(calls, ['/api/panel/status']);
});
