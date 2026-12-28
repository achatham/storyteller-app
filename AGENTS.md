---
description: Default git workflow for storyteller-app — always commit and push completed work to master unless instructed otherwise.
---

# Git & Deployment Workflow

- After completing and verifying a requested change, **always commit and push directly to `master`** unless the user explicitly specifies otherwise (e.g., to use a branch/PR or keep changes local).
- Pushing to `master` automatically triggers [`.github/workflows/deploy.yml`](.github/workflows/deploy.yml) (ruff, pytest, Cloud Run service + jobs, Firebase Hosting, and Firestore rules/indexes).
- In your final summary, report the commit hash, pushed branch (`master`), and note any checks that could not run locally.
