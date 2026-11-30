-- One row per repository on the lab's git server: whether it is a mirror of
-- GitHub (and of which address), whether it is private, its size, and when
-- it last changed and was last pulled.
select
  id as repo_id,
  JSONExtractString(record, 'full_name') as full_name,
  JSONExtractString(record, 'owner', 'login') as owner,
  JSONExtractString(record, 'name') as name,
  JSONExtractString(record, 'description') as description,
  JSONExtractBool(record, 'private') as is_private,
  JSONExtractBool(record, 'fork') as is_fork,
  JSONExtractBool(record, 'mirror') as is_mirror,
  JSONExtractBool(record, 'archived') as is_archived,
  JSONExtractBool(record, 'empty') as is_empty,
  JSONExtractString(record, 'original_url') as original_url,
  JSONExtractString(record, 'default_branch') as default_branch,
  JSONExtractString(record, 'language') as language,
  JSONExtractUInt(record, 'size') as size_kib,
  JSONExtractString(record, 'mirror_interval') as mirror_interval,
  {{ ts("JSONExtractString(record, 'mirror_updated')") }} as mirror_updated_at,
  {{ ts("JSONExtractString(record, 'created_at')") }} as created_at,
  {{ ts("JSONExtractString(record, 'updated_at')") }} as updated_at,
  extracted_at
from ({{ snapshot_records('forgejo', 'repos') }})
