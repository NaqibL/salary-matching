/**
 * SGSAL-034: the five employer categories a visitor can tick on the checker and the
 * companies page. They split every company exactly once: a labelled company falls under
 * its label, everything else is `other`.
 */
export type EmployerCategory = 'government' | 'gov_linked' | 'major' | 'agency' | 'other'

export const EMPLOYER_CATEGORIES: ReadonlyArray<{
  value: EmployerCategory
  label: string
  /** plural, for sentences: "roles from …" */
  noun: string
  tooltip: string
}> = [
  {
    value: 'government',
    label: 'Government',
    noun: 'government bodies',
    tooltip: 'A ministry, government department, organ of state or statutory board.',
  },
  {
    value: 'gov_linked',
    label: 'Government-linked',
    noun: 'government-linked employers',
    tooltip:
      'A public institution (autonomous university, public healthcare) or a company majority-owned by the government or Temasek.',
  },
  {
    value: 'major',
    label: 'Major employers',
    noun: 'major employers',
    tooltip:
      'Part of a Straits Times Index company, a Fortune Global 500 company, or a banking group with a full bank licence in Singapore.',
  },
  {
    value: 'agency',
    label: 'Recruitment agencies',
    noun: 'recruitment agencies',
    tooltip: 'A registered employment agency or recruitment firm, posting roles on behalf of other employers.',
  },
  {
    value: 'other',
    label: 'Other employers',
    noun: 'other employers',
    tooltip: 'Every employer that carries none of the other labels.',
  },
]

export const ALL_EMPLOYER_CATEGORIES: EmployerCategory[] = EMPLOYER_CATEGORIES.map((c) => c.value)

/** Keeps the fixed order above and drops anything unknown. */
export function normaliseCategories(values: Iterable<string>): EmployerCategory[] {
  const set = new Set(values)
  return ALL_EMPLOYER_CATEGORIES.filter((c) => set.has(c))
}

export function toggleCategory(selected: EmployerCategory[], value: EmployerCategory): EmployerCategory[] {
  return normaliseCategories(selected.includes(value) ? selected.filter((c) => c !== value) : [...selected, value])
}

/** "government bodies, major employers and recruitment agencies" */
export function describeCategories(selected: EmployerCategory[]): string {
  const nouns = EMPLOYER_CATEGORIES.filter((c) => selected.includes(c.value)).map((c) => c.noun)
  if (nouns.length <= 1) return nouns[0] ?? ''
  return `${nouns.slice(0, -1).join(', ')} and ${nouns[nouns.length - 1]}`
}
