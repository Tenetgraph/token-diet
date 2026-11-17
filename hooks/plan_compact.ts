import type { Register, SessionRateLimit } from 'claude-code'

const DEFAULT_THRESHOLD = 75
const WINDOW_KIND = 'five_hour'
const RETRIES = 3
const RETRY_DELAY_MS = 3000

export function fiveHourWindow(limits: readonly SessionRateLimit[]): SessionRateLimit | undefined {
  return limits.find(limit => limit.kind === WINDOW_KIND)
}

export function parseThreshold(raw: string | undefined): number {
  const value = Number(raw)
  return raw !== undefined && Number.isFinite(value) && value > 0 && value <= 100 ? value : DEFAULT_THRESHOLD
}

// token-diet's `plan-json` output, `{ five_hour: { used_percentage, resets_at } }` or null.
export function windowFromPlanJson(stdout: string): SessionRateLimit | undefined {
  try {
    const window = JSON.parse(stdout)?.[WINDOW_KIND]
    if (typeof window?.used_percentage !== 'number') return undefined
    const resetsAt = typeof window.resets_at === 'number' ? new Date(window.resets_at * 1000).toISOString() : undefined
    return { kind: WINDOW_KIND, percentUsed: window.used_percentage, resetsAt }
  } catch {
    return undefined
  }
}

// Headless sessions (-p, the SDK) refuse $.session.compact; /compact still runs there.
export function isHeadlessRefusal(error: unknown): boolean {
  return String((error as Error)?.message ?? error).includes('headless')
}

export const register: Register = on => {
  on('session.measure', async ($, e, next) => {
    const result = await next(e)
    // Claude Code reports plan limits only for Pro, Max and Ultra; on other plans,
    // token-diet reads them from Anthropic's usage endpoint.
    let window = fiveHourWindow(e.rateLimits)
    if (!window) {
      const plan = await $.process
        .run(['python3', $.plugin.root + '/tokendiet.py', 'plan-json'])
        .catch(() => undefined)
      window = plan?.exitCode === 0 ? windowFromPlanJson(plan.stdout) : undefined
    }
    const threshold = parseThreshold(await $.env.get('TOKEN_DIET_PLAN_COMPACT_AT'))
    if (!window || window.percentUsed < threshold) return result

    // `/token-diet:mode off` turns this off with the rest of the plugin.
    const stateDir = (await $.env.get('TOKEN_DIET_DIR')) ?? (await $.env.get('HOME')) + '/.claude/token-diet'
    const mode = await $.fs.read(stateDir + '/mode.txt').catch(() => '')
    if (mode.trim() === 'off') return result

    // One compaction per session per 5-hour window: the window's reset time names it.
    const key = 'compacted:' + (await $.session.id())
    const windowId = window.resetsAt ?? 'unknown'
    if ((await $.store.get(key)) === windowId) return result
    await $.store.set(key, windowId)

    const percent = window.percentUsed
    const refused = (error: unknown) => {
      $.ui.log(`compaction refused, will retry next turn: ${String((error as Error)?.message ?? error)}`)
      return $.store.delete(key)
    }
    const runCompactCommand = () =>
      $.command
        .run({ command: 'compact' })
        .then(done =>
          done.exitCode
            ? refused(done.text)
            : $.ui.log(`compacted with /compact at ${percent}% of the 5-hour plan limit`),
        )
        .catch(refused)
    const attempt = (retriesLeft: number): void => {
      $.session
        .compact()
        .then(done => {
          if ('skip' in done) $.ui.log(`compaction skipped: ${done.skip}`)
          else $.ui.log(`compacted at ${percent}% of the 5-hour plan limit`)
        })
        .catch(error => {
          if (isHeadlessRefusal(error)) {
            $.clock.after(RETRY_DELAY_MS, runCompactCommand)
            return
          }
          // The measurement can land before the turn has fully closed: wait and retry.
          if (retriesLeft > 0) {
            $.clock.after(RETRY_DELAY_MS, () => attempt(retriesLeft - 1))
            return
          }
          $.clock.after(RETRY_DELAY_MS, runCompactCommand)
        })
    }
    attempt(RETRIES)
    return result
  })
}
