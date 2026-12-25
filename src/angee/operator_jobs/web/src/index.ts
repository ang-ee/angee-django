import { defineBaseAddon } from "@angee/app";
import { lazyRouteComponent } from "@tanstack/react-router";

import { enOperatorJobs } from "./i18n";

const name = "operator_jobs.workers";

export default defineBaseAddon({
  id: "operator_jobs",
  routes: [{
    name,
    path: "/operator/workers",
    component: lazyRouteComponent(() => import("./WorkersPage"), "WorkersPage"),
  }],
  menus: {
    [name]: { label: enOperatorJobs.title, route: name, parent: "operator", icon: "server" },
  },
  i18n: { operatorJobs: enOperatorJobs },
  statusTones: { certified: "success" },
});
