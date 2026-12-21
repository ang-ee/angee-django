import { defineBaseAddon, resourcePageRoutes } from "@angee/app";
import { Column, Field, Form, List, ResourceList } from "@angee/ui";

const MODEL = "notes.Note";

function NotesPage() {
  return (
    <ResourceList resource={MODEL} placement="inline" routed>
      <List resource={MODEL} order={{ updated_at: "DESC" }}>
        <Column field="title" />
        <Column field="status" widget="statusBadge" />
        <Column field="word_count" align="right" />
        <Column field="updated_at" />
      </List>
      <Form resource={MODEL}>
        <Field name="title" title />
        <Field name="status" widget="statusbar" status />
        <Field name="is_starred" />
        <Field name="reminder_at" widget="datetime" />
        <Field name="tags" widget="tagInput" />
        <Field name="body" widget="markdown.editor" />
      </Form>
    </ResourceList>
  );
}

export default defineBaseAddon({
  id: "notes",
  routes: resourcePageRoutes("notes.home", "/notes", NotesPage, MODEL),
  menus: { notes: { label: "Notes", route: "notes.home", icon: "notes" } },
});
