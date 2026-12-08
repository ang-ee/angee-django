import { expect, GraphQLClient, requireGraphQLData, roleStatePath } from "@angee/e2e";

import { NotesPage } from "../pages/notes-page";
import { RecordAside } from "../pages/record-aside";
import { test } from "./fixtures/notes";

test.use({ storageState: roleStatePath("alice") });

test("a scheduled activity needs its assignee until completion moves it to Done", async ({ page, note }) => {
  const aside = new RecordAside(page);
  const title = `Review ${note.id}`;
  const consoleApi = new GraphQLClient(page.request, "/graphql/console/");
  let activityId: string | undefined;
  await new NotesPage(page).openNote(note.id);
  await aside.open("Activities");

  await test.step("schedule through the Activities pane and show its assignee under Planned", async () => {
    const input = aside.root.getByRole("textbox", { name: "What needs doing", exact: true });
    await input.fill(title);
    // Submit from the field: the toolbar also has a Schedule icon button.
    await input.press("Enter");
    const planned = aside.root.getByRole("region", { name: "Planned", exact: true });
    const row = planned.getByRole("listitem").filter({ hasText: title });
    await expect(row).toBeVisible();
    const { record_activities } = requireGraphQLData(await consoleApi.query<{
      record_activities: Array<{ id: string; title: string; assignee: { username: string; display_name: string } | null }>;
    }>(`query ScheduledActivity($id: ID!) {
      record_activities(model_label: "notes.Note", record_id: $id) { id title assignee { username display_name } }
    }`, { id: note.id }));
    const activity = record_activities.find((activity) => activity.title === title);
    activityId = activity?.id;
    expect(activityId).toBeTruthy();
    const assignee = activity?.assignee;
    expect(assignee?.username).toBe("alice");
    await expect(row).toContainText(assignee!.display_name || assignee!.username);
    await expect(aside.scope("Planned")).toHaveText(/Planned\s*1/);
  });

  await test.step("the Timeline includes the activity; the header opens its Needs you scope", async () => {
    await aside.open("Timeline");
    await expect(aside.line(/Open in Activities/, title)).toBeVisible();
    await expect(aside.needsYou).toHaveAccessibleName("Needs you · 1");
    await aside.open("Discussion");
    await aside.needsYou.click();
    await expect(page).toHaveURL((url) => url.searchParams.get("chatterTab") === "timeline.rail" &&
      url.searchParams.get("chatterFocus") === "needs-me" &&
      url.searchParams.get("chatterFrom") === "timeline.rail" && !url.searchParams.has("chatterTarget"));
    await expect(aside.tab("Timeline")).toHaveAttribute("aria-selected", "true");
    await expect(aside.scope("Needs you")).toHaveAttribute("aria-pressed", "true");
    await expect(aside.line(/Open in Activities/, title)).toBeVisible();
    await expect(aside.line(/View change/)).toHaveCount(0);
  });

  await test.step("complete the activity; Done gains it and Needs you clears", async () => {
    await aside.line(/Open in Activities/, title).click();
    await expect(page).toHaveURL((url) => url.searchParams.get("chatterTab") === "projects.activities" &&
      url.searchParams.get("chatterTarget") === activityId && url.searchParams.get("chatterFocus") === "activity" &&
      url.searchParams.get("chatterFrom") === "timeline.rail");
    await expect(aside.tab("Activities")).toHaveAttribute("aria-selected", "true");
    const planned = aside.root.getByRole("region", { name: "Planned", exact: true });
    await aside.completeActivity(title);
    const { record_activities } = requireGraphQLData(await consoleApi.query<{
      record_activities: Array<{ id: string; state: string }>;
    }>(`query CompletedActivity($id: ID!) {
      record_activities(model_label: "notes.Note", record_id: $id) { id state }
    }`, { id: note.id }));
    const completed = record_activities.find((activity) => activity.id === activityId);
    expect(completed?.state).toBe("DONE");
    await expect(aside.scope("Planned")).toHaveText(/Planned\s*0/);
    await expect(planned).toHaveCount(0);
    await aside.scope("Done").click();
    await expect(aside.scope("Done")).toHaveAttribute("aria-pressed", "true");
    await expect(aside.root.getByRole("region", { name: "Done", exact: true })
      .getByRole("listitem").filter({ hasText: title })).toBeVisible();
    await expect(aside.needsYou).toHaveCount(0);
    await aside.open("Timeline");
    await aside.scope("All").click();
    await expect(aside.line(/Open in Activities/, title)).toContainText("Done");
    await expect(aside.scope("Needs you")).toHaveCount(0);
  });
});
