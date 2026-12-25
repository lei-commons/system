"""The Approvals page needs the guardian App's IDs from the site's settings (Terraform), never the public config."""

import pytest

from lc_site.approvals import GitHubApp


@pytest.mark.parametrize("app_id,installation_id", [(None, 12345678), (1234567, None), (0, 0)])
def test_without_the_apps_ids_the_page_is_not_configured(app_id, installation_id):
    # server.py catches this: the page answers "approvals aren't configured" and the rest of the site works.
    with pytest.raises(ValueError, match="LC_GUARDIAN_APP_ID"):
        GitHubApp(app_id, installation_id, lambda: b"")
