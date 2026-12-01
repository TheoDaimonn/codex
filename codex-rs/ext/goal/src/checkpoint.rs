use std::collections::BTreeMap;
use std::sync::Mutex;

use codex_extension_api::ToolPayload;
use codex_extension_api::ToolStartInput;
use codex_protocol::plan_tool::StepStatus;
use codex_protocol::plan_tool::UpdatePlanArgs;
use serde::Deserialize;

#[derive(Default)]
pub(crate) struct PendingSteps(Mutex<BTreeMap<String, PendingStep>>);

pub(crate) struct PendingStep {
    pub(crate) goal_id: String,
    pub(crate) next_step: Option<String>,
    pub(crate) waiting: bool,
}

#[derive(Deserialize)]
struct Schedule {
    operation: String,
    prompt: Option<String>,
}

impl PendingSteps {
    pub(crate) fn capture(&self, input: &ToolStartInput<'_>, goal_id: String) {
        let mut next_step = None;
        let mut waiting = false;
        if input.tool_name.is_default_namespace()
            && let ToolPayload::Function { arguments } = input.payload
        {
            match input.tool_name.name.as_str() {
                "update_plan" => {
                    if let Ok(plan) = serde_json::from_str::<UpdatePlanArgs>(arguments) {
                        let next = plan
                            .plan
                            .iter()
                            .find(|p| matches!(p.status, StepStatus::InProgress))
                            .or_else(|| {
                                plan.plan
                                    .iter()
                                    .find(|p| matches!(p.status, StepStatus::Pending))
                            });
                        next_step = Some(
                            next.map_or_else(String::new, |p| p.step.chars().take(240).collect()),
                        );
                    }
                }
                "schedules" => {
                    if let Ok(schedule) = serde_json::from_str::<Schedule>(arguments)
                        && schedule.operation == "sleep"
                    {
                        waiting = true;
                        next_step = schedule.prompt.map(|p| p.chars().take(240).collect());
                    }
                }
                _ => {}
            }
        }
        self.0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .insert(
                input.call_id.to_owned(),
                PendingStep {
                    goal_id,
                    next_step,
                    waiting,
                },
            );
    }

    pub(crate) fn finish(&self, call_id: &str) -> Option<PendingStep> {
        self.0
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .remove(call_id)
    }
}
