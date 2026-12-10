import { EMPLOYER_TOOLTIP, EmployerTag } from './EmployerTag'

export const AGENCY_TOOLTIP = EMPLOYER_TOOLTIP.agency

/** "Recruitment agency" tag (SGSAL-028). Kept for callers that only know `is_agency`; new code uses EmployerTag. */
export function AgencyTag({ size = 'xs' }: { size?: 'xs' | 'sm' }) {
  return <EmployerTag type="agency" size={size} />
}
