# Credentials the owner enters for a source on the admin page (owner decision 2026-12-24; constitution Article 2.2;
# lc_core.credentials). A source that needs one declares it in config/sources.yaml (`credential: {kind, fields}`);
# for each, one empty secret `source-credential-<id>` here. Never a value in a repository or in Terraform: the owner
# adds it as a new version from the Data sources tab (IAP re-authentication and a fresh code).
#
# Who may do what, per secret:
# - the site adds versions (the owner's action) and reads metadata (set or not, since when), never a value;
# - the conduct gateway reads the value, to log in to the source itself (conduct_proxy/sftp.py). Jobs never hold it.
# Older, unused secrets for owner-provided keys (services.tf, var.owner_key_sources) are left as they are.

locals {
  source_credentials = sort([
    for s in yamldecode(file("${path.module}/../../config/sources.yaml")).sources : s.id if try(s.credential, null) != null
  ])
  credential_site_roles = ["roles/secretmanager.secretVersionAdder", "roles/secretmanager.viewer"]
}

resource "google_secret_manager_secret" "source_credential" {
  for_each  = toset(local.source_credentials)
  secret_id = "source-credential-${each.value}"

  replication {
    auto {}
  }

  labels = {
    kind   = "source-credential"
    source = each.value
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "site_sets_credential" {
  for_each = {
    for pair in setproduct(local.source_credentials, local.credential_site_roles) : "${pair[0]}|${pair[1]}" => pair
  }

  secret_id = google_secret_manager_secret.source_credential[each.value[0]].id
  role      = each.value[1]
  member    = google_service_account.sa["site"].member
}

resource "google_secret_manager_secret_iam_member" "gateway_reads_credential" {
  for_each = google_secret_manager_secret.source_credential

  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.sa["gateway"].member
}
