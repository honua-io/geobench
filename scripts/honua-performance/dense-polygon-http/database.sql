SELECT json_build_object(
  'version', version(), 'postgis', postgis_full_version(),
  'block_size', current_setting('block_size'), 'work_mem', current_setting('work_mem'),
  'shared_buffers', current_setting('shared_buffers'), 'jit', current_setting('jit'),
  'max_parallel_workers_per_gather', current_setting('max_parallel_workers_per_gather')
);
