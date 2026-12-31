import { useState } from "react";
import { Link } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { useProjectCtx } from "@/features/ProjectContext";
import {
  CreateProjectLinkDialog,
  directionWord,
  isLive,
  otherProjectId,
  projectLabel,
} from "@/features/settings/ProjectLinksPanel";
import { errorDetail } from "@/lib/errors";
import { useProjectLinks, useProjects } from "@/lib/queries";
import { settingsPath } from "@/lib/routes";

const SETTINGS_LINKS = `${settingsPath("project")}#project-links`;

/** What a link carries: its rule and contract specs, counted. Empty says so — it is not blank. */
function scopeWord(link: { rule_spec_ids?: string[]; contract_spec_ids?: string[] }): string {
  const rules = link.rule_spec_ids?.length ?? 0;
  const contracts = link.contract_spec_ids?.length ?? 0;
  if (rules + contracts === 0) return "scope: no rule or contract specs";
  return `scope: ${rules} rule ${rules === 1 ? "spec" : "specs"}, ${contracts} contract ${contracts === 1 ? "spec" : "specs"}`;
}

function isWaiting(link: { consent?: string; removed_at: string | null }): boolean {
  return !link.removed_at && link.consent === "requested";
}

/**
 * Live and waiting project links on the dashboard (GRPH-2669, GRPH-3496). Removal
 * and removed rows stay in Settings. A waiting request on the asking project
 * reads "waiting for the owner", not "no live links".
 */
export function LinkedProjectsCard() {
  const { active } = useProjectCtx();
  const projectId = active?.id ?? "";
  const links = useProjectLinks(projectId);
  const projects = useProjects();
  const [open, setOpen] = useState(false);

  if (!active) return null;

  const results = links.data?.results;
  const listed = Array.isArray(results) ? results : null;
  const live = listed?.filter((link) => isLive(link)) ?? [];
  const waiting = listed?.filter((link) => isWaiting(link)) ?? [];
  const shown = [...live, ...waiting];

  return (
    <section
      data-testid="linked-projects-card"
      aria-labelledby="linked-projects-h"
      className="mt-4 rounded-[14px] border border-line-2 bg-surface/40 p-4"
    >
      <h2 id="linked-projects-h" className="text-[13.5px] font-semibold tracking-[-0.2px]">
        Linked projects
      </h2>

      {links.isPending && <p className="mt-2 text-[12px] text-faint">Loading links.</p>}
      {links.isError && (
        <p className="mt-2 text-body text-red-500" role="alert">
          {errorDetail(links.error, "Could not load links")}
        </p>
      )}
      {links.isSuccess && listed === null && (
        <p className="mt-2 text-body text-red-500" role="status">
          The links reply did not say whether any links exist.
        </p>
      )}
      {listed !== null && listed.length === 0 && (
        <p className="mt-2 text-[12px] text-faint">This project has no links.</p>
      )}
      {listed !== null && listed.length > 0 && shown.length === 0 && (
        <p className="mt-2 text-[12px] text-faint">This project has no live links.</p>
      )}
      {shown.length > 0 && (
        <ul className="mt-2 space-y-1.5">
          {shown.map((link) => {
            const otherId = otherProjectId(link, active.id);
            const other = projectLabel(otherId, projects.data);
            const direction = directionWord(link.direction);
            const waitingHere = isWaiting(link);
            return (
              <li key={link.id} aria-label={`${direction} ${other}`} className="text-body text-fg-2">
                <span className="font-medium">{direction}</span>
                <span className="ml-2">{other}</span>
                {waitingHere ? (
                  <span data-testid="link-waiting" className="ml-2 text-[12px] text-faint">
                    {link.direction === "out"
                      ? "waiting for the owner"
                      : "waiting for the owner of this project to answer"}
                  </span>
                ) : (
                  <span data-testid="link-scope" className="ml-2 text-[12px] text-faint">
                    {scopeWord(link)}
                  </span>
                )}
              </li>
            );
          })}
        </ul>
      )}

      <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-2">
        <Button type="button" size="sm" onClick={() => setOpen(true)}>
          Link to another project
        </Button>
        <Link to={SETTINGS_LINKS} className="text-[12px] text-faint underline">
          Remove a link or see removed links in Settings
        </Link>
      </div>
      <CreateProjectLinkDialog open={open} onOpenChange={setOpen} />
    </section>
  );
}
