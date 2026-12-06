import type { BaseAddonRoute } from "@angee/app";
import { defineBaseAddon, resourcePageRoutes, type MenuDeclarations } from "@angee/app";
import { lazyRouteComponent } from "@tanstack/react-router";
import { Briefcase, ClipboardCheck, Copy, Kanban, ListChecks } from "lucide-react";

import { projectForm, taskForm } from "./record-forms";
import { enProjectsMessages } from "./i18n";
import { PROJECT_MODEL, TASK_MODEL } from "./resources";
import { ProjectPhaseControl } from "./project-phase";
import { RecordActivitiesPane } from "./RecordActivitiesPane";

export {
  MILESTONE_MODEL,
  PARTICIPANT_MODEL,
  PROJECT_MODEL,
  TASK_MODEL,
} from "./resources";
/** The manager's phase dropdown for one project, composable onto a consumer's project page. */
export { ProjectPhaseControl } from "./project-phase";
export { PROJECT_TEMPLATES, PROJECTS_OUTSIDE_TEMPLATES, projectListDeclaration, useProjectListDeclaration, projectGanttSpec, projectRecordTabs, projectRecordTabsFor, projectTimelineSpec, projectTimelineTab, useProjectFormDeclaration, type ProjectFormSelection, type ProjectTabSelection } from "./project-declarations";
export { TASKS_OUTSIDE_TEMPLATES, taskRecordTabs, taskRecordTabsFor, useTaskListDeclaration } from "./task-declarations";
export { TASK_ACTION_FIELDS, offersTaskAction, useTaskFormDeclaration, type TaskFormSelection } from "./task-actions";
export { TaskBoardSurface, type TaskBoardSurfaceProps } from "./task-board-surface";

const projectsRoutes: readonly BaseAddonRoute[] = [
  {
    name: "projects.my-work",
    path: "/projects/my-work",
    component: lazyRouteComponent(
      () => import("./views/MyWorkPage"),
      "MyWorkPage",
    ),
  },
  {
    name: "projects.templates",
    path: "/projects/templates",
    component: lazyRouteComponent(
      () => import("./views/ProjectTemplatesPage"),
      "ProjectTemplatesPage",
    ),
  },
  {
    name: "projects.board",
    path: "/projects/board",
    component: lazyRouteComponent(
      () => import("./views/TaskBoardPage"),
      "TaskBoardPage",
    ),
  },
  ...resourcePageRoutes(
    "projects.projects",
    "/projects",
    lazyRouteComponent(() => import("./views/ProjectsPage"), "ProjectsPage"),
    PROJECT_MODEL,
  ),
  ...resourcePageRoutes(
    "projects.tasks",
    "/projects/tasks",
    lazyRouteComponent(() => import("./views/TasksPage"), "TasksPage"),
    TASK_MODEL,
  ),
];

const projectsMenu: MenuDeclarations = {
  "projects": { label: "Projects", icon: "projects" },
  "projects.my-work": { label: "My Work", icon: "my-work", route: "projects.my-work", parent: "projects" },
  "projects.projects": { label: "Projects", icon: "projects", route: "projects.projects", parent: "projects" },
  "projects.tasks": { label: "Tasks", icon: "project-task", route: "projects.tasks", parent: "projects" },
  "projects.board": { label: "Task board", icon: "task-board", route: "projects.board", parent: "projects" },
  "projects.templates": { label: "Templates", icon: "project-template", route: "projects.templates", parent: "projects" },
};

const projects = defineBaseAddon({
  id: "projects",
  routes: projectsRoutes,
  menus: projectsMenu,
  forms: { [PROJECT_MODEL]: projectForm, [TASK_MODEL]: taskForm },
  i18n: { projects: enProjectsMessages },
  widgets: { "projects.phase": { read: ProjectPhaseControl, edit: ProjectPhaseControl, writesOwnValue: true } },
  containers: {
    // An activity's line on the Timeline opens the Activities tab.
    "timeline#kinds": {
      "projects.activity": { content: { label: "Activities", icon: "project-task", tone: "info", verb: "Open in Activities", target: { tab: "projects.activities", focus: "activity" } } },
    },
    // The root declaration determines which records take activities.
    "record#aside": {
      "projects.activities": {
        sequence: 20,
        content: {
          when: (context) => context.route?.recordEdges?.includes("projects.Activity") ?? false,
          label: "Activities", icon: "project-task",
          render: (context) => <RecordActivitiesPane context={context} />,
        },
      },
    },
  },
  icons: {
    projects: Briefcase,
    "project-task": ListChecks,
    "task-board": Kanban,
    "my-work": ClipboardCheck,
    "project-template": Copy,
  },
});

export default projects;
