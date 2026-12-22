# Each run is named for the production failure it prevents. The first applies; the rest plan against that state, as a nightly run does.
variables {
  account_id   = "account"
  zone_id      = "zone"
  name         = "edge"
  origins      = { "app.example.com" = "app-origin.example.com" }
  routes       = { "app.example.com/dash" = "edge", "app.example.com/dash*" = "edge" }
  other_routes = { "live.example.com/*" = "other" }
}

mock_provider "cloudflare" {
  mock_data "cloudflare_workers_routes" {
    defaults = { result = [
      { id = "0", pattern = "app.example.com/dash", script = "edge" },
      { id = "1", pattern = "app.example.com/dash*", script = "edge" },
      { id = "2", pattern = "live.example.com/*", script = "other" },
    ] }
  }
}

mock_provider "cloudflare" {
  alias = "undeclared"
  mock_data "cloudflare_workers_routes" {
    defaults = { result = [
      { id = "0", pattern = "app.example.com/dash", script = "edge" },
      { id = "1", pattern = "app.example.com/dash*", script = "edge" },
      { id = "2", pattern = "live.example.com/*", script = "other" },
      { id = "3", pattern = "https://app.example.com/dash/health", script = null },
    ] }
  }
}

mock_provider "cloudflare" {
  alias = "managed_missing"
  mock_data "cloudflare_workers_routes" {
    defaults = { result = [
      { id = "0", pattern = "app.example.com/dash", script = "edge" },
      { id = "2", pattern = "live.example.com/*", script = "other" },
    ] }
  }
}

mock_provider "http" {
  mock_data "http" {
    defaults = { status_code = 204, response_headers = { "X-Edge-Probe" = "edge-probe" } }
  }
}

mock_provider "http" {
  alias = "old_site"
  mock_data "http" {
    defaults = { status_code = 200, response_headers = { "Content-Type" = "text/html" } }
  }
}

run "an_exact_route_answers_for_the_wildcard" {
  assert {
    condition = (
      data.http.probe["app.example.com/dash"].url == "https://app.example.com/dash" &&
      data.http.probe["app.example.com/dash*"].url == "https://app.example.com/dashedge-probe"
    )
    error_message = "Each probe must use an address that only its own pattern wins."
  }
}

run "a_managed_route_missing_from_the_zone_looks_clean" {
  command = plan
  providers = {
    cloudflare = cloudflare.managed_missing
    http       = http
  }
  expect_failures = [data.cloudflare_workers_routes.after]
}

run "a_route_is_listed_but_the_old_site_answers" {
  command = plan
  providers = {
    cloudflare = cloudflare
    http       = http.old_site
  }
  expect_failures = [data.http.probe]
}

run "an_undeclared_route_takes_traffic_while_a_change_waits" {
  command = plan
  variables {
    routes = { "app.example.com/dash" = "edge", "app.example.com/dash*" = "edge", "app.example.com/new*" = "edge" }
  }
  providers = {
    cloudflare = cloudflare.undeclared
    http       = http
  }
  expect_failures = [data.cloudflare_workers_routes.before]
}

run "a_route_with_a_scheme_answers_the_probe" {
  command = plan
  variables {
    other_routes = { "live.example.com/*" = "other", "https://app.example.com/dash*" = "other" }
  }
  expect_failures = [var.other_routes]
}

run "a_routed_host_has_no_origin" {
  command = plan
  variables {
    origins = {}
  }
  expect_failures = [var.routes]
}

run "an_origin_dns_cannot_hold" {
  command = plan
  variables {
    origins = { "app.example.com" = "a123456789012345678901234567890123456789012345678901234567890123.example.com" }
  }
  expect_failures = [var.origins]
}

run "an_origin_with_a_path_is_cut_silently" {
  command = plan
  variables {
    origins = { "app.example.com" = "app-origin.example.com/dash" }
  }
  expect_failures = [var.origins]
}

run "a_handed_back_route_is_deleted_or_probed" {
  command = plan
  variables {
    routes = { "app.example.com/dash" = "edge", "app.example.com/dash*" = "old" }
  }
  assert {
    condition     = cloudflare_workers_route.this["app.example.com/dash*"].script == "old" && keys(data.http.probe) == ["app.example.com/dash"]
    error_message = "A route handed back must stay, answer from its old Worker and not be probed."
  }
}
