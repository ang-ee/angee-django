/**
 * Resolve `value` against `base` only when both land on the same origin.
 * Missing or malformed inputs fail closed with `null`.
 *
 * @kind null
 * @reason URL policy infrastructure shared by rendered-content and redirect boundaries.
 */
export function sameOriginUrl(
  value: string,
  base: string | URL | undefined = globalThis.location?.href,
): URL | null {
  if (!base) return null;
  try {
    const reference = new URL(base);
    const resolved = new URL(value, reference);
    return resolved.origin === reference.origin ? resolved : null;
  } catch {
    return null;
  }
}

/** Whether `value` is an HTTP(S) network address outside `base`'s origin.
 * Non-network addresses are local to this policy; a network address whose
 * origin cannot be established fails closed as cross-origin.
 *
 * @kind null
 * @reason URL policy infrastructure shared by rendered-content boundaries.
 */
export function isCrossOriginHttpUrl(
  value: string,
  base: string | URL | undefined = globalThis.location?.href,
): boolean {
  const address = value.trim();
  const looksNetworkAddress = /^(?:https?:|[\\/]{2})/i.test(address);
  if (!base) return looksNetworkAddress;
  try {
    const reference = new URL(base);
    const resolved = new URL(address, reference);
    return (resolved.protocol === "http:" || resolved.protocol === "https:")
      && resolved.origin !== reference.origin;
  } catch {
    return looksNetworkAddress;
  }
}

/**
 * The non-opaque origin of `value`, resolved against the current page when one
 * exists. Missing, malformed and opaque URLs have no origin.
 *
 * @kind null
 * @reason URL policy infrastructure shared by rendered-content boundaries.
 */
export function urlOrigin(
  value: string,
  base: string | URL | undefined = globalThis.location?.href,
): string | null {
  try {
    const resolved = base ? new URL(value, base) : new URL(value);
    return resolved.origin === "null" ? null : resolved.origin;
  } catch {
    return null;
  }
}
