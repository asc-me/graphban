import { Button } from "@/components/ui/button";

/**
 * The one dismiss control for a dismissible card (GRPH-2155). Every card on a page that can
 * be hidden uses this, so they read the same: a ghost "Dismiss" text button, never an ×.
 */
export function DismissButton({ onClick, label }: { onClick: () => void; label?: string }) {
  return (
    <Button variant="ghost" size="sm" type="button" data-dismiss="" aria-label={label} onClick={onClick}>
      Dismiss
    </Button>
  );
}
