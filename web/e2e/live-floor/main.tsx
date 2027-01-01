import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { liveFixtureFetch } from "@/features/live/liveFixture";
import { LiveView } from "@/features/live/LiveView";
import { ProjectProvider } from "@/features/ProjectContext";
// The app loads these in src/main.tsx. Without them this page draws the mono
// fallback, which is the face the outline check was measuring on the runners.
import "@fontsource/ibm-plex-sans/400.css";
import "@fontsource/ibm-plex-sans/500.css";
import "@fontsource/ibm-plex-sans/600.css";
import "@fontsource/ibm-plex-sans/700.css";
import "@fontsource/ibm-plex-mono/400.css";
import "@fontsource/ibm-plex-mono/500.css";
import "@fontsource/ibm-plex-mono/600.css";
import "@/index.css";

/**
 * GRPH-3512: the real Live page with the app's CSS and the Live fixture as its `/api`.
 * `e2e/live-floor/shoot.ts` screenshots it.
 */
window.fetch = liveFixtureFetch;
createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={["/live"]}>
      <ProjectProvider><LiveView /></ProjectProvider>
    </MemoryRouter>
  </QueryClientProvider>,
);
