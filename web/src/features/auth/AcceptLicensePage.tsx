import * as React from "react";
import { useNavigate } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { useAcceptLicense } from "@/lib/queries";

import { useAuth } from "./AuthContext";
import { messageFor } from "./LoginPage";

/** The shipped license text, served by the API (GRPH-2107). Public: read before sign-up. */
const LICENSE_URL = "/api/auth/license";

/**
 * "I agree to the license terms" for the sign-up and invite-accept forms (GRPH-2107).
 *
 * Deliberately NOT `required`: the server refuses an unticked sign-up with a 422, and the
 * form shows that refusal. A browser-only gate would hide whether the API enforces it.
 */
export function LicenseCheckbox({
  checked,
  onChange,
  id = "accept-license",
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
        aria-required="true"
        className="mt-0.5 h-3.5 w-3.5 accent-accent"
      />
      <label htmlFor={id}>
        I agree to the{" "}
        <a href={LICENSE_URL} target="_blank" rel="noreferrer" className="text-accent hover:underline">
          license terms
        </a>
      </label>
    </div>
  );
}

/**
 * Shown after sign-in to an account whose accepted license version is not the one that ships
 * now (GRPH-2107). Every other app route redirects here until it accepts. Accepting records
 * the version and time; declining signs out.
 */
export function AcceptLicensePage() {
  const { user, setUser, logout } = useAuth();
  const accept = useAcceptLicense();
  const navigate = useNavigate();
  const [error, setError] = React.useState("");
  const previous = user?.license_version_accepted;

  async function onAccept() {
    setError("");
    try {
      const u = await accept.mutateAsync();
      setUser(u);
      navigate("/", { replace: true });
    } catch (err) {
      setError(messageFor(err, "Could not record your acceptance. Please try again."));
    }
  }

  return (
    <div className="flex min-h-full items-center justify-center p-6">
      <div className="w-full max-w-sm rounded-[16px] border border-line bg-surface-3/70 p-6">
        <h1 className="mb-1 text-[16px] font-semibold">License terms</h1>
        <p className="mb-4 text-body text-muted">
          {previous
            ? "The license Graphban ships under has changed since you last agreed to it."
            : "Before you continue, please agree to the license Graphban ships under."}{" "}
          <a href={LICENSE_URL} target="_blank" rel="noreferrer" className="text-accent hover:underline">
            Read the license terms
          </a>
          {user?.license_version_current ? ` (${user.license_version_current}).` : "."}
        </p>
        {error && (
          <p className="mb-4 text-[12px] text-st-blocked" role="alert">
            {error}
          </p>
        )}
        <Button className="mb-2 w-full" disabled={accept.isPending} onClick={onAccept}>
          {accept.isPending ? "Saving…" : "I agree"}
        </Button>
        <Button variant="outline" className="w-full" onClick={logout}>
          Decline and sign out
        </Button>
      </div>
    </div>
  );
}
