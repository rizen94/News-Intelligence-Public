/**
 * Matches api/shared/article_processing_gates.article_spine_work_expected
 * using existing article fields only (no new API enums).
 */
const SUBSTANTIAL_CHARS = 500;
const MIN_ML_CHARS = 100;

export function articleSpineWorkExpected(opts: {
  content?: string | null;
  summary?: string | null;
  enrichmentStatus?: string | null;
  inStoryline?: boolean;
}): boolean {
  if (opts.inStoryline) return true;
  const c = Math.max(
    (opts.content || '').trim().length,
    (opts.summary || '').trim().length
  );
  if (c <= MIN_ML_CHARS) return false;
  const es = (opts.enrichmentStatus || '').trim();
  if (es === 'complete' && c < SUBSTANTIAL_CHARS) return false;
  if (es === 'enriched' || (es === 'complete' && c >= SUBSTANTIAL_CHARS)) return true;
  if (!es && c >= SUBSTANTIAL_CHARS) return true;
  return false;
}