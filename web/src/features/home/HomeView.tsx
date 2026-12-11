import { BoxHealth } from "@/features/home/BoxHealth";
import { SecureAddressNote, SetupStatusCard } from "@/features/home/SetupStatusCard";
import { useProjectCtx } from "@/features/ProjectContext";
import { DrainWatcherNotice, ProjectHome } from "@/features/projecthome/ProjectHome";
import { cn } from "@/lib/cn";
import { HOME_COLUMN } from "@/lib/layout";

/**
 * Self-host `/home`. The same view as hosted project home (GRPH-1067).
 * Flat links and no galaxy come from the route, not from a second layout.
 * The "Needs attention" focal number is gone on purpose.
 * The Setup status card (GRPH-1442) sits above it until the agent connection is proven or dismissed.
 * The box banners collapse into one "Box health" line (GRPH-2344), in the dashboard's own column (GRPH-2155).
 * Once the project is established (GRPH-2342) the setup card shows only a lapse, and a silent
 * stuck watcher adds its own line.
 */
export function HomeView() {
  const { active } = useProjectCtx();
  return (
    <>
      <div className={cn(HOME_COLUMN, "pt-4 empty:hidden")} data-home-column="">
        <BoxHealth>
          <SecureAddressNote />
          {active?.id ? <SetupStatusCard projectId={active.id} /> : null}
          {active?.id ? <DrainWatcherNotice projectId={active.id} /> : null}
        </BoxHealth>
      </div>
      <ProjectHome />
    </>
  );
}
