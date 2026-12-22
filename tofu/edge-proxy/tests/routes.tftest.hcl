# Each run is named for the production failure it prevents. The first run applies; the rest plan against that state, as a nightly plan does.
variables {
  account_id   = "account"
  zone_id      = "zone"
  name         = "edge"
  origins      = { "app.example.com" = "app-origin.example.com" }
  routes       = { "app.example.com/dash*" = "edge" }
  other_routes = { "live.example.com/*" = "other" }
}

mock_provider "cloudflare" {
  mock_data "cloudflare_workers_routes" {
    defaults = { result = [
      { id = "1", pattern = "app.example.com/dash*", script = "edge" },
      { id = "2", pattern = "live.example.com/*", script = "other" },
    ] }
  }
}

mock_provider "cloudflare" {
  alias = "undeclared"
  mock_data "cloudflare_workers_routes" {
    defaults = { result = [
      { id = "1", pattern = "app.example.com/dash*", script = "edge" },
      { id = "2", pattern = "live.example.com/*", script = "other" },
      { id = "3", pattern = "https://app.example.com/dash/health", script = null },
    ] }
  }
}

mock_provider "cloudflare" {
  alias = "missing"
  mock_data "cloudflare_workers_routes" {
    defaults = { result = [{ id = "1", pattern = "app.example.com/dash*", script = "edge" }] }
  }
}

mock_provider "http" {
  mock_data "http" {
    defaults = { status_code = 204, response_headers = { "X-Edge-Probe" = "ok" } }
  }
}

mock_provider "http" {
  alias = "old_site"
  mock_data "http" {
    defaults = { status_code = 200, response_headers = { "Content-Type" = "text/html" } }
  }
}

run "a_correct_zone_is_refused" {}

run "another_owners_route_disappears" {
  command = plan
  providers = {
    cloudflare = cloudflare.missing
    http       = http
  }
  expect_failures = [data.cloudflare_workers_routes.live]
}

run "route_is_listed_but_the_old_site_answers" {
  command = plan
  providers = {
    cloudflare = cloudflare
    http       = http.old_site
  }
  expect_failures = [data.http.probe]
}

run "routed_host_has_no_origin" {
  command = plan
  variables {
    origins = {}
  }
  expect_failures = [cloudflare_workers_route.this]
}

run "origin_with_a_path_is_cut_silently" {
  command = plan
  variables {
    origins = { "app.example.com" = "app-origin.example.com/dash" }
  }
  expect_failures = [var.origins]
}

run "undeclared_route_takes_traffic_while_a_change_waits" {
  command = plan
  variables {
    routes = { "app.example.com/dash*" = "edge", "app.example.com/new*" = "edge" }
  }
  providers = {
    cloudflare = cloudflare.undeclared
    http       = http
  }
  expect_failures = [data.cloudflare_workers_routes.live]
}

run "backing_out_a_move_is_not_possible" {
  variables {
    routes = { "app.example.com/dash*" = "old" }
  }
  providers = {
    cloudflare = cloudflare
    http       = http.old_site
  }
  assert {
    condition     = cloudflare_workers_route.this["app.example.com/dash*"].script == "old"
    error_message = "The route was not handed back."
  }
}
