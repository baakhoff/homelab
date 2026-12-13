# notes: Outline, the household wiki

Every call is a POST with a JSON body, to /<thing>.<action>. Answers are
{"data": ..., "pagination": ...}. Text is Markdown.

## Endpoints
- POST /documents.search {"query": "boiler", "limit": 10, "collectionId": "..."}
- POST /documents.list {"collectionId": "...", "limit": 25, "offset": 0, "sort": "updatedAt", "direction": "DESC"}
- POST /documents.info {"id": "..."}
- POST /documents.list {"backlinkDocumentId": "..."}   documents that link to that one; notes_backlinks pages through them
- POST /documents.list {"parentDocumentId": "...", "statusFilter": ["published", "draft", "archived"]}   documents under that one, in those states
- POST /documents.create {"title": "...", "text": "...", "collectionId": "...", "parentDocumentId": "...", "publish": true}
- POST /documents.update {"id": "...", "title": "...", "text": "...", "editMode": "replace", "lastRevision": 7}
  `"editMode": "append"` adds the text to the end and keeps the rest.
  `"replace"` (the default) rebuilds the whole page from the Markdown sent, which loses comment anchors,
  highlight colours and merged table cells.
  `lastRevision` is optional; set it to `revision` from /documents.info to refuse a stale write
- POST /documents.move {"id": "...", "collectionId": "...", "parentDocumentId": "..."}
- POST /documents.archive {"id": "..."}   and /documents.restore {"id": "..."}
- POST /documents.delete {"id": "..."}    moves it to the trash; add "permanent": true to destroy it
- POST /collections.list {}   /collections.info {"id": "..."}   /collections.create {"name": "..."}
- POST /collections.documents {"id": "..."}   the tree of documents in a collection
- POST /comments.list {"documentId": "..."}   /comments.create {"documentId": "...", "data": {...}}
- POST /users.list {}   /auth.info {}

## Example
api_call("notes", "POST", "/documents.list", body={"limit": 10})
