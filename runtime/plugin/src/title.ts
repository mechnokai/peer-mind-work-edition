/**
 * Deterministic session title generator with zero auxiliary LLM inference.
 */

const GREETING_RE = /^(?:hey|hi|hello)[,\s]+/i;
const LEAD_IN_RE =
  /^(?:can we|could we|please|tell me|what is|what are|which|how do i|let'?s)\s+/i;
const TOPIC_RE = /^(?:talk about|discuss)\s+/i;

export function generateDeterministicTitle(
  prompt: string,
  maxLength = 56,
): string {
  let cleaned = (prompt ?? "").replace(/\s+/g, " ").trim();
  if (!cleaned) {
    return "Untitled Peer Session";
  }

  cleaned = cleaned.replace(GREETING_RE, "").trim();
  cleaned = cleaned.replace(LEAD_IN_RE, "").trim();
  cleaned = cleaned.replace(TOPIC_RE, "").trim();
  cleaned = cleaned.replace(/[?!.,;:]+$/g, "").trim();
  if (!cleaned) {
    return "Untitled Peer Session";
  }

  if (cleaned.length > maxLength) {
    const slice = cleaned.slice(0, Math.max(1, maxLength - 3));
    const lastSpace = slice.lastIndexOf(" ");
    const truncated = lastSpace > 10 ? slice.slice(0, lastSpace) : slice;
    cleaned = `${truncated.replace(/[.,;:-]+$/g, "").trim()}...`;
  }

  return cleaned.charAt(0).toUpperCase() + cleaned.slice(1);
}
