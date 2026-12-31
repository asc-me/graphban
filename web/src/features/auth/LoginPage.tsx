import * as React from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/cn";

import { api, clearSignInEnded, takeSignInEnded } from "@/lib/api";
import { useConfig } from "@/lib/queries";

import { LicenseCheckbox } from "./AcceptLicensePage";
import { useAuth } from "./AuthContext";

type Mode = "signin" | "signup";

const SIGNIN_ERROR = "Invalid email or password.";
const FORGOT_HINT_ID = "login-forgot-hint";

/** Said under the sign-up checkboxes, never hidden (GRPH-2108, P109 "Registration"): every
 *  new account is registered with Ascme Labs, and there is no setting that stops it. */
export const REGISTRATION_NOTICE =
  "Your name and email are sent to Ascme Labs to register this installation.";

export function RegistrationNotice() {
  return (
    <p className="mb-4 text-[11.5px] text-muted" data-testid="registration-notice">
      {REGISTRATION_NOTICE}
    </p>
  );
}

/** "Email me Graphban product updates" (GRPH-2109, P109 "Product updates"): unchecked by
 *  default on sign-up and invite sign-up, changeable later in the profile. */
export function ProductUpdatesCheckbox({
  checked,
  onChange,
  id = "product-updates",
}: {
  checked: boolean;
  onChange: (next: boolean) => void;
  id?: string;
}) {
  return (
    <div className="mb-4 flex items-start gap-2 text-[12px] text-muted">
      <input
        id={id}
        type="checkbox"
        checked={checked}
        onChange={(e) => onChange(e.target.checked)}
        className="mt-0.5 h-3.5 w-3.5 accent-accent"
      />
      <label htmlFor={id}>Email me Graphban product updates from Ascme Labs</label>
    </div>
  );
}

