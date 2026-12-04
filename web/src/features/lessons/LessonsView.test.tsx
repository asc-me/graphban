import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { LESSONS_READ_TIMEOUT_MS, LessonsView } from "@/features/lessons/LessonsView";
import { ProjectProvider } from "@/features/ProjectContext";
import type { LessonList } from "@/lib/types";

const project = {
  id: "core", tag: "CORE", name: "Core", accent: "#c6f24e", visibility: "private",
  description: "", share_global_memory: false, auto_extract: true, mcp_enabled: true,
  embed_model: "", credential_id: null, model_override: "",
  memory_auto_reject: true, memory_write_mode: "review", memory_llm_judge: false,
  agent_adjudication: false, allow_self_review: false,
};

const emptyList = (): LessonList => ({
  enums: {
    reaches: ["project", "org"],
    lesson_classes: ["correction", "drift", "preference", "observation"],
    unclassified_filter: "unclassified",
    caught_states: ["caught", "missed", "unknown", "mixed"],
    eligibilities: ["ineligible", "eligible", "unverifiable", "promoted"],
    trends: ["dropping", "stable", "rising", "unmeasured"],
    transferability_states: ["unverified", "evidenced", "unverifiable", "overridden"],
  },
  results: [],
  total: 0,
  limit: 50,
  offset: 0,
  has_more: false,
});

const { lessonsSpy } = vi.hoisted(() => ({ lessonsSpy: vi.fn() }));

vi.mock("@/lib/api", () => ({
  api: {
    projects: vi.fn(async () => [project]),
    lessons: lessonsSpy,
  },
}));

function renderLessons() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/lessons"]}>
        <ProjectProvider>
          <Routes>
            <Route path="/lessons" element={<LessonsView />} />
          </Routes>
        </ProjectProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("Lessons catalog read failures (GRPH-2136)", () => {
  beforeEach(() => {
    lessonsSpy.mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("a rejected read shows the error with Retry, not the skeleton", async () => {
    lessonsSpy.mockRejectedValueOnce(new Error("boom")).mockResolvedValue(emptyList());
    renderLessons();

    await screen.findByRole("button", { name: "Retry" });
    expect(screen.getByRole("alert")).toHaveTextContent("could not be loaded");
    expect(screen.queryByLabelText("Loading lessons")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByText(/No published lessons in this project/)).toBeInTheDocument();
    expect(lessonsSpy).toHaveBeenCalledTimes(2);
  });

  it("a read that never answers turns into the error with Retry after the client timeout", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    lessonsSpy.mockImplementation(() => new Promise<LessonList>(() => {}));
    renderLessons();

    await waitFor(() => expect(screen.getByLabelText("Loading lessons")).toBeInTheDocument());
    await act(async () => {
      vi.advanceTimersByTime(LESSONS_READ_TIMEOUT_MS + 1);
    });

    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("did not answer in time");
    expect(screen.queryByLabelText("Loading lessons")).not.toBeInTheDocument();
  });
});
