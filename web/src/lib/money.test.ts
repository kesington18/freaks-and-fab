import { describe, expect, it } from 'vitest'
import { formatNaira, nairaToKobo } from './money'

describe('money', () => {
  it('formats kobo as naira', () => {
    expect(formatNaira(150000)).toBe('₦1,500')
    expect(formatNaira(150050)).toBe('₦1,500.50')
    expect(formatNaira(-5000)).toBe('-₦50')
    expect(formatNaira(0)).toBe('₦0')
  })
  it('parses typed amounts', () => {
    expect(nairaToKobo('2,500')).toBe(250000)
    expect(nairaToKobo('₦ 2500.5')).toBe(250050)
    expect(nairaToKobo('0')).toBe(0)
    for (const bad of ['', 'abc', '-5', '1.234', '1e3']) expect(nairaToKobo(bad)).toBeNull()
  })
})
