# Retain compatibility evidence without the local storage paths, workspace
# identifiers or full receipt. The workflow fails if the rehearsal failed.
def version:
  {source, digest: (.image | split("@")[1]), migration_head, checks};

select(.status == "passed" and .phase == "upgrade-and-restore")
| {
    schema_version: 1,
    status,
    started_at,
    finished_at,
    baseline: (.baseline | version + {witness_checks: .witness.checks}),
    candidate: (.candidate | version + {
      baseline_readback_checks: .baseline_readback.checks,
      new_run_checks: .new_run.checks
    }),
    restore: (.restore | {
      migration_head,
      checks,
      baseline_readback_checks: .baseline_readback.checks,
      candidate_readback_checks: .candidate_readback.checks
    })
  }
