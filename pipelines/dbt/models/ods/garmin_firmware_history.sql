-- Garmin Connect's firmware history, one row per device and version.
-- Read all device snapshots from raw.garmin, not just the latest copy.
-- Times are when the import saw the version, not when it was installed.
select
  concat(toString(device_id), ':', firmware_version) as firmware_key,
  device_id,
  argMax(product_name, seen_at) as product_name,
  firmware_version,
  min(seen_at) as first_seen_at,
  max(seen_at) as last_seen_at,
  count() as snapshots
from (
  select
    JSONExtract(record, 'deviceId', 'Nullable(Int64)') as device_id,
    nullIf(JSONExtractString(record, 'currentFirmwareVersion'), '') as firmware_version,
    nullIf(JSONExtractString(record, 'productDisplayName'), '') as product_name,
    ifNull(extracted_at, toDateTime64(kafka_ts, 3, 'UTC')) as seen_at
  from (
    select
      JSONExtractRaw(payload, 'record') as record,
      parseDateTime64BestEffortOrNull(JSONExtractString(payload, 'extracted_at'), 3, 'UTC') as extracted_at,
      kafka_ts
    from {{ source('raw', 'garmin') }}
    where JSONExtractString(payload, 'endpoint') = 'snapshot/devices'
  )
)
where device_id is not null and firmware_version is not null
group by device_id, firmware_version
