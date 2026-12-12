// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { RouterProvider, createMemoryHistory, createRootRoute, createRoute, createRouter, type RouteComponent } from "@tanstack/react-router";
import { AppRuntimeProvider, ModalsHost, ToastProvider, createRouteHref } from "@angee/ui";
import { createUiTestProviders } from "@angee/ui/testing";
import type { DocumentType } from "@angee/gql/console";
import { afterEach, expect, test, vi } from "vitest";
import type { MergePartyRecord, MergePersonRecord, PartyMergeComparison } from "./documents";
import parties from "./index";
import { MergePage } from "./MergePage";

const doubles = vi.hoisted(() => {
  const party = (id: string, display_name: string): MergePartyRecord => ({
    id, display_name, display_avatar: null, notes: null, first_met_note: null, merge_scalar_fields: ["display_name"],
    handles: [], circle_members: [], relationships: [], inbound_relationships: [],
  });
  const person = (id: string): MergePersonRecord => ({
    id, merge_scalar_fields: ["given_name"], name_prefix: "", given_name: "Ada",
    additional_name: "", family_name: "", name_suffix: "", nickname: "", birthday: null, anniversary: null,
  });
  const personStub = (id: string) => ({
    id, merge_scalar_fields: null, name_prefix: null, given_name: null, additional_name: null,
    family_name: null, name_suffix: null, nickname: null, birthday: null, anniversary: null,
  });
  const partyStub = (record: MergePartyRecord) => ({
    ...record, merge_scalar_fields: null, handles: null, circle_members: null, relationships: null, inbound_relationships: null,
  });
  const initial = { left: party("ada", "Ada Example"), right: party("grace", "A. Example"), left_person: null, right_person: null };
  const stubs = {
    left: { ...initial, left: partyStub(initial.left) },
    right: { ...initial, right: partyStub(initial.right) },
    left_person: { ...initial, left_person: personStub("ada"), right_person: person("grace") },
    right_person: { ...initial, left_person: person("ada"), right_person: personStub("grace") },
    both_people: { ...initial, left_person: personStub("ada"), right_person: personStub("grace") },
  };
  // A consumer can make PersonType a reference target; root-only hosts keep its fields required.
  const response: { data: DocumentType<typeof PartyMergeComparison> | (typeof stubs)[keyof typeof stubs] } = { data: initial };
  return {
    initial,
    stubs,
    response,
    mutate: vi.fn(async (_variables: Readonly<Record<string, unknown>>) => ({ dismiss_same_as: { id: "pair-1" } })),
  };
});
vi.mock("@angee/refine", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@angee/refine")>()),
  useAuthoredQuery: () => ({ ...doubles.response, isFetching: false, error: null }),
  useAuthoredMutation: () => [doubles.mutate, { fetching: false, error: null, reset: () => undefined }],
}));

const { Provider, clearClients } = createUiTestProviders({ apiUrl: "test://parties-merge-page" });
afterEach(() => {
  cleanup();
  clearClients();
  doubles.mutate.mockClear();
  doubles.response.data = { ...doubles.initial };
});

const routeHref = createRouteHref(parties.routes ?? []);
const COMPARISON = routeHref("parties.merge", { left: "ada", right: "grace" });
// The people list as another app mounts it, narrowed by its scope search.
const MOUNTED_PEOPLE = "/desk/people?peopleScope=UNASSIGNED";
const mergeRoute = parties.routes?.find((route) => route.name === "parties.merge");
if (mergeRoute === undefined) throw new Error("Parties must register the merge route");
const MERGE_PATH = mergeRoute.path;
const CANCEL = "Cancel";
const DISMISS = "Keep separate — never suggest again";

function renderComparison(entries: readonly string[]) {
  const root = createRootRoute();
  const page = (path: string, component: RouteComponent) => createRoute({ getParentRoute: () => root, path, component });
  const router = createRouter({
    routeTree: root.addChildren([
      page("/desk/people", () => <div>Mounted people</div>),
      page(routeHref("parties.review"), () => <div>Review queue</div>),
      page(MERGE_PATH, MergePage),
    ]),
    history: createMemoryHistory({ initialEntries: [...entries] }),
  });
  render(
    <Provider><AppRuntimeProvider runtime={{ routeHref }}><ModalsHost><ToastProvider>
      <RouterProvider router={router} />
    </ToastProvider></ModalsHost></AppRuntimeProvider></Provider>,
  );
  return router;
}

test("Cancel returns to the list the comparison was opened from, in the app that mounts it", async () => {
  const router = renderComparison([MOUNTED_PEOPLE, COMPARISON]);

  fireEvent.click(await screen.findByRole("button", { name: CANCEL }));

  await screen.findByText("Mounted people");
  expect(router.state.location.search).toEqual({ peopleScope: "UNASSIGNED" });
});

test("Keep separate saves the decision, then returns to the list it was opened from", async () => {
  const router = renderComparison([MOUNTED_PEOPLE, COMPARISON]);

  fireEvent.click(await screen.findByRole("button", { name: DISMISS }));

  await screen.findByText("Mounted people");
  expect(doubles.mutate).toHaveBeenCalledWith({ aId: "ada", bId: "grace" });
  expect(router.state.location.search).toEqual({ peopleScope: "UNASSIGNED" });
});

test("a comparison opened directly goes back to the review queue, its route parent", async () => {
  const router = renderComparison([COMPARISON]);

  fireEvent.click(await screen.findByRole("button", { name: CANCEL }));

  await screen.findByText("Review queue");
  expect(router.state.location.pathname).toBe(routeHref("parties.review"));
});

test.each(["left", "right", "left_person", "right_person", "both_people"] as const)(
  "shows the unavailable state without merge choices or actions for a %s stub",
  async (side) => {
    doubles.response.data = doubles.stubs[side];

    renderComparison([COMPARISON]);

    await screen.findByText("Records unavailable");
    expect(screen.getByText("One or both parties could not be found or are not visible to you.")).toBeTruthy();
    expect(screen.queryByRole("radio")).toBeNull();
    expect(screen.queryByRole("button", { name: /^Merge into/ })).toBeNull();
    expect(screen.queryByRole("button", { name: DISMISS })).toBeNull();
    expect(doubles.mutate).not.toHaveBeenCalled();
  },
);