export function LoginPage() {
  const { login, register } = useAuth();
  const { data: config } = useConfig();
  // A box with zero users opens on sign-up (GRPH-1581); an explicit choice always wins.
  const [picked, setPicked] = React.useState<Mode | null>(null);
  // Only an invite gets past a closed sign-up, and an invite link has its own page, so this
  // one offers no sign-up it knows would be refused (GRPH-3365). Unread config offers it.
  const signupShut = config?.signup_mode === "invite_only" || config?.signup_mode === "closed";
  const mode: Mode = signupShut
    ? "signin"
    : (picked ?? (config?.has_users === false ? "signup" : "signin"));
  const [name, setName] = React.useState("");
  const [handle, setHandle] = React.useState("");
  const [email, setEmail] = React.useState("");
  const [password, setPassword] = React.useState("");
  const [acceptLicense, setAcceptLicense] = React.useState(false);
  const [productUpdates, setProductUpdates] = React.useState(false);
  const [sent, setSent] = React.useState(false);
  const [noEmail, setNoEmail] = React.useState(false);
  const [error, setError] = React.useState("");
  // GRPH-P167: the sign-in ended at its maximum age. Read once; the page they were on is
  // restored after the next sign-in.
  const [ended] = React.useState(() => takeSignInEnded());
  const [busy, setBusy] = React.useState(false);

  const isSignup = mode === "signup";
  const authFailed = !isSignup && error === SIGNIN_ERROR;
  const canForgot = !isSignup && Boolean(email.trim()) && !busy;

  function clearError() {
    if (error) setError("");
  }

  async function onSubmit(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const form = e.currentTarget;
    if (!form.checkValidity()) {
      form.reportValidity();
      return;
    }

    setBusy(true);
    setError("");
    try {
      if (isSignup) {
        await register(name.trim(), email.trim(), handle.trim(), password, acceptLicense, undefined, productUpdates);
      } else {
        await login(email.trim(), password);
        if (ended) {
          clearSignInEnded();
          if (ended.path && ended.path !== window.location.pathname + window.location.search) {
            window.history.replaceState(null, "", ended.path);
          }
        }
      }
    } catch (err) {
      setError(
        isSignup
          ? messageFor(err, "Could not create account. That email or handle may already be in use.")
          : SIGNIN_ERROR,
      );
    } finally {
      setBusy(false);
    }
  }

  async function forgot() {
    if (!email.trim()) return;
    setBusy(true);
    setError("");
    try {
      const res = await api.requestPasswordReset(email.trim());
      if (res && res.email_configured === false) setNoEmail(true);
    } catch {
      // Swallowed on purpose. The request endpoint answers 202 for every address, so the only
      // errors reachable here are transport or the rate limit — and surfacing "429" beside an
      // email field invites a reader to infer something about the ADDRESS. The confirmation
      // below is shown either way, which is the same promise the server makes.
    } finally {
      // Set regardless of outcome, for the reason above: the message must not depend on
      // anything the server would not tell an anonymous caller.
      setSent(true);
      setBusy(false);
    }
  }

  function switchMode(next: Mode) {
    setPicked(next);
    setError("");
  }

  return (
    <div className="flex min-h-full min-w-0 items-center justify-center overflow-x-hidden p-6">
      <div className="w-full max-w-sm min-w-0">
        <div className="mb-8 flex items-center gap-3">
          <LogoMark />
          <div className="leading-none">
            <div className="text-[17px] font-bold tracking-tight">Graphban</div>
            <div className="mt-1 font-mono text-meta tracking-[0.6px] text-muted-2">
              AGENT MEMORY · LINEAR EXECUTION
            </div>
          </div>
        </div>

        <form
          onSubmit={onSubmit}
          className="rounded-[16px] border border-line bg-surface-3/70 p-6 shadow-[0_24px_60px_rgba(0,0,0,0.4)]"
        >
          <h1 className="mb-1 text-[16px] font-semibold">
            {isSignup ? "Create your account" : "Sign in"}
          </h1>
          <p className="mb-5 text-body text-muted">
            {isSignup
              ? "Set up a workspace and start capturing agent memory."
              : "Welcome back. Pick up where the agents left off."}
          </p>

          {isSignup && (
            <>
              <Field label="Name" htmlFor="signup-name">
                <Input
                  value={name}
                  onChange={(e) => {
                    setName(e.target.value);
                    clearError();
                  }}
                  autoComplete="name"
                  required
                />
              </Field>
              <Field label="Handle" htmlFor="signup-handle">
                <Input
                  value={handle}
                  onChange={(e) => {
                    setHandle(e.target.value);
                    clearError();
                  }}
                  placeholder="yourhandle"
                  autoComplete="username"
                  required
                  className="placeholder:italic"
                />
              </Field>
            </>
          )}

          <Field label="Email" htmlFor="login-email">
            <Input
              type="email"
              value={email}
              onChange={(e) => {
                setEmail(e.target.value);
                clearError();
              }}
              autoComplete={isSignup ? "email" : "username"}
              required
              aria-invalid={authFailed || undefined}
            />
          </Field>

          <Field label="Password" htmlFor="login-password">
            <Input
              type="password"
              value={password}
              onChange={(e) => {
                setPassword(e.target.value);
                clearError();
              }}
              autoComplete={isSignup ? "new-password" : "current-password"}
              required
              aria-invalid={authFailed || undefined}
            />
          </Field>

          {isSignup && (
            <>
              <LicenseCheckbox
                checked={acceptLicense}
                onChange={(v) => {
                  setAcceptLicense(v);
                  clearError();
                }}
              />
              <ProductUpdatesCheckbox checked={productUpdates} onChange={setProductUpdates} />
              <RegistrationNotice />
            </>
          )}

          {ended && !isSignup && (
            <p className="mb-4 text-[12px] text-muted" role="status" data-testid="signin-max-age">
              Your sign-in reached its maximum age. Sign in again to carry on where you were.
            </p>
          )}

          {error && (
            <p className="mb-4 text-[12px] text-st-blocked" role="alert">
              {error}
            </p>
          )}

          <Button type="submit" className="min-h-6 w-full" disabled={busy}>
            {busy
              ? isSignup
                ? "Creating account…"
                : "Signing in…"
              : isSignup
                ? "Create account"
                : "Sign in"}
          </Button>

          {!isSignup && (
            <div className="mt-3 text-center text-[12px]">
              {sent ? (
                // ALWAYS THIS SENTENCE, whether or not the address is registered. The API
                // answers 202 identically either way so it cannot be used to discover who has
                // an account here (GRPH-359); a UI that said "no account found" would
                // reintroduce the oracle the server refuses to be. "Check your inbox" rather
                // than "Email sent", because `send_email` falls back to an in-process outbox
                // and the server cannot observe delivery either.
                <span className="text-muted">
                  {noEmail
                    ? "Email is not set up on this server, so no reset link was sent. The operator can reset a password from the server with: graphban admin reset-password --email <address> (see docs/getting-started.md)."
                    : "If an account exists for that address, a reset link is on its way. Check your inbox."}
                </span>
              ) : (
                <>
                  <button
                    type="button"
                    onClick={forgot}
                    disabled={!canForgot}
                    aria-describedby={!email.trim() ? FORGOT_HINT_ID : undefined}
                    className={cn(
                      "min-h-6 rounded-sm px-0.5",
                      canForgot
                        ? "text-accent [@media(hover:hover)_and_(pointer:fine)]:hover:underline"
                        : "cursor-not-allowed text-muted-2",
                      "focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus",
                    )}
                  >
                    Forgot your password?
                  </button>
                  <p
                    id={FORGOT_HINT_ID}
                    className={cn(
                      "mt-1.5 text-small text-muted-2",
                      email.trim() && "sr-only",
                    )}
                  >
                    Enter your email above to request a reset link.
                  </p>
                </>
              )}
            </div>
          )}

          <div className="mt-5 text-center text-[12px] text-muted">
            {signupShut && config ? (
              <p>{signupShutReason(config)}</p>
            ) : isSignup ? (
              <>
                Already have an account?{" "}
                <button
                  type="button"
                  onClick={() => switchMode("signin")}
                  className="min-h-6 rounded-sm px-0.5 text-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus [@media(hover:hover)_and_(pointer:fine)]:hover:underline"
                >
                  Sign in
                </button>
              </>
            ) : (
              <>
                New here?{" "}
                <button
                  type="button"
                  onClick={() => switchMode("signup")}
                  className="min-h-6 rounded-sm px-0.5 text-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-focus [@media(hover:hover)_and_(pointer:fine)]:hover:underline"
                >
                  Create an account
                </button>
              </>
            )}
          </div>
        </form>
      </div>
    </div>
  );
}

