"""Register the knowledge contribution workflow steps."""

SETTINGS = {
    "ANGEE_WORKFLOW_STEP_CLASSES.knowledge_read_page": (
        "angee.workflows_knowledge.steps.ReadKnowledgePage"
    ),
    "ANGEE_WORKFLOW_STEP_CLASSES.knowledge_file_pages": (
        "angee.workflows_knowledge.steps.FileKnowledgePages"
    ),
    "ANGEE_WORKFLOW_STEP_CLASSES.knowledge_file_page_text": (
        "angee.workflows_knowledge.steps.SelectFilePageText"
    ),
    "ANGEE_WORKFLOW_STEP_CLASSES.knowledge_check_contribution": (
        "angee.workflows_knowledge.steps.CheckKnowledgeContribution"
    ),
    "ANGEE_WORKFLOW_STEP_CLASSES.knowledge_contribute_pages": (
        "angee.workflows_knowledge.steps.ContributeKnowledgePages"
    ),
}
