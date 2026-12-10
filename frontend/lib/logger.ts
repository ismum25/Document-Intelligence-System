/** Leveled console logging. Dev shows debug; production keeps warnings and errors.
 *  Log IDs and codes only: never form values, document text or tokens. */
type Fields = Record<string, string | number | boolean | null | undefined>;

const order = { debug: 10, info: 20, warn: 30, error: 40 } as const;
type Level = keyof typeof order;
const threshold = process.env.NODE_ENV === "production" ? order.warn : order.debug;

function emit(level: Level, event: string, fields: Fields = {}): void {
  if (order[level] < threshold) return;
  const line = `[docintel] ${event}`;
  const sink = level === "debug" ? console.debug : console[level];
  sink(line, fields);
}

export const logger = {
  debug: (event: string, fields?: Fields) => emit("debug", event, fields),
  info: (event: string, fields?: Fields) => emit("info", event, fields),
  warn: (event: string, fields?: Fields) => emit("warn", event, fields),
  error: (event: string, fields?: Fields) => emit("error", event, fields),
};
