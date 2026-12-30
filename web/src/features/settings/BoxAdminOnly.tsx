/** True when the API refused a box-wide settings read because the person is not the box admin. */
export function isBoxAdminRefusal(error: unknown): boolean {
  return error instanceof Error && (error as Error & { status?: number }).status === 403;
}

/** What a non-admin sees in place of a box-wide settings form. */
export function BoxAdminOnly() {
  return (
    <div role="status" className="max-w-2xl space-y-2">
      <p className="text-lead font-semibold">Only the box admin can change these settings</p>
      <p className="text-[13px] text-fg-2">
        These settings apply to the whole box. Ask the person who runs this box to change them.
      </p>
    </div>
  );
}
