"""Register the knowledge workflow adapter's typed steps."""

SETTINGS = {
    "ANGEE_WORKFLOW_STEP_CLASSES.knowledge_read_page": (
        "angee.workflows_knowledge.steps.ReadKnowledgePage"
    ),
    "ANGEE_WORKFLOW_STEP_CLASSES.knowledge_file_pages": (
        "angee.workflows_knowledge.steps.FileKnowledgePages"
    ),
    "ANGEE_WORKFLOW_STEP_CLASSES.knowledge_check_contribution": (
        "angee.workflows_knowledge.steps.CheckKnowledgeContribution"
    ),
    "ANGEE_WORKFLOW_STEP_CLASSES.knowledge_contribute_pages": (
        "angee.workflows_knowledge.steps.ContributeKnowledgePages"
    ),
}
