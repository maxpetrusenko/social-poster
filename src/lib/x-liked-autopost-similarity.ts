/**
 * Check if repost text is almost identical to source (avoid redundant source links)
 */

/**
 * Calculate normalized similarity between two texts
 * Returns 0.0 (completely different) to 1.0 (identical)
 */
export function calculateTextSimilarity(text1: string, text2: string): number {
  const words1 = tokenizeForComparison(text1);
  const words2 = tokenizeForComparison(text2);

  if (words1.length === 0 && words2.length === 0) return 1.0; // Both empty = identical
  if (words1.length === 0 || words2.length === 0) return 0.0; // One empty = different

  const set1 = new Set(words1);
  const set2 = new Set(words2);

  const intersection = new Set([...set1].filter((x) => set2.has(x)));
  const union = new Set([...set1, ...set2]);

  return intersection.size / union.size;
}

/**
 * Calculate unique-word containment between two texts:
 * overlap_words / min(|words(text1)|, |words(text2)|).
 * Catches near-verbatim clones where one text is shorter or swaps a few words.
 */
export function calculateWordContainment(text1: string, text2: string): number {
  const words1 = tokenizeForComparison(text1);
  const words2 = tokenizeForComparison(text2);

  if (words1.length === 0 && words2.length === 0) return 1.0;
  if (words1.length === 0 || words2.length === 0) return 0.0;

  const set1 = new Set(words1);
  const set2 = new Set(words2);
  const minSize = Math.min(set1.size, set2.size);
  if (minSize === 0) return 0.0;

  let overlap = 0;
  for (const word of set1) {
    if (set2.has(word)) overlap += 1;
  }

  return overlap / minSize;
}

/**
 * Find maximal verbatim normalized word spans of length >= n shared between
 * draftText and sourceText. Returns deduplicated spans in draft order.
 */
export function findSharedNgrams(draftText: string, sourceText: string, n = 5): string[] {
  if (n <= 0) return [];
  const draftWords = tokenizeForComparison(draftText);
  const sourceWords = tokenizeForComparison(sourceText);

  if (draftWords.length < n || sourceWords.length < n) return [];

  const sourcePadded = ` ${sourceWords.join(" ")} `;
  const spans: string[] = [];
  const seen = new Set<string>();

  let i = 0;
  while (i <= draftWords.length - n) {
    const window = draftWords.slice(i, i + n).join(" ");
    if (sourcePadded.includes(` ${window} `)) {
      let end = i + n;
      while (
        end < draftWords.length &&
        sourcePadded.includes(` ${draftWords.slice(i, end + 1).join(" ")} `)
      ) {
        end += 1;
      }
      const span = draftWords.slice(i, end).join(" ");
      if (!seen.has(span)) {
        seen.add(span);
        spans.push(span);
      }
      i = end;
    } else {
      i += 1;
    }
  }

  return spans;
}

function tokenizeForComparison(text: string): string[] {
  const normalized = normalizeForComparison(text);
  return normalized ? normalized.split(/\s+/).filter(Boolean) : [];
}

/**
 * Normalize text for comparison (lowercase, remove URLs, punctuation, whitespace)
 */
function normalizeForComparison(text: string): string {
  return text
    .toLowerCase()
    .replace(/https?:\/\/[^\s]+/g, "") // Remove URLs
    .replace(/[^\w\s]/g, "") // Remove punctuation
    .replace(/\s+/g, " ") // Normalize whitespace
    .trim();
}

/**
 * Check if repost should include source link based on similarity
 * 
 * @param repostText - The rewritten/reposted text
 * @param sourceText - The original source text
 * @param threshold - Similarity threshold (0.0-1.0), default 0.75
 * @returns true if source link should be included (texts are meaningfully different)
 */
export function shouldIncludeSourceLink(
  repostText: string,
  sourceText: string,
  threshold = 0.75
): boolean {
  const similarity = calculateTextSimilarity(repostText, sourceText);
  
  // If similarity is above threshold, texts are too similar - skip source link
  return similarity < threshold;
}
