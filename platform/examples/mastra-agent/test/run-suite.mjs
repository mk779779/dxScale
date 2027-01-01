import { resolve } from 'node:path';
import { run } from 'node:test';

const files = process.argv.slice(2).map((file) => resolve(file));
if (files.length === 0) {
  console.error('Provide at least one test file.');
  process.exitCode = 2;
} else {
  let summary;
  let executedPasses = 0;
  let skipped = false;
  let emptyFile = false;
  for await (const event of run({ files })) {
    if (event.type === 'test:fail') console.error(`Failed test: ${event.data.name}`);
    if (event.type === 'test:pass') {
      const { name, file, skip, todo, details } = event.data;
      if (skip || todo) {
        skipped = true;
      } else if (details.type === 'test') {
        // Node 24 reports a passing file wrapper when no tests were registered.
        if (name === file) emptyFile = true;
        else executedPasses += 1;
      }
    }
    if (event.type === 'test:summary' && event.data.file === undefined) {
      summary = event.data;
    }
  }

  const counts = summary?.counts;
  if (counts === undefined) {
    console.error('The test runner did not emit a suite summary.');
    process.exitCode = 1;
  } else {
    console.log(JSON.stringify({ ...counts, executedPasses }));
    if (!summary.success || emptyFile || skipped || executedPasses === 0 || counts.passed !== counts.tests) {
      console.error('Require at least one passing test and zero failures, cancellations, skips or TODOs.');
      process.exitCode = 1;
    }
  }
}
