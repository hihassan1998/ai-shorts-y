---
name: project-workflow
description: Project workflow rules for ai-shorts-y. Always provide a mid-sized implementation plan before making changes, and finish with a short summary plus step-by-step manual verification instructions.
---

# Project Workflow Rules

## 1. Before Making Changes: Mid-Sized Implementation Plan
Before editing code or running heavy pipeline changes, always present a concise, mid-sized implementation plan covering:
- **Goal**: What problem is being solved or what feature is being added.
- **Files to Change**: Which files will be created or modified and what each change does.
- **Pipeline / Technical Approach**: Key implementation details (e.g., models, FFmpeg filters, endpoints, UI behavior).
- **Verification Plan**: How the change will be tested.

## 2. After Completing Work: Summary & Manual Check Steps
At the end of every task, always provide:
- **Short Summary**: Bullet points of what was changed, committed, and tested.
- **How to Check Manually**: Concrete, step-by-step instructions the user can follow themselves, such as:
  1. Start the server (exact command).
  2. Open `http://localhost:3000` in a browser.
  3. Enter a specific input (e.g. type `"why the sky is blue"` and click **Generate**).
  4. What you should see at each stage (progress updates, script, scene images, video playback with motion/transitions/captions).