/** Why this page offers no sign-up, and what lets the next person in (GRPH-3365). */
function signupShutReason({
  hosted_mode,
  signup_mode,
  has_users,
}: {
  hosted_mode: boolean;
  signup_mode: string;
  has_users?: boolean;
}): string {
  if (has_users === false) {
    return "This server has no accounts yet and sign-up is closed. To create the first one, set SIGNUP_MODE=open, restart the server and reload this page.";
  }
  if (hosted_mode) {
    return signup_mode === "invite_only"
      ? "Sign-up is by invitation. If you were invited, open the link in your invitation."
      : "Sign-up is closed on this server.";
  }
  return "Sign-up is closed on this server. To get an account, ask whoever runs it to set SIGNUP_MODE=open and restart it.";
}

function Field({
  label,
  htmlFor,
  children,
}: {
  label: string;
  htmlFor: string;
  children: React.ReactElement<{ id?: string }>;
}) {
  return (
    <div className="mb-4 min-w-0">
      <label
        htmlFor={htmlFor}
        className="mb-1.5 block font-mono text-[10px] uppercase tracking-wide text-faint"
      >
        {label}
      </label>
      {React.cloneElement(children, { id: htmlFor })}
    </div>
  );
}

/**
 * The text to show for a failed sign-up. The API client throws with the raw response body as
 * the message, so a pydantic 422 arrives as `{"detail":[{"msg":...}]}`; flatten that to the
 * field messages as one plain sentence. Anything else that parses as JSON falls back too, so
 * a body is never shown verbatim.
 */
export function messageFor(err: unknown, fallback: string): string {
  if (!err || typeof err !== "object" || !("message" in err) || typeof err.message !== "string") {
    return fallback;
  }
  const raw = err.message.trim();
  if (!raw.startsWith("{") && !raw.startsWith("[")) return raw || fallback;
  try {
    const detail = (JSON.parse(raw) as { detail?: unknown })?.detail;
    if (typeof detail === "string") return detail;
    // A field-level refusal: `{detail: {field, code, message}}` (e.g. the license box, GRPH-2107).
    if (detail && typeof detail === "object" && !Array.isArray(detail)) {
      const m = (detail as { message?: unknown }).message;
      if (typeof m === "string" && m) return m;
    }
    if (Array.isArray(detail)) {
      const msgs = detail
        .map((d) => (d && typeof d === "object" && typeof d.msg === "string" ? d.msg : ""))
        .filter(Boolean)
        .map((m) => m.replace(/^value error,\s*/i, "").replace(/\.$/, ""));
      if (msgs.length) return `${msgs.join(". ")}.`;
    }
  } catch {
    // not JSON after all; fall through
  }
  return fallback;
}

function LogoMark() {
  return (
    <div
      className="flex h-9 w-9 items-center justify-center rounded-[9px]"
      style={{
        background: "linear-gradient(150deg,#c6f24e,#8fd12e)",
        boxShadow: "0 0 0 1px rgba(198,242,78,.35),0 6px 18px rgba(198,242,78,.18)",
      }}
    >
      <svg width="18" height="18" viewBox="0 0 16 16" fill="none">
        <path d="M3 2v12M3 4h8M3 8h6M3 12h9" stroke="#0a0c0e" strokeWidth="1.8" strokeLinecap="round" />
      </svg>
    </div>
  );
}
