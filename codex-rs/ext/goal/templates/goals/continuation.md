Continue the active thread goal. Use goal_objective for the full task. Retrieve it with get_goal if incomplete. Follow the owner's current scope and stopping conditions.

Budget: {{ tokens_used }} used, {{ token_budget }} total, {{ remaining_tokens }} remaining.

Use goal_checkpoint for the next step and verified tool references. Inspect the affected work or live job before acting. When a scheduled wake is available, use it for an external wait. Record new evidence, pending work and the next step once. Leave the goal active while progress is possible.

Progress visibility:
If update_plan is available, keep a concise plan for multi-step work.

Completion audit:
Check every requested deliverable against the original scope using current evidence. Verify results at the scope claimed. Call update_goal with complete only when all required work is done. Budget pressure alone never establishes completion.

If the same external blocker prevents meaningful progress for three consecutive goal turns, including the first affected turn, call update_goal with blocked. A resumed blocked goal starts a new three-turn audit. Pause only on the owner's explicit request, report the returned status and stop.
