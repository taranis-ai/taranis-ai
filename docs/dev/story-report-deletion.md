# Deleting stories and reports

Reports keep their stories in `report_item_story`, whose `story_id` foreign key is `ON DELETE RESTRICT`. The database refuses to delete a story that is still linked to a report. Every deletion path therefore follows three rules:

- **A story in a report is not deleted directly.** The user gets 409 or 400 and has to remove the story from the report first.
- **Paths that delete empty stories detach them first.** They remove the story from the report and its STORY fields, and they record a report revision. Admin "delete all stories" is the exception: it only removes the links and leaves STORY fields and product renders as they are.
- **Races end in 409.** Attach and delete both advance the story `revision`. Whichever request loses fails stale, and the user reloads and retries.

## User deletes a story

```mermaid
flowchart TD
    req(["DELETE /api/assess/story/{id}"]) --> perm{"Logged in with<br/>ASSESS_DELETE?"}
    perm -- no --> e1["401 / 403"]
    perm -- yes --> found{"Story exists?"}
    found -- no --> e2["404"]
    found -- yes --> rep{"Story in a report?"}
    rep -- yes --> e3["409<br/>story is in a report"]
    rep -- no --> acl{"Write access to<br/>all its news items?"}
    acl -- no --> e4["403<br/>nothing deleted"]
    acl -- yes --> rev{"Story revision<br/>still current?"}
    rev -- "no, attached meanwhile" --> e5["409<br/>reload and retry"]
    rev -- yes --> del["Delete news items, votes,<br/>tags and the story"]
    del --> ok(["200<br/>MISP jobs cancelled"])

    classDef err fill:#fde2e1,stroke:#d1242f,color:#82071e
    classDef good fill:#dafbe1,stroke:#1a7f37,color:#0a3622
    class e1,e2,e3,e4,e5 err
    class ok good
```

All checks run in one transaction: if any of them fails, nothing is deleted.

### Other paths that delete stories

| Path | Story in a report | Report history |
| --- | --- | --- |
| Delete a news item | 400 for any news item of that story | – |
| Ungroup a story | 400 | – |
| Ungroup news items | 409; with `confirm` the emptied story is detached | revision `ungroup_news_items` |
| Merge, group or move items | links move to the surviving story | revision `group_stories` / `move_items_to_story` |
| Source force-delete | emptied stories are detached, product renders cleared | revision `delete_empty_story` |
| Startup cleanup of empty stories | same as source force-delete | revision `delete_empty_story` |
| Admin "delete all stories" | all links removed first | no revision |

## User deletes a report

```mermaid
flowchart TD
    req(["DELETE /api/analyze/report-items/{id}"]) --> perm{"Logged in with<br/>ANALYZE_DELETE?"}
    perm -- no --> e1["401 / 403"]
    perm -- yes --> found{"Report exists?"}
    found -- no --> e2["404"]
    found -- yes --> acl{"Write access<br/>(ACL and TLP)?"}
    acl -- no --> e3["403"]
    acl -- yes --> prod{"Used in a product?"}
    prod -- yes --> e4["409<br/>report is used in a product"]
    prod -- no --> rev{"Revisions of its<br/>stories still current?"}
    rev -- no --> e5["409<br/>reload and retry"]
    rev -- yes --> detach["Detach its stories<br/>story revision report_detach"]
    detach --> del["Delete the report with its<br/>attributes, comments and history"]
    del --> ok(["200<br/>stories stay, MISP jobs refreshed"])

    classDef err fill:#fde2e1,stroke:#d1242f,color:#82071e
    classDef good fill:#dafbe1,stroke:#1a7f37,color:#0a3622
    class e1,e2,e3,e4,e5 err
    class ok good
```

The stories stay and record a `report_detach` revision. The report's own revision history is deleted with the report.
