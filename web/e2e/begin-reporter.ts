import type { Reporter, TestCase, TestResult } from "@playwright/test/reporter";

/**
 * GRPH-3590. The `list` reporter prints a test only when it ends, so a run that was stopped
 * with every worker mid-test named none of them. This prints one line as each test starts:
 * a `started` line with no result line after it is a test that never finished.
 */
export default class BeginReporter implements Reporter {
  onTestBegin(test: TestCase, result: TestResult): void {
    const path = test.titlePath().filter(Boolean).join(" › ");
    process.stdout.write(`started [worker ${result.workerIndex}] ${path}\n`);
  }

  printsToStdio(): boolean {
    return false; // beside `list`, which owns the terminal
  }
}
