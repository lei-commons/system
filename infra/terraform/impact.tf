# The anomaly impact replay (lc_ingest.impact, docs/anomaly-impact.md; owner, 2026-12-26): before the anomaly rules
# are enforced on production data (config/sources.yaml volume_guard.anomalies_in_production), what they would do to
# every production source's stored records. Isolated by identity: lc-impact can read the data bucket and write only
# the report bucket below (iam.tf); it can't write a store, the database, the snapshots or a release, and it isn't
# a gateway caller, so on the sealed jobs network it reaches Google APIs only (network.tf).
#
# The job runs the ingest-bulk image (lc_ingest is in it) with its own command. deploy-ingest-bulk.yml pushes that
# image as :latest too, rolls each new one out to this job, and starts the job once, the first time it finds it has
# never run; after that only the owner starts it, from the admin page (lc_core.actions OWNER_RUN_JOBS).

locals {
  impact_config = local.cycle_config.anomaly_impact # config/cycle.yaml anomaly_impact (lc_core.cycle checks it)
}

# The replay's reports: <day>/summary.json and <day>/sources/<source>.json. Private, and deleted after
# anomaly_impact.report_retain_days.
resource "google_storage_bucket" "impact" {
  name                        = "${local.bucket_prefix}-anomaly-impact"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  lifecycle_rule {
    condition {
      age = local.impact_config.report_retain_days
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.apis]
}

resource "google_cloud_run_v2_job" "anomaly_impact" {
  count = var.cycle_enabled ? 1 : 0

  name                = "anomaly-impact"
  location            = var.region
  deletion_protection = false

  template {
    # The tasks share the sources between them, the largest stores first (lc_ingest.impact assign).
    task_count  = local.impact_config.tasks
    parallelism = local.impact_config.tasks

    template {
      service_account = google_service_account.sa["impact"].email
      max_retries     = 0
      timeout         = "${lookup(local.cycle_config.timeouts_minutes, "anomaly-impact", local.cycle_config.timeouts_minutes["default"]) * 60}s" # config/cycle.yaml

      # All traffic through the sealed jobs network, like every job: Google APIs by private DNS, nothing else.
      vpc_access {
        egress = "ALL_TRAFFIC"
        network_interfaces {
          network    = google_compute_network.jobs.id
          subnetwork = google_compute_subnetwork.jobs.id
        }
      }

      containers {
        image   = "${local.image_base}/ingest-bulk:latest"
        command = ["python", "-m", "lc_ingest.impact"]
        resources {
          # One shard's compressed bytes at a time, streamed record by record; nothing is written to the local disk.
          limits = { cpu = "1", memory = "2Gi" }
        }
        env {
          name  = "LC_DATA_BUCKET"
          value = google_storage_bucket.data.name
        }
        env {
          name  = "LC_IMPACT_BUCKET"
          value = google_storage_bucket.impact.name
        }
        env {
          name  = "LC_CONTROL_STATE_URI"
          value = "gs://${google_storage_bucket.control.name}/state.json"
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image]
  }

  depends_on = [google_project_service.apis]
}

# The owner starts it again from the admin page ("Run now", a fresh second-factor code), like the cycle's jobs.
resource "google_cloud_run_v2_job_iam_member" "site_runs_impact" {
  count = var.cycle_enabled && var.site_enabled ? 1 : 0

  location = var.region
  name     = google_cloud_run_v2_job.anomaly_impact[0].name
  role     = "roles/run.invoker"
  member   = google_service_account.sa["site"].member
}
