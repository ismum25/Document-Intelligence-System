import type { ReactNode } from "react";

const START = "\u0002";
const STOP = "\u0003";

/** Turn the API's \u0002...\u0003 highlight markers into <mark> elements.
 *  Document text stays text: React escapes it, and no HTML string is ever injected. */
export function Snippet({ text }: { text: string }): ReactNode {
  const parts: ReactNode[] = [];
  let at = 0;
  while (at < text.length) {
    const open = text.indexOf(START, at);
    const close = open < 0 ? -1 : text.indexOf(STOP, open + 1);
    if (open < 0 || close < 0) {
      parts.push(text.slice(at).replaceAll(START, "").replaceAll(STOP, ""));
      break;
    }
    if (open > at) parts.push(text.slice(at, open).replaceAll(STOP, ""));
    parts.push(<mark key={open}>{text.slice(open + 1, close)}</mark>);
    at = close + 1;
  }
  return parts;
}
