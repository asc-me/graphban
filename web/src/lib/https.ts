/** This box's HTTPS address and a trust probe from this browser (P83). */

/**
 * The HTTPS port every shipped install listens on: Compose publishes ${WEB_HTTPS_PORT:-8443}
 * (docker-compose.yml, web/Dockerfile HTTPS_PORT=8443) and the native install runs Caddy with
 * HTTPS_PORT=8443 (docs/native-install.md). This is an assumption: GRPH-1664 (backend:
 * https_url/https_port in GET /api/https) replaces it with the port the box actually reports.
 */
export const DEFAULT_HTTPS_PORT = 8443;

/**
 * The HTTPS address of this box. On an https page that is this page's own origin, port included.
 * On a plain-http page the HTTPS listener is on its own port (P83 D1), which this API does not
 * may not report; `httpsPort` (see `reportedHttpsPort`) overrides it, otherwise the shipped
 * default (8443) is assumed.
 */
export function httpsAddress(
  loc: Pick<Location, "protocol" | "hostname" | "origin"> = window.location,
  httpsPort: number = DEFAULT_HTTPS_PORT,
): string {
  if (loc.protocol === "https:") return loc.origin;
  return httpsPort === 443 ? `https://${loc.hostname}` : `https://${loc.hostname}:${httpsPort}`;
}

/**
 * The HTTPS port the box reports in GET /api/https (GRPH-1664: compose forwards WEB_HTTPS_PORT to
 * the api), or undefined when it has not reported one. `https_port` wins; otherwise the port is
 * read off `https_url`. The host is never taken from the server: its `https_url` names the
 * certificate's primary name, which need not be the host this page was opened on (GRPH-2098).
 */
export function reportedHttpsPort(
  status: { https_port?: number | null; https_url?: string | null } | null | undefined,
): number | undefined {
  if (!status) return undefined;
  if (typeof status.https_port === "number" && status.https_port > 0) return status.https_port;
  if (status.https_url) {
    try {
      const u = new URL(status.https_url);
      if (u.protocol === "https:") return u.port ? Number(u.port) : 443;
    } catch {
      /* not a URL: fall through to unreported */
    }
  }
  return undefined;
}

/** Opens the HTTPS address from this browser. Any rejection or timeout is "unknown". */
export async function probeTrust(address: string, timeoutMs = 5000): Promise<"trusted" | "unknown"> {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    await fetch(`${address}/health`, { mode: "no-cors", signal: ctl.signal, cache: "no-store" });
    return "trusted";
  } catch {
    return "unknown";
  } finally {
    clearTimeout(timer);
  }
}
