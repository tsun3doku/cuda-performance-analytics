SET NAMES utf8mb4;
SET time_zone = '+00:00';

CREATE TABLE IF NOT EXISTS applications (
  id INT UNSIGNED NOT NULL AUTO_INCREMENT,
  name VARCHAR(255) NOT NULL,
  created_at_utc DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)),
  PRIMARY KEY (id),
  UNIQUE KEY uq_applications_name (name)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS variants (
  id INT UNSIGNED NOT NULL AUTO_INCREMENT,
  application_id INT UNSIGNED NOT NULL,
  label VARCHAR(255) NOT NULL,
  exe_sha256 CHAR(64) NULL,
  vcs_type VARCHAR(32) NULL,
  vcs_revision VARCHAR(64) NULL,
  vcs_dirty BOOLEAN NULL,
  created_at_utc DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)),
  PRIMARY KEY (id),
  UNIQUE KEY uq_variants_app_sha (application_id, exe_sha256),
  KEY ix_variants_app_label (application_id, label),
  CONSTRAINT fk_variants_app FOREIGN KEY (application_id)
    REFERENCES applications (id) ON DELETE RESTRICT ON UPDATE RESTRICT
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS devices (
  id SMALLINT UNSIGNED NOT NULL AUTO_INCREMENT,
  name VARCHAR(255) NOT NULL,
  compute_capability VARCHAR(8) NULL,
  created_at_utc DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)),
  PRIMARY KEY (id),
  UNIQUE KEY uq_devices_name (name)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS benchmark_runs (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  application_id INT UNSIGNED NOT NULL,
  variant_id INT UNSIGNED NOT NULL,
  device_id SMALLINT UNSIGNED NULL,
  label VARCHAR(255) NULL,
  description TEXT NULL,
  parameters JSON NULL,
  started_at_utc DATETIME(6) NOT NULL,
  ended_at_utc DATETIME(6) NULL,
  created_at_utc DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)),
  PRIMARY KEY (id),
  KEY ix_runs_variant_time (variant_id, started_at_utc),
  KEY ix_runs_app_time (application_id, started_at_utc),
  CONSTRAINT fk_runs_app FOREIGN KEY (application_id)
    REFERENCES applications (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_runs_variant FOREIGN KEY (variant_id)
    REFERENCES variants (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_runs_device FOREIGN KEY (device_id)
    REFERENCES devices (id) ON DELETE RESTRICT ON UPDATE RESTRICT
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS profiling_sessions (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  run_id BIGINT UNSIGNED NOT NULL,
  profiler ENUM('systems', 'compute') NOT NULL,
  tool_version VARCHAR(64) NOT NULL,
  capture_config JSON NULL,
  artifact_path VARCHAR(1024) NOT NULL,
  artifact_sha256 CHAR(64) NOT NULL,
  started_at_utc DATETIME(6) NOT NULL,
  ended_at_utc DATETIME(6) NULL,
  created_at_utc DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)),
  PRIMARY KEY (id),
  UNIQUE KEY uq_sessions_artifact (run_id, profiler, artifact_sha256),
  KEY ix_sessions_run_time (run_id, started_at_utc),
  CONSTRAINT fk_sessions_run FOREIGN KEY (run_id)
    REFERENCES benchmark_runs (id) ON DELETE CASCADE ON UPDATE RESTRICT
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS kernels (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  application_id INT UNSIGNED NOT NULL,
  demangled_name TEXT NOT NULL,
  short_name VARCHAR(255) NULL,
  mangled_name TEXT NULL,
  name_hash CHAR(64) NOT NULL,
  created_at_utc DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)),
  PRIMARY KEY (id),
  UNIQUE KEY uq_kernels_app_hash (application_id, name_hash),
  KEY ix_kernels_app_short (application_id, short_name(191)),
  CONSTRAINT fk_kernels_app FOREIGN KEY (application_id)
    REFERENCES applications (id) ON DELETE RESTRICT ON UPDATE RESTRICT
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS graph_launches (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  session_id BIGINT UNSIGNED NOT NULL,
  graph_id BIGINT NOT NULL,
  graph_exec_id BIGINT NOT NULL,
  start_ns BIGINT NOT NULL,
  end_ns BIGINT NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_launches_exec_start (session_id, graph_exec_id, start_ns),
  KEY ix_launches_session_start (session_id, start_ns),
  CONSTRAINT fk_launches_session FOREIGN KEY (session_id)
    REFERENCES profiling_sessions (id) ON DELETE CASCADE ON UPDATE RESTRICT
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS kernel_executions (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  session_id BIGINT UNSIGNED NOT NULL,
  kernel_id BIGINT UNSIGNED NOT NULL,
  graph_launch_id BIGINT UNSIGNED NULL,
  invocation_index INT UNSIGNED NOT NULL,
  start_ns BIGINT NOT NULL,
  duration_ns BIGINT UNSIGNED NOT NULL,
  grid_x INT UNSIGNED NOT NULL,
  grid_y INT UNSIGNED NOT NULL,
  grid_z INT UNSIGNED NOT NULL,
  block_x INT UNSIGNED NOT NULL,
  block_y INT UNSIGNED NOT NULL,
  block_z INT UNSIGNED NOT NULL,
  registers_per_thread SMALLINT UNSIGNED NULL,
  local_memory_per_thread_b INT UNSIGNED NULL,
  static_shared_memory_b INT UNSIGNED NULL,
  dynamic_shared_memory_b INT UNSIGNED NULL,
  graph_id BIGINT NULL,
  graph_node_id BIGINT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_exec (session_id, kernel_id, invocation_index),
  KEY ix_exec_session_start (session_id, start_ns),
  KEY ix_exec_kernel (kernel_id),
  KEY ix_exec_launch (graph_launch_id),
  CONSTRAINT fk_exec_session FOREIGN KEY (session_id)
    REFERENCES profiling_sessions (id) ON DELETE CASCADE ON UPDATE RESTRICT,
  CONSTRAINT fk_exec_kernel FOREIGN KEY (kernel_id)
    REFERENCES kernels (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_exec_launch FOREIGN KEY (graph_launch_id)
    REFERENCES graph_launches (id) ON DELETE SET NULL ON UPDATE RESTRICT
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS kernel_session_stats (
  session_id BIGINT UNSIGNED NOT NULL,
  scope ENUM('all', 'graph') NOT NULL,
  kernel_id BIGINT UNSIGNED NOT NULL,
  calls BIGINT UNSIGNED NOT NULL,
  total_ns BIGINT UNSIGNED NOT NULL,
  p50_ns BIGINT UNSIGNED NOT NULL,
  p95_ns BIGINT UNSIGNED NOT NULL,
  max_ns BIGINT UNSIGNED NOT NULL,
  PRIMARY KEY (session_id, scope, kernel_id),
  KEY ix_kstats_kernel (kernel_id),
  CONSTRAINT fk_kstats_session FOREIGN KEY (session_id)
    REFERENCES profiling_sessions (id) ON DELETE CASCADE ON UPDATE RESTRICT,
  CONSTRAINT fk_kstats_kernel FOREIGN KEY (kernel_id)
    REFERENCES kernels (id) ON DELETE RESTRICT ON UPDATE RESTRICT
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS kernel_profiles (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  session_id BIGINT UNSIGNED NOT NULL,
  systems_session_id BIGINT UNSIGNED NULL,
  kernel_id BIGINT UNSIGNED NOT NULL,
  invocation INT UNSIGNED NOT NULL DEFAULT 1,
  report_id BIGINT UNSIGNED NOT NULL,
  device_index SMALLINT NULL,
  context_id BIGINT NULL,
  stream_id BIGINT NULL,
  report_path VARCHAR(1024) NULL,
  created_at_utc DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)),
  PRIMARY KEY (id),
  UNIQUE KEY uq_profiles_session_kernel_report (session_id, kernel_id, report_id),
  CONSTRAINT fk_profiles_session FOREIGN KEY (session_id)
    REFERENCES profiling_sessions (id) ON DELETE CASCADE ON UPDATE RESTRICT,
  CONSTRAINT fk_profiles_systems FOREIGN KEY (systems_session_id)
    REFERENCES profiling_sessions (id) ON DELETE SET NULL ON UPDATE RESTRICT,
  CONSTRAINT fk_profiles_kernel FOREIGN KEY (kernel_id)
    REFERENCES kernels (id) ON DELETE RESTRICT ON UPDATE RESTRICT
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS kernel_metrics (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  profile_id BIGINT UNSIGNED NOT NULL,
  section VARCHAR(128) NULL,
  metric_name VARCHAR(255) NOT NULL,
  metric_value DOUBLE NULL,
  metric_unit VARCHAR(64) NULL,
  PRIMARY KEY (id),
  KEY ix_metrics_profile_metric (profile_id, metric_name),
  CONSTRAINT fk_metrics_profile FOREIGN KEY (profile_id)
    REFERENCES kernel_profiles (id) ON DELETE CASCADE ON UPDATE RESTRICT
) ENGINE=InnoDB;
CREATE TABLE IF NOT EXISTS logical_kernels (
  id INT UNSIGNED NOT NULL AUTO_INCREMENT,
  application_id INT UNSIGNED NOT NULL,
  name VARCHAR(255) NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uq_logical_app_name (application_id, name),
  CONSTRAINT fk_logical_app FOREIGN KEY (application_id)
    REFERENCES applications (id) ON DELETE RESTRICT ON UPDATE RESTRICT
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS kernel_group_members (
  kernel_id BIGINT UNSIGNED NOT NULL,
  application_id INT UNSIGNED NOT NULL,
  logical_kernel_id INT UNSIGNED NOT NULL,
  PRIMARY KEY (kernel_id),
  KEY ix_group_members_logical (logical_kernel_id),
  KEY ix_group_members_app (application_id),
  CONSTRAINT fk_members_kernel FOREIGN KEY (kernel_id)
    REFERENCES kernels (id) ON DELETE CASCADE ON UPDATE RESTRICT,
  CONSTRAINT fk_members_app FOREIGN KEY (application_id)
    REFERENCES applications (id) ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT fk_members_logical FOREIGN KEY (logical_kernel_id)
    REFERENCES logical_kernels (id) ON DELETE CASCADE ON UPDATE RESTRICT
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS schema_meta (
  id TINYINT UNSIGNED NOT NULL,
  version INT UNSIGNED NOT NULL,
  updated_at_utc DATETIME(6) NOT NULL DEFAULT (UTC_TIMESTAMP(6)),
  PRIMARY KEY (id)
) ENGINE=InnoDB;

