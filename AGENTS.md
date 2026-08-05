# Agent Instructions

- Treat conversion and file moves as potentially destructive; preserve source files unless a behavior change is requested.
- Keep source paths configurable. Do not add machine-specific paths.
- Preserve the existing conversion logging and error reporting when changing conversion behavior.
- Prefer small, tested changes and add dependencies only when needed.
- Do not edit generated logs, virtual environments, or duplicate `Copy` scripts unless explicitly requested.
- After reviewing `git status`, commit and push intentional changes with a brief summary:

  ```powershell
  git add -A
  git commit -m "Brief summary of changes"
  git push -u origin (git branch --show-current)
  ```
