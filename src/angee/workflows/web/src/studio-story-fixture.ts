/** A six-step daily digest workflow and the step catalogue, as the Studio reads them; for stories that match the design boards. */
export const onePagerFixture = {
 "draft": {
  "nodes": {
   "read": {
    "next": {
     "done": "brief"
    },
    "step": "knowledge_read_page",
    "config": {
     "page": "pg_so8jaGon"
    }
   },
   "save": {
    "step": "call_tool",
    "input": {
     "body": {
      "from": "write",
      "path": [
       "output",
       "markdown"
      ]
     },
     "title": {
      "from": "write",
      "path": [
       "output",
       "title"
      ]
     },
     "vault": {
      "value": "vlt_daily"
     }
    },
    "config": {
     "tool": "create_page"
    }
   },
   "brief": {
    "next": {
     "done": "fetch"
    },
    "step": "feed_sources_from_markdown",
    "input": {
     "body": {
      "from": "read",
      "path": [
       "body"
      ]
     }
    }
   },
   "fetch": {
    "body": {
     "step": "http_fetch",
     "input": {
      "from": "item"
     },
     "config": {
      "limit": 10
     }
    },
    "next": {
     "done": "dedupe",
     "failed": "dedupe"
    },
    "step": "map",
    "input": {
     "items": {
      "from": "brief",
      "path": [
       "sources"
      ]
     }
    }
   },
   "write": {
    "next": {
     "done": "save"
    },
    "step": "agent_call",
    "input": {
     "focus": {
      "from": "brief",
      "path": [
       "focus"
      ]
     },
     "items": {
      "from": "dedupe",
      "path": [
       "items"
      ]
     }
    },
    "config": {
     "agent": "agt_writer",
     "inputs": [
      "items",
      "focus"
     ],
     "output": {
      "type": "object",
      "required": [
       "title",
       "markdown"
      ],
      "properties": {
       "title": {
        "type": "string",
        "maxLength": 120,
        "minLength": 1
       },
       "markdown": {
        "type": "string",
        "minLength": 1
       }
      },
      "additionalProperties": false
     },
     "fallback": {
      "title": "Morning one-pager (not written)",
      "markdown": "The writer gave no answer."
     },
     "prompt_template": "You are writing today's morning one-pager. The reader's brief: {input[focus]}\n\nToday's items as JSON (title, url, source, published_at): {input[items]}\n\nUse only these items. Write Markdown with short sections, each story one line with a link and why it matters. Return a title of the form 'Morning one-pager — <weekday, day month>' using the newest published_at date."
    }
   },
   "dedupe": {
    "next": {
     "done": "write"
    },
    "step": "dedupe_items",
    "input": {
     "batches": {
      "from": "fetch"
     }
    },
    "config": {
     "limit": 30
    }
   }
  },
  "results": [
   {
    "from": "save"
   }
  ]
 },
 "choices": [
  {
   "key": "agent_call",
   "label": "Call agent",
   "icon": "agent",
   "category": "Agents",
   "summary": "Ask an agent once, without tools, for an answer that matches a schema.",
   "defaults": {},
   "config_schema": {
    "type": "object",
    "properties": {
     "agent": {
      "type": "string",
      "minLength": 1,
      "label": "Agent",
      "relation": {
       "resource": "agents.Agent"
      },
      "presenceRequired": true
     },
     "prompt_template": {
      "type": "string",
      "minLength": 1,
      "label": "Prompt Template",
       "widget": "textarea",
      "presenceRequired": true
     },
     "inputs": {
      "type": "array",
      "widget": "tagInput",
      "items": {
       "type": "any",
       "widget": "json"
      },
      "label": "Inputs",
      "omittable": true
     },
     "output": {
      "type": "object",
      "label": "Output",
      "widget": "jsonSchemaFields",
      "widgetOptions": {
       "valueField": "fallback",
        "valueLabel": "If no answer"
      },
      "presenceRequired": true
     },
     "fallback": {
      "type": "object",
      "label": "Fallback",
      "widget": "json",
      "presenceRequired": true
     }
    },
    "required": [
     "agent",
     "prompt_template",
     "output",
     "fallback"
    ]
   },
   "internal": false,
   "outcomes": {
    "done": "Answered",
    "no_answer": "Fallback used",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": true
  },
  {
   "key": "archive_execute",
   "label": "Import archive unit",
   "icon": "archive",
   "category": "Integrations",
   "summary": "Import one unit of an archive.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "completed": "Completed",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "archive_gate",
   "label": "Confirm archive targets",
   "icon": "help",
   "category": "Integrations",
   "summary": "Ask a person to confirm the archive's import targets.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "mapped": "Mapped",
    "skipped": "Skipped",
    "unsupported": "Missing or incompatible targets",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "archive_probe",
   "label": "Probe archive",
   "icon": "archive",
   "category": "Integrations",
   "summary": "Find what an archive contains and propose where to import it.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "recognized": "Recognized",
    "unrecognized": "Unrecognized",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "archive_summary",
   "label": "Summarize archive import",
   "icon": "reports",
   "category": "Integrations",
   "summary": "Summarize what an archive import did, item by item.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "complete": "Complete",
    "partial": "Partial import",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "ask_decision",
   "label": "Ask decision",
   "icon": "help",
   "category": "Workflows",
   "summary": "Ask a person a configured question about the run's record.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "await_run",
   "label": "Await run",
   "icon": "bell",
   "category": "Workflows",
   "summary": "Wait for another workflow run to finish and return its result.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": true
  },
  {
   "key": "call_tool",
   "label": "Call assistant tool",
   "icon": "terminal",
   "category": "Agents",
   "summary": "Run one assistant tool with the arguments bound to it, as the run's actor.",
   "defaults": {},
   "config_schema": {
    "type": "object",
    "properties": {
     "tool": {
      "type": "string",
      "minLength": 1,
      "maxLength": 120,
      "label": "Tool",
      "presenceRequired": true
     }
    },
    "required": [
     "tool"
    ]
   },
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": true
  },
  {
   "key": "checklist_item",
   "label": "Checklist item",
   "icon": "circle-check",
   "category": "Checklists",
   "summary": "Check one checklist item, asking its question at most once.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Checked",
    "advanced": "Record updated; checks restarted",
    "stale": "Record changed; replaced by a newer check",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "checklist_unchecked",
   "label": "Record unchecked items",
   "icon": "circle-x",
   "category": "Checklists",
   "summary": "Record the checklist items that could not be checked.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "dedupe_items",
   "label": "Merge and dedupe items",
   "icon": "filter",
   "category": "Integrations",
   "summary": "Merge fetched item lists, remove duplicates and keep the newest.",
   "defaults": {
    "config": {
     "limit": 30
    }
   },
   "config_schema": {
    "type": "object",
    "properties": {
     "limit": {
      "type": "integer",
      "minimum": 1,
      "maximum": 200,
      "label": "Limit",
      "defaultValue": 30,
      "omittable": true
     }
    },
    "required": []
   },
   "internal": false,
   "outcomes": {
    "done": "Items ready",
    "empty": "No items",
    "error": "Error"
   },
   "output_schema": {
    "$defs": {
     "FeedItem": {
      "additionalProperties": false,
      "description": "One trimmed item; never the raw entry.",
      "properties": {
       "title": {
        "title": "Title",
        "type": "string"
       },
       "url": {
        "title": "Url",
        "type": "string"
       },
       "source": {
        "title": "Source",
        "type": "string"
       },
       "published_at": {
        "anyOf": [
         {
          "type": "string"
         },
         {
          "type": "null"
         }
        ],
        "default": null,
        "title": "Published At"
       }
      },
      "required": [
       "title",
       "url",
       "source"
      ],
      "title": "FeedItem",
      "type": "object"
     }
    },
    "additionalProperties": false,
    "description": "The items one source returned, newest-first as the source orders them.",
    "properties": {
     "items": {
      "items": {
       "$ref": "#/$defs/FeedItem"
      },
      "title": "Items",
      "type": "array"
     }
    },
    "required": [
     "items"
    ],
    "title": "FeedItems",
    "type": "object"
   },
   "schema_depends_on_config": false
  },
  {
   "key": "feed_sources_from_markdown",
   "label": "Read sources table",
   "icon": "list",
   "category": "Integrations",
   "summary": "Read the sources table and focus text from a brief page.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": {
    "$defs": {
     "FeedSource": {
      "additionalProperties": false,
      "description": "One source: a public URL and how to read its items.\n\n``json`` reads the list at ``items_path`` and the named fields of each entry;\n``rss`` reads RSS 2.0 ``item`` or Atom ``entry`` elements.",
      "properties": {
       "name": {
        "maxLength": 80,
        "minLength": 1,
        "title": "Name",
        "type": "string"
       },
       "url": {
        "maxLength": 2048,
        "minLength": 1,
        "title": "Url",
        "type": "string"
       },
       "format": {
        "enum": [
         "json",
         "rss"
        ],
        "title": "Format",
        "type": "string"
       },
       "items_path": {
        "items": {
         "type": "string"
        },
        "title": "Items Path",
        "type": "array"
       },
       "title_field": {
        "default": "title",
        "title": "Title Field",
        "type": "string"
       },
       "url_field": {
        "default": "url",
        "title": "Url Field",
        "type": "string"
       },
       "published_field": {
        "anyOf": [
         {
          "type": "string"
         },
         {
          "type": "null"
         }
        ],
        "default": null,
        "title": "Published Field"
       }
      },
      "required": [
       "name",
       "url",
       "format"
      ],
      "title": "FeedSource",
      "type": "object"
     }
    },
    "additionalProperties": false,
    "description": "The sources a brief lists, and its remaining text as the writer's focus.",
    "properties": {
     "sources": {
      "items": {
       "$ref": "#/$defs/FeedSource"
      },
      "title": "Sources",
      "type": "array"
     },
     "focus": {
      "title": "Focus",
      "type": "string"
     }
    },
    "required": [
     "sources",
     "focus"
    ],
    "title": "Brief",
    "type": "object"
   },
   "schema_depends_on_config": false
  },
  {
   "key": "http_fetch",
   "label": "Fetch feed",
   "icon": "link",
   "category": "Integrations",
   "summary": "Fetch one JSON or RSS feed over HTTPS and return its items.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "infer_evidence",
   "label": "Infer unresolved evidence",
   "icon": "search",
   "category": "Extraction",
   "summary": "Fill in evidence that recognition left unresolved.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "inferred": "Inferred",
    "unchanged": "Unchanged",
    "inference_failed": "Inference failed",
    "source_unavailable": "Source unavailable",
    "correspondence_required": "Correspondence required",
    "superseded": "Superseded",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "integrate_conflicts",
   "label": "Review sync conflicts",
   "icon": "help",
   "category": "Integrations",
   "summary": "Ask a person to review sync conflicts.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "integrate_rescan",
   "label": "Recheck sync coverage",
   "icon": "refresh",
   "category": "Integrations",
   "summary": "Recheck an integration's sync coverage and retry what is due.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "integrate_stream",
   "label": "Advance sync stream",
   "icon": "refresh",
   "category": "Integrations",
   "summary": "Fetch the next pages of an integration's sync stream.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "knowledge_check_contribution",
   "label": "Check knowledge contribution",
   "icon": "circle-check",
   "category": "Knowledge",
   "summary": "Check that the brief's vault can be offered before work starts.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "knowledge_contribute_pages",
   "label": "Contribute knowledge pages",
   "icon": "help",
   "category": "Knowledge",
   "summary": "Ask the destination's writers to accept the new pages.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "accepted": "Accepted",
    "declined": "Declined",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "knowledge_file_pages",
   "label": "File knowledge pages",
   "icon": "files",
   "category": "Knowledge",
   "summary": "Create the written pages in a vault, all or none.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "knowledge_read_page",
   "label": "Read knowledge page",
   "icon": "file",
   "category": "Knowledge",
   "summary": "Read a knowledge page's text and where it is filed.",
   "defaults": {
    "config": {
     "max_body_length": 20000
    }
   },
   "config_schema": {
    "type": "object",
    "properties": {
     "page": {
      "type": "string",
      "minLength": 1,
      "relation": {
       "resource": "knowledge.Page"
      },
      "nullable": true,
      "label": "Page",
      "defaultValue": null,
      "omittable": true
     },
     "max_body_length": {
      "type": "integer",
      "minimum": 1,
      "label": "Max Body Length",
      "defaultValue": 20000,
      "omittable": true
     }
    },
    "required": []
   },
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": {
    "additionalProperties": false,
    "description": "A Markdown page and its optional containing folder.",
    "properties": {
     "title": {
      "title": "Title",
      "type": "string"
     },
     "body": {
      "title": "Body",
      "type": "string"
     },
     "vault": {
      "minLength": 1,
      "relation": {
       "resource": "knowledge.Vault"
      },
      "title": "Vault",
      "type": "string"
     },
     "folder": {
      "anyOf": [
       {
        "minLength": 1,
        "relation": {
         "resource": "knowledge.Page"
        },
        "type": "string"
       },
       {
        "type": "null"
       }
      ],
      "title": "Folder"
     },
     "folder_title": {
      "anyOf": [
       {
        "type": "string"
       },
       {
        "type": "null"
       }
      ],
      "title": "Folder Title"
     }
    },
    "required": [
     "title",
     "body",
     "vault",
     "folder",
     "folder_title"
    ],
    "title": "ReadPageOutput",
    "type": "object"
   },
   "schema_depends_on_config": false
  },
  {
   "key": "map",
   "label": "Map",
   "icon": "list-ordered",
   "category": "Workflows",
   "summary": "Run one step for each item of a list and collect the results in order.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "failed": "Failed",
    "error": "Error"
   },
   "output_schema": {
    "$defs": {
     "MapItem_Any_": {
      "additionalProperties": false,
      "properties": {
       "index": {
        "minimum": 0,
        "title": "Index",
        "type": "integer"
       },
       "outcome": {
        "$ref": "#/$defs/Outcome"
       },
       "output": {
        "title": "Output"
       },
       "error": {
        "title": "Error",
        "type": "string"
       },
       "transient": {
        "title": "Transient",
        "type": "boolean"
       }
      },
      "required": [
       "index",
       "outcome"
      ],
      "title": "MapItem[Any]",
      "type": "object"
     },
     "Outcome": {
      "pattern": "^[a-z][a-z0-9_]{0,62}$",
      "type": "string"
     }
    },
    "items": {
     "$ref": "#/$defs/MapItem_Any_"
    },
    "type": "array"
   },
   "schema_depends_on_config": false
  },
  {
   "key": "parties_dedupe_review",
   "label": "Review same identity statements",
   "icon": "users",
   "category": "Parties",
   "summary": "Ask a person whether two statements describe the same party.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "merge_left": "Merged into the left party",
    "merge_right": "Merged into the right party",
    "kept_separate": "Kept separate",
    "skipped": "Skipped",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "parties_dedupe_scan",
   "label": "Find same identity statements",
   "icon": "users",
   "category": "Parties",
   "summary": "Find statements that may describe the same party.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Done",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "parties_identity_review",
   "label": "Review party identity",
   "icon": "user",
   "category": "Parties",
   "summary": "Ask a person to review a party's identity.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "applied": "Applied",
    "unchanged": "Unchanged",
    "rejected": "Rejected",
    "escalated": "Escalated",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "prepare_pages",
   "label": "Prepare document pages",
   "icon": "files",
   "category": "Extraction",
   "summary": "Prepare a document's pages for recognition.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "prepared": "Prepared",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "process_evidence",
   "label": "Retain processed evidence",
   "icon": "file",
   "category": "Extraction",
   "summary": "Interpret recognized pages and keep one revision of the evidence.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "processed": "Processed",
    "source_hold": "Source hold",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "recognize_page",
   "label": "Recognize one page",
   "icon": "eye",
   "category": "Extraction",
   "summary": "Recognize the text on one document page.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "recognized": "Recognized",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": false
  },
  {
   "key": "start_conversation",
   "label": "Start conversation",
   "icon": "comments",
   "category": "Agents",
   "summary": "Ask an agent in a conversation where it can use its tools, and wait for its answer.",
   "defaults": {},
   "config_schema": null,
   "internal": false,
   "outcomes": {
    "done": "Answer prepared",
    "no_reply": "No answer",
    "error": "Error"
   },
   "output_schema": null,
   "schema_depends_on_config": true
  }
 ]
} as const;
