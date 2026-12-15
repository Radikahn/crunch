import { describe, expect, it } from 'vitest'
import { asList, basename, compactNumber, duration, percent, relativeTime, usd } from './format'

describe('format', () => {
  it('compacts numbers', () => {
    expect(compactNumber(950)).toBe('950')
    expect(compactNumber(1200)).toBe('1.2k')
    expect(compactNumber(34_000)).toBe('34k')
    expect(compactNumber(1_250_000)).toBe('1.3M')
    expect(compactNumber(250_000_000)).toBe('250M')
  })
  it('formats money and percent', () => {
    expect(usd(3.456)).toBe('$3.46')
    expect(usd(12_500)).toBe('$12.5k')
    expect(usd(-8.5)).toBe('-$8.50')
    expect(percent(1, 3)).toBe('33%')
    expect(percent(1, 200)).toBe('0.5%')
    expect(percent(5, 0)).toBe('0%')
  })
  it('formats relative times', () => {
    const now = 10_000
    expect(relativeTime(now - 10, now)).toBe('just now')
    expect(relativeTime(now - 300, now)).toBe('5 min ago')
    expect(relativeTime(now - 3 * 3600, now)).toBe('3 h ago')
    expect(relativeTime(now - 2 * 86400, now)).toBe('2 d ago')
  })
  it('formats durations', () => {
    expect(duration(0.85)).toBe('850 ms')
    expect(duration(2.34)).toBe('2.3 s')
    expect(duration(245)).toBe('4m 05s')
    expect(duration(3720)).toBe('1h 02m')
  })
  it('takes the basename of a worktree path', () => {
    expect(basename('/Users/bob/code/shop-api/')).toBe('shop-api')
  })
  it('normalises list fields', () => {
    expect(asList(['a', 'b'])).toEqual(['a', 'b'])
    expect(asList('- one\n- two\n\n3. three')).toEqual(['one', 'two', 'three'])
    expect(asList('single')).toEqual(['single'])
    expect(asList(null)).toEqual([])
  })
})
