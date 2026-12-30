# Persistence handoff, version 1.0

This is the only contract with the future compression and upload system. A consumer needs no
knowledge of police data or of the collector.

A handoff is one JSON file at `archive/handoff/<department-id>/<collection-id>.json`. It is written
last, by atomic rename, after every listed file has been re-hashed. **Its existence is the
completion marker.** If there is no file, there is nothing to upload. Failed and interrupted runs do
not produce one, and quarantined files are never inside the archive root.

```json
{
  "handoff_version": "1.0",
  "collection_id": "20240102T030405Z-1a2b3c4d--alphaville-pd",
  "project_type": "police-calls",
  "department_id": "alphaville-pd",
  "run_id": "20240102T030405Z-1a2b3c4d",
  "started_at": "2024-01-02T03:04:05Z",
  "finished_at": "2024-01-02T03:14:09Z",
  "created_at": "2024-01-02T03:14:09Z",
  "location": "US/TX/alphaville-pd",
  "status": "completed",
  "coverage": "partial",
  "files": [
    {"path": "US/TX/alphaville-pd/2023/originals/example_v001.pdf", "size": 742, "sha256": "..."}
  ]
}
```

| Field | Notes |
| --- | --- |
| `handoff_version` | Reject a major version you do not know |
| `status` | Always `completed`: the archival operation finished and verified |
| `coverage` | `partial` or `unknown`: how much history is represented. Not a reason to skip |
| `location` | Department directory, relative to the archive root |
| `files[].path` | POSIX path relative to the archive root |

Guarantees:

- Paths are relative, contain no `..`, and pass through no symlink. Only regular files are listed.
- Listed files are never modified afterwards. Mutable files (`sources.json`, `memory.json`, `queue.json`, `left-out.json`, `coverage.json`,
  `department.json`, year-level `manifest.jsonl`) are not listed. A snapshot of the relevant manifest
  lines is, under `runs/<run-id>/department-results/`.
- Each handoff lists files that no earlier handoff for that department listed, including valid files
  left by an earlier failed run. The union of all handoffs is everything preserved.

A consumer should mount the archive read-only, check each size and SHA-256 again before use, keep its
own record of processed `collection_id` values, and not delete handoff files: the collector reads
them to work out what is new.
