"""Compose conversation, agent call and assistant tool steps and transactional turn observation."""

SETTINGS = {
    "ANGEE_WORKFLOW_STEP_CLASSES.start_conversation": "angee.workflows_agents.steps.StartConversation",
    "ANGEE_WORKFLOW_STEP_CLASSES.close_conversation": "angee.workflows_agents.steps.CloseConversation",
    "ANGEE_WORKFLOW_STEP_CLASSES.agent_call": "angee.workflows_agents.steps.AgentCall",
    "ANGEE_WORKFLOW_STEP_CLASSES.call_tool": "angee.workflows_agents.tool_steps.CallTool",
    "ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES.agent_turn": "angee.workflows_agents.watches.AgentTurnWatch",
}
