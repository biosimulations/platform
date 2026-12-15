import type { VerificationIdsResponse, VerificationListItem, VerificationType } from '~/models/verification'

// The validation the backend applies to omex_hash: an md5 hexdigest, like /compatibility/check's omex_id
export const OMEX_HASH_PATTERN = /^[0-9a-f]{32}$/

/** Returns true if value is a 32-character hexadecimal OMEX MD5 hash (case-insensitive). */
export function isOmexHash(value?: string | null): boolean {
  if (!value) return false
  return OMEX_HASH_PATTERN.test(value.trim().toLowerCase())
}

/**
 * Evaluates whether a verification list item matches the filter query (by workflow_id or omex_hash)
 * and type filter.
 */
export function matchesVerificationFilter(
  item: VerificationListItem,
  query: string,
  typeFilter: 'all' | VerificationType = 'all'
): boolean {
  if (typeFilter !== 'all' && verificationTypeOf(item) !== typeFilter) {
    return false
  }
  const q = query.trim().toLowerCase()
  if (!q) return true
  const matchesWorkflow = item.workflow_id.toLowerCase().includes(q)
  const matchesHash = Boolean(item.omex_hash && item.omex_hash.toLowerCase().includes(q))
  return matchesWorkflow || matchesHash
}

// The backend's default workflow_id_prefix per verification type; the GUI never overrides it
const DEFAULT_ID_PREFIXES: Record<VerificationType, string> = {
  omex: 'omex-verification-',
  runs: 'runs-verification-'
}

export interface VerificationListingPage {
  rows: VerificationListItem[]
  nextCursor: string | null
  // False for backends that predate listing summaries: rows are bare IDs and omex_hash is ignored
  summaries: boolean
}

/** Reads one page of GET /verification_ids; `omexHash` is the archive filter the request was sent with. */
export function parseVerificationListing(
  res: VerificationIdsResponse,
  omexHash: string | null = null
): VerificationListingPage {
  if (Array.isArray(res.verifications)) {
    return { rows: res.verifications, nextCursor: res.next_cursor ?? null, summaries: true }
  }
  // Older backends list bare IDs and ignore omex_hash, so no row can be tied to an archive
  if (omexHash) {
    return { rows: [], nextCursor: null, summaries: false }
  }
  return {
    rows: (res.verification_ids ?? []).map(workflow_id => ({ workflow_id })),
    nextCursor: res.next_cursor ?? null,
    summaries: false
  }
}

/**
 * A verification's type: the server's `verify_type`, else the one its default ID prefix implies
 * (older backends and unloaded rows). An ID with a custom prefix has no known type.
 */
export function verificationTypeOf(item: Pick<VerificationListItem, 'workflow_id' | 'verify_type'>): VerificationType | null {
  if (item.verify_type) return item.verify_type
  if (item.workflow_id.startsWith(DEFAULT_ID_PREFIXES.omex)) return 'omex'
  if (item.workflow_id.startsWith(DEFAULT_ID_PREFIXES.runs)) return 'runs'
  return null
}

/**
 * Whether a listed run finished without a saved report. This is not evidence that its results
 * are gone: until its workflow history expires, GET /verify/{workflow_id} still serves them.
 * Only an explicit `report_stored: false` counts: unknown (null or absent) never marks a card,
 * and neither does a run with no terminal status, whose report may not be written yet.
 */
export function hasUnsavedReport(item: Pick<VerificationListItem, 'status' | 'report_stored'>): boolean {
  if (item.report_stored !== false) return false
  return item.status === 'COMPLETED' || item.status === 'FAILED' || item.status === 'RUN_ID_NOT_FOUND'
}

// The listing's marker for hasUnsavedReport. It must not claim that the results have expired:
// the listing cannot tell, and only the report view's "no longer retained" 404 can.
export const UNSAVED_REPORT_BADGE = {
  label: 'Report not saved',
  title: 'No report has been saved for this run, so its results are kept only temporarily. Open the report to see whether they are still available.'
} as const

/**
 * Whether GET /verify/{workflow_id} failed because the run exists but its results are no longer
 * retained, rather than because it is unknown or private. The backend's 404 detail says so.
 * This is the only evidence of expiry the frontend acts on.
 */
export function isExpiredResultsError(status: number | undefined, detail: unknown): boolean {
  return status === 404 && typeof detail === 'string' && /no longer retained/i.test(detail)
}

/** Parses a server timestamp, reading offset-less values as UTC (the ledger stores UTC). */
export function parseServerTimestamp(value: string): Date {
  const hasOffset = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value)
  // Python emits microseconds; not every browser parses more than millisecond precision
  const normalized = value.replace(/(\.\d{3})\d+/, '$1')
  return new Date(hasOffset ? normalized : `${normalized}Z`)
}
