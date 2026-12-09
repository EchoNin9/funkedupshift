/** Only same-origin relative paths: "/x" but never "//host" or "/\host" (open-redirect guard). */
export function safeReturnTo(p: unknown): string {
  if (typeof p !== "string" || !p.startsWith("/")) return "/";
  if (p.startsWith("//") || p.startsWith("/\\")) return "/";
  return p;
}
