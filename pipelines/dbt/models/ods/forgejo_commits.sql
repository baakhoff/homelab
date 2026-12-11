-- One row per commit on a repository's default branch, on the lab's git
-- server. A fork shares its commits with the original, so a commit is keyed
-- by its address, which names the repository, not by its sha alone. Names,
-- not email addresses.
select
  id as commit_key,
  extract(JSONExtractString(record, 'html_url'), '://[^/]+/([^/]+/[^/]+)/commit/') as repository,
  JSONExtractString(record, 'sha') as sha,
  JSONExtractString(record, 'commit', 'message') as message,
  JSONExtractString(record, 'commit', 'author', 'name') as author_name,
  JSONExtractString(record, 'author', 'login') as author_login,
  {{ ts("JSONExtractString(record, 'commit', 'author', 'date')") }} as authored_at,
  {{ ts("JSONExtractString(record, 'commit', 'committer', 'date')") }} as committed_at,
  length(JSONExtractArrayRaw(record, 'parents')) as parents,
  extracted_at
from ({{ snapshot_records('forgejo', 'commits') }})
