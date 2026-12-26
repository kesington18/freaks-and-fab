/** Money is always whole kobo inside the app; naira is only for display and typing. */
export function formatNaira(kobo: number): string {
  const sign = kobo < 0 ? '-' : ''
  const abs = Math.abs(kobo)
  const naira = Math.floor(abs / 100)
  const rem = abs % 100
  const base = naira.toLocaleString('en-NG')
  return `${sign}₦${rem === 0 ? base : `${base}.${String(rem).padStart(2, '0')}`}`
}

/** "2,500" / "2500.50" -> kobo. Returns null for anything that is not a plain amount. */
export function nairaToKobo(input: string): number | null {
  const cleaned = input.replace(/[,\s₦]/g, '')
  if (!/^\d+(\.\d{1,2})?$/.test(cleaned)) return null
  const [whole, frac = ''] = cleaned.split('.')
  return Number(whole) * 100 + Number(frac.padEnd(2, '0'))
}
