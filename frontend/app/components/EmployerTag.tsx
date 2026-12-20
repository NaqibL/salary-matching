import { Building2, Landmark, Network, Star } from 'lucide-react'
import type { EmployerType } from '@/lib/types'

/** SGSAL-033: one label per company. Each states a fact; `basis` says where it comes from.
 *  SGSAL-036: most `major` labels are AI-assigned (company_labels.source = 'ai'). */
export const EMPLOYER_LABEL: Record<EmployerType, string> = {
  agency: 'Recruitment agency',
  government: 'Government',
  gov_linked: 'Government-linked',
  major: 'Major employer',
}

export const EMPLOYER_TOOLTIP: Record<EmployerType, string> = {
  agency:
    'Recruitment agency: a company registered as an employment agency (government industry code SSIC 78), or a recruitment / staffing firm by name whose registration is not a public body. Posts roles on behalf of other employers.',
  government:
    'Government: a ministry, government department, organ of state or statutory board.',
  gov_linked:
    'Government-linked: a public institution (autonomous university, public healthcare) or a company majority-owned by the government or Temasek.',
  major:
    'Major employer: a large or widely known employer. The company or the group it belongs to is listed on a stock exchange, has about 1,000 staff or more, or is a name most people in Singapore would recognise. Most of these labels are assigned by an AI model.',
}

const ICON = { agency: Building2, government: Landmark, gov_linked: Network, major: Star } as const

export function isEmployerType(v: unknown): v is EmployerType {
  return typeof v === 'string' && v in EMPLOYER_LABEL
}

/** Neutral tag for a company's employer type. Renders nothing for untagged companies. */
export function EmployerTag({
  type,
  basis,
  size = 'xs',
}: {
  type: string | null | undefined
  basis?: string | null
  size?: 'xs' | 'sm'
}) {
  if (!isEmployerType(type)) return null
  const pad = size === 'sm' ? 'px-2.5 py-1 text-sm' : 'px-2 py-0.5 text-xs'
  const Icon = ICON[type]
  const title = basis ? `${EMPLOYER_TOOLTIP[type]} This company: ${basis}.` : EMPLOYER_TOOLTIP[type]
  return (
    <span
      title={title}
      className={`inline-flex items-center gap-1 whitespace-nowrap rounded-full border font-medium bg-slate-100 text-slate-600 border-slate-200 dark:bg-slate-700 dark:text-slate-300 dark:border-slate-600 ${pad}`}
    >
      <Icon className={size === 'sm' ? 'w-3.5 h-3.5' : 'w-3 h-3'} aria-hidden />
      {EMPLOYER_LABEL[type]}
    </span>
  )
}
