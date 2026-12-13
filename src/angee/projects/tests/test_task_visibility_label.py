"""Project task visibility labels."""

from django.apps import apps

Task = apps.get_model("projects", "Task")


def test_task_visibility_projects_its_audience_label() -> None:
    """The task owner names inherited and narrowed audiences for the widget."""

    task = Task(visibility="inherited")
    assert task.visibility_audience_label() == "Project readers and people with access to this task"
    task.visibility = "restricted"
    assert task.visibility_audience_label() == "People with access to this task"
