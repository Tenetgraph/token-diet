import { expect, mock, test } from 'claude-code/testing'
import { isHeadlessRefusal } from './plan_compact'

const RESET = '2026-11-17T20:00:00Z'

function measure(percentUsed: number, resetsAt = RESET) {
  return {
    context: { window: 200_000 },
    rateLimits: [{ kind: 'five_hour', percentUsed, resetsAt }],
    changed: ['rateLimits' as const],
  }
}

function engine(on: any, env: Record<string, string> = {}, mode = '', planJson = 'null') {
  const calls = { compact: 0, python: 0 }
  on('process.run', () => {
    calls.python += 1
    return { value: { exitCode: 0, stdout: planJson, stderr: '' } }
  })
  mock.store(on)
  mock.env(on, { HOME: '/home/u', ...env })
  on('fs.read', () => {
    if (!mode) throw new Error('missing')
    return { value: mode }
  })
  on('session.id', () => ({ value: 's1' }))
  on('session.measure', (_: unknown, e: any) => ({ changed: e.changed }))
  on('session.compact', () => {
    calls.compact += 1
    return { messages: [{ role: 'user', text: 'summary', toolUses: [] }] }
  })
  return calls
}

test('test_measure_below_threshold_does_not_compact', async ($, on) => {
  const calls = engine(on)
  await $.session.measure(measure(74.9))
  expect(calls.compact).toBe(0)
})

test('test_measure_at_threshold_compacts_once_per_window', async ($, on) => {
  const calls = engine(on)
  await $.session.measure(measure(75))
  await $.session.measure(measure(80))
  expect(calls.compact).toBe(1)
})

test('test_measure_in_new_window_compacts_again', async ($, on) => {
  const calls = engine(on)
  await $.session.measure(measure(76))
  await $.session.measure(measure(76, '2026-11-18T01:00:00Z'))
  expect(calls.compact).toBe(2)
})

test('test_env_threshold_overrides_default', async ($, on) => {
  const calls = engine(on, { TOKEN_DIET_PLAN_COMPACT_AT: '90' })
  await $.session.measure(measure(80))
  expect(calls.compact).toBe(0)
  await $.session.measure(measure(91))
  expect(calls.compact).toBe(1)
})

test('test_measure_without_five_hour_window_does_not_compact', async ($, on) => {
  const calls = engine(on)
  await $.session.measure({ ...measure(99), rateLimits: [{ kind: 'seven_day', percentUsed: 99 }] })
  expect(calls.compact).toBe(0)
})

function flakyEngine(on: any, failures: number) {
  const calls = { attempts: 0 }
  mock.store(on)
  mock.env(on, { HOME: '/home/u' })
  on('fs.read', () => {
    throw new Error('missing')
  })
  on('session.id', () => ({ value: 's1' }))
  on('session.measure', (_: unknown, e: any) => ({ changed: e.changed }))
  on('session.compact', () => {
    calls.attempts += 1
    if (calls.attempts <= failures) throw new Error('a turn is running')
    return { messages: [{ role: 'user', text: 'summary', toolUses: [] }] }
  })
  return calls
}

test('test_rejected_compaction_retries_after_a_delay', async ($, on) => {
  const clock = mock.clock(on)
  const calls = flakyEngine(on, 1)
  await $.session.measure(measure(80))
  expect(calls.attempts).toBe(1)
  await clock.advance(3000)
  expect(calls.attempts).toBe(2)
  await $.session.measure(measure(80))
  expect(calls.attempts).toBe(2)
})


test('test_mode_off_does_not_compact', async ($, on) => {
  const calls = engine(on, {}, 'off\n')
  await $.session.measure(measure(90))
  expect(calls.compact).toBe(0)
})

test('test_mode_experiment_compacts', async ($, on) => {
  const calls = engine(on, {}, 'experiment\n')
  await $.session.measure(measure(90))
  expect(calls.compact).toBe(1)
})

const PLAN = (pct: number, reset = 1794953000) =>
  JSON.stringify({ five_hour: { used_percentage: pct, resets_at: reset } })

function noReport() {
  return { context: { window: 200_000 }, rateLimits: [], changed: ['context' as const] }
}

test('test_reported_limits_skip_the_python_fallback', async ($, on) => {
  const calls = engine(on, {}, '', PLAN(99))
  await $.session.measure(measure(10))
  expect(calls.python).toBe(0)
  expect(calls.compact).toBe(0)
})

test('test_unreported_limits_fall_back_to_token_diet_and_compact', async ($, on) => {
  const calls = engine(on, {}, '', PLAN(80))
  await $.session.measure(noReport())
  await $.session.measure(noReport())
  expect(calls.python).toBe(2)
  expect(calls.compact).toBe(1)
})

test('test_fallback_below_threshold_does_not_compact', async ($, on) => {
  const calls = engine(on, {}, '', PLAN(50))
  await $.session.measure(noReport())
  expect(calls.compact).toBe(0)
})

test('test_fallback_null_does_not_compact', async ($, on) => {
  const calls = engine(on, {}, '', 'null')
  await $.session.measure(noReport())
  expect(calls.compact).toBe(0)
})

test('test_fallback_failure_does_not_compact', async ($, on) => {
  const calls = engine(on, {}, '', 'not json')
  await $.session.measure(noReport())
  expect(calls.compact).toBe(0)
})

function commandEngine(on: any, commandFails: boolean) {
  const calls = flakyEngine(on, 99)
  const commands = { count: 0 }
  on('command.run', { command: 'compact' }, () => {
    commands.count += 1
    if (commandFails) return { text: 'busy', exitCode: 1 }
    return { text: 'compacted' }
  })
  return { calls, commands }
}

test('test_compaction_refused_past_retries_queues_compact_command', async ($, on) => {
  const clock = mock.clock(on)
  const { calls, commands } = commandEngine(on, false)
  await $.session.measure(measure(80))
  for (let i = 0; i < 3; i++) await clock.advance(3000)
  expect(calls.attempts).toBe(4)
  expect(commands.count).toBe(0)
  await clock.advance(3000)
  expect(commands.count).toBe(1)
  await $.session.measure(measure(80))
  expect(calls.attempts).toBe(4)
})

test('test_headless_refusal_is_recognised', () => {
  expect(
    isHeadlessRefusal(new Error('plan-compact: $.session.compact: not available in a headless (-p / SDK) session yet')),
  ).toBe(true)
  expect(isHeadlessRefusal(new Error('a turn is running'))).toBe(false)
  expect(isHeadlessRefusal(undefined)).toBe(false)
})

test('test_compact_command_refused_retries_on_next_measure', async ($, on) => {
  const clock = mock.clock(on)
  const { calls, commands } = commandEngine(on, true)
  await $.session.measure(measure(80))
  for (let i = 0; i < 4; i++) await clock.advance(3000)
  expect(commands.count).toBe(1)
  await $.session.measure(measure(80))
  expect(calls.attempts).toBe(5)
})
